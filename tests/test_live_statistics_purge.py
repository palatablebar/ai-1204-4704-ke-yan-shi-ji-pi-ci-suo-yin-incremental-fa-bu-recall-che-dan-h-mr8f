"""倒排统计净化回归测试（TRAP-55 活集统计 / TRAP-56 提交净化 / TRAP-57 同事务留痕）。

覆盖需求：
- 词频/文档频率/平均字段长度只反映查询时刻「未撤单且在半开有效期内」的批次；
- 延迟物理净化不能颠倒健康批次的排位，且在线查询保持有界、稳定的响应时间；
- 增量提交命中已撤批次时不得继续占位、拦下健康批次；
- 倒排更新、发布台账留痕与旧缓存失效同事务生效，写账失败保留旧版。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.recall_revoker import RecallRevokerService
from reagent_index_ops.search_executor import SearchExecutorService, SearchRequest
from reagent_index_ops.search_executor.hybrid_ranker import (
    build_live_search_view,
    parse_query_epoch_sec,
)
from reagent_index_ops.segment_committer import SegmentCommitterService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


def _lot(lot_id: str, name: str = "乙腈 批次", code: str = "RG-ACN-HPLC", cas: str = "75-05-8",
         valid_from: str = "2026-01-01T00:00:00Z",
         valid_until: str = "2027-01-01T00:00:00Z") -> dict[str, object]:
    return {
        "lot_id": lot_id,
        "reagent_code": code,
        "cas_no": cas,
        "reagent_name": name,
        "grade": "HPLC",
        "purity_pct": 99.95,
        "storage_temp_c": 20.0,
        "hazard_level": 3,
        "pack_volume_ml": 1000.0,
        "polarity_index": 5.8,
        "supplier": "国药化学试剂",
        "supplier_tier": 3,
        "application_tags": ["液相色谱", "流动相"],
        "valid_from": valid_from,
        "valid_until": valid_until,
    }


class TestLiveStatisticsAndPurge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_trap55_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "live.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)
        self.searcher = SearchExecutorService(self.catalog, delta_service=self.delta_builder)

        base = json.loads((SAMPLE_DIR / "baseline_reagent_catalog.json").read_text(encoding="utf-8"))
        delta = json.loads((SAMPLE_DIR / "delta_lot_changes.json").read_text(encoding="utf-8"))
        seg1 = self.delta_builder.build_segment(self.ingestor.ingest_records(base["records"]).accepted)
        self.committer.commit_delta(seg1, expected_lock_version=0)
        seg2 = self.delta_builder.build_segment(self.ingestor.ingest_records(delta["records"]).accepted)
        self.committer.commit_delta(seg2, expected_lock_version=1)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def test_live_view_excludes_tombstoned_and_expired_lots_from_stats(self) -> None:
        """TRAP-55：活集视图的文档总数、DF 与平均字段长度只统计未撤单且在有效期内的批次。"""
        snapshot = self.catalog.get_active_generation()["snapshot"]
        query_epoch = parse_query_epoch_sec("2026-06-15T00:00:00Z")

        full_view = build_live_search_view(snapshot, query_epoch, set())
        self.assertEqual(full_view["total_docs"], len(snapshot["documents"]))
        self.assertEqual(full_view["doc_freq"], snapshot["doc_freq"])

        self.revoker.revoke_lots(lot_ids=["LOT-ACN-2026B", "LOT-THF-2026A"], reason="集中撤单演练")
        tombstones = {row["lot_id"] for row in self.catalog.list_active_tombstones()}
        live_view = build_live_search_view(snapshot, query_epoch, tombstones)

        self.assertEqual(live_view["total_docs"], len(snapshot["documents"]) - 2)
        self.assertNotIn("LOT-ACN-2026B", live_view["live_doc_ids"])
        self.assertNotIn("LOT-THF-2026A", live_view["live_doc_ids"])
        # 稀有词「超纯」仅出现在被撤批次 ACN-2026B 上，活集 DF 必须归零
        self.assertEqual(snapshot["doc_freq"].get("超纯", 0), 1)
        self.assertEqual(live_view["doc_freq"].get("超纯", 0), 0)
        # 平均字段长度随活集重算，与全量快照不同但内部自洽
        self.assertNotEqual(
            live_view["avg_field_lengths"]["reagent_name"],
            snapshot["avg_field_lengths"]["reagent_name"],
        )

        # 到期边界（THF valid_until=2026-10-01，右开）同样从活集剔除
        expired_view = build_live_search_view(
            snapshot, parse_query_epoch_sec("2026-10-01T00:00:00Z"), tombstones
        )
        self.assertNotIn("LOT-THF-2026A", expired_view["live_doc_ids"])

    def test_delayed_purge_does_not_invert_healthy_lot_ranking(self) -> None:
        """TRAP-55：墓碑原地屏蔽 + 延迟净化下的排位必须与物理净化后的洁净索引逐分一致。"""
        self.revoker.revoke_lots(
            lot_ids=["LOT-ACN-2026B", "LOT-THF-2026A"], reason="稀有词统计偏差校正"
        )
        request = SearchRequest(
            query="乙腈 75-05-8 流动相",
            top_k=5,
            query_time="2026-06-15T00:00:00Z",
            use_cache=False,
        )
        tombstoned_resp = self.searcher.execute_query(request)
        tombstone_order = [hit.lot_id for hit in tombstoned_resp.hits]
        self.assertNotIn("LOT-ACN-2026B", tombstone_order)

        # 参考实现：被撤批次从未入库的物理洁净索引
        clean_tmp = tempfile.TemporaryDirectory(prefix="reagent_clean_")
        try:
            clean_catalog = IndexCatalog(Path(clean_tmp.name) / "clean.sqlite3")
            clean_committer = SegmentCommitterService(clean_catalog)
            clean_searcher = SearchExecutorService(clean_catalog, delta_service=self.delta_builder)
            tombstone_set = {"LOT-ACN-2026B", "LOT-THF-2026A"}
            base = json.loads((SAMPLE_DIR / "baseline_reagent_catalog.json").read_text(encoding="utf-8"))
            delta = json.loads((SAMPLE_DIR / "delta_lot_changes.json").read_text(encoding="utf-8"))
            clean_base = [r for r in base["records"] if r["lot_id"] not in tombstone_set]
            clean_delta = [r for r in delta["records"] if r["lot_id"] not in tombstone_set]
            c1 = self.delta_builder.build_segment(self.ingestor.ingest_records(clean_base).accepted)
            clean_committer.commit_delta(c1, expected_lock_version=0)
            c2 = self.delta_builder.build_segment(self.ingestor.ingest_records(clean_delta).accepted)
            clean_committer.commit_delta(c2, expected_lock_version=1)

            purged_resp = clean_searcher.execute_query(request)
            self.assertEqual(
                [(h.lot_id, h.bm25_score, h.fused_score) for h in tombstoned_resp.hits],
                [(h.lot_id, h.bm25_score, h.fused_score) for h in purged_resp.hits],
            )
            clean_catalog.close()
        finally:
            clean_tmp.cleanup()

    def test_mass_recall_query_latency_stays_bounded(self) -> None:
        """TRAP-55：集中撤单后在线查询走只读有界扫描，响应时间不随撤单量恶化（稳定上界断言）。"""
        snapshot = self.catalog.get_active_generation()["snapshot"]
        all_lot_ids = list(snapshot["documents"].keys())
        # 撤掉约 2/3 的批次模拟集中召回
        self.revoker.revoke_lots(lot_ids=all_lot_ids[:10], reason="大规模集中撤单压力演练")
        tombstones = {row["lot_id"] for row in self.catalog.list_active_tombstones()}
        query_epoch = parse_query_epoch_sec("2026-06-15T00:00:00Z")

        timings: list[float] = []
        for _ in range(20):
            start = time.perf_counter()
            view = build_live_search_view(snapshot, query_epoch, tombstones)
            self.searcher.execute_query(
                SearchRequest(query="乙腈 75-05-8", top_k=5, use_cache=False)
            )
            timings.append(time.perf_counter() - start)
        self.assertLessEqual(view["total_docs"], len(all_lot_ids) - 10)
        # 纯本地小数据集，单次查询应稳定在 50ms 以内；断言上界而非平均值，防止尾延迟失控
        self.assertLess(max(timings), 0.05)

    def test_incremental_commit_purges_already_revoked_lot(self) -> None:
        """TRAP-56：增量提交命中已撤批次时净化该批次，健康批次照常占位且统计无残留。"""
        self.revoker.revoke_lots(lot_ids=["LOT-ACN-2026B"], reason="增量提交净化验证")
        state = self.catalog.get_state()

        records = [
            _lot("LOT-ACN-2026B", name="乙腈 已撤批次重提"),
            _lot("LOT-HEALTHY-X", name="甲醇 健康接续批次", code="RG-MEOH-LCMS", cas="67-56-1"),
        ]
        delta = self.delta_builder.build_segment(self.ingestor.ingest_records(records).accepted)
        receipt = self.committer.commit_delta(delta, expected_lock_version=state.lock_version)

        self.assertIn("LOT-ACN-2026B", receipt.suppressed_tombstone_lots)
        new_snapshot = self.catalog.get_generation(receipt.generation_id)["snapshot"]
        self.assertNotIn("LOT-ACN-2026B", new_snapshot["documents"])
        self.assertIn("LOT-HEALTHY-X", new_snapshot["documents"])
        # 倒排表任意词项都不得再引用被撤批次
        for entries in new_snapshot["postings"].values():
            self.assertTrue(all(entry["lot_id"] != "LOT-ACN-2026B" for entry in entries))
        referenced = {e["lot_id"] for es in new_snapshot["postings"].values() for e in es}
        self.assertTrue(referenced <= set(new_snapshot["documents"].keys()))

        # 原始增量段载荷保持不可变，仍可审计到被拦截的批次
        raw = self.catalog._conn.execute(
            "SELECT payload_json FROM delta_segments WHERE generation_id = ?",
            (receipt.generation_id,),
        ).fetchone()
        self.assertIn("LOT-ACN-2026B", json.loads(raw["payload_json"])["documents"])

    def test_journal_failure_rolls_back_generation_and_keeps_old_cache(self) -> None:
        """TRAP-57：台账写入失败时世代/锁版本/缓存整体保留旧版，失败后重试可正常同事务生效。"""
        self.catalog.put_cached_query(
            generation_id="GEN-0002",
            tombstone_digest=self.catalog.get_state().tombstone_digest,
            policy_digest=self.catalog.policy_digest,
            query_signature="stale-sig",
            response_payload={"hits": []},
        )
        self.assertEqual(self.catalog.count_cache_entries()[0], 1)

        self.catalog._conn.execute(
            "CREATE TRIGGER fail_journal BEFORE INSERT ON snapshot_journal "
            "BEGIN SELECT RAISE(ABORT, 'injected ledger failure'); END"
        )
        delta = self.delta_builder.build_segment(
            self.ingestor.ingest_records([_lot("LOT-NEW-COMMIT", name="乙腈 新提交批次")]).accepted
        )
        with self.assertRaises(Exception):
            self.committer.commit_delta(delta, expected_lock_version=2, record_journal=True)

        state = self.catalog.get_state()
        self.assertEqual(state.lock_version, 2)
        self.assertEqual(state.active_generation_id, "GEN-0002")
        self.assertIsNone(self.catalog.get_generation("GEN-0003"))
        self.assertEqual(self.catalog.count_cache_entries()[0], 1)
        self.assertEqual(
            self.catalog._conn.execute("SELECT COUNT(*) AS c FROM snapshot_journal").fetchone()["c"],
            0,
        )

        self.catalog._conn.execute("DROP TRIGGER fail_journal")
        receipt = self.committer.commit_delta(delta, expected_lock_version=2, record_journal=True)
        self.assertEqual(receipt.journal_seq_no, 1)
        self.assertEqual(self.catalog.get_state().lock_version, 3)
        # 同事务内旧缓存已被作废
        self.assertEqual(self.catalog.count_cache_entries()[0], 0)
        entry = self.catalog.list_journal_entries()[0]
        self.assertEqual(entry["event_type"], "COMMIT")
        self.assertEqual(entry["generation_id"], receipt.generation_id)


if __name__ == "__main__":
    unittest.main()

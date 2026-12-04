"""M5 线上世代切换器单元测试（含 TRAP-54 世代切换与撤单回滚后查询缓存失效验证）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog, OptimisticLockError
from reagent_index_ops.epoch_switcher import EpochSwitcherService
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.recall_revoker import RecallRevokerService
from reagent_index_ops.segment_committer import SegmentCommitterService


def _lot(lot_id: str, code: str, cas_no: str, name: str) -> dict[str, object]:
    return {
        "lot_id": lot_id,
        "reagent_code": code,
        "cas_no": cas_no,
        "reagent_name": name,
        "grade": "HPLC",
        "purity_pct": 99.95,
        "storage_temp_c": 20.0,
        "hazard_level": 3,
        "pack_volume_ml": 2500.0,
        "polarity_index": 5.8,
        "supplier": "国药化学试剂",
        "supplier_tier": 3,
        "application_tags": ["液相色谱", "流动相"],
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z",
    }


class TestEpochSwitcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_m5_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "m5.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)
        self.switcher = EpochSwitcherService(self.catalog)

        d1 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [_lot("LOT-ACN-1", "RG-ACN-HPLC", "75-05-8", "乙腈 基线批次")]
            ).accepted
        )
        self.committer.commit_delta(d1, expected_lock_version=0)

        d2 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [_lot("LOT-ACN-2", "RG-ACN-HPLC", "75-05-8", "乙腈 增量问题批次")]
            ).accepted
        )
        self.committer.commit_delta(d2, expected_lock_version=1)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def test_describe_active_epoch_and_verify_target(self) -> None:
        desc = self.switcher.describe_active_epoch()
        self.assertEqual(desc.active_generation_id, "GEN-0002")
        self.assertEqual(desc.active_doc_count, 2)
        self.assertEqual(len(desc.cache_fingerprint), 24)

        report = self.switcher.verify_target("GEN-0001")
        self.assertTrue(report.exists)
        self.assertTrue(report.digest_valid)
        self.assertTrue(report.safe_for_traffic)

    def test_switch_generation_invalidates_stale_query_cache_trap_54(self) -> None:
        """TRAP-54：切换线上世代后陈旧世代的查询缓存条目必须被自动清空且指纹变更。"""
        state_before = self.catalog.get_state()
        self.catalog.put_cached_query(
            generation_id="GEN-0002",
            tombstone_digest=state_before.tombstone_digest,
            policy_digest=state_before.policy_digest,
            query_signature="sig-acn-1",
            response_payload={"hits": ["LOT-ACN-2"]},
        )
        total_before, valid_before = self.catalog.count_cache_entries()
        self.assertEqual((total_before, valid_before), (1, 1))

        receipt = self.switcher.switch_to_generation(
            target_generation_id="GEN-0001",
            reason="紧急回滚至 GEN-0001",
            mode="ROLLBACK",
        )
        self.assertTrue(receipt.switched)
        self.assertEqual(receipt.previous_generation_id, "GEN-0002")
        self.assertEqual(receipt.active_generation_id, "GEN-0001")
        self.assertEqual(receipt.invalidated_cache_entries, 1)
        self.assertNotEqual(receipt.previous_cache_fingerprint, receipt.new_cache_fingerprint)
        self.assertEqual(self.catalog.count_cache_entries(), (0, 0))

    def test_execute_rollback_plan_switches_to_clean_generation_trap_54(self) -> None:
        """TRAP-54：联动 M4 撤单规划结果自动回滚至洁净世代并变更缓存指纹。"""
        desc_before = self.switcher.describe_active_epoch()
        rev = self.revoker.revoke_lots(lot_ids=["LOT-ACN-2"], reason="问题批次召回")
        receipt = self.switcher.execute_rollback_plan(rev.rollback_plan)

        self.assertTrue(receipt.switched)
        self.assertEqual(receipt.mode, "ROLLBACK")
        self.assertEqual(receipt.active_generation_id, "GEN-0001")
        self.assertNotEqual(desc_before.cache_fingerprint, receipt.new_cache_fingerprint)

    def test_promote_inactive_commit_receipt(self) -> None:
        d3 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [_lot("LOT-ETOH-3", "RG-ETOH-AR", "64-17-5", "无水乙醇 待上线")]
            ).accepted
        )
        commit_r3 = self.committer.commit_delta(d3, expected_lock_version=2, auto_activate=False)
        self.assertEqual(self.switcher.describe_active_epoch().active_generation_id, "GEN-0002")

        promoted = self.switcher.promote_commit_receipt(commit_r3, reason="灰度验收通过上线")
        self.assertTrue(promoted.switched)
        self.assertEqual(promoted.active_generation_id, "GEN-0003")

    def test_switch_rejects_missing_generation_and_stale_lock(self) -> None:
        with self.assertRaises(KeyError):
            self.switcher.switch_to_generation("GEN-9999")

        with self.assertRaises(OptimisticLockError):
            self.switcher.switch_to_generation("GEN-0001", expected_lock_version=0)

    def test_verify_target_detects_corrupted_manifest_digest(self) -> None:
        # 故意篡改数据库中快照摘要，验证切流前完整性校验能拦截损坏世代
        self.catalog._conn.execute(
            "UPDATE index_generations SET manifest_digest = 'deadbeef' WHERE generation_id = 'GEN-0001'"
        )
        report = self.switcher.verify_target("GEN-0001")
        self.assertFalse(report.digest_valid)
        self.assertFalse(report.safe_for_traffic)
        with self.assertRaises(ValueError):
            self.switcher.switch_to_generation("GEN-0001")


if __name__ == "__main__":
    unittest.main()

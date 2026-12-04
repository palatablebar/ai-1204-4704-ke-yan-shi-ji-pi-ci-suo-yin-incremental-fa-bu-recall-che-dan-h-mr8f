"""M6 混合多路检索器单元测试（覆盖 TRAP-31、TRAP-43、TRAP-50、TRAP-53、TRAP-54）。"""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.epoch_switcher import EpochSwitcherService
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.recall_revoker import RecallRevokerService
from reagent_index_ops.search_executor import (
    EmptyStateCode,
    SearchExecutorService,
    SearchRequest,
)
from reagent_index_ops.segment_committer import SegmentCommitterService


class TestSearchExecutor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_m6_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "m6.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)
        self.switcher = EpochSwitcherService(self.catalog)
        self.searcher = SearchExecutorService(self.catalog, delta_service=self.delta_builder)

        sample_base = Path(__file__).resolve().parents[1] / "sample_data" / "baseline_reagent_catalog.json"
        ingested = self.ingestor.ingest_file(sample_base)
        seg1 = self.delta_builder.build_segment(ingested.accepted)
        self.committer.commit_delta(seg1, expected_lock_version=0)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def test_extreme_logits_softmax_and_logsumexp_stability_trap_31(self) -> None:
        """TRAP-31：极端大值 (+1e4) 与极小值 (-1e4) 下 LogSumExp/Softmax 无溢出、无 NaN、和为 1。"""
        extreme_pos = [10000.0, 10001.0, 9999.0]
        probs_pos = self.searcher.score_softmax(extreme_pos, temperature=1.0)
        self.assertEqual(len(probs_pos), 3)
        self.assertTrue(all(math.isfinite(p) and 0.0 < p < 1.0 for p in probs_pos))
        self.assertAlmostEqual(sum(probs_pos), 1.0, places=5)
        self.assertGreater(probs_pos[1], probs_pos[0])
        self.assertGreater(probs_pos[0], probs_pos[2])

        extreme_neg = [-10000.0, -9998.0, -10005.0]
        lse_neg = self.searcher.score_logsumexp(extreme_neg, temperature=1.0)
        self.assertTrue(math.isfinite(lse_neg))
        probs_neg = self.searcher.score_softmax(extreme_neg, temperature=1.0)
        self.assertAlmostEqual(sum(probs_neg), 1.0, places=5)
        self.assertGreater(probs_neg[1], probs_neg[0])

    def test_heterogeneous_score_fusion_scale_invariance_trap_50(self) -> None:
        """TRAP-50：异构 BM25 与属性余弦融合采用分位数/RRF，放大某路 1000x 排序严格不变；对比朴素线性加权反例。"""
        bm25 = {"LOT-A": 12.0, "LOT-B": 10.5, "LOT-C": 9.0, "LOT-D": 4.0}
        vec = {"LOT-A": 0.25, "LOT-B": 0.96, "LOT-C": 0.99, "LOT-D": 0.10}

        fused_base = self.searcher.fuse_channels(bm25, vec)
        order_base = sorted(fused_base, key=lambda k: (-fused_base[k], k))

        bm25_1000x = {k: v * 1000.0 for k, v in bm25.items()}
        vec_0001x = {k: v * 0.001 for k, v in vec.items()}
        fused_scaled = self.searcher.fuse_channels(bm25_1000x, vec_0001x)
        order_scaled = sorted(fused_scaled, key=lambda k: (-fused_scaled[k], k))

        self.assertEqual(order_base, order_scaled)
        self.assertEqual(fused_base, fused_scaled)

        # 反朴素验证：朴素线性加权在把 vec 放大 1000x 后会翻转排序，而本引擎保持排序稳定
        naive_base = {k: 0.62 * bm25[k] + 0.38 * vec[k] for k in bm25}
        naive_scaled_vec = {k: 0.62 * bm25[k] + 0.38 * (vec[k] * 1000.0) for k in bm25}
        self.assertNotEqual(
            sorted(naive_base, key=lambda k: -naive_base[k]),
            sorted(naive_scaled_vec, key=lambda k: -naive_scaled_vec[k]),
        )
        fused_scaled_vec = self.searcher.fuse_channels(bm25, {k: v * 1000.0 for k, v in vec.items()})
        self.assertEqual(order_base, sorted(fused_scaled_vec, key=lambda k: (-fused_scaled_vec[k], k)))

    def test_end_to_end_query_scale_invariance_trap_50(self) -> None:
        """TRAP-50：端到端检索请求放大 bm25_scale=1000 或 vector_scale=1000 不改变最终排序。"""
        base = self.searcher.execute_query(
            SearchRequest(query="液相色谱 流动相", top_k=5, use_cache=False)
        )
        scaled_bm25 = self.searcher.execute_query(
            SearchRequest(query="液相色谱 流动相", top_k=5, bm25_scale=1000.0, use_cache=False)
        )
        scaled_vec = self.searcher.execute_query(
            SearchRequest(query="液相色谱 流动相", top_k=5, vector_scale=1000.0, use_cache=False)
        )
        self.assertEqual([h.lot_id for h in base.hits], [h.lot_id for h in scaled_bm25.hits])
        self.assertEqual([h.lot_id for h in base.hits], [h.lot_id for h in scaled_vec.hits])
        self.assertEqual([h.fused_score for h in base.hits], [h.fused_score for h in scaled_vec.hits])

    def test_post_recall_empty_hits_and_zero_division_safe_metrics_trap_43(self) -> None:
        """TRAP-43：撤单清空候选命中与空相关集评测指标不发生 0/0 崩溃，并返回显式空态码 EMPTY_POST_RECALL。"""
        self.revoker.revoke_lots(lot_ids=["LOT-THF-2026A"], reason="过氧化物超标撤单")
        resp = self.searcher.execute_query(
            SearchRequest(
                query="四氢呋喃 109-99-9",
                top_k=5,
                query_time="2026-06-15T00:00:00Z",
                relevant_lot_ids=("LOT-THF-2026A",),
            )
        )
        self.assertEqual(resp.empty_state_code, EmptyStateCode.EMPTY_POST_RECALL)
        self.assertEqual(len(resp.hits), 0)
        self.assertEqual(resp.suppressed_by_tombstone, 1)
        self.assertEqual(resp.metrics.precision_at_k, 0.0)
        self.assertEqual(resp.metrics.recall_at_k, 0.0)
        self.assertEqual(resp.metrics.ndcg_at_k, 0.0)
        self.assertEqual(resp.metrics.mrr, 0.0)
        self.assertEqual(resp.metrics.undefined_reason, "EMPTY_RESULT_SET")

        # 空相关集安全计算
        empty_rel = self.searcher.evaluate_metrics(["LOT-ACN-2026A"], set(), top_k=5)
        self.assertEqual(empty_rel.recall_at_k, 0.0)
        self.assertEqual(empty_rel.undefined_reason, "EMPTY_RELEVANT_SET")

    def test_batch_query_invariance_across_order_and_distractors_trap_53(self) -> None:
        """TRAP-53：单条查询与不同排列/混入空查询的批量拼批查询输出完全一致。"""
        q1 = SearchRequest(query="乙腈 75-05-8 流动相", top_k=4, use_cache=False)
        q2 = SearchRequest(query="二甲基亚砜 DMSO 细胞冻存", top_k=4, use_cache=False)
        q3 = SearchRequest(query="不存在的化合物XYZ999", top_k=4, use_cache=False)

        single_1 = self.searcher.execute_query(q1)
        single_2 = self.searcher.execute_query(q2)

        batch_fwd = self.searcher.execute_batch([q1, q2, q3])
        batch_rev = self.searcher.execute_batch([q3, q2, q1])

        self.assertEqual(single_1.hits, batch_fwd.results[0].hits)
        self.assertEqual(single_1.hits, batch_rev.results[2].hits)
        self.assertEqual(single_2.hits, batch_fwd.results[1].hits)
        self.assertEqual(single_2.hits, batch_rev.results[1].hits)
        self.assertEqual(batch_fwd.results[2].empty_state_code, EmptyStateCode.EMPTY_NO_MATCH)

    def test_cache_invalidation_after_recall_and_epoch_switch_trap_54(self) -> None:
        """TRAP-54：首次查询写缓存、二次命中缓存；撤单或切流后旧缓存立即失效并重算最新结果。"""
        req = SearchRequest(query="乙腈 75-05-8", top_k=5, use_cache=True)
        r1 = self.searcher.execute_query(req)
        r2 = self.searcher.execute_query(req)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertIn("LOT-ACN-2026A", [h.lot_id for h in r2.hits])

        # 提交增量新批次后激活世代变为 GEN-0002，缓存必须失效重算并纳入新批次
        delta_path = Path(__file__).resolve().parents[1] / "sample_data" / "delta_lot_changes.json"
        seg2 = self.delta_builder.build_segment(self.ingestor.ingest_file(delta_path).accepted)
        self.committer.commit_delta(seg2, expected_lock_version=1)

        r3 = self.searcher.execute_query(req)
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.generation_id, "GEN-0002")
        self.assertIn("LOT-ACN-2026B", [h.lot_id for h in r3.hits])

        # 紧急撤单 LOT-ACN-2026B 后缓存失效，重新检索不得再出现已撤单批次
        rev = self.revoker.revoke_lots(lot_ids=["LOT-ACN-2026B"], reason="紫外吸收超标")
        self.switcher.execute_rollback_plan(rev.rollback_plan)
        r4 = self.searcher.execute_query(req)
        self.assertFalse(r4.cache_hit)
        self.assertEqual(r4.generation_id, "GEN-0001")
        self.assertNotIn("LOT-ACN-2026B", [h.lot_id for h in r4.hits])

    def test_expired_window_returns_explicit_empty_code(self) -> None:
        resp = self.searcher.execute_query(
            SearchRequest(
                query="四氢呋喃 109-99-9",
                top_k=5,
                query_time="2026-10-01T00:00:00Z",  # 恰好落在 valid_until 右开边界
            )
        )
        self.assertEqual(resp.empty_state_code, EmptyStateCode.EMPTY_EXPIRED_WINDOW)
        self.assertEqual(resp.suppressed_by_expiry, 1)

    def test_epoch_alignment_check_with_switcher(self) -> None:
        desc = self.switcher.describe_active_epoch()
        self.assertTrue(self.searcher.verify_epoch_alignment(desc))


if __name__ == "__main__":
    unittest.main()

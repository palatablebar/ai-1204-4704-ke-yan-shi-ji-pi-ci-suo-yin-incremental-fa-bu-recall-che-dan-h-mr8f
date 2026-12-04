"""M4 紧急撤单规划器单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.recall_revoker import RecallRevokerService, RollbackStrategy
from reagent_index_ops.segment_committer import SegmentCommitterService


def _lot(lot_id: str, reagent_code: str, cas_no: str, name: str) -> dict[str, object]:
    return {
        "lot_id": lot_id,
        "reagent_code": reagent_code,
        "cas_no": cas_no,
        "reagent_name": name,
        "grade": "HPLC",
        "purity_pct": 99.95,
        "storage_temp_c": 20.0,
        "hazard_level": 3,
        "pack_volume_ml": 2500.0,
        "polarity_index": 5.5,
        "supplier": "默克试剂",
        "supplier_tier": 3,
        "application_tags": ["液相色谱", "流动相"],
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z",
    }


class TestRecallRevoker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_m4_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "m4.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)

        # GEN-0001: baseline with LOT-ACN-A and LOT-DMSO-A
        d1 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [
                    _lot("LOT-ACN-A", "RG-ACN-HPLC", "75-05-8", "乙腈 批次A"),
                    _lot("LOT-DMSO-A", "RG-DMSO-BIO", "67-68-5", "二甲基亚砜 批次A"),
                ]
            ).accepted
        )
        self.committer.commit_delta(d1, expected_lock_version=0)

        # GEN-0002: delta adds LOT-ACN-B (later recalled)
        d2 = self.delta_builder.build_segment(
            self.ingestor.ingest_records(
                [_lot("LOT-ACN-B", "RG-ACN-HPLC", "75-05-8", "乙腈 问题批次B")]
            ).accepted
        )
        self.committer.commit_delta(d2, expected_lock_version=1)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def test_revoke_delta_lot_recommends_rollback_to_clean_gen_0001(self) -> None:
        res = self.revoker.revoke_lots(
            lot_ids=["LOT-ACN-B"],
            reason="水分超标紧急撤单",
            severity="CRITICAL",
        )
        self.assertEqual(len(res.tombstones), 1)
        self.assertEqual(res.tombstones[0].cas_no, "75-05-8")
        self.assertEqual(res.impact.affected_generations, ("GEN-0002",))
        self.assertEqual(res.impact.depleted_reagent_codes, ())
        self.assertEqual(res.rollback_plan.strategy, RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION)
        self.assertEqual(res.rollback_plan.recommended_generation_id, "GEN-0001")

    def test_revoke_baseline_lot_uses_tombstone_in_place_when_no_clean_ancestor(self) -> None:
        res = self.revoker.revoke_lots(
            lot_ids=["LOT-DMSO-A"],
            reason="全历史污染批次召回",
            severity="CRITICAL",
        )
        self.assertEqual(res.impact.affected_generations, ("GEN-0001", "GEN-0002"))
        self.assertEqual(res.impact.depleted_reagent_codes, ("RG-DMSO-BIO",))
        self.assertEqual(res.rollback_plan.strategy, RollbackStrategy.TOMBSTONE_FILTER_IN_PLACE)
        self.assertEqual(res.rollback_plan.clean_candidates, ())

    def test_revoke_by_cas_no_captures_all_matching_lots(self) -> None:
        res = self.revoker.revoke_lots(cas_no="75-05-8", reason="乙腈全系召回")
        self.assertEqual(set(res.impact.recalled_lot_ids), {"LOT-ACN-A", "LOT-ACN-B"})
        self.assertEqual(res.impact.depleted_reagent_codes, ("RG-ACN-HPLC",))
        self.assertEqual(res.impact.remaining_active_docs, 1)

    def test_preview_rollback_plan_does_not_persist_tombstone(self) -> None:
        plan = self.revoker.preview_rollback_plan(extra_lot_ids=["LOT-ACN-B"])
        self.assertEqual(plan.recommended_generation_id, "GEN-0001")
        self.assertEqual(len(self.revoker.list_tombstones()), 0)

    def test_filter_clean_manifests_excludes_contaminated_generations(self) -> None:
        self.revoker.revoke_lots(lot_ids=["LOT-ACN-B"], reason="污染批次隔离")
        manifests = self.committer.list_manifests()
        clean = self.revoker.filter_clean_manifests(manifests)
        self.assertEqual([m.generation_id for m in clean], ["GEN-0001"])

    def test_revoke_without_targets_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.revoker.revoke_lots(lot_ids=[], reason="空撤单")


if __name__ == "__main__":
    unittest.main()

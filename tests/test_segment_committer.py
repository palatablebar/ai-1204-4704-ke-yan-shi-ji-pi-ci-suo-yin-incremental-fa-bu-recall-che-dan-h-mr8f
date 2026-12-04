"""M3 世代原子提交器单元测试（含 TRAP-25 时间窗重叠检测与 TRAP-26 乐观锁并发防覆盖）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog, OptimisticLockError
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.segment_committer import (
    SegmentCommitterService,
    WindowOverlapConflictError,
)


def _lot(lot_id: str, valid_from: str, valid_until: str, reagent_code: str = "RG-ACN-HPLC", cas_no: str = "75-05-8") -> dict[str, object]:
    return {
        "lot_id": lot_id,
        "reagent_code": reagent_code,
        "cas_no": cas_no,
        "reagent_name": f"乙腈 {lot_id}",
        "grade": "HPLC",
        "purity_pct": 99.95,
        "storage_temp_c": 20.0,
        "hazard_level": 3,
        "pack_volume_ml": 4000.0,
        "polarity_index": 5.8,
        "supplier": "国药化学试剂",
        "supplier_tier": 3,
        "application_tags": ["液相色谱", "流动相"],
        "valid_from": valid_from,
        "valid_until": valid_until,
    }


class TestSegmentCommitter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_m3_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "m3.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def _build_delta(self, raw_records: list[dict[str, object]]):
        ingested = self.ingestor.ingest_records(raw_records)
        return self.delta_builder.build_segment(ingested.accepted)

    def test_atomic_commit_creates_sequential_generations_and_merges_parent(self) -> None:
        d1 = self._build_delta([_lot("LOT-A1", "2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z")])
        r1 = self.committer.commit_delta(d1, expected_lock_version=0)
        self.assertTrue(r1.committed)
        self.assertEqual(r1.generation_id, "GEN-0001")
        self.assertEqual(r1.lock_version, 1)

        d2 = self._build_delta(
            [_lot("LOT-B1", "2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", "RG-DMSO-BIO", "67-68-5")]
        )
        r2 = self.committer.commit_delta(d2, expected_lock_version=1)
        self.assertEqual(r2.generation_id, "GEN-0002")
        self.assertEqual(r2.parent_generation_id, "GEN-0001")
        self.assertEqual(r2.doc_count, 2)
        self.assertEqual(r2.lock_version, 2)

    def test_stale_optimistic_lock_rejected_trap_26(self) -> None:
        """TRAP-26：携带陈旧 expected_lock_version 提交必须被 SQLite 乐观锁拒绝，不覆盖已生效新世代。"""
        d1 = self._build_delta([_lot("LOT-A1", "2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z")])
        r1 = self.committer.commit_delta(d1, expected_lock_version=0)
        self.assertEqual(r1.lock_version, 1)

        d_stale = self._build_delta([_lot("LOT-STALE", "2026-07-01T00:00:00Z", "2026-12-01T00:00:00Z")])
        with self.assertRaises(OptimisticLockError) as ctx:
            self.committer.commit_delta(d_stale, expected_lock_version=0)
        self.assertEqual(ctx.exception.expected_version, 0)
        self.assertEqual(ctx.exception.actual_version, 1)

        # 验证 try_commit_delta 返回结构化拒绝回执且激活世代未被破坏
        rej = self.committer.try_commit_delta(d_stale, expected_lock_version=0)
        self.assertFalse(rej.committed)
        self.assertEqual(rej.rejection_code, "OPTIMISTIC_LOCK_CONFLICT")
        self.assertEqual(self.catalog.get_state().active_generation_id, "GEN-0001")
        self.assertEqual(len(self.committer.list_manifests()), 1)

    def test_validity_window_overlap_detected_and_flagged_trap_25(self) -> None:
        """TRAP-25：同一试剂与 CAS 号跨增量段生效时间窗重叠必须被精确检出并标记重叠区间。"""
        d1 = self._build_delta([_lot("LOT-ACN-1", "2026-01-01T00:00:00Z", "2026-08-01T00:00:00Z")])
        self.committer.commit_delta(d1, expected_lock_version=0)

        d2 = self._build_delta([_lot("LOT-ACN-2", "2026-06-01T00:00:00Z", "2027-01-01T00:00:00Z")])
        r2 = self.committer.commit_delta(d2, expected_lock_version=1, allow_window_overlap=True)
        self.assertEqual(len(r2.overlaps), 1)
        ov = r2.overlaps[0]
        self.assertEqual(ov.reagent_code, "RG-ACN-HPLC")
        self.assertEqual(ov.overlap_start, "2026-06-01T00:00:00Z")
        self.assertEqual(ov.overlap_end, "2026-08-01T00:00:00Z")
        self.assertGreater(ov.overlap_hours, 1000.0)

    def test_abutting_half_open_windows_do_not_trigger_overlap_trap_25(self) -> None:
        """TRAP-25：头尾相接的半开区间 [t0, t1) 与 [t1, t2) 不属于重叠，不应误报。"""
        d1 = self._build_delta(
            [
                _lot("LOT-ACN-H1", "2026-01-01T00:00:00Z", "2026-06-15T00:00:00Z"),
                _lot("LOT-ACN-H2", "2026-06-15T00:00:00Z", "2027-01-01T00:00:00Z"),
            ]
        )
        r1 = self.committer.commit_delta(d1, expected_lock_version=0, allow_window_overlap=False)
        self.assertTrue(r1.committed)
        self.assertEqual(len(r1.overlaps), 0)

    def test_strict_overlap_policy_rejects_commit_trap_25(self) -> None:
        """TRAP-25：当 allow_window_overlap=False 时拦截冲突提交并保持锁版本不变。"""
        d1 = self._build_delta(
            [
                _lot("LOT-OV-A", "2026-01-01T00:00:00Z", "2026-09-01T00:00:00Z"),
                _lot("LOT-OV-B", "2026-05-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            ]
        )
        with self.assertRaises(WindowOverlapConflictError):
            self.committer.commit_delta(d1, expected_lock_version=0, allow_window_overlap=False)
        self.assertEqual(self.catalog.get_state().lock_version, 0)

    def test_commit_without_auto_activate_preserves_active_pointer(self) -> None:
        d1 = self._build_delta([_lot("LOT-A1", "2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z")])
        self.committer.commit_delta(d1, expected_lock_version=0, auto_activate=True)

        d2 = self._build_delta(
            [_lot("LOT-B2", "2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", "RG-ETOH-AR", "64-17-5")]
        )
        r2 = self.committer.commit_delta(d2, expected_lock_version=1, auto_activate=False)
        self.assertFalse(r2.activated)
        self.assertEqual(self.catalog.get_state().active_generation_id, "GEN-0001")
        self.assertEqual(len(self.committer.list_manifests()), 2)


if __name__ == "__main__":
    unittest.main()

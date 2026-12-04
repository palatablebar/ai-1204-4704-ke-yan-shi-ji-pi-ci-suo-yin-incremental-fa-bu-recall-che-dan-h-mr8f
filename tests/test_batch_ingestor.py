"""M1 试剂批次准入解析模块单元测试（含 TRAP-23 半开有效期边界验证）。"""

from __future__ import annotations

import math
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import (
    BatchIngestorService,
    LotOperation,
    ReagentGrade,
)


def _sample_record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "lot_id": "LOT-ACN-T01",
        "reagent_code": "RG-ACN-HPLC",
        "cas_no": "75-05-8",
        "reagent_name": "乙腈 Acetonitrile HPLC级",
        "grade": "HPLC",
        "purity_pct": 99.95,
        "storage_temp_c": 20.0,
        "hazard_level": 3,
        "pack_volume_ml": 4000.0,
        "polarity_index": 5.8,
        "supplier": "国药化学试剂",
        "supplier_tier": 3,
        "application_tags": ["液相色谱", "流动相"],
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2026-07-01T00:00:00Z",
    }
    base.update(overrides)
    return base


class TestBatchIngestor(unittest.TestCase):
    def setUp(self) -> None:
        self.service = BatchIngestorService()

    def test_cas_checksum_validation_accepts_valid_and_rejects_bad_digit(self) -> None:
        ok_acn, norm_acn = self.service.validate_cas("75-05-8")
        self.assertTrue(ok_acn)
        self.assertEqual(norm_acn, "75-05-8")

        ok_edta, norm_edta = self.service.validate_cas("6381-92-6")
        self.assertTrue(ok_edta)
        self.assertEqual(norm_edta, "6381-92-6")

        bad_ok, _ = self.service.validate_cas("75-05-9")
        self.assertFalse(bad_ok)

    def test_half_open_validity_window_boundaries_trap_23(self) -> None:
        """TRAP-23：验证左闭右开半开区间 [valid_from, valid_until) 在临界点不重不漏。"""
        lot_first = _sample_record(
            lot_id="LOT-ACN-H1",
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2026-06-15T00:00:00Z",
        )
        lot_second = _sample_record(
            lot_id="LOT-ACN-H2",
            valid_from="2026-06-15T00:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
        )
        res = self.service.ingest_records(
            [lot_first, lot_second],
            evaluation_time="2026-06-15T00:00:00Z",
            clip_inactive=True,
        )
        # 在临界时刻 2026-06-15T00:00:00Z，前者恰好到达右开终点被裁剪，后者恰好到达左闭起点生效
        self.assertEqual([r.lot_id for r in res.accepted], ["LOT-ACN-H2"])
        self.assertEqual([r.lot_id for r in res.clipped_inactive], ["LOT-ACN-H1"])
        self.assertFalse(self.service.check_lot_active(res.clipped_inactive[0], "2026-06-15T00:00:00Z"))
        self.assertTrue(self.service.check_lot_active(res.clipped_inactive[0], "2026-06-14T23:59:59Z"))
        self.assertTrue(self.service.check_lot_active(res.accepted[0], "2026-06-15T00:00:00Z"))

    def test_inverted_or_zero_width_window_rejected_trap_23(self) -> None:
        """TRAP-23：拒绝起止相等或倒置的非法半开有效期区间。"""
        inverted = _sample_record(
            lot_id="LOT-INV-01",
            valid_from="2026-08-01T00:00:00Z",
            valid_until="2026-07-01T00:00:00Z",
        )
        zero_width = _sample_record(
            lot_id="LOT-ZERO-02",
            valid_from="2026-07-01T00:00:00Z",
            valid_until="2026-07-01T00:00:00Z",
        )
        res = self.service.ingest_records([inverted, zero_width])
        self.assertEqual(len(res.accepted), 0)
        self.assertEqual(len(res.rejected), 2)
        self.assertTrue(all(r.error_code == "INVALID_VALIDITY_WINDOW" for r in res.rejected))

    def test_chinese_grade_aliases_and_delete_operation(self) -> None:
        rec = _sample_record(
            lot_id="LOT-ALIAS-01",
            grade="质谱级",
            application_tags="液质联用,流动相;低本底",
            operation="delete",
        )
        res = self.service.ingest_records([rec])
        self.assertEqual(len(res.accepted), 1)
        parsed = res.accepted[0]
        self.assertEqual(parsed.grade, ReagentGrade.LCMS)
        self.assertEqual(parsed.operation, LotOperation.DELETE)
        self.assertEqual(parsed.application_tags, ("液质联用", "流动相", "低本底"))

    def test_rejects_nan_purity_out_of_range_and_duplicate_lots(self) -> None:
        bad_nan = _sample_record(lot_id="LOT-NAN", purity_pct=math.nan)
        bad_high = _sample_record(lot_id="LOT-HIGH", purity_pct=105.0)
        dup_a = _sample_record(lot_id="LOT-DUP-1")
        dup_b = _sample_record(lot_id="LOT-DUP-1")

        res = self.service.ingest_records([bad_nan, bad_high, dup_a, dup_b])
        self.assertEqual(len(res.accepted), 1)
        self.assertEqual(len(res.rejected), 3)
        codes = {item.error_code for item in res.rejected}
        self.assertIn("INVALID_ATTRIBUTE", codes)
        self.assertIn("DUPLICATE_LOT_IN_BATCH", codes)

    def test_ingest_sample_degraded_file(self) -> None:
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "degraded_dirty_payloads.json"
        res = self.service.ingest_file(sample_path, clip_inactive=True)
        self.assertEqual(len(res.accepted), 1)
        self.assertEqual(res.accepted[0].lot_id, "LOT-VALID-BOUNDARY-05")
        self.assertEqual(len(res.clipped_inactive), 1)
        self.assertEqual(res.clipped_inactive[0].lot_id, "LOT-EXPIRED-BOUNDARY-04")
        self.assertEqual(len(res.rejected), 3)


if __name__ == "__main__":
    unittest.main()

"""M2 增量倒排段与 8 维轻量属性向量编码单元测试。"""

from __future__ import annotations

import math
import unittest

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.inverted_delta import InvertedDeltaService


class TestInvertedDelta(unittest.TestCase):
    def setUp(self) -> None:
        self.ingestor = BatchIngestorService()
        self.delta_service = InvertedDeltaService(reference_timestamp="2026-06-15T00:00:00Z")
        raw = [
            {
                "lot_id": "LOT-ACN-01",
                "reagent_code": "RG-ACN-HPLC",
                "cas_no": "75-05-8",
                "reagent_name": "乙腈 Acetonitrile HPLC级流动相",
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
                "valid_until": "2027-01-01T00:00:00Z",
            },
            {
                "lot_id": "LOT-DMSO-01",
                "reagent_code": "RG-DMSO-BIO",
                "cas_no": "67-68-5",
                "reagent_name": "二甲基亚砜 DMSO 分子生物学级",
                "grade": "BIO",
                "purity_pct": 99.9,
                "storage_temp_c": 22.0,
                "hazard_level": 1,
                "pack_volume_ml": 500.0,
                "polarity_index": 7.2,
                "supplier": "麦克林生化",
                "supplier_tier": 3,
                "application_tags": ["细胞冻存", "小分子助溶"],
                "valid_from": "2026-02-01T00:00:00Z",
                "valid_until": "2027-02-01T00:00:00Z",
            },
        ]
        self.records = self.ingestor.ingest_records(raw).accepted

    def test_build_segment_produces_postings_and_field_lengths(self) -> None:
        seg = self.delta_service.build_segment(self.records)
        self.assertEqual(len(seg.documents), 2)
        self.assertIn("75-05-8", seg.postings)
        self.assertIn("乙腈", seg.postings)
        self.assertIn("acetonitrile", seg.postings)
        self.assertGreater(seg.field_length_sums["reagent_name"], 0)
        self.assertGreater(seg.field_length_sums["cas_no"], 0)

    def test_attribute_vector_is_8d_unit_normalized(self) -> None:
        seg = self.delta_service.build_segment(self.records)
        for doc in seg.documents.values():
            self.assertEqual(len(doc.attribute_vector), 8)
            norm = math.sqrt(sum(v * v for v in doc.attribute_vector))
            self.assertAlmostEqual(norm, 1.0, places=4)

    def test_delete_operation_recorded_in_deleted_lots(self) -> None:
        del_rec = self.ingestor.ingest_records(
            [
                {
                    "lot_id": "LOT-OLD-DEL",
                    "reagent_code": "RG-ACN-HPLC",
                    "cas_no": "75-05-8",
                    "reagent_name": "旧乙腈",
                    "grade": "HPLC",
                    "purity_pct": 99.5,
                    "storage_temp_c": 20.0,
                    "hazard_level": 3,
                    "pack_volume_ml": 500.0,
                    "supplier": "国药化学试剂",
                    "valid_from": "2025-01-01T00:00:00Z",
                    "valid_until": "2026-01-01T00:00:00Z",
                    "operation": "DELETE",
                }
            ]
        ).accepted
        seg = self.delta_service.build_segment(tuple(self.records) + tuple(del_rec))
        self.assertEqual(seg.deleted_lot_ids, ("LOT-OLD-DEL",))
        self.assertNotIn("LOT-OLD-DEL", seg.documents)

    def test_segment_digest_is_deterministic_across_input_order(self) -> None:
        seg_a = self.delta_service.build_segment(self.records)
        seg_b = self.delta_service.build_segment(tuple(reversed(self.records)))
        self.assertEqual(seg_a.segment_digest, seg_b.segment_digest)
        self.assertEqual(seg_a.segment_id, seg_b.segment_id)

    def test_tokenize_query_handles_cjk_cas_and_latin(self) -> None:
        tokens = self.delta_service.tokenize_query("HPLC 乙腈 75-05-8 LC-MS")
        self.assertIn("hplc", tokens)
        self.assertIn("乙腈", tokens)
        self.assertIn("75-05-8", tokens)
        self.assertIn("lc-ms", tokens)

    def test_build_query_vector_and_summarize(self) -> None:
        seg = self.delta_service.build_segment(self.records)
        summary = self.delta_service.summarize(seg)
        self.assertEqual(summary.upserted_lots, 2)
        self.assertEqual(summary.vector_dimensions, 8)
        qvec = self.delta_service.build_query_vector({"grade": "LCMS", "purity_pct": 99.99})
        self.assertIsNotNone(qvec)
        assert qvec is not None
        self.assertEqual(len(qvec), 8)
        self.assertAlmostEqual(math.sqrt(sum(v * v for v in qvec)), 1.0, places=4)


if __name__ == "__main__":
    unittest.main()

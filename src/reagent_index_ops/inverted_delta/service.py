"""M2 增量倒排段构建服务门面。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.batch_ingestor.contracts import ValidatedLotRecord

from .contracts import DeltaBuildSummary, InvertedDeltaSegment
from .delta_builder import (
    build_inverted_delta,
    encode_query_attribute_profile,
    encode_reagent_attributes,
    tokenize_chemical_text,
)


class InvertedDeltaService:
    """负责从已校验试剂批次构造增量倒排段与属性编码向量。"""

    def __init__(self, reference_timestamp: str = "2026-06-15T00:00:00Z") -> None:
        self.reference_timestamp = reference_timestamp

    def build_segment(
        self,
        records: list[ValidatedLotRecord] | tuple[ValidatedLotRecord, ...],
        reference_timestamp: str | None = None,
        segment_prefix: str = "SEG",
    ) -> InvertedDeltaSegment:
        """构建增量倒排段，返回文档集、多域倒排表与 BM25F 长度统计。"""
        ref_ts = reference_timestamp or self.reference_timestamp
        return build_inverted_delta(
            records=records,
            reference_timestamp=ref_ts,
            segment_prefix=segment_prefix,
        )

    def summarize(self, segment: InvertedDeltaSegment) -> DeltaBuildSummary:
        """生成增量段关键指标摘要。"""
        vector_dims = 8
        if segment.documents:
            first_doc = next(iter(segment.documents.values()))
            vector_dims = len(first_doc.attribute_vector)
        return DeltaBuildSummary(
            segment_id=segment.segment_id,
            upserted_lots=len(segment.documents),
            deleted_lots=len(segment.deleted_lot_ids),
            unique_terms=len(segment.postings),
            vector_dimensions=vector_dims,
            segment_digest=segment.segment_digest,
        )

    def tokenize_query(self, query_text: str) -> list[str]:
        """复用化学文本分词逻辑对查询串进行词项切分。"""
        return tokenize_chemical_text(query_text)

    def build_query_vector(self, profile: dict[str, Any] | None) -> tuple[float, ...] | None:
        """将查询侧属性偏好编码为 8 维单位向量。"""
        return encode_query_attribute_profile(profile)

    def encode_attributes(
        self,
        purity_pct: float,
        storage_temp_c: float,
        hazard_level: int,
        pack_volume_ml: float,
        shelf_remaining_days: float,
        polarity_index: float,
        supplier_tier: int,
        grade: str,
    ) -> tuple[float, ...]:
        """直接暴露 8 维理化属性向量编码接口。"""
        return encode_reagent_attributes(
            purity_pct=purity_pct,
            storage_temp_c=storage_temp_c,
            hazard_level=hazard_level,
            pack_volume_ml=pack_volume_ml,
            shelf_remaining_days=shelf_remaining_days,
            polarity_index=polarity_index,
            supplier_tier=supplier_tier,
            grade=grade,
        )

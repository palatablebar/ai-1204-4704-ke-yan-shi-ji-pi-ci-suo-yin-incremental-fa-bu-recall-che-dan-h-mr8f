"""M2 增量倒排段与属性向量编码数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


INDEX_FIELDS: tuple[str, ...] = (
    "cas_no",
    "reagent_name",
    "grade_spec",
    "supplier_lot",
    "application_tags",
)


@dataclass(frozen=True)
class PostingEntry:
    """单个词项在某批次文档上的多域词频倒排项。"""

    lot_id: str
    field_tf: dict[str, int]

    def total_tf(self) -> int:
        return sum(self.field_tf.values())

    def to_dict(self) -> dict[str, Any]:
        return {"lot_id": self.lot_id, "field_tf": dict(self.field_tf)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PostingEntry:
        return cls(
            lot_id=str(data["lot_id"]),
            field_tf={str(k): int(v) for k, v in data["field_tf"].items()},
        )


@dataclass(frozen=True)
class IndexedReagentDocument:
    """可检索的试剂批次索引文档快照，包含 BM25F 字段长度与 8 维属性向量。"""

    lot_id: str
    reagent_code: str
    cas_no: str
    reagent_name: str
    grade: str
    purity_pct: float
    storage_temp_c: float
    hazard_level: int
    pack_volume_ml: float
    polarity_index: float
    supplier: str
    supplier_tier: int
    application_tags: tuple[str, ...]
    valid_from: str
    valid_until: str
    start_epoch_sec: int
    end_epoch_sec: int
    field_lengths: dict[str, int]
    attribute_vector: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "reagent_code": self.reagent_code,
            "cas_no": self.cas_no,
            "reagent_name": self.reagent_name,
            "grade": self.grade,
            "purity_pct": self.purity_pct,
            "storage_temp_c": self.storage_temp_c,
            "hazard_level": self.hazard_level,
            "pack_volume_ml": self.pack_volume_ml,
            "polarity_index": self.polarity_index,
            "supplier": self.supplier,
            "supplier_tier": self.supplier_tier,
            "application_tags": list(self.application_tags),
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "start_epoch_sec": self.start_epoch_sec,
            "end_epoch_sec": self.end_epoch_sec,
            "field_lengths": dict(self.field_lengths),
            "attribute_vector": list(self.attribute_vector),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IndexedReagentDocument:
        return cls(
            lot_id=str(data["lot_id"]),
            reagent_code=str(data["reagent_code"]),
            cas_no=str(data["cas_no"]),
            reagent_name=str(data["reagent_name"]),
            grade=str(data["grade"]),
            purity_pct=float(data["purity_pct"]),
            storage_temp_c=float(data["storage_temp_c"]),
            hazard_level=int(data["hazard_level"]),
            pack_volume_ml=float(data["pack_volume_ml"]),
            polarity_index=float(data["polarity_index"]),
            supplier=str(data["supplier"]),
            supplier_tier=int(data["supplier_tier"]),
            application_tags=tuple(str(t) for t in data.get("application_tags", [])),
            valid_from=str(data["valid_from"]),
            valid_until=str(data["valid_until"]),
            start_epoch_sec=int(data["start_epoch_sec"]),
            end_epoch_sec=int(data["end_epoch_sec"]),
            field_lengths={str(k): int(v) for k, v in data["field_lengths"].items()},
            attribute_vector=tuple(float(x) for x in data["attribute_vector"]),
        )


@dataclass(frozen=True)
class InvertedDeltaSegment:
    """单次批次增量变更产出的倒排增量段。"""

    segment_id: str
    reference_timestamp: str
    documents: dict[str, IndexedReagentDocument]
    deleted_lot_ids: tuple[str, ...]
    postings: dict[str, tuple[PostingEntry, ...]]
    field_length_sums: dict[str, int]
    segment_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "reference_timestamp": self.reference_timestamp,
            "documents": {k: v.to_dict() for k, v in self.documents.items()},
            "deleted_lot_ids": list(self.deleted_lot_ids),
            "postings": {
                term: [entry.to_dict() for entry in entries]
                for term, entries in self.postings.items()
            },
            "field_length_sums": dict(self.field_length_sums),
            "segment_digest": self.segment_digest,
        }


@dataclass(frozen=True)
class DeltaBuildSummary:
    """增量段构建统计摘要。"""

    segment_id: str
    upserted_lots: int
    deleted_lots: int
    unique_terms: int
    vector_dimensions: int
    segment_digest: str

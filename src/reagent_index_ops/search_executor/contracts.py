"""M6 混合多路检索、异构融合与安全评测指标数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EmptyStateCode(str, Enum):
    """检索返回状态与显式空态码（TRAP-43）。"""

    OK = "OK"
    EMPTY_POST_RECALL = "EMPTY_POST_RECALL"
    EMPTY_EXPIRED_WINDOW = "EMPTY_EXPIRED_WINDOW"
    EMPTY_NO_MATCH = "EMPTY_NO_MATCH"
    EMPTY_NO_ACTIVE_GENERATION = "EMPTY_NO_ACTIVE_GENERATION"


@dataclass(frozen=True)
class SearchRequest:
    """科研试剂批次混合检索请求契约。"""

    query: str
    top_k: int = 5
    query_time: str = "2026-06-15T00:00:00Z"
    attribute_profile: dict[str, Any] | None = None
    min_purity_pct: float | None = None
    required_grade: str | None = None
    relevant_lot_ids: tuple[str, ...] = ()
    bm25_scale: float = 1.0
    vector_scale: float = 1.0
    use_cache: bool = True

    def signature_payload(self) -> dict[str, Any]:
        return {
            "query": self.query.strip(),
            "top_k": int(self.top_k),
            "query_time": self.query_time,
            "attribute_profile": self.attribute_profile,
            "min_purity_pct": self.min_purity_pct,
            "required_grade": self.required_grade,
            "relevant_lot_ids": sorted(self.relevant_lot_ids),
        }


@dataclass(frozen=True)
class SearchHit:
    """单条试剂批次命中结果及多路打分明细。"""

    rank: int
    lot_id: str
    reagent_code: str
    cas_no: str
    reagent_name: str
    grade: str
    purity_pct: float
    supplier: str
    valid_from: str
    valid_until: str
    bm25_score: float
    vector_cosine: float
    fused_score: float
    softmax_prob: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "lot_id": self.lot_id,
            "reagent_code": self.reagent_code,
            "cas_no": self.cas_no,
            "reagent_name": self.reagent_name,
            "grade": self.grade,
            "purity_pct": self.purity_pct,
            "supplier": self.supplier,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "bm25_score": self.bm25_score,
            "vector_cosine": self.vector_cosine,
            "fused_score": self.fused_score,
            "softmax_prob": self.softmax_prob,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SearchHit:
        return cls(
            rank=int(data["rank"]),
            lot_id=str(data["lot_id"]),
            reagent_code=str(data["reagent_code"]),
            cas_no=str(data["cas_no"]),
            reagent_name=str(data["reagent_name"]),
            grade=str(data["grade"]),
            purity_pct=float(data["purity_pct"]),
            supplier=str(data["supplier"]),
            valid_from=str(data["valid_from"]),
            valid_until=str(data["valid_until"]),
            bm25_score=float(data["bm25_score"]),
            vector_cosine=float(data["vector_cosine"]),
            fused_score=float(data["fused_score"]),
            softmax_prob=float(data["softmax_prob"]),
        )


@dataclass(frozen=True)
class EvaluationMetrics:
    """防 0/0 崩溃的安全检索评测指标（TRAP-43）。"""

    precision_at_k: float
    recall_at_k: float
    ndcg_at_k: float
    mrr: float
    evaluated_k: int
    relevant_count: int
    undefined_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "precision_at_k": self.precision_at_k,
            "recall_at_k": self.recall_at_k,
            "ndcg_at_k": self.ndcg_at_k,
            "mrr": self.mrr,
            "evaluated_k": self.evaluated_k,
            "relevant_count": self.relevant_count,
            "undefined_reason": self.undefined_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvaluationMetrics:
        return cls(
            precision_at_k=float(data["precision_at_k"]),
            recall_at_k=float(data["recall_at_k"]),
            ndcg_at_k=float(data["ndcg_at_k"]),
            mrr=float(data["mrr"]),
            evaluated_k=int(data["evaluated_k"]),
            relevant_count=int(data["relevant_count"]),
            undefined_reason=data.get("undefined_reason"),
        )


@dataclass(frozen=True)
class SearchResponse:
    """单条检索响应对象。"""

    query: str
    generation_id: str | None
    cache_fingerprint: str
    cache_hit: bool
    empty_state_code: EmptyStateCode
    suppressed_by_tombstone: int
    suppressed_by_expiry: int
    hits: tuple[SearchHit, ...]
    metrics: EvaluationMetrics

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "generation_id": self.generation_id,
            "cache_fingerprint": self.cache_fingerprint,
            "cache_hit": self.cache_hit,
            "empty_state_code": self.empty_state_code.value,
            "suppressed_by_tombstone": self.suppressed_by_tombstone,
            "suppressed_by_expiry": self.suppressed_by_expiry,
            "hit_count": len(self.hits),
            "hits": [item.to_dict() for item in self.hits],
            "metrics": self.metrics.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], cache_hit: bool) -> SearchResponse:
        return cls(
            query=str(data["query"]),
            generation_id=data.get("generation_id"),
            cache_fingerprint=str(data["cache_fingerprint"]),
            cache_hit=cache_hit,
            empty_state_code=EmptyStateCode(str(data["empty_state_code"])),
            suppressed_by_tombstone=int(data["suppressed_by_tombstone"]),
            suppressed_by_expiry=int(data["suppressed_by_expiry"]),
            hits=tuple(SearchHit.from_dict(item) for item in data.get("hits", [])),
            metrics=EvaluationMetrics.from_dict(data["metrics"]),
        )


@dataclass(frozen=True)
class BatchSearchResponse:
    """批量拼批检索响应对象，每条结果与单独执行严格保持批不变性（TRAP-53）。"""

    generation_id: str | None
    cache_fingerprint: str
    results: tuple[SearchResponse, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "cache_fingerprint": self.cache_fingerprint,
            "batch_size": len(self.results),
            "results": [item.to_dict() for item in self.results],
        }

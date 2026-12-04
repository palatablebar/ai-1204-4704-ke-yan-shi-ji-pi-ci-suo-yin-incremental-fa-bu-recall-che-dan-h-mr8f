"""M6 混合多路检索执行服务门面。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.core.index_catalog import IndexCatalog, canonical_digest
from reagent_index_ops.epoch_switcher.contracts import ActiveEpochDescriptor
from reagent_index_ops.inverted_delta.service import InvertedDeltaService

from .contracts import (
    BatchSearchResponse,
    EmptyStateCode,
    EvaluationMetrics,
    SearchRequest,
    SearchResponse,
)
from .hybrid_ranker import (
    compute_safe_ir_metrics,
    fuse_heterogeneous_scores,
    parse_query_epoch_sec,
    rank_candidates_for_query,
    stable_logsumexp,
    stable_softmax,
)


class SearchExecutorService:
    """绑定激活世代与墓碑指纹的多路混合检索服务（TRAP-31/43/50/53/54）。"""

    def __init__(
        self,
        catalog: IndexCatalog,
        delta_service: InvertedDeltaService | None = None,
    ) -> None:
        self.catalog = catalog
        self.delta_service = delta_service or InvertedDeltaService()

    def _compute_fingerprint(self, generation_id: str | None, tombstone_digest: str, policy_digest: str) -> str:
        return canonical_digest(
            {
                "generation_id": generation_id or "NONE",
                "tombstone_digest": tombstone_digest,
                "policy_digest": policy_digest,
            }
        )[:24]

    def execute_query(self, request: SearchRequest) -> SearchResponse:
        """在当前激活世代上执行单条检索，自动绑定世代+墓碑+策略缓存键（TRAP-54）。"""
        state = self.catalog.get_state()
        fingerprint = self._compute_fingerprint(
            state.active_generation_id, state.tombstone_digest, state.policy_digest
        )
        if not state.active_generation_id:
            metrics = compute_safe_ir_metrics([], set(request.relevant_lot_ids), request.top_k)
            return SearchResponse(
                query=request.query,
                generation_id=None,
                cache_fingerprint=fingerprint,
                cache_hit=False,
                empty_state_code=EmptyStateCode.EMPTY_NO_ACTIVE_GENERATION,
                suppressed_by_tombstone=0,
                suppressed_by_expiry=0,
                hits=(),
                metrics=metrics,
            )

        cache_enabled = bool(self.catalog.policy.get("cache", {}).get("enabled", True))
        use_cache = (
            cache_enabled
            and request.use_cache
            and abs(request.bm25_scale - 1.0) < 1e-12
            and abs(request.vector_scale - 1.0) < 1e-12
        )
        query_sig = canonical_digest(request.signature_payload())

        if use_cache:
            cached = self.catalog.get_cached_query(
                generation_id=state.active_generation_id,
                tombstone_digest=state.tombstone_digest,
                policy_digest=state.policy_digest,
                query_signature=query_sig,
            )
            if cached is not None:
                return SearchResponse.from_dict(cached, cache_hit=True)

        active_gen = self.catalog.get_generation(state.active_generation_id)
        if active_gen is None:
            metrics = compute_safe_ir_metrics([], set(request.relevant_lot_ids), request.top_k)
            return SearchResponse(
                query=request.query,
                generation_id=state.active_generation_id,
                cache_fingerprint=fingerprint,
                cache_hit=False,
                empty_state_code=EmptyStateCode.EMPTY_NO_ACTIVE_GENERATION,
                suppressed_by_tombstone=0,
                suppressed_by_expiry=0,
                hits=(),
                metrics=metrics,
            )

        tombstone_lots = {str(r["lot_id"]) for r in self.catalog.list_active_tombstones()}
        response = self._evaluate_against_snapshot(
            request=request,
            generation_id=state.active_generation_id,
            snapshot=active_gen["snapshot"],
            tombstone_lots=tombstone_lots,
            fingerprint=fingerprint,
        )

        if use_cache:
            self.catalog.put_cached_query(
                generation_id=state.active_generation_id,
                tombstone_digest=state.tombstone_digest,
                policy_digest=state.policy_digest,
                query_signature=query_sig,
                response_payload=response.to_dict(),
            )
        return response

    def _evaluate_against_snapshot(
        self,
        request: SearchRequest,
        generation_id: str,
        snapshot: dict[str, Any],
        tombstone_lots: set[str],
        fingerprint: str,
    ) -> SearchResponse:
        query_tokens = self.delta_service.tokenize_query(request.query)
        query_vec = self.delta_service.build_query_vector(request.attribute_profile)
        query_epoch = parse_query_epoch_sec(request.query_time)

        empty_code, hits, suppressed_tomb, suppressed_exp = rank_candidates_for_query(
            snapshot=snapshot,
            query_tokens=query_tokens,
            query_vector=query_vec,
            query_epoch_sec=query_epoch,
            active_tombstone_lots=tombstone_lots,
            policy=self.catalog.policy,
            top_k=request.top_k,
            min_purity_pct=request.min_purity_pct,
            required_grade=request.required_grade,
            bm25_scale=request.bm25_scale,
            vector_scale=request.vector_scale,
        )
        metrics = compute_safe_ir_metrics(
            ranked_lot_ids=[hit.lot_id for hit in hits],
            relevant_lot_ids=set(request.relevant_lot_ids),
            top_k=request.top_k,
        )
        return SearchResponse(
            query=request.query,
            generation_id=generation_id,
            cache_fingerprint=fingerprint,
            cache_hit=False,
            empty_state_code=empty_code,
            suppressed_by_tombstone=suppressed_tomb,
            suppressed_by_expiry=suppressed_exp,
            hits=hits,
            metrics=metrics,
        )

    def execute_batch(self, requests: list[SearchRequest]) -> BatchSearchResponse:
        """批量拼批执行检索，保证单条与拼批输出严格一致（TRAP-53 批不变性）。"""
        state = self.catalog.get_state()
        fingerprint = self._compute_fingerprint(
            state.active_generation_id, state.tombstone_digest, state.policy_digest
        )
        if not state.active_generation_id:
            empty_results = tuple(
                self.execute_query(req) for req in requests
            )
            return BatchSearchResponse(
                generation_id=None,
                cache_fingerprint=fingerprint,
                results=empty_results,
            )

        active_gen = self.catalog.get_generation(state.active_generation_id)
        if active_gen is None:
            empty_results = tuple(self.execute_query(req) for req in requests)
            return BatchSearchResponse(
                generation_id=state.active_generation_id,
                cache_fingerprint=fingerprint,
                results=empty_results,
            )

        snapshot = active_gen["snapshot"]
        tombstone_lots = {str(r["lot_id"]) for r in self.catalog.list_active_tombstones()}
        results: list[SearchResponse] = []
        for req in requests:
            resp = self._evaluate_against_snapshot(
                request=req,
                generation_id=state.active_generation_id,
                snapshot=snapshot,
                tombstone_lots=tombstone_lots,
                fingerprint=fingerprint,
            )
            results.append(resp)

        return BatchSearchResponse(
            generation_id=state.active_generation_id,
            cache_fingerprint=fingerprint,
            results=tuple(results),
        )

    def verify_epoch_alignment(self, descriptor: ActiveEpochDescriptor) -> bool:
        """校验检索服务看到的缓存指纹与 M5 切换器声明的激活世代指纹一致。"""
        state = self.catalog.get_state()
        current_fp = self._compute_fingerprint(
            state.active_generation_id, state.tombstone_digest, state.policy_digest
        )
        return (
            state.active_generation_id == descriptor.active_generation_id
            and current_fp == descriptor.cache_fingerprint
        )

    def score_softmax(self, logits: list[float], temperature: float = 1.0) -> list[float]:
        """公开数值稳定 Softmax 入口（TRAP-31）。"""
        return stable_softmax(logits, temperature=temperature)

    def score_logsumexp(self, logits: list[float], temperature: float = 1.0) -> float:
        """公开数值稳定 LogSumExp 入口（TRAP-31）。"""
        return stable_logsumexp(logits, temperature=temperature)

    def fuse_channels(
        self,
        bm25_scores: dict[str, float],
        vector_scores: dict[str, float],
    ) -> dict[str, float]:
        """公开异构多路尺度不变融合入口（TRAP-50）。"""
        fusion_cfg = self.catalog.policy.get("fusion", {})
        return fuse_heterogeneous_scores(
            bm25_scores=bm25_scores,
            vector_scores=vector_scores,
            bm25_weight=float(fusion_cfg.get("bm25_weight", 0.62)),
            vector_weight=float(fusion_cfg.get("vector_weight", 0.38)),
            rrf_k=int(fusion_cfg.get("rrf_k", 30)),
        )

    def evaluate_metrics(
        self,
        ranked_lot_ids: list[str],
        relevant_lot_ids: set[str],
        top_k: int,
    ) -> EvaluationMetrics:
        """公开空态安全检索指标计算入口（TRAP-43）。"""
        return compute_safe_ir_metrics(ranked_lot_ids, relevant_lot_ids, top_k)

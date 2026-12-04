"""线上世代完整性校验、缓存指纹派生与切换控制引擎（TRAP-54）。"""

from __future__ import annotations

from typing import Any

from reagent_index_ops.core.index_catalog import IndexStateRecord, canonical_digest

from .contracts import ActiveEpochDescriptor, EpochVerificationReport


def derive_cache_fingerprint(
    generation_id: str | None,
    tombstone_digest: str,
    policy_digest: str,
) -> str:
    """派生与世代、墓碑集及融合策略强绑定的缓存版本指纹（TRAP-54）。"""
    return canonical_digest(
        {
            "generation_id": generation_id or "NONE",
            "tombstone_digest": tombstone_digest,
            "policy_digest": policy_digest,
        }
    )[:24]


def verify_generation_integrity(
    generation_record: dict[str, Any] | None,
    target_generation_id: str,
    active_tombstone_lots: set[str],
) -> EpochVerificationReport:
    """在执行切换或回滚前核验目标世代存在性、快照 SHA-256 摘要以及墓碑污染情况。"""
    if generation_record is None:
        return EpochVerificationReport(
            target_generation_id=target_generation_id,
            exists=False,
            digest_valid=False,
            doc_count=0,
            contaminated_lot_ids=(),
            safe_for_traffic=False,
            message=f"目标世代 {target_generation_id} 不存在",
        )

    snapshot = generation_record["snapshot"]
    recomputed = canonical_digest(snapshot)
    stored_digest = str(generation_record["manifest_digest"])
    digest_valid = recomputed == stored_digest

    docs: dict[str, Any] = snapshot.get("documents", {})
    contaminated = tuple(sorted(lid for lid in active_tombstone_lots if lid in docs))
    safe = digest_valid and len(docs) >= 0

    if not digest_valid:
        msg = f"世代 {target_generation_id} 快照校验和不匹配，拒绝切流"
    elif contaminated:
        msg = (
            f"世代 {target_generation_id} 快照完整，包含 {len(contaminated)} 个已撤单批次，"
            "切流后将由实时墓碑过滤屏蔽"
        )
    else:
        msg = f"世代 {target_generation_id} 快照完整且无撤单批次污染，可安全承载查询"

    return EpochVerificationReport(
        target_generation_id=target_generation_id,
        exists=True,
        digest_valid=digest_valid,
        doc_count=len(docs),
        contaminated_lot_ids=contaminated,
        safe_for_traffic=safe,
        message=msg,
    )


def build_epoch_descriptor(
    state: IndexStateRecord,
    active_generation: dict[str, Any] | None,
    active_tombstone_count: int,
) -> ActiveEpochDescriptor:
    """装配当前线上激活世代描述符与缓存指纹。"""
    doc_count = (
        len(active_generation["snapshot"].get("documents", {}))
        if active_generation is not None
        else 0
    )
    fingerprint = derive_cache_fingerprint(
        generation_id=state.active_generation_id,
        tombstone_digest=state.tombstone_digest,
        policy_digest=state.policy_digest,
    )
    return ActiveEpochDescriptor(
        active_generation_id=state.active_generation_id,
        lock_version=state.lock_version,
        epoch_revision=state.epoch_revision,
        tombstone_digest=state.tombstone_digest,
        policy_digest=state.policy_digest,
        cache_fingerprint=fingerprint,
        active_doc_count=doc_count,
        active_tombstone_count=active_tombstone_count,
        updated_at=state.updated_at,
    )

"""问题批次撤单墓碑构建、影响范围扫描与回滚目标世代计算引擎。"""

from __future__ import annotations

import hashlib
from typing import Any

from .contracts import (
    RecallImpactReport,
    RevocationTombstone,
    RollbackStrategy,
    RollbackTargetPlan,
)


def build_tombstone_records(
    target_lot_ids: list[str],
    lot_metadata: dict[str, dict[str, Any]],
    reason: str,
    severity: str,
    revoked_at: str,
) -> tuple[RevocationTombstone, ...]:
    """为每个被召回批次生成确定性墓碑实体，补齐历史索引中的 CAS 号与试剂编码。"""
    tombstones: list[RevocationTombstone] = []
    seen: set[str] = set()
    norm_severity = severity.strip().upper() or "HIGH"
    clean_reason = reason.strip() or "紧急质检召回撤单"

    for raw_id in target_lot_ids:
        lot_id = str(raw_id).strip()
        if not lot_id or lot_id in seen:
            continue
        seen.add(lot_id)
        meta = lot_metadata.get(lot_id, {})
        cas_no = str(meta.get("cas_no", "UNKNOWN"))
        reagent_code = str(meta.get("reagent_code", "UNKNOWN"))
        key_hash = hashlib.sha256(f"{lot_id}|{revoked_at}".encode("utf-8")).hexdigest()[:12]
        tombstones.append(
            RevocationTombstone(
                tombstone_id=f"TMB-{key_hash}",
                lot_id=lot_id,
                cas_no=cas_no,
                reagent_code=reagent_code,
                reason=clean_reason,
                severity=norm_severity,
                revoked_at=revoked_at,
            )
        )
    return tuple(tombstones)


def scan_recall_impact(
    generations: list[dict[str, Any]],
    active_generation_id: str | None,
    newly_recalled_lots: set[str],
    all_active_tombstone_lots: set[str],
) -> RecallImpactReport:
    """扫描所有已提交世代，计算被召回批次波及的世代、试剂编码以及清空风险。"""
    affected_gens: list[str] = []
    affected_codes: set[str] = set()
    affected_cas: set[str] = set()
    active_docs: dict[str, dict[str, Any]] = {}

    for gen in generations:
        gen_id = str(gen["generation_id"])
        docs: dict[str, dict[str, Any]] = gen["snapshot"].get("documents", {})
        if gen_id == active_generation_id:
            active_docs = docs
        hits = [lid for lid in newly_recalled_lots if lid in docs]
        if hits:
            affected_gens.append(gen_id)
            for lid in hits:
                affected_codes.add(str(docs[lid]["reagent_code"]))
                affected_cas.add(str(docs[lid]["cas_no"]))

    active_affected = active_generation_id in affected_gens if active_generation_id else False
    remaining_active = 0
    code_surviving_counts: dict[str, int] = {code: 0 for code in affected_codes}
    for lid, doc in active_docs.items():
        if lid in all_active_tombstone_lots:
            continue
        remaining_active += 1
        code = str(doc["reagent_code"])
        if code in code_surviving_counts:
            code_surviving_counts[code] += 1

    depleted = sorted(code for code, cnt in code_surviving_counts.items() if cnt == 0)
    return RecallImpactReport(
        recalled_lot_ids=tuple(sorted(newly_recalled_lots)),
        affected_generations=tuple(affected_gens),
        affected_reagent_codes=tuple(sorted(affected_codes)),
        affected_cas_numbers=tuple(sorted(affected_cas)),
        active_generation_affected=active_affected,
        depleted_reagent_codes=tuple(depleted),
        remaining_active_docs=remaining_active,
    )


def compute_rollback_target(
    generations: list[dict[str, Any]],
    active_generation_id: str | None,
    all_active_tombstone_lots: set[str],
) -> RollbackTargetPlan:
    """从最新历史世代倒序回溯，寻找不含任何撤单批次的最新安全回滚目标世代。"""
    if not active_generation_id or not generations:
        return RollbackTargetPlan(
            strategy=RollbackStrategy.NO_ACTIVE_GENERATION,
            current_generation_id=active_generation_id,
            recommended_generation_id=None,
            scanned_generations=len(generations),
            clean_candidates=(),
            rationale="当前尚未激活任何索引世代，无需执行回滚切换",
        )

    ordered_desc = sorted(generations, key=lambda g: int(g["seq_num"]), reverse=True)
    clean_candidates: list[str] = []
    for gen in ordered_desc:
        gen_id = str(gen["generation_id"])
        docs = gen["snapshot"].get("documents", {})
        contaminated = any(lid in docs for lid in all_active_tombstone_lots)
        if not contaminated:
            clean_candidates.append(gen_id)

    if clean_candidates:
        best = clean_candidates[0]
        if best == active_generation_id:
            return RollbackTargetPlan(
                strategy=RollbackStrategy.TOMBSTONE_FILTER_IN_PLACE,
                current_generation_id=active_generation_id,
                recommended_generation_id=active_generation_id,
                scanned_generations=len(ordered_desc),
                clean_candidates=tuple(clean_candidates),
                rationale=f"当前激活世代 {active_generation_id} 不含被召回批次，保持现状并保留墓碑防护",
            )
        return RollbackTargetPlan(
            strategy=RollbackStrategy.ROLLBACK_TO_CLEAN_GENERATION,
            current_generation_id=active_generation_id,
            recommended_generation_id=best,
            scanned_generations=len(ordered_desc),
            clean_candidates=tuple(clean_candidates),
            rationale=(
                f"当前激活世代 {active_generation_id} 已被问题批次污染，建议原子回滚至最新洁净世代 {best}"
            ),
        )

    return RollbackTargetPlan(
        strategy=RollbackStrategy.TOMBSTONE_FILTER_IN_PLACE,
        current_generation_id=active_generation_id,
        recommended_generation_id=active_generation_id,
        scanned_generations=len(ordered_desc),
        clean_candidates=(),
        rationale=(
            f"全部 {len(ordered_desc)} 个历史世代均包含被召回批次，采用墓碑原地屏蔽策略并在后续提交净化世代"
        ),
    )

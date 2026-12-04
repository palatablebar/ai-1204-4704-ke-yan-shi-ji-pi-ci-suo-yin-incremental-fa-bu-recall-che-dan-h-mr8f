"""M4 问题批次紧急撤单与回滚目标计算数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class RollbackStrategy(str, Enum):
    """召回撤单后的恢复策略分类。"""

    ROLLBACK_TO_CLEAN_GENERATION = "ROLLBACK_TO_CLEAN_GENERATION"
    TOMBSTONE_FILTER_IN_PLACE = "TOMBSTONE_FILTER_IN_PLACE"
    NO_ACTIVE_GENERATION = "NO_ACTIVE_GENERATION"


@dataclass(frozen=True)
class RevocationTombstone:
    """问题试剂批次撤单墓碑记录。"""

    tombstone_id: str
    lot_id: str
    cas_no: str
    reagent_code: str
    reason: str
    severity: str
    revoked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tombstone_id": self.tombstone_id,
            "lot_id": self.lot_id,
            "cas_no": self.cas_no,
            "reagent_code": self.reagent_code,
            "reason": self.reason,
            "severity": self.severity,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class RecallImpactReport:
    """问题批次召回影响面扫描报告。"""

    recalled_lot_ids: tuple[str, ...]
    affected_generations: tuple[str, ...]
    affected_reagent_codes: tuple[str, ...]
    affected_cas_numbers: tuple[str, ...]
    active_generation_affected: bool
    depleted_reagent_codes: tuple[str, ...]
    remaining_active_docs: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "recalled_lot_ids": list(self.recalled_lot_ids),
            "affected_generations": list(self.affected_generations),
            "affected_reagent_codes": list(self.affected_reagent_codes),
            "affected_cas_numbers": list(self.affected_cas_numbers),
            "active_generation_affected": self.active_generation_affected,
            "depleted_reagent_codes": list(self.depleted_reagent_codes),
            "remaining_active_docs": self.remaining_active_docs,
        }


@dataclass(frozen=True)
class RollbackTargetPlan:
    """基于历史世代干净度计算的安全回滚目标方案。"""

    strategy: RollbackStrategy
    current_generation_id: str | None
    recommended_generation_id: str | None
    scanned_generations: int
    clean_candidates: tuple[str, ...]
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy.value,
            "current_generation_id": self.current_generation_id,
            "recommended_generation_id": self.recommended_generation_id,
            "scanned_generations": self.scanned_generations,
            "clean_candidates": list(self.clean_candidates),
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class RevocationExecutionResult:
    """紧急撤单执行完整返回单。"""

    tombstones: tuple[RevocationTombstone, ...]
    new_tombstone_digest: str
    purged_cache_entries: int
    impact: RecallImpactReport
    rollback_plan: RollbackTargetPlan

    def to_dict(self) -> dict[str, Any]:
        return {
            "tombstones": [t.to_dict() for t in self.tombstones],
            "new_tombstone_digest": self.new_tombstone_digest,
            "purged_cache_entries": self.purged_cache_entries,
            "impact": self.impact.to_dict(),
            "rollback_plan": self.rollback_plan.to_dict(),
        }

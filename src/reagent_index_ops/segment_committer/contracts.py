"""M3 索引世代原子提交与生效窗校验数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class WindowOverlapConflictError(ValueError):
    """生效时间窗存在重叠冲突且策略禁止带冲突发布（TRAP-25）。"""

    def __init__(self, findings: tuple[WindowOverlapFinding, ...]) -> None:
        self.findings = findings
        summary = ", ".join(
            f"{item.reagent_code}({item.lot_a}<->{item.lot_b})" for item in findings[:4]
        )
        super().__init__(f"检测到 {len(findings)} 处生效时间窗重叠冲突：{summary}")


@dataclass(frozen=True)
class WindowOverlapFinding:
    """同一试剂编码与 CAS 号在多批次间的生效时间窗重叠记录（TRAP-25）。"""

    reagent_code: str
    cas_no: str
    lot_a: str
    lot_b: str
    overlap_start: str
    overlap_end: str
    overlap_hours: float
    severity: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reagent_code": self.reagent_code,
            "cas_no": self.cas_no,
            "lot_a": self.lot_a,
            "lot_b": self.lot_b,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
            "overlap_hours": self.overlap_hours,
            "severity": self.severity,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WindowOverlapFinding:
        return cls(
            reagent_code=str(data["reagent_code"]),
            cas_no=str(data["cas_no"]),
            lot_a=str(data["lot_a"]),
            lot_b=str(data["lot_b"]),
            overlap_start=str(data["overlap_start"]),
            overlap_end=str(data["overlap_end"]),
            overlap_hours=float(data["overlap_hours"]),
            severity=str(data["severity"]),
        )


@dataclass(frozen=True)
class GenerationManifest:
    """索引世代元信息清单。"""

    generation_id: str
    seq_num: int
    parent_generation_id: str | None
    segment_id: str
    doc_count: int
    manifest_digest: str
    overlaps: tuple[WindowOverlapFinding, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "seq_num": self.seq_num,
            "parent_generation_id": self.parent_generation_id,
            "segment_id": self.segment_id,
            "doc_count": self.doc_count,
            "manifest_digest": self.manifest_digest,
            "overlaps": [item.to_dict() for item in self.overlaps],
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CommitReceipt:
    """单次索引世代提交回执。"""

    committed: bool
    generation_id: str | None
    parent_generation_id: str | None
    segment_id: str
    lock_version: int
    epoch_revision: int
    doc_count: int
    activated: bool
    overlaps: tuple[WindowOverlapFinding, ...]
    rejection_code: str | None = None
    rejection_reason: str | None = None
    suppressed_tombstone_lots: tuple[str, ...] = ()
    journal_seq_no: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "committed": self.committed,
            "generation_id": self.generation_id,
            "parent_generation_id": self.parent_generation_id,
            "segment_id": self.segment_id,
            "lock_version": self.lock_version,
            "epoch_revision": self.epoch_revision,
            "doc_count": self.doc_count,
            "activated": self.activated,
            "overlap_count": len(self.overlaps),
            "overlaps": [item.to_dict() for item in self.overlaps],
            "rejection_code": self.rejection_code,
            "rejection_reason": self.rejection_reason,
            "suppressed_tombstone_lots": list(self.suppressed_tombstone_lots),
            "journal_seq_no": self.journal_seq_no,
        }

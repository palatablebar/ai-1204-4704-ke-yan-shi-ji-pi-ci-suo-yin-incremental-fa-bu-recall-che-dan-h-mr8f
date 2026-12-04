"""M1 试剂批次准入解析数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ReagentGrade(str, Enum):
    """科研试剂标准纯度规格等级。"""

    LCMS = "LCMS"
    HPLC = "HPLC"
    BIO = "BIO"
    ANHYDROUS = "ANHYDROUS"
    GR = "GR"
    AR = "AR"
    CP = "CP"


class LotOperation(str, Enum):
    """批次变更单操作类型。"""

    UPSERT = "UPSERT"
    DELETE = "DELETE"


@dataclass(frozen=True)
class HalfOpenValidityWindow:
    """左闭右开半开有效期区间 [valid_from, valid_until)（TRAP-23）。"""

    valid_from: str
    valid_until: str
    start_epoch_sec: int
    end_epoch_sec: int

    def contains_epoch(self, query_epoch_sec: int) -> bool:
        """半开边界判定：包含起点 valid_from，严格排除终点 valid_until。"""
        return self.start_epoch_sec <= query_epoch_sec < self.end_epoch_sec

    def duration_days(self) -> float:
        return (self.end_epoch_sec - self.start_epoch_sec) / 86400.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "start_epoch_sec": self.start_epoch_sec,
            "end_epoch_sec": self.end_epoch_sec,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HalfOpenValidityWindow:
        return cls(
            valid_from=str(data["valid_from"]),
            valid_until=str(data["valid_until"]),
            start_epoch_sec=int(data["start_epoch_sec"]),
            end_epoch_sec=int(data["end_epoch_sec"]),
        )


@dataclass(frozen=True)
class ValidatedLotRecord:
    """通过 CAS 校验、纯度归一化与半开有效期校验的标准试剂批次记录。"""

    lot_id: str
    reagent_code: str
    cas_no: str
    reagent_name: str
    grade: ReagentGrade
    purity_pct: float
    storage_temp_c: float
    hazard_level: int
    pack_volume_ml: float
    polarity_index: float
    supplier: str
    supplier_tier: int
    application_tags: tuple[str, ...]
    validity: HalfOpenValidityWindow
    operation: LotOperation = LotOperation.UPSERT
    active_at_ingest: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "reagent_code": self.reagent_code,
            "cas_no": self.cas_no,
            "reagent_name": self.reagent_name,
            "grade": self.grade.value,
            "purity_pct": self.purity_pct,
            "storage_temp_c": self.storage_temp_c,
            "hazard_level": self.hazard_level,
            "pack_volume_ml": self.pack_volume_ml,
            "polarity_index": self.polarity_index,
            "supplier": self.supplier,
            "supplier_tier": self.supplier_tier,
            "application_tags": list(self.application_tags),
            "validity": self.validity.to_dict(),
            "operation": self.operation.value,
            "active_at_ingest": self.active_at_ingest,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ValidatedLotRecord:
        return cls(
            lot_id=str(data["lot_id"]),
            reagent_code=str(data["reagent_code"]),
            cas_no=str(data["cas_no"]),
            reagent_name=str(data["reagent_name"]),
            grade=ReagentGrade(str(data["grade"])),
            purity_pct=float(data["purity_pct"]),
            storage_temp_c=float(data["storage_temp_c"]),
            hazard_level=int(data["hazard_level"]),
            pack_volume_ml=float(data["pack_volume_ml"]),
            polarity_index=float(data["polarity_index"]),
            supplier=str(data["supplier"]),
            supplier_tier=int(data["supplier_tier"]),
            application_tags=tuple(str(tag) for tag in data.get("application_tags", [])),
            validity=HalfOpenValidityWindow.from_dict(data["validity"]),
            operation=LotOperation(str(data.get("operation", "UPSERT"))),
            active_at_ingest=bool(data.get("active_at_ingest", True)),
        )


@dataclass(frozen=True)
class RejectedLotRecord:
    """因格式损坏、CAS 校验失败或有效期倒置被隔离降级的脏记录。"""

    index: int
    lot_id: str
    error_code: str
    reason: str
    raw_snippet: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "lot_id": self.lot_id,
            "error_code": self.error_code,
            "reason": self.reason,
            "raw_snippet": dict(self.raw_snippet),
        }


@dataclass(frozen=True)
class BatchIngestionResult:
    """批次变更单准入解析结果摘要。"""

    batch_name: str
    evaluation_time: str
    accepted: tuple[ValidatedLotRecord, ...]
    clipped_inactive: tuple[ValidatedLotRecord, ...]
    rejected: tuple[RejectedLotRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_name": self.batch_name,
            "evaluation_time": self.evaluation_time,
            "accepted_count": len(self.accepted),
            "clipped_inactive_count": len(self.clipped_inactive),
            "rejected_count": len(self.rejected),
            "accepted": [item.to_dict() for item in self.accepted],
            "clipped_inactive": [item.to_dict() for item in self.clipped_inactive],
            "rejected": [item.to_dict() for item in self.rejected],
        }

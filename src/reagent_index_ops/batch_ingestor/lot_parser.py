"""科研试剂批次变更单解析、CAS 校验和验算与半开有效期裁剪引擎。"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

from .contracts import (
    HalfOpenValidityWindow,
    LotOperation,
    ReagentGrade,
    RejectedLotRecord,
    ValidatedLotRecord,
)

CAS_PATTERN = re.compile(r"^\s*(\d{2,7})-(\d{2})-(\d)\s*$")

GRADE_ALIASES: dict[str, ReagentGrade] = {
    "LCMS": ReagentGrade.LCMS,
    "LC-MS": ReagentGrade.LCMS,
    "质谱级": ReagentGrade.LCMS,
    "HPLC": ReagentGrade.HPLC,
    "色谱纯": ReagentGrade.HPLC,
    "色谱级": ReagentGrade.HPLC,
    "BIO": ReagentGrade.BIO,
    "MOLECULAR": ReagentGrade.BIO,
    "分子生物学级": ReagentGrade.BIO,
    "ANHYDROUS": ReagentGrade.ANHYDROUS,
    "超干": ReagentGrade.ANHYDROUS,
    "无水": ReagentGrade.ANHYDROUS,
    "GR": ReagentGrade.GR,
    "优级纯": ReagentGrade.GR,
    "AR": ReagentGrade.AR,
    "分析纯": ReagentGrade.AR,
    "CP": ReagentGrade.CP,
    "化学纯": ReagentGrade.CP,
}


def verify_cas_number(cas_no: str) -> tuple[bool, str]:
    """按国际化学文摘社（CAS）标准公式校验 CAS 号格式与末位校验和。"""
    if not isinstance(cas_no, str):
        return False, ""
    match = CAS_PATTERN.match(cas_no)
    if not match:
        return False, ""
    part_a, part_b, check_str = match.groups()
    normalized = f"{int(part_a)}-{part_b}-{check_str}"
    body_digits = f"{int(part_a)}{part_b}"
    checksum = sum(
        (idx + 1) * int(ch) for idx, ch in enumerate(reversed(body_digits))
    ) % 10
    if checksum != int(check_str):
        return False, normalized
    return True, normalized


def parse_iso_utc_epoch(timestamp: str) -> tuple[int, str]:
    """解析 ISO-8601 时间戳为整数 UTC 秒与规范化 Z 格式字符串。"""
    if not isinstance(timestamp, str) or not timestamp.strip():
        raise ValueError("时间戳不能为空")
    cleaned = timestamp.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    normalized = dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return int(dt.timestamp()), normalized


def build_half_open_window(valid_from: str, valid_until: str) -> HalfOpenValidityWindow:
    """构建并验证左闭右开有效期 [valid_from, valid_until)（TRAP-23）。"""
    start_sec, norm_start = parse_iso_utc_epoch(valid_from)
    end_sec, norm_end = parse_iso_utc_epoch(valid_until)
    if start_sec >= end_sec:
        raise ValueError(
            f"半开有效期区间非法：valid_from ({norm_start}) 必须严格早于 valid_until ({norm_end})"
        )
    return HalfOpenValidityWindow(
        valid_from=norm_start,
        valid_until=norm_end,
        start_epoch_sec=start_sec,
        end_epoch_sec=end_sec,
    )


def is_lot_active_at(window: HalfOpenValidityWindow, query_time: str) -> bool:
    """判断指定查询时刻是否落在半开区间 [valid_from, valid_until) 内（TRAP-23）。"""
    query_epoch, _ = parse_iso_utc_epoch(query_time)
    return window.contains_epoch(query_epoch)


def normalize_grade(raw_grade: Any) -> ReagentGrade:
    """将中英文纯度规格别称归一化为标准枚举值。"""
    if not isinstance(raw_grade, str) or not raw_grade.strip():
        raise ValueError("纯度规格 grade 缺失")
    key = raw_grade.strip().upper()
    if key in GRADE_ALIASES:
        return GRADE_ALIASES[key]
    raw_trimmed = raw_grade.strip()
    if raw_trimmed in GRADE_ALIASES:
        return GRADE_ALIASES[raw_trimmed]
    raise ValueError(f"不支持的试剂纯度规格：{raw_grade}")


def parse_finite_float(value: Any, field_name: str, low: float, high: float, inclusive_low: bool = True) -> float:
    """解析有限浮点数并拒绝 NaN/Inf 与越界数值。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"字段 {field_name} 缺少有效数值")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"字段 {field_name} 无法解析为浮点数：{value}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"字段 {field_name} 含非法非有限值（NaN/Inf）")
    low_ok = parsed >= low if inclusive_low else parsed > low
    if not low_ok or parsed > high:
        raise ValueError(f"字段 {field_name}={parsed} 超出允许区间 [{low}, {high}]")
    return round(parsed, 6)


def parse_single_lot(
    raw: Any,
    index: int,
    evaluation_epoch_sec: int,
) -> tuple[ValidatedLotRecord | None, RejectedLotRecord | None]:
    """解析并校验单条试剂批次记录，异常记录返回结构化隔离对象。"""
    if not isinstance(raw, dict):
        return None, RejectedLotRecord(
            index=index,
            lot_id=f"ROW-{index}",
            error_code="INVALID_RECORD_TYPE",
            reason="批次记录必须为 JSON 对象",
            raw_snippet={},
        )

    lot_id = str(raw.get("lot_id", "")).strip()
    if not lot_id:
        return None, RejectedLotRecord(
            index=index,
            lot_id=f"ROW-{index}",
            error_code="MISSING_LOT_ID",
            reason="缺少必填批次号 lot_id",
            raw_snippet={"reagent_code": raw.get("reagent_code")},
        )

    reagent_code = str(raw.get("reagent_code", "")).strip()
    reagent_name = str(raw.get("reagent_name", "")).strip()
    supplier = str(raw.get("supplier", "")).strip()
    if not reagent_code or not reagent_name or not supplier:
        return None, RejectedLotRecord(
            index=index,
            lot_id=lot_id,
            error_code="MISSING_REQUIRED_FIELD",
            reason="reagent_code / reagent_name / supplier 均不能为空",
            raw_snippet={"lot_id": lot_id, "reagent_code": reagent_code},
        )

    cas_ok, normalized_cas = verify_cas_number(str(raw.get("cas_no", "")))
    if not cas_ok:
        return None, RejectedLotRecord(
            index=index,
            lot_id=lot_id,
            error_code="INVALID_CAS_CHECKSUM",
            reason=f"CAS 号格式或校验和无效：{raw.get('cas_no')}",
            raw_snippet={"lot_id": lot_id, "cas_no": raw.get("cas_no")},
        )

    try:
        grade = normalize_grade(raw.get("grade"))
        purity_pct = parse_finite_float(
            raw.get("purity_pct"), "purity_pct", low=0.0, high=100.0, inclusive_low=False
        )
        storage_temp_c = parse_finite_float(
            raw.get("storage_temp_c"), "storage_temp_c", low=-196.0, high=45.0
        )
        pack_volume_ml = parse_finite_float(
            raw.get("pack_volume_ml"), "pack_volume_ml", low=0.0, high=1_000_000.0, inclusive_low=False
        )
        polarity_index = parse_finite_float(
            raw.get("polarity_index", 5.0), "polarity_index", low=0.0, high=10.2
        )
        raw_hazard = raw.get("hazard_level")
        if isinstance(raw_hazard, bool) or raw_hazard is None:
            raise ValueError("缺少危化品等级 hazard_level")
        hazard_level = int(raw_hazard)
        if not 0 <= hazard_level <= 4:
            raise ValueError(f"hazard_level={hazard_level} 超出 [0, 4]")

        raw_tier = raw.get("supplier_tier", 2)
        if isinstance(raw_tier, bool):
            raise ValueError("supplier_tier 非法布尔值")
        supplier_tier = int(raw_tier)
        if not 1 <= supplier_tier <= 3:
            raise ValueError(f"supplier_tier={supplier_tier} 超出 [1, 3]")

        validity = build_half_open_window(
            str(raw.get("valid_from", "")), str(raw.get("valid_until", ""))
        )
        raw_op = str(raw.get("operation", "UPSERT")).strip().upper()
        operation = LotOperation(raw_op)
    except ValueError as exc:
        code = "INVALID_VALIDITY_WINDOW" if "有效期" in str(exc) or "时间戳" in str(exc) else "INVALID_ATTRIBUTE"
        return None, RejectedLotRecord(
            index=index,
            lot_id=lot_id,
            error_code=code,
            reason=str(exc),
            raw_snippet={"lot_id": lot_id, "cas_no": normalized_cas},
        )

    raw_tags = raw.get("application_tags", [])
    if isinstance(raw_tags, str):
        tags = tuple(tag.strip() for tag in re.split(r"[,，;；\s]+", raw_tags) if tag.strip())
    elif isinstance(raw_tags, list):
        tags = tuple(str(tag).strip() for tag in raw_tags if str(tag).strip())
    else:
        tags = ()

    active_at_ingest = validity.contains_epoch(evaluation_epoch_sec)
    record = ValidatedLotRecord(
        lot_id=lot_id,
        reagent_code=reagent_code,
        cas_no=normalized_cas,
        reagent_name=reagent_name,
        grade=grade,
        purity_pct=purity_pct,
        storage_temp_c=storage_temp_c,
        hazard_level=hazard_level,
        pack_volume_ml=pack_volume_ml,
        polarity_index=polarity_index,
        supplier=supplier,
        supplier_tier=supplier_tier,
        application_tags=tags,
        validity=validity,
        operation=operation,
        active_at_ingest=active_at_ingest,
    )
    return record, None

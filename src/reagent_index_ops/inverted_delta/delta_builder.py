"""增量倒排段构建、化学词项归一化与 8 维轻量属性向量编码引擎。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

from reagent_index_ops.batch_ingestor.contracts import LotOperation, ValidatedLotRecord

from .contracts import (
    INDEX_FIELDS,
    IndexedReagentDocument,
    InvertedDeltaSegment,
    PostingEntry,
)

ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.IGNORECASE)
CAS_ATOM_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

GRADE_SCORE_MAP: dict[str, float] = {
    "LCMS": 1.00,
    "HPLC": 0.92,
    "BIO": 0.88,
    "ANHYDROUS": 0.85,
    "GR": 0.78,
    "AR": 0.70,
    "CP": 0.55,
}


def tokenize_chemical_text(text: str) -> list[str]:
    """对中英文化学名称、CAS 编号与纯度缩写执行确定性分词（CAS 原子保留 + 中文二元语法）。"""
    if not text:
        return []
    lowered = text.lower().strip()
    tokens: list[str] = []

    for match in ALNUM_TOKEN_RE.findall(lowered):
        tokens.append(match)
        if "-" in match and not CAS_ATOM_RE.match(match) and any(ch.isalpha() for ch in match):
            for part in match.split("-"):
                if len(part) >= 2:
                    tokens.append(part)

    for run in CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
            continue
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])
        if 2 < len(run) <= 8:
            tokens.append(run)

    return tokens


def _parse_ref_epoch(reference_timestamp: str) -> int:
    cleaned = reference_timestamp.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return int(dt.timestamp())


def encode_reagent_attributes(
    purity_pct: float,
    storage_temp_c: float,
    hazard_level: int,
    pack_volume_ml: float,
    shelf_remaining_days: float,
    polarity_index: float,
    supplier_tier: int,
    grade: str,
) -> tuple[float, ...]:
    """将科研试剂 8 维理化与履约属性编码为 L2 单位化特征向量。"""
    purity_norm = max(0.0, min(1.0, (purity_pct - 80.0) / 20.0))
    temp_norm = max(0.0, min(1.0, (storage_temp_c + 80.0) / 125.0))
    hazard_norm = max(0.0, min(1.0, 1.0 - (hazard_level / 4.0)))
    pack_norm = max(0.0, min(1.0, math.log1p(max(pack_volume_ml, 0.0)) / math.log1p(10000.0)))
    shelf_norm = max(0.0, min(1.0, max(shelf_remaining_days, 0.0) / 730.0))
    polarity_norm = max(0.0, min(1.0, polarity_index / 10.2))
    tier_norm = max(0.0, min(1.0, supplier_tier / 3.0))
    grade_norm = GRADE_SCORE_MAP.get(grade.upper(), 0.65)

    raw = (
        purity_norm,
        temp_norm,
        hazard_norm,
        pack_norm,
        shelf_norm,
        polarity_norm,
        tier_norm,
        grade_norm,
    )
    norm = math.sqrt(sum(val * val for val in raw))
    if norm <= 1e-12:
        return tuple(0.0 for _ in raw)
    return tuple(round(val / norm, 6) for val in raw)


def encode_query_attribute_profile(profile: dict[str, Any] | None) -> tuple[float, ...] | None:
    """根据检索请求中的属性偏好构造与文档同空间的 8 维单位向量。"""
    if not profile:
        return None
    if "vector" in profile and isinstance(profile["vector"], (list, tuple)) and len(profile["vector"]) == 8:
        vec = [float(x) for x in profile["vector"]]
        norm = math.sqrt(sum(v * v for v in vec))
        if norm <= 1e-12:
            return None
        return tuple(round(v / norm, 6) for v in vec)
    return encode_reagent_attributes(
        purity_pct=float(profile.get("purity_pct", 99.5)),
        storage_temp_c=float(profile.get("storage_temp_c", 20.0)),
        hazard_level=int(profile.get("hazard_level", 1)),
        pack_volume_ml=float(profile.get("pack_volume_ml", 1000.0)),
        shelf_remaining_days=float(profile.get("shelf_remaining_days", 365.0)),
        polarity_index=float(profile.get("polarity_index", 5.5)),
        supplier_tier=int(profile.get("supplier_tier", 3)),
        grade=str(profile.get("grade", "HPLC")),
    )


def build_inverted_delta(
    records: list[ValidatedLotRecord] | tuple[ValidatedLotRecord, ...],
    reference_timestamp: str = "2026-06-15T00:00:00Z",
    segment_prefix: str = "SEG",
) -> InvertedDeltaSegment:
    """由已校验批次记录构建增量倒排段、BM25F 字段统计和 8 维属性向量。"""
    ref_epoch = _parse_ref_epoch(reference_timestamp)
    documents: dict[str, IndexedReagentDocument] = {}
    deleted_lots: list[str] = []
    term_doc_field_tf: dict[str, dict[str, dict[str, int]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    field_length_sums: dict[str, int] = {field: 0 for field in INDEX_FIELDS}

    for rec in records:
        if rec.operation == LotOperation.DELETE:
            deleted_lots.append(rec.lot_id)
            documents.pop(rec.lot_id, None)
            continue

        field_texts: dict[str, str] = {
            "cas_no": rec.cas_no,
            "reagent_name": rec.reagent_name,
            "grade_spec": f"{rec.grade.value} {rec.purity_pct:.2f}%",
            "supplier_lot": f"{rec.supplier} {rec.reagent_code} {rec.lot_id}",
            "application_tags": " ".join(rec.application_tags),
        }
        field_lengths: dict[str, int] = {}
        for field_name in INDEX_FIELDS:
            tokens = tokenize_chemical_text(field_texts[field_name])
            field_lengths[field_name] = len(tokens)
            field_length_sums[field_name] += len(tokens)
            counts = Counter(tokens)
            for term, tf in counts.items():
                term_doc_field_tf[term][rec.lot_id][field_name] = tf

        remaining_days = max(0.0, (rec.validity.end_epoch_sec - ref_epoch) / 86400.0)
        attr_vec = encode_reagent_attributes(
            purity_pct=rec.purity_pct,
            storage_temp_c=rec.storage_temp_c,
            hazard_level=rec.hazard_level,
            pack_volume_ml=rec.pack_volume_ml,
            shelf_remaining_days=remaining_days,
            polarity_index=rec.polarity_index,
            supplier_tier=rec.supplier_tier,
            grade=rec.grade.value,
        )

        documents[rec.lot_id] = IndexedReagentDocument(
            lot_id=rec.lot_id,
            reagent_code=rec.reagent_code,
            cas_no=rec.cas_no,
            reagent_name=rec.reagent_name,
            grade=rec.grade.value,
            purity_pct=rec.purity_pct,
            storage_temp_c=rec.storage_temp_c,
            hazard_level=rec.hazard_level,
            pack_volume_ml=rec.pack_volume_ml,
            polarity_index=rec.polarity_index,
            supplier=rec.supplier,
            supplier_tier=rec.supplier_tier,
            application_tags=rec.application_tags,
            valid_from=rec.validity.valid_from,
            valid_until=rec.validity.valid_until,
            start_epoch_sec=rec.validity.start_epoch_sec,
            end_epoch_sec=rec.validity.end_epoch_sec,
            field_lengths=field_lengths,
            attribute_vector=attr_vec,
        )

    sorted_postings: dict[str, tuple[PostingEntry, ...]] = {}
    for term in sorted(term_doc_field_tf):
        entries = tuple(
            PostingEntry(lot_id=lot_id, field_tf=dict(sorted(ftf.items())))
            for lot_id, ftf in sorted(term_doc_field_tf[term].items())
            if lot_id in documents
        )
        if entries:
            sorted_postings[term] = entries

    digest_material = {
        "reference_timestamp": reference_timestamp,
        "documents": {k: documents[k].to_dict() for k in sorted(documents)},
        "deleted_lot_ids": sorted(set(deleted_lots)),
        "postings": {
            term: [entry.to_dict() for entry in entries]
            for term, entries in sorted_postings.items()
        },
    }
    encoded = json.dumps(digest_material, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    segment_digest = hashlib.sha256(encoded).hexdigest()
    segment_id = f"{segment_prefix}-{segment_digest[:12]}"

    return InvertedDeltaSegment(
        segment_id=segment_id,
        reference_timestamp=reference_timestamp,
        documents=dict(sorted(documents.items())),
        deleted_lot_ids=tuple(sorted(set(deleted_lots))),
        postings=sorted_postings,
        field_length_sums=field_length_sums,
        segment_digest=segment_digest,
    )

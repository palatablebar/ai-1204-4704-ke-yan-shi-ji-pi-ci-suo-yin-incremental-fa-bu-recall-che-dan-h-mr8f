"""索引世代合并、生效时间窗重叠检测（TRAP-25）与乐观锁原子提交引擎（TRAP-26）。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from reagent_index_ops.inverted_delta.contracts import INDEX_FIELDS, InvertedDeltaSegment

from .contracts import WindowOverlapFinding


def _epoch_to_iso(epoch_sec: int) -> str:
    return (
        datetime.fromtimestamp(epoch_sec, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def detect_validity_window_overlaps(
    documents: dict[str, dict[str, Any]],
) -> tuple[WindowOverlapFinding, ...]:
    """检测同一 (reagent_code, cas_no) 下不同批次半开有效期 [a, b) 的真实重叠区间（TRAP-25）。

    头尾相接（例如 [t0, t1) 与 [t1, t2)）因满足 max(a1, a2) == min(b1, b2) 不构成重叠。
    """
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for lot_id, doc in documents.items():
        key = (str(doc["reagent_code"]), str(doc["cas_no"]))
        grouped[key].append(
            {
                "lot_id": lot_id,
                "start": int(doc["start_epoch_sec"]),
                "end": int(doc["end_epoch_sec"]),
            }
        )

    findings: list[WindowOverlapFinding] = []
    for (reagent_code, cas_no), intervals in sorted(grouped.items()):
        if len(intervals) < 2:
            continue
        ordered = sorted(intervals, key=lambda item: (item["start"], item["end"], item["lot_id"]))
        for i in range(len(ordered)):
            first = ordered[i]
            for j in range(i + 1, len(ordered)):
                second = ordered[j]
                if second["start"] >= first["end"]:
                    break
                ov_start = max(first["start"], second["start"])
                ov_end = min(first["end"], second["end"])
                if ov_start < ov_end:
                    hours = round((ov_end - ov_start) / 3600.0, 2)
                    severity = "HIGH" if hours >= 24.0 * 30 else "WARN"
                    findings.append(
                        WindowOverlapFinding(
                            reagent_code=reagent_code,
                            cas_no=cas_no,
                            lot_a=first["lot_id"],
                            lot_b=second["lot_id"],
                            overlap_start=_epoch_to_iso(ov_start),
                            overlap_end=_epoch_to_iso(ov_end),
                            overlap_hours=hours,
                            severity=severity,
                        )
                    )
    return tuple(findings)


def merge_generation_snapshot(
    parent_snapshot: dict[str, Any] | None,
    delta: InvertedDeltaSegment,
    blocked_lot_ids: set[str] | None = None,
) -> dict[str, Any]:
    """将增量倒排段合并至父世代快照，重建合并倒排表、BM25F 字段均值与文档频率。

    ``blocked_lot_ids`` 为当前已激活撤单墓碑覆盖的批次集合（TRAP-56）。命中该集合的批次
    无论来自父世代残留还是本次增量 UPSERT，都会在落盘前被物理净化：不进入文档集、不写入
    倒排表、不参与任何词频/字段长度统计，避免已撤批次继续占位、稀释稀有词统计并拦下健康
    批次。增量段本身（delta_segments 原始载荷）保持不可变，净化只作用于合并后的新世代。
    """
    blocked = {str(lot_id) for lot_id in (blocked_lot_ids or set())}
    merged_docs: dict[str, dict[str, Any]] = {}
    merged_postings_map: dict[str, dict[str, dict[str, int]]] = defaultdict(dict)

    if parent_snapshot is not None:
        for lot_id, doc in parent_snapshot.get("documents", {}).items():
            if str(lot_id) in blocked:
                continue
            merged_docs[str(lot_id)] = dict(doc)
        for term, entries in parent_snapshot.get("postings", {}).items():
            for entry in entries:
                lid = str(entry["lot_id"])
                if lid in blocked:
                    continue
                merged_postings_map[str(term)][lid] = {
                    str(k): int(v) for k, v in entry["field_tf"].items()
                }

    removed_lots = set(delta.deleted_lot_ids) | set(delta.documents.keys()) | blocked
    if removed_lots:
        for lid in delta.deleted_lot_ids:
            merged_docs.pop(lid, None)
        empty_terms: list[str] = []
        for term, doc_map in merged_postings_map.items():
            for lid in removed_lots:
                doc_map.pop(lid, None)
            if not doc_map:
                empty_terms.append(term)
        for term in empty_terms:
            merged_postings_map.pop(term, None)

    for lot_id, doc_obj in delta.documents.items():
        if lot_id in blocked:
            # 已撤批次的增量 UPSERT 不得占位：跳过文档与倒排写入。
            continue
        merged_docs[lot_id] = doc_obj.to_dict()

    for term, entries in delta.postings.items():
        for entry in entries:
            if entry.lot_id in blocked:
                continue
            merged_postings_map[term][entry.lot_id] = dict(entry.field_tf)

    sorted_docs = {lid: merged_docs[lid] for lid in sorted(merged_docs)}
    field_length_sums: dict[str, int] = {field: 0 for field in INDEX_FIELDS}
    for doc in sorted_docs.values():
        fl = doc.get("field_lengths", {})
        for field in INDEX_FIELDS:
            field_length_sums[field] += int(fl.get(field, 0))

    doc_count = len(sorted_docs)
    avg_field_lengths: dict[str, float] = {
        field: round(field_length_sums[field] / doc_count, 6) if doc_count > 0 else 0.0
        for field in INDEX_FIELDS
    }

    sorted_postings: dict[str, list[dict[str, Any]]] = {}
    doc_freq: dict[str, int] = {}
    for term in sorted(merged_postings_map):
        doc_map = merged_postings_map[term]
        valid_entries = [
            {"lot_id": lid, "field_tf": dict(sorted(doc_map[lid].items()))}
            for lid in sorted(doc_map)
            if lid in sorted_docs
        ]
        if valid_entries:
            sorted_postings[term] = valid_entries
            doc_freq[term] = len(valid_entries)

    return {
        "schema_version": 1,
        "doc_count": doc_count,
        "documents": sorted_docs,
        "postings": sorted_postings,
        "doc_freq": doc_freq,
        "field_length_sums": field_length_sums,
        "avg_field_lengths": avg_field_lengths,
    }

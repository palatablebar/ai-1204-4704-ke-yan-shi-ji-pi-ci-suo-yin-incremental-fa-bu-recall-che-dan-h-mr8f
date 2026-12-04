"""M1 试剂批次准入解析服务门面。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import BatchIngestionResult, RejectedLotRecord, ValidatedLotRecord
from .lot_parser import is_lot_active_at, parse_iso_utc_epoch, parse_single_lot, verify_cas_number


class BatchIngestorService:
    """面向批次变更单的准入校验、半开有效期裁剪与脏数据隔离服务。"""

    def __init__(self, max_batch_size: int = 5000) -> None:
        self.max_batch_size = max(1, int(max_batch_size))

    def ingest_records(
        self,
        records: list[dict[str, Any]],
        evaluation_time: str = "2026-06-15T00:00:00Z",
        batch_name: str = "ad-hoc-batch",
        clip_inactive: bool = False,
    ) -> BatchIngestionResult:
        """解析批次列表；clip_inactive=True 时将未落在半开有效期内的批次单独分流。"""
        if not isinstance(records, list):
            raise ValueError("records 必须为列表")
        if len(records) > self.max_batch_size:
            raise ValueError(f"单批记录数 {len(records)} 超过上限 {self.max_batch_size}")

        eval_epoch, norm_eval_time = parse_iso_utc_epoch(evaluation_time)
        accepted: list[ValidatedLotRecord] = []
        clipped_inactive: list[ValidatedLotRecord] = []
        rejected: list[RejectedLotRecord] = []
        seen_lot_ids: set[str] = set()

        for idx, raw in enumerate(records):
            parsed, err = parse_single_lot(raw, idx, eval_epoch)
            if err is not None:
                rejected.append(err)
                continue
            assert parsed is not None
            if parsed.lot_id in seen_lot_ids:
                rejected.append(
                    RejectedLotRecord(
                        index=idx,
                        lot_id=parsed.lot_id,
                        error_code="DUPLICATE_LOT_IN_BATCH",
                        reason=f"同一变更包内重复出现批次号 {parsed.lot_id}",
                        raw_snippet={"lot_id": parsed.lot_id, "cas_no": parsed.cas_no},
                    )
                )
                continue
            seen_lot_ids.add(parsed.lot_id)
            if clip_inactive and not parsed.active_at_ingest:
                clipped_inactive.append(parsed)
            else:
                accepted.append(parsed)

        return BatchIngestionResult(
            batch_name=batch_name,
            evaluation_time=norm_eval_time,
            accepted=tuple(accepted),
            clipped_inactive=tuple(clipped_inactive),
            rejected=tuple(rejected),
        )

    def ingest_file(
        self,
        json_path: str | Path,
        evaluation_time: str | None = None,
        clip_inactive: bool = False,
    ) -> BatchIngestionResult:
        """从 JSON 文件读取试剂批次变更包并执行解析校验。"""
        payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
        if isinstance(payload, list):
            records = payload
            batch_name = Path(json_path).stem
            eval_time = evaluation_time or "2026-06-15T00:00:00Z"
        elif isinstance(payload, dict):
            records = payload.get("records", [])
            batch_name = str(payload.get("batch_name", Path(json_path).stem))
            eval_time = evaluation_time or str(payload.get("query_time", "2026-06-15T00:00:00Z"))
        else:
            raise ValueError("JSON 输入必须为对象或数组")
        return self.ingest_records(
            records=records,
            evaluation_time=eval_time,
            batch_name=batch_name,
            clip_inactive=clip_inactive,
        )

    def check_lot_active(self, record: ValidatedLotRecord, query_time: str) -> bool:
        """公开半开有效期查询入口（TRAP-23）。"""
        return is_lot_active_at(record.validity, query_time)

    def validate_cas(self, cas_no: str) -> tuple[bool, str]:
        """公开 CAS 校验和验算入口。"""
        return verify_cas_number(cas_no)

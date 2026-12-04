"""命令行入口：提供 demo、degraded、commit、revoke、rollback、search 子命令。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from reagent_index_ops.batch_ingestor.service import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog, load_index_policy
from reagent_index_ops.epoch_switcher.service import EpochSwitcherService
from reagent_index_ops.inverted_delta.service import InvertedDeltaService
from reagent_index_ops.recall_revoker.service import RecallRevokerService
from reagent_index_ops.search_executor.contracts import SearchRequest
from reagent_index_ops.search_executor.service import SearchExecutorService
from reagent_index_ops.segment_committer.service import SegmentCommitterService
from reagent_index_ops.snapshot_journal.service import SnapshotJournalService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_policy_path() -> Path:
    env_path = os.environ.get("REAGENT_POLICY_PATH")
    if env_path and Path(env_path).is_file():
        return Path(env_path)
    return _project_root() / "configs" / "index_policy.json"


class ReagentIndexRuntime:
    """装配全部 7 个领域模块服务的运行时编排器。"""

    def __init__(self, db_path: str | Path, policy_path: str | Path | None = None) -> None:
        policy = load_index_policy(policy_path or _default_policy_path())
        self.catalog = IndexCatalog(db_path=db_path, policy=policy)
        max_batch = int(policy.get("commit_guard", {}).get("max_batch_size", 5000))
        ref_ts = str(policy.get("vector_encoding", {}).get("reference_timestamp", "2026-06-15T00:00:00Z"))
        self.ingestor = BatchIngestorService(max_batch_size=max_batch)
        self.delta_builder = InvertedDeltaService(reference_timestamp=ref_ts)
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)
        self.switcher = EpochSwitcherService(self.catalog)
        self.searcher = SearchExecutorService(self.catalog, delta_service=self.delta_builder)
        self.journal = SnapshotJournalService(self.catalog)

    def close(self) -> None:
        self.catalog.close()

    def commit_payload(
        self,
        records: list[dict[str, Any]],
        expected_lock_version: int,
        batch_name: str = "cli-batch",
        query_time: str = "2026-06-15T00:00:00Z",
        auto_activate: bool = True,
        allow_window_overlap: bool | None = None,
        clip_inactive: bool = False,
    ) -> dict[str, Any]:
        ingested = self.ingestor.ingest_records(
            records=records,
            evaluation_time=query_time,
            batch_name=batch_name,
            clip_inactive=clip_inactive,
        )
        delta = self.delta_builder.build_segment(
            records=ingested.accepted,
            reference_timestamp=query_time,
        )
        # 倒排世代落盘、发布台账留痕与旧缓存失效在同一 SQLite 事务内生效（TRAP-57）；
        # 同时提交侧会净化当前已撤单墓碑覆盖的批次（TRAP-56）。
        receipt = self.committer.try_commit_delta(
            delta=delta,
            expected_lock_version=expected_lock_version,
            auto_activate=auto_activate,
            allow_window_overlap=allow_window_overlap,
            record_journal=True,
        )
        # 被乐观锁/时间窗拦截的提交未进入写事务，需要单独补一条 COMMIT_REJECTED 台账。
        if not receipt.committed:
            entry = self.journal.record_commit(receipt)
            journal_seq_no = entry.seq_no
        else:
            journal_seq_no = receipt.journal_seq_no
        return {
            "ingestion": {
                "batch_name": ingested.batch_name,
                "accepted_count": len(ingested.accepted),
                "clipped_inactive_count": len(ingested.clipped_inactive),
                "rejected_count": len(ingested.rejected),
                "rejected": [item.to_dict() for item in ingested.rejected],
            },
            "delta_summary": {
                "segment_id": delta.segment_id,
                "upserted_lots": len(delta.documents),
                "unique_terms": len(delta.postings),
            },
            "commit_receipt": receipt.to_dict(),
            "journal_seq_no": journal_seq_no,
        }

    def revoke_and_optionally_rollback(
        self,
        lot_ids: list[str] | None = None,
        cas_no: str | None = None,
        reagent_code: str | None = None,
        reason: str = "紧急质量召回撤单",
        severity: str = "CRITICAL",
        auto_rollback: bool = True,
    ) -> dict[str, Any]:
        result = self.revoker.revoke_lots(
            lot_ids=lot_ids,
            cas_no=cas_no,
            reagent_code=reagent_code,
            reason=reason,
            severity=severity,
        )
        rev_entry = self.journal.record_revocation(result)
        switch_receipt = None
        if auto_rollback:
            switch_receipt = self.switcher.execute_rollback_plan(
                result.rollback_plan,
                reason=f"紧急撤单自动回滚：{reason}",
            )
            self.journal.record_epoch_switch(switch_receipt)
        return {
            "revocation": result.to_dict(),
            "switch_receipt": switch_receipt.to_dict() if switch_receipt else None,
            "journal_seq_no": rev_entry.seq_no,
        }


def run_demo_workflow(db_path: str | Path | None = None) -> dict[str, Any]:
    """运行完整端到端演示：基线发布 -> 增量发布 -> 检索缓存 -> 召回撤单回滚 -> 缓存作废重算 -> 一致性证明。"""
    sample_dir = _project_root() / "sample_data"
    baseline_data = json.loads((sample_dir / "baseline_reagent_catalog.json").read_text(encoding="utf-8"))
    delta_data = json.loads((sample_dir / "delta_lot_changes.json").read_text(encoding="utf-8"))
    recall_data = json.loads((sample_dir / "recall_revocation_orders.json").read_text(encoding="utf-8"))

    temp_dir_obj = None
    if db_path is None:
        temp_dir_obj = tempfile.TemporaryDirectory(prefix="reagent_demo_")
        target_db = Path(temp_dir_obj.name) / "demo_index.sqlite3"
    else:
        target_db = Path(db_path)

    runtime = ReagentIndexRuntime(target_db)
    try:
        step1_base = runtime.commit_payload(
            records=baseline_data["records"],
            expected_lock_version=0,
            batch_name=baseline_data["batch_name"],
            query_time=baseline_data["query_time"],
        )
        step2_delta = runtime.commit_payload(
            records=delta_data["records"],
            expected_lock_version=1,
            batch_name=delta_data["batch_name"],
            query_time=delta_data["query_time"],
        )

        probe_req = SearchRequest(
            query="乙腈 75-05-8 流动相",
            top_k=3,
            query_time="2026-06-15T00:00:00Z",
            relevant_lot_ids=("LOT-ACN-2026A", "LOT-ACN-2026B"),
        )
        search_before_first = runtime.searcher.execute_query(probe_req)
        search_before_cached = runtime.searcher.execute_query(probe_req)

        first_order = recall_data["orders"][0]
        step3_revoke = runtime.revoke_and_optionally_rollback(
            lot_ids=first_order["lot_ids"],
            reason=first_order["reason"],
            severity=first_order["severity"],
            auto_rollback=bool(first_order.get("auto_rollback", True)),
        )

        search_after_rollback = runtime.searcher.execute_query(probe_req)
        runtime.journal.record_search_verification(
            search_after_rollback, note="撤单回滚后重新检索验收"
        )
        proof = runtime.journal.verify_consistency()

        return {
            "mode": "demo",
            "baseline_commit": step1_base["commit_receipt"],
            "delta_commit": step2_delta["commit_receipt"],
            "search_before_recall": {
                "generation_id": search_before_first.generation_id,
                "first_cache_hit": search_before_first.cache_hit,
                "second_cache_hit": search_before_cached.cache_hit,
                "top_lots": [h.lot_id for h in search_before_first.hits],
            },
            "recall_and_rollback": step3_revoke,
            "search_after_rollback": {
                "generation_id": search_after_rollback.generation_id,
                "cache_hit": search_after_rollback.cache_hit,
                "top_lots": [h.lot_id for h in search_after_rollback.hits],
                "empty_state_code": search_after_rollback.empty_state_code.value,
            },
            "consistency_proof": proof.to_dict(),
        }
    finally:
        runtime.close()
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()


def run_degraded_workflow(db_path: str | Path | None = None) -> dict[str, Any]:
    """运行脏数据降级、陈旧乐观锁拦截与撤单空命中安全处理演示。"""
    sample_dir = _project_root() / "sample_data"
    dirty_data = json.loads((sample_dir / "degraded_dirty_payloads.json").read_text(encoding="utf-8"))

    temp_dir_obj = None
    if db_path is None:
        temp_dir_obj = tempfile.TemporaryDirectory(prefix="reagent_degraded_")
        target_db = Path(temp_dir_obj.name) / "degraded_index.sqlite3"
    else:
        target_db = Path(db_path)

    runtime = ReagentIndexRuntime(target_db)
    try:
        commit_clean_subset = runtime.commit_payload(
            records=dirty_data["records"],
            expected_lock_version=0,
            batch_name=dirty_data["batch_name"],
            query_time=dirty_data["query_time"],
            clip_inactive=True,
        )

        # 使用过期的 expected_lock_version=0 触发乐观锁防覆盖保护（TRAP-26）
        stale_lock_attempt = runtime.commit_payload(
            records=[dirty_data["records"][-1]],
            expected_lock_version=0,
            batch_name="stale-lock-conflict-check",
            query_time=dirty_data["query_time"],
        )

        # 撤单唯一有效批次，验证撤单后空命中显式空态码与 0/0 安全指标（TRAP-43）
        revoke_all = runtime.revoke_and_optionally_rollback(
            lot_ids=["LOT-VALID-BOUNDARY-05"],
            reason="降级演练：唯一存活批次紧急召回",
            severity="CRITICAL",
            auto_rollback=False,
        )
        empty_search = runtime.searcher.execute_query(
            SearchRequest(
                query="异丙醇 67-63-0",
                top_k=5,
                query_time="2026-06-15T00:00:00Z",
                relevant_lot_ids=(),
            )
        )
        proof = runtime.journal.verify_consistency()

        return {
            "mode": "degraded",
            "dirty_ingestion": commit_clean_subset["ingestion"],
            "commit_receipt": commit_clean_subset["commit_receipt"],
            "stale_lock_rejection": stale_lock_attempt["commit_receipt"],
            "post_recall_empty_search": empty_search.to_dict(),
            "revocation_summary": revoke_all["revocation"]["impact"],
            "consistency_proof": proof.to_dict(),
        }
    finally:
        runtime.close()
        if temp_dir_obj is not None:
            temp_dir_obj.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reagent-index-ops",
        description="科研试剂批次索引增量发布与召回撤单回滚引擎 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行全链路增量发布、检索缓存与召回回滚演示")
    p_demo.add_argument("--db", default=None, help="可选 SQLite 数据库路径，默认使用临时目录")

    p_deg = sub.add_parser("degraded", help="运行脏数据隔离、乐观锁冲突与空命中降级演示")
    p_deg.add_argument("--db", default=None, help="可选 SQLite 数据库路径，默认使用临时目录")

    p_commit = sub.add_parser("commit", help="从 JSON 文件解析并提交批次增量包")
    p_commit.add_argument("--db", required=True, help="SQLite 数据库文件路径")
    p_commit.add_argument("--input", required=True, help="批次变更 JSON 文件路径")
    p_commit.add_argument("--expected-lock", type=int, required=True, help="乐观锁期望版本号")
    p_commit.add_argument("--query-time", default="2026-06-15T00:00:00Z", help="有效期评估时刻")
    p_commit.add_argument("--no-activate", action="store_true", help="仅落盘世代但不立即切流激活")
    p_commit.add_argument("--reject-overlap", action="store_true", help="发现生效时间窗重叠时拒绝提交")

    p_revoke = sub.add_parser("revoke", help="对问题批次执行紧急召回撤单")
    p_revoke.add_argument("--db", required=True, help="SQLite 数据库文件路径")
    p_revoke.add_argument("--lot-id", action="append", default=[], help="召回批次号，可重复传参")
    p_revoke.add_argument("--cas-no", default=None, help="按 CAS 号批量撤单")
    p_revoke.add_argument("--reason", default="质检异常紧急召回", help="撤单原因")
    p_revoke.add_argument("--severity", default="CRITICAL", help="严重级别")
    p_revoke.add_argument("--no-auto-rollback", action="store_true", help="仅写墓碑不自动切回历史世代")

    p_rollback = sub.add_parser("rollback", help="将线上激活世代原子回滚至指定目标世代")
    p_rollback.add_argument("--db", required=True, help="SQLite 数据库文件路径")
    p_rollback.add_argument("--target-generation", required=True, help="目标世代编号，如 GEN-0001")
    p_rollback.add_argument("--reason", default="手工触发紧急世代回滚", help="回滚说明")

    p_search = sub.add_parser("search", help="在当前激活世代上执行试剂批次多路检索")
    p_search.add_argument("--db", required=True, help="SQLite 数据库文件路径")
    p_search.add_argument("--query", required=True, help="检索词或 CAS 号")
    p_search.add_argument("--top-k", type=int, default=5, help="返回条数")
    p_search.add_argument("--query-time", default="2026-06-15T00:00:00Z", help="查询有效时刻")
    p_search.add_argument("--min-purity", type=float, default=None, help="最低纯度过滤")
    p_search.add_argument("--grade", default=None, help="纯度规格过滤")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        output = run_demo_workflow(args.db)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        output = run_degraded_workflow(args.db)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    runtime = ReagentIndexRuntime(args.db)
    try:
        if args.command == "commit":
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            records = payload["records"] if isinstance(payload, dict) else payload
            batch_name = payload.get("batch_name", Path(args.input).stem) if isinstance(payload, dict) else Path(args.input).stem
            result = runtime.commit_payload(
                records=records,
                expected_lock_version=args.expected_lock,
                batch_name=str(batch_name),
                query_time=args.query_time,
                auto_activate=not args.no_activate,
                allow_window_overlap=not args.reject_overlap,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["commit_receipt"]["committed"] else 2

        if args.command == "revoke":
            result = runtime.revoke_and_optionally_rollback(
                lot_ids=args.lot_id,
                cas_no=args.cas_no,
                reason=args.reason,
                severity=args.severity,
                auto_rollback=not args.no_auto_rollback,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "rollback":
            receipt = runtime.switcher.switch_to_generation(
                target_generation_id=args.target_generation,
                reason=args.reason,
                mode="ROLLBACK",
            )
            entry = runtime.journal.record_epoch_switch(receipt)
            proof = runtime.journal.verify_consistency()
            print(
                json.dumps(
                    {
                        "switch_receipt": receipt.to_dict(),
                        "journal_seq_no": entry.seq_no,
                        "consistency_proof": proof.to_dict(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "search":
            response = runtime.searcher.execute_query(
                SearchRequest(
                    query=args.query,
                    top_k=args.top_k,
                    query_time=args.query_time,
                    min_purity_pct=args.min_purity,
                    required_grade=args.grade,
                )
            )
            print(json.dumps(response.to_dict(), ensure_ascii=False, indent=2))
            return 0
    finally:
        runtime.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())

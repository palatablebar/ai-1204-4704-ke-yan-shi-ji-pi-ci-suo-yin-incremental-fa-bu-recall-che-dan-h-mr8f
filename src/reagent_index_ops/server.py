"""基于 Python 标准库 ThreadingHTTPServer 的试剂批次索引 HTTP 服务与路由分发器。"""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from reagent_index_ops.cli import ReagentIndexRuntime
from reagent_index_ops.core.index_catalog import OptimisticLockError
from reagent_index_ops.search_executor.contracts import SearchRequest

REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务与 SQLite WAL 索引目录健康检查"},
    {"method": "GET", "path": "/routes", "summary": "列出全部已注册 API 路由"},
    {"method": "GET", "path": "/api/generations", "summary": "查询全部索引世代清单与当前激活世代"},
    {"method": "GET", "path": "/api/journal", "summary": "查询链式哈希台账与五维一致性证明"},
    {"method": "POST", "path": "/api/commit", "summary": "提交试剂批次增量变更并创建新索引世代"},
    {"method": "POST", "path": "/api/revoke", "summary": "写入紧急召回撤单墓碑并计算回滚方案"},
    {"method": "POST", "path": "/api/rollback", "summary": "将激活索引世代原子回滚或切换至指定目标世代"},
    {"method": "POST", "path": "/api/search", "summary": "在当前激活世代上执行单条混合检索"},
    {"method": "POST", "path": "/api/search/batch", "summary": "执行批查询不变性多条检索"},
)


def _parse_json_body(raw_body: bytes | None) -> dict[str, Any]:
    if not raw_body:
        return {}
    decoded = json.loads(raw_body.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("请求体必须为 JSON 对象")
    return decoded


def dispatch_request(
    method: str,
    path: str,
    body_bytes: bytes | None,
    runtime: ReagentIndexRuntime,
) -> tuple[int, dict[str, Any]]:
    """无网络依赖的纯内存请求分发辅助函数，供 HTTPHandler 与单元测试直接调用。"""
    norm_method = method.strip().upper()
    clean_path = urlparse(path).path.rstrip("/") or "/"

    try:
        if norm_method == "GET" and clean_path == "/healthz":
            epoch = runtime.switcher.describe_active_epoch()
            return 200, {
                "status": "ok",
                "active_generation_id": epoch.active_generation_id,
                "lock_version": epoch.lock_version,
                "epoch_revision": epoch.epoch_revision,
                "cache_fingerprint": epoch.cache_fingerprint,
            }

        if norm_method == "GET" and clean_path == "/routes":
            return 200, {"routes": list(REGISTERED_ROUTES)}

        if norm_method == "GET" and clean_path == "/api/generations":
            epoch = runtime.switcher.describe_active_epoch()
            manifests = [item.to_dict() for item in runtime.committer.list_manifests()]
            return 200, {
                "active_epoch": epoch.to_dict(),
                "generations": manifests,
            }

        if norm_method == "GET" and clean_path == "/api/journal":
            entries = [item.to_dict() for item in runtime.journal.list_entries()]
            proof = runtime.journal.verify_consistency()
            return 200, {
                "entry_count": len(entries),
                "entries": entries,
                "consistency_proof": proof.to_dict(),
            }

        if norm_method == "POST" and clean_path == "/api/commit":
            payload = _parse_json_body(body_bytes)
            records = payload.get("records")
            if not isinstance(records, list):
                return 400, {"error": "MISSING_RECORDS", "message": "records 字段必须为数组"}
            if "expected_lock_version" not in payload:
                return 400, {"error": "MISSING_LOCK_VERSION", "message": "必须提供 expected_lock_version"}
            result = runtime.commit_payload(
                records=records,
                expected_lock_version=int(payload["expected_lock_version"]),
                batch_name=str(payload.get("batch_name", "api-commit")),
                query_time=str(payload.get("query_time", "2026-06-15T00:00:00Z")),
                auto_activate=bool(payload.get("auto_activate", True)),
                allow_window_overlap=payload.get("allow_window_overlap"),
                clip_inactive=bool(payload.get("clip_inactive", False)),
            )
            status_code = 200 if result["commit_receipt"]["committed"] else 409
            return status_code, result

        if norm_method == "POST" and clean_path == "/api/revoke":
            payload = _parse_json_body(body_bytes)
            result = runtime.revoke_and_optionally_rollback(
                lot_ids=payload.get("lot_ids"),
                cas_no=payload.get("cas_no"),
                reagent_code=payload.get("reagent_code"),
                reason=str(payload.get("reason", "接口触发紧急召回撤单")),
                severity=str(payload.get("severity", "CRITICAL")),
                auto_rollback=bool(payload.get("auto_rollback", True)),
            )
            return 200, result

        if norm_method == "POST" and clean_path == "/api/rollback":
            payload = _parse_json_body(body_bytes)
            target_gen = str(payload.get("target_generation_id", "")).strip()
            if not target_gen:
                return 400, {"error": "MISSING_TARGET_GENERATION", "message": "缺少 target_generation_id"}
            expected_lock = payload.get("expected_lock_version")
            receipt = runtime.switcher.switch_to_generation(
                target_generation_id=target_gen,
                reason=str(payload.get("reason", "接口手工回滚")),
                mode=str(payload.get("mode", "ROLLBACK")),
                expected_lock_version=int(expected_lock) if expected_lock is not None else None,
            )
            entry = runtime.journal.record_epoch_switch(receipt)
            proof = runtime.journal.verify_consistency()
            return 200, {
                "switch_receipt": receipt.to_dict(),
                "journal_seq_no": entry.seq_no,
                "consistency_proof": proof.to_dict(),
            }

        if norm_method == "POST" and clean_path == "/api/search":
            payload = _parse_json_body(body_bytes)
            req = SearchRequest(
                query=str(payload.get("query", "")),
                top_k=int(payload.get("top_k", 5)),
                query_time=str(payload.get("query_time", "2026-06-15T00:00:00Z")),
                attribute_profile=payload.get("attribute_profile"),
                min_purity_pct=payload.get("min_purity_pct"),
                required_grade=payload.get("required_grade"),
                relevant_lot_ids=tuple(str(x) for x in payload.get("relevant_lot_ids", [])),
                use_cache=bool(payload.get("use_cache", True)),
            )
            resp = runtime.searcher.execute_query(req)
            return 200, resp.to_dict()

        if norm_method == "POST" and clean_path == "/api/search/batch":
            payload = _parse_json_body(body_bytes)
            raw_queries = payload.get("queries")
            if not isinstance(raw_queries, list):
                return 400, {"error": "MISSING_QUERIES", "message": "queries 字段必须为数组"}
            requests = [
                SearchRequest(
                    query=str(item.get("query", "")),
                    top_k=int(item.get("top_k", 5)),
                    query_time=str(item.get("query_time", "2026-06-15T00:00:00Z")),
                    attribute_profile=item.get("attribute_profile"),
                    min_purity_pct=item.get("min_purity_pct"),
                    required_grade=item.get("required_grade"),
                    relevant_lot_ids=tuple(str(x) for x in item.get("relevant_lot_ids", [])),
                    use_cache=bool(item.get("use_cache", True)),
                )
                for item in raw_queries
                if isinstance(item, dict)
            ]
            batch_resp = runtime.searcher.execute_batch(requests)
            return 200, batch_resp.to_dict()

        return 404, {"error": "NOT_FOUND", "message": f"未注册路由：{norm_method} {clean_path}"}

    except OptimisticLockError as exc:
        return 409, {
            "error": "OPTIMISTIC_LOCK_CONFLICT",
            "expected_lock_version": exc.expected_version,
            "actual_lock_version": exc.actual_version,
            "message": str(exc),
        }
    except KeyError as exc:
        return 404, {"error": "RESOURCE_NOT_FOUND", "message": str(exc)}
    except (ValueError, json.JSONDecodeError) as exc:
        return 400, {"error": "BAD_REQUEST", "message": str(exc)}


def create_http_server(
    host: str,
    port: int,
    runtime: ReagentIndexRuntime,
) -> ThreadingHTTPServer:
    """构造绑定运行时的多线程 HTTP 服务实例。"""

    class ReagentIndexHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status, payload = dispatch_request("GET", self.path, None, runtime)
            self._send_json(status, payload)

        def do_POST(self) -> None:
            content_len = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(content_len) if content_len > 0 else b""
            status, payload = dispatch_request("POST", self.path, raw_body, runtime)
            self._send_json(status, payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), ReagentIndexHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="科研试剂批次索引 HTTP 服务")
    parser.add_argument("--host", default=os.environ.get("REAGENT_INDEX_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("REAGENT_INDEX_PORT", "8000")))
    parser.add_argument(
        "--db",
        default=os.environ.get("REAGENT_INDEX_DB", "data/reagent_index.sqlite3"),
    )
    parser.add_argument("--policy", default=os.environ.get("REAGENT_POLICY_PATH"))
    args = parser.parse_args(argv)

    runtime = ReagentIndexRuntime(db_path=args.db, policy_path=args.policy)
    server = create_http_server(args.host, args.port, runtime)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""端到端集成测试：CLI 子命令、HTTP dispatch_request、跨模块版本传播与脏数据降级。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from reagent_index_ops.cli import ReagentIndexRuntime, main as cli_main, run_degraded_workflow, run_demo_workflow
from reagent_index_ops.server import dispatch_request


class TestEndToEndIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_e2e_")
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.sample_dir = Path(__file__).resolve().parents[1] / "sample_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_demo_workflow_cross_module_version_propagation(self) -> None:
        """验证 segment_committer -> recall_revoker -> epoch_switcher -> search_executor -> snapshot_journal 全链路传播。"""
        result = run_demo_workflow(self.db_path)
        self.assertEqual(result["baseline_commit"]["generation_id"], "GEN-0001")
        self.assertEqual(result["delta_commit"]["generation_id"], "GEN-0002")
        self.assertGreaterEqual(result["delta_commit"]["overlap_count"], 1)
        self.assertFalse(result["search_before_recall"]["first_cache_hit"])
        self.assertTrue(result["search_before_recall"]["second_cache_hit"])
        self.assertIn("LOT-ACN-2026B", result["search_before_recall"]["top_lots"])

        self.assertEqual(result["search_after_rollback"]["generation_id"], "GEN-0001")
        self.assertFalse(result["search_after_rollback"]["cache_hit"])
        self.assertNotIn("LOT-ACN-2026B", result["search_after_rollback"]["top_lots"])
        self.assertTrue(result["consistency_proof"]["consistent"])

    def test_degraded_workflow_dirty_data_lock_conflict_and_empty_search(self) -> None:
        result = run_degraded_workflow(self.db_path)
        self.assertEqual(result["dirty_ingestion"]["accepted_count"], 1)
        self.assertEqual(result["dirty_ingestion"]["clipped_inactive_count"], 1)
        self.assertEqual(result["dirty_ingestion"]["rejected_count"], 3)
        self.assertFalse(result["stale_lock_rejection"]["committed"])
        self.assertEqual(result["stale_lock_rejection"]["rejection_code"], "OPTIMISTIC_LOCK_CONFLICT")
        self.assertEqual(result["post_recall_empty_search"]["empty_state_code"], "EMPTY_POST_RECALL")
        self.assertEqual(result["post_recall_empty_search"]["metrics"]["recall_at_k"], 0.0)
        self.assertTrue(result["consistency_proof"]["consistent"])

    def test_http_dispatch_full_lifecycle(self) -> None:
        runtime = ReagentIndexRuntime(self.db_path)
        try:
            code, health = dispatch_request("GET", "/healthz", None, runtime)
            self.assertEqual(code, 200)
            self.assertEqual(health["status"], "ok")

            code, routes = dispatch_request("GET", "/routes", None, runtime)
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(routes["routes"]), 8)

            base_payload = json.loads((self.sample_dir / "baseline_reagent_catalog.json").read_text(encoding="utf-8"))
            base_payload["expected_lock_version"] = 0
            code, c1 = dispatch_request(
                "POST", "/api/commit", json.dumps(base_payload).encode("utf-8"), runtime
            )
            self.assertEqual(code, 200)
            self.assertEqual(c1["commit_receipt"]["generation_id"], "GEN-0001")

            # 陈旧锁版本号提交返回 409
            code, conflict = dispatch_request(
                "POST", "/api/commit", json.dumps(base_payload).encode("utf-8"), runtime
            )
            self.assertEqual(code, 409)
            self.assertEqual(conflict["commit_receipt"]["rejection_code"], "OPTIMISTIC_LOCK_CONFLICT")

            delta_payload = json.loads((self.sample_dir / "delta_lot_changes.json").read_text(encoding="utf-8"))
            delta_payload["expected_lock_version"] = 1
            code, c2 = dispatch_request(
                "POST", "/api/commit", json.dumps(delta_payload).encode("utf-8"), runtime
            )
            self.assertEqual(code, 200)
            self.assertEqual(c2["commit_receipt"]["generation_id"], "GEN-0002")

            # 单条检索与批量拼批检索
            code, s_single = dispatch_request(
                "POST",
                "/api/search",
                json.dumps({"query": "乙腈 75-05-8", "top_k": 3}).encode("utf-8"),
                runtime,
            )
            self.assertEqual(code, 200)
            self.assertEqual(s_single["empty_state_code"], "OK")

            code, s_batch = dispatch_request(
                "POST",
                "/api/search/batch",
                json.dumps(
                    {
                        "queries": [
                            {"query": "乙腈 75-05-8", "top_k": 3},
                            {"query": "二甲基亚砜 DMSO", "top_k": 3},
                        ]
                    }
                ).encode("utf-8"),
                runtime,
            )
            self.assertEqual(code, 200)
            self.assertEqual(s_batch["results"][0]["hits"], s_single["hits"])

            # 紧急撤单并自动回滚
            code, rev = dispatch_request(
                "POST",
                "/api/revoke",
                json.dumps(
                    {"lot_ids": ["LOT-ACN-2026B"], "reason": "API撤单演练", "auto_rollback": True}
                ).encode("utf-8"),
                runtime,
            )
            self.assertEqual(code, 200)
            self.assertEqual(rev["switch_receipt"]["active_generation_id"], "GEN-0001")

            # 手动切换至 GEN-0002 再回滚回 GEN-0001
            code, rb = dispatch_request(
                "POST",
                "/api/rollback",
                json.dumps({"target_generation_id": "GEN-0001", "reason": "确认停留在洁净世代"}).encode("utf-8"),
                runtime,
            )
            self.assertEqual(code, 200)
            self.assertTrue(rb["consistency_proof"]["consistent"])

            code, gens = dispatch_request("GET", "/api/generations", None, runtime)
            self.assertEqual(code, 200)
            self.assertEqual(len(gens["generations"]), 2)

            code, journal = dispatch_request("GET", "/api/journal", None, runtime)
            self.assertEqual(code, 200)
            self.assertTrue(journal["consistency_proof"]["consistent"])
        finally:
            runtime.close()

    def test_cli_subcommands_commit_search_revoke_rollback(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "commit",
                    "--db",
                    str(self.db_path),
                    "--input",
                    str(self.sample_dir / "baseline_reagent_catalog.json"),
                    "--expected-lock",
                    "0",
                ]
            )
        self.assertEqual(rc, 0)
        out1 = json.loads(buf.getvalue())
        self.assertEqual(out1["commit_receipt"]["generation_id"], "GEN-0001")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                [
                    "commit",
                    "--db",
                    str(self.db_path),
                    "--input",
                    str(self.sample_dir / "delta_lot_changes.json"),
                    "--expected-lock",
                    "1",
                ]
            )
        self.assertEqual(rc2, 0)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli_main(
                [
                    "search",
                    "--db",
                    str(self.db_path),
                    "--query",
                    "乙腈 75-05-8",
                    "--top-k",
                    "3",
                ]
            )
        self.assertEqual(rc3, 0)
        search_out = json.loads(buf3.getvalue())
        self.assertEqual(search_out["generation_id"], "GEN-0002")

        buf4 = io.StringIO()
        with redirect_stdout(buf4):
            rc4 = cli_main(
                [
                    "revoke",
                    "--db",
                    str(self.db_path),
                    "--lot-id",
                    "LOT-ACN-2026B",
                    "--no-auto-rollback",
                ]
            )
        self.assertEqual(rc4, 0)

        buf5 = io.StringIO()
        with redirect_stdout(buf5):
            rc5 = cli_main(
                [
                    "rollback",
                    "--db",
                    str(self.db_path),
                    "--target-generation",
                    "GEN-0001",
                ]
            )
        self.assertEqual(rc5, 0)
        rb_out = json.loads(buf5.getvalue())
        self.assertTrue(rb_out["consistency_proof"]["consistent"])

    def test_cli_demo_and_degraded_commands_exit_zero(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        self.assertTrue(json.loads(buf_demo.getvalue())["consistency_proof"]["consistent"])

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        self.assertEqual(
            json.loads(buf_deg.getvalue())["post_recall_empty_search"]["empty_state_code"],
            "EMPTY_POST_RECALL",
        )

    def test_http_dispatch_invalid_route_and_bad_json(self) -> None:
        runtime = ReagentIndexRuntime(self.db_path)
        try:
            code_404, _ = dispatch_request("GET", "/api/nonexistent", None, runtime)
            self.assertEqual(code_404, 404)
            code_400, _ = dispatch_request("POST", "/api/commit", b"{bad-json", runtime)
            self.assertEqual(code_400, 400)
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()

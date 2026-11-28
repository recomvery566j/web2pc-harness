"""Comprehensive unit & HTTP protocol tests for Subagent 3 modules:
`protocol_oauth.py`, `bridge_lite.py`, `orchestrator.py`, `server.py`, and `config.json`.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from bridge_lite import BridgeLiteManager  # noqa: E402
from orchestrator import HarnessOrchestrator  # noqa: E402
from protocol_oauth import OAuthServer, verify_local_admin, verify_mcp_request  # noqa: E402
from server import HarnessMcpCore, load_or_init_config, make_server  # noqa: E402


class FakeDriverRegistry:
    """Deterministic stub matching `INTERFACES.md` `DriverRegistry` contract."""

    def __init__(
        self,
        workspace: Path,
        default_driver: str = "acp_stdio",
        effective_tier: str = "L3",
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.default_driver = default_driver
        self.effective_tier = effective_tier
        self.server_base_url = "http://127.0.0.1:15673"
        self.on_driver_event: Callable[[dict[str, Any]], None] | None = None
        self.dispatch_calls: list[dict[str, Any]] = []
        self.answer_calls: list[tuple[str, int, str]] = []
        self.abort_calls: list[str] = []

    def set_workspace(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()

    def set_event_callback(self, cb: Callable[[dict[str, Any]], None]) -> None:
        self.on_driver_event = cb

    def probe_all(self, force_refresh: bool = False) -> dict[str, Any]:  # noqa: ARG002
        return {
            "effective_tier": self.effective_tier,
            "recommended_driver": self.default_driver if self.effective_tier != "L0" else None,
            "tracks": {
                "host_bridge": {"tier": "L3+", "available": False, "ready": False, "reason": "stub", "detail": {}},
                "acp_stdio": {
                    "tier": "L3",
                    "available": self.default_driver == "acp_stdio",
                    "ready": self.default_driver == "acp_stdio",
                    "reason": "stub",
                    "detail": {},
                },
                "spawn_cli": {"tier": "L2", "available": False, "ready": False, "reason": "stub", "detail": {}},
                "mailbox_wait": {"tier": "L1", "available": True, "ready": True, "reason": "stub", "detail": {}},
            },
            "probed_at": 1795890000.0,
        }

    def dispatch_task(
        self,
        task: dict[str, Any],
        prompt_markdown: str,
        driver_name: str | None = None,
    ) -> dict[str, Any]:
        chosen = driver_name or self.default_driver
        tag = str(task["tag"])
        round_num = int(task.get("round") or 1)
        run_dir = self.workspace / ".harness" / "runs" / tag
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / f"prompt_r{round_num}.md").write_text(prompt_markdown, encoding="utf-8")
        rec = {
            "tag": tag,
            "round": round_num,
            "driver": chosen,
            "prompt_len": len(prompt_markdown),
        }
        self.dispatch_calls.append(rec)
        return {
            "ok": True,
            "driver": chosen,
            "mode": "pull" if chosen == "mailbox_wait" else "push",
            "pid": None if chosen == "mailbox_wait" else (40000 + len(self.dispatch_calls)),
            "worker_session_id": None if chosen == "mailbox_wait" else f"sess_{tag}_r{round_num}",
            "error": None,
        }

    def answer_interaction(self, tag: str, round_num: int, answer: str) -> dict[str, Any]:
        self.answer_calls.append((tag, round_num, answer))
        return {"ok": True, "tag": tag, "round": round_num, "delivered": True}

    def abort_task(self, task: dict[str, Any]) -> dict[str, Any]:
        self.abort_calls.append(str(task.get("tag") or ""))
        return {"ok": True, "killed": True}


class TestOrchestratorAndProtocol(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pc_harness_test_")
        self.ws = Path(self._tmp.name) / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)
        (self.ws / "hello.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

        self.local_token = "pch_unit_test_secret_token_123456"
        self.cfg = {
            "listen": {"host": "127.0.0.1", "port": 0, "bind_retry_sec": 0},
            "auth": {"enabled": True, "token": self.local_token, "health_requires_auth": False},
            "oauth": {
                "enabled": True,
                "public_base_url": "",
                "state_file": str(Path(self._tmp.name) / ".oauth_state.json"),
            },
            "workspace": {"root": str(self.ws), "ignored_dirs": []},
            "harness": {
                "max_rework_rounds": 3,
                "idle_timeout_sec": 600,
                "wall_timeout_sec": 3600,
                "missed_heartbeat_limit": 2,
            },
        }
        self.bridge = BridgeLiteManager()
        self.fake_drivers = FakeDriverRegistry(self.ws, default_driver="acp_stdio")
        self.orch = HarnessOrchestrator(
            workspace=self.ws,
            cfg=self.cfg,
            bridge=self.bridge,
            driver_registry=self.fake_drivers,
            local_token=self.local_token,
            start_monitor=False,
        )

    def tearDown(self) -> None:
        self.orch.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Test 1: 9-Tool Surface Integrity & Config Validation
    # ------------------------------------------------------------------

    def test_01_nine_tools_surface_strictly_no_write_or_exec(self) -> None:
        tools = self.orch.list_tools()
        names = [t["name"] for t in tools]
        expected = [
            "harness_bootstrap",
            "harness_dispatch",
            "harness_dispatch_batch",
            "harness_audit",
            "harness_resolve",
            "list_dir",
            "find_files",
            "grep_search",
            "read_file",
        ]
        self.assertEqual(len(tools), 9)
        self.assertEqual(names, expected)

        forbidden = {
            "write_file",
            "edit_file",
            "powershell",
            "python",
            "bash",
            "start_job",
            "get_job_status",
            "kill_job",
            "task_plan",
        }
        self.assertTrue(forbidden.isdisjoint(set(names)))

        # Calling a forbidden tool via MCP call_tool must return an error
        bad_call = self.orch.call_tool("write_file", {"path": "x.txt", "content": "nope"})
        self.assertTrue(bad_call["isError"])

        # Readonly probes work cleanly inside workspace
        rf = self.orch.call_tool("read_file", {"path": "hello.py"})
        self.assertFalse(rf["isError"])
        self.assertIn("greet", rf["content"][0]["text"])

        # Verify default config.json template on disk meets specification
        disk_cfg, _ = load_or_init_config(PROJECT_DIR / "config.json", persist_generated_token=False)
        self.assertEqual(disk_cfg["listen"]["port"], 15673)
        self.assertEqual(disk_cfg["harness"]["max_rework_rounds"], 3)
        self.assertEqual(disk_cfg["harness"]["idle_timeout_sec"], 600)
        self.assertEqual(disk_cfg["harness"]["wall_timeout_sec"], 3600)
        self.assertTrue(str(disk_cfg["auth"]["token"]).strip())

    # ------------------------------------------------------------------
    # Test 2: harness_dispatch Idempotency Lock, Scope Conflict & Parallel Disjoint Dispatch
    # ------------------------------------------------------------------

    def test_02_dispatch_idempotency_and_disjoint_parallel_scope_lock(self) -> None:
        self.bridge.register_session({"tab_id": "tab_1", "conversation_id": "cid_alpha", "focused": True})

        r1 = self.orch.harness_dispatch(
            title="Implement parser",
            objective="Build pure stdlib parser",
            scope_files=["parser.py"],
            idempotency_key="idem-key-001",
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["idempotent_replay"])
        tag1 = r1["tag"]
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 1)
        self.assertEqual(self.orch.store.get_task(tag1)["status"], "running")

        # Explicit idempotency_key replay -> never spawns 2nd worker
        r1_replay_key = self.orch.harness_dispatch(
            title="Different text but same key",
            objective="...",
            idempotency_key="idem-key-001",
        )
        self.assertTrue(r1_replay_key["ok"])
        self.assertTrue(r1_replay_key["idempotent_replay"])
        self.assertEqual(r1_replay_key["tag"], tag1)
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 1)

        # Identical active task spec without idempotency_key -> also idempotent replay
        r1_replay_spec = self.orch.harness_dispatch(
            title="Implement parser",
            objective="Build pure stdlib parser",
            scope_files=["parser.py"],
        )
        self.assertTrue(r1_replay_spec["ok"])
        self.assertTrue(r1_replay_spec["idempotent_replay"])
        self.assertEqual(r1_replay_spec["tag"], tag1)
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 1)

        # Overlapping scope_files while tag1 is unclosed -> blocked with scope_conflict
        r_conflict = self.orch.harness_dispatch(
            title="Modify parser in parallel",
            objective="Try to touch overlapping file",
            scope_files=["parser.py"],
        )
        self.assertFalse(r_conflict["ok"])
        self.assertEqual(r_conflict["error"], "scope_conflict")
        self.assertEqual(r_conflict["conflicting_tag"], tag1)
        self.assertTrue(r_conflict["conflicts"])
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 1)

        # Disjoint scope_files while tag1 is running -> allowed to run concurrently!
        r2_parallel = self.orch.harness_dispatch(
            title="Unrelated second feature",
            objective="Run concurrently on disjoint file",
            scope_files=["other.py"],
        )
        self.assertTrue(r2_parallel["ok"], r2_parallel)
        self.assertFalse(r2_parallel["idempotent_replay"])
        tag2 = r2_parallel["tag"]
        self.assertNotEqual(tag2, tag1)
        self.assertEqual(self.orch.store.get_task(tag1)["status"], "running")
        self.assertEqual(self.orch.store.get_task(tag2)["status"], "running")
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 2)

    # ------------------------------------------------------------------
    # Test 3: awaiting_approval -> answer -> done Flow & Wakeup Deduplication
    # ------------------------------------------------------------------

    def test_03_awaiting_approval_answer_done_and_wakeup_dedup(self) -> None:
        self.bridge.register_session({"tab_id": "tab_2", "conversation_id": "cid_beta", "focused": True})

        disp = self.orch.harness_dispatch(
            title="Database migration",
            objective="Add index safely",
            scope_files=["hello.py"],
        )
        tag = disp["tag"]

        # Step A: Worker asks approval question -> moves to 03_awaiting_approval & wakes web ONCE
        ask1 = self.orch.worker_ask({
            "tag": tag,
            "prompt": "Allow dropping legacy temp table?",
            "options": ["yes", "no"],
        })
        self.assertTrue(ask1["ok"])
        self.assertFalse(ask1["deduped"])
        self.assertTrue(ask1["woke_web"])
        self.assertEqual(self.orch.store.get_task(tag)["status"], "awaiting_approval")

        # Duplicate awaiting_approval report before answer -> deduped!
        ask_dup = self.orch.worker_ask({
            "tag": tag,
            "prompt": "Allow dropping legacy temp table?",
            "options": ["yes", "no"],
        })
        self.assertTrue(ask_dup["deduped"])
        self.assertFalse(ask_dup["woke_web"])

        poll1 = self.bridge.poll_tasks("tab_2", "cid_beta")
        self.assertEqual(len(poll1["tasks"]), 1)
        self.assertEqual(poll1["tasks"][0]["type"], "continue_turn")
        self.assertEqual(poll1["tasks"][0]["harness_meta"]["status"], "awaiting_approval")
        self.assertEqual(poll1["active_harness"]["status"], "awaiting_approval")
        self.bridge.complete_task(poll1["tasks"][0]["id"], {"status": "completed"})

        # Before answering, /worker/answer shows answered=False
        ans_before = self.orch.worker_get_answer(tag, 1)
        self.assertFalse(ans_before["answered"])

        # Step B: Architect answers via harness_resolve(decision="answer")
        res_ans = self.orch.harness_resolve(tag=tag, decision="answer", answer="yes, proceed")
        self.assertTrue(res_ans["ok"])
        self.assertEqual(res_ans["status"], "running")
        self.assertEqual(self.orch.store.get_task(tag)["status"], "running")

        ans_after = self.orch.worker_get_answer(tag, 1)
        self.assertTrue(ans_after["answered"])
        self.assertEqual(ans_after["answer"], "yes, proceed")

        # Step C: Worker modifies file and reports "done" -> MUST wake web a second time!
        (self.ws / "hello.py").write_text("def greet():\n    return 'hi_v2'\n", encoding="utf-8")
        rep_done = self.orch.worker_report({
            "tag": tag,
            "round": 1,
            "driver": "acp_stdio",
            "status": "done",
            "digest": "===DIGEST===\nIndex added and verified.\n===END_DIGEST===",
            "verify_exit_code": 0,
            "verify_summary": "OK",
        })
        self.assertTrue(rep_done["ok"])
        self.assertFalse(rep_done["deduped"])
        self.assertTrue(rep_done["woke_web"])
        self.assertEqual(rep_done["task_status"], "done")
        self.assertEqual(self.orch.store.get_task(tag)["status"], "done")

        # Step D: Process exit hook also reports (tag, 1, "done") AND "exited_without_report" -> BOTH deduped!
        rep_dup_done = self.orch.on_driver_event({
            "tag": tag,
            "round": 1,
            "driver": "acp_stdio",
            "status": "done",
            "digest": "duplicate exit hook",
        })
        self.assertTrue(rep_dup_done["deduped"])
        self.assertFalse(rep_dup_done["woke_web"])

        rep_dup_exit = self.orch.on_driver_event({
            "tag": tag,
            "round": 1,
            "driver": "acp_stdio",
            "status": "exited_without_report",
            "digest": "late exit fallback",
        })
        self.assertTrue(rep_dup_exit["deduped"])
        self.assertFalse(rep_dup_exit["woke_web"])

        # Only 1 wakeup queued for "done"
        poll2 = self.bridge.poll_tasks("tab_2", "cid_beta")
        self.assertEqual(len(poll2["tasks"]), 1)
        self.assertEqual(poll2["tasks"][0]["harness_meta"]["status"], "done")
        self.assertIsNone(poll2["active_harness"])

        poll3 = self.bridge.poll_tasks("tab_2", "cid_beta")
        self.assertEqual(poll3["tasks"], [])

        # Audit confirms objective diff and no plaintext token leaked into .harness/
        audit = self.orch.harness_audit(tag=tag)
        self.assertTrue(audit["ok"])
        self.assertIn("hello.py", audit["objective_diff"]["modified_files"])
        self.assertFalse(audit["scope_violation"])

        for p in (self.ws / ".harness").rglob("*"):
            if p.is_file():
                self.assertNotIn(self.local_token, p.read_text(encoding="utf-8", errors="ignore"))

    # ------------------------------------------------------------------
    # Test 4: 3 Reworks Allowed (up to R4), 4th Rework Blocked by Circuit Breaker
    # ------------------------------------------------------------------

    def test_04_three_rework_rounds_and_fourth_circuit_breaker(self) -> None:
        self.bridge.register_session({"tab_id": "tab_3", "conversation_id": "cid_gamma", "focused": True})

        disp = self.orch.harness_dispatch(title="Iterative task", objective="Pass strict checks")
        tag = disp["tag"]
        self.orch.worker_report({"tag": tag, "round": 1, "driver": "acp_stdio", "status": "failed", "digest": "R1 fail"})

        # Reworks 1, 2, 3 -> transition to rounds 2, 3, 4
        for expected_round in (2, 3, 4):
            rw = self.orch.harness_resolve(
                tag=tag,
                decision="rework",
                feedback=f"Fix issues for round {expected_round}",
            )
            self.assertTrue(rw["ok"], msg=f"rework to R{expected_round} should succeed: {rw}")
            self.assertEqual(rw["round"], expected_round)

            # Duplicate rework call while round is active -> idempotent replay, no extra process
            prev_calls = len(self.fake_drivers.dispatch_calls)
            rw_dup = self.orch.harness_resolve(
                tag=tag,
                decision="rework",
                feedback=f"Fix issues for round {expected_round}",
            )
            self.assertTrue(rw_dup["ok"])
            self.assertTrue(rw_dup["idempotent_replay"])
            self.assertEqual(len(self.fake_drivers.dispatch_calls), prev_calls)

            self.orch.worker_report({
                "tag": tag,
                "round": expected_round,
                "driver": "acp_stdio",
                "status": "failed",
                "digest": f"R{expected_round} still failing",
            })

        self.assertEqual(len(self.fake_drivers.dispatch_calls), 4)  # R1 + 3 reworks (R2, R3, R4)

        # 4th rework attempt (when current round == 4 >= 1 + 3) MUST trip circuit breaker!
        rw4 = self.orch.harness_resolve(
            tag=tag,
            decision="rework",
            feedback="Try a 4th rework",
        )
        self.assertFalse(rw4["ok"])
        self.assertTrue(rw4["circuit_broken"])
        self.assertEqual(rw4["error"], "max_rework_rounds_exceeded")
        self.assertEqual(rw4["round"], 4)
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 4)

        # Historical round reports R1..R4 are all preserved without overwriting
        for r_idx in (1, 2, 3, 4):
            rep_file = self.ws / ".harness" / "reports" / f"R-{tag}-r{r_idx}.json"
            self.assertTrue(rep_file.is_file(), f"missing report {rep_file}")

    # ------------------------------------------------------------------
    # Test 5: Turn-1 Delayed `conversation_id` Rebinding (`awaiting_cid`)
    # ------------------------------------------------------------------

    def test_05_turn1_no_cid_binds_tab_then_delayed_rebind_enqueues_wakeup(self) -> None:
        # 1. Turn-1 `/app` has tab_id but NO conversation_id yet
        reg1 = self.bridge.register_session({
            "tab_id": "tab_turn1",
            "conversation_id": None,
            "url": "https://gemini.google.com/app",
            "is_generating": True,
            "focused": True,
        })
        self.assertTrue(reg1["ok"])
        self.assertIsNone(reg1["conversation_id"])

        # 2. Gemini dispatches task during Turn 1 -> binds tab_turn1 with awaiting_cid=True
        disp = self.orch.harness_dispatch(
            title="Turn-1 bootstrap task",
            objective="Create config module",
        )
        tag = disp["tag"]
        self.assertEqual(disp["web_binding"]["tab_id"], "tab_turn1")
        self.assertIsNone(disp["web_binding"]["conversation_id"])
        self.assertTrue(disp["web_binding"]["awaiting_cid"])

        # 3. Worker finishes BEFORE Turn 1 completes -> wakeup task waits in `awaiting_cid`
        rep = self.orch.worker_report({
            "tag": tag,
            "round": 1,
            "driver": "acp_stdio",
            "status": "done",
            "digest": "Finished quickly before Turn-1 URL updated",
        })
        self.assertTrue(rep["woke_web"])

        # Polling before cid exists does NOT prematurely fire the wakeup
        early_poll = self.bridge.poll_tasks("tab_turn1", None)
        self.assertEqual(early_poll["tasks"], [])

        # 4. Turn 1 finishes and Gemini assigns `/app/cid_turn1_assigned` -> register_session rebinds!
        reg2 = self.bridge.register_session({
            "tab_id": "tab_turn1",
            "conversation_id": "cid_turn1_assigned",
            "url": "https://gemini.google.com/app/cid_turn1_assigned",
            "is_generating": False,
            "focused": True,
        })
        self.assertEqual(reg2["conversation_id"], "cid_turn1_assigned")
        self.assertEqual(len(reg2["resolved_tasks"]), 1)

        # Task JSON web_binding on disk was also rebound automatically
        saved_task = self.orch.get_task(tag)
        assert saved_task is not None
        self.assertEqual(saved_task["web_binding"]["conversation_id"], "cid_turn1_assigned")
        self.assertFalse(saved_task["web_binding"]["awaiting_cid"])

        # 5. Next poll_tasks delivers the queued continue_turn wakeup!
        ready_poll = self.bridge.poll_tasks("tab_turn1", "cid_turn1_assigned")
        self.assertEqual(len(ready_poll["tasks"]), 1)
        wake_item = ready_poll["tasks"][0]
        self.assertEqual(wake_item["type"], "continue_turn")
        self.assertEqual(wake_item["target_conversation_id"], "cid_turn1_assigned")
        self.assertEqual(wake_item["harness_meta"]["tag"], tag)

        comp = self.bridge.complete_task(wake_item["id"], {"status": "completed"})
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["task"]["status"], "completed")

    # ------------------------------------------------------------------
    # Test 6: Debounced Heartbeat Reconciliation (Ironclad Piece 4)
    # ------------------------------------------------------------------

    def test_06_heartbeat_reconcile_debounce_requires_two_misses(self) -> None:
        disp = self.orch.harness_dispatch(title="Long job", objective="Run heavy test")
        tag = disp["tag"]
        task = self.orch.get_task(tag)
        assert task is not None
        base_ts = float(task["worker_binding"]["last_heartbeat"])

        # 1st timeout miss -> warns only, stays running!
        rec1 = self.orch.reconcile_heartbeats(now=base_ts + 650.0)
        self.assertEqual(rec1["warned"], [tag])
        self.assertEqual(rec1["failed"], [])
        self.assertEqual(self.orch.get_task(tag)["status"], "running")  # type: ignore[index]

        # Worker sends a heartbeat -> resets missed_checks to 0
        hb = self.orch.worker_heartbeat({"tag": tag, "worker_session_id": "sess_1"})
        self.assertEqual(hb["status"], "running")
        fresh_ts = float(self.orch.get_task(tag)["worker_binding"]["last_heartbeat"])  # type: ignore[index]

        # Miss #1 again -> warns
        rec2 = self.orch.reconcile_heartbeats(now=fresh_ts + 650.0)
        self.assertEqual(rec2["warned"], [tag])
        self.assertEqual(rec2["failed"], [])

        # Consecutive Miss #2 -> marks failed and wakes web!
        rec3 = self.orch.reconcile_heartbeats(now=fresh_ts + 1300.0)
        self.assertEqual(rec3["failed"], [tag])
        self.assertEqual(self.orch.get_task(tag)["status"], "failed")  # type: ignore[index]

    # ------------------------------------------------------------------
    # Test 7: HTTP Server Routes, OAuth 2.0 PKCE S256 & Dual-Tier Guards
    # ------------------------------------------------------------------

    def test_07_http_server_oauth_pkce_dual_guards_and_mailbox_wait(self) -> None:
        mb_drivers = FakeDriverRegistry(self.ws, default_driver="mailbox_wait", effective_tier="L1")
        bridge = BridgeLiteManager()
        orch = HarnessOrchestrator(
            workspace=self.ws,
            cfg=self.cfg,
            bridge=bridge,
            driver_registry=mb_drivers,
            local_token=self.local_token,
            start_monitor=False,
        )
        core = HarnessMcpCore(self.cfg, orchestrator=orch, bridge=bridge, start_monitor=False)
        srv, _, port = make_server(self.cfg, core=core, oauth_state_dir=Path(self._tmp.name))
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"

        def http_req(
            method: str,
            path: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> tuple[int, dict[str, str], bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hdrs, raw
            finally:
                conn.close()

        try:
            # 1. /healthz is public and lists the 9 tools
            st, _, raw = http_req("GET", "/healthz")
            self.assertEqual(st, 200)
            health = json.loads(raw.decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertEqual(len(health["tools"]), 9)

            # 2. OAuth metadata + dynamic registration + PKCE S256 authorize & token flow
            st, _, raw = http_req("GET", "/.well-known/oauth-authorization-server")
            self.assertEqual(st, 200)
            as_meta = json.loads(raw.decode("utf-8"))
            self.assertIn("S256", as_meta["code_challenge_methods_supported"])

            st, _, raw = http_req("GET", "/.well-known/oauth-protected-resource")
            self.assertEqual(st, 200)

            redirect_uri = "https://gemini.google.com/oauth/callback"
            st, _, raw = http_req(
                "POST",
                "/register",
                body=json.dumps({
                    "client_name": "Gemini Web Connector",
                    "redirect_uris": [redirect_uri],
                    "token_endpoint_auth_method": "none",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st, 201)
            client_id = json.loads(raw.decode("utf-8"))["client_id"]

            verifier = "pkce_verifier_secret_string_for_s256_validation_987654321"
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest())
                .decode("ascii")
                .rstrip("=")
            )

            auth_qs = urllib.parse.urlencode({
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": "xyz123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            })
            st, _, _ = http_req("GET", f"/authorize?{auth_qs}")
            self.assertEqual(st, 200)

            form_body = urllib.parse.urlencode({
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": "xyz123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "password": self.local_token,
            }).encode("utf-8")
            st, hdrs, _ = http_req(
                "POST",
                "/authorize",
                body=form_body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 302)
            loc_q = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
            code = loc_q["code"][0]

            tok_form = urllib.parse.urlencode({
                "grant_type": "authorization_code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code": code,
                "code_verifier": verifier,
            }).encode("utf-8")
            st, _, raw = http_req(
                "POST",
                "/token",
                body=tok_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 200)
            tok_data = json.loads(raw.decode("utf-8"))
            oauth_token = tok_data["access_token"]
            refresh_token = tok_data["refresh_token"]

            # Refresh token rotation works
            ref_form = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }).encode("utf-8")
            st, _, raw = http_req(
                "POST",
                "/token",
                body=ref_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 200)
            oauth_token = json.loads(raw.decode("utf-8"))["access_token"]

            # 3. Dual-tier guard check:
            # OAuth token CAN access /mcp
            self.assertTrue(verify_mcp_request({"Authorization": f"Bearer {oauth_token}"}, oauth_server=srv.oauth))
            self.assertFalse(verify_local_admin({"Authorization": f"Bearer {oauth_token}"}, oauth_server=srv.oauth))

            st, _, raw = http_req(
                "POST",
                "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {oauth_token}",
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(st, 200)
            mcp_tools = json.loads(raw.decode("utf-8"))["result"]["tools"]
            self.assertEqual(len(mcp_tools), 9)

            # OAuth token MUST be rejected (403) on /bridge/* and /worker/*
            st_b, _, _ = http_req("GET", "/bridge/status", headers={"Authorization": f"Bearer {oauth_token}"})
            self.assertEqual(st_b, 403)
            st_w, _, _ = http_req("GET", "/worker/status", headers={"Authorization": f"Bearer {oauth_token}"})
            self.assertEqual(st_w, 403)

            # 4. Local auth.token succeeds on /bridge/* and /worker/* (full L1 mailbox_wait flow)
            local_hdrs = {"X-Auth-Token": self.local_token, "Content-Type": "application/json"}

            # Userscript endpoint dynamically injects local URL and token
            st_js, _, js_raw = http_req("GET", f"/bridge/pc-mcp-dual-bridge.user.js?token={self.local_token}")
            self.assertEqual(st_js, 200)
            js_txt = js_raw.decode("utf-8")
            self.assertIn(base, js_txt)
            self.assertIn(self.local_token, js_txt)

            # Register session & dispatch via MCP
            http_req(
                "POST",
                "/bridge/session",
                body=json.dumps({"tab_id": "tab_http", "conversation_id": "cid_http"}).encode("utf-8"),
                headers=local_hdrs,
            )
            st_d, _, raw_d = http_req(
                "POST",
                "/mcp",
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "harness_dispatch",
                        "arguments": {
                            "title": "Mailbox task",
                            "objective": "Test wait_poll claim",
                            "driver": "mailbox_wait",
                        },
                    },
                }).encode("utf-8"),
                headers={"Authorization": f"Bearer {oauth_token}", "Content-Type": "application/json"},
            )
            self.assertEqual(st_d, 200)
            disp_payload = json.loads(json.loads(raw_d.decode("utf-8"))["result"]["content"][0]["text"])
            self.assertEqual(disp_payload["status"], "queued")
            mb_tag = disp_payload["tag"]

            # Worker claims queued task via POST /worker/wait_poll
            st_wp, _, raw_wp = http_req(
                "POST",
                "/worker/wait_poll",
                body=json.dumps({"worker_id": "w1", "session_id": "s1", "poll_only": True}).encode("utf-8"),
                headers=local_hdrs,
            )
            self.assertEqual(st_wp, 200)
            wp_data = json.loads(raw_wp.decode("utf-8"))
            self.assertTrue(wp_data["claimed"])
            self.assertEqual(wp_data["task"]["tag"], mb_tag)
            self.assertIn(mb_tag, wp_data["prompt_markdown"])

            # GET /bridge/tasks exposes active_harness while worker is running
            st_pt, _, raw_pt = http_req(
                "GET",
                "/bridge/tasks?tab_id=tab_http&conversation_id=cid_http",
                headers=local_hdrs,
            )
            self.assertEqual(st_pt, 200)
            pt_data = json.loads(raw_pt.decode("utf-8"))
            self.assertEqual(pt_data["active_harness"]["tag"], mb_tag)
            self.assertEqual(pt_data["active_harness"]["status"], "running")

            # POST /bridge/nudge_audit enqueues manual audit wakeup
            st_na, _, raw_na = http_req(
                "POST",
                "/bridge/nudge_audit",
                body=json.dumps({"tab_id": "tab_http", "conversation_id": "cid_http"}).encode("utf-8"),
                headers=local_hdrs,
            )
            self.assertEqual(st_na, 200)
            self.assertTrue(json.loads(raw_na.decode("utf-8"))["ok"])

            # Worker submits final report via POST /worker/report
            st_rp, _, raw_rp = http_req(
                "POST",
                "/worker/report",
                body=json.dumps({
                    "tag": mb_tag,
                    "round": 1,
                    "driver": "mailbox_wait",
                    "worker_session_id": "s1",
                    "status": "done",
                    "digest": "All mailbox checks green",
                    "verify_exit_code": 0,
                    "verify_summary": "1 passed",
                    "raw_log_path": None,
                }).encode("utf-8"),
                headers=local_hdrs,
            )
            self.assertEqual(st_rp, 200)
            rp_data = json.loads(raw_rp.decode("utf-8"))
            self.assertTrue(rp_data["ok"])
            self.assertFalse(rp_data["deduped"])
            self.assertTrue(rp_data["woke_web"])
            self.assertEqual(rp_data["task_status"], "done")
        finally:
            srv.shutdown()
            srv.server_close()

    # ------------------------------------------------------------------
    # Test 8: Batch Parallel DAG Dispatch & Batch Barrier Wakeup
    # ------------------------------------------------------------------

    def test_08_batch_parallel_dag_and_barrier_wakeup(self) -> None:
        self.bridge.register_session({"tab_id": "tab_batch", "conversation_id": "cid_batch", "focused": True})
        (self.ws / "a.py").write_text("A = 0\n", encoding="utf-8")
        (self.ws / "b.py").write_text("B = 0\n", encoding="utf-8")
        (self.ws / "c.py").write_text("C = 0\n", encoding="utf-8")

        # Overlapping batch without dependency must be rejected atomically before creating any task
        bad_batch = self.orch.harness_dispatch_batch(
            tasks=[
                {"tag": "T-BAD-1", "title": "A1", "objective": "Edit a.py", "scope_files": ["a.py"]},
                {"tag": "T-BAD-2", "title": "A2", "objective": "Also edit a.py", "scope_files": ["a.py"]},
            ]
        )
        self.assertFalse(bad_batch["ok"])
        self.assertEqual(bad_batch["error"], "scope_conflict")
        self.assertIsNone(self.orch.store.get_task("T-BAD-1"))

        # Valid DAG batch: T-01 (a.py), T-02 (b.py), T-03 (c.py, depends_on=[T-01, T-02])
        res = self.orch.harness_dispatch_batch(
            batch_id="B-TEST-08",
            tasks=[
                {"tag": "T-01", "title": "Task A", "objective": "Update a.py", "scope_files": ["a.py"]},
                {"tag": "T-02", "title": "Task B", "objective": "Update b.py", "scope_files": ["b.py"]},
                {
                    "tag": "T-03",
                    "title": "Task C",
                    "objective": "Integrate a & b into c.py",
                    "scope_files": ["c.py"],
                    "depends_on": ["T-01", "T-02"],
                },
            ],
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["batch_id"], "B-TEST-08")
        self.assertEqual(set(res["launched_tags"]), {"T-01", "T-02"})
        self.assertEqual(res["waiting_tags"], ["T-03"])
        self.assertEqual(self.orch.store.get_task("T-01")["status"], "running")
        self.assertEqual(self.orch.store.get_task("T-02")["status"], "running")
        self.assertEqual(self.orch.store.get_task("T-03")["status"], "waiting_deps")
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 2)

        # Bootstrap reports worker_roster & active_tasks accurately
        boot = self.orch.harness_bootstrap()
        self.assertTrue(boot["ok"])
        self.assertIn("worker_roster", boot)
        self.assertEqual(len(boot["active_tasks"]), 3)
        self.assertEqual(boot["active_harness"]["batch_id"], "B-TEST-08")
        self.assertEqual(boot["active_harness"]["total_in_batch"], 3)
        self.assertEqual(boot["active_harness"]["active_count"], 3)

        # T-01 finishes -> barrier holds wakeup (T-02 still running, T-03 waiting_deps)
        (self.ws / "a.py").write_text("A = 1\n", encoding="utf-8")
        rep1 = self.orch.worker_report({
            "tag": "T-01",
            "round": 1,
            "status": "done",
            "digest": "Updated a.py",
            "verify_exit_code": 0,
        })
        self.assertTrue(rep1["ok"])
        self.assertFalse(rep1["woke_web"])
        self.assertTrue(rep1["held_by_batch_barrier"])
        self.assertEqual(self.orch.store.get_task("T-03")["status"], "waiting_deps")
        self.assertEqual(self.bridge.poll_tasks("tab_batch", "cid_batch")["tasks"], [])

        # T-02 finishes -> T-03 automatically snapshots & launches, barrier STILL holds wakeup!
        (self.ws / "b.py").write_text("B = 2\n", encoding="utf-8")
        rep2 = self.orch.worker_report({
            "tag": "T-02",
            "round": 1,
            "status": "done",
            "digest": "Updated b.py",
            "verify_exit_code": 0,
        })
        self.assertTrue(rep2["ok"])
        self.assertFalse(rep2["woke_web"])
        self.assertTrue(rep2["held_by_batch_barrier"])
        self.assertEqual(self.orch.store.get_task("T-03")["status"], "running")
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 3)
        self.assertEqual(self.bridge.poll_tasks("tab_batch", "cid_batch")["tasks"], [])

        # T-03 finishes -> all settled! Barrier fires ONE consolidated browser wakeup!
        (self.ws / "c.py").write_text("C = 3\n", encoding="utf-8")
        rep3 = self.orch.worker_report({
            "tag": "T-03",
            "round": 1,
            "status": "done",
            "digest": "Integrated c.py",
            "verify_exit_code": 0,
        })
        self.assertTrue(rep3["ok"])
        self.assertTrue(rep3["woke_web"])
        self.assertFalse(rep3["held_by_batch_barrier"])

        poll = self.bridge.poll_tasks("tab_batch", "cid_batch")
        self.assertEqual(len(poll["tasks"]), 1)
        wake_prompt = poll["tasks"][0]["prompt"]
        self.assertIn("batch: B-TEST-08", wake_prompt)
        self.assertIn("T-01", wake_prompt)
        self.assertIn("T-02", wake_prompt)
        self.assertIn("T-03", wake_prompt)

    # ------------------------------------------------------------------
    # Test 9: DAG Dependency Failure Cascade (`skipped_dep_failed`)
    # ------------------------------------------------------------------

    def test_09_dag_dependency_failure_cascade(self) -> None:
        self.bridge.register_session({"tab_id": "tab_fail", "conversation_id": "cid_fail", "focused": True})

        res = self.orch.harness_dispatch_batch(
            batch_id="B-FAIL-09",
            tasks=[
                {"id": "step1", "tag": "T-F01", "title": "Step 1", "objective": "Build core", "scope_files": ["a.py"]},
                {
                    "id": "step2",
                    "tag": "T-F02",
                    "title": "Step 2",
                    "objective": "Use core",
                    "scope_files": ["b.py"],
                    "depends_on": ["step1"],
                },
            ],
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.orch.store.get_task("T-F01")["status"], "running")
        self.assertEqual(self.orch.store.get_task("T-F02")["status"], "waiting_deps")

        # T-F01 fails -> T-F02 cascades to skipped_dep_failed and batch barrier wakes web immediately!
        rep = self.orch.worker_report({
            "tag": "T-F01",
            "round": 1,
            "status": "failed",
            "digest": "Syntax error in core",
            "verify_exit_code": 1,
        })
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["woke_web"])
        self.assertFalse(rep["held_by_batch_barrier"])
        self.assertEqual(self.orch.store.get_task("T-F01")["status"], "failed")
        self.assertEqual(self.orch.store.get_task("T-F02")["status"], "skipped_dep_failed")
        self.assertEqual(len(self.fake_drivers.dispatch_calls), 1)

        poll = self.bridge.poll_tasks("tab_fail", "cid_fail")
        self.assertEqual(len(poll["tasks"]), 1)
        self.assertIn("T-F01", poll["tasks"][0]["prompt"])
        self.assertIn("T-F02", poll["tasks"][0]["prompt"])
        self.assertIn("skipped_dep_failed", poll["tasks"][0]["prompt"])

    # ------------------------------------------------------------------
    # Test 10: Concurrent Sibling-Scope Audit Exemption & Safe Rollback
    # ------------------------------------------------------------------

    def test_10_concurrent_sibling_scope_audit_and_safe_rollback(self) -> None:
        self.bridge.register_session({"tab_id": "tab_sib", "conversation_id": "cid_sib", "focused": True})
        (self.ws / "a.py").write_bytes(b"A = 'orig'\r\n")
        (self.ws / "b.py").write_bytes(b"B = 'orig'\r\n")

        res = self.orch.harness_dispatch_batch(
            batch_id="B-SIB-10",
            tasks=[
                {"tag": "T-S01", "title": "Edit A", "objective": "Update a.py", "scope_files": ["a.py"]},
                {"tag": "T-S02", "title": "Edit B", "objective": "Update b.py", "scope_files": ["b.py"]},
            ],
        )
        self.assertTrue(res["ok"], res)

        # Both workers modify their respective scoped files, plus T-S01 creates rogue.txt
        (self.ws / "a.py").write_bytes(b"A = 'modified_by_T1'\r\n")
        (self.ws / "b.py").write_bytes(b"B = 'modified_by_T2'\r\n")
        (self.ws / "rogue.txt").write_text("unauthorized edit\n", encoding="utf-8")

        self.orch.worker_report({"tag": "T-S01", "round": 1, "status": "done", "digest": "Done A"})
        self.orch.worker_report({"tag": "T-S02", "round": 1, "status": "done", "digest": "Done B"})

        # Audit T-S01: b.py MUST be exempted into sibling_scoped_files; ONLY rogue.txt flagged!
        audit1 = self.orch.harness_audit(tag="T-S01")
        self.assertTrue(audit1["ok"])
        self.assertTrue(audit1["scope_violation"])
        self.assertEqual(audit1["out_of_scope_files"], ["rogue.txt"])
        self.assertEqual(audit1["sibling_scoped_files"], ["b.py"])
        self.assertEqual(audit1["objective_diff"]["changed_files"], ["a.py", "rogue.txt"])
        self.assertNotIn("b.py", audit1["objective_diff"]["changed_files"])

        # Abort T-S01 with rollback=True: restores a.py & deletes rogue.txt, while keeping b.py intact!
        ab1 = self.orch.harness_resolve(tag="T-S01", decision="abort", rollback=True)
        self.assertTrue(ab1["ok"], ab1)
        self.assertEqual((self.ws / "a.py").read_bytes(), b"A = 'orig'\r\n")
        self.assertFalse((self.ws / "rogue.txt").exists())
        self.assertEqual((self.ws / "b.py").read_bytes(), b"B = 'modified_by_T2'\r\n")
        self.assertIn("b.py", ab1["rollback_detail"]["skipped_sibling_files"])

        # Batch audit confirms T-S02 is clean after T-S01 rollback
        batch_audit = self.orch.harness_audit(batch_id="B-SIB-10")
        self.assertTrue(batch_audit["ok"])
        self.assertEqual(batch_audit["batch_summary"]["scope_violation_tags"], [])

        # Approve T-S02 cleanly
        app2 = self.orch.harness_resolve(tag="T-S02", decision="approve")
        self.assertTrue(app2["ok"])
        self.assertEqual(app2["resolution"], "approved")


if __name__ == "__main__":
    unittest.main()

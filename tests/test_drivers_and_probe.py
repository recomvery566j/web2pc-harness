"""Unit tests for 4-track DriverRegistry, 0-token probes, ACP stdio gate, spawn_cli timers, and worker_ctl CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import drivers  # noqa: E402
import worker_ctl  # noqa: E402


MOCK_ACP_SERVER_CODE = r'''
import json
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")
sys.stdin.reconfigure(encoding="utf-8")

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
loaded_sessions = set()

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True},
                "agentInfo": {"name": "mock-acp", "version": "0.1.0"},
            },
        })
    elif method == "session/load":
        sid = msg["params"]["sessionId"]
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"sessionId": sid},
        })
    elif method == "session/new":
        sid = "acp_sess_mock_01"
        loaded_sessions.add(sid)
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"sessionId": sid},
        })
    elif method == "session/cancel":
        sys.exit(0)
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Inspecting workspace files...\n"},
                },
            },
        })

        # Trigger server-to-client permission gate
        perm_req_id = "perm_gate_99"
        send({
            "jsonrpc": "2.0",
            "id": perm_req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "toolCall": {"title": "Apply schema migration v2?"},
                "options": [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                ],
            },
        })

        if mode == "hang_in_gate":
            # Wait until session/cancel or answer arrives
            for inner in sys.stdin:
                inner_s = inner.strip()
                if not inner_s:
                    continue
                inner_msg = json.loads(inner_s)
                if inner_msg.get("method") == "session/cancel":
                    sys.exit(0)
                if inner_msg.get("id") == perm_req_id:
                    break
            time.sleep(10)
            sys.exit(0)

        # Wait for client response to perm_gate_99
        chosen_opt = "unknown"
        for inner in sys.stdin:
            inner_s = inner.strip()
            if not inner_s:
                continue
            inner_msg = json.loads(inner_s)
            if inner_msg.get("id") == perm_req_id:
                res = inner_msg.get("result") or {}
                outcome = res.get("outcome") or {}
                chosen_opt = outcome.get("optionId") or res.get("answer") or "none"
                break

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {
                        "type": "text",
                        "text": (
                            f"Permission resolved ({chosen_opt}).\n"
                            "===DIGEST===\n"
                            f"ACP mock completed with decision={chosen_opt}; 5/5 tests green.\n"
                            "===END_DIGEST===\n"
                        ),
                    },
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"stopReason": "end_turn"},
        })
        sys.exit(0)
'''


class _BridgeSpyHandler(BaseHTTPRequestHandler):
    """Simulates dsh-mcp-bridge where GET /mcp returns 405 and records any HTTP traffic."""

    recorded_requests: list[tuple[str, str]] = []

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
        return

    def do_GET(self) -> None:  # noqa: N802
        self.__class__.recorded_requests.append(("GET", self.path))
        self.send_response(405)
        self.end_headers()
        self.wfile.write(b"Method Not Allowed")

    def do_POST(self) -> None:  # noqa: N802
        self.__class__.recorded_requests.append(("POST", self.path))
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        req = json.loads(raw)
        resp = {"jsonrpc": "2.0", "id": req.get("id"), "result": {}}
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestDriversAndProbe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pc_harness_drv_test_")
        self.ws = Path(self._tmp.name) / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Utility & Probe Tier Determination Tests
    # ------------------------------------------------------------------

    def test_utilities_and_ps1_argv_wrapping(self) -> None:
        jpath = self.ws / ".harness" / "nested" / "state.json"
        drivers.atomic_write_json(jpath, {"hello": "世界", "count": 3})
        self.assertEqual(drivers.read_json_safe(jpath), {"hello": "世界", "count": 3})
        self.assertEqual(drivers.read_json_safe(self.ws / "missing.json", default={"d": 1}), {"d": 1})

        env = drivers.build_worker_env({"PC_HARNESS_TAG": "T-01"})
        self.assertEqual(env["PC_HARNESS_WORKER"], "1")
        self.assertEqual(env["PC_HARNESS_TAG"], "T-01")
        self.assertIn("127.0.0.1", env["NO_PROXY"])

        raw_out = "noise line 1\n===DIGEST===\nFixed parser bug; 3 tests OK.\n===END_DIGEST===\ntrailing"
        self.assertEqual(drivers.extract_digest(raw_out), "Fixed parser bug; 3 tests OK.")

        if drivers.IS_WINDOWS:
            fake_bin_dir = self.ws / "fake_bin"
            fake_bin_dir.mkdir(parents=True, exist_ok=True)
            fake_ps1 = fake_bin_dir / "dsh.ps1"
            fake_cmd = fake_bin_dir / "dsh.cmd"
            fake_ps1.write_text("Write-Output 'ok'\n", encoding="utf-8")
            fake_cmd.write_text("@echo off\r\n", encoding="utf-8")

            # Even if shutil.which returns dsh.cmd, sibling dsh.ps1 is preferred via powershell -File (shell=False)!
            norm, err = drivers.normalize_spawn_argv([str(fake_cmd), "--profile", "acp"])
            self.assertIsNone(err)
            assert norm is not None
            self.assertTrue(norm[0].lower().endswith("powershell.exe"))
            self.assertIn("-ExecutionPolicy", norm)
            self.assertIn("Bypass", norm)
            self.assertIn("-File", norm)
            self.assertIn(str(fake_ps1), norm)
            self.assertEqual(norm[-2:], ["--profile", "acp"])

    def test_probe_all_tiers_and_never_get_mcp(self) -> None:
        _BridgeSpyHandler.recorded_requests = []
        spy_server = ThreadingHTTPServer(("127.0.0.1", 0), _BridgeSpyHandler)
        port = spy_server.server_address[1]
        srv_thread = threading.Thread(target=spy_server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            disc_path = Path(self._tmp.name) / "mcp-bridge.json"
            profile_path = self.ws / ".harness" / "worker_profile.json"
            waiters_path = self.ws / ".harness" / "runtime" / "waiters.json"

            # Case A: Nothing configured, mock no ACP binaries in PATH -> L0
            drivers.atomic_write_json(
                profile_path,
                {"host_bridge": {"discovery_path": str(disc_path)}},
            )
            with mock.patch("drivers._resolve_executable", return_value=None):
                reg = drivers.DriverRegistry(self.ws)
                p0 = reg.probe_all(force_refresh=True)
                self.assertEqual(p0["effective_tier"], "L0")
                self.assertIsNone(p0["recommended_driver"])

            # Case B: ACP binary exists in PATH, but not enabled -> available=True, ready=False (still L0)
            fake_dsh = Path(self._tmp.name) / ("dsh.ps1" if drivers.IS_WINDOWS else "dsh")
            fake_dsh.write_text("# mock\n", encoding="utf-8")

            def _fake_resolve(exe: str, workspace=None):  # noqa: ANN001
                if exe in ("dsh", str(fake_dsh)):
                    return str(fake_dsh)
                if exe.lower().endswith("powershell.exe"):
                    return r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
                return None

            with mock.patch("drivers._resolve_executable", side_effect=_fake_resolve):
                p_avail = reg.probe_all(force_refresh=True)
                self.assertTrue(p_avail["tracks"]["acp_stdio"]["available"])
                self.assertFalse(p_avail["tracks"]["acp_stdio"]["ready"])
                self.assertEqual(p_avail["effective_tier"], "L0")

                # Enable acp_stdio in worker_profile.json -> L3 ready!
                drivers.atomic_write_json(
                    profile_path,
                    {
                        "host_bridge": {"discovery_path": str(disc_path)},
                        "acp_stdio": {"enabled": True},
                    },
                )
                p_l3 = reg.probe_all(force_refresh=True)
                self.assertTrue(p_l3["tracks"]["acp_stdio"]["ready"])
                self.assertEqual(p_l3["effective_tier"], "L3")
                self.assertEqual(p_l3["recommended_driver"], "acp_stdio")

                # Case C: Add active waiter (<= 35s) -> live mailbox_wait prioritized over idle auto-spawn acp_stdio unless preferred_driver set
                drivers.atomic_write_json(
                    waiters_path,
                    {
                        "waiters": {
                            "w-live": {
                                "worker_id": "w-live",
                                "session_id": "s-1",
                                "last_seen": time.time() - 5.0,
                            },
                            "w-stale": {
                                "worker_id": "w-stale",
                                "session_id": "s-0",
                                "last_seen": time.time() - 120.0,
                            },
                        }
                    },
                )
                p_wait = reg.probe_all(force_refresh=True)
                self.assertTrue(p_wait["tracks"]["mailbox_wait"]["ready"])
                self.assertEqual(p_wait["tracks"]["mailbox_wait"]["detail"]["active_waiters"], 1)
                self.assertEqual(p_wait["recommended_driver"], "mailbox_wait")
                self.assertEqual(p_wait["effective_tier"], "L1")

                # Setting preferred_driver="acp_stdio" overrides priority to L3
                drivers.atomic_write_json(
                    profile_path,
                    {
                        "preferred_driver": "acp_stdio",
                        "host_bridge": {"discovery_path": str(disc_path)},
                        "acp_stdio": {"enabled": True},
                    },
                )
                p_pref = reg.probe_all(force_refresh=True)
                self.assertEqual(p_pref["recommended_driver"], "acp_stdio")
                self.assertEqual(p_pref["effective_tier"], "L3")

            # Case D: Live host_bridge (running=True, alive PID, open TCP port) -> L3+ AND strictly 0 GET /mcp!
            drivers.atomic_write_json(
                profile_path,
                {"host_bridge": {"discovery_path": str(disc_path)}},
            )
            drivers.atomic_write_json(
                disc_path,
                {
                    "version": 1,
                    "running": True,
                    "pid": os.getpid(),
                    "host": "127.0.0.1",
                    "port": port,
                    "url": f"http://127.0.0.1:{port}/mcp",
                    "token": "secret_bridge_tok",
                },
            )
            p_hb = reg.probe_all(force_refresh=True)
            self.assertEqual(p_hb["effective_tier"], "L3+")
            self.assertEqual(p_hb["recommended_driver"], "host_bridge")
            self.assertTrue(p_hb["tracks"]["host_bridge"]["ready"])
            # Verify ZERO GET /mcp requests hit the bridge server!
            get_reqs = [r for r in _BridgeSpyHandler.recorded_requests if r[0] == "GET"]
            self.assertEqual(get_reqs, [], "probe_all MUST NEVER send GET /mcp to dsh-mcp-bridge!")
        finally:
            spy_server.shutdown()
            spy_server.server_close()

    # ------------------------------------------------------------------
    # 2. ACP Stdio Full Lifecycle (initialize -> session/new -> request_permission -> answer -> DIGEST + abort)
    # ------------------------------------------------------------------

    def test_acp_stdio_permission_gate_and_digest(self) -> None:
        acp_script = Path(self._tmp.name) / "mock_acp_server.py"
        acp_script.write_text(MOCK_ACP_SERVER_CODE, encoding="utf-8")

        drivers.atomic_write_json(
            self.ws / ".harness" / "worker_profile.json",
            {
                "preferred_driver": "acp_stdio",
                "acp_stdio": {
                    "enabled": True,
                    "argv": [sys.executable, "-u", str(acp_script), "normal"],
                },
            },
        )

        events: list[dict] = []
        gate_arrived = threading.Event()
        done_arrived = threading.Event()

        def _on_event(ev: dict) -> None:
            events.append(ev)
            if ev["status"] == "awaiting_approval":
                gate_arrived.set()
            elif ev["status"] in ("done", "failed"):
                done_arrived.set()

        reg = drivers.DriverRegistry(self.ws, local_token="tok_xyz_secret", on_driver_event=_on_event)
        task = {"tag": "T-ACP-01", "round": 1, "worker_binding": {}}
        disp = reg.dispatch_task(task, "# Task T-ACP-01\nRun migration and verify.")
        self.assertTrue(disp["ok"], msg=str(disp))
        self.assertEqual(disp["driver"], "acp_stdio")
        self.assertEqual(disp["worker_session_id"], "acp_sess_mock_01")
        self.assertTrue((self.ws / ".harness" / "runs" / "T-ACP-01" / "prompt_r1.md").is_file())

        # Wait for permission gate event
        self.assertTrue(gate_arrived.wait(timeout=8.0), "Timed out waiting for ACP session/request_permission")
        gate_ev = events[0]
        self.assertEqual(gate_ev["status"], "awaiting_approval")
        self.assertIn("Apply schema migration v2?", gate_ev["question"]["prompt"])
        self.assertIn("allow-once", gate_ev["question"]["options"])

        # Answer interaction -> unlocks threading.Event and writes JSON-RPC response to ACP server
        ans_res = reg.answer_interaction("T-ACP-01", 1, "allow")
        self.assertTrue(ans_res["ok"])
        self.assertTrue(ans_res["delivered_in_memory"])
        self.assertTrue(Path(ans_res["answer_file"]).is_file())

        self.assertTrue(done_arrived.wait(timeout=8.0), "Timed out waiting for ACP completion")
        final_ev = events[-1]
        self.assertEqual(final_ev["status"], "done")
        self.assertEqual(final_ev["worker_session_id"], "acp_sess_mock_01")
        self.assertEqual(
            final_ev["digest"],
            "ACP mock completed with decision=allow-once; 5/5 tests green.",
        )

        raw_log = (self.ws / final_ev["raw_log_path"]).read_text(encoding="utf-8")
        self.assertIn("session/request_permission", raw_log)
        self.assertIn("ACP mock completed", raw_log)

        # Round 2: verify session/load resume path + mailbox_wait queued_for_waiter
        done_arrived.clear()
        gate_arrived.clear()
        disp_r2 = reg.dispatch_task(
            {
                "tag": "T-ACP-01",
                "round": 2,
                "worker_binding": {"driver": "acp_stdio", "worker_session_id": "acp_sess_resumed_77"},
            },
            "# Rework Round 2",
        )
        self.assertTrue(disp_r2["ok"])
        self.assertEqual(disp_r2["mode"], "session_resumed")
        self.assertEqual(disp_r2["worker_session_id"], "acp_sess_resumed_77")
        self.assertTrue(gate_arrived.wait(timeout=8.0))
        reg.answer_interaction("T-ACP-01", 2, "reject-once")
        self.assertTrue(done_arrived.wait(timeout=8.0))
        self.assertIn("decision=reject-once", events[-1]["digest"])

        disp_mw = reg.dispatch_task(
            {"tag": "T-MW-01", "round": 1, "worker_binding": {}},
            "# Waiter Task",
            driver_name="mailbox_wait",
        )
        self.assertTrue(disp_mw["ok"])
        self.assertEqual(disp_mw["mode"], "queued_for_waiter")
        self.assertTrue((self.ws / ".harness" / "runs" / "T-MW-01" / "prompt_r1.md").is_file())

    def test_acp_stdio_abort_releases_suspended_gate(self) -> None:
        acp_script = Path(self._tmp.name) / "mock_acp_hang.py"
        acp_script.write_text(MOCK_ACP_SERVER_CODE, encoding="utf-8")

        drivers.atomic_write_json(
            self.ws / ".harness" / "worker_profile.json",
            {
                "acp_stdio": {
                    "enabled": True,
                    "argv": [sys.executable, "-u", str(acp_script), "hang_in_gate"],
                },
            },
        )
        gate_arrived = threading.Event()
        reg = drivers.DriverRegistry(
            self.ws,
            on_driver_event=lambda ev: gate_arrived.set() if ev["status"] == "awaiting_approval" else None,
        )
        task = {"tag": "T-ACP-ABORT", "round": 1, "worker_binding": {}}
        disp = reg.dispatch_task(task, "Trigger gate then abort", driver_name="acp_stdio")
        self.assertTrue(disp["ok"])
        pid = disp["pid"]
        self.assertTrue(gate_arrived.wait(timeout=8.0))

        abort_res = reg.abort_task(
            {
                "tag": "T-ACP-ABORT",
                "round": 1,
                "worker_binding": {"driver": "acp_stdio", "pid": pid, "worker_session_id": disp["worker_session_id"]},
            }
        )
        self.assertTrue(abort_res["ok"])
        self.assertTrue(abort_res["cancelled_interaction"])
        time.sleep(0.25)
        self.assertFalse(drivers.is_pid_alive(pid))

    # ------------------------------------------------------------------
    # 3. `spawn_cli` Dual-Timer Idle Timeout & Exit Auto-Fallback Report
    # ------------------------------------------------------------------

    def test_spawn_cli_idle_timeout_kills_process_tree(self) -> None:
        child_pid_file = Path(self._tmp.name) / "grandchild.pid"
        hang_worker = Path(self._tmp.name) / "hang_worker.py"
        hang_worker.write_text(
            "import subprocess, sys, time\n"
            f"sub = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(child_pid_file)!r}, 'w', encoding='utf-8').write(str(sub.pid))\n"
            "print('worker started, going silent...', flush=True)\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )

        drivers.atomic_write_json(
            self.ws / ".harness" / "worker_profile.json",
            {
                "spawn_cli": {
                    "argv": [sys.executable, "-u", str(hang_worker)],
                    "idle_timeout_sec": 0.4,
                    "wall_timeout_sec": 10.0,
                    "exit_grace_sec": 0.05,
                }
            },
        )

        done_ev = threading.Event()
        captured: list[dict] = []
        reg = drivers.DriverRegistry(
            self.ws,
            on_driver_event=lambda e: (captured.append(e), done_ev.set()),
        )
        disp = reg.dispatch_task({"tag": "T-IDLE-01", "round": 1}, "Test idle kill", driver_name="spawn_cli")
        self.assertTrue(disp["ok"])
        self.assertTrue(done_ev.wait(timeout=8.0), "Expected idle timeout failure event")

        ev = captured[-1]
        self.assertEqual(ev["status"], "failed")
        self.assertIn("idle timeout", ev["digest"].lower())
        self.assertFalse(drivers.is_pid_alive(disp["pid"]))
        if child_pid_file.is_file():
            grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.15)
            self.assertFalse(drivers.is_pid_alive(grandchild_pid), "Grandchild process MUST be killed by taskkill /T!")

    def test_spawn_cli_exit_auto_fallback_reports(self) -> None:
        # 1) Exits 0 without report or ===DIGEST=== -> status == "exited_without_report"
        silent_worker = Path(self._tmp.name) / "silent_exit.py"
        silent_worker.write_text(
            "import os, sys\n"
            "assert os.environ.get('PC_HARNESS_WORKER') == '1'\n"
            "print('Modified foo.py and ran quick check', flush=True)\n",
            encoding="utf-8",
        )
        drivers.atomic_write_json(
            self.ws / ".harness" / "worker_profile.json",
            {
                "spawn_cli": {
                    "argv": [sys.executable, "-u", str(silent_worker)],
                    "exit_grace_sec": 0.15,
                }
            },
        )
        ev_wait1 = threading.Event()
        events1: list[dict] = []
        reg = drivers.DriverRegistry(self.ws, on_driver_event=lambda e: (events1.append(e), ev_wait1.set()))
        reg.dispatch_task({"tag": "T-FALLBACK-1", "round": 1}, "Prompt 1", driver_name="spawn_cli")
        self.assertTrue(ev_wait1.wait(timeout=5.0))
        self.assertEqual(events1[-1]["status"], "exited_without_report")
        self.assertIn("Modified foo.py", events1[-1]["digest"])

        # 2) Exits 0 WITH ===DIGEST=== fence -> status == "done"
        fenced_worker = Path(self._tmp.name) / "fenced_exit.py"
        fenced_worker.write_text(
            "print('verbose build log...')\n"
            "print('===DIGEST===\\nAll 9 unit tests passed cleanly.\\n===END_DIGEST===', flush=True)\n",
            encoding="utf-8",
        )
        drivers.atomic_write_json(
            self.ws / ".harness" / "worker_profile.json",
            {
                "spawn_cli": {
                    "argv": [sys.executable, "-u", str(fenced_worker)],
                    "exit_grace_sec": 0.15,
                }
            },
        )
        ev_wait2 = threading.Event()
        events2: list[dict] = []
        reg.set_event_callback(lambda e: (events2.append(e), ev_wait2.set()))
        reg.dispatch_task({"tag": "T-FALLBACK-2", "round": 2}, "Prompt 2", driver_name="spawn_cli")
        self.assertTrue(ev_wait2.wait(timeout=5.0))
        self.assertEqual(events2[-1]["status"], "done")
        self.assertEqual(events2[-1]["digest"], "All 9 unit tests passed cleanly.")

    # ------------------------------------------------------------------
    # 4. `worker_ctl.py` CLI Subcommands (`wait`, `ask`, `report`, config fallback)
    # ------------------------------------------------------------------

    def test_worker_ctl_cli_wait_ask_report(self) -> None:
        expected_token = "local_tok_15673_test"
        server_state = {
            "wait_calls": 0,
            "answer_polls": 0,
            "asked": None,
            "reported": None,
            "heartbeats": 0,
        }

        class _MockWorkerEndpointHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
                return

            def _check_auth(self) -> bool:
                if self.headers.get("X-Auth-Token") != expected_token:
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/worker/status":
                    self._send_json(200, {"ok": True, "service": "pc-harness-mcp"})
                    return
                if parsed.path == "/worker/answer":
                    qs = urllib.parse.parse_qs(parsed.query)
                    server_state["answer_polls"] += 1
                    if server_state["answer_polls"] < 2:
                        self._send_json(
                            200,
                            {"ok": True, "answered": False, "answer": None, "status": "awaiting_approval"},
                        )
                    else:
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "tag": qs["tag"][0],
                                "round": int(qs["round"][0]),
                                "answered": True,
                                "answer": "approve_migration",
                                "status": "running",
                            },
                        )
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                body = self._read_body()
                if self.path == "/worker/wait_poll":
                    server_state["wait_calls"] += 1
                    if server_state["wait_calls"] < 2:
                        self._send_json(
                            200,
                            {"ok": True, "claimed": False, "task": None, "prompt_markdown": None},
                        )
                    else:
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "claimed": True,
                                "task": {"tag": "T-1128-09", "round": 2},
                                "prompt_markdown": "# Task T-1128-09\nImplement feature X.",
                            },
                        )
                    return
                if self.path == "/worker/heartbeat":
                    server_state["heartbeats"] += 1
                    self._send_json(200, {"ok": True, "status": "running"})
                    return
                if self.path == "/worker/ask":
                    server_state["asked"] = body
                    self._send_json(
                        200,
                        {"ok": True, "tag": body["tag"], "round": 2, "status": "awaiting_approval"},
                    )
                    return
                if self.path == "/worker/report":
                    server_state["reported"] = body
                    self._send_json(
                        200,
                        {"ok": True, "deduped": False, "task_status": body["status"], "woke_web": True},
                    )
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockWorkerEndpointHandler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        try:
            # Test zero-CLI-flag fallback via temp config.json (`0.0.0.0` auto-rewritten to `127.0.0.1`)
            temp_cfg = Path(self._tmp.name) / "temp_config.json"
            drivers.atomic_write_json(
                temp_cfg,
                {
                    "listen": {"host": "0.0.0.0", "port": port},
                    "auth": {"enabled": True, "token": expected_token},
                },
            )
            url_res, tok_res = worker_ctl.resolve_connection(config_path=temp_cfg)
            self.assertEqual(url_res, f"http://127.0.0.1:{port}")
            self.assertEqual(tok_res, expected_token)

            worker_ctl_py = str(PROJECT_ROOT / "worker_ctl.py")
            clean_env = os.environ.copy()
            clean_env.pop("PC_HARNESS_URL", None)
            clean_env.pop("PC_HARNESS_TOKEN", None)
            clean_env["PYTHONUTF8"] = "1"

            # 1) `wait` subcommand (first poll unclaimed, second poll claims T-1128-09)
            saved_prompt = Path(self._tmp.name) / "claimed_prompt.md"
            r_wait = subprocess.run(
                [
                    sys.executable,
                    worker_ctl_py,
                    "--config",
                    str(temp_cfg),
                    "wait",
                    "--worker-id",
                    "w-cli-01",
                    "--session-id",
                    "sess-cli-01",
                    "--interval",
                    "0.08",
                    "--timeout",
                    "5",
                    "--out-prompt",
                    str(saved_prompt),
                    "--quiet",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=clean_env,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_wait.returncode, 0, msg=r_wait.stderr + r_wait.stdout)
            wait_json = json.loads(r_wait.stdout)
            self.assertTrue(wait_json["claimed"])
            self.assertEqual(wait_json["task"]["tag"], "T-1128-09")
            self.assertEqual(saved_prompt.read_text(encoding="utf-8"), "# Task T-1128-09\nImplement feature X.")

            # 2) `ask` subcommand (POST /worker/ask -> polls GET /worker/answer -> unlocked)
            r_ask = subprocess.run(
                [
                    sys.executable,
                    worker_ctl_py,
                    "ask",
                    "--config",
                    str(temp_cfg),
                    "--tag",
                    "T-1128-09",
                    "--prompt",
                    "Approve migration v2?",
                    "--options",
                    "approve_migration",
                    "abort",
                    "--poll-interval",
                    "0.08",
                    "--timeout",
                    "5",
                    "--quiet",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=clean_env,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_ask.returncode, 0, msg=r_ask.stderr + r_ask.stdout)
            ask_json = json.loads(r_ask.stdout)
            self.assertTrue(ask_json["answered"])
            self.assertEqual(ask_json["answer"], "approve_migration")
            self.assertEqual(server_state["asked"]["options"], ["approve_migration", "abort"])

            # 3) `report` subcommand
            r_rep = subprocess.run(
                [
                    sys.executable,
                    worker_ctl_py,
                    "report",
                    "--url",
                    f"http://127.0.0.1:{port}",
                    "--token",
                    expected_token,
                    "--tag",
                    "T-1128-09",
                    "--round",
                    "2",
                    "--session-id",
                    "sess-cli-01",
                    "--status",
                    "done",
                    "--verify-exit-code",
                    "0",
                    "--verify-summary",
                    "Ran 4 tests - OK",
                    "--digest",
                    "已完成特征 X 并通过全部 4 项单测。",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=clean_env,
                timeout=10,
                check=False,
            )
            self.assertEqual(r_rep.returncode, 0, msg=r_rep.stderr + r_rep.stdout)
            rep_json = json.loads(r_rep.stdout)
            self.assertTrue(rep_json["ok"])
            self.assertTrue(rep_json["woke_web"])
            self.assertEqual(server_state["reported"]["tag"], "T-1128-09")
            self.assertEqual(server_state["reported"]["round"], 2)
            self.assertEqual(server_state["reported"]["verify_exit_code"], 0)
            self.assertEqual(server_state["reported"]["digest"], "已完成特征 X 并通过全部 4 项单测。")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()

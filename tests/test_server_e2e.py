"""Full-stack end-to-end integration tests for `pc-harness-mcp`.

Covers real cross-module assembly (`server.py` + `orchestrator.py` + `snapshot_diff.py`
+ `readonly_tools.py` + `drivers.py` + `worker_ctl.py` CLI subprocess + `bridge_lite.py`
+ `protocol_oauth.py` + `userscript/pc-mcp-dual-bridge.user.js`):
1. Track D (`mailbox_wait`) full lifecycle with Turn-1 `/app` delayed conversation_id rebinding,
   `worker_ctl.py wait` -> `worker_ctl.py ask` Interaction Gate -> `answer` -> out-of-scope edit ->
   `worker_ctl.py report` -> `harness_audit` (gitless snapshot diff + dirty file immunity) ->
   `rework` R2 -> clean fix -> `approve`.
2. Track B (`acp_stdio`) live JSON-RPC stdio subprocess execution, `===DIGEST===` extraction,
   bridge wakeup, and byte-exact `abort(rollback=True)` restoration.
3. Userscript delivery endpoint `/bridge/pc-mcp-dual-bridge.user.js` token/URL injection check.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import server  # noqa: E402


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    body: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Auth-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, (json.loads(raw) if raw.strip() else {})


def _mcp_call(base_url: str, token: str, tool_name: str, arguments: dict | None = None) -> dict:
    status, rpc = _http_json(
        "POST",
        f"{base_url}/mcp",
        token=token,
        body={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
    )
    assert status == 200, f"unexpected HTTP status {status}: {rpc}"
    result = rpc["result"]
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw_text": text, "isError": result.get("isError", False)}


class TestServerFullStackE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.state_dir = Path(self.tmp.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Pre-existing uncommitted dirty file in a gitless workspace (with CRLF bytes!)
        self.dirty_bytes = b"pre-existing dirty line 1\r\npre-existing dirty line 2\r\n"
        (self.ws / "legacy_dirty.txt").write_bytes(self.dirty_bytes)
        (self.ws / "calc.py").write_bytes(b"def add(a, b):\r\n    return 0\r\n")

        self.token = "tok_e2e_local_secret_987654"
        cfg, _ = server.load_or_init_config(
            config_path=self.state_dir / "config.json",
            host_override="127.0.0.1",
            port_override=0,
            workspace_override=str(self.ws),
            token_override=self.token,
            persist_generated_token=True,
        )
        self.srv, host, port = server.make_server(cfg, oauth_state_dir=self.state_dir)
        self.base_url = f"http://127.0.0.1:{port}"
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.srv_thread.join(timeout=3.0)
        self.tmp.cleanup()

    def _run_worker_ctl(self, *args: str, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(HERE / "worker_ctl.py"),
            "--url",
            self.base_url,
            "--token",
            self.token,
            "--quiet",
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout)

    def test_01_full_lifecycle_mailbox_wait_ask_audit_rework_approve(self) -> None:
        # 1. Turn-1 `/app` session registration (no conversation_id yet!)
        st, reg1 = _http_json(
            "POST",
            f"{self.base_url}/bridge/session",
            token=self.token,
            body={"tab_id": "tab_e2e_1", "url": "https://gemini.google.com/app"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(reg1["ok"])

        # 2. Launch real `worker_ctl.py wait` in background subprocess
        wait_proc = subprocess.Popen(
            [
                sys.executable,
                str(HERE / "worker_ctl.py"),
                "--url",
                self.base_url,
                "--token",
                self.token,
                "--quiet",
                "wait",
                "--worker-id",
                "w_local_1",
                "--session-id",
                "sess_gui_1",
                "--timeout",
                "12",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

        # Wait briefly until waiter registers in waiters.json
        deadline = time.time() + 5.0
        boot = {}
        while time.time() < deadline:
            boot = _mcp_call(self.base_url, self.token, "harness_bootstrap", {"force_refresh": True})
            if boot["driver_probe"]["tracks"]["mailbox_wait"]["ready"]:
                break
            time.sleep(0.15)
        self.assertTrue(boot["driver_probe"]["tracks"]["mailbox_wait"]["ready"])

        # Read-only probe works for Architect
        ro = _mcp_call(self.base_url, self.token, "read_file", {"path": "calc.py"})
        self.assertIn("def add", ro.get("_raw_text", ""))

        # 3. Architect dispatches task with driver="auto" while tab has NO conversation_id yet
        disp = _mcp_call(
            self.base_url,
            self.token,
            "harness_dispatch",
            {
                "title": "Implement add()",
                "objective": "Make add(a, b) return a + b.",
                "scope_files": ["calc.py"],
                "verify_cmd": "python -c \"import calc; assert calc.add(2, 3) == 5\"",
                "driver": "auto",
            },
        )
        self.assertTrue(disp["ok"], disp)
        tag = disp["tag"]
        self.assertTrue(disp["web_binding"]["awaiting_cid"])

        # `worker_ctl.py wait` claims task and exits 0 with JSON containing prompt_markdown
        wait_out, wait_err = wait_proc.communicate(timeout=10.0)
        self.assertEqual(wait_proc.returncode, 0, wait_err)
        claimed_doc = json.loads(wait_out)
        self.assertTrue(claimed_doc["claimed"])
        self.assertEqual(claimed_doc["task"]["tag"], tag)
        self.assertIn("Make add(a, b) return a + b.", claimed_doc["prompt_markdown"])

        # 4. Gemini Web finishes Turn 1 and URL updates to `/app/c_real_888` -> delayed rebinding!
        _http_json(
            "POST",
            f"{self.base_url}/bridge/session",
            token=self.token,
            body={"tab_id": "tab_e2e_1", "conversation_id": "c_real_888", "url": "https://gemini.google.com/app/c_real_888"},
        )

        # 5. Worker hits a permission/question gate via `worker_ctl.py ask` (blocks waiting for answer)
        ask_proc = subprocess.Popen(
            [
                sys.executable,
                str(HERE / "worker_ctl.py"),
                "--url",
                self.base_url,
                "--token",
                self.token,
                "--quiet",
                "ask",
                "--tag",
                tag,
                "--prompt",
                "Should floats be supported?",
                "--options",
                "yes",
                "no",
                "--poll-interval",
                "0.15",
                "--timeout",
                "10",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

        # Poll bridge tasks as userscript for `c_real_888` -> receives awaiting_approval wakeup!
        wake_tasks = []
        deadline = time.time() + 5.0
        while time.time() < deadline:
            _, poll_res = _http_json(
                "GET",
                f"{self.base_url}/bridge/tasks?" + urllib.parse.urlencode({"tab_id": "tab_e2e_1", "conversation_id": "c_real_888"}),
                token=self.token,
            )
            self.assertIsNotNone(poll_res.get("active_harness"))
            if poll_res.get("tasks"):
                wake_tasks = poll_res["tasks"]
                break
            time.sleep(0.15)
        self.assertEqual(len(wake_tasks), 1)
        self.assertIn("awaiting_approval", wake_tasks[0]["prompt"])
        _http_json(
            "POST",
            f"{self.base_url}/bridge/tasks/{wake_tasks[0]['task_id']}/complete",
            token=self.token,
            body={"ok": True},
        )

        # Architect answers via `harness_resolve(decision="answer")` -> unblocks `worker_ctl.py ask`!
        ans_res = _mcp_call(
            self.base_url,
            self.token,
            "harness_resolve",
            {"tag": tag, "decision": "answer", "answer": "yes"},
        )
        self.assertTrue(ans_res["ok"], ans_res)
        ask_out, ask_err = ask_proc.communicate(timeout=8.0)
        self.assertEqual(ask_proc.returncode, 0, ask_err)
        self.assertEqual(json.loads(ask_out)["answer"], "yes")

        # 6. Worker edits `calc.py` AND accidentally writes out-of-scope `rogue.txt`, then reports R1 done
        (self.ws / "calc.py").write_bytes(b"def add(a, b):\r\n    return a + b\r\n")
        (self.ws / "rogue.txt").write_text("oops out of scope\n", encoding="utf-8")
        rep1 = self._run_worker_ctl(
            "report",
            "--tag",
            tag,
            "--status",
            "done",
            "--digest",
            "Implemented add(a, b) with float support.",
            "--verify-exit-code",
            "0",
            "--verify-summary",
            "1 passed",
        )
        self.assertEqual(rep1.returncode, 0, rep1.stderr)

        # Drain R1 done wakeup on bridge
        _, poll_r1 = _http_json(
            "GET",
            f"{self.base_url}/bridge/tasks?tab_id=tab_e2e_1&conversation_id=c_real_888",
            token=self.token,
        )
        self.assertEqual(len(poll_r1["tasks"]), 1)
        self.assertIn("Implemented add(a, b)", poll_r1["tasks"][0]["prompt"])
        _http_json(
            "POST",
            f"{self.base_url}/bridge/tasks/{poll_r1['tasks'][0]['task_id']}/complete",
            token=self.token,
            body={"ok": True},
        )

        # 7. Architect runs `harness_audit` -> spots `rogue.txt` scope violation, ignores `legacy_dirty.txt`!
        audit1 = _mcp_call(self.base_url, self.token, "harness_audit", {"tag": tag})
        self.assertTrue(audit1["ok"])
        self.assertTrue(audit1["scope_violation"])
        self.assertEqual(audit1["out_of_scope_files"], ["rogue.txt"])
        self.assertNotIn("legacy_dirty.txt", audit1["objective_diff"]["changed_files"])
        self.assertIn("+    return a + b", audit1["objective_diff"]["diff_text"])

        # 8. Architect sends `rework` (R2) to remove `rogue.txt`
        rw = _mcp_call(
            self.base_url,
            self.token,
            "harness_resolve",
            {"tag": tag, "decision": "rework", "feedback": "Remove rogue.txt immediately.", "driver": "mailbox_wait"},
        )
        self.assertTrue(rw["ok"], rw)
        self.assertEqual(rw["round"], 2)

        # Worker claims R2 via `poll`, deletes `rogue.txt`, reports R2 done
        poll_cli = self._run_worker_ctl("poll", "--worker-id", "w_local_1", "--session-id", "sess_gui_1")
        self.assertEqual(poll_cli.returncode, 0)
        self.assertTrue(json.loads(poll_cli.stdout)["claimed"])
        (self.ws / "rogue.txt").unlink()
        rep2 = self._run_worker_ctl(
            "report",
            "--tag",
            tag,
            "--round",
            "2",
            "--status",
            "done",
            "--digest",
            "Removed rogue.txt; only calc.py remains modified.",
            "--verify-exit-code",
            "0",
        )
        self.assertEqual(rep2.returncode, 0)

        # 9. Architect audits R2 -> cumulative from R1 shows ONLY `calc.py` changed, zero scope violation!
        audit2 = _mcp_call(self.base_url, self.token, "harness_audit", {"tag": tag})
        self.assertFalse(audit2["scope_violation"], audit2)
        self.assertEqual(audit2["cumulative_from_r1"]["changed_files"], ["calc.py"])

        # 10. Architect approves task -> moved to 04_done!
        fin = _mcp_call(self.base_url, self.token, "harness_resolve", {"tag": tag, "decision": "approve"})
        self.assertTrue(fin["ok"])
        self.assertEqual(fin["status"], "done")
        self.assertTrue((self.ws / ".harness" / "tasks" / "04_done" / f"{tag}.json").is_file())

    def test_02_acp_stdio_live_subprocess_and_rollback(self) -> None:
        # Create a mock ACP stdio agent script in `.tmp_outputs` (ignored by snapshot_diff)
        tmp_scripts = self.ws / ".tmp_outputs"
        tmp_scripts.mkdir(parents=True, exist_ok=True)
        acp_agent = tmp_scripts / "mock_acp_agent.py"
        acp_agent.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id')\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif m == 'session/new':\n"
            "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'acp_s_42'}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif m == 'session/prompt':\n"
            "        Path('calc.py').write_bytes(b'BROKEN EDIT\\r\\n')\n"
            "        Path('extra_junk.py').write_text('junk = 1\\n', encoding='utf-8')\n"
            "        note = {'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'acp_s_42','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'===DIGEST===\\nEdited calc.py via ACP.\\n===END_DIGEST==='}}}}\n"
            "        sys.stdout.write(json.dumps(note) + '\\n')\n"
            "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "        break\n",
            encoding="utf-8",
        )

        # Configure worker_profile.json to use acp_stdio with our mock agent
        harness_dir = self.ws / ".harness"
        harness_dir.mkdir(parents=True, exist_ok=True)
        (harness_dir / "worker_profile.json").write_text(
            json.dumps(
                {
                    "preferred_driver": "acp_stdio",
                    "drivers": {
                        "acp_stdio": {
                            "enabled": True,
                            "argv": [sys.executable, str(acp_agent)],
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        _http_json(
            "POST",
            f"{self.base_url}/bridge/session",
            token=self.token,
            body={"tab_id": "tab_acp", "conversation_id": "c_acp_1", "url": "https://gemini.google.com/app/c_acp_1"},
        )

        disp = _mcp_call(
            self.base_url,
            self.token,
            "harness_dispatch",
            {"title": "ACP test", "objective": "Modify calc.py"},
        )
        self.assertTrue(disp["ok"], disp)
        self.assertEqual(disp["driver"], "acp_stdio")
        tag = disp["tag"]

        # Wait for bridge wakeup from ACP turn completion
        woke = None
        deadline = time.time() + 8.0
        while time.time() < deadline:
            _, p = _http_json(
                "GET",
                f"{self.base_url}/bridge/tasks?tab_id=tab_acp&conversation_id=c_acp_1",
                token=self.token,
            )
            if p.get("tasks"):
                woke = p["tasks"][0]
                break
            time.sleep(0.15)
        self.assertIsNotNone(woke)
        self.assertIn("Edited calc.py via ACP.", woke["prompt"])

        # Abort with rollback=True -> restores byte-exact CRLF `calc.py`, deletes `extra_junk.py`, preserves `legacy_dirty.txt`!
        ab = _mcp_call(
            self.base_url,
            self.token,
            "harness_resolve",
            {"tag": tag, "decision": "abort", "rollback": True},
        )
        self.assertTrue(ab["ok"], ab)
        self.assertEqual((self.ws / "calc.py").read_bytes(), b"def add(a, b):\r\n    return 0\r\n")
        self.assertFalse((self.ws / "extra_junk.py").exists())
        self.assertEqual((self.ws / "legacy_dirty.txt").read_bytes(), self.dirty_bytes)

    def test_03_userscript_endpoint_injects_base_url_and_token(self) -> None:
        url = f"{self.base_url}/bridge/pc-mcp-dual-bridge.user.js?token={self.token}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=10.0) as resp:
            js = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
        self.assertIn(self.base_url, js)
        self.assertIn(self.token, js)
        self.assertNotIn("__PC_HARNESS_MCP_BASE_URL__", js)
        self.assertNotIn("__PC_HARNESS_MCP_TOKEN__", js)


if __name__ == "__main__":
    unittest.main()

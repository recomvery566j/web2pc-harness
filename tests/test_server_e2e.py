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

    def test_04_parallel_dag_batch_barrier_and_sibling_audit_e2e(self) -> None:
        """Full HTTP + multi-process ACP parallel fan-out (T-P1 || T-P2 -> T-P3) with Batch Barrier & Sibling Audit."""
        (self.ws / "mod_a.py").write_text("A = 0\n", encoding="utf-8")
        (self.ws / "mod_b.py").write_text("B = 0\n", encoding="utf-8")
        (self.ws / "mod_c.py").write_text("C = 0\n", encoding="utf-8")

        barrier_dir = Path(self.tmp.name) / "dag_barrier"
        barrier_dir.mkdir(parents=True, exist_ok=True)
        dag_acp = Path(self.tmp.name) / "dag_acp_worker.py"
        dag_acp.write_text(
            "import json, os, pathlib, sys, time\n"
            "sys.stdout.reconfigure(encoding='utf-8')\n"
            "sys.stdin.reconfigure(encoding='utf-8')\n"
            "ws = pathlib.Path(os.getcwd())\n"
            "bdir = pathlib.Path(sys.argv[1])\n"
            "tag = os.environ.get('PC_HARNESS_TAG', '')\n"
            "def send(o): sys.stdout.write(json.dumps(o, ensure_ascii=False) + '\\n'); sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    s = line.strip()\n"
            "    if not s: continue\n"
            "    msg = json.loads(s)\n"
            "    rid, method = msg.get('id'), msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        send({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1}})\n"
            "    elif method == 'session/new':\n"
            "        send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's_' + (tag or 'probe'), 'models': {'currentModelId': 'hydrogen-e2e'}}})\n"
            "    elif method == 'session/prompt':\n"
            "        if not tag:\n"
            "            digest = 'OK'\n"
            "        elif tag in ('T-P1', 'T-P2'):\n"
            "            (bdir / f'{tag}.in').write_text('1', encoding='utf-8')\n"
            "            dl = time.monotonic() + 5.0\n"
            "            while time.monotonic() < dl:\n"
            "                if (bdir / 'T-P1.in').exists() and (bdir / 'T-P2.in').exists(): break\n"
            "                time.sleep(0.02)\n"
            "            target_file = 'mod_a.py' if tag == 'T-P1' else 'mod_b.py'\n"
            "            val = 'A = 10\\n' if tag == 'T-P1' else 'B = 20\\n'\n"
            "            (ws / target_file).write_text(val, encoding='utf-8')\n"
            "            digest = f'===DIGEST===\\n{tag} updated {target_file} in parallel.\\n===END_DIGEST==='\n"
            "        else:\n"
            "            a_txt = (ws / 'mod_a.py').read_text(encoding='utf-8').strip()\n"
            "            b_txt = (ws / 'mod_b.py').read_text(encoding='utf-8').strip()\n"
            "            (ws / 'mod_c.py').write_text(f'# combined {a_txt} & {b_txt}\\nC = 30\\n', encoding='utf-8')\n"
            "            digest = '===DIGEST===\\nT-P3 verified A=10 & B=20 and wrote mod_c.py.\\n===END_DIGEST==='\n"
            "        send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's_' + (tag or 'probe'), 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': digest}}}})\n"
            "        send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})\n"
            "        break\n",
            encoding="utf-8",
        )

        prof_dir = self.ws / ".harness"
        prof_dir.mkdir(parents=True, exist_ok=True)
        (prof_dir / "worker_profile.json").write_text(
            json.dumps(
                {
                    "preferred_driver": "acp_stdio",
                    "drivers": {
                        "acp_stdio": {
                            "enabled": True,
                            "concurrency": 3,
                            "argv": [sys.executable, "-u", str(dag_acp), str(barrier_dir)],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        _http_json(
            "POST",
            f"{self.base_url}/bridge/session",
            token=self.token,
            body={"tab_id": "tab_dag", "conversation_id": "c_dag_99", "url": "https://gemini.google.com/app/c_dag_99"},
        )

        # Verify on-demand deep_probe via harness_bootstrap
        boot_dp = _mcp_call(
            self.base_url,
            self.token,
            "harness_bootstrap",
            {"force_refresh": True, "deep_probe": True, "deep_probe_driver": "acp_stdio"},
        )
        self.assertTrue(boot_dp["ok"])
        self.assertIn("worker_roster", boot_dp)
        self.assertIn("deep_probe_result", boot_dp)
        self.assertEqual(boot_dp["deep_probe_result"]["model_id"], "hydrogen-e2e")

        # Dispatch 3-task DAG in one batch: T-P1 || T-P2 -> T-P3
        batch_res = _mcp_call(
            self.base_url,
            self.token,
            "harness_dispatch_batch",
            {
                "batch_id": "B-E2E-01",
                "tasks": [
                    {"tag": "T-P1", "title": "Build mod_a", "objective": "Set A=10", "scope_files": ["mod_a.py"]},
                    {"tag": "T-P2", "title": "Build mod_b", "objective": "Set B=20", "scope_files": ["mod_b.py"]},
                    {
                        "tag": "T-P3",
                        "title": "Integrate mod_c",
                        "objective": "Combine A and B into C=30",
                        "scope_files": ["mod_c.py"],
                        "depends_on": ["T-P1", "T-P2"],
                    },
                ],
            },
        )
        self.assertTrue(batch_res["ok"], batch_res)
        self.assertEqual(set(batch_res["launched_tags"]), {"T-P1", "T-P2"})
        self.assertEqual(batch_res["waiting_tags"], ["T-P3"])

        # Poll bridge until the SINGLE consolidated batch barrier wakeup arrives
        collected_wakeups = []
        deadline = time.time() + 12.0
        while time.time() < deadline:
            _, poll_res = _http_json(
                "GET",
                f"{self.base_url}/bridge/tasks?tab_id=tab_dag&conversation_id=c_dag_99",
                token=self.token,
            )
            if poll_res.get("tasks"):
                collected_wakeups.extend(poll_res["tasks"])
                break
            time.sleep(0.12)

        self.assertEqual(len(collected_wakeups), 1, f"Expected exactly 1 barrier wakeup, got {collected_wakeups}")
        wake_prompt = collected_wakeups[0]["prompt"]
        self.assertIn("B-E2E-01", wake_prompt)
        self.assertIn("T-P1", wake_prompt)
        self.assertIn("T-P2", wake_prompt)
        self.assertIn("T-P3", wake_prompt)

        # Batch audit: verify sibling-scope exemption ensures ZERO false-positive scope_violation across all 3 tasks!
        aud = _mcp_call(self.base_url, self.token, "harness_audit", {"batch_id": "B-E2E-01"})
        self.assertTrue(aud["ok"], aud)
        self.assertEqual(aud["batch_summary"]["total"], 3)
        self.assertEqual(aud["batch_summary"]["scope_violation_tags"], [])
        self.assertIn("C = 30", (self.ws / "mod_c.py").read_text(encoding="utf-8"))

        # Batch-wide approve closes all 3 tasks cleanly
        res_all = _mcp_call(
            self.base_url,
            self.token,
            "harness_resolve",
            {"batch_id": "B-E2E-01", "decision": "approve"},
        )
        self.assertTrue(res_all["ok"], res_all)
        self.assertEqual(len(res_all["tasks"]), 3)

    def test_05_first_run_workspace_wizard_and_unified_userscript_e2e(self) -> None:
        """Verify Web2Pc-harness first-run workspace copy, token issuance, and unified userscript route."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="w2p_wizard_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            src_cfg = tmp_root / "src_cfg" / "config.json"
            src_cfg.parent.mkdir(parents=True, exist_ok=True)
            src_cfg.write_text('{"auth": {"enabled": true, "token": ""}, "workspace": {"initialized": false}}\n', encoding="utf-8")

            # Cancelling outside Web2Pc-harness subdir must abort without creating files
            with self.assertRaises(server.WorkspaceSelectionCancelled):
                server.ensure_first_run_workspace(
                    src_cfg,
                    requested_workspace=None,
                    interactive=False,
                    use_gui=False,
                    allow_gui=False,
                    source_root=src_cfg.parent,
                )

            target_ws = tmp_root / "clean_workspace"
            init_res = server.ensure_first_run_workspace(
                src_cfg,
                requested_workspace=str(target_ws),
                interactive=False,
                use_gui=False,
                allow_gui=False,
                source_root=HERE,
            )
            self.assertTrue(init_res["initialized_now"])
            runtime_dir = target_ws / "Web2Pc-harness"
            self.assertTrue((runtime_dir / "server.py").is_file())
            self.assertTrue((runtime_dir / "userscript" / "gemini-local-mcp-bridge.user.js").is_file())
            self.assertFalse((target_ws / "server.py").exists())

            tok_res = server.issue_local_token(src_cfg, rotate=False)
            self.assertTrue(tok_res["issued"])
            self.assertTrue(tok_res["token"].startswith("pch_"))
            synced_cfg = json.loads((runtime_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(synced_cfg["auth"]["token"], tok_res["token"])
            self.assertEqual(Path(synced_cfg["workspace"]["default_dir"]).resolve(), target_ws.resolve())

        # Unified userscript route & public URL check endpoint
        req = urllib.request.Request(
            f"{self.base_url}/bridge/gemini-local-mcp-bridge.user.js?token={self.token}",
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            js_txt = resp.read().decode("utf-8")
        self.assertIn("@name         Gemini Local MCP Bridge", js_txt)
        self.assertIn("https://github.com/recomvery566j/Gemini-Windows-Mcp", js_txt)
        self.assertIn("https://github.com/recomvery566j/web2pc-harness", js_txt)
        self.assertIn(self.token, js_txt)
        self.assertNotIn(".innerHTML", js_txt)

        code_chk, chk_body = _http_json(
            "POST",
            f"{self.base_url}/bridge/check_public_url",
            body={"public_base_url": "http://127.0.0.1:15673", "save": False},
            token=self.token,
        )
        self.assertEqual(code_chk, 200)
        self.assertEqual(chk_body["check"]["status"], "skipped")

    def test_06_get_mcp_405_workspace_rules_switch_and_ignored_dirs(self) -> None:
        """Verify GET /mcp 405, dynamic rules injection, per-session workspace switch, fallback profile, and ignored_dirs."""
        import urllib.error

        # 1. GET /mcp with Accept: text/event-stream must immediately return 405
        req_get_mcp = urllib.request.Request(
            f"{self.base_url}/mcp",
            headers={
                "Accept": "text/event-stream",
                "Authorization": f"Bearer {self.token}",
            },
            method="GET",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as ctx_405:
            opener.open(req_get_mcp, timeout=5.0)
        self.assertEqual(ctx_405.exception.code, 405)

        # 2. Workspace rules injection: AGENTS.md -> initial, no repeat, rules_changed, reset_session
        agents_file = self.ws / "AGENTS.md"
        agents_file.write_text("# Workspace Rules v1\nAlways verify carefully.\n", encoding="utf-8")

        _, rpc1 = _http_json(
            "POST",
            f"{self.base_url}/mcp",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 101, "method": "tools/call", "params": {"name": "harness_bootstrap", "arguments": {}}},
        )
        c1 = rpc1["result"]["content"]
        self.assertGreaterEqual(len(c1), 2)
        boot_json = json.loads(c1[0]["text"])
        self.assertTrue(boot_json["ok"])
        self.assertIn('<workspace_rules reason="initial"', c1[1]["text"])
        self.assertIn("Always verify carefully.", c1[1]["text"])

        # Second call without changes -> no duplicate injection
        _, rpc2 = _http_json(
            "POST",
            f"{self.base_url}/mcp",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 102, "method": "tools/call", "params": {"name": "list_dir", "arguments": {}}},
        )
        self.assertEqual(len(rpc2["result"]["content"]), 1)

        # Modify AGENTS.md -> next call injects rules_changed
        agents_file.write_text("# Workspace Rules v2\nStrict scope isolation.\n", encoding="utf-8")
        _, rpc3 = _http_json(
            "POST",
            f"{self.base_url}/mcp",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 103, "method": "tools/call", "params": {"name": "list_dir", "arguments": {}}},
        )
        c3 = rpc3["result"]["content"]
        self.assertEqual(len(c3), 2)
        self.assertIn('reason="rules_changed"', c3[1]["text"])
        self.assertIn("Strict scope isolation.", c3[1]["text"])

        # Reset session via POST /bridge/rules -> next call re-injects
        st_rst, rst_res = _http_json(
            "POST",
            f"{self.base_url}/bridge/rules",
            token=self.token,
            body={"action": "reset_session"},
        )
        self.assertEqual(st_rst, 200)
        self.assertTrue(rst_res["ok"])
        self.assertTrue(rst_res["reset"])

        _, rpc4 = _http_json(
            "POST",
            f"{self.base_url}/mcp",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 104, "method": "tools/call", "params": {"name": "list_dir", "arguments": {}}},
        )
        c4 = rpc4["result"]["content"]
        self.assertEqual(len(c4), 2)
        self.assertIn("<workspace_rules ", c4[1]["text"])

        # 3. Switch workspace via POST /bridge/workspaces + fallback worker_profile inheritance
        (self.ws / ".harness").mkdir(parents=True, exist_ok=True)
        (self.ws / ".harness" / "worker_profile.json").write_text(
            json.dumps({
                "preferred_driver": "acp_stdio",
                "drivers": {"acp_stdio": {"enabled": True, "argv": [sys.executable, "-c", "pass"]}},
            }),
            encoding="utf-8",
        )
        ws2 = Path(self.tmp.name) / "workspace_two"
        ws2.mkdir(parents=True, exist_ok=True)
        (ws2 / "ws2_only.py").write_text("WS2_TOKEN = 'ok_ws2'\n", encoding="utf-8")

        st_ses, ses_res = _http_json(
            "POST",
            f"{self.base_url}/bridge/session",
            token=self.token,
            body={"tab_id": "tab_ws2", "conversation_id": "conv_ws2_01", "url": "https://gemini.google.com/app/conv_ws2_01"},
        )
        self.assertEqual(st_ses, 200)
        self.assertIn("workspace", ses_res)
        self.assertIn("rules_status", ses_res)

        st_bind, bind_res = _http_json(
            "POST",
            f"{self.base_url}/bridge/workspaces",
            token=self.token,
            body={
                "action": "bind",
                "conversation_id": "conv_ws2_01",
                "tab_id": "tab_ws2",
                "workspace_dir": str(ws2),
                "scope": "persistent",
            },
        )
        self.assertEqual(st_bind, 200)
        self.assertTrue(bind_res["ok"])

        ro_list = _mcp_call(self.base_url, self.token, "list_dir", {})
        self.assertIn("ws2_only.py", ro_list.get("_raw_text", ""))
        ro_read = _mcp_call(self.base_url, self.token, "read_file", {"path": "ws2_only.py"})
        self.assertIn("ok_ws2", ro_read.get("_raw_text", ""))

        boot_ws2 = _mcp_call(self.base_url, self.token, "harness_bootstrap", {"force_refresh": True})
        self.assertEqual(Path(boot_ws2["workspace"]).resolve(), ws2.resolve())
        self.assertTrue(boot_ws2["driver_probe"]["tracks"]["acp_stdio"]["ready"])

        # 4. POST /bridge/ignored_dirs skips directory in list_dir / find_files / grep_search & persists config.json
        noisy_dir = ws2 / "noisy_cache"
        noisy_dir.mkdir(parents=True, exist_ok=True)
        (noisy_dir / "noise_hit.py").write_text("NEEDLE_IN_NOISE = 123\n", encoding="utf-8")

        st_ign, ign_res = _http_json(
            "POST",
            f"{self.base_url}/bridge/ignored_dirs",
            token=self.token,
            body={"action": "add", "dirs": ["noisy_cache"]},
        )
        self.assertEqual(st_ign, 200)
        self.assertIn("noisy_cache", ign_res["ignored_dirs"])

        ld_after = _mcp_call(self.base_url, self.token, "list_dir", {})
        ff_after = _mcp_call(self.base_url, self.token, "find_files", {"pattern": "*.py"})
        gs_after = _mcp_call(self.base_url, self.token, "grep_search", {"query": "NEEDLE_IN_NOISE"})
        self.assertNotIn("noisy_cache", ld_after.get("_raw_text", ""))
        self.assertNotIn("noise_hit.py", ff_after.get("_raw_text", ""))
        self.assertNotIn("noise_hit.py", gs_after.get("_raw_text", ""))

        persisted_cfg = json.loads((self.state_dir / "config.json").read_text(encoding="utf-8"))
        self.assertIn("noisy_cache", persisted_cfg["workspace"]["ignored_dirs"])

        # Bridge GET endpoints sanity check
        for ep in ("/bridge/workspaces", "/bridge/rules", "/bridge/ignored_dirs", "/bridge/public_url"):
            st_ep, _ = _http_json("GET", f"{self.base_url}{ep}", token=self.token)
            self.assertEqual(st_ep, 200)

    def test_07_session_ledger_tool_sentinel_and_ignore(self) -> None:
        """Verify confined session_ledger tool, snapshot preservation, sentinel emission, tab->cid migration, and .mcp_sessions ignore."""
        from session_ledger import SessionLedgerManager

        # 1. tools/list exposes session_ledger
        st_tl, tl_body = _http_json(
            "POST",
            f"{self.base_url}/mcp",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 70, "method": "tools/list", "params": {}},
        )
        self.assertEqual(st_tl, 200)
        tool_names = [t["name"] for t in tl_body["result"]["tools"]]
        self.assertIn("session_ledger", tool_names)

        # 2. append entries & update_snapshot mechanically preserves all LEDGER entries
        app1 = _mcp_call(
            self.base_url,
            self.token,
            "session_ledger",
            {"action": "append", "entries": ["完成架构评审", "派发 T1 工单"], "keys": "架构评审 | T1工单"},
        )
        self.assertTrue(app1["ok"])
        self.assertEqual(app1["entries"], 2)

        snap1 = _mcp_call(
            self.base_url,
            self.token,
            "session_ledger",
            {"action": "update_snapshot", "snapshot": "- 目标：交付主从编排防压缩账本\n- 下一步：跑完回归测试", "keys": "防压缩账本 | 回归测试"},
        )
        self.assertTrue(snap1["ok"])
        self.assertEqual(snap1["entries_preserved"], 2)

        got = _mcp_call(self.base_url, self.token, "session_ledger", {"action": "get"})
        self.assertTrue(got["ok"])
        self.assertIn("防压缩账本", got["snapshot"])
        self.assertEqual(len(got["recent_entries"]), 2)

        # 3. .mcp_sessions is ignored by readonly_tools (find_files / grep_search)
        ff = _mcp_call(self.base_url, self.token, "find_files", {"pattern": "*.md"})
        self.assertNotIn(".mcp_sessions", ff.get("_raw_text", ""))
        gs = _mcp_call(self.base_url, self.token, "grep_search", {"query": "完成架构评审"})
        self.assertNotIn(".mcp_sessions", gs.get("_raw_text", ""))

        # 4. Sentinel cadence (initial / turn_start / periodic) + tab->cid migration
        mgr = SessionLedgerManager({"session_ledger": {"turn_gap_sec": 10.0, "inject_every_calls": 2}})
        tab_file = mgr.resolve_ledger_path(self.ws, tab_id="tab_h1")
        tab_file.parent.mkdir(parents=True, exist_ok=True)
        tab_file.write_text("<!-- ledger: rev=1 | keys=init -->\n## SNAPSHOT\n- ok\n\n## LEDGER\n- [R1] init\n", encoding="utf-8")
        mgr.bind_tab_to_conversation("tab_h1", "cid_h1", active_ws=self.ws)
        self.assertFalse(tab_file.exists())
        self.assertTrue(mgr.resolve_ledger_path(self.ws, cid="cid_h1").is_file())

        s_init = mgr.maybe_build_sentinel(session_key="cid:cid_h1", active_ws=self.ws, cid="cid_h1", now=100.0)
        self.assertIsNotNone(s_init)
        self.assertEqual(s_init["reason"], "initial")
        self.assertIsNone(mgr.maybe_build_sentinel(session_key="cid:cid_h1", active_ws=self.ws, cid="cid_h1", now=102.0))
        s_turn = mgr.maybe_build_sentinel(session_key="cid:cid_h1", active_ws=self.ws, cid="cid_h1", now=120.0)
        self.assertIsNotNone(s_turn)
        self.assertEqual(s_turn["reason"], "turn_start")


if __name__ == "__main__":
    unittest.main()

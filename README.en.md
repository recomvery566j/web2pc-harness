# Web2Pc-Harness (`web2pc-harness`) v2.0

### Gemini Harness Orchestrator — a single-session, multi-dispatch parallel Web + local Master–Worker orchestration MCP server

> **Language:** [简体中文](README.md) | English

> ### 🔗 Two independent projects (physically separate · different responsibilities · one shared front-end userscript bridge)
> This project and its sibling solo-workbench foundation both connect through the same browser userscript, **`Gemini Local MCP Bridge`**, which switches between slots in one click (and remembers the slot per conversation). Yet the **two backends are physically separate, each with its own port and subdomain, and their tool surfaces are never merged** — this structurally prevents the Web master from overstepping and editing code itself, and avoids the cross-talk caused by the cloud MCP gateway caching a historical tool list for the same endpoint:
> - 🎯 **Master–Worker orchestration console (this repo, default `:15673`)**: [**`recomvery566j/web2pc-harness`**](https://github.com/recomvery566j/web2pc-harness) — Web-side Gemini acts as the **Architect (Master)**: read-only reconnaissance, DAG decomposition with concurrent dispatch, and objective incremental Diff acceptance. Local heterogeneous Harnesses (DSH / Antigravity / Claude Code / Codex / OpenCode / any GUI or CLI agent) act as **Workers**: parallel construction plus self-tested reports.
> - 🛠 **Solo workbench foundation (sibling repo, default `:15672`)**: [**`recomvery566j/Gemini-Windows-Mcp`**](https://github.com/recomvery566j/Gemini-Windows-Mcp) — for scenarios where Web-side Gemini reads and writes local files directly, runs PowerShell / Python / Bash, and sends or receives media, all from a single agent seat.

---

## Architecture Highlights (v2.0)

- **Zero mandatory third-party dependencies + first-run workspace bootstrap wizard**: The server itself is pure Python 3.10+ standard library. On first run it pops up a topmost Windows workspace picker and organizes the entire runtime source tree, config, skills, and tests under a `Web2Pc-harness\` subdirectory inside the workspace (the workspace root stays clean; if the code already sits in a `Web2Pc-harness\` subdirectory, it automatically falls back to the outer clean workspace), then issues a high-entropy local auth token (`pch_...`).
- **True single-session multi-dispatch parallelism with `depends_on` DAG**: `harness_dispatch_batch` provides one-call atomic batch dispatch alongside concurrent single dispatch. Tasks without prerequisites run in parallel immediately; tasks with `depends_on` enter `waiting_deps` and unlock automatically the moment their prerequisites reach `done`; failed prerequisites cascade to `skipped_dep_failed`.
- **Disjoint scope locks + sibling-territory audit exemption + safe rollback**: At dispatch time a product automaton precisely rejects Glob-overlapping `scope_files`. `harness_audit` automatically exempts legitimate modifications made by sibling tasks in the same batch or concurrency set (zero false scope-violation reports). `harness_resolve(decision="abort", rollback=true)` rolls back losslessly without touching sibling territory.
- **Batch Barrier coalesced wake-up (no notification spam) + cross-device mobile sync**: When multiple workers in one batch finish at different times, results are silently accumulated (the userscript floating badge shows live `⚡ batch progress 2/3`); only after every worker settles does the server send **exactly one merged acceptance prompt** to Gemini Web (high-risk `awaiting_approval` tickets pierce the barrier and wake the page instantly). If you dispatch remotely from your phone in the same conversation, the userscript on your home browser refreshes the latest conversation tree before filling in and sending the report.
- **SQLite WAL as single source of truth + real-time streaming logs + 8 attribution classes**: Ships `.harness/harness.db` (WAL for concurrent safety; legacy directory-based task records migrate transparently), an incremental log stream via `after_log_id`, 8 root-cause attribution classes, and value-level credential redaction (without false positives on `max_tokens`).
- **Four adaptive driver tracks + multi-worker roster + on-demand deep probing**: Built-in `host_bridge` (L3+ live-window insider), `acp_stdio` (L3 standard ACP protocol), `spawn_cli` (L2 controlled subprocess), and `mailbox_wait` (L1 zero-intrusion standby fallback). Supports multiple named Workers with concurrency quotas, passive read-only display of worker models, and on-demand live probing via `harness_bootstrap(deep_probe=true)`.

---

## 1. Quick Start (required before connecting to Google services)

Requirements: **Windows 10 / 11** + **Python 3.10+** (standard library only; unzip and run).

### Step 1: First-run workspace initialization + local dispatch auth token

The bundled `config.json` contains no local paths or tokens by default. Simply **double-click `server.py` (or run `python server.py` in a terminal) to enter the interactive wizard**, or initialize explicitly from the command line:

```powershell
python server.py --issue-token --public-url "https://your-public-domain:15673"
```

(Local debugging can omit `--public-url`. If you expose the service to Google Gemini custom MCP through a reverse proxy or Cloudflare Tunnel, configure a subdomain or port separate from the solo workbench `:15672`, and fill in `oauth.public_base_url`.)

The first-run wizard completes two steps in order:
1. **Select and initialize the workspace**: pops up a topmost Windows folder picker (clicking "Cancel" exits safely and never creates desktop folders on its own; if you already placed the code under `<your workspace>\Web2Pc-harness\`, the outer `<your workspace>` is detected as the clean workspace; you can also pass `--workspace "<path>"`).
2. **Issue the local auth token**: generates a high-entropy random local token (`pch_...`), writes it to `<your workspace>\Web2Pc-harness\config.json`, and prints it in plaintext once; after pressing Enter the `:15673` service starts immediately.

Common maintenance flags:
- Show redacted token status: `python server.py --token-status`
- Rotate the token and revoke old OAuth sessions: `python server.py --rotate-token`
- Check public dual-stack (IPv6 + IPv4) TCP reachability: `python server.py --check-public-url`

### Step 2: Allow inbound traffic in Windows Firewall (required for cross-host reverse proxying)

If your reverse proxy runs on a router / NAS / another host and forwards to `:15673` on this machine, open the port from an **administrator** PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File ".\admin\add-firewall.ps1"
# If the reverse proxy comes from a specific IP on another subnet:
# powershell -ExecutionPolicy Bypass -File ".\admin\add-firewall.ps1" -Port 15673 -RemoteAddress "<reverse-proxy host IP>"
```

### Step 3: Start the service and install the shared userscript bridge `Gemini Local MCP Bridge`

```powershell
python "<your workspace>\Web2Pc-harness\server.py"
```

Once the service is up, open the install link printed by the wizard in your browser (it injects the Master/Worker slot addresses and token automatically, and preserves your existing solo-workbench `:15672` settings):

```text
http://127.0.0.1:15673/bridge/gemini-local-mcp-bridge.user.js?token=<your_pch_token>
```

> ⚠️ **Install only this one userscript** (if you previously installed the old single-slot userscript, disable or overwrite it to avoid two scripts fighting over page listeners). Click the floating badge at the bottom-right of the page to switch instantly between **`🛠 Gemini-Windows-Mcp Solo Workbench (:15672)`** and **`🎯 Web2Pc-Harness Master–Worker Console (:15673)`**.

---

## 2. Let any local worker set up its own unattended backdoor & the standard guardrail Skill

- **🔑 Let any local Harness open its own "unattended backdoor"**:  
  Open your favorite local Harness (Antigravity / DSH NEXT / Claude Code / Codex / OpenCode / Cursor, etc.) and have its agent read [`HARNESS_BACKDOOR_ONBOARDING.md`](./HARNESS_BACKDOOR_ONBOARDING.md). It will scout the host environment, connect to the four standard sockets on `:15673`, remove desktop confirmation pop-ups, and complete a live-fire self-check.
- **📦 Six-step worker guardrail Skill (with bilingual trigger phrases)**:  
  [`skills/pc-harness-worker/SKILL.md`](./skills/pc-harness-worker/SKILL.md) (quick copy of the same content: [`WORKER_BLUEPRINT.md`](./WORKER_BLUEPRINT.md)); drop it into any Harness's `skills/` directory to auto-trigger loading.

---

## 3. Four local worker tracks (progressive fallback)

Call `harness_bootstrap()` from the Gemini Web master conversation for a zero-token probe of the currently ready tier (pass `deep_probe=true` to validate upstream credentials and quota):

1. **Track A · `host_bridge` (`L3+` live-window insider direct-control track)**: detects `~/.dsh/mcp-bridge.json` or a custom host sidecar, then exchanges turns directly with the live desktop conversation and resumes context by `tag`.
2. **Track B · `acp_stdio` (`L3` cross-platform standard ACP protocol, primary track)**: configure `["dsh", "--profile", "acp"]`, `acpx`, `agy_acp_server`, `codex-acp`, etc. in `<workspace>/.harness/worker_profile.json`; natively supports `session/load` for rework follow-ups and `session/request_permission` for remote approval bridging.
3. **Track C · `spawn_cli` (`L2` headless controlled subprocess track)**: `shell=false` argument arrays, environment purification, idle/total dual watchdogs, Windows process-tree root-and-branch cleanup, and a fallback that prevents missed exit reports.
4. **Track D · `mailbox_wait` (`L1` zero-intrusion, 100% universal standby fallback track)**: run `python "<your workspace>\Web2Pc-harness\worker_ctl.py" wait` in any GUI / TUI agent window to block-and-claim tasks at zero token cost; when done, run `worker_ctl.py report` to wake the web UI for acceptance.

---

## 4. Run the full unit and concurrent-DAG end-to-end test suite

```powershell
python -m unittest discover -s "<your workspace>\Web2Pc-harness\tests" -v
node --check "<your workspace>\Web2Pc-harness\userscript\gemini-local-mcp-bridge.user.js"
```

---

## License

Released under the [MIT License](LICENSE).

Copyright (c) 2026 recomvery566j
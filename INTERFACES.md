# `pc-harness-mcp` Cross-Module Exact Interface Contract

All 4 parallel builders MUST adhere strictly to the file boundaries, class names, function signatures, and return dictionary keys defined in this file so modules integrate cleanly on the first pass.

- **Project Root**: `G:\win10数据\Desktop\Gemini\web-pc-harness\pc-harness-mcp`
- **Hard Rule 1**: NEVER edit or touch anything inside `G:\win10数据\Desktop\Gemini\pc-work-mcp` (read-only reference only).
- **Hard Rule 2**: Python 3.10+ standard library ONLY (runtime is Python 3.13.3 on Windows). UTF-8 everywhere (`encoding="utf-8"`).

---

## Subagent 1 Owns: `snapshot_diff.py`, `readonly_tools.py`, `tests/test_snapshot_diff.py`

### `snapshot_diff.py`
```python
from pathlib import Path

DEFAULT_IGNORE_DIRS: set[str] = {
    ".git", ".harness", ".mcp_snapshots", ".tmp_outputs", "__pycache__",
    "node_modules", ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache",
}
DEFAULT_IGNORE_FILES: set[str] = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Cargo.lock", "poetry.lock",
}
DEFAULT_IGNORE_GLOBS: tuple[str, ...] = ("*.min.js", "*.min.css", "*.map", "*.pyc", "*.pyo")

def capture_baseline(
    workspace: Path,
    tag: str,
    round_num: int = 1,
    extra_ignore_dirs: list[str] | None = None,
    max_backup_bytes: int = 524_288,
) -> dict:
    """
    Scans workspace, writes manifest to <workspace>/.harness/snapshots/<tag>_r<round_num>/manifest.json,
    and backs up non-binary text files <= max_backup_bytes (excluding lockfiles/minified globs).
    Returns:
      {
        "ok": True,
        "snapshot_dir": str,
        "file_count": int,
        "backed_up_count": int,
        "captured_at": float,
      }
    """

def compute_audit_diff(
    workspace: Path,
    tag: str,
    round_num: int = 1,
    scope_files: list[str] | None = None,
    detail_files: list[str] | None = None,
    max_inline_chars: int = 12_000,
    max_lines_per_file: int = 120,
) -> dict:
    """
    Compares current workspace files against <workspace>/.harness/snapshots/<tag>_r<round_num>/manifest.json.
    Works with NO .git directory and ignores dirty files that were unmodified since snapshot capture!
    Returns:
      {
        "ok": bool,
        "tag": str,
        "round": int,
        "added_files": list[str],
        "modified_files": list[str],
        "deleted_files": list[str],
        "changed_files": list[str],
        "out_of_scope_files": list[str],
        "diff_text": str,
        "truncated": bool,
        "stats": {"added": int, "modified": int, "deleted": int},
      }
    """

def rollback_to_baseline(
    workspace: Path,
    tag: str,
    round_num: int = 1,
) -> dict:
    """
    Deletes files added since snapshot <tag>_r<round_num>, and restores modified/deleted files
    that have a backup in the snapshot. Never touches files unchanged since baseline.
    Returns:
      {
        "ok": bool,
        "restored_files": list[str],
        "removed_added_files": list[str],
        "skipped_unbacked_files": list[str],
      }
    """
```

### `readonly_tools.py`
```python
from pathlib import Path

class ReadonlyToolset:
    def __init__(
        self,
        workspace: Path,
        ignore_dirs: set[str] | None = None,
        max_output_chars: int = 32_000,
    ) -> None: ...

    def set_workspace(self, workspace: Path) -> None: ...
    def tool_definitions(self) -> list[dict]:
        """Returns MCP tool schema dicts for: list_dir, find_files, grep_search, read_file"""
    def has_tool(self, name: str) -> bool: ...
    def call_tool(self, name: str, arguments: dict) -> dict:
        """Executes list_dir | find_files | grep_search | read_file safely confined within workspace."""
```

---

## Subagent 2 Owns: `drivers.py`, `worker_ctl.py`, `WORKER_BLUEPRINT.md`, `tests/test_drivers_and_probe.py`

### `drivers.py`
```python
from pathlib import Path
from typing import Callable

def atomic_write_json(path: Path, data: dict) -> None: ...
def read_json_safe(path: Path, default=None): ...
def kill_process_tree(pid: int) -> bool: ...
def build_worker_env(extra_env: dict | None = None, allowlist: list[str] | None = None) -> dict[str, str]: ...
def extract_digest(raw_text: str, max_chars: int = 600) -> str:
    """Extracts content inside ===DIGEST=== ... ===END_DIGEST=== (or ===DIGEST=== to end), else tail summary."""

class DriverRegistry:
    def __init__(
        self,
        workspace: Path,
        config: dict | None = None,
        server_base_url: str = "http://127.0.0.1:15673",
        local_token: str = "",
        on_driver_event: Callable[[dict], None] | None = None,
    ) -> None: ...

    def set_workspace(self, workspace: Path) -> None: ...
    def set_event_callback(self, cb: Callable[[dict], None]) -> None: ...

    def probe_all(self, force_refresh: bool = False) -> dict:
        """
        0-Token static probe across 4 tracks: host_bridge, acp_stdio, spawn_cli, mailbox_wait.
        NOTE on host_bridge: check ~/.dsh/mcp-bridge.json + process alive + TCP connect / JSON-RPC POST ping (NEVER GET /mcp, which returns 405).
        Returns:
          {
            "effective_tier": "L3+" | "L3" | "L2" | "L1" | "L0",
            "recommended_driver": str | None,
            "tracks": {
              "host_bridge": {"tier": "L3+", "available": bool, "ready": bool, "reason": str, "detail": dict},
              "acp_stdio":   {"tier": "L3",  "available": bool, "ready": bool, "reason": str, "detail": dict},
              "spawn_cli":   {"tier": "L2",  "available": bool, "ready": bool, "reason": str, "detail": dict},
              "mailbox_wait":{"tier": "L1",  "available": bool, "ready": bool, "reason": str, "detail": dict},
            },
            "probed_at": float,
          }
        """

    def dispatch_task(
        self,
        task: dict,
        prompt_markdown: str,
        driver_name: str | None = None,
    ) -> dict:
        """
        Writes prompt_markdown to <workspace>/.harness/runs/<tag>/prompt_r<round>.md and dispatches via chosen driver.
        Returns:
          {
            "ok": bool,
            "driver": str,
            "mode": str,
            "pid": int | None,
            "worker_session_id": str | None,
            "error": str | None,
          }
        """

    def answer_interaction(self, tag: str, round_num: int, answer: str) -> dict:
        """Delivers answer to pending permission/question gate (in-memory Event + .harness/runs/<tag>/answer_r<round>.json)."""

    def abort_task(self, task: dict) -> dict:
        """Cancels ACP session if active, kills process tree if pid present, resolves any pending interaction as cancelled."""
```

`on_driver_event(event_dict)` payload contract:
```python
{
    "tag": str,
    "round": int,
    "driver": str,
    "worker_session_id": str | None,
    "status": "done" | "failed" | "awaiting_approval" | "exited_without_report",
    "digest": str,
    "verify_exit_code": int | None,
    "verify_summary": str,
    "question": dict | None,   # {"prompt": str, "options": list[str]}
    "raw_log_path": str | None,
}
```

### `worker_ctl.py` HTTP Endpoints Consumed (served by `server.py` on `:15673`, header `X-Auth-Token: <local_token>`)
- `GET  /worker/status` -> `{"ok": True, ...}`
- `POST /worker/wait_poll` body `{"worker_id": str, "session_id": str, "poll_only": bool}` -> `{"ok": True, "claimed": bool, "task": dict | None, "prompt_markdown": str | None}`
- `POST /worker/heartbeat` body `{"tag": str, "worker_session_id": str}` -> `{"ok": True, "status": str}`
- `POST /worker/ask` body `{"tag": str, "prompt": str, "options": list[str]}` -> `{"ok": True, "tag": str, "round": int, "status": "awaiting_approval"}`
- `GET  /worker/answer?tag=<TAG>&round=<N>` -> `{"ok": True, "answered": bool, "answer": str | None, "status": str}`
- `POST /worker/report` body `{"tag": str, "round": int | None, "driver": str, "worker_session_id": str | None, "status": "done" | "failed", "digest": str, "verify_exit_code": int | None, "verify_summary": str, "raw_log_path": str | None}` -> `{"ok": True, "deduped": bool, "task_status": str, "woke_web": bool}`

---

## Subagent 3 Owns: `protocol_oauth.py`, `bridge_lite.py`, `orchestrator.py`, `server.py`, `config.json`, `tests/test_orchestrator_idempotency.py`

- Implements the 8 MCP tools (`harness_bootstrap`, `harness_dispatch`, `harness_audit`, `harness_resolve` + delegating `list_dir`, `find_files`, `grep_search`, `read_file` to `ReadonlyToolset`).
- Implements all `/mcp`, `/sse`, `/messages`, OAuth (`/.well-known/*`, `/register`, `/authorize`, `/token`), `/bridge/*` (`/bridge/session`, `/bridge/tasks`, `/bridge/tasks/<id>/complete`, `/bridge/status`, `/bridge/nudge_audit`, `/bridge/pc-mcp-dual-bridge.user.js`), and `/worker/*` endpoints above.
- Ensures `GET /bridge/tasks` includes `"active_harness": {"tag": str, "round": int, "status": str, "title": str} | None` alongside `"ok": True, "tasks": [...]` so the userscript badge can display live worker progress while staying 100% compatible with `pc-work-mcp` task polling!

---

## Subagent 4 Owns: `userscript/pc-mcp-dual-bridge.user.js`

- Compatible with BOTH `pc-work-mcp` (`:15672` Solo slot) and `pc-harness-mcp` (`:15673` Harness slot).
- Preserves all upload tracking, media download, session binding, and `continue_turn` mechanics from `pc-work-mcp-gemini-bridge.user.js`.
- Adds:
  1. Dual-slot switcher (`🛠 单兵 :15672` <-> `🎯 主从 :15673`) with independent URL/Token storage + optional per-conversation slot memory + live `active_harness` status badge;
  2. Polite Draft-Avoidance Lock on `continue_turn`: never overwrite non-empty user input draft in Gemini composer; show non-modal action banner (`暂存草稿立即唤醒并自动还原草稿` / `追加到草稿末尾` / `标记已读`) and auto-deliver if user clears/sends their draft;
  3. One-click `🔔 催审` button calling `POST /bridge/nudge_audit` with `{conversation_id, tab_id}`.

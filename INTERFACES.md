# `pc-harness-mcp` v2.0 Cross-Module Exact Interface Contract
# (SQLite WAL + Multi-Dispatch Parallel DAG + Sibling-Scope Isolation + Batch Barrier + Deep Probe)

All 4 parallel builders MUST adhere strictly to the file boundaries, class names, function signatures, and return dictionary keys defined here so modules integrate cleanly on the first pass.

- **Project Root**: `<workspace>/Web2Pc-harness` (standalone repository `web2pc-harness`)
- **Hard Rule 1**: Physically isolated from solo workbench repository `Gemini-Windows-Mcp` (`pc-work-mcp` on `:15672`); never merge backend tools.
- **Hard Rule 2**: Python 3.10+ standard library ONLY (runtime is Python 3.13 on Windows). UTF-8 everywhere (`encoding="utf-8"`).
- **Hard Rule 3**: Every builder may ONLY modify files in its assigned scope below.

---

## Subagent 1 Owns: `store.py`, `attribution.py`, `tests/test_store_and_attribution.py`

### 1. `store.py` (Thread-safe SQLite WAL Task & Incremental Log Store)
```python
from pathlib import Path
from typing import Any

ACTIVE_STATUSES: tuple[str, ...] = ("waiting_deps", "queued", "running", "awaiting_approval")
TERMINAL_WORK_STATUSES: tuple[str, ...] = ("done", "failed", "skipped_dep_failed")
FINAL_CLOSED_STATUSES: tuple[str, ...] = ("approved", "aborted")

class TaskStore:
    def __init__(self, db_path: Path | str) -> None:
        """
        Opens SQLite database at db_path (e.g. <workspace>/.harness/harness.db),
        creates parent dirs, sets check_same_thread=False, guarded by threading.RLock(),
        executes PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;
        Creates tables `tasks` and `task_logs` + indexes if not exists.
        """

    def close(self) -> None:
        """Cleanly closes SQLite connection (CRITICAL on Windows so temp test dirs can be deleted without WinError 32)."""

    def upsert_task(self, task: dict[str, Any]) -> None:
        """
        Atomically inserts or updates `task` keyed by `task['tag']`.
        Extracts indexed columns:
          tag, batch_id, worker_id, driver, round, status, resolution,
          depends_on_json, scope_files_json, created_at, updated_at, task_json.
        """

    def get_task(self, tag: str) -> dict[str, Any] | None:
        """Returns full parsed task dict (with top-level status/round/batch_id/worker_id synced) or None."""

    def delete_task(self, tag: str) -> bool: ...

    def list_tasks(
        self,
        *,
        statuses: list[str] | tuple[str, ...] | set[str] | None = None,
        batch_id: str | None = None,
        worker_id: str | None = None,
        driver: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Returns list of parsed task dicts ordered by created_at ASC, tag ASC (or updated_at DESC if needed; keep deterministic order: created_at ASC, tag ASC for batch lists)."""

    def count_active(
        self,
        *,
        worker_id: str | None = None,
        driver: str | None = None,
        include_queued: bool = False,
    ) -> int:
        """
        Counts tasks currently occupying worker execution slots.
        By default counts status IN ('running', 'awaiting_approval');
        if include_queued=True, also includes 'queued'.
        """

    def append_log(
        self,
        tag: str,
        line: str,
        *,
        round_num: int = 1,
        stream: str = "stdout",
        ts: float | None = None,
    ) -> int:
        """Appends a single log line (truncating >4000 chars safely), returns inserted row id."""

    def get_logs(
        self,
        tag: str,
        *,
        after_id: int = 0,
        round_num: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Returns [{'id': int, 'tag': str, 'round': int, 'ts': float, 'stream': str, 'line': str}, ...] ordered by id ASC."""

    def import_legacy_dir_tasks(self, tasks_root: Path) -> int:
        """
        Scans legacy POSIX stage dirs (01_queued..05_failed) under tasks_root if present;
        imports any T-*.json not yet in SQLite; returns count of newly imported tasks.
        """
```

### 2. `attribution.py` (8-Kind Failure Classifier & Exact Secret Sanitizer)
```python
from typing import Any

ATTRIBUTION_KINDS: tuple[str, ...] = (
    "ok",
    "no_model",
    "rate_limited",
    "quota_exhausted",
    "auth_failed",
    "empty_output",
    "unreachable",
    "http_error",
)

def classify_probe(
    *,
    status: int | None = None,
    body: Any = None,
    stderr: str = "",
    sse_error: Any = None,
    exception: BaseException | None = None,
    model_id: str = "",
    content: str | None = None,
    models: list[Any] | None = None,
) -> dict[str, Any]:
    """
    Pure function classifying probe/connection outcome into one of ATTRIBUTION_KINDS.
    Returns:
      {
        "ok": bool,
        "kind": str,        # one of ATTRIBUTION_KINDS
        "reason": str,      # concise human-readable Chinese explanation
        "model_id": str,
        "detail": str,
        "models": list,
      }
    """

def sanitize_sensitive_values(
    obj: Any,
    extra_secrets: list[str] | tuple[str, ...] | set[str] = (),
) -> Any:
    """
    Recursively sanitizes dicts/lists/strings WITHOUT false-positiving on normal keys like
    `max_tokens`, `token_count`, `prompt_tokens`, `completion_tokens`, `total_tokens`!
    Rules:
      1. Exact case-insensitive sensitive key names (normalized by stripping '-'/'_'):
         {'password', 'passwd', 'secret', 'clientsecret', 'accesstoken', 'refreshtoken',
          'authtoken', 'localtoken', 'bearertoken', 'apikey', 'privatekey', 'authorization', 'cookie'}
         -> replace non-empty string value with '***REDACTED***'.
      2. String value scrubbing anywhere:
         - Replace exact occurrences of any non-empty secret in `extra_secrets` (len >= 6) with '***REDACTED***'
         - Mask `Bearer <token>` -> `Bearer ***REDACTED***`
         - Mask common key prefixes `sk-[A-Za-z0-9_-]{16,}`, `ghp_[A-Za-z0-9]{20,}`, `AIza[0-9A-Za-z_-]{20,}` -> `***REDACTED***`.
    """
```

---

## Subagent 2 Owns: `snapshot_diff.py`, `tests/test_snapshot_diff.py`

Keep 100% backward compatibility with existing signatures while adding concurrent multi-task isolation:

```python
from pathlib import Path

def check_scope_conflicts(
    scope_a: list[str] | None,
    scope_b: list[str] | None,
) -> list[str]:
    """
    Checks whether two concurrent tasks' `scope_files` patterns can overlap in the same workspace.
    Rules:
      - Normalize backslashes to '/', strip leading './' and '/'.
      - Empty/None scope list OR wildcard '*' / '**' means unrestricted whole-workspace access -> conflicts with everything!
      - Exact file match ('a/b.py' vs 'a/b.py') -> conflict.
      - Directory prefix overlap ('src' vs 'src/foo.py', or 'src/**' vs 'src/bar/baz.py') -> conflict.
      - Glob overlap ('tests/test_*.py' vs 'tests/test_auth.py', or '*.py' vs 'server.py') -> conflict.
    Returns list of human-readable conflict descriptions (empty list `[]` means safely disjoint!).
    """

def compute_audit_diff(
    workspace: Path,
    tag: str,
    round_num: int = 1,
    scope_files: list[str] | None = None,
    detail_files: list[str] | None = None,
    max_inline_chars: int = 12_000,
    max_lines_per_file: int = 120,
    *,
    sibling_scopes: list[str] | None = None,
    extra_ignore_dirs: list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict:
    """
    Backward compatible!
    Note: `DEFAULT_IGNORE_DIRS` (`.git`, `.harness`, `.mcp_snapshots`, `.tmp_outputs`, `__pycache__`,
    `node_modules`, `.venv`, etc.), `DEFAULT_IGNORE_REL_DIRS` (`runtime/cache`), and `workspace.ignored_dirs`
    (passed via `extra_ignore_dirs`) are excluded from snapshots and diff audits by default.
    When `sibling_scopes` is provided (union of `scope_files` belonging to
    concurrently active/completed sibling tasks in the same batch/session):
      - Any changed file that does NOT match `scope_files` (when scope_files is non-empty)
        AND DOES match `sibling_scopes` is placed into `"sibling_scoped_files": list[str]`
        and EXCLUDED from this task's `added_files`, `modified_files`, `deleted_files`,
        `changed_files`, `out_of_scope_files`, `stats`, and `diff_text`!
      - Any changed file matching neither `scope_files` nor `sibling_scopes` remains in `out_of_scope_files`.
      - Always include `"sibling_scoped_files": list[str]` in returned dict (empty list when none).
    """

def rollback_to_baseline(
    workspace: Path,
    tag: str,
    round_num: int = 1,
    *,
    only_files: list[str] | None = None,
    exclude_scopes: list[str] | None = None,
    extra_ignore_dirs: list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict:
    """
    Backward compatible!
      - If `only_files` is given, only restore/delete paths matching `only_files`.
      - If `exclude_scopes` is given (e.g. sibling tasks' `scope_files`), NEVER delete or overwrite
        any file matching `exclude_scopes`, recording them in `"skipped_sibling_files": list[str]`.
    """
```

---

## Subagent 3 Owns: `drivers.py`, `tests/test_drivers_and_probe.py`

Keep all existing `DriverRegistry` methods & signatures working, and add:

```python
class DriverRegistry:
    def __init__(
        self,
        workspace: Path,
        config: dict | None = None,
        server_base_url: str = "http://127.0.0.1:15673",
        local_token: str = "",
        on_driver_event: Callable[[dict], None] | None = None,
        on_driver_log: Callable[[str, int, str, str], None] | None = None,
    ) -> None:
        """
        `on_driver_log(tag, round_num, stream, line)` optional callback invoked as worker stdout/stderr/ACP chunks stream in.
        """

    def set_log_callback(self, cb: Callable[[str, int, str, str], None] | None) -> None: ...

    def get_worker_roster(self, probe_result: dict | None = None) -> list[dict]:
        """
        Builds structured multi-worker capability roster for `harness_bootstrap()`.
        Reads optional `workers` list from `.harness/worker_profile.json` or `config['workers']`,
        plus synthesizes default entries for the 4 built-in tracks (`host_bridge`, `acp_stdio`, `spawn_cli`, `mailbox_wait`).
        Each entry dict:
          {
            "worker_id": str,          # e.g. "acp_stdio" or custom "dsh-coder"
            "name": str,
            "driver": str,             # one of 4 track names
            "tier": str,               # L3+ / L3 / L2 / L1
            "ready": bool,
            "available": bool,
            "concurrency": int,        # default: acp_stdio=3, spawn_cli=3, host_bridge=1, mailbox_wait=max(1, active_waiters)
            "capabilities": list[str], # e.g. ["code", "test", "session_resume"]
            "model_id": str,           # READ-ONLY detected/configured model hint (NEVER send session/set_config_option!)
            "reason": str,
          }
        """

    def deep_probe(
        self,
        driver_name: str | None = None,
        timeout_sec: float = 60.0,
    ) -> dict:
        """
        On-demand real connectivity / model probe (ONLY called when user/master passes deep_probe=True).
        Uses `attribution.classify_probe(...)`!
        - For `acp_stdio`: spawns temporary ACP process -> `initialize` -> `session/new`
          (READ-ONLY extracts `model_id` from `result.models` or `result.configOptions` if present; NEVER calls `session/set_config_option`)
          -> sends `session/prompt` with `"只回复两个字符：OK"` -> classifies result -> ALWAYS kills temp process tree in `finally`!
        - For `host_bridge`: sends JSON-RPC `ping` (and optional `tools/list`) with auth token -> classifies via `classify_probe`.
        - For `spawn_cli` / `mailbox_wait`: validates executable / active waiter and returns structured `classify_probe` dict.
        Returns:
          {
            "ok": bool,
            "driver": str,
            "kind": str,
            "reason": str,
            "model_id": str,
            "latency_ms": int,
            "detail": str,
          }
        """
```
Also ensure `dispatch_task(self, task: dict, prompt_markdown: str, driver_name: str | None = None)` reads optional per-worker overrides if `task.get("worker_binding", {}).get("worker_id")` matches a custom entry in `worker_profile.json["workers"]` (such as custom `argv` or `env`), and records read-only `model_id` from ACP `session/new` response into `run_rec` / emitted event `"model_id"` if present.

---

## Subagent 4 Owns: `orchestrator.py`, `bridge_lite.py`, `server.py`, `userscript/pc-mcp-dual-bridge.user.js`, `tests/test_orchestrator_idempotency.py`

### 1. `orchestrator.py` (v2.0 Multi-Dispatch Parallel + DAG + Sibling-Scope + Batch Barrier)
- Uses `TaskStore(<workspace>/.harness/harness.db)` from `store.py` (calling `import_legacy_dir_tasks` on startup, and adding `Orchestrator.close()` to stop monitor thread & close `TaskStore` cleanly!).
- Sanitizes outbound task/report/audit payloads using `attribution.sanitize_sensitive_values(..., extra_secrets=[self.local_token])`.
- **MCP Toolset (9 tools total: 4 readonly + 5 harness tools)**:
  1. `harness_bootstrap(max_entries=60, deep_probe=False, deep_probe_driver=None)`:
     - Returns `worker_probe` (0-Token default), `worker_roster` (`drivers.get_worker_roster()`), `active_tasks` (all active tasks with `batch_id`/`status`/`depends_on`), and if `deep_probe=True`, includes `deep_probe_result` (`drivers.deep_probe(...)`).
  2. `harness_dispatch(...)`:
     - **REMOVES single-task `active_task_mutex`!**
     - Accepts optional `batch_id: str`, `worker_id: str`, `depends_on: list[str]`.
     - Validates `depends_on` tags exist (no self-dependency or cycle).
     - **Disjoint-Scope Lock**: For any currently active task (`waiting_deps`, `queued`, `running`, `awaiting_approval`) that is **NOT** ordered before/after this new task via `depends_on` ancestry, calls `snapshot_diff.check_scope_conflicts(new_scope, other_scope)`. If conflicts exist, returns `{"ok": False, "error": "scope_conflict", "conflicting_tag": other["tag"], "conflicts": conflicts, "message": "..."}`!
     - If `depends_on` are all `done`/`approved` AND target worker's `store.count_active(...) < worker_concurrency`, captures R1 baseline snapshot immediately and dispatches (`status="running"` or `"queued"` for `mailbox_wait`).
     - Otherwise stores task with `status="waiting_deps"` (or `"queued"` if waiting for concurrency slot) and lets background scheduler tick promote & capture baseline right before dispatch!
  3. `harness_dispatch_batch(tasks: list[dict], batch_id: str | None = None, conversation_id: str | None = None, tab_id: str | None = None, idempotency_key: str | None = None)`:
     - Atomically validates and dispatches a parallel / DAG batch of tasks under one shared `batch_id` (e.g. `B-MMDD-NN`).
     - Supports intra-batch `depends_on` referencing either explicit `tag` or another item's `id` / `title` within the `tasks` array!
     - Checks pairwise `check_scope_conflicts` for all tasks in the batch that do NOT have a `depends_on` ordering relationship between them (plus against any already-running external tasks). If any conflict exists, rejects the whole batch cleanly before mutating state!
  4. `harness_audit(tag=None, batch_id=None, round=None, detail_files=None, max_inline_chars=None, after_log_id=None)`:
     - When auditing a `tag`, automatically gathers `sibling_scopes` = union of `scope_files` from all other tasks sharing the same `batch_id` (or concurrently active during this task's lifetime) and passes `sibling_scopes=sibling_scopes` to `compute_audit_diff(...)`!
     - Also includes latest incremental `logs` from `TaskStore.get_logs(tag, after_id=after_log_id or 0, limit=80)`.
     - When `batch_id` is passed (or `tag` is omitted and multiple tasks in the latest batch are ready for audit), returns `"batch_summary"` alongside per-task audit summaries!
  5. `harness_resolve(tag=None, batch_id=None, decision=..., ...)`:
     - Supports single `tag` (`approve` | `rework` | `abort` | `answer`) AND batch-wide `approve` / `abort` when `batch_id` is provided!
     - On `rollback=True`, passes `exclude_scopes=sibling_scopes` to `rollback_to_baseline` so rolling back `T-01` NEVER wipes concurrent `T-02`'s files!
- **Batch Barrier Wakeup (`_maybe_enqueue_batch_wakeup`)**:
  - When a task finishes (`done` or `failed`), first run `_schedule_unlocked_tasks()` to cascade `skipped_dep_failed` on failed dependencies or launch newly unlocked `waiting_deps` / `queued` tasks!
  - Check all tasks in the same `batch_id` (if `batch_id` is set):
    - If ANY sibling in `batch_id` is still in `("waiting_deps", "queued", "running")`, **hold the browser wakeup** (do NOT spam Gemini Web after every sub-task!).
    - Once ALL tasks in `batch_id` have settled into `("done", "failed", "skipped_dep_failed", "approved", "aborted")`, enqueue ONE consolidated batch wakeup message listing all tags, statuses, exit codes, and digests (`supersede_pending=True`)!
    - Exception: `awaiting_approval` ALWAYS bypasses the barrier immediately so human/master can answer without deadlock!

### 2. `userscript/pc-mcp-dual-bridge.user.js`
- Upgrade `insertPromptText(text)` with the 3-stage resilient rich-text injection fallback (strictly zero `.innerHTML` for TrustedHTML safety):
  1. Focus editor, select all & delete, dispatch `ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt })`;
  2. Verify composer text length >= 50% of `text.trim().length`; if short, fallback to `document.execCommand('insertText', false, text)`;
  3. Verify again; if still short, build `<p>` elements with `document.createElement('p')` (`p.textContent = line || '\u200B'`), call `composer.replaceChildren(...paragraphs)`, and dispatch `new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste', data: text })`.
- Enhance `formatActiveHarnessBadge(ah)` so when `ah.active_count > 1` (e.g. `active_harness` includes `active_count`, `batch_id`, `completed_in_batch`, `total_in_batch`), the pill displays e.g. `🎯 B-1128-01 · 并行 1/3`!

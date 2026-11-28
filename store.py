"""Thread-safe SQLite WAL task and incremental log store for pc-harness-mcp v2.0."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

ACTIVE_STATUSES: tuple[str, ...] = ("waiting_deps", "queued", "running", "awaiting_approval")
TERMINAL_WORK_STATUSES: tuple[str, ...] = ("done", "failed", "skipped_dep_failed")
FINAL_CLOSED_STATUSES: tuple[str, ...] = ("approved", "aborted")

_LEGACY_TASK_DIRS: tuple[str, ...] = (
    "01_queued",
    "02_running",
    "03_awaiting_approval",
    "04_done",
    "05_failed",
)

_MAX_LOG_LINE_CHARS = 4000
_TRUNCATION_SUFFIX = " …(truncated)"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    tag TEXT PRIMARY KEY,
    batch_id TEXT,
    worker_id TEXT,
    driver TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    resolution TEXT,
    depends_on_json TEXT,
    scope_files_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    task_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_batch_id ON tasks(batch_id);
CREATE INDEX IF NOT EXISTS idx_tasks_worker_status ON tasks(worker_id, status);

CREATE TABLE IF NOT EXISTS task_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tag TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 1,
    ts REAL NOT NULL,
    stream TEXT NOT NULL DEFAULT 'stdout',
    line TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_logs_tag_id ON task_logs(tag, id);
"""


def _norm_opt_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


class TaskStore:
    """Thread-safe SQLite WAL repository for tasks and incremental worker logs."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def __enter__(self) -> TaskStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("TaskStore connection is closed")
        return self._conn

    def close(self) -> None:
        """Cleanly closes SQLite connection (idempotent; safe for Windows temp dir cleanup)."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def upsert_task(self, task: dict[str, Any]) -> None:
        """Atomically inserts or updates `task` keyed by `task['tag']`."""
        if not isinstance(task, dict):
            raise TypeError("task must be a dict")
        tag = str(task.get("tag") or "").strip()
        if not tag:
            raise ValueError("task['tag'] is required")

        wb = task.get("worker_binding")
        wb_dict = wb if isinstance(wb, dict) else {}
        spec = task.get("spec")
        spec_dict = spec if isinstance(spec, dict) else {}

        batch_id = _norm_opt_str(task.get("batch_id"))
        driver = str(task.get("driver") or wb_dict.get("driver") or "auto").strip() or "auto"
        worker_id = (
            str(
                task.get("worker_id")
                or wb_dict.get("worker_id")
                or wb_dict.get("driver")
                or driver
                or "auto"
            ).strip()
            or "auto"
        )
        round_num = int(task.get("round") or 1)
        status = str(task.get("status") or "queued").strip() or "queued"
        resolution = _norm_opt_str(task.get("resolution"))

        raw_deps = task.get("depends_on")
        if not raw_deps:
            raw_deps = spec_dict.get("depends_on")
        depends_on = [str(d) for d in (raw_deps or []) if str(d).strip()]

        raw_scope = spec_dict.get("scope_files")
        if not raw_scope:
            raw_scope = task.get("scope_files")
        scope_files = [str(s) for s in (raw_scope or []) if str(s).strip()]

        now = time.time()
        created_at = float(task["created_at"]) if task.get("created_at") is not None else now
        updated_at = float(task["updated_at"]) if task.get("updated_at") is not None else now

        stored_task = dict(task)
        stored_task["tag"] = tag
        stored_task["batch_id"] = batch_id
        stored_task["worker_id"] = worker_id
        stored_task["driver"] = driver
        stored_task["round"] = round_num
        stored_task["status"] = status
        stored_task["resolution"] = resolution
        stored_task["depends_on"] = depends_on
        stored_task["created_at"] = created_at
        stored_task["updated_at"] = updated_at

        depends_on_json = json.dumps(depends_on, ensure_ascii=False)
        scope_files_json = json.dumps(scope_files, ensure_ascii=False)
        task_json = json.dumps(stored_task, ensure_ascii=False)

        with self._lock:
            conn = self._require_conn()
            conn.execute(
                """
                INSERT INTO tasks (
                    tag, batch_id, worker_id, driver, round, status, resolution,
                    depends_on_json, scope_files_json, created_at, updated_at, task_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tag) DO UPDATE SET
                    batch_id = excluded.batch_id,
                    worker_id = excluded.worker_id,
                    driver = excluded.driver,
                    round = excluded.round,
                    status = excluded.status,
                    resolution = excluded.resolution,
                    depends_on_json = excluded.depends_on_json,
                    scope_files_json = excluded.scope_files_json,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at,
                    task_json = excluded.task_json
                """,
                (
                    tag,
                    batch_id,
                    worker_id,
                    driver,
                    round_num,
                    status,
                    resolution,
                    depends_on_json,
                    scope_files_json,
                    created_at,
                    updated_at,
                    task_json,
                ),
            )
            conn.commit()

    @staticmethod
    def _row_to_task(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        try:
            task = json.loads(row["task_json"])
            if not isinstance(task, dict):
                task = {}
        except Exception:
            task = {}

        task["tag"] = row["tag"]
        task["batch_id"] = row["batch_id"]
        task["worker_id"] = row["worker_id"]
        task["driver"] = row["driver"]
        task["round"] = int(row["round"])
        task["status"] = row["status"]
        task["resolution"] = row["resolution"]
        task["created_at"] = float(row["created_at"])
        task["updated_at"] = float(row["updated_at"])
        try:
            deps = json.loads(row["depends_on_json"]) if row["depends_on_json"] else []
        except Exception:
            deps = []
        task["depends_on"] = deps if isinstance(deps, list) else []
        return task

    def get_task(self, tag: str) -> dict[str, Any] | None:
        """Returns full parsed task dict (with top-level indexed columns synced) or None."""
        clean_tag = str(tag or "").strip()
        if not clean_tag:
            return None
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM tasks WHERE tag = ?", (clean_tag,)).fetchone()
        return self._row_to_task(row)

    def delete_task(self, tag: str) -> bool:
        """Deletes a task and its logs by tag. Returns True if a task row was removed."""
        clean_tag = str(tag or "").strip()
        if not clean_tag:
            return False
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute("DELETE FROM tasks WHERE tag = ?", (clean_tag,))
            conn.execute("DELETE FROM task_logs WHERE tag = ?", (clean_tag,))
            conn.commit()
            return cur.rowcount > 0

    def list_tasks(
        self,
        *,
        statuses: list[str] | tuple[str, ...] | set[str] | None = None,
        batch_id: str | None = None,
        worker_id: str | None = None,
        driver: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Returns parsed task dicts ordered deterministically by created_at ASC, tag ASC."""
        if limit <= 0:
            return []
        conds: list[str] = []
        vals: list[Any] = []

        if statuses is not None:
            status_list = [str(s) for s in statuses if str(s)]
            if not status_list:
                return []
            placeholders = ",".join("?" * len(status_list))
            conds.append(f"status IN ({placeholders})")
            vals.extend(status_list)
        if batch_id is not None:
            conds.append("batch_id = ?")
            vals.append(batch_id)
        if worker_id is not None:
            conds.append("worker_id = ?")
            vals.append(worker_id)
        if driver is not None:
            conds.append("driver = ?")
            vals.append(driver)

        sql = "SELECT * FROM tasks"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY created_at ASC, tag ASC LIMIT ?"
        vals.append(int(limit))

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, vals).fetchall()
        return [t for r in rows if (t := self._row_to_task(r)) is not None]

    def count_active(
        self,
        *,
        worker_id: str | None = None,
        driver: str | None = None,
        include_queued: bool = False,
    ) -> int:
        """Counts tasks occupying execution slots (running/awaiting_approval, plus queued if requested)."""
        target_statuses = ("queued", "running", "awaiting_approval") if include_queued else ("running", "awaiting_approval")
        placeholders = ",".join("?" * len(target_statuses))
        conds = [f"status IN ({placeholders})"]
        vals: list[Any] = list(target_statuses)

        if worker_id is not None:
            conds.append("worker_id = ?")
            vals.append(worker_id)
        if driver is not None:
            conds.append("driver = ?")
            vals.append(driver)

        sql = "SELECT COUNT(*) FROM tasks WHERE " + " AND ".join(conds)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(sql, vals).fetchone()
        return int(row[0]) if row else 0

    def append_log(
        self,
        tag: str,
        line: str,
        *,
        round_num: int = 1,
        stream: str = "stdout",
        ts: float | None = None,
    ) -> int:
        """Appends a single log line (truncating >4000 chars safely), returning the inserted row id."""
        clean_tag = str(tag or "").strip()
        if not clean_tag:
            raise ValueError("tag is required")
        text = "" if line is None else str(line)
        if len(text) > _MAX_LOG_LINE_CHARS:
            keep = _MAX_LOG_LINE_CHARS - len(_TRUNCATION_SUFFIX)
            text = text[:keep] + _TRUNCATION_SUFFIX
        ts_val = float(ts if ts is not None else time.time())
        stream_val = str(stream or "stdout")
        round_val = int(round_num)

        with self._lock:
            conn = self._require_conn()
            cur = conn.execute(
                "INSERT INTO task_logs (tag, round, ts, stream, line) VALUES (?, ?, ?, ?, ?)",
                (clean_tag, round_val, ts_val, stream_val, text),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def get_logs(
        self,
        tag: str,
        *,
        after_id: int = 0,
        round_num: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Returns log entries ordered by id ASC."""
        clean_tag = str(tag or "").strip()
        if not clean_tag or limit <= 0:
            return []
        conds = ["tag = ?", "id > ?"]
        vals: list[Any] = [clean_tag, int(after_id)]
        if round_num is not None:
            conds.append("round = ?")
            vals.append(int(round_num))
        vals.append(int(limit))

        sql = (
            "SELECT id, tag, round, ts, stream, line FROM task_logs "
            f"WHERE {' AND '.join(conds)} ORDER BY id ASC LIMIT ?"
        )
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, vals).fetchall()
        return [
            {
                "id": int(r["id"]),
                "tag": str(r["tag"]),
                "round": int(r["round"]),
                "ts": float(r["ts"]),
                "stream": str(r["stream"]),
                "line": str(r["line"]),
            }
            for r in rows
        ]

    def import_legacy_dir_tasks(self, tasks_root: Path | str) -> int:
        """Scans legacy stage dirs (01_queued..05_failed) and imports missing tasks by tag."""
        root = Path(tasks_root)
        if not root.is_dir():
            return 0

        candidates: dict[str, tuple[float, dict[str, Any]]] = {}
        for folder in _LEGACY_TASK_DIRS:
            stage_dir = root / folder
            if not stage_dir.is_dir():
                continue
            for fp in sorted(stage_dir.glob("*.json")):
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                tag = str(data.get("tag") or "").strip()
                if not tag:
                    continue
                try:
                    updated_at = float(data.get("updated_at") or 0.0)
                except (TypeError, ValueError):
                    updated_at = 0.0
                prev = candidates.get(tag)
                if prev is None or updated_at >= prev[0]:
                    candidates[tag] = (updated_at, data)

        if not candidates:
            return 0

        imported = 0
        with self._lock:
            conn = self._require_conn()
            existing_rows = conn.execute("SELECT tag FROM tasks").fetchall()
            existing_tags = {str(r["tag"]) for r in existing_rows}
            for tag in sorted(candidates):
                if tag in existing_tags:
                    continue
                _, data = candidates[tag]
                self.upsert_task(data)
                existing_tags.add(tag)
                imported += 1
        return imported

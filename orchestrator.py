"""Master-Worker State Machine & 8-Tool MCP Orchestrator for pc-harness-mcp.

Owns:
- POSIX 5-state atomic task directory transitions (`.harness/tasks/01_queued` ~ `05_failed`)
  and `.harness/runtime/events.jsonl` audit trail;
- Strict 8-tool MCP surface (`harness_bootstrap`, `harness_dispatch`, `harness_audit`,
  `harness_resolve` + 4 read-only probes `list_dir`, `find_files`, `grep_search`, `read_file`);
- Ironclad Piece 1: Single-point Interaction Gate (`03_awaiting_approval` -> `answer`);
- Ironclad Piece 2: Idempotency lock on `(tag, round)` / `idempotency_key` + wakeup deduplication
  on `(tag, round, status)` (allowing `awaiting_approval` -> `answer` -> `done` to wake twice while
  blocking duplicate `(tag, round, "done")` reports from double-waking);
- Single active task serial mutex & 3-round rework circuit breaker (`round >= 1 + max_rework_rounds`);
- Ironclad Piece 4: Debounced heartbeat reconciliation (2 consecutive missed checks before failure).
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bridge_lite import BridgeLiteManager, clean_conversation_id

LOG = logging.getLogger("pc-harness-mcp.orchestrator")

# ---------------------------------------------------------------------------
# Cross-module imports (Subagent 1 & Subagent 2) with pure-stdlib fallbacks
# when running isolated unit tests prior to workspace merge.
# ---------------------------------------------------------------------------

_FALLBACK_IGNORE_DIRS: set[str] = {
    ".git", ".harness", ".mcp_snapshots", ".tmp_outputs", "__pycache__",
    "node_modules", ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache",
}
_FALLBACK_IGNORE_FILES: set[str] = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Cargo.lock", "poetry.lock",
}
_FALLBACK_IGNORE_GLOBS: tuple[str, ...] = ("*.min.js", "*.min.css", "*.map", "*.pyc", "*.pyo")

try:
    from snapshot_diff import (  # type: ignore[import-not-found]
        DEFAULT_IGNORE_DIRS,
        capture_baseline,
        compute_audit_diff,
        rollback_to_baseline,
    )
except ImportError:
    DEFAULT_IGNORE_DIRS = set(_FALLBACK_IGNORE_DIRS)

    def _fb_rel_posix(workspace: Path, p: Path) -> str:
        return p.relative_to(workspace).as_posix()

    def _fb_should_skip_file(name: str) -> bool:
        if name in _FALLBACK_IGNORE_FILES:
            return True
        return any(fnmatch.fnmatch(name, pat) for pat in _FALLBACK_IGNORE_GLOBS)

    def capture_baseline(
        workspace: Path,
        tag: str,
        round_num: int = 1,
        extra_ignore_dirs: list[str] | None = None,
        max_backup_bytes: int = 524_288,
    ) -> dict[str, Any]:
        ws = Path(workspace).resolve()
        snap_dir = ws / ".harness" / "snapshots" / f"{tag}_r{round_num}"
        files_dir = snap_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        ignores = set(_FALLBACK_IGNORE_DIRS) | set(extra_ignore_dirs or ())
        manifest_files: dict[str, dict[str, Any]] = {}
        backed_up = 0
        for root, dirnames, filenames in os.walk(ws):
            dirnames[:] = sorted(d for d in dirnames if d not in ignores)
            root_p = Path(root)
            for fn in sorted(filenames):
                fp = root_p / fn
                try:
                    raw = fp.read_bytes()
                    st = fp.stat()
                except OSError:
                    continue
                rel = _fb_rel_posix(ws, fp)
                is_bin = b"\x00" in raw[:8192]
                backed = False
                if not is_bin and not _fb_should_skip_file(fn) and len(raw) <= max_backup_bytes:
                    dst = files_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(raw)
                    backed = True
                    backed_up += 1
                manifest_files[rel] = {
                    "size": len(raw),
                    "mtime_ns": st.st_mtime_ns,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "is_binary": is_bin,
                    "backed_up": backed,
                }
        now = time.time()
        manifest = {
            "tag": tag,
            "round": round_num,
            "captured_at": now,
            "extra_ignore_dirs": list(extra_ignore_dirs or ()),
            "files": manifest_files,
        }
        (snap_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "ok": True,
            "snapshot_dir": str(snap_dir),
            "file_count": len(manifest_files),
            "backed_up_count": backed_up,
            "captured_at": now,
        }

    def compute_audit_diff(
        workspace: Path,
        tag: str,
        round_num: int = 1,
        scope_files: list[str] | None = None,
        detail_files: list[str] | None = None,
        max_inline_chars: int = 12_000,
        max_lines_per_file: int = 120,
    ) -> dict[str, Any]:
        ws = Path(workspace).resolve()
        snap_dir = ws / ".harness" / "snapshots" / f"{tag}_r{round_num}"
        manifest_path = snap_dir / "manifest.json"
        if not manifest_path.is_file():
            return {
                "ok": False,
                "tag": tag,
                "round": round_num,
                "added_files": [],
                "modified_files": [],
                "deleted_files": [],
                "changed_files": [],
                "out_of_scope_files": [],
                "diff_text": "(snapshot manifest not found)",
                "truncated": False,
                "stats": {"added": 0, "modified": 0, "deleted": 0},
            }
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
        ignores = set(_FALLBACK_IGNORE_DIRS) | set(manifest.get("extra_ignore_dirs") or ())

        cur_files: dict[str, bytes] = {}
        for root, dirnames, filenames in os.walk(ws):
            dirnames[:] = sorted(d for d in dirnames if d not in ignores)
            root_p = Path(root)
            for fn in sorted(filenames):
                fp = root_p / fn
                try:
                    cur_files[_fb_rel_posix(ws, fp)] = fp.read_bytes()
                except OSError:
                    continue

        added = sorted(p for p in cur_files if p not in base_files)
        deleted = sorted(p for p in base_files if p not in cur_files)
        modified = sorted(
            p for p in cur_files
            if p in base_files and hashlib.sha256(cur_files[p]).hexdigest() != base_files[p].get("sha256")
        )
        changed = sorted(set(added) | set(modified) | set(deleted))

        norm_scope = [s.replace("\\", "/").strip("/") for s in (scope_files or ()) if str(s).strip()]
        out_of_scope: list[str] = []
        if norm_scope:
            for p in changed:
                if not any(p == sc or p.startswith(sc + "/") or fnmatch.fnmatch(p, sc) for sc in norm_scope):
                    out_of_scope.append(p)

        detail_set = {s.replace("\\", "/").strip("/") for s in (detail_files or ())}
        chunks: list[str] = []
        truncated = False
        for p in changed:
            if _fb_should_skip_file(Path(p).name):
                chunks.append(f"diff -- {p} (ignored lock/minified file changed)")
                continue
            old_text = ""
            if p in base_files and base_files[p].get("backed_up"):
                bak = snap_dir / "files" / p
                if bak.is_file():
                    old_text = bak.read_bytes().decode("utf-8", "replace")
            new_text = ""
            if p in cur_files:
                raw_new = cur_files[p]
                if b"\x00" in raw_new[:8192]:
                    chunks.append(f"diff -- {p} (binary file changed, {len(raw_new)} bytes)")
                    continue
                new_text = raw_new.decode("utf-8", "replace")
            diff_lines = list(
                difflib.unified_diff(
                    old_text.splitlines(),
                    new_text.splitlines(),
                    fromfile=f"a/{p}",
                    tofile=f"b/{p}",
                    lineterm="",
                )
            )
            if p not in detail_set and len(diff_lines) > max_lines_per_file:
                diff_lines = diff_lines[:max_lines_per_file] + [
                    f"... ({len(diff_lines) - max_lines_per_file} more lines; pass detail_files=['{p}'] to expand)"
                ]
                truncated = True
            chunks.append("\n".join(diff_lines))

        diff_text = "\n".join(c for c in chunks if c)
        if len(diff_text) > max_inline_chars:
            diff_text = diff_text[:max_inline_chars] + "\n... [diff truncated at max_inline_chars]"
            truncated = True

        return {
            "ok": True,
            "tag": tag,
            "round": round_num,
            "added_files": added,
            "modified_files": modified,
            "deleted_files": deleted,
            "changed_files": changed,
            "out_of_scope_files": out_of_scope,
            "diff_text": diff_text,
            "truncated": truncated,
            "stats": {"added": len(added), "modified": len(modified), "deleted": len(deleted)},
        }

    def rollback_to_baseline(
        workspace: Path,
        tag: str,
        round_num: int = 1,
    ) -> dict[str, Any]:
        ws = Path(workspace).resolve()
        snap_dir = ws / ".harness" / "snapshots" / f"{tag}_r{round_num}"
        manifest_path = snap_dir / "manifest.json"
        if not manifest_path.is_file():
            return {
                "ok": False,
                "restored_files": [],
                "removed_added_files": [],
                "skipped_unbacked_files": [],
            }
        diff = compute_audit_diff(ws, tag, round_num)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
        removed: list[str] = []
        restored: list[str] = []
        skipped: list[str] = []

        for p in diff["added_files"]:
            fp = ws / p
            try:
                if fp.is_file():
                    fp.unlink()
                    removed.append(p)
            except OSError:
                skipped.append(p)

        for p in sorted(set(diff["modified_files"]) | set(diff["deleted_files"])):
            bak = snap_dir / "files" / p
            if base_files.get(p, {}).get("backed_up") and bak.is_file():
                dst = ws / p
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(bak.read_bytes())
                restored.append(p)
            else:
                skipped.append(p)

        return {
            "ok": True,
            "restored_files": restored,
            "removed_added_files": removed,
            "skipped_unbacked_files": skipped,
        }


try:
    from readonly_tools import ReadonlyToolset  # type: ignore[import-not-found]
except ImportError:
    class ReadonlyToolset:  # type: ignore[no-redef]
        """Pure-stdlib fallback ReadonlyToolset matching INTERFACES.md."""

        _TOOL_NAMES = ("list_dir", "find_files", "grep_search", "read_file")

        def __init__(
            self,
            workspace: Path,
            ignore_dirs: set[str] | None = None,
            max_output_chars: int = 32_000,
        ) -> None:
            self.workspace = Path(workspace).resolve()
            self.ignore_dirs = set(ignore_dirs or _FALLBACK_IGNORE_DIRS)
            self.max_output_chars = max_output_chars

        def set_workspace(self, workspace: Path) -> None:
            self.workspace = Path(workspace).resolve()

        def has_tool(self, name: str) -> bool:
            return name in self._TOOL_NAMES

        def tool_definitions(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "list_dir",
                    "description": "受忽略列表与工作区安全边界保护的只读目录列举。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "相对或工作区内目录路径（默认 '.'）。"},
                            "recursive": {"type": "boolean", "description": "是否递归列举（默认 false）。"},
                            "max_entries": {"type": "integer", "minimum": 1, "maximum": 1000},
                        },
                    },
                },
                {
                    "name": "find_files",
                    "description": "工作区内纯标准库通配符文件名检索。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string", "description": "文件名通配符（如 '*.py'）。"},
                            "path": {"type": "string", "description": "起始子目录（默认 '.'）。"},
                            "max_results": {"type": "integer", "minimum": 1, "maximum": 1000},
                        },
                    },
                },
                {
                    "name": "grep_search",
                    "description": "工作区内纯标准库全文/正则只读检索。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "关键词或正则表达式。"},
                            "path": {"type": "string", "description": "起始路径（默认 '.'）。"},
                            "is_regex": {"type": "boolean"},
                            "case_sensitive": {"type": "boolean"},
                            "include": {"type": "string"},
                            "max_matches": {"type": "integer", "minimum": 1, "maximum": 300},
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "read_file",
                    "description": "按行区间只读查看工作区内源码文件。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "工作区内文件路径。"},
                            "start_line": {"type": "integer", "minimum": 1},
                            "end_line": {"type": "integer", "minimum": 1},
                        },
                        "required": ["path"],
                    },
                },
            ]

        def _confine(self, raw_path: str | None) -> Path:
            rel = str(raw_path or ".").strip() or "."
            cand = (self.workspace / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
            ws_norm = os.path.normcase(str(self.workspace))
            cand_norm = os.path.normcase(str(cand))
            if cand_norm != ws_norm and not cand_norm.startswith(ws_norm + os.sep):
                raise ValueError(f"path escapes workspace boundary: {raw_path}")
            return cand

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            args = arguments or {}
            if name == "list_dir":
                target = self._confine(args.get("path", "."))
                if not target.is_dir():
                    raise ValueError(f"not a directory: {target}")
                max_e = max(1, min(int(args.get("max_entries", 200)), 1000))
                recursive = bool(args.get("recursive", False))
                entries: list[str] = []
                if not recursive:
                    for item in sorted(target.iterdir(), key=lambda x: x.name.lower()):
                        if item.is_dir() and item.name in self.ignore_dirs:
                            continue
                        entries.append(item.name + ("/" if item.is_dir() else ""))
                        if len(entries) >= max_e:
                            break
                else:
                    for r, dirs, files in os.walk(target):
                        dirs[:] = sorted(d for d in dirs if d not in self.ignore_dirs)
                        rp = Path(r)
                        for fn in sorted(files):
                            entries.append((rp / fn).relative_to(target).as_posix())
                            if len(entries) >= max_e:
                                break
                        if len(entries) >= max_e:
                            break
                return {"content": [{"type": "text", "text": "\n".join(entries) or "(empty)"}], "isError": False}

            if name == "find_files":
                target = self._confine(args.get("path", "."))
                pat = str(args.get("pattern") or "*")
                max_r = max(1, min(int(args.get("max_results", 200)), 1000))
                hits: list[str] = []
                for r, dirs, files in os.walk(target):
                    dirs[:] = sorted(d for d in dirs if d not in self.ignore_dirs)
                    rp = Path(r)
                    for fn in sorted(files):
                        rel = (rp / fn).relative_to(self.workspace).as_posix()
                        if fnmatch.fnmatch(fn, pat) or fnmatch.fnmatch(rel, pat):
                            hits.append(rel)
                            if len(hits) >= max_r:
                                break
                    if len(hits) >= max_r:
                        break
                return {"content": [{"type": "text", "text": "\n".join(hits) or "(no matches)"}], "isError": False}

            if name == "grep_search":
                target = self._confine(args.get("path", "."))
                query = str(args.get("query") or "")
                if not query:
                    raise ValueError("query is required")
                is_rx = bool(args.get("is_regex", False))
                cs = bool(args.get("case_sensitive", True))
                inc = str(args.get("include") or "").strip()
                max_m = max(1, min(int(args.get("max_matches", 60)), 300))
                flags = 0 if cs else re.IGNORECASE
                rx = re.compile(query if is_rx else re.escape(query), flags)
                files_iter = [target] if target.is_file() else []
                if target.is_dir():
                    for r, dirs, files in os.walk(target):
                        dirs[:] = sorted(d for d in dirs if d not in self.ignore_dirs)
                        for fn in sorted(files):
                            if inc and not fnmatch.fnmatch(fn, inc):
                                continue
                            files_iter.append(Path(r) / fn)
                matches: list[str] = []
                for fp in files_iter:
                    try:
                        raw = fp.read_bytes()
                    except OSError:
                        continue
                    if b"\x00" in raw[:4096] or len(raw) > 2_000_000:
                        continue
                    txt = raw.decode("utf-8", "replace")
                    rel = fp.relative_to(self.workspace).as_posix()
                    for idx, line in enumerate(txt.splitlines(), start=1):
                        if rx.search(line):
                            matches.append(f"{rel}:{idx}: {line[:240]}")
                            if len(matches) >= max_m:
                                break
                    if len(matches) >= max_m:
                        break
                return {"content": [{"type": "text", "text": "\n".join(matches) or "(no matches)"}], "isError": False}

            if name == "read_file":
                target = self._confine(args.get("path"))
                if not target.is_file():
                    raise ValueError(f"file not found: {target}")
                lines = target.read_bytes().decode("utf-8", "replace").splitlines()
                s = max(1, int(args.get("start_line") or 1))
                e = min(len(lines), int(args.get("end_line") or len(lines)))
                picked = [f"{ln_no}: {lines[ln_no - 1]}" for ln_no in range(s, e + 1)] if lines and s <= e else []
                out = "\n".join(picked)
                if len(out) > self.max_output_chars:
                    out = out[: self.max_output_chars] + "\n... [truncated]"
                return {"content": [{"type": "text", "text": out}], "isError": False}

            raise ValueError(f"unknown readonly tool: {name}")


try:
    from drivers import (  # type: ignore[import-not-found]
        DriverRegistry,
        atomic_write_json,
        extract_digest,
        read_json_safe,
    )
except ImportError:
    def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.tmp.{uuid.uuid4().hex[:8]}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)

    def read_json_safe(path: Path, default: Any = None) -> Any:
        p = Path(path)
        if not p.is_file():
            return default
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default

    def extract_digest(raw_text: str, max_chars: int = 600) -> str:
        txt = str(raw_text or "").strip()
        if "===DIGEST===" in txt:
            after = txt.split("===DIGEST===", 1)[1]
            body = after.split("===END_DIGEST===", 1)[0].strip()
            return body[:max_chars]
        return txt[-max_chars:] if len(txt) > max_chars else txt

    class DriverRegistry:  # type: ignore[no-redef]
        """Pure-stdlib fallback DriverRegistry matching INTERFACES.md."""

        def __init__(
            self,
            workspace: Path,
            config: dict[str, Any] | None = None,
            server_base_url: str = "http://127.0.0.1:15673",
            local_token: str = "",
            on_driver_event: Callable[[dict[str, Any]], None] | None = None,
        ) -> None:
            self.workspace = Path(workspace).resolve()
            self.config = dict(config or {})
            self.server_base_url = server_base_url
            self.local_token = local_token
            self.on_driver_event = on_driver_event

        def set_workspace(self, workspace: Path) -> None:
            self.workspace = Path(workspace).resolve()

        def set_event_callback(self, cb: Callable[[dict[str, Any]], None]) -> None:
            self.on_driver_event = cb

        def probe_all(self, force_refresh: bool = False) -> dict[str, Any]:  # noqa: ARG002
            now = time.time()
            waiters_path = self.workspace / ".harness" / "runtime" / "waiters.json"
            w_data = read_json_safe(waiters_path, {}) or {}
            waiters = w_data.get("waiters") if isinstance(w_data, dict) else {}
            live_waiters = 0
            if isinstance(waiters, dict):
                for rec in waiters.values():
                    if isinstance(rec, dict) and (now - float(rec.get("last_heartbeat") or 0)) <= 30.0:
                        live_waiters += 1
            mb_ready = live_waiters > 0
            return {
                "effective_tier": "L1" if mb_ready else "L0",
                "recommended_driver": "mailbox_wait" if mb_ready else None,
                "tracks": {
                    "host_bridge": {"tier": "L3+", "available": False, "ready": False, "reason": "fallback", "detail": {}},
                    "acp_stdio": {"tier": "L3", "available": False, "ready": False, "reason": "fallback", "detail": {}},
                    "spawn_cli": {"tier": "L2", "available": False, "ready": False, "reason": "fallback", "detail": {}},
                    "mailbox_wait": {
                        "tier": "L1",
                        "available": True,
                        "ready": mb_ready,
                        "reason": f"{live_waiters} live waiter(s)" if mb_ready else "no active waiter within 30s",
                        "detail": {"live_waiters": live_waiters},
                    },
                },
                "probed_at": now,
            }

        def dispatch_task(
            self,
            task: dict[str, Any],
            prompt_markdown: str,
            driver_name: str | None = None,
        ) -> dict[str, Any]:
            tag = str(task["tag"])
            round_num = int(task.get("round") or 1)
            run_dir = self.workspace / ".harness" / "runs" / tag
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / f"prompt_r{round_num}.md").write_text(prompt_markdown, encoding="utf-8")
            chosen = driver_name or "mailbox_wait"
            return {
                "ok": True,
                "driver": chosen,
                "mode": "pull" if chosen == "mailbox_wait" else "push",
                "pid": None,
                "worker_session_id": None,
                "error": None,
            }

        def answer_interaction(self, tag: str, round_num: int, answer: str) -> dict[str, Any]:
            ans_path = self.workspace / ".harness" / "runs" / tag / f"answer_r{round_num}.json"
            atomic_write_json(ans_path, {
                "tag": tag,
                "round": round_num,
                "answer": answer,
                "answered_at": time.time(),
            })
            return {"ok": True, "tag": tag, "round": round_num}

        def abort_task(self, task: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "tag": task.get("tag"), "aborted": True}


# ---------------------------------------------------------------------------
# Constants & Schemas
# ---------------------------------------------------------------------------

STATE_DIRS: dict[str, str] = {
    "queued": "01_queued",
    "running": "02_running",
    "awaiting_approval": "03_awaiting_approval",
    "done": "04_done",
    "failed": "05_failed",
    "aborted": "05_failed",
    "exited_without_report": "05_failed",
}

ACTIVE_STATUSES: frozenset[str] = frozenset({"queued", "running", "awaiting_approval"})
TERMINAL_ROUND_STATUSES: frozenset[str] = frozenset({"done", "failed", "exited_without_report", "aborted"})

_TAG_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")

ARCHITECT_CONTRACT_TEXT = (
    "【pc-harness-mcp 主控 Architect 铁律契约】\n"
    "1. 职责硬隔离：你担任 Web 主控架构师（Architect），只允许使用 4 个只读探针（`list_dir`、`find_files`、"
    "`grep_search`、`read_file`）摸底代码，严禁在对话正文手写长篇补丁代替本地施工。\n"
    "2. 派单即停笔：调用 `harness_dispatch` 或 `harness_resolve(decision='rework'|'answer')` 后，"
    "必须立即结束当前回合输出，静候本地 Worker 经油猴桥自动唤醒下一回合。\n"
    "3. 客观 Diff 验收：收到从端唤醒后，必须先调 `harness_audit(tag=...)` 核查服务端快照增量 Diff 与越界告警，"
    "再调 `harness_resolve(decision='approve'|'rework'|'abort')` 收口（单工单最多允许返工 3 轮，第 4 次自动熔断）。\n"
    "4. L0 未就绪保护：若 `effective_tier == 'L0'` 且用户尚未启动本地从端，请先引导用户在本地工作区启动从端"
    "（如 `python worker_ctl.py wait` 或开启 DSH/ACP 服务），或显式以 `driver='mailbox_wait'` 投递信箱驻守单。"
)

ORCHESTRATION_TOOL_DEFS: list[dict[str, Any]] = [
    {
        "name": "harness_bootstrap",
        "description": (
            "主从编排会话冷启动：执行 0-Token 四轨驱动静态探针（Track A~D），返回工作区顶层概览、"
            "当前活跃工单状态，并注入《主控 Architect 行为契约》。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_refresh": {
                    "type": "boolean",
                    "description": "是否强制刷新 60s 驱动探针缓存（默认 false）。",
                },
                "max_entries": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "工作区顶层目录概览最大条目数（默认 60）。",
                },
            },
        },
    },
    {
        "name": "harness_dispatch",
        "description": (
            "创建并派发本地施工工单：签发唯一 tag、拍摄派单前文件指纹快照基线、校验单任务串行互斥与幂等锁、"
            "投递至本地驱动轨道。调用成功后必须立即停止本回合输出，等待油猴桥自动唤醒。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "工单简短标题。"},
                "objective": {"type": "string", "description": "明确具体的施工目标、接口要求与完成定义。"},
                "scope_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "允许修改的工作区相对路径或通配符列表（用于越界修改审计）。",
                },
                "constraints": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "工程红线与约束条件列表。",
                },
                "verify_cmd": {"type": "string", "description": "从端提交前必须执行的验证测试命令。"},
                "risk_level": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "风险等级（默认 medium）。",
                },
                "driver": {
                    "type": "string",
                    "enum": ["auto", "host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait"],
                    "description": "可选：强制指定驱动轨道；留空或传 'auto' 按探针最优档自动选择。",
                },
                "tag": {"type": "string", "description": "可选：自定义工单号（如 T-1128-01），留空自动签发。"},
                "idempotency_key": {"type": "string", "description": "可选：防断线重放幂等键。"},
                "conversation_id": {"type": "string", "description": "可选：显式指定绑定的 Gemini 会话 ID。"},
                "tab_id": {"type": "string", "description": "可选：显式指定绑定的浏览器 tab_id。"},
            },
            "required": ["title", "objective"],
        },
    },
    {
        "name": "harness_audit",
        "description": (
            "主客观分离验收工单：读取从端按轮次归档汇报（DIGEST + 自测退出码）并由服务端基于派单前快照计算"
            "确定性增量 Unified Diff 与 scope_files 越界文件清单（完全不依赖 .git）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "目标工单号（留空默认审计最近活跃工单）。"},
                "round": {"type": "integer", "minimum": 1, "description": "指定审计轮次（默认当前最新轮次）。"},
                "detail_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "点名完整展开 Diff 的相对路径列表（不受单文件行数截断限制）。",
                },
                "max_inline_chars": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 60000,
                    "description": "返回内联 Diff 最大字符数（默认 12000）。",
                },
            },
        },
    },
    {
        "name": "harness_resolve",
        "description": (
            "工单统一裁决收口：支持 approve（验收通过结单）、rework（附修改意见打回下一轮，满 3 次返工后第 4 次自动熔断）、"
            "abort（强杀进程树并可选一键回滚快照基线）、answer（回复 03_awaiting_approval 挂起审批/提问）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "目标工单号。"},
                "decision": {
                    "type": "string",
                    "enum": ["approve", "rework", "abort", "answer"],
                    "description": "裁决动作。",
                },
                "feedback": {"type": "string", "description": "rework 必填返工意见；approve/abort 可选备注。"},
                "answer": {"type": "string", "description": "decision='answer' 时回传给从端挂起提问的拍板指令。"},
                "rollback": {
                    "type": "boolean",
                    "description": "decision='abort' 时是否自动将工作区回滚至快照基线（默认 false）。",
                },
                "rollback_round": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "rollback=true 时回滚到的基准轮次（默认 1，即初始派单前洁净态）。",
                },
                "driver": {
                    "type": "string",
                    "enum": ["host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait"],
                    "description": "rework 时可选切换驱动轨道。",
                },
                "idempotency_key": {"type": "string", "description": "可选：防重复返工/重复答复幂等键。"},
            },
            "required": ["tag", "decision"],
        },
    },
]


class HarnessOrchestrator:
    """Thread-safe master-worker state machine and 8-tool MCP dispatcher."""

    def __init__(
        self,
        workspace: Path | str,
        cfg: dict[str, Any] | None = None,
        bridge: BridgeLiteManager | None = None,
        driver_registry: Any | None = None,
        readonly_toolset: Any | None = None,
        snapshot_ops: dict[str, Callable[..., dict[str, Any]]] | None = None,
        server_base_url: str = "http://127.0.0.1:15673",
        local_token: str = "",
        start_monitor: bool = False,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.workspace = Path(workspace).resolve()
        ws_cfg = self.cfg.get("workspace") or {}
        h_cfg = self.cfg.get("harness") or {}

        self.max_rework_rounds = max(0, int(h_cfg.get("max_rework_rounds", 3)))
        self.idle_timeout_sec = max(10.0, float(h_cfg.get("idle_timeout_sec", 600.0)))
        self.wall_timeout_sec = max(30.0, float(h_cfg.get("wall_timeout_sec", 3600.0)))
        self.heartbeat_interval_sec = max(2.0, float(h_cfg.get("heartbeat_interval_sec", 15.0)))
        self.missed_heartbeat_limit = max(2, int(h_cfg.get("missed_heartbeat_limit", 2)))
        self.audit_max_inline_chars = max(1000, int(h_cfg.get("audit_max_inline_chars", 12_000)))
        self.audit_max_lines_per_file = max(20, int(h_cfg.get("audit_max_lines_per_file", 120)))
        self.max_backup_bytes = max(4096, int(ws_cfg.get("max_backup_bytes", 524_288)))
        self.extra_ignore_dirs = [str(d).strip() for d in (ws_cfg.get("ignored_dirs") or ()) if str(d).strip()]

        self.lock = threading.RLock()
        self._queue_cond = threading.Condition(self.lock)
        self._ensure_harness_dirs()

        # Snapshot functions (allow test stub override via snapshot_ops)
        ops = snapshot_ops or {}
        self._capture_baseline = ops.get("capture_baseline", capture_baseline)
        self._compute_audit_diff = ops.get("compute_audit_diff", compute_audit_diff)
        self._rollback_to_baseline = ops.get("rollback_to_baseline", rollback_to_baseline)

        # Readonly 4-probe toolset
        ignore_set = set(DEFAULT_IGNORE_DIRS) | set(self.extra_ignore_dirs)
        self.readonly = readonly_toolset or ReadonlyToolset(
            workspace=self.workspace,
            ignore_dirs=ignore_set,
            max_output_chars=int(ws_cfg.get("max_output_chars", 32_000)),
        )

        # BridgeLiteManager wiring
        self.bridge = bridge if bridge is not None else BridgeLiteManager()
        self.bridge.set_active_harness_provider(self.get_active_harness)
        self.bridge.set_cid_bound_callback(self.on_web_cid_bound)
        self.bridge.set_nudge_callback(self.handle_nudge_audit)

        # DriverRegistry wiring (pass merged config so both cfg['drivers'][...] and top-level keys work)
        merged_drv_cfg = {**(self.cfg.get("drivers") or {}), **self.cfg}
        self.drivers = driver_registry or DriverRegistry(
            workspace=self.workspace,
            config=merged_drv_cfg,
            server_base_url=server_base_url,
            local_token=local_token,
            on_driver_event=self.on_driver_event,
        )
        if driver_registry is not None and hasattr(driver_registry, "set_event_callback"):
            try:
                driver_registry.set_event_callback(self.on_driver_event)
            except Exception:  # noqa: BLE001
                pass

        # In-memory idempotency & deduplication registries (backed by on-disk task records)
        self._idempotency_records: dict[str, dict[str, Any]] = {}
        self._wake_dedupe_keys: set[tuple[str, int, str]] = set()
        self._answers: dict[tuple[str, int], str] = {}
        self._log_sizes: dict[tuple[str, int], int] = {}
        self._hydrate_existing_state()

        self._closed = False
        self._monitor_thread: threading.Thread | None = None
        if start_monitor:
            self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
            self._monitor_thread.start()

    # ------------------------------------------------------------------
    # Directory & Persistence Helpers
    # ------------------------------------------------------------------

    @property
    def harness_dir(self) -> Path:
        return self.workspace / ".harness"

    @property
    def tasks_root(self) -> Path:
        return self.harness_dir / "tasks"

    @property
    def reports_dir(self) -> Path:
        return self.harness_dir / "reports"

    @property
    def runs_dir(self) -> Path:
        return self.harness_dir / "runs"

    @property
    def runtime_dir(self) -> Path:
        return self.harness_dir / "runtime"

    def _ensure_harness_dirs(self) -> None:
        for folder in set(STATE_DIRS.values()):
            (self.tasks_root / folder).mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        (self.harness_dir / "snapshots").mkdir(parents=True, exist_ok=True)

    def set_workspace(self, workspace: Path | str) -> None:
        with self.lock:
            self.workspace = Path(workspace).resolve()
            self._ensure_harness_dirs()
            if hasattr(self.readonly, "set_workspace"):
                self.readonly.set_workspace(self.workspace)
            if hasattr(self.drivers, "set_workspace"):
                self.drivers.set_workspace(self.workspace)
            self._hydrate_existing_state()

    def close(self) -> None:
        self._closed = True
        with self._queue_cond:
            self._queue_cond.notify_all()

    def _monitor_loop(self) -> None:
        while not self._closed:
            time.sleep(min(self.heartbeat_interval_sec, 5.0))
            if self._closed:
                break
            try:
                self.reconcile_heartbeats()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("heartbeat reconcile error: %s", exc)

    def _hydrate_existing_state(self) -> None:
        with self.lock:
            for task in self._list_all_tasks_locked():
                tag = str(task.get("tag") or "")
                idem = str(task.get("idempotency_key") or "").strip()
                if idem and tag:
                    self._idempotency_records[f"dispatch:{idem}"] = {"tag": tag, "round": int(task.get("round") or 1)}
                for item in task.get("reported_wake_keys") or ():
                    if isinstance(item, list) and len(item) == 3:
                        self._wake_dedupe_keys.add((str(item[0]), int(item[1]), str(item[2])))
                last_ans = task.get("last_interaction_answer")
                if isinstance(last_ans, dict) and last_ans.get("answer") is not None:
                    self._answers[(tag, int(last_ans.get("round") or 1))] = str(last_ans["answer"])

    def _append_event_locked(self, event_name: str, tag: str, round_num: int, **detail: Any) -> None:
        rec = {
            "ts": round(time.time(), 4),
            "event": event_name,
            "tag": tag,
            "round": round_num,
            **detail,
        }
        events_path = self.runtime_dir / "events.jsonl"
        try:
            events_path.parent.mkdir(parents=True, exist_ok=True)
            with open(events_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            LOG.warning("failed writing events.jsonl: %s", exc)

    def _save_task_atomic_locked(self, task: dict[str, Any]) -> Path:
        """Atomically write `<tag>.json` into target POSIX state folder and remove stale copies."""
        tag = str(task["tag"])
        status = str(task["status"])
        folder = STATE_DIRS.get(status, "05_failed")
        target_dir = self.tasks_root / folder
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{tag}.json"

        tmp_path = self.runtime_dir / f".task_{tag}_{uuid.uuid4().hex[:8]}.tmp"
        tmp_path.write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, target_path)

        for other_folder in set(STATE_DIRS.values()):
            if other_folder == folder:
                continue
            stale = self.tasks_root / other_folder / f"{tag}.json"
            if stale.is_file():
                try:
                    stale.unlink()
                except OSError:
                    pass
        return target_path

    def _find_task_locked(self, tag: str) -> tuple[dict[str, Any] | None, Path | None]:
        clean_tag = str(tag or "").strip()
        if not clean_tag:
            return None, None
        candidates: list[tuple[float, dict[str, Any], Path]] = []
        for folder in sorted(set(STATE_DIRS.values())):
            fp = self.tasks_root / folder / f"{clean_tag}.json"
            if fp.is_file():
                data = read_json_safe(fp)
                if isinstance(data, dict):
                    candidates.append((float(data.get("updated_at") or 0), data, fp))
        if not candidates:
            return None, None
        candidates.sort(key=lambda x: x[0], reverse=True)
        best_data, best_path = candidates[0][1], candidates[0][2]
        for _, _, dup_path in candidates[1:]:
            try:
                dup_path.unlink()
            except OSError:
                pass
        return best_data, best_path

    def _list_all_tasks_locked(self) -> list[dict[str, Any]]:
        by_tag: dict[str, dict[str, Any]] = {}
        for folder in sorted(set(STATE_DIRS.values())):
            d = self.tasks_root / folder
            if not d.is_dir():
                continue
            for fp in sorted(d.glob("*.json")):
                data = read_json_safe(fp)
                if not isinstance(data, dict) or not data.get("tag"):
                    continue
                t = str(data["tag"])
                prev = by_tag.get(t)
                if prev is None or float(data.get("updated_at") or 0) >= float(prev.get("updated_at") or 0):
                    by_tag[t] = data
        return sorted(by_tag.values(), key=lambda x: float(x.get("updated_at") or 0), reverse=True)

    def _get_active_task_locked(self) -> dict[str, Any] | None:
        for folder in ("01_queued", "02_running", "03_awaiting_approval"):
            d = self.tasks_root / folder
            if not d.is_dir():
                continue
            for fp in sorted(d.glob("*.json")):
                data = read_json_safe(fp)
                if isinstance(data, dict) and str(data.get("status")) in ACTIVE_STATUSES:
                    return data
        return None

    def _next_tag_locked(self) -> str:
        date_part = time.strftime("%m%d")
        prefix = f"T-{date_part}-"
        max_seq = 0
        for t in self._list_all_tasks_locked():
            tag = str(t.get("tag") or "")
            if tag.startswith(prefix):
                tail = tag[len(prefix):]
                if tail.isdigit():
                    max_seq = max(max_seq, int(tail))
        for rp in self.reports_dir.glob(f"R-{prefix}*.json"):
            m = re.match(rf"^R-{re.escape(prefix)}(\d+)-r\d+\.json$", rp.name)
            if m:
                max_seq = max(max_seq, int(m.group(1)))
        return f"{prefix}{max_seq + 1:02d}"

    def get_active_harness(self) -> dict[str, Any] | None:
        with self.lock:
            task = self._get_active_task_locked()
            if not task:
                return None
            return {
                "tag": str(task["tag"]),
                "round": int(task.get("round") or 1),
                "status": str(task["status"]),
                "title": str((task.get("spec") or {}).get("title") or ""),
            }

    def get_task(self, tag: str) -> dict[str, Any] | None:
        with self.lock:
            task, _ = self._find_task_locked(tag)
            return dict(task) if task else None

    # ------------------------------------------------------------------
    # Bridge Callbacks (Turn-1 delayed cid rebinding & Manual Nudge)
    # ------------------------------------------------------------------

    def on_web_cid_bound(self, tab_id: str, cid: str) -> None:
        """Update active/recent task `web_binding` when Turn-1 `/app` tab receives its real cid."""
        with self.lock:
            for task in self._list_all_tasks_locked():
                wb = task.get("web_binding")
                if not isinstance(wb, dict) or not wb.get("awaiting_cid"):
                    continue
                bound_tab = wb.get("tab_id")
                if bound_tab == tab_id or not bound_tab:
                    wb["conversation_id"] = cid
                    wb["tab_id"] = tab_id
                    wb["awaiting_cid"] = False
                    task["updated_at"] = time.time()
                    self._save_task_atomic_locked(task)
                    self._append_event_locked(
                        "web_cid_rebound",
                        str(task["tag"]),
                        int(task.get("round") or 1),
                        tab_id=tab_id,
                        conversation_id=cid,
                    )

    def handle_nudge_audit(self, payload: dict[str, Any]) -> dict[str, Any]:
        cid = clean_conversation_id(payload.get("conversation_id"))
        tab_id = str(payload.get("tab_id") or "").strip() or None
        req_tag = str(payload.get("tag") or "").strip()
        note = str(payload.get("note") or payload.get("message") or "").strip()

        with self.lock:
            task = None
            if req_tag:
                task, _ = self._find_task_locked(req_tag)
            if task is None:
                task = self._get_active_task_locked()
            if task is None:
                all_tasks = self._list_all_tasks_locked()
                task = all_tasks[0] if all_tasks else None

            if task is not None:
                tag = str(task["tag"])
                round_num = int(task.get("round") or 1)
                status = str(task.get("status") or "")
                title = str((task.get("spec") or {}).get("title") or "")
                wb = task.get("web_binding") or {}
                cid = cid or wb.get("conversation_id")
                tab_id = tab_id or wb.get("tab_id")
                prompt = (
                    f"[Harness 催审唤醒 | tag: {tag} | R{round_num} | 当前状态: {status}] "
                    f"工单《{title}》本地修改已就绪。请立即调用 `harness_audit(tag=\"{tag}\")` 核查增量 Diff，"
                    f"随后调用 `harness_resolve(tag=\"{tag}\", decision=...)` 收口。"
                )
            else:
                tag = ""
                round_num = 1
                status = "idle"
                prompt = "[Harness 催审唤醒] 请调用 `harness_audit()` 检查工作区最新变动并裁决收口。"

            if note:
                prompt += f"\n用户备注：{note}"

        wake = self.bridge.enqueue_wakeup(
            prompt,
            conversation_id=cid,
            tab_id=tab_id,
            harness_meta={
                "source": "nudge_audit",
                "tag": tag or None,
                "round": round_num,
                "status": status,
            },
            supersede_pending=True,
        )
        return {
            "ok": True,
            "queued": True,
            "task": wake,
            "active_harness": self.get_active_harness(),
        }

    # ------------------------------------------------------------------
    # MCP 8-Tool Surface
    # ------------------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        """Return strictly the 8 MCP tool definitions (4 orchestration + 4 readonly probes)."""
        ro_defs = list(self.readonly.tool_definitions())
        return list(ORCHESTRATION_TOOL_DEFS) + ro_defs

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute one of the 8 exposed MCP tools and return standard MCP content result."""
        args = dict(arguments or {})
        try:
            if name == "harness_bootstrap":
                res = self.harness_bootstrap(
                    force_refresh=bool(args.get("force_refresh", False)),
                    max_entries=int(args.get("max_entries", 60)),
                )
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_dispatch":
                res = self.harness_dispatch(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_audit":
                res = self.harness_audit(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_resolve":
                res = self.harness_resolve(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if self.readonly.has_tool(name):
                ro_res = self.readonly.call_tool(name, args)
                if isinstance(ro_res, dict) and isinstance(ro_res.get("content"), list):
                    return {
                        "content": ro_res["content"],
                        "isError": bool(ro_res.get("isError", False)),
                    }
                return self._mcp_json_result(
                    ro_res if isinstance(ro_res, dict) else {"result": ro_res},
                    is_error=bool(isinstance(ro_res, dict) and ro_res.get("ok") is False),
                )

            return self._mcp_json_result(
                {"ok": False, "error": "unknown_tool", "message": f"Tool not available: {name}"},
                is_error=True,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("tool %s raised error: %s", name, exc)
            return self._mcp_json_result(
                {"ok": False, "error": type(exc).__name__, "message": str(exc)},
                is_error=True,
            )

    @staticmethod
    def _mcp_json_result(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "isError": bool(is_error),
        }

    # ------------------------------------------------------------------
    # 4 Orchestration Tool Implementations
    # ------------------------------------------------------------------

    def harness_bootstrap(
        self,
        *,
        force_refresh: bool = False,
        max_entries: int = 60,
    ) -> dict[str, Any]:
        probe = self.drivers.probe_all(force_refresh=force_refresh)
        entries: list[str] = []
        ignore_set = set(DEFAULT_IGNORE_DIRS) | set(self.extra_ignore_dirs)
        if self.workspace.is_dir():
            for item in sorted(self.workspace.iterdir(), key=lambda p: p.name.lower()):
                if item.is_dir() and item.name in ignore_set:
                    continue
                entries.append(item.name + ("/" if item.is_dir() else ""))
                if len(entries) >= max(1, min(int(max_entries), 200)):
                    break

        with self.lock:
            active = self.get_active_harness()
            recent = [
                {
                    "tag": t.get("tag"),
                    "round": t.get("round"),
                    "status": t.get("status"),
                    "resolution": t.get("resolution"),
                    "title": (t.get("spec") or {}).get("title"),
                }
                for t in self._list_all_tasks_locked()[:5]
            ]

        bridge_snap = self.bridge.status_snapshot()
        return {
            "ok": True,
            "workspace": str(self.workspace),
            "workspace_overview": entries,
            "driver_probe": probe,
            "active_harness": active,
            "recent_tasks": recent,
            "bridge": {
                "connected_tabs": bridge_snap["connected_tabs"],
                "active_conversation_id": bridge_snap["active_conversation_id"],
                "active_tab_id": bridge_snap["active_tab_id"],
            },
            "architect_contract": ARCHITECT_CONTRACT_TEXT,
        }

    def _render_worker_prompt(
        self,
        task: dict[str, Any],
        prev_report: dict[str, Any] | None = None,
        prev_diff: dict[str, Any] | None = None,
    ) -> str:
        tag = str(task["tag"])
        round_num = int(task.get("round") or 1)
        spec = task.get("spec") or {}
        scope_list = spec.get("scope_files") or []
        constraints = spec.get("constraints") or []
        verify_cmd = str(spec.get("verify_cmd") or "").strip()

        lines = [
            f"# Harness Work Order: `{tag}` (Round {round_num})",
            "",
            f"- **Workspace**: `{self.workspace}`",
            f"- **Title**: {spec.get('title', '')}",
            f"- **Risk Level**: `{spec.get('risk_level', 'medium')}`",
            f"- **Max Rework Rounds**: `{task.get('max_rework_rounds', self.max_rework_rounds)}`",
            "",
            "## Objective",
            str(spec.get("objective") or "").strip(),
            "",
            "## Allowed Scope Files",
        ]
        if scope_list:
            lines.extend(f"- `{s}`" for s in scope_list)
        else:
            lines.append("- *(unrestricted within workspace, keep edits minimal and focused)*")

        if constraints:
            lines.append("")
            lines.append("## Hard Constraints")
            lines.extend(f"- {c}" for c in constraints)

        if verify_cmd:
            lines.extend([
                "",
                "## Verification Command (MUST PASS BEFORE REPORTING DONE)",
                f"```powershell\n{verify_cmd}\n```",
            ])

        rework_hist = task.get("rework_history") or []
        if round_num > 1 and rework_hist:
            latest_rw = rework_hist[-1]
            lines.extend([
                "",
                f"## Rework Feedback for Round {round_num}",
                str(latest_rw.get("feedback") or "").strip(),
            ])
            if prev_report and prev_report.get("digest"):
                lines.extend([
                    "",
                    f"### Previous Round (R{round_num - 1}) Worker Digest",
                    str(prev_report.get("digest")),
                ])
            if prev_diff and prev_diff.get("changed_files"):
                lines.extend([
                    "",
                    f"### Previous Round (R{round_num - 1}) Changed Files",
                    ", ".join(f"`{p}`" for p in prev_diff["changed_files"]),
                ])

        lines.extend([
            "",
            "## Anti-Recursion & Reporting Protocol",
            "- Environment guard: `PC_HARNESS_WORKER=1`. **NEVER** invoke `harness_dispatch` from inside a worker.",
            "- If blocked on a high-risk permission or ambiguous requirement, pause and ask via:",
            f"  `python worker_ctl.py ask --tag {tag} --prompt \"...\"`",
            "- Upon completion, emit a concise summary fenced in `===DIGEST=== ... ===END_DIGEST===` (<= 320 chars)",
            f"  or report explicitly via: `python worker_ctl.py report --tag {tag} --round {round_num} --status done --digest \"...\"`",
            "",
        ])
        return "\n".join(lines)

    def harness_dispatch(
        self,
        *,
        title: str,
        objective: str,
        scope_files: list[str] | None = None,
        constraints: list[str] | None = None,
        verify_cmd: str = "",
        risk_level: str = "medium",
        driver: str | None = None,
        tag: str | None = None,
        idempotency_key: str | None = None,
        conversation_id: str | None = None,
        tab_id: str | None = None,
        **_extra: Any,
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()
        clean_obj = str(objective or "").strip()
        if not clean_title or not clean_obj:
            return {"ok": False, "error": "invalid_arguments", "message": "title and objective are required"}

        clean_scope = [str(s).strip() for s in (scope_files or ()) if str(s).strip()]
        clean_constraints = [str(c).strip() for c in (constraints or ()) if str(c).strip()]
        clean_verify = str(verify_cmd or "").strip()
        clean_risk = str(risk_level or "medium").strip().lower()
        if clean_risk not in ("low", "medium", "high"):
            clean_risk = "medium"
        clean_idem = str(idempotency_key or "").strip() or None
        req_tag = str(tag or "").strip() or None
        if req_tag and not _TAG_SAFE_RE.match(req_tag):
            return {"ok": False, "error": "invalid_tag", "message": f"Invalid tag format: {req_tag!r}"}

        with self.lock:
            # 1. Explicit idempotency_key replay check (Ironclad Piece 2)
            if clean_idem:
                existing_ref = self._idempotency_records.get(f"dispatch:{clean_idem}")
                if existing_ref:
                    ex_task, _ = self._find_task_locked(existing_ref["tag"])
                    if ex_task is not None:
                        return {
                            "ok": True,
                            "idempotent_replay": True,
                            "tag": ex_task["tag"],
                            "round": ex_task["round"],
                            "status": ex_task["status"],
                            "driver": (ex_task.get("worker_binding") or {}).get("driver"),
                            "web_binding": ex_task.get("web_binding"),
                            "instruction": "幂等重放命中：该工单已在队列或执行中，未重复拉起子进程；请立即停笔等待唤醒。",
                        }

            # 2. Explicit tag replay check if already active
            if req_tag:
                ex_by_tag, _ = self._find_task_locked(req_tag)
                if ex_by_tag is not None:
                    if str(ex_by_tag.get("status")) in ACTIVE_STATUSES:
                        return {
                            "ok": True,
                            "idempotent_replay": True,
                            "tag": ex_by_tag["tag"],
                            "round": ex_by_tag["round"],
                            "status": ex_by_tag["status"],
                            "driver": (ex_by_tag.get("worker_binding") or {}).get("driver"),
                            "web_binding": ex_by_tag.get("web_binding"),
                            "instruction": "幂等重放命中：同名活跃工单正在运行，未重复拉起子进程；请立即停笔等待唤醒。",
                        }
                    return {
                        "ok": False,
                        "error": "tag_already_exists",
                        "tag": req_tag,
                        "status": ex_by_tag.get("status"),
                        "message": f"Tag {req_tag} already exists in state {ex_by_tag.get('status')}; omit tag or use harness_resolve.",
                    }

            # 3. Active task check: identical spec -> idempotent replay; different spec -> serial mutex block
            active_task = self._get_active_task_locked()
            if active_task is not None:
                act_spec = active_task.get("spec") or {}
                same_spec = (
                    act_spec.get("title") == clean_title
                    and act_spec.get("objective") == clean_obj
                    and list(act_spec.get("scope_files") or []) == clean_scope
                )
                if same_spec:
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": active_task["tag"],
                        "round": active_task["round"],
                        "status": active_task["status"],
                        "driver": (active_task.get("worker_binding") or {}).get("driver"),
                        "web_binding": active_task.get("web_binding"),
                        "instruction": "幂等重放命中：相同活跃工单已在执行中，未重复派发；请立即停笔等待唤醒。",
                    }
                return {
                    "ok": False,
                    "error": "active_task_mutex",
                    "active_tag": active_task["tag"],
                    "active_round": active_task.get("round", 1),
                    "active_status": active_task["status"],
                    "message": (
                        f"单任务串行互斥拦截：当前已有活跃工单 {active_task['tag']} "
                        f"(R{active_task.get('round', 1)}, status={active_task['status']}) 未收口，禁止并发派发第二个工单。"
                    ),
                }

            # 4. Determine driver (probe if not explicitly specified or set to 'auto')
            raw_drv = str(driver or "").strip()
            chosen_driver = None if raw_drv in ("", "auto") else raw_drv
            if not chosen_driver:
                probe = self.drivers.probe_all(force_refresh=False)
                chosen_driver = probe.get("recommended_driver") or "mailbox_wait"

            assigned_tag = req_tag or self._next_tag_locked()
            now = time.time()
            web_binding = self.bridge.capture_web_binding(conversation_id=conversation_id, tab_id=tab_id)

            # 5. Capture round-1 baseline fingerprint snapshot BEFORE dispatching
            snap_info = self._capture_baseline(
                self.workspace,
                assigned_tag,
                1,
                extra_ignore_dirs=self.extra_ignore_dirs,
                max_backup_bytes=self.max_backup_bytes,
            )

            task: dict[str, Any] = {
                "schema_version": "1.0",
                "tag": assigned_tag,
                "round": 1,
                "max_rework_rounds": self.max_rework_rounds,
                "status": "queued",
                "created_at": now,
                "updated_at": now,
                "round_started_at": now,
                "idempotency_key": clean_idem,
                "web_binding": web_binding,
                "worker_binding": {
                    "driver": chosen_driver,
                    "worker_session_id": None,
                    "pid": None,
                    "last_heartbeat": now,
                    "missed_checks": 0,
                },
                "spec": {
                    "title": clean_title,
                    "objective": clean_obj,
                    "scope_files": clean_scope,
                    "constraints": clean_constraints,
                    "verify_cmd": clean_verify,
                    "risk_level": clean_risk,
                },
                "baseline_snapshot": {
                    "round": 1,
                    "file_count": snap_info.get("file_count", 0),
                    "backed_up_count": snap_info.get("backed_up_count", 0),
                },
                "rework_history": [],
                "pending_interaction": None,
                "last_interaction_answer": None,
                "reported_wake_keys": [],
                "resolution": None,
            }

            prompt_md = self._render_worker_prompt(task)
            run_dir = self.runs_dir / assigned_tag
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "prompt_r1.md").write_text(prompt_md, encoding="utf-8")

            self._save_task_atomic_locked(task)
            self._append_event_locked("task_queued", assigned_tag, 1, driver=chosen_driver, web_binding=web_binding)

            drv_res = self.drivers.dispatch_task(task, prompt_md, driver_name=chosen_driver)
            if not drv_res.get("ok", False):
                task["status"] = "failed"
                task["updated_at"] = time.time()
                task["dispatch_error"] = drv_res.get("error") or "driver dispatch failed"
                self._save_task_atomic_locked(task)
                self._append_event_locked(
                    "dispatch_failed",
                    assigned_tag,
                    1,
                    driver=drv_res.get("driver") or chosen_driver,
                    error=task["dispatch_error"],
                )
                return {
                    "ok": False,
                    "error": "dispatch_failed",
                    "tag": assigned_tag,
                    "driver": drv_res.get("driver") or chosen_driver,
                    "message": str(task["dispatch_error"]),
                }

            eff_driver = str(drv_res.get("driver") or chosen_driver)
            task["worker_binding"]["driver"] = eff_driver
            task["worker_binding"]["pid"] = drv_res.get("pid")
            task["worker_binding"]["worker_session_id"] = drv_res.get("worker_session_id")
            task["worker_binding"]["last_heartbeat"] = time.time()

            # Push tracks immediately enter 02_running; mailbox_wait stays in 01_queued until wait_poll claims it
            if eff_driver != "mailbox_wait":
                task["status"] = "running"
                task["updated_at"] = time.time()
                self._save_task_atomic_locked(task)
                self._append_event_locked(
                    "task_running",
                    assigned_tag,
                    1,
                    driver=eff_driver,
                    pid=drv_res.get("pid"),
                    worker_session_id=drv_res.get("worker_session_id"),
                )
            else:
                self._save_task_atomic_locked(task)
                self._queue_cond.notify_all()

            if clean_idem:
                self._idempotency_records[f"dispatch:{clean_idem}"] = {"tag": assigned_tag, "round": 1}

            return {
                "ok": True,
                "idempotent_replay": False,
                "tag": assigned_tag,
                "round": 1,
                "status": task["status"],
                "driver": eff_driver,
                "web_binding": task["web_binding"],
                "snapshot": snap_info,
                "instruction": (
                    f"工单 {assigned_tag} (R1) 已成功派发至 `{eff_driver}` 轨道并拍摄基线快照。"
                    "【强制指令】请立即停止当前回合输出，等待本地从端完工后通过油猴桥自动唤醒下一回合！"
                ),
            }

    def harness_audit(
        self,
        *,
        tag: str | None = None,
        round: int | None = None,  # noqa: A002
        detail_files: list[str] | None = None,
        max_inline_chars: int | None = None,
        **_extra: Any,
    ) -> dict[str, Any]:
        with self.lock:
            task = None
            if tag:
                task, _ = self._find_task_locked(tag)
            else:
                task = self._get_active_task_locked()
                if task is None:
                    all_tasks = self._list_all_tasks_locked()
                    task = all_tasks[0] if all_tasks else None
            if task is None:
                return {"ok": False, "error": "task_not_found", "message": f"No task found for tag={tag!r}"}

            eff_tag = str(task["tag"])
            eff_round = int(round if round is not None else (task.get("round") or 1))
            scope_files = list((task.get("spec") or {}).get("scope_files") or [])
            report_path = self.reports_dir / f"R-{eff_tag}-r{eff_round}.json"
            report_data = read_json_safe(report_path)

        diff_res = self._compute_audit_diff(
            self.workspace,
            eff_tag,
            eff_round,
            scope_files=scope_files,
            detail_files=detail_files,
            max_inline_chars=int(max_inline_chars or self.audit_max_inline_chars),
            max_lines_per_file=self.audit_max_lines_per_file,
        )
        cumulative_summary: dict[str, Any] | None = None
        out_of_scope_union = list(diff_res.get("out_of_scope_files") or [])
        if eff_round > 1:
            base1_diff = self._compute_audit_diff(
                self.workspace,
                eff_tag,
                1,
                scope_files=scope_files,
                detail_files=detail_files,
                max_inline_chars=int(max_inline_chars or self.audit_max_inline_chars),
                max_lines_per_file=self.audit_max_lines_per_file,
            )
            if base1_diff.get("ok"):
                # True scope violation at R2+ is judged against the clean R1 pre-dispatch baseline
                # so cleaning up/reverting an R1 rogue file in R2 clears the violation instead of re-flagging it!
                out_of_scope_union = list(base1_diff.get("out_of_scope_files") or [])
                cumulative_summary = {
                    "baseline_round": 1,
                    "changed_files": base1_diff.get("changed_files", []),
                    "out_of_scope_files": base1_diff.get("out_of_scope_files", []),
                    "stats": base1_diff.get("stats", {}),
                    "diff_text": base1_diff.get("diff_text", ""),
                }
        max_rw = int(task.get("max_rework_rounds", self.max_rework_rounds))
        cur_round = int(task.get("round") or 1)
        return {
            "ok": True,
            "tag": eff_tag,
            "round": eff_round,
            "task_status": task.get("status"),
            "resolution": task.get("resolution"),
            "max_rework_rounds": max_rw,
            "reworks_used": max(0, cur_round - 1),
            "reworks_remaining": max(0, 1 + max_rw - cur_round),
            "spec": task.get("spec"),
            "worker_report": report_data,
            "pending_interaction": task.get("pending_interaction"),
            "objective_diff": diff_res,
            "cumulative_from_r1": cumulative_summary,
            "out_of_scope_files": out_of_scope_union,
            "scope_violation": bool(out_of_scope_union),
            "guidance": (
                "请结合 worker_report 与 objective_diff 客观核验改动；验收通过调 "
                f"`harness_resolve(tag='{eff_tag}', decision='approve')`，需返工调 "
                f"`harness_resolve(tag='{eff_tag}', decision='rework', feedback='...')`，"
                "放弃并回滚调 `decision='abort', rollback=true`。"
            ),
        }

    def harness_resolve(
        self,
        *,
        tag: str,
        decision: str,
        feedback: str = "",
        answer: str = "",
        rollback: bool = False,
        rollback_round: int | None = None,
        driver: str | None = None,
        idempotency_key: str | None = None,
        **_extra: Any,
    ) -> dict[str, Any]:
        clean_tag = str(tag or "").strip()
        dec = str(decision or "").strip().lower()
        clean_idem = str(idempotency_key or "").strip() or None
        if not clean_tag or dec not in ("approve", "rework", "abort", "answer"):
            return {
                "ok": False,
                "error": "invalid_arguments",
                "message": "tag and decision ('approve'|'rework'|'abort'|'answer') are required",
            }

        with self.lock:
            task, _ = self._find_task_locked(clean_tag)
            if task is None:
                return {"ok": False, "error": "task_not_found", "message": f"Unknown tag: {clean_tag}"}

            cur_round = int(task.get("round") or 1)
            cur_status = str(task.get("status") or "")
            now = time.time()

            # ---- 1. APPROVE ----
            if dec == "approve":
                if task.get("resolution") == "approved":
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": clean_tag,
                        "round": cur_round,
                        "status": "done",
                        "resolution": "approved",
                    }
                task["status"] = "done"
                task["resolution"] = "approved"
                task["resolved_at"] = now
                task["updated_at"] = now
                task["pending_interaction"] = None
                if feedback:
                    task["approval_note"] = str(feedback).strip()
                self._save_task_atomic_locked(task)
                self._append_event_locked("task_approved", clean_tag, cur_round, from_status=cur_status)
                return {
                    "ok": True,
                    "tag": clean_tag,
                    "round": cur_round,
                    "status": "done",
                    "resolution": "approved",
                }

            # ---- 2. ANSWER (Ironclad Piece 1: Interaction Gate) ----
            if dec == "answer":
                ans_text = str(answer or feedback or "").strip()
                if not ans_text:
                    return {"ok": False, "error": "missing_answer", "message": "answer is required when decision='answer'"}

                if clean_idem and self._idempotency_records.get(f"answer:{clean_idem}"):
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": clean_tag,
                        "round": cur_round,
                        "status": task["status"],
                    }

                last_ans = task.get("last_interaction_answer")
                if (
                    cur_status == "running"
                    and isinstance(last_ans, dict)
                    and int(last_ans.get("round") or 0) == cur_round
                    and str(last_ans.get("answer") or "") == ans_text
                ):
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": clean_tag,
                        "round": cur_round,
                        "status": "running",
                    }

                if cur_status != "awaiting_approval":
                    return {
                        "ok": False,
                        "error": "not_awaiting_approval",
                        "tag": clean_tag,
                        "status": cur_status,
                        "message": f"Task {clean_tag} is in status {cur_status!r}, not 'awaiting_approval'.",
                    }

                task["pending_interaction"] = None
                task["last_interaction_answer"] = {
                    "round": cur_round,
                    "answer": ans_text,
                    "answered_at": now,
                }
                task["status"] = "running"
                task["updated_at"] = now
                task["worker_binding"]["last_heartbeat"] = now
                task["worker_binding"]["missed_checks"] = 0
                self._answers[(clean_tag, cur_round)] = ans_text

                # Allow a future distinct awaiting_approval question in the same round if needed
                self._wake_dedupe_keys.discard((clean_tag, cur_round, "awaiting_approval"))
                task["reported_wake_keys"] = [
                    [k[0], k[1], k[2]] for k in sorted(self._wake_dedupe_keys) if k[0] == clean_tag
                ]

                ans_file = self.runs_dir / clean_tag / f"answer_r{cur_round}.json"
                atomic_write_json(ans_file, {
                    "tag": clean_tag,
                    "round": cur_round,
                    "status": "answered",
                    "answer": ans_text,
                    "answered_at": now,
                })
                self._save_task_atomic_locked(task)
                self._append_event_locked("interaction_answered", clean_tag, cur_round, answer=ans_text)

                drv_ans = self.drivers.answer_interaction(clean_tag, cur_round, ans_text)
                if clean_idem:
                    self._idempotency_records[f"answer:{clean_idem}"] = {"tag": clean_tag, "round": cur_round}

                return {
                    "ok": True,
                    "tag": clean_tag,
                    "round": cur_round,
                    "status": "running",
                    "driver_delivery": drv_ans,
                    "instruction": "已将拍板指令回传本地从端继续执行。请立即停止当前回合输出，等待完工唤醒。",
                }

            # ---- 3. ABORT ----
            if dec == "abort":
                if cur_status == "aborted" and not rollback:
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": clean_tag,
                        "round": cur_round,
                        "status": "aborted",
                        "resolution": "aborted",
                    }

                abort_detail = self.drivers.abort_task(task)
                ans_file = self.runs_dir / clean_tag / f"answer_r{cur_round}.json"
                if task.get("pending_interaction") is not None:
                    atomic_write_json(ans_file, {
                        "tag": clean_tag,
                        "round": cur_round,
                        "status": "cancelled",
                        "answer": None,
                        "cancelled_at": now,
                    })

                rb_detail = None
                if rollback:
                    rb_round = int(rollback_round) if rollback_round is not None else 1
                    rb_detail = self._rollback_to_baseline(self.workspace, clean_tag, rb_round)

                task["status"] = "aborted"
                task["resolution"] = "aborted"
                task["pending_interaction"] = None
                task["resolved_at"] = now
                task["updated_at"] = now
                if feedback:
                    task["abort_reason"] = str(feedback).strip()
                self._save_task_atomic_locked(task)
                self._append_event_locked(
                    "task_aborted",
                    clean_tag,
                    cur_round,
                    from_status=cur_status,
                    rollback=bool(rollback),
                )
                return {
                    "ok": True,
                    "tag": clean_tag,
                    "round": cur_round,
                    "status": "aborted",
                    "resolution": "aborted",
                    "abort_detail": abort_detail,
                    "rollback_detail": rb_detail,
                }

            # ---- 4. REWORK (Idempotency Lock + 3-Round Circuit Breaker) ----
            clean_fb = str(feedback or "").strip()
            if clean_idem:
                rw_ref = self._idempotency_records.get(f"rework:{clean_idem}")
                if rw_ref and rw_ref.get("tag") == clean_tag:
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": clean_tag,
                        "round": task["round"],
                        "status": task["status"],
                        "instruction": "幂等重放命中：该返工轮次已在执行中，未重复派发；请立即停笔等待唤醒。",
                    }

            # Duplicate rework replay while already active on reworked round
            rework_hist = list(task.get("rework_history") or [])
            if cur_status in ACTIVE_STATUSES:
                if cur_round > 1 and rework_hist and (not clean_fb or rework_hist[-1].get("feedback") == clean_fb):
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": clean_tag,
                        "round": cur_round,
                        "status": cur_status,
                        "instruction": "幂等重放命中：返工轮次已在运行中，未重复拉起子进程；请立即停笔等待唤醒。",
                    }
                return {
                    "ok": False,
                    "error": "task_still_active",
                    "tag": clean_tag,
                    "round": cur_round,
                    "status": cur_status,
                    "message": f"Task {clean_tag} R{cur_round} is still active ({cur_status}); wait or abort first.",
                }

            # Single-active-task mutex check against any OTHER active task
            other_active = self._get_active_task_locked()
            if other_active is not None and other_active.get("tag") != clean_tag:
                return {
                    "ok": False,
                    "error": "active_task_mutex",
                    "active_tag": other_active["tag"],
                    "message": f"Another task ({other_active['tag']}) is currently active.",
                }

            # 3-Round Rework Circuit Breaker: max_rework_rounds=3 -> max round=4; round >= 1 + max_rework_rounds blocks!
            max_rw = int(task.get("max_rework_rounds", self.max_rework_rounds))
            if cur_round >= 1 + max_rw:
                self._append_event_locked(
                    "rework_circuit_breaker",
                    clean_tag,
                    cur_round,
                    max_rework_rounds=max_rw,
                )
                return {
                    "ok": False,
                    "circuit_broken": True,
                    "error": "max_rework_rounds_exceeded",
                    "tag": clean_tag,
                    "round": cur_round,
                    "max_rework_rounds": max_rw,
                    "reworks_used": cur_round - 1,
                    "message": (
                        f"返工熔断触发：工单 {clean_tag} 已执行 {cur_round - 1} 次返工（当前 R{cur_round}，"
                        f"上限 {max_rw} 次），拒绝第 {cur_round} 次自动返工派发。"
                        "请调用 `harness_resolve(decision='abort'|'approve')` 收口并向人类升级汇报。"
                    ),
                }

            if not clean_fb:
                return {"ok": False, "error": "missing_feedback", "message": "feedback is required when decision='rework'"}

            prev_report = read_json_safe(self.reports_dir / f"R-{clean_tag}-r{cur_round}.json")
            prev_diff = self._compute_audit_diff(
                self.workspace,
                clean_tag,
                cur_round,
                scope_files=list((task.get("spec") or {}).get("scope_files") or []),
            )

            new_round = cur_round + 1
            snap_info = self._capture_baseline(
                self.workspace,
                clean_tag,
                new_round,
                extra_ignore_dirs=self.extra_ignore_dirs,
                max_backup_bytes=self.max_backup_bytes,
            )

            rework_hist.append({
                "from_round": cur_round,
                "to_round": new_round,
                "feedback": clean_fb,
                "requested_at": now,
            })
            raw_rw_drv = str(driver or "").strip()
            eff_rw_drv = None if raw_rw_drv in ("", "auto") else raw_rw_drv
            chosen_driver = str(eff_rw_drv or (task.get("worker_binding") or {}).get("driver") or "mailbox_wait")

            # Refresh web_binding if previously awaiting_cid and now bound
            wb = task.get("web_binding") or {}
            if wb.get("awaiting_cid"):
                task["web_binding"] = self.bridge.capture_web_binding(tab_id=wb.get("tab_id"))

            task["round"] = new_round
            task["status"] = "queued"
            task["resolution"] = None
            task["pending_interaction"] = None
            task["updated_at"] = now
            task["round_started_at"] = now
            task["rework_history"] = rework_hist
            task["worker_binding"]["driver"] = chosen_driver
            task["worker_binding"]["last_heartbeat"] = now
            task["worker_binding"]["missed_checks"] = 0

            prompt_md = self._render_worker_prompt(task, prev_report=prev_report, prev_diff=prev_diff)
            run_dir = self.runs_dir / clean_tag
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / f"prompt_r{new_round}.md").write_text(prompt_md, encoding="utf-8")

            self._save_task_atomic_locked(task)
            self._append_event_locked("task_rework_queued", clean_tag, new_round, feedback=clean_fb, driver=chosen_driver)

            drv_res = self.drivers.dispatch_task(task, prompt_md, driver_name=chosen_driver)
            if not drv_res.get("ok", False):
                task["status"] = "failed"
                task["updated_at"] = time.time()
                task["dispatch_error"] = drv_res.get("error") or "rework dispatch failed"
                self._save_task_atomic_locked(task)
                return {
                    "ok": False,
                    "error": "dispatch_failed",
                    "tag": clean_tag,
                    "round": new_round,
                    "message": str(task["dispatch_error"]),
                }

            eff_driver = str(drv_res.get("driver") or chosen_driver)
            task["worker_binding"]["driver"] = eff_driver
            if drv_res.get("pid") is not None:
                task["worker_binding"]["pid"] = drv_res.get("pid")
            if drv_res.get("worker_session_id"):
                task["worker_binding"]["worker_session_id"] = drv_res.get("worker_session_id")
            task["worker_binding"]["last_heartbeat"] = time.time()

            if eff_driver != "mailbox_wait":
                task["status"] = "running"
                task["updated_at"] = time.time()
                self._save_task_atomic_locked(task)
                self._append_event_locked("task_rework_running", clean_tag, new_round, driver=eff_driver)
            else:
                self._save_task_atomic_locked(task)
                self._queue_cond.notify_all()

            if clean_idem:
                self._idempotency_records[f"rework:{clean_idem}"] = {"tag": clean_tag, "round": new_round}

            return {
                "ok": True,
                "idempotent_replay": False,
                "tag": clean_tag,
                "round": new_round,
                "max_rework_rounds": max_rw,
                "reworks_used": new_round - 1,
                "status": task["status"],
                "driver": eff_driver,
                "snapshot": snap_info,
                "instruction": (
                    f"工单 {clean_tag} 已打回进入 R{new_round}（第 {new_round - 1}/{max_rw} 次返工）。"
                    "【强制指令】请立即停止当前回合输出，等待本地从端自动唤醒！"
                ),
            }

    # ------------------------------------------------------------------
    # Worker Report Ingestion, Deduplication & Driver Event Callback
    # ------------------------------------------------------------------

    def on_driver_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Callback invoked by `DriverRegistry` on turn end, permission request, or process exit."""
        return self.ingest_worker_report(event)

    def ingest_worker_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Archive worker report/question, migrate task state, and enqueue deduplicated web wakeup."""
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        tag = str(payload.get("tag") or "").strip()
        if not tag:
            raise ValueError("tag is required")

        raw_status = str(payload.get("status") or "done").strip().lower()
        if raw_status not in ("done", "failed", "awaiting_approval", "exited_without_report"):
            raise ValueError(f"unsupported worker report status: {raw_status!r}")

        woke_web = False
        wakeup_task_id: str | None = None
        wake_prompt = ""
        wake_meta: dict[str, Any] = {}
        target_cid: str | None = None
        target_tab: str | None = None

        with self.lock:
            task, _ = self._find_task_locked(tag)
            if task is None:
                raise KeyError(f"unknown tag: {tag}")

            cur_round = int(task.get("round") or 1)
            rep_round = int(payload["round"]) if payload.get("round") is not None else cur_round

            # Stale round guard: ignore late reports from superseded older rounds
            if rep_round < cur_round:
                return {
                    "ok": True,
                    "tag": tag,
                    "round": rep_round,
                    "deduped": True,
                    "task_status": str(task["status"]),
                    "woke_web": False,
                }

            exact_key = (tag, rep_round, raw_status)
            term_key = (tag, rep_round, "__terminal__")

            # Deduplication rule (Ironclad Piece 2):
            # 1) Same (tag, round, status) is ALWAYS deduped (e.g. CLI report + exit hook both reporting "done").
            # 2) Once a terminal status ("done"/"failed"/"exited_without_report") landed for (tag, round),
            #    any later terminal report (e.g. exit hook firing "exited_without_report" after CLI reported "done")
            #    is ALSO deduped and never overwrites the completed report!
            # 3) Non-terminal "awaiting_approval" followed by "answer" and later "done"/"failed" has distinct
            #    status keys, so BOTH wake Web normally!
            if exact_key in self._wake_dedupe_keys or (
                raw_status in TERMINAL_ROUND_STATUSES and term_key in self._wake_dedupe_keys
            ):
                return {
                    "ok": True,
                    "tag": tag,
                    "round": rep_round,
                    "deduped": True,
                    "task_status": str(task["status"]),
                    "woke_web": False,
                }

            self._wake_dedupe_keys.add(exact_key)
            if raw_status in TERMINAL_ROUND_STATUSES:
                self._wake_dedupe_keys.add(term_key)

            task["reported_wake_keys"] = [
                [k[0], k[1], k[2]] for k in sorted(self._wake_dedupe_keys) if k[0] == tag
            ]

            now = time.time()
            drv_name = str(payload.get("driver") or (task.get("worker_binding") or {}).get("driver") or "unknown")
            sess_id = payload.get("worker_session_id") or (task.get("worker_binding") or {}).get("worker_session_id")
            if sess_id:
                task["worker_binding"]["worker_session_id"] = str(sess_id)
            task["worker_binding"]["driver"] = drv_name
            task["worker_binding"]["last_heartbeat"] = now
            task["worker_binding"]["missed_checks"] = 0

            raw_digest = str(payload.get("digest") or "").strip()
            digest = extract_digest(raw_digest, max_chars=600) if raw_digest else ""
            verify_exit_code = payload.get("verify_exit_code")
            if verify_exit_code is not None:
                verify_exit_code = int(verify_exit_code)
            verify_summary = str(payload.get("verify_summary") or "").strip()
            raw_log_path = payload.get("raw_log_path") or f".harness/runs/{tag}/raw_r{rep_round}.log"

            question_obj: dict[str, Any] | None = None
            if raw_status == "awaiting_approval":
                q_in = payload.get("question")
                if isinstance(q_in, dict):
                    q_prompt = str(q_in.get("prompt") or digest or "").strip()
                    q_opts = [str(o) for o in (q_in.get("options") or ())]
                else:
                    q_prompt = str(payload.get("prompt") or digest or "").strip()
                    q_opts = [str(o) for o in (payload.get("options") or ())]
                question_obj = {"prompt": q_prompt, "options": q_opts}
                if not digest:
                    digest = q_prompt[:320]
                task["pending_interaction"] = {
                    "round": rep_round,
                    "prompt": q_prompt,
                    "options": q_opts,
                    "asked_at": now,
                }
                task["status"] = "awaiting_approval"
            else:
                task["pending_interaction"] = None
                task["status"] = raw_status

            task["updated_at"] = now

            # Archive report to `.harness/reports/R-<tag>-r<round>.json` (never overwrite previous rounds)
            report_doc = {
                "schema_version": "1.0",
                "tag": tag,
                "round": rep_round,
                "driver": drv_name,
                "worker_session_id": sess_id,
                "status": raw_status,
                "digest": digest,
                "verify_exit_code": verify_exit_code,
                "verify_summary": verify_summary,
                "question": question_obj,
                "raw_log_path": str(raw_log_path) if raw_log_path else None,
                "finished_at": now,
            }
            report_file = self.reports_dir / f"R-{tag}-r{rep_round}.json"
            if raw_status != "awaiting_approval" or not report_file.is_file():
                atomic_write_json(report_file, report_doc)

            self._save_task_atomic_locked(task)
            self._append_event_locked(
                f"worker_{raw_status}",
                tag,
                rep_round,
                driver=drv_name,
                verify_exit_code=verify_exit_code,
            )

            wb = task.get("web_binding") or {}
            target_cid = wb.get("conversation_id")
            target_tab = wb.get("tab_id")
            title = str((task.get("spec") or {}).get("title") or "")

            if raw_status == "awaiting_approval" and question_obj:
                opts_txt = (
                    " | 可选项: " + ", ".join(question_obj["options"])
                    if question_obj.get("options")
                    else ""
                )
                wake_prompt = (
                    f"[tag: {tag} | R{rep_round} | awaiting_approval] "
                    f"从端执行《{title}》中途请求审批/澄清：{question_obj['prompt']}{opts_txt}\n"
                    f"请裁决后调用 `harness_resolve(tag=\"{tag}\", decision=\"answer\", answer=\"...\")` 回传指令。"
                )
            else:
                ver_txt = f" | verify_exit={verify_exit_code}" if verify_exit_code is not None else ""
                summary_txt = digest or "(无摘要，请通过 harness_audit 查看客观 Diff)"
                wake_prompt = (
                    f"[tag: {tag} | R{rep_round} | {raw_status}{ver_txt}] {summary_txt}\n"
                    f"请立即调用 `harness_audit(tag=\"{tag}\")` 核查客观增量 Diff，随后调用 `harness_resolve` 收口。"
                )

            wake_meta = {
                "tag": tag,
                "round": rep_round,
                "status": raw_status,
                "title": title,
                "verify_exit_code": verify_exit_code,
            }
            final_task_status = str(task["status"])

        wake_task = self.bridge.enqueue_wakeup(
            wake_prompt,
            conversation_id=target_cid,
            tab_id=target_tab,
            harness_meta=wake_meta,
            supersede_pending=False,
        )
        woke_web = True
        wakeup_task_id = wake_task.get("task_id")

        return {
            "ok": True,
            "tag": tag,
            "round": rep_round,
            "deduped": False,
            "task_status": final_task_status,
            "woke_web": woke_web,
            "wakeup_task_id": wakeup_task_id,
        }

    # ------------------------------------------------------------------
    # Ironclad Piece 4: Debounced Heartbeat Reconciliation
    # ------------------------------------------------------------------

    def reconcile_heartbeats(self, now: float | None = None) -> dict[str, Any]:
        """Check active running tasks; mark failed ONLY after 2 consecutive timeout misses."""
        ts = float(now if now is not None else time.time())
        checked: list[str] = []
        warned: list[str] = []
        failed_tags: list[str] = []
        pending_failures: list[dict[str, Any]] = []

        with self.lock:
            for task in self._list_all_tasks_locked():
                if task.get("status") != "running":
                    continue
                tag = str(task["tag"])
                round_num = int(task.get("round") or 1)
                checked.append(tag)

                wb = task.setdefault("worker_binding", {})
                last_hb = float(wb.get("last_heartbeat") or task.get("updated_at") or ts)
                round_started = float(task.get("round_started_at") or task.get("created_at") or ts)

                # Multi-source activity check: raw log byte growth resets idle timer!
                raw_log = self.runs_dir / tag / f"raw_r{round_num}.log"
                if raw_log.is_file():
                    try:
                        st = raw_log.stat()
                        prev_sz = self._log_sizes.get((tag, round_num))
                        self._log_sizes[(tag, round_num)] = st.st_size
                        if prev_sz is not None and st.st_size > prev_sz:
                            last_hb = ts
                            wb["last_heartbeat"] = ts
                            wb["missed_checks"] = 0
                    except OSError:
                        pass

                idle_exceeded = (ts - last_hb) > self.idle_timeout_sec
                wall_exceeded = (ts - round_started) > self.wall_timeout_sec
                if not idle_exceeded and not wall_exceeded:
                    if wb.get("missed_checks", 0) != 0:
                        wb["missed_checks"] = 0
                        self._save_task_atomic_locked(task)
                    continue

                misses = int(wb.get("missed_checks") or 0) + 1
                wb["missed_checks"] = misses
                task["updated_at"] = ts

                if misses < self.missed_heartbeat_limit:
                    self._save_task_atomic_locked(task)
                    self._append_event_locked(
                        "heartbeat_missed_once",
                        tag,
                        round_num,
                        missed_checks=misses,
                        idle_exceeded=idle_exceeded,
                        wall_exceeded=wall_exceeded,
                    )
                    warned.append(tag)
                else:
                    self.drivers.abort_task(task)
                    reason = "wall_timeout" if wall_exceeded else "idle_heartbeat_timeout"
                    pending_failures.append({
                        "tag": tag,
                        "round": round_num,
                        "driver": wb.get("driver") or "unknown",
                        "worker_session_id": wb.get("worker_session_id"),
                        "status": "failed",
                        "digest": (
                            f"心跳对账连续 {misses} 次超时缺失（{reason}），已自动清理进程并标记失败，请调用 harness_audit 检查已落盘改动。"
                        ),
                    })
                    failed_tags.append(tag)

        for fail_evt in pending_failures:
            self.ingest_worker_report(fail_evt)

        return {
            "ok": True,
            "checked": checked,
            "warned": warned,
            "failed": failed_tags,
        }

    # ------------------------------------------------------------------
    # `/worker/*` Endpoint Handlers (INTERFACES.md lines 201-208)
    # ------------------------------------------------------------------

    def _touch_waiter_locked(self, worker_id: str, session_id: str = "") -> dict[str, Any]:
        waiters_path = self.runtime_dir / "waiters.json"
        data = read_json_safe(waiters_path, {})
        if not isinstance(data, dict):
            data = {}
        waiters = data.get("waiters")
        if not isinstance(waiters, dict):
            waiters = {}
        now = time.time()
        wid = str(worker_id or session_id or "default_worker").strip() or "default_worker"
        waiters[wid] = {
            "worker_id": wid,
            "session_id": str(session_id or wid),
            "last_heartbeat": now,
            "updated_at": now,
            "heartbeat_at": now,
            "last_seen": now,
            "ts": now,
        }
        # Prune ancient waiters (> 300s) to keep file tidy
        for k in [k for k, v in waiters.items() if isinstance(v, dict) and (now - float(v.get("last_heartbeat") or 0)) > 300.0]:
            waiters.pop(k, None)
        doc = {
            "updated_at": now,
            "last_heartbeat": now,
            "waiters": waiters,
        }
        atomic_write_json(waiters_path, doc)
        return doc

    def worker_status(self) -> dict[str, Any]:
        with self.lock:
            active = self._get_active_task_locked()
            waiters_doc = read_json_safe(self.runtime_dir / "waiters.json", {}) or {}
            waiters = waiters_doc.get("waiters") if isinstance(waiters_doc, dict) else {}
            now = time.time()
            live_waiters = [
                v for v in (waiters or {}).values()
                if isinstance(v, dict) and (now - float(v.get("last_heartbeat") or 0)) <= 30.0
            ]
            return {
                "ok": True,
                "workspace": str(self.workspace),
                "active_task": active,
                "live_waiters": len(live_waiters),
                "waiters": live_waiters,
            }

    def worker_wait_poll(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        worker_id = str(payload.get("worker_id") or "worker").strip() or "worker"
        session_id = str(payload.get("session_id") or worker_id).strip() or worker_id
        poll_only = bool(payload.get("poll_only", True))
        wait_timeout = 0.0 if poll_only else min(max(0.1, float(payload.get("timeout_sec", 8.0))), 25.0)
        deadline = time.time() + wait_timeout

        with self._queue_cond:
            self._touch_waiter_locked(worker_id, session_id)
            while True:
                queued_task = self._claim_queued_task_locked(worker_id, session_id)
                if queued_task is not None:
                    task_obj, prompt_md = queued_task
                    return {
                        "ok": True,
                        "claimed": True,
                        "task": task_obj,
                        "prompt_markdown": prompt_md,
                    }
                remaining = deadline - time.time()
                if poll_only or remaining <= 0 or self._closed:
                    return {
                        "ok": True,
                        "claimed": False,
                        "task": None,
                        "prompt_markdown": None,
                    }
                self._queue_cond.wait(timeout=min(remaining, 2.0))
                self._touch_waiter_locked(worker_id, session_id)

    def _claim_queued_task_locked(
        self,
        worker_id: str,
        session_id: str,
    ) -> tuple[dict[str, Any], str] | None:
        q_dir = self.tasks_root / "01_queued"
        if not q_dir.is_dir():
            return None
        for fp in sorted(q_dir.glob("*.json")):
            task = read_json_safe(fp)
            if not isinstance(task, dict) or task.get("status") != "queued":
                continue
            tag = str(task["tag"])
            round_num = int(task.get("round") or 1)
            now = time.time()
            task["status"] = "running"
            task["updated_at"] = now
            task["round_started_at"] = now
            wb = task.setdefault("worker_binding", {})
            wb["driver"] = "mailbox_wait"
            wb["worker_session_id"] = session_id or worker_id
            wb["last_heartbeat"] = now
            wb["missed_checks"] = 0
            self._save_task_atomic_locked(task)
            self._append_event_locked(
                "task_claimed_by_waiter",
                tag,
                round_num,
                worker_id=worker_id,
                worker_session_id=session_id,
            )
            prompt_file = self.runs_dir / tag / f"prompt_r{round_num}.md"
            if prompt_file.is_file():
                prompt_md = prompt_file.read_text(encoding="utf-8")
            else:
                prompt_md = self._render_worker_prompt(task)
                prompt_file.parent.mkdir(parents=True, exist_ok=True)
                prompt_file.write_text(prompt_md, encoding="utf-8")
            return dict(task), prompt_md
        return None

    def worker_heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        tag = str(payload.get("tag") or "").strip()
        sess_id = str(payload.get("worker_session_id") or payload.get("worker_id") or "").strip()

        with self.lock:
            if sess_id:
                self._touch_waiter_locked(sess_id, sess_id)
            if not tag:
                active = self._get_active_task_locked()
                return {"ok": True, "status": str(active["status"]) if active else "idle"}

            task, _ = self._find_task_locked(tag)
            if task is None:
                raise KeyError(f"unknown tag: {tag}")
            now = time.time()
            wb = task.setdefault("worker_binding", {})
            wb["last_heartbeat"] = now
            wb["missed_checks"] = 0
            if sess_id:
                wb["worker_session_id"] = sess_id
            task["updated_at"] = now
            self._save_task_atomic_locked(task)
            return {"ok": True, "status": str(task["status"])}

    def worker_ask(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        tag = str(payload.get("tag") or "").strip()
        prompt = str(payload.get("prompt") or "").strip()
        options = [str(o) for o in (payload.get("options") or ())]
        if not tag or not prompt:
            raise ValueError("tag and prompt are required")

        res = self.ingest_worker_report({
            "tag": tag,
            "round": payload.get("round"),
            "driver": payload.get("driver") or "worker_ctl",
            "worker_session_id": payload.get("worker_session_id"),
            "status": "awaiting_approval",
            "digest": prompt,
            "question": {"prompt": prompt, "options": options},
        })
        return {
            "ok": True,
            "tag": tag,
            "round": res["round"],
            "status": "awaiting_approval",
            "deduped": res["deduped"],
            "woke_web": res["woke_web"],
        }

    def worker_get_answer(self, tag: str, round_num: int | None = None) -> dict[str, Any]:
        clean_tag = str(tag or "").strip()
        if not clean_tag:
            raise ValueError("tag is required")
        with self.lock:
            task, _ = self._find_task_locked(clean_tag)
            if task is None:
                raise KeyError(f"unknown tag: {clean_tag}")
            r = int(round_num if round_num is not None else (task.get("round") or 1))
            status = str(task["status"])

            mem_ans = self._answers.get((clean_tag, r))
            if mem_ans is not None:
                return {"ok": True, "answered": True, "answer": mem_ans, "status": status}

            ans_doc = read_json_safe(self.runs_dir / clean_tag / f"answer_r{r}.json")
            if isinstance(ans_doc, dict) and ans_doc.get("answer") is not None:
                ans_str = str(ans_doc["answer"])
                self._answers[(clean_tag, r)] = ans_str
                return {"ok": True, "answered": True, "answer": ans_str, "status": status}

            last_ans = task.get("last_interaction_answer")
            if isinstance(last_ans, dict) and int(last_ans.get("round") or 0) == r and last_ans.get("answer") is not None:
                return {"ok": True, "answered": True, "answer": str(last_ans["answer"]), "status": status}

            return {"ok": True, "answered": False, "answer": None, "status": status}

    def worker_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        res = self.ingest_worker_report(payload)
        if hasattr(self.drivers, "notify_external_report"):
            try:
                self.drivers.notify_external_report(res["tag"], res["round"])
            except Exception:  # noqa: BLE001
                pass
        return {
            "ok": True,
            "tag": res["tag"],
            "round": res["round"],
            "deduped": res["deduped"],
            "task_status": res["task_status"],
            "woke_web": res["woke_web"],
        }

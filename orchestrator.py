"""Master-Worker State Machine & 9-Tool MCP Orchestrator for pc-harness-mcp v2.0.

Owns:
- SQLite WAL `TaskStore` as single source of truth (`.harness/harness.db`) + legacy dir migration
  and `.harness/runtime/events.jsonl` audit trail;
- Strict 9-tool Architect MCP surface (`harness_bootstrap`, `harness_dispatch`,
  `harness_dispatch_batch`, `harness_audit`, `harness_resolve` + 4 read-only probes
  `list_dir`, `find_files`, `grep_search`, `read_file`);
- Multi-dispatch parallelism with Disjoint-Scope Lock (`check_scope_conflicts`) & `depends_on` DAG;
- Batch Barrier coalesced wakeup (holding browser wakeups until all tasks in `batch_id` settle,
  while bypassing immediately for `awaiting_approval`);
- Sibling-scope aware `harness_audit` & safe `rollback_to_baseline(..., exclude_scopes=...)`;
- Ironclad Pieces 1-4 (Interaction Gate, Idempotency & Wakeup Dedup, 3-round rework circuit breaker,
  debounced heartbeat reconciliation).
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bridge_lite import BridgeLiteManager, clean_conversation_id

LOG = logging.getLogger("pc-harness-mcp.orchestrator")

# ---------------------------------------------------------------------------
# Cross-module imports with pure-stdlib fallbacks
# ---------------------------------------------------------------------------

try:
    from store import (  # type: ignore[import-not-found]
        ACTIVE_STATUSES as STORE_ACTIVE_STATUSES,
        FINAL_CLOSED_STATUSES,
        TERMINAL_WORK_STATUSES,
        TaskStore,
    )
except ImportError:
    STORE_ACTIVE_STATUSES = ("waiting_deps", "queued", "running", "awaiting_approval")
    TERMINAL_WORK_STATUSES = ("done", "failed", "skipped_dep_failed")
    FINAL_CLOSED_STATUSES = ("approved", "aborted")
    TaskStore = None  # type: ignore[assignment,misc]

try:
    from attribution import sanitize_sensitive_values  # type: ignore[import-not-found]
except ImportError:
    def sanitize_sensitive_values(
        obj: Any,
        extra_secrets: list[str] | tuple[str, ...] | set[str] = (),
    ) -> Any:
        return obj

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
        check_scope_conflicts,
        compute_audit_diff,
        rollback_to_baseline,
    )
except ImportError:
    DEFAULT_IGNORE_DIRS = set(_FALLBACK_IGNORE_DIRS)

    def check_scope_conflicts(
        scope_a: list[str] | None,
        scope_b: list[str] | None,
    ) -> list[str]:
        a = [str(x).strip().replace("\\", "/").strip("/") for x in (scope_a or ()) if str(x).strip()]
        b = [str(x).strip().replace("\\", "/").strip("/") for x in (scope_b or ()) if str(x).strip()]
        if not a or not b:
            return ["unrestricted empty scope conflicts"]
        conflicts: list[str] = []
        for pa in a:
            for pb in b:
                if pa in ("*", "**") or pb in ("*", "**") or pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                    conflicts.append(f"{pa!r} <-> {pb!r}")
        return conflicts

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
        *,
        sibling_scopes: list[str] | None = None,
        extra_ignore_dirs: list[str] | set[str] | tuple[str, ...] | None = None,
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
                "sibling_scoped_files": [],
                "diff_text": "(snapshot manifest not found)",
                "truncated": False,
                "stats": {"added": 0, "modified": 0, "deleted": 0},
            }
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
        ignores = set(_FALLBACK_IGNORE_DIRS) | set(manifest.get("extra_ignore_dirs") or ()) | set(extra_ignore_dirs or ())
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
        norm_scope = [s.replace("\\", "/").strip("/") for s in (scope_files or ()) if str(s).strip()]
        norm_sib = [s.replace("\\", "/").strip("/") for s in (sibling_scopes or ()) if str(s).strip()]

        def _matches(p: str, pats: list[str]) -> bool:
            return any(p == sc or p.startswith(sc + "/") or fnmatch.fnmatch(p, sc) for sc in pats)

        sibling_scoped: list[str] = []
        if norm_scope and norm_sib:
            sib_set = {p for p in (set(added) | set(modified) | set(deleted)) if not _matches(p, norm_scope) and _matches(p, norm_sib)}
            sibling_scoped = sorted(sib_set)
            added = [p for p in added if p not in sib_set]
            modified = [p for p in modified if p not in sib_set]
            deleted = [p for p in deleted if p not in sib_set]

        changed = sorted(set(added) | set(modified) | set(deleted))
        out_of_scope = [p for p in changed if norm_scope and not _matches(p, norm_scope)]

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
            "sibling_scoped_files": sibling_scoped,
            "diff_text": diff_text,
            "truncated": truncated,
            "stats": {"added": len(added), "modified": len(modified), "deleted": len(deleted)},
        }

    def rollback_to_baseline(
        workspace: Path,
        tag: str,
        round_num: int = 1,
        *,
        exclude_scopes: list[str] | None = None,
        extra_ignore_dirs: list[str] | set[str] | tuple[str, ...] | None = None,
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
                "skipped_sibling_files": [],
            }
        diff = compute_audit_diff(ws, tag, round_num, extra_ignore_dirs=extra_ignore_dirs)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
        norm_excl = [s.replace("\\", "/").strip("/") for s in (exclude_scopes or ()) if str(s).strip()]

        def _is_excl(p: str) -> bool:
            return any(p == sc or p.startswith(sc + "/") or fnmatch.fnmatch(p, sc) for sc in norm_excl)

        removed: list[str] = []
        restored: list[str] = []
        skipped: list[str] = []
        skipped_sib: list[str] = []

        for p in diff["added_files"]:
            if _is_excl(p):
                skipped_sib.append(p)
                continue
            fp = ws / p
            try:
                if fp.is_file():
                    fp.unlink()
                    removed.append(p)
            except OSError:
                skipped.append(p)

        for p in sorted(set(diff["modified_files"]) | set(diff["deleted_files"])):
            if _is_excl(p):
                skipped_sib.append(p)
                continue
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
            "skipped_sibling_files": skipped_sib,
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

        def _confine(self, raw_path: str | None, ws_root: Path | None = None) -> Path:
            base = ws_root or self.workspace
            rel = str(raw_path or ".").strip() or "."
            cand = (base / rel).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
            ws_norm = os.path.normcase(str(base))
            cand_norm = os.path.normcase(str(cand))
            if cand_norm != ws_norm and not cand_norm.startswith(ws_norm + os.sep):
                raise ValueError(f"path escapes workspace boundary: {raw_path}")
            return cand

        def call_tool(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            workspace_override: Path | None = None,
        ) -> dict[str, Any]:
            args = arguments or {}
            old_ws = self.workspace
            if workspace_override is not None:
                self.workspace = Path(workspace_override).resolve()
            try:
                return self._call_tool_inner(name, args)
            finally:
                self.workspace = old_ws

        def _call_tool_inner(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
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
            on_driver_log: Callable[[str, int, str, str], None] | None = None,
        ) -> None:
            self.workspace = Path(workspace).resolve()
            self.config = dict(config or {})
            self.server_base_url = server_base_url
            self.local_token = local_token
            self.on_driver_event = on_driver_event
            self.on_driver_log = on_driver_log

        def set_workspace(self, workspace: Path) -> None:
            self.workspace = Path(workspace).resolve()

        def set_event_callback(self, cb: Callable[[dict[str, Any]], None]) -> None:
            self.on_driver_event = cb

        def set_log_callback(self, cb: Callable[[str, int, str, str], None] | None) -> None:
            self.on_driver_log = cb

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
    "waiting_deps": "01_queued",
    "queued": "01_queued",
    "running": "02_running",
    "awaiting_approval": "03_awaiting_approval",
    "done": "04_done",
    "approved": "04_done",
    "failed": "05_failed",
    "aborted": "05_failed",
    "exited_without_report": "05_failed",
    "skipped_dep_failed": "05_failed",
}

ACTIVE_STATUSES: frozenset[str] = frozenset({"waiting_deps", "queued", "running", "awaiting_approval"})
TERMINAL_ROUND_STATUSES: frozenset[str] = frozenset(
    {"done", "failed", "exited_without_report", "aborted", "skipped_dep_failed"}
)
DEFAULT_CONCURRENCY_BY_DRIVER: dict[str, int] = {
    "acp_stdio": 3,
    "spawn_cli": 3,
    "host_bridge": 1,
    "mailbox_wait": 1,
}

_TAG_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")

ARCHITECT_CONTRACT_TEXT = (
    "【pc-harness-mcp 主控 Architect 铁律契约 v2.0】\n"
    "1. 职责硬隔离：你担任 Web 主控架构师（Architect），只允许使用 4 个只读探针（`list_dir`、`find_files`、"
    "`grep_search`、`read_file`）摸底代码，严禁在对话正文手写长篇补丁代替本地施工。\n"
    "2. 派单即停笔：支持通过 `harness_dispatch`（互不重叠 `scope_files` 可并行）或 `harness_dispatch_batch`（DAG 批次派发）"
    "分配任务；调用 `harness_dispatch` / `harness_dispatch_batch` / `harness_resolve(decision='rework'|'answer')` 后，"
    "必须立即结束当前回合输出，静候本地 Worker 经油猴桥自动唤醒下一回合（同批次全员收口后 Batch Barrier 自动合并唤醒一次）。\n"
    "3. 客观 Diff 验收：收到从端唤醒后，必须先调 `harness_audit(tag=... | batch_id=...)` 核查服务端快照增量 Diff、"
    "同级隔离（`sibling_scoped_files`）与越界告警，再调 `harness_resolve(decision='approve'|'rework'|'abort')` 收口"
    "（单工单最多允许返工 3 轮，第 4 次自动熔断）。\n"
    "4. 按需深探与 L0 保护：默认 `harness_bootstrap` 执行 0-Token 静态探针与 Roster 汇编；仅在需要测活或排查模型错误时传 "
    "`deep_probe=True`。若 `effective_tier == 'L0'` 且用户尚未启动本地从端，请先引导用户在本地工作区启动从端或显式投递 `mailbox_wait`。"
)

ORCHESTRATION_TOOL_DEFS: list[dict[str, Any]] = [
    {
        "name": "harness_bootstrap",
        "description": (
            "主从编排会话冷启动：执行 0-Token 四轨驱动静态探针与多 Worker 能力表（worker_roster），"
            "返回工作区顶层概览、当前活跃工单列表与《主控 Architect 行为契约》；可选按需执行 deep_probe 连通性测活。"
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
                "deep_probe": {
                    "type": "boolean",
                    "description": "是否按需执行真实连通性与只读模型探针（默认 false，耗时且消耗少量 token）。",
                },
                "deep_probe_driver": {
                    "type": "string",
                    "enum": ["host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait"],
                    "description": "可选：指定 deep_probe 目标驱动轨道。",
                },
            },
        },
    },
    {
        "name": "harness_dispatch",
        "description": (
            "创建并派发本地施工工单：支持基于 scope_files 互不重叠锁或 depends_on 依赖链的多工单安全并行、"
            "拍摄派单前基线快照、并投递至指定驱动或 worker_id。调用成功后必须立即停止本回合输出，等待油猴桥唤醒。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "工单简短标题。"},
                "objective": {"type": "string", "description": "明确具体的施工目标、接口要求与完成定义。"},
                "scope_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "允许修改的工作区相对路径或通配符列表（用于并发不重叠锁与越界修改审计）。",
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
                "worker_id": {
                    "type": "string",
                    "description": "可选：指定目标 Worker ID（来自 worker_roster）。",
                },
                "batch_id": {
                    "type": "string",
                    "description": "可选：归属并行批次 ID（启用 Batch Barrier 合并唤醒）。",
                },
                "depends_on": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：前置依赖工单 tag 列表；依赖全部 done/approved 后才自动拍基线并启动。",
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
        "name": "harness_dispatch_batch",
        "description": (
            "批量原子派发并行/DAG 有向无环图工单组：共享同一 batch_id，支持组内按 tag/id/title 声明 depends_on 依赖、"
            "全组 scope_files 冲突原子预检、入库调度并按并发槽位启动；同批全员收口后自动合并唤醒一次。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "description": "工单定义列表。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "可选：组内引用别名，供其他任务 depends_on 引用。"},
                            "tag": {"type": "string", "description": "可选：自定义工单号。"},
                            "title": {"type": "string"},
                            "objective": {"type": "string"},
                            "scope_files": {"type": "array", "items": {"type": "string"}},
                            "constraints": {"type": "array", "items": {"type": "string"}},
                            "verify_cmd": {"type": "string"},
                            "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
                            "driver": {
                                "type": "string",
                                "enum": ["auto", "host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait"],
                            },
                            "worker_id": {"type": "string"},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["title", "objective"],
                    },
                },
                "batch_id": {"type": "string", "description": "可选：自定义批次 ID，留空自动签发 B-MMDD-NN。"},
                "conversation_id": {"type": "string", "description": "可选：显式指定绑定的 Gemini 会话 ID。"},
                "tab_id": {"type": "string", "description": "可选：显式指定绑定的浏览器 tab_id。"},
                "idempotency_key": {"type": "string", "description": "可选：防断线重放幂等键。"},
            },
            "required": ["tasks"],
        },
    },
    {
        "name": "harness_audit",
        "description": (
            "主客观分离验收工单：读取从端按轮次归档汇报与增量日志，并基于派单前快照计算确定性增量 Unified Diff；"
            "自动豁免并发同级工单的 sibling_scoped_files，精准识别真正越界文件，支持按 batch_id 整批审计。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "目标工单号（留空且未传 batch_id 时默认审计最近活跃工单）。"},
                "batch_id": {"type": "string", "description": "可选：按批次 ID 汇总审计整批工单。"},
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
                "after_log_id": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "增量日志游标（仅返回 id > after_log_id 的 worker 流式日志，默认 0）。",
                },
            },
        },
    },
    {
        "name": "harness_resolve",
        "description": (
            "工单统一裁决收口：支持单工单 approve/rework/abort/answer，或传入 batch_id 整批 approve/abort；"
            "abort(rollback=True) 自动传入 exclude_scopes 保护并发同级工单文件不被误删/覆盖。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "目标工单号（单工单裁决必填；整批 approve/abort 可改传 batch_id）。"},
                "batch_id": {"type": "string", "description": "可选：对整批工单统一执行 approve 或 abort。"},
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
            "required": ["decision"],
        },
    },
]


class HarnessOrchestrator:
    """Thread-safe master-worker state machine and 9-tool MCP dispatcher."""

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
        self.local_token = str(local_token or "")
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
        self._stop_event = threading.Event()
        self._ensure_harness_dirs()

        if TaskStore is None:
            raise RuntimeError("store.TaskStore is required for pc-harness-mcp v2.0")
        self.store = TaskStore(self.harness_dir / "harness.db")
        self.store.import_legacy_dir_tasks(self.tasks_dir)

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

        # DriverRegistry wiring
        merged_drv_cfg = {**(self.cfg.get("drivers") or {}), **self.cfg}
        if driver_registry is not None:
            self.drivers = driver_registry
        else:
            drv_kwargs: dict[str, Any] = {
                "workspace": self.workspace,
                "config": merged_drv_cfg,
                "server_base_url": server_base_url,
                "local_token": self.local_token,
                "on_driver_event": self.on_driver_event,
            }
            try:
                sig = inspect.signature(DriverRegistry.__init__)
                if "on_driver_log" in sig.parameters:
                    drv_kwargs["on_driver_log"] = self._on_driver_log
            except (TypeError, ValueError):
                pass
            self.drivers = DriverRegistry(**drv_kwargs)

        if hasattr(self.drivers, "set_event_callback"):
            try:
                self.drivers.set_event_callback(self.on_driver_event)
            except Exception:  # noqa: BLE001
                pass
        log_setter = getattr(self.drivers, "set_log_callback", None)
        if callable(log_setter):
            try:
                log_setter(self._on_driver_log)
            except Exception:  # noqa: BLE001
                pass

        # In-memory idempotency & deduplication registries (hydrated from SQLite TaskStore)
        self._idempotency_records: dict[str, dict[str, Any]] = {}
        self._wake_dedupe_keys: set[tuple[str, int, str]] = set()
        self._answers: dict[tuple[str, int], str] = {}
        self._log_sizes: dict[tuple[str, int], int] = {}
        self._hydrate_existing_state(reconcile_orphans=True)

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
    def tasks_dir(self) -> Path:
        return self.tasks_root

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
            if hasattr(self, "store") and self.store is not None:
                self.store.close()
            self.workspace = Path(workspace).resolve()
            self._ensure_harness_dirs()
            self.store = TaskStore(self.harness_dir / "harness.db")
            self.store.import_legacy_dir_tasks(self.tasks_dir)
            if hasattr(self.readonly, "set_workspace"):
                self.readonly.set_workspace(self.workspace)
            if hasattr(self.drivers, "set_workspace"):
                self.drivers.set_workspace(self.workspace)
            self._hydrate_existing_state()

    def close(self) -> None:
        """Stop background monitor thread and close SQLite TaskStore cleanly (idempotent)."""
        self._closed = True
        self._stop_event.set()
        with self._queue_cond:
            self._queue_cond.notify_all()
        mon = getattr(self, "_monitor_thread", None)
        if mon is not None and mon.is_alive() and threading.current_thread() is not mon:
            mon.join(timeout=2.0)
        wait_idle_fn = getattr(getattr(self, "drivers", None), "wait_idle", None)
        if callable(wait_idle_fn):
            try:
                wait_idle_fn(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        store = getattr(self, "store", None)
        if store is not None:
            store.close()

    def _monitor_loop(self) -> None:
        while not self._closed:
            self._stop_event.wait(min(self.heartbeat_interval_sec, 5.0))
            if self._closed:
                break
            try:
                self.reconcile_heartbeats()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("heartbeat reconcile error: %s", exc)

    def _on_driver_log(self, tag: str, round_num: int, stream: str, line: str) -> None:
        if self._closed:
            return
        try:
            self.store.append_log(tag, line, round_num=round_num, stream=stream)
        except Exception:  # noqa: BLE001
            pass

    def _sanitize(self, payload: Any) -> Any:
        secrets = [self.local_token] if self.local_token else ()
        return sanitize_sensitive_values(payload, extra_secrets=secrets)

    def _hydrate_existing_state(self, *, reconcile_orphans: bool = False) -> None:
        with self.lock:
            self._idempotency_records.clear()
            self._wake_dedupe_keys.clear()
            self._answers.clear()
            now = time.time()
            for task in self.store.list_tasks(limit=1000):
                tag = str(task.get("tag") or "")
                if reconcile_orphans and str(task.get("status") or "") == "running" and tag:
                    cur_round = int(task.get("round") or 1)
                    wb = task.setdefault("worker_binding", {})
                    wb["reconciled_on_startup"] = True
                    wb["reconciled_at"] = now
                    task["status"] = "failed"
                    task["updated_at"] = now
                    task["latest_report"] = {
                        "round": cur_round,
                        "status": "failed",
                        "driver": wb.get("driver") or task.get("driver") or "unknown",
                        "digest": (
                            "服务端重启对账（server_restarted_reconcile）：检测到上次运行残留的 running 工单已失去进程管控，"
                            "已立即转为 failed 并释放并发槽位；请调用 harness_audit 检查已落盘改动后决定 rework 或 abort。"
                        ),
                        "reported_at": now,
                    }
                    self._save_task_locked(task)
                    self._append_event_locked(
                        "startup_reconcile_orphan",
                        tag,
                        cur_round,
                        previous_status="running",
                        driver=wb.get("driver") or task.get("driver") or "unknown",
                    )
                idem = str(task.get("idempotency_key") or "").strip()
                if idem and tag:
                    self._idempotency_records[f"dispatch:{idem}"] = {"tag": tag, "round": int(task.get("round") or 1)}
                batch_idem = str(task.get("batch_idempotency_key") or "").strip()
                batch_id = str(task.get("batch_id") or "").strip()
                if batch_idem and batch_id:
                    self._idempotency_records[f"batch:{batch_idem}"] = {"batch_id": batch_id}
                for item in task.get("reported_wake_keys") or ():
                    if isinstance(item, list) and len(item) == 3:
                        self._wake_dedupe_keys.add((str(item[0]), int(item[1]), str(item[2])))
                last_ans = task.get("last_interaction_answer")
                if isinstance(last_ans, dict) and last_ans.get("answer") is not None:
                    self._answers[(tag, int(last_ans.get("round") or 1))] = str(last_ans["answer"])

    def _validate_scope_files_boundary(self, scope_files: list[str]) -> str | None:
        """Hard-block workspace-escaping paths and sensitive internal directories (.git / .harness)."""
        forbidden_roots = frozenset({".git", ".harness"})
        ws_norm = os.path.normcase(str(self.workspace.resolve(strict=False)))
        for raw in scope_files:
            entry = str(raw or "").strip()
            if not entry:
                continue
            posix = entry.replace("\\", "/")
            if posix.startswith("/") or re.match(r"^[a-zA-Z]:", posix):
                return f"scope_files 禁止使用绝对路径：{entry!r}"
            parts = [p for p in posix.split("/") if p and p != "."]
            if not parts:
                continue
            if any(p == ".." for p in parts):
                return f"scope_files 禁止包含越界路径段 '..'：{entry!r}"
            if parts[0].lower() in forbidden_roots:
                return f"scope_files 禁止指向受保护目录 {parts[0]!r}：{entry!r}"
            if not any(ch in posix for ch in "*?["):
                resolved = os.path.normcase(str((self.workspace / posix).resolve(strict=False)))
                try:
                    if os.path.commonpath([resolved, ws_norm]) != ws_norm:
                        return f"scope_files 路径逃逸出当前工作区：{entry!r}"
                except ValueError:
                    return f"scope_files 路径逃逸出当前工作区：{entry!r}"
        return None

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

    def _mirror_legacy_task_file_locked(self, task: dict[str, Any]) -> None:
        """Keep `.harness/tasks/<stage>/<tag>.json` mirrored for legacy inspection/e2e compatibility."""
        tag = str(task["tag"])
        status = str(task["status"])
        folder = STATE_DIRS.get(status, "05_failed")
        target_dir = self.tasks_root / folder
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{tag}.json"
        tmp_path = self.runtime_dir / f".task_{tag}_{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp_path.write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, target_path)
        except OSError:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return

        for other_folder in set(STATE_DIRS.values()):
            if other_folder == folder:
                continue
            stale = self.tasks_root / other_folder / f"{tag}.json"
            if stale.is_file():
                try:
                    stale.unlink()
                except OSError:
                    pass

    def _save_task_locked(self, task: dict[str, Any]) -> None:
        """Persist task to SQLite `TaskStore` (single source of truth) and mirror legacy dir."""
        self.store.upsert_task(task)
        self._mirror_legacy_task_file_locked(task)

    # Alias for internal callers
    _save_task_atomic_locked = _save_task_locked

    def _find_task_locked(self, tag: str) -> tuple[dict[str, Any] | None, Path | None]:
        clean_tag = str(tag or "").strip()
        if not clean_tag:
            return None, None
        task = self.store.get_task(clean_tag)
        if task is None:
            return None, None
        folder = STATE_DIRS.get(str(task.get("status") or ""), "05_failed")
        return task, self.tasks_root / folder / f"{clean_tag}.json"

    def _list_all_tasks_locked(self) -> list[dict[str, Any]]:
        tasks = self.store.list_tasks(limit=1000)
        return sorted(tasks, key=lambda x: float(x.get("updated_at") or 0), reverse=True)

    def _get_active_task_locked(self) -> dict[str, Any] | None:
        active = self.store.list_tasks(statuses=STORE_ACTIVE_STATUSES, limit=50)
        if not active:
            return None
        priority = {"awaiting_approval": 0, "running": 1, "queued": 2, "waiting_deps": 3}
        active.sort(key=lambda t: (priority.get(str(t.get("status")), 9), -float(t.get("updated_at") or 0)))
        return active[0]

    def _next_tag_locked(self) -> str:
        date_part = time.strftime("%m%d")
        prefix = f"T-{date_part}-"
        max_seq = 0
        for t in self.store.list_tasks(limit=1000):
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

    def _next_batch_id_locked(self) -> str:
        date_part = time.strftime("%m%d")
        prefix = f"B-{date_part}-"
        max_seq = 0
        for t in self.store.list_tasks(limit=1000):
            bid = str(t.get("batch_id") or "")
            if bid.startswith(prefix):
                tail = bid[len(prefix):]
                if tail.isdigit():
                    max_seq = max(max_seq, int(tail))
        return f"{prefix}{max_seq + 1:02d}"

    def _build_active_harness_summary_locked(self) -> dict[str, Any] | None:
        active_tasks = self.store.list_tasks(statuses=STORE_ACTIVE_STATUSES, limit=200)
        if not active_tasks:
            return None

        priority = {"awaiting_approval": 0, "running": 1, "queued": 2, "waiting_deps": 3}
        sorted_active = sorted(
            active_tasks,
            key=lambda t: (priority.get(str(t.get("status")), 9), -float(t.get("updated_at") or 0)),
        )
        primary = sorted_active[0]
        awaiting_task = next((t for t in sorted_active if t.get("status") == "awaiting_approval"), None)

        batch_id = primary.get("batch_id")
        total_in_batch = 0
        completed_in_batch = 0
        if batch_id:
            batch_tasks = self.store.list_tasks(batch_id=batch_id, limit=200)
            total_in_batch = len(batch_tasks)
            completed_in_batch = sum(
                1 for t in batch_tasks
                if str(t.get("status")) not in ("waiting_deps", "queued", "running", "awaiting_approval")
            )

        return {
            "tag": str(primary["tag"]),
            "round": int(primary.get("round") or 1),
            "status": str(primary["status"]),
            "title": str((primary.get("spec") or {}).get("title") or ""),
            "batch_id": batch_id,
            "active_count": len(active_tasks),
            "total_in_batch": total_in_batch,
            "completed_in_batch": completed_in_batch,
            "awaiting_approval_tag": str(awaiting_task["tag"]) if awaiting_task else None,
            "active_tags": [str(t["tag"]) for t in sorted_active],
        }

    def get_active_harness(self) -> dict[str, Any] | None:
        with self.lock:
            return self._build_active_harness_summary_locked()

    def get_task(self, tag: str) -> dict[str, Any] | None:
        with self.lock:
            task, _ = self._find_task_locked(tag)
            return dict(task) if task else None

    # ------------------------------------------------------------------
    # Dependency Graph & Scope Isolation Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_task_closed(task: dict[str, Any]) -> bool:
        status = str(task.get("status") or "")
        resolution = str(task.get("resolution") or "")
        return status in ("approved", "aborted", "skipped_dep_failed") or resolution in ("approved", "aborted")

    @staticmethod
    def _is_dep_failed(task: dict[str, Any]) -> bool:
        status = str(task.get("status") or "")
        resolution = str(task.get("resolution") or "")
        return status in ("failed", "aborted", "exited_without_report", "skipped_dep_failed") or resolution == "aborted"

    @classmethod
    def _is_dep_satisfied(cls, task: dict[str, Any]) -> bool:
        if cls._is_dep_failed(task):
            return False
        status = str(task.get("status") or "")
        return status in ("done", "approved")

    @staticmethod
    def _collect_ancestors(
        direct_deps: list[str],
        task_map: dict[str, dict[str, Any]],
    ) -> set[str]:
        ancestors: set[str] = set()
        queue: deque[str] = deque(direct_deps)
        while queue:
            dep = queue.popleft()
            if not dep or dep in ancestors:
                continue
            ancestors.add(dep)
            dt = task_map.get(dep)
            if dt is not None:
                for parent_dep in dt.get("depends_on") or ():
                    if parent_dep not in ancestors:
                        queue.append(str(parent_dep))
        return ancestors

    @classmethod
    def _are_ordered_by_deps(
        cls,
        tag_a: str,
        deps_a: list[str],
        tag_b: str,
        deps_b: list[str],
        task_map: dict[str, dict[str, Any]],
    ) -> bool:
        anc_a = cls._collect_ancestors(deps_a, task_map)
        if tag_b in anc_a:
            return True
        anc_b = cls._collect_ancestors(deps_b, task_map)
        return tag_a in anc_b

    @staticmethod
    def _validate_dag_no_cycle(
        candidate_deps: dict[str, list[str]],
        existing_map: dict[str, dict[str, Any]],
    ) -> str | None:
        """Validate all dependencies exist, no self-deps, and no cycles. Returns error message or None."""
        all_known = set(existing_map.keys()) | set(candidate_deps.keys())
        for tag, deps in candidate_deps.items():
            for dep in deps:
                if dep == tag:
                    return f"Task {tag} cannot depend on itself."
                if dep not in all_known:
                    return f"Task {tag} depends on unknown tag {dep!r}."

        # Cycle check via DFS across combined dependency graph
        visiting: set[str] = set()
        visited: set[str] = set()

        def _deps_of(t: str) -> list[str]:
            if t in candidate_deps:
                return candidate_deps[t]
            ex = existing_map.get(t)
            return [str(d) for d in (ex.get("depends_on") or ())] if ex else []

        def _dfs(node: str) -> str | None:
            if node in visited:
                return None
            if node in visiting:
                return f"Dependency cycle detected involving {node!r}."
            visiting.add(node)
            for dep in _deps_of(node):
                err = _dfs(dep)
                if err:
                    return err
            visiting.remove(node)
            visited.add(node)
            return None

        for tag in candidate_deps:
            err = _dfs(tag)
            if err:
                return err
        return None

    def _get_worker_roster_safe(self, probe_result: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        probe = probe_result if isinstance(probe_result, dict) else self.drivers.probe_all(force_refresh=False)
        roster_fn = getattr(self.drivers, "get_worker_roster", None)
        if callable(roster_fn):
            try:
                res = roster_fn(probe)
                if isinstance(res, list):
                    return res
            except Exception as exc:  # noqa: BLE001
                LOG.warning("get_worker_roster failed, using fallback: %s", exc)

        tracks = probe.get("tracks") if isinstance(probe.get("tracks"), dict) else {}
        roster: list[dict[str, Any]] = []
        for drv in ("host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait"):
            info = tracks.get(drv) if isinstance(tracks.get(drv), dict) else {}
            detail = info.get("detail") if isinstance(info.get("detail"), dict) else {}
            conc = DEFAULT_CONCURRENCY_BY_DRIVER.get(drv, 1)
            if drv == "mailbox_wait":
                try:
                    live_w = int(detail.get("live_waiters") or detail.get("active_waiters") or 0)
                except (TypeError, ValueError):
                    live_w = 0
                conc = max(1, live_w)
            roster.append({
                "worker_id": drv,
                "name": drv,
                "driver": drv,
                "tier": str(info.get("tier") or "L1"),
                "ready": bool(info.get("ready", False)),
                "available": bool(info.get("available", False)),
                "concurrency": conc,
                "capabilities": ["code", "test"],
                "model_id": "",
                "reason": str(info.get("reason") or ""),
            })
        return roster

    def _get_worker_concurrency_locked(self, worker_id: str, driver: str) -> int:
        # If injected test driver registry doesn't implement get_worker_roster, default to 4
        # so parallel dispatch unit tests run immediately without artificial bottlenecks.
        if not callable(getattr(self.drivers, "get_worker_roster", None)):
            return 4

        roster = self._get_worker_roster_safe()
        for entry in roster:
            if entry.get("worker_id") == worker_id:
                try:
                    return max(1, int(entry.get("concurrency") or 1))
                except (TypeError, ValueError):
                    break
        for entry in roster:
            if entry.get("driver") == driver:
                try:
                    return max(1, int(entry.get("concurrency") or 1))
                except (TypeError, ValueError):
                    break
        return DEFAULT_CONCURRENCY_BY_DRIVER.get(driver, 1)

    def _collect_sibling_scopes_locked(self, task: dict[str, Any]) -> list[str]:
        target_tag = str(task.get("tag") or "")
        batch_id = task.get("batch_id")
        all_tasks = self.store.list_tasks(limit=500)
        seen: set[str] = set()
        out: list[str] = []

        for other in all_tasks:
            other_tag = str(other.get("tag") or "")
            if not other_tag or other_tag == target_tag:
                continue
            other_status = str(other.get("status") or "")
            if other_status in ("waiting_deps", "skipped_dep_failed"):
                continue
            same_batch = bool(batch_id and other.get("batch_id") == batch_id)
            concurrent_unclosed = not self._is_task_closed(other)
            if not same_batch and not concurrent_unclosed:
                continue
            for sc in (other.get("spec") or {}).get("scope_files") or ():
                sc_str = str(sc).strip()
                if sc_str and sc_str not in seen:
                    seen.add(sc_str)
                    out.append(sc_str)
        return out

    def _call_compute_audit_diff(
        self,
        tag: str,
        round_num: int,
        *,
        scope_files: list[str] | None = None,
        detail_files: list[str] | None = None,
        max_inline_chars: int = 12_000,
        max_lines_per_file: int = 120,
        sibling_scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "scope_files": scope_files,
            "detail_files": detail_files,
            "max_inline_chars": max_inline_chars,
            "max_lines_per_file": max_lines_per_file,
        }
        params: dict[str, inspect.Parameter] = {}
        has_varkw = False
        try:
            sig = inspect.signature(self._compute_audit_diff)
            params = dict(sig.parameters)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            pass
        if sibling_scopes and (has_varkw or "sibling_scopes" in params):
            kwargs["sibling_scopes"] = sibling_scopes
        if self.extra_ignore_dirs and (has_varkw or "extra_ignore_dirs" in params):
            kwargs["extra_ignore_dirs"] = self.extra_ignore_dirs
        res = self._compute_audit_diff(self.workspace, tag, round_num, **kwargs)
        if isinstance(res, dict) and "sibling_scoped_files" not in res:
            res = dict(res)
            res["sibling_scoped_files"] = []
        return res

    def _call_rollback_to_baseline(
        self,
        tag: str,
        round_num: int,
        *,
        exclude_scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        params: dict[str, inspect.Parameter] = {}
        has_varkw = False
        try:
            sig = inspect.signature(self._rollback_to_baseline)
            params = dict(sig.parameters)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            pass
        if exclude_scopes and (has_varkw or "exclude_scopes" in params):
            kwargs["exclude_scopes"] = exclude_scopes
        if self.extra_ignore_dirs and (has_varkw or "extra_ignore_dirs" in params):
            kwargs["extra_ignore_dirs"] = self.extra_ignore_dirs
        return self._rollback_to_baseline(self.workspace, tag, round_num, **kwargs)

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
                    self._save_task_locked(task)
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
                batch_id = task.get("batch_id")
                wb = task.get("web_binding") or {}
                cid = cid or wb.get("conversation_id")
                tab_id = tab_id or wb.get("tab_id")
                if batch_id:
                    prompt = (
                        f"[Harness 催审唤醒 | batch: {batch_id} | tag: {tag} | R{round_num} | 当前状态: {status}] "
                        f"本地修改已就绪。请调用 `harness_audit(batch_id=\"{batch_id}\")` 核查增量 Diff 并裁决收口。"
                    )
                else:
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
    # MCP 9-Tool Surface
    # ------------------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        """Return strictly the 9 MCP tool definitions (5 orchestration + 4 readonly probes)."""
        ro_defs = list(self.readonly.tool_definitions())
        return list(ORCHESTRATION_TOOL_DEFS) + ro_defs

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        workspace_override: Path | None = None,
    ) -> dict[str, Any]:
        """Execute one of the 9 exposed MCP tools and return standard MCP content result."""
        args = dict(arguments or {})
        try:
            if name == "harness_bootstrap":
                res = self.harness_bootstrap(
                    force_refresh=bool(args.get("force_refresh", False)),
                    max_entries=int(args.get("max_entries", 60)),
                    deep_probe=bool(args.get("deep_probe", False)),
                    deep_probe_driver=args.get("deep_probe_driver"),
                )
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_dispatch":
                res = self.harness_dispatch(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_dispatch_batch":
                res = self.harness_dispatch_batch(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_audit":
                res = self.harness_audit(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if name == "harness_resolve":
                res = self.harness_resolve(**args)
                return self._mcp_json_result(res, is_error=not res.get("ok", True))

            if self.readonly.has_tool(name):
                if workspace_override is not None:
                    try:
                        ro_res = self.readonly.call_tool(name, args, workspace_override=workspace_override)
                    except TypeError:
                        ro_res = self.readonly.call_tool(name, args)
                else:
                    ro_res = self.readonly.call_tool(name, args)
                if isinstance(ro_res, dict) and isinstance(ro_res.get("content"), list):
                    return self._sanitize({
                        "content": ro_res["content"],
                        "isError": bool(ro_res.get("isError", False)),
                    })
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

    def _mcp_json_result(self, payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
        cleaned = self._sanitize(payload)
        return {
            "content": [{"type": "text", "text": json.dumps(cleaned, ensure_ascii=False, indent=2)}],
            "isError": bool(is_error),
        }

    # ------------------------------------------------------------------
    # 5 Orchestration Tool Implementations
    # ------------------------------------------------------------------

    def harness_bootstrap(
        self,
        *,
        force_refresh: bool = False,
        max_entries: int = 60,
        deep_probe: bool = False,
        deep_probe_driver: str | None = None,
    ) -> dict[str, Any]:
        probe = self.drivers.probe_all(force_refresh=force_refresh)
        roster = self._get_worker_roster_safe(probe)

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
            active = self._build_active_harness_summary_locked()
            active_rows = self.store.list_tasks(statuses=STORE_ACTIVE_STATUSES, limit=100)
            active_tasks = [
                {
                    "tag": t.get("tag"),
                    "batch_id": t.get("batch_id"),
                    "worker_id": t.get("worker_id") or (t.get("worker_binding") or {}).get("worker_id"),
                    "driver": t.get("driver") or (t.get("worker_binding") or {}).get("driver"),
                    "status": t.get("status"),
                    "round": t.get("round"),
                    "depends_on": list(t.get("depends_on") or []),
                    "scope_files": list((t.get("spec") or {}).get("scope_files") or []),
                    "title": (t.get("spec") or {}).get("title"),
                }
                for t in active_rows
            ]
            recent = [
                {
                    "tag": t.get("tag"),
                    "batch_id": t.get("batch_id"),
                    "round": t.get("round"),
                    "status": t.get("status"),
                    "resolution": t.get("resolution"),
                    "title": (t.get("spec") or {}).get("title"),
                }
                for t in self._list_all_tasks_locked()[:8]
            ]

        bridge_snap = self.bridge.status_snapshot()
        out: dict[str, Any] = {
            "ok": True,
            "workspace": str(self.workspace),
            "workspace_overview": entries,
            "driver_probe": probe,
            "worker_roster": roster,
            "active_harness": active,
            "active_tasks": active_tasks,
            "recent_tasks": recent,
            "bridge": {
                "connected_tabs": bridge_snap["connected_tabs"],
                "active_conversation_id": bridge_snap["active_conversation_id"],
                "active_tab_id": bridge_snap["active_tab_id"],
            },
            "architect_contract": ARCHITECT_CONTRACT_TEXT,
        }
        if deep_probe:
            dp_fn = getattr(self.drivers, "deep_probe", None)
            if callable(dp_fn):
                out["deep_probe_result"] = dp_fn(driver_name=deep_probe_driver)
            else:
                out["deep_probe_result"] = {
                    "ok": False,
                    "driver": deep_probe_driver or probe.get("recommended_driver") or "none",
                    "kind": "unreachable",
                    "reason": "driver_registry does not implement deep_probe",
                    "model_id": "",
                    "latency_ms": 0,
                    "detail": "",
                }
        return self._sanitize(out)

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

        rule_files: list[str] = []
        try:
            from workspace_rules import discover_rule_file_relpaths
            rule_files = discover_rule_file_relpaths(self.workspace)
        except Exception:  # noqa: BLE001
            for pat in ("AGENTS.md", "GEMINI.md", "CLAUDE.md", ".gemini/AGENTS.md", ".gemini/GEMINI.md"):
                if (self.workspace / pat).is_file():
                    rule_files.append(pat)

        lines = [
            f"# Harness Work Order: `{tag}` (Round {round_num})",
            "",
        ]
        if rule_files:
            lines.append(f"> 工作区权威规则文件：{', '.join(rule_files)}（动手前请优先遵守）")
            lines.append("")
        lines.extend([
            f"- **Workspace**: `{self.workspace}`",
            f"- **Title**: {spec.get('title', '')}",
            f"- **Risk Level**: `{spec.get('risk_level', 'medium')}`",
            f"- **Max Rework Rounds**: `{task.get('max_rework_rounds', self.max_rework_rounds)}`",
        ])
        if task.get("batch_id"):
            lines.append(f"- **Batch ID**: `{task['batch_id']}`")
        if task.get("depends_on"):
            lines.append(f"- **Dependencies (Completed)**: {', '.join(f'`{d}`' for d in task['depends_on'])}")
        lines.extend([
            "",
            "## Objective",
            str(spec.get("objective") or "").strip(),
            "",
            "## Allowed Scope Files",
        ])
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

    def _resolve_driver_and_worker(
        self,
        *,
        driver: str | None,
        worker_id: str | None,
        probe: dict[str, Any] | None = None,
        roster: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        raw_drv = str(driver or "").strip()
        clean_wid = str(worker_id or "").strip() or None
        chosen_driver = None if raw_drv in ("", "auto") else raw_drv

        if clean_wid and not chosen_driver:
            r_list = roster if roster is not None else self._get_worker_roster_safe(probe)
            for entry in r_list:
                if entry.get("worker_id") == clean_wid and entry.get("driver"):
                    chosen_driver = str(entry["driver"])
                    break
            if not chosen_driver and clean_wid in DEFAULT_CONCURRENCY_BY_DRIVER:
                chosen_driver = clean_wid

        if not chosen_driver:
            p = probe if isinstance(probe, dict) else self.drivers.probe_all(force_refresh=False)
            chosen_driver = p.get("recommended_driver") or "mailbox_wait"

        eff_worker_id = clean_wid or chosen_driver
        return chosen_driver, eff_worker_id

    def _launch_task_round_locked(self, task: dict[str, Any]) -> bool:
        """Capture baseline snapshot right before dispatch and launch the task's current round."""
        tag = str(task["tag"])
        round_num = int(task.get("round") or 1)
        chosen_driver = str(task.get("driver") or (task.get("worker_binding") or {}).get("driver") or "mailbox_wait")
        now = time.time()

        task.pop("queued_for_slot", None)
        snap_info = self._capture_baseline(
            self.workspace,
            tag,
            round_num,
            extra_ignore_dirs=self.extra_ignore_dirs,
            max_backup_bytes=self.max_backup_bytes,
        )
        task["baseline_snapshot"] = {
            "round": round_num,
            "file_count": snap_info.get("file_count", 0),
            "backed_up_count": snap_info.get("backed_up_count", 0),
        }
        task["round_started_at"] = now
        task["updated_at"] = now
        wb = task.setdefault("worker_binding", {})
        wb["driver"] = chosen_driver
        wb["last_heartbeat"] = now
        wb["missed_checks"] = 0

        prompt_md = self._render_worker_prompt(task)
        run_dir = self.runs_dir / tag
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / f"prompt_r{round_num}.md").write_text(prompt_md, encoding="utf-8")

        self._save_task_locked(task)
        self._append_event_locked(
            "task_queued",
            tag,
            round_num,
            driver=chosen_driver,
            worker_id=task.get("worker_id"),
            batch_id=task.get("batch_id"),
            web_binding=task.get("web_binding"),
        )

        drv_res = self.drivers.dispatch_task(task, prompt_md, driver_name=chosen_driver)
        if not drv_res.get("ok", False):
            task["status"] = "failed"
            task["updated_at"] = time.time()
            task["dispatch_error"] = drv_res.get("error") or "driver dispatch failed"
            self._save_task_locked(task)
            self._append_event_locked(
                "dispatch_failed",
                tag,
                round_num,
                driver=drv_res.get("driver") or chosen_driver,
                error=task["dispatch_error"],
            )
            return False

        eff_driver = str(drv_res.get("driver") or chosen_driver)
        task["driver"] = eff_driver
        wb["driver"] = eff_driver
        wb["pid"] = drv_res.get("pid")
        wb["worker_session_id"] = drv_res.get("worker_session_id")
        if drv_res.get("model_id"):
            wb["model_id"] = drv_res.get("model_id")
        wb["last_heartbeat"] = time.time()

        if eff_driver != "mailbox_wait":
            task["status"] = "running"
            task["updated_at"] = time.time()
            self._save_task_locked(task)
            self._append_event_locked(
                "task_running",
                tag,
                round_num,
                driver=eff_driver,
                worker_id=task.get("worker_id"),
                pid=drv_res.get("pid"),
                worker_session_id=drv_res.get("worker_session_id"),
            )
        else:
            task["status"] = "queued"
            task["updated_at"] = time.time()
            self._save_task_locked(task)
            self._queue_cond.notify_all()
        return True

    def _schedule_unlocked_tasks_locked(self) -> dict[str, list[str]]:
        """Promote `waiting_deps` -> `skipped_dep_failed` / `queued`, and launch slot-ready tasks."""
        launched: list[str] = []
        skipped: list[str] = []
        changed = True
        while changed:
            changed = False
            all_tasks = self.store.list_tasks(limit=1000)
            task_map = {t["tag"]: t for t in all_tasks}

            # Pass 1: evaluate `waiting_deps` tasks
            for task in all_tasks:
                if task.get("status") != "waiting_deps":
                    continue
                deps = [str(d) for d in (task.get("depends_on") or ()) if str(d).strip()]
                dep_tasks = [task_map.get(d) for d in deps]
                failed_dep = next(
                    (d for d, dt in zip(deps, dep_tasks) if dt is None or self._is_dep_failed(dt)),
                    None,
                )
                if failed_dep is not None:
                    now = time.time()
                    task["status"] = "skipped_dep_failed"
                    task["resolution"] = "skipped_dep_failed"
                    task["updated_at"] = now
                    task["skip_reason"] = f"dependency {failed_dep} failed or aborted"
                    self._save_task_locked(task)
                    self._append_event_locked(
                        "task_skipped_dep_failed",
                        str(task["tag"]),
                        int(task.get("round") or 1),
                        failed_dependency=failed_dep,
                    )
                    skipped.append(str(task["tag"]))
                    changed = True
                    continue

                if all(dt is not None and self._is_dep_satisfied(dt) for dt in dep_tasks):
                    task["status"] = "queued"
                    task["queued_for_slot"] = True
                    task["updated_at"] = time.time()
                    self._save_task_locked(task)
                    changed = True

            # Pass 2: launch `queued` tasks that haven't launched yet (`queued_for_slot=True`)
            all_tasks = self.store.list_tasks(limit=1000)
            for task in all_tasks:
                if task.get("status") != "queued" or not task.get("queued_for_slot"):
                    continue
                wb = task.get("worker_binding") or {}
                eff_driver = str(task.get("driver") or wb.get("driver") or "mailbox_wait")
                eff_worker_id = str(task.get("worker_id") or wb.get("worker_id") or eff_driver)
                quota = self._get_worker_concurrency_locked(eff_worker_id, eff_driver)

                if eff_driver == "mailbox_wait":
                    dispatched_queued = sum(
                        1 for t in all_tasks
                        if t.get("status") == "queued"
                        and not t.get("queued_for_slot")
                        and (t.get("worker_id") or (t.get("worker_binding") or {}).get("worker_id")) == eff_worker_id
                    )
                    active_cnt = self.store.count_active(worker_id=eff_worker_id, include_queued=False) + dispatched_queued
                else:
                    active_cnt = self.store.count_active(worker_id=eff_worker_id, include_queued=False)

                if active_cnt < quota:
                    if self._launch_task_round_locked(task):
                        launched.append(str(task["tag"]))
                    changed = True

        return {"launched": launched, "skipped": skipped}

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
        worker_id: str | None = None,
        batch_id: str | None = None,
        depends_on: list[str] | None = None,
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
        scope_err = self._validate_scope_files_boundary(clean_scope)
        if scope_err:
            return {"ok": False, "error": "invalid_scope_files", "message": scope_err}
        clean_constraints = [str(c).strip() for c in (constraints or ()) if str(c).strip()]
        clean_deps = [str(d).strip() for d in (depends_on or ()) if str(d).strip()]
        clean_verify = str(verify_cmd or "").strip()
        clean_risk = str(risk_level or "medium").strip().lower()
        if clean_risk not in ("low", "medium", "high"):
            clean_risk = "medium"
        clean_idem = str(idempotency_key or "").strip() or None
        clean_batch_id = str(batch_id or "").strip() or None
        clean_worker_id = str(worker_id or "").strip() or None
        req_tag = str(tag or "").strip() or None
        if req_tag and not _TAG_SAFE_RE.match(req_tag):
            return {"ok": False, "error": "invalid_tag", "message": f"Invalid tag format: {req_tag!r}"}

        with self.lock:
            # 1. Explicit idempotency_key replay check
            if clean_idem:
                existing_ref = self._idempotency_records.get(f"dispatch:{clean_idem}")
                if existing_ref:
                    ex_task, _ = self._find_task_locked(existing_ref["tag"])
                    if ex_task is not None:
                        return self._sanitize({
                            "ok": True,
                            "idempotent_replay": True,
                            "tag": ex_task["tag"],
                            "batch_id": ex_task.get("batch_id"),
                            "worker_id": ex_task.get("worker_id"),
                            "round": ex_task["round"],
                            "status": ex_task["status"],
                            "driver": (ex_task.get("worker_binding") or {}).get("driver"),
                            "web_binding": ex_task.get("web_binding"),
                            "instruction": "幂等重放命中：该工单已在队列或执行中，未重复拉起子进程；请立即停笔等待唤醒。",
                        })

            # 2. Explicit tag replay check if already exists
            if req_tag:
                ex_by_tag, _ = self._find_task_locked(req_tag)
                if ex_by_tag is not None:
                    if str(ex_by_tag.get("status")) in ACTIVE_STATUSES:
                        return self._sanitize({
                            "ok": True,
                            "idempotent_replay": True,
                            "tag": ex_by_tag["tag"],
                            "batch_id": ex_by_tag.get("batch_id"),
                            "worker_id": ex_by_tag.get("worker_id"),
                            "round": ex_by_tag["round"],
                            "status": ex_by_tag["status"],
                            "driver": (ex_by_tag.get("worker_binding") or {}).get("driver"),
                            "web_binding": ex_by_tag.get("web_binding"),
                            "instruction": "幂等重放命中：同名活跃工单正在运行，未重复拉起子进程；请立即停笔等待唤醒。",
                        })
                    return {
                        "ok": False,
                        "error": "tag_already_exists",
                        "tag": req_tag,
                        "status": ex_by_tag.get("status"),
                        "message": f"Tag {req_tag} already exists in state {ex_by_tag.get('status')}; omit tag or use harness_resolve.",
                    }

            # 3. Same-spec active replay check (allows distinct disjoint tasks to run in parallel!)
            for active_task in self.store.list_tasks(statuses=STORE_ACTIVE_STATUSES, limit=200):
                act_spec = active_task.get("spec") or {}
                same_spec = (
                    act_spec.get("title") == clean_title
                    and act_spec.get("objective") == clean_obj
                    and list(act_spec.get("scope_files") or []) == clean_scope
                    and list(active_task.get("depends_on") or []) == clean_deps
                    and active_task.get("batch_id") == clean_batch_id
                )
                if same_spec:
                    return self._sanitize({
                        "ok": True,
                        "idempotent_replay": True,
                        "tag": active_task["tag"],
                        "batch_id": active_task.get("batch_id"),
                        "worker_id": active_task.get("worker_id"),
                        "round": active_task["round"],
                        "status": active_task["status"],
                        "driver": (active_task.get("worker_binding") or {}).get("driver"),
                        "web_binding": active_task.get("web_binding"),
                        "instruction": "幂等重放命中：相同活跃工单已在执行中，未重复派发；请立即停笔等待唤醒。",
                    })

            assigned_tag = req_tag or self._next_tag_locked()
            all_tasks = self.store.list_tasks(limit=1000)
            task_map = {str(t["tag"]): t for t in all_tasks}

            # 4. Validate depends_on DAG
            if clean_deps:
                dag_err = self._validate_dag_no_cycle({assigned_tag: clean_deps}, task_map)
                if dag_err:
                    return {"ok": False, "error": "invalid_depends_on", "message": dag_err}

            # 5. Disjoint-Scope Lock against all unclosed tasks NOT ordered by depends_on
            for other in all_tasks:
                if self._is_task_closed(other):
                    continue
                other_tag = str(other["tag"])
                if other_tag == assigned_tag:
                    continue
                other_deps = [str(d) for d in (other.get("depends_on") or ())]
                if self._are_ordered_by_deps(assigned_tag, clean_deps, other_tag, other_deps, task_map):
                    continue
                other_scope = list((other.get("spec") or {}).get("scope_files") or [])
                conflicts = check_scope_conflicts(clean_scope, other_scope)
                if conflicts:
                    return {
                        "ok": False,
                        "error": "scope_conflict",
                        "conflicting_tag": other_tag,
                        "conflicts": conflicts,
                        "message": (
                            f"并发作用域冲突拦截：未结单工单 {other_tag} (status={other.get('status')}) "
                            f"与当前 scope_files 存在重叠（{'; '.join(conflicts)}）；请缩小 scope_files、等待收口或声明 depends_on 顺序。"
                        ),
                    }

            # 6. Resolve driver & worker_id
            probe = self.drivers.probe_all(force_refresh=False)
            roster = self._get_worker_roster_safe(probe)
            chosen_driver, eff_worker_id = self._resolve_driver_and_worker(
                driver=driver,
                worker_id=clean_worker_id,
                probe=probe,
                roster=roster,
            )

            now = time.time()
            web_binding = self.bridge.capture_web_binding(conversation_id=conversation_id, tab_id=tab_id)

            task: dict[str, Any] = {
                "schema_version": "2.0",
                "tag": assigned_tag,
                "batch_id": clean_batch_id,
                "worker_id": eff_worker_id,
                "driver": chosen_driver,
                "round": 1,
                "max_rework_rounds": self.max_rework_rounds,
                "status": "waiting_deps" if clean_deps else "queued",
                "queued_for_slot": not bool(clean_deps),
                "depends_on": clean_deps,
                "created_at": now,
                "updated_at": now,
                "round_started_at": now,
                "idempotency_key": clean_idem,
                "web_binding": web_binding,
                "worker_binding": {
                    "driver": chosen_driver,
                    "worker_id": eff_worker_id,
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
                    "depends_on": clean_deps,
                },
                "baseline_snapshot": None,
                "rework_history": [],
                "pending_interaction": None,
                "last_interaction_answer": None,
                "reported_wake_keys": [],
                "resolution": None,
            }
            self._save_task_locked(task)
            self._schedule_unlocked_tasks_locked()

            saved, _ = self._find_task_locked(assigned_tag)
            assert saved is not None

            if clean_idem:
                self._idempotency_records[f"dispatch:{clean_idem}"] = {"tag": assigned_tag, "round": 1}

            if saved.get("status") == "failed" and saved.get("dispatch_error"):
                return {
                    "ok": False,
                    "error": "dispatch_failed",
                    "tag": assigned_tag,
                    "driver": (saved.get("worker_binding") or {}).get("driver") or chosen_driver,
                    "message": str(saved["dispatch_error"]),
                }

            eff_driver = str((saved.get("worker_binding") or {}).get("driver") or chosen_driver)
            return self._sanitize({
                "ok": True,
                "idempotent_replay": False,
                "tag": assigned_tag,
                "batch_id": clean_batch_id,
                "worker_id": saved.get("worker_id") or eff_worker_id,
                "round": 1,
                "status": saved["status"],
                "queued_for_slot": bool(saved.get("queued_for_slot", False)),
                "depends_on": clean_deps,
                "driver": eff_driver,
                "web_binding": saved.get("web_binding"),
                "snapshot": saved.get("baseline_snapshot"),
                "instruction": (
                    f"工单 {assigned_tag} (R1, status={saved['status']}) 已登记并进入调度（driver=`{eff_driver}`）。"
                    "【强制指令】请立即停止当前回合输出，等待本地从端完工后通过油猴桥自动唤醒下一回合！"
                ),
            })

    def harness_dispatch_batch(
        self,
        *,
        tasks: list[dict[str, Any]],
        batch_id: str | None = None,
        conversation_id: str | None = None,
        tab_id: str | None = None,
        idempotency_key: str | None = None,
        **_extra: Any,
    ) -> dict[str, Any]:
        if not isinstance(tasks, list) or not tasks:
            return {"ok": False, "error": "invalid_arguments", "message": "tasks must be a non-empty list"}

        clean_idem = str(idempotency_key or "").strip() or None
        req_batch_id = str(batch_id or "").strip() or None

        with self.lock:
            if clean_idem:
                existing_batch_ref = self._idempotency_records.get(f"batch:{clean_idem}")
                if existing_batch_ref:
                    ex_bid = existing_batch_ref["batch_id"]
                    ex_tasks = self.store.list_tasks(batch_id=ex_bid, limit=200)
                    if ex_tasks:
                        return self._sanitize({
                            "ok": True,
                            "idempotent_replay": True,
                            "batch_id": ex_bid,
                            "tasks": [
                                {
                                    "tag": t["tag"],
                                    "title": (t.get("spec") or {}).get("title"),
                                    "status": t["status"],
                                    "driver": t.get("driver"),
                                    "worker_id": t.get("worker_id"),
                                    "depends_on": t.get("depends_on", []),
                                    "scope_files": (t.get("spec") or {}).get("scope_files", []),
                                }
                                for t in ex_tasks
                            ],
                            "launched_tags": [
                                t["tag"] for t in ex_tasks
                                if t["status"] == "running" or (t["status"] == "queued" and not t.get("queued_for_slot"))
                            ],
                            "waiting_tags": [
                                t["tag"] for t in ex_tasks
                                if t["status"] == "waiting_deps" or t.get("queued_for_slot")
                            ],
                            "instruction": "幂等重放命中：该批次已创建并调度中；请立即停笔等待唤醒。",
                        })

            eff_batch_id = req_batch_id or self._next_batch_id_locked()
            existing_tasks = self.store.list_tasks(limit=1000)
            existing_map = {str(t["tag"]): t for t in existing_tasks}

            # Allocate sequential tags cleanly without colliding with existing tasks or explicit tags
            next_base = self._next_tag_locked()
            date_prefix = next_base.rsplit("-", 1)[0] + "-"
            try:
                seq_cursor = int(next_base.rsplit("-", 1)[1])
            except (IndexError, ValueError):
                seq_cursor = 1

            used_tags = set(existing_map.keys())
            assigned_items: list[dict[str, Any]] = []
            alias_to_tag: dict[str, str] = {}
            title_counts: dict[str, int] = {}
            for item in tasks:
                if not isinstance(item, dict):
                    return {"ok": False, "error": "invalid_arguments", "message": "each task item must be an object"}
                tt = str(item.get("title") or "").strip()
                if tt:
                    title_counts[tt] = title_counts.get(tt, 0) + 1

            for item in tasks:
                c_title = str(item.get("title") or "").strip()
                c_obj = str(item.get("objective") or "").strip()
                if not c_title or not c_obj:
                    return {
                        "ok": False,
                        "error": "invalid_arguments",
                        "message": "every task in batch requires non-empty title and objective",
                    }
                req_t = str(item.get("tag") or "").strip() or None
                if req_t:
                    if not _TAG_SAFE_RE.match(req_t):
                        return {"ok": False, "error": "invalid_tag", "message": f"Invalid tag format: {req_t!r}"}
                    if req_t in used_tags:
                        return {"ok": False, "error": "tag_already_exists", "tag": req_t, "message": f"Duplicate or existing tag: {req_t}"}
                    a_tag = req_t
                else:
                    while f"{date_prefix}{seq_cursor:02d}" in used_tags:
                        seq_cursor += 1
                    a_tag = f"{date_prefix}{seq_cursor:02d}"
                    seq_cursor += 1
                used_tags.add(a_tag)

                alias_to_tag[a_tag] = a_tag
                item_id = str(item.get("id") or "").strip()
                if item_id:
                    if item_id in alias_to_tag and alias_to_tag[item_id] != a_tag:
                        return {"ok": False, "error": "invalid_arguments", "message": f"Duplicate item id {item_id!r} in batch"}
                    alias_to_tag[item_id] = a_tag
                if title_counts.get(c_title) == 1 and c_title not in alias_to_tag:
                    alias_to_tag[c_title] = a_tag

                assigned_items.append({"tag": a_tag, "raw": item, "title": c_title, "objective": c_obj})

            # Resolve depends_on aliases & validate DAG
            candidate_deps: dict[str, list[str]] = {}
            candidate_scopes: dict[str, list[str]] = {}
            for entry in assigned_items:
                a_tag = entry["tag"]
                raw = entry["raw"]
                raw_deps = [str(d).strip() for d in (raw.get("depends_on") or ()) if str(d).strip()]
                resolved_deps: list[str] = []
                for dep_ref in raw_deps:
                    if dep_ref in alias_to_tag:
                        resolved = alias_to_tag[dep_ref]
                    elif dep_ref in existing_map:
                        resolved = dep_ref
                    else:
                        return {
                            "ok": False,
                            "error": "invalid_depends_on",
                            "message": f"Task {a_tag} references unknown dependency {dep_ref!r}",
                        }
                    if resolved not in resolved_deps:
                        resolved_deps.append(resolved)
                entry["depends_on"] = resolved_deps
                entry["scope_files"] = [str(s).strip() for s in (raw.get("scope_files") or ()) if str(s).strip()]
                scope_err = self._validate_scope_files_boundary(entry["scope_files"])
                if scope_err:
                    return {
                        "ok": False,
                        "error": "invalid_scope_files",
                        "task_tag": a_tag,
                        "message": f"Task {a_tag}: {scope_err}",
                    }
                candidate_deps[a_tag] = resolved_deps
                candidate_scopes[a_tag] = entry["scope_files"]

            dag_err = self._validate_dag_no_cycle(candidate_deps, existing_map)
            if dag_err:
                return {"ok": False, "error": "invalid_depends_on", "message": dag_err}

            combined_map: dict[str, dict[str, Any]] = dict(existing_map)
            for entry in assigned_items:
                combined_map[entry["tag"]] = {"tag": entry["tag"], "depends_on": entry["depends_on"]}

            # Pairwise scope_files conflict check inside batch (for unordered pairs)
            n_items = len(assigned_items)
            for i in range(n_items):
                ti = assigned_items[i]
                for j in range(i + 1, n_items):
                    tj = assigned_items[j]
                    if self._are_ordered_by_deps(
                        ti["tag"], ti["depends_on"], tj["tag"], tj["depends_on"], combined_map
                    ):
                        continue
                    conflicts = check_scope_conflicts(ti["scope_files"], tj["scope_files"])
                    if conflicts:
                        return {
                            "ok": False,
                            "error": "scope_conflict",
                            "conflicting_tag": tj["tag"],
                            "task_tag": ti["tag"],
                            "conflicts": conflicts,
                            "message": (
                                f"批次内部作用域冲突：{ti['tag']} 与 {tj['tag']} 无前后依赖关系，"
                                f"但 scope_files 存在重叠（{'; '.join(conflicts)}）；批次已整组拒绝，未落盘任何任务。"
                            ),
                        }

            # Scope conflict check against existing unclosed tasks
            for ti in assigned_items:
                for other in existing_tasks:
                    if self._is_task_closed(other):
                        continue
                    other_tag = str(other["tag"])
                    other_deps = [str(d) for d in (other.get("depends_on") or ())]
                    if self._are_ordered_by_deps(ti["tag"], ti["depends_on"], other_tag, other_deps, combined_map):
                        continue
                    other_scope = list((other.get("spec") or {}).get("scope_files") or [])
                    conflicts = check_scope_conflicts(ti["scope_files"], other_scope)
                    if conflicts:
                        return {
                            "ok": False,
                            "error": "scope_conflict",
                            "conflicting_tag": other_tag,
                            "task_tag": ti["tag"],
                            "conflicts": conflicts,
                            "message": (
                                f"批次作用域与已存在未结单工单 {other_tag} 冲突：{'; '.join(conflicts)}；"
                                "批次已整组拒绝。"
                            ),
                        }

            # All checks passed -> persist entire batch atomically and schedule
            probe = self.drivers.probe_all(force_refresh=False)
            roster = self._get_worker_roster_safe(probe)
            web_binding = self.bridge.capture_web_binding(conversation_id=conversation_id, tab_id=tab_id)
            now = time.time()

            for idx, entry in enumerate(assigned_items):
                raw = entry["raw"]
                a_tag = entry["tag"]
                c_deps = entry["depends_on"]
                c_scope = entry["scope_files"]
                c_constraints = [str(c).strip() for c in (raw.get("constraints") or ()) if str(c).strip()]
                c_verify = str(raw.get("verify_cmd") or "").strip()
                c_risk = str(raw.get("risk_level") or "medium").strip().lower()
                if c_risk not in ("low", "medium", "high"):
                    c_risk = "medium"

                chosen_driver, eff_worker_id = self._resolve_driver_and_worker(
                    driver=raw.get("driver"),
                    worker_id=raw.get("worker_id"),
                    probe=probe,
                    roster=roster,
                )
                task_ts = now + idx * 0.0001
                task_obj: dict[str, Any] = {
                    "schema_version": "2.0",
                    "tag": a_tag,
                    "batch_id": eff_batch_id,
                    "batch_idempotency_key": clean_idem if idx == 0 else None,
                    "worker_id": eff_worker_id,
                    "driver": chosen_driver,
                    "round": 1,
                    "max_rework_rounds": self.max_rework_rounds,
                    "status": "waiting_deps" if c_deps else "queued",
                    "queued_for_slot": not bool(c_deps),
                    "depends_on": c_deps,
                    "created_at": task_ts,
                    "updated_at": task_ts,
                    "round_started_at": task_ts,
                    "idempotency_key": None,
                    "web_binding": dict(web_binding),
                    "worker_binding": {
                        "driver": chosen_driver,
                        "worker_id": eff_worker_id,
                        "worker_session_id": None,
                        "pid": None,
                        "last_heartbeat": task_ts,
                        "missed_checks": 0,
                    },
                    "spec": {
                        "title": entry["title"],
                        "objective": entry["objective"],
                        "scope_files": c_scope,
                        "constraints": c_constraints,
                        "verify_cmd": c_verify,
                        "risk_level": c_risk,
                        "depends_on": c_deps,
                    },
                    "baseline_snapshot": None,
                    "rework_history": [],
                    "pending_interaction": None,
                    "last_interaction_answer": None,
                    "reported_wake_keys": [],
                    "resolution": None,
                }
                self._save_task_locked(task_obj)
                self._append_event_locked(
                    "batch_task_created",
                    a_tag,
                    1,
                    batch_id=eff_batch_id,
                    depends_on=c_deps,
                    driver=chosen_driver,
                    worker_id=eff_worker_id,
                )

            self._schedule_unlocked_tasks_locked()

            batch_tasks = self.store.list_tasks(batch_id=eff_batch_id, limit=200)
            launched_tags: list[str] = []
            waiting_tags: list[str] = []
            task_summaries: list[dict[str, Any]] = []
            for t in batch_tasks:
                st = str(t.get("status") or "")
                if st == "running" or (st == "queued" and not t.get("queued_for_slot")):
                    launched_tags.append(str(t["tag"]))
                elif st in ("waiting_deps", "queued"):
                    waiting_tags.append(str(t["tag"]))
                task_summaries.append({
                    "tag": t["tag"],
                    "title": (t.get("spec") or {}).get("title"),
                    "status": st,
                    "driver": t.get("driver"),
                    "worker_id": t.get("worker_id"),
                    "depends_on": list(t.get("depends_on") or []),
                    "scope_files": list((t.get("spec") or {}).get("scope_files") or []),
                    "dispatch_error": t.get("dispatch_error"),
                })

            if clean_idem:
                self._idempotency_records[f"batch:{clean_idem}"] = {"batch_id": eff_batch_id}

            return self._sanitize({
                "ok": True,
                "idempotent_replay": False,
                "batch_id": eff_batch_id,
                "tasks": task_summaries,
                "launched_tags": launched_tags,
                "waiting_tags": waiting_tags,
                "web_binding": web_binding,
                "instruction": (
                    f"批次 {eff_batch_id} 共 {len(task_summaries)} 个工单已原子入库并调度"
                    f"（立即启动 {len(launched_tags)} 个，等待依赖/槽位 {len(waiting_tags)} 个）。"
                    "【强制指令】请立即停止当前回合输出，等待同批次全员收口后经 Batch Barrier 合并唤醒！"
                ),
            })

    def _audit_single_task(
        self,
        task: dict[str, Any],
        *,
        round_num: int | None = None,
        detail_files: list[str] | None = None,
        max_inline_chars: int | None = None,
        after_log_id: int = 0,
        sibling_scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        eff_tag = str(task["tag"])
        eff_round = int(round_num if round_num is not None else (task.get("round") or 1))
        scope_files = list((task.get("spec") or {}).get("scope_files") or [])
        report_path = self.reports_dir / f"R-{eff_tag}-r{eff_round}.json"
        report_data = read_json_safe(report_path)

        diff_res = self._call_compute_audit_diff(
            eff_tag,
            eff_round,
            scope_files=scope_files,
            detail_files=detail_files,
            max_inline_chars=int(max_inline_chars or self.audit_max_inline_chars),
            max_lines_per_file=self.audit_max_lines_per_file,
            sibling_scopes=sibling_scopes,
        )
        cumulative_summary: dict[str, Any] | None = None
        out_of_scope_union = list(diff_res.get("out_of_scope_files") or [])
        if eff_round > 1:
            base1_diff = self._call_compute_audit_diff(
                eff_tag,
                1,
                scope_files=scope_files,
                detail_files=detail_files,
                max_inline_chars=int(max_inline_chars or self.audit_max_inline_chars),
                max_lines_per_file=self.audit_max_lines_per_file,
                sibling_scopes=sibling_scopes,
            )
            if base1_diff.get("ok"):
                out_of_scope_union = list(base1_diff.get("out_of_scope_files") or [])
                cumulative_summary = {
                    "baseline_round": 1,
                    "changed_files": base1_diff.get("changed_files", []),
                    "out_of_scope_files": base1_diff.get("out_of_scope_files", []),
                    "sibling_scoped_files": base1_diff.get("sibling_scoped_files", []),
                    "stats": base1_diff.get("stats", {}),
                    "diff_text": base1_diff.get("diff_text", ""),
                }

        max_rw = int(task.get("max_rework_rounds", self.max_rework_rounds))
        cur_round = int(task.get("round") or 1)
        logs = self.store.get_logs(eff_tag, after_id=int(after_log_id or 0), limit=100)

        return {
            "ok": True,
            "tag": eff_tag,
            "batch_id": task.get("batch_id"),
            "worker_id": task.get("worker_id"),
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
            "sibling_scoped_files": list(diff_res.get("sibling_scoped_files") or []),
            "scope_violation": bool(out_of_scope_union),
            "logs": logs,
            "guidance": (
                "请结合 worker_report 与 objective_diff 客观核验改动；验收通过调 "
                f"`harness_resolve(tag='{eff_tag}', decision='approve')`，需返工调 "
                f"`harness_resolve(tag='{eff_tag}', decision='rework', feedback='...')`，"
                "放弃并回滚调 `decision='abort', rollback=true`。"
            ),
        }

    def harness_audit(
        self,
        *,
        tag: str | None = None,
        batch_id: str | None = None,
        round: int | None = None,  # noqa: A002
        detail_files: list[str] | None = None,
        max_inline_chars: int | None = None,
        after_log_id: int = 0,
        **_extra: Any,
    ) -> dict[str, Any]:
        clean_tag = str(tag or "").strip() or None
        clean_bid = str(batch_id or "").strip() or None

        if clean_bid and not clean_tag:
            with self.lock:
                batch_tasks = self.store.list_tasks(batch_id=clean_bid, limit=200)
                if not batch_tasks:
                    return {"ok": False, "error": "batch_not_found", "message": f"No tasks found for batch_id={clean_bid!r}"}
                task_siblings = [(t, self._collect_sibling_scopes_locked(t)) for t in batch_tasks]

            per_task = [
                self._audit_single_task(
                    t,
                    detail_files=detail_files,
                    max_inline_chars=max_inline_chars,
                    after_log_id=after_log_id,
                    sibling_scopes=sibs,
                )
                for t, sibs in task_siblings
            ]
            by_status: dict[str, int] = {}
            violation_tags: list[str] = []
            for item in per_task:
                st = str(item.get("task_status") or "")
                by_status[st] = by_status.get(st, 0) + 1
                if item.get("scope_violation"):
                    violation_tags.append(str(item["tag"]))

            return self._sanitize({
                "ok": True,
                "batch_id": clean_bid,
                "batch_summary": {
                    "total": len(per_task),
                    "by_status": by_status,
                    "scope_violation_tags": violation_tags,
                },
                "tasks": per_task,
            })

        with self.lock:
            task = None
            if clean_tag:
                task, _ = self._find_task_locked(clean_tag)
            else:
                task = self._get_active_task_locked()
                if task is None:
                    all_tasks = self._list_all_tasks_locked()
                    task = all_tasks[0] if all_tasks else None
            if task is None:
                return {"ok": False, "error": "task_not_found", "message": f"No task found for tag={tag!r}"}
            sibling_scopes = self._collect_sibling_scopes_locked(task)

        audit_res = self._audit_single_task(
            task,
            round_num=round,
            detail_files=detail_files,
            max_inline_chars=max_inline_chars,
            after_log_id=after_log_id,
            sibling_scopes=sibling_scopes,
        )
        return self._sanitize(audit_res)

    def _resolve_single_locked(
        self,
        task: dict[str, Any],
        *,
        dec: str,
        feedback: str = "",
        answer: str = "",
        rollback: bool = False,
        rollback_round: int | None = None,
        driver: str | None = None,
        clean_idem: str | None = None,
        exclude_scopes_override: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_tag = str(task["tag"])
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
            self._save_task_locked(task)
            self._append_event_locked("task_approved", clean_tag, cur_round, from_status=cur_status)
            self._schedule_unlocked_tasks_locked()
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
            self._save_task_locked(task)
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
                excl_scopes = (
                    exclude_scopes_override
                    if exclude_scopes_override is not None
                    else self._collect_sibling_scopes_locked(task)
                )
                rb_detail = self._call_rollback_to_baseline(
                    clean_tag,
                    rb_round,
                    exclude_scopes=excl_scopes,
                )

            task["status"] = "aborted"
            task["resolution"] = "aborted"
            task["pending_interaction"] = None
            task["resolved_at"] = now
            task["updated_at"] = now
            if feedback:
                task["abort_reason"] = str(feedback).strip()
            self._save_task_locked(task)
            self._append_event_locked(
                "task_aborted",
                clean_tag,
                cur_round,
                from_status=cur_status,
                rollback=bool(rollback),
            )
            self._schedule_unlocked_tasks_locked()
            return {
                "ok": True,
                "tag": clean_tag,
                "round": cur_round,
                "status": "aborted",
                "resolution": "aborted",
                "abort_detail": abort_detail,
                "rollback_detail": rb_detail,
            }

        # ---- 4. REWORK (Idempotency Lock + Disjoint-Scope Lock + 3-Round Circuit Breaker) ----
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

        # Disjoint-Scope Lock check against any other currently active tasks
        my_scope = list((task.get("spec") or {}).get("scope_files") or [])
        my_deps = [str(d) for d in (task.get("depends_on") or ())]
        all_tasks = self.store.list_tasks(limit=1000)
        task_map = {str(t["tag"]): t for t in all_tasks}
        for other in all_tasks:
            other_tag = str(other["tag"])
            if other_tag == clean_tag or str(other.get("status")) not in ACTIVE_STATUSES:
                continue
            other_deps = [str(d) for d in (other.get("depends_on") or ())]
            if self._are_ordered_by_deps(clean_tag, my_deps, other_tag, other_deps, task_map):
                continue
            other_scope = list((other.get("spec") or {}).get("scope_files") or [])
            conflicts = check_scope_conflicts(my_scope, other_scope)
            if conflicts:
                return {
                    "ok": False,
                    "error": "scope_conflict",
                    "conflicting_tag": other_tag,
                    "conflicts": conflicts,
                    "message": (
                        f"返工作用域冲突：活跃工单 {other_tag} 与当前 scope_files 重叠（{'; '.join(conflicts)}）。"
                    ),
                }

        # 3-Round Rework Circuit Breaker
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

        sibling_scopes = self._collect_sibling_scopes_locked(task)
        prev_report = read_json_safe(self.reports_dir / f"R-{clean_tag}-r{cur_round}.json")
        prev_diff = self._call_compute_audit_diff(
            clean_tag,
            cur_round,
            scope_files=my_scope,
            sibling_scopes=sibling_scopes,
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

        wb = task.get("web_binding") or {}
        if wb.get("awaiting_cid"):
            task["web_binding"] = self.bridge.capture_web_binding(tab_id=wb.get("tab_id"))

        task["round"] = new_round
        task["driver"] = chosen_driver
        task["status"] = "queued"
        task["resolution"] = None
        task["pending_interaction"] = None
        task["updated_at"] = now
        task["round_started_at"] = now
        task["rework_history"] = rework_hist
        task["baseline_snapshot"] = {
            "round": new_round,
            "file_count": snap_info.get("file_count", 0),
            "backed_up_count": snap_info.get("backed_up_count", 0),
        }
        task["worker_binding"]["driver"] = chosen_driver
        task["worker_binding"]["last_heartbeat"] = now
        task["worker_binding"]["missed_checks"] = 0

        prompt_md = self._render_worker_prompt(task, prev_report=prev_report, prev_diff=prev_diff)
        run_dir = self.runs_dir / clean_tag
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / f"prompt_r{new_round}.md").write_text(prompt_md, encoding="utf-8")

        self._save_task_locked(task)
        self._append_event_locked("task_rework_queued", clean_tag, new_round, feedback=clean_fb, driver=chosen_driver)

        drv_res = self.drivers.dispatch_task(task, prompt_md, driver_name=chosen_driver)
        if not drv_res.get("ok", False):
            task["status"] = "failed"
            task["updated_at"] = time.time()
            task["dispatch_error"] = drv_res.get("error") or "rework dispatch failed"
            self._save_task_locked(task)
            return {
                "ok": False,
                "error": "dispatch_failed",
                "tag": clean_tag,
                "round": new_round,
                "message": str(task["dispatch_error"]),
            }

        eff_driver = str(drv_res.get("driver") or chosen_driver)
        task["driver"] = eff_driver
        task["worker_binding"]["driver"] = eff_driver
        if drv_res.get("pid") is not None:
            task["worker_binding"]["pid"] = drv_res.get("pid")
        if drv_res.get("worker_session_id"):
            task["worker_binding"]["worker_session_id"] = drv_res.get("worker_session_id")
        task["worker_binding"]["last_heartbeat"] = time.time()

        if eff_driver != "mailbox_wait":
            task["status"] = "running"
            task["updated_at"] = time.time()
            self._save_task_locked(task)
            self._append_event_locked("task_rework_running", clean_tag, new_round, driver=eff_driver)
        else:
            self._save_task_locked(task)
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

    def harness_resolve(
        self,
        *,
        tag: str | None = None,
        batch_id: str | None = None,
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
        clean_bid = str(batch_id or "").strip()
        dec = str(decision or "").strip().lower()
        clean_idem = str(idempotency_key or "").strip() or None

        if dec not in ("approve", "rework", "abort", "answer"):
            return {
                "ok": False,
                "error": "invalid_arguments",
                "message": "decision ('approve'|'rework'|'abort'|'answer') is required",
            }
        if not clean_tag and not clean_bid:
            return {
                "ok": False,
                "error": "invalid_arguments",
                "message": "tag or batch_id is required",
            }

        with self.lock:
            if clean_bid and not clean_tag:
                if dec not in ("approve", "abort"):
                    return {
                        "ok": False,
                        "error": "invalid_arguments",
                        "message": "batch-wide resolve only supports decision='approve' or 'abort'",
                    }
                batch_tasks = self.store.list_tasks(batch_id=clean_bid, limit=200)
                if not batch_tasks:
                    return {"ok": False, "error": "batch_not_found", "message": f"Unknown batch_id: {clean_bid}"}

                # External non-batch unclosed siblings to protect during batch rollback
                ext_exclude_scopes: list[str] = []
                if dec == "abort" and rollback:
                    for other in self.store.list_tasks(limit=500):
                        if other.get("batch_id") == clean_bid or self._is_task_closed(other):
                            continue
                        for sc in (other.get("spec") or {}).get("scope_files") or ():
                            s = str(sc).strip()
                            if s and s not in ext_exclude_scopes:
                                ext_exclude_scopes.append(s)

                ordered = list(reversed(batch_tasks)) if (dec == "abort" and rollback) else batch_tasks
                results: list[dict[str, Any]] = []
                for bt in ordered:
                    if dec == "approve" and str(bt.get("status")) in ("aborted", "skipped_dep_failed"):
                        results.append({
                            "ok": True,
                            "skipped": True,
                            "tag": bt["tag"],
                            "status": bt["status"],
                        })
                        continue
                    res = self._resolve_single_locked(
                        bt,
                        dec=dec,
                        feedback=feedback,
                        rollback=rollback,
                        rollback_round=rollback_round,
                        exclude_scopes_override=ext_exclude_scopes if (dec == "abort" and rollback) else None,
                    )
                    results.append(res)

                return self._sanitize({
                    "ok": True,
                    "batch_id": clean_bid,
                    "decision": dec,
                    "tasks": results,
                })

            task, _ = self._find_task_locked(clean_tag)
            if task is None:
                return {"ok": False, "error": "task_not_found", "message": f"Unknown tag: {clean_tag}"}

            res = self._resolve_single_locked(
                task,
                dec=dec,
                feedback=feedback,
                answer=answer,
                rollback=rollback,
                rollback_round=rollback_round,
                driver=driver,
                clean_idem=clean_idem,
            )
            return self._sanitize(res)

    # ------------------------------------------------------------------
    # Worker Report Ingestion, Batch Barrier Wakeup & Driver Callbacks
    # ------------------------------------------------------------------

    def on_driver_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Callback invoked by `DriverRegistry` on turn end, permission request, or process exit."""
        return self.ingest_worker_report(event)

    def _maybe_enqueue_wakeup_locked(
        self,
        task: dict[str, Any],
        *,
        raw_status: str,
        rep_round: int,
        digest: str,
        verify_exit_code: int | None,
        question_obj: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """
        Build wakeup payload under Batch Barrier rules.
        Returns `(wakeup_spec_dict_or_None, held_by_batch_barrier)`.
        Caller invokes `self.bridge.enqueue_wakeup(...)` outside `self.lock`.
        """
        tag = str(task["tag"])
        wb = task.get("web_binding") or {}
        target_cid = wb.get("conversation_id")
        target_tab = wb.get("tab_id")
        title = str((task.get("spec") or {}).get("title") or "")
        batch_id = task.get("batch_id")

        # 1. `awaiting_approval` ALWAYS bypasses barrier immediately!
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
            return {
                "prompt": wake_prompt,
                "conversation_id": target_cid,
                "tab_id": target_tab,
                "harness_meta": {
                    "tag": tag,
                    "batch_id": batch_id,
                    "round": rep_round,
                    "status": raw_status,
                    "title": title,
                    "verify_exit_code": verify_exit_code,
                },
                "supersede_pending": False,
            }, False

        # 2. Batch Barrier: when task belongs to a batch_id
        if batch_id:
            batch_tasks = self.store.list_tasks(batch_id=batch_id, limit=200)
            still_pending = [
                t for t in batch_tasks
                if str(t.get("status")) in ("waiting_deps", "queued", "running")
            ]
            if still_pending:
                return None, True

            # All tasks in batch settled -> build ONE consolidated wakeup
            lines = [f"[batch: {batch_id} | {len(batch_tasks)} tasks settled]"]
            settled_summary: list[dict[str, Any]] = []
            for bt in batch_tasks:
                btag = str(bt["tag"])
                br = int(bt.get("round") or 1)
                bst = str(bt.get("status") or "")
                rep = read_json_safe(self.reports_dir / f"R-{btag}-r{br}.json") or {}
                bexit = rep.get("verify_exit_code")
                bdigest = str(rep.get("digest") or bt.get("skip_reason") or bt.get("dispatch_error") or "").strip()
                if len(bdigest) > 160:
                    bdigest = bdigest[:157] + "..."
                exit_part = f" | verify_exit={bexit}" if bexit is not None else ""
                lines.append(f"- `{btag}` (R{br}) [{bst}{exit_part}]: {bdigest or '(no digest)'}")
                settled_summary.append({
                    "tag": btag,
                    "round": br,
                    "status": bst,
                    "verify_exit_code": bexit,
                })
            lines.append(
                f"请立即调用 `harness_audit(batch_id=\"{batch_id}\")` 统一核查客观增量 Diff，随后调用 `harness_resolve` 收口。"
            )
            return {
                "prompt": "\n".join(lines),
                "conversation_id": target_cid,
                "tab_id": target_tab,
                "harness_meta": {
                    "tag": tag,
                    "batch_id": batch_id,
                    "round": rep_round,
                    "status": raw_status,
                    "title": title,
                    "verify_exit_code": verify_exit_code,
                    "settled_tasks": settled_summary,
                },
                "supersede_pending": True,
            }, False

        # 3. Standalone single dispatch: check concurrent standalone active tasks on same conversation_id
        if target_cid:
            other_active = [
                t for t in self.store.list_tasks(statuses=("waiting_deps", "queued", "running"), limit=100)
                if str(t.get("tag")) != tag
                and not t.get("batch_id")
                and (t.get("web_binding") or {}).get("conversation_id") == target_cid
            ]
            if other_active:
                return None, True

            # Check if there are other unreviewed settled standalone tasks on the same conversation_id
            # (e.g. T-01 finished earlier and was held by barrier while T-02 was still running!)
            co_settled = [
                t for t in self.store.list_tasks(
                    statuses=("done", "failed", "exited_without_report", "skipped_dep_failed"),
                    limit=100,
                )
                if not t.get("batch_id")
                and not t.get("resolution")
                and (t.get("web_binding") or {}).get("conversation_id") == target_cid
            ]
            if len(co_settled) > 1:
                lines = [f"[parallel: {len(co_settled)} tasks settled]"]
                settled_summary_standalone: list[dict[str, Any]] = []
                for st_task in co_settled:
                    stag = str(st_task["tag"])
                    sr = int(st_task.get("round") or 1)
                    sst = str(st_task.get("status") or "")
                    srep = read_json_safe(self.reports_dir / f"R-{stag}-r{sr}.json") or {}
                    sexit = srep.get("verify_exit_code")
                    sdigest = str(srep.get("digest") or st_task.get("skip_reason") or "").strip()
                    if len(sdigest) > 160:
                        sdigest = sdigest[:157] + "..."
                    exit_part = f" | verify_exit={sexit}" if sexit is not None else ""
                    lines.append(f"- `{stag}` (R{sr}) [{sst}{exit_part}]: {sdigest or '(no digest)'}")
                    settled_summary_standalone.append({
                        "tag": stag,
                        "round": sr,
                        "status": sst,
                        "verify_exit_code": sexit,
                    })
                tag_list_str = ", ".join(f"\"{s['tag']}\"" for s in settled_summary_standalone)
                lines.append(
                    f"请依次调用 `harness_audit` 与 `harness_resolve` 核验并收口上述并行工单（tags: [{tag_list_str}]）。"
                )
                return {
                    "prompt": "\n".join(lines),
                    "conversation_id": target_cid,
                    "tab_id": target_tab,
                    "harness_meta": {
                        "tag": tag,
                        "batch_id": None,
                        "round": rep_round,
                        "status": raw_status,
                        "title": title,
                        "verify_exit_code": verify_exit_code,
                        "settled_tasks": settled_summary_standalone,
                    },
                    "supersede_pending": True,
                }, False

        ver_txt = f" | verify_exit={verify_exit_code}" if verify_exit_code is not None else ""
        summary_txt = digest or "(无摘要，请通过 harness_audit 查看客观 Diff)"
        wake_prompt = (
            f"[tag: {tag} | R{rep_round} | {raw_status}{ver_txt}] {summary_txt}\n"
            f"请立即调用 `harness_audit(tag=\"{tag}\")` 核查客观增量 Diff，随后调用 `harness_resolve` 收口。"
        )
        return {
            "prompt": wake_prompt,
            "conversation_id": target_cid,
            "tab_id": target_tab,
            "harness_meta": {
                "tag": tag,
                "batch_id": None,
                "round": rep_round,
                "status": raw_status,
                "title": title,
                "verify_exit_code": verify_exit_code,
            },
            "supersede_pending": False,
        }, False

    def ingest_worker_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Archive worker report/question, migrate task state, schedule dependents, and apply Batch Barrier."""
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        tag = str(payload.get("tag") or "").strip()
        if not tag:
            raise ValueError("tag is required")

        raw_status = str(payload.get("status") or "done").strip().lower()
        if raw_status not in ("done", "failed", "awaiting_approval", "exited_without_report"):
            raise ValueError(f"unsupported worker report status: {raw_status!r}")

        wake_spec: dict[str, Any] | None = None
        held_by_barrier = False
        sched_res: dict[str, list[str]] = {"launched": [], "skipped": []}

        with self.lock:
            task, _ = self._find_task_locked(tag)
            if task is None:
                raise KeyError(f"unknown tag: {tag}")

            cur_round = int(task.get("round") or 1)
            rep_round = int(payload["round"]) if payload.get("round") is not None else cur_round

            if rep_round < cur_round:
                return {
                    "ok": True,
                    "tag": tag,
                    "round": rep_round,
                    "deduped": True,
                    "task_status": str(task["status"]),
                    "woke_web": False,
                    "held_by_batch_barrier": False,
                }

            exact_key = (tag, rep_round, raw_status)
            term_key = (tag, rep_round, "__terminal__")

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
                    "held_by_batch_barrier": False,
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
            if payload.get("model_id"):
                task["worker_binding"]["model_id"] = str(payload["model_id"])
            task["driver"] = drv_name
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

            self._save_task_locked(task)
            self._append_event_locked(
                f"worker_{raw_status}",
                tag,
                rep_round,
                driver=drv_name,
                verify_exit_code=verify_exit_code,
            )

            # Cascade / schedule unlocked downstream DAG tasks or slot-queued tasks BEFORE checking batch barrier!
            if raw_status != "awaiting_approval":
                sched_res = self._schedule_unlocked_tasks_locked()

            wake_spec, held_by_barrier = self._maybe_enqueue_wakeup_locked(
                task,
                raw_status=raw_status,
                rep_round=rep_round,
                digest=digest,
                verify_exit_code=verify_exit_code,
                question_obj=question_obj,
            )
            final_task_status = str(task["status"])

        woke_web = False
        wakeup_task_id: str | None = None
        if wake_spec is not None:
            wake_task = self.bridge.enqueue_wakeup(
                wake_spec["prompt"],
                conversation_id=wake_spec["conversation_id"],
                tab_id=wake_spec["tab_id"],
                harness_meta=wake_spec["harness_meta"],
                supersede_pending=bool(wake_spec.get("supersede_pending", False)),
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
            "held_by_batch_barrier": held_by_barrier,
            "wakeup_task_id": wakeup_task_id,
            "scheduled": sched_res,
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
            for task in self.store.list_tasks(statuses=["running"], limit=200):
                tag = str(task["tag"])
                round_num = int(task.get("round") or 1)
                checked.append(tag)

                wb = task.setdefault("worker_binding", {})
                last_hb = float(wb.get("last_heartbeat") or task.get("updated_at") or ts)
                round_started = float(task.get("round_started_at") or task.get("created_at") or ts)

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
                        self._save_task_locked(task)
                    continue

                misses = int(wb.get("missed_checks") or 0) + 1
                wb["missed_checks"] = misses
                task["updated_at"] = ts

                if misses < self.missed_heartbeat_limit:
                    self._save_task_locked(task)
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
    # `/worker/*` Endpoint Handlers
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
            active_list = self.store.list_tasks(statuses=STORE_ACTIVE_STATUSES, limit=100)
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
                "active_tasks": active_list,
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
        for task in self.store.list_tasks(statuses=["queued"], limit=100):
            if task.get("queued_for_slot"):
                continue
            tag = str(task["tag"])
            round_num = int(task.get("round") or 1)
            now = time.time()
            task["status"] = "running"
            task["driver"] = "mailbox_wait"
            task["updated_at"] = now
            task["round_started_at"] = now
            wb = task.setdefault("worker_binding", {})
            wb["driver"] = "mailbox_wait"
            wb["worker_session_id"] = session_id or worker_id
            wb["last_heartbeat"] = now
            wb["missed_checks"] = 0
            self._save_task_locked(task)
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
            self._save_task_locked(task)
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
            "held_by_batch_barrier": res.get("held_by_batch_barrier", False),
        }

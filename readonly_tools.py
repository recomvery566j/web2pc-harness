"""Confined read-only MCP toolset (list_dir, find_files, grep_search, read_file) for Web master auditing."""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    from .snapshot_diff import DEFAULT_IGNORE_DIRS, DEFAULT_IGNORE_REL_DIRS
except ImportError:
    _HERE = Path(__file__).resolve().parent
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    try:
        from snapshot_diff import DEFAULT_IGNORE_DIRS, DEFAULT_IGNORE_REL_DIRS
    except ImportError:
        from snapshot_diff import DEFAULT_IGNORE_DIRS
        DEFAULT_IGNORE_REL_DIRS = ("runtime/cache", "Web2Pc-harness/logs", "Gemini-Windows-Mcp/logs")

_MSYS_PATH_RE = re.compile(r"^/([a-zA-Z])(?:/(.*))?$")
_MAX_GREP_FILE_BYTES = 2 * 1024 * 1024
_MAX_GREP_LINE_CHARS = 300
_BINARY_CHECK_BYTES = 8192

# Always blocked from reading, listing, finding, or grepping (even when include_ignored=True)
_PROTECTED_FILE_NAMES_LOWER: frozenset[str] = frozenset({
    ".oauth_state.json",
    "oauth_state.json",
    "config.json",
})


def _text_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _is_link_or_junction(path: Path | str) -> bool:
    s = str(path)
    if os.path.islink(s):
        return True
    is_junc = getattr(os.path, "isjunction", None)
    if callable(is_junc):
        try:
            return bool(is_junc(s))
        except OSError:
            return False
    return False


def _normalize_raw_path(raw_path: str) -> str:
    s = str(raw_path or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if not s:
        return "."
    m = _MSYS_PATH_RE.match(s)
    if m and os.name == "nt":
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        s = f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    return s


def _is_within(target: Path, root: Path) -> bool:
    try:
        t_norm = os.path.normcase(str(target))
        r_norm = os.path.normcase(str(root))
        return os.path.commonpath([t_norm, r_norm]) == r_norm
    except ValueError:
        return False


def _decode_bytes_auto(raw: bytes) -> tuple[str, str]:
    if not raw:
        return "", "utf-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), "utf-8-replace"


def _matches_glob(rel_posix: str, filename: str, pattern: str) -> bool:
    pat = (pattern or "*").strip()
    if not pat or pat == "*":
        return True
    pat_norm = pat.replace("\\", "/").lstrip("./")
    if "/" in pat_norm:
        return fnmatch.fnmatch(rel_posix, pat_norm)
    return fnmatch.fnmatch(filename, pat_norm)


class ReadonlyToolset:
    """Provides workspace-confined list_dir, find_files, grep_search, and read_file MCP tools."""

    _TOOL_NAMES: tuple[str, ...] = ("list_dir", "find_files", "grep_search", "read_file")

    def __init__(
        self,
        workspace: Path,
        ignore_dirs: set[str] | None = None,
        max_output_chars: int = 32_000,
    ) -> None:
        self._workspace = Path(workspace).resolve()
        base_ign = set(DEFAULT_IGNORE_DIRS)
        if ignore_dirs:
            base_ign.update(str(x).strip() for x in ignore_dirs if str(x).strip())
        self.ignore_dirs: set[str] = base_ign
        self.max_output_chars: int = max(200, int(max_output_chars))

    def set_workspace(self, workspace: Path) -> None:
        self._workspace = Path(workspace).resolve()

    def has_tool(self, name: str) -> bool:
        return name in self._TOOL_NAMES

    def tool_definitions(self) -> list[dict]:
        """Returns MCP tool schema dicts for: list_dir, find_files, grep_search, read_file"""
        return [
            {
                "name": "list_dir",
                "description": (
                    "只读列出工作区指定目录下的文件与子目录（严格限制在当前工作区内，默认过滤 .git/.harness/node_modules 等忽略目录）。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "工作区内相对或绝对目录路径（默认 '.'）。"},
                        "pattern": {"type": "string", "description": "文件名通配符（默认 '*'）。"},
                        "recursive": {"type": "boolean", "description": "是否递归列出子目录（默认 false）。"},
                        "max_entries": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 2000,
                            "description": "最多返回条目数（默认 200）。",
                        },
                        "include_ignored": {"type": "boolean", "description": "是否包含默认忽略目录（默认 false）。"},
                    },
                },
            },
            {
                "name": "find_files",
                "description": "只读按文件名或通配符快速检索工作区文件（无需启动 shell，严格限制在当前工作区内）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "起始目录或文件路径（默认 '.'）。"},
                        "pattern": {"type": "string", "description": "通配符（如 '*.py' 或 'tests/*.py'，默认 '*'）。"},
                        "max_results": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 1000,
                            "description": "最多返回结果数（默认 200）。",
                        },
                        "include_ignored": {"type": "boolean", "description": "是否包含默认忽略目录（默认 false）。"},
                    },
                },
            },
            {
                "name": "grep_search",
                "description": "只读全文检索工作区文本文件（支持字面子串与正则，自动跳过二进制文件、大文件与敏感配置）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "查找关键词或正则表达式。"},
                        "path": {"type": "string", "description": "搜索目录或单文件路径（默认 '.'）。"},
                        "is_regex": {"type": "boolean", "description": "是否按正则表达式匹配（默认 false）。"},
                        "case_sensitive": {"type": "boolean", "description": "是否区分大小写（默认 true）。"},
                        "include": {"type": "string", "description": "文件名过滤通配符（如 '*.py'）。"},
                        "max_matches": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 300,
                            "description": "最多返回匹配行数（默认 60）。",
                        },
                        "context_lines": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 3,
                            "description": "匹配行前后附带上下文行数（默认 0）。",
                        },
                        "include_ignored": {"type": "boolean", "description": "是否包含默认忽略目录（默认 false）。"},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "read_file",
                "description": "只读读取工作区内文本文件内容（自动识别 UTF-8 / GBK 编码，支持按 start_line / end_line 分段读取）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "工作区内目标文件路径。"},
                        "start_line": {"type": "integer", "minimum": 1, "description": "起始行号（从 1 开始，可选）。"},
                        "end_line": {"type": "integer", "minimum": 1, "description": "结束行号（含该行，可选）。"},
                        "with_line_numbers": {"type": "boolean", "description": "是否显示行号（默认 false）。"},
                    },
                    "required": ["path"],
                },
            },
        ]

    def _is_ignored_dir_name(self, dirname: str, rel_dir_posix: str = ".") -> bool:
        d_low = dirname.lower()
        cand_rel = dirname if rel_dir_posix == "." else f"{rel_dir_posix}/{dirname}"
        cand_rel_low = cand_rel.lower()
        for rel_pat in DEFAULT_IGNORE_REL_DIRS:
            rp_low = rel_pat.strip().replace("\\", "/").strip("/").lower()
            if rp_low and (cand_rel_low == rp_low or cand_rel_low.endswith("/" + rp_low)):
                return True
        for pat in self.ignore_dirs:
            p = pat.strip().replace("\\", "/").strip("/")
            if not p:
                continue
            p_low = p.lower()
            if "/" in p_low:
                if any(ch in p_low for ch in "*?["):
                    if fnmatch.fnmatchcase(cand_rel_low, p_low):
                        return True
                elif cand_rel_low == p_low or cand_rel_low.startswith(p_low + "/"):
                    return True
            else:
                if any(ch in p_low for ch in "*?["):
                    if fnmatch.fnmatchcase(d_low, p_low):
                        return True
                elif d_low == p_low:
                    return True
        return False

    def _is_protected_path(self, resolved_target: Path, ws_root: Path) -> str | None:
        """Returns denial reason if resolved_target hits protected token/config/snapshot paths, else None."""
        snapshots_root = (ws_root / ".harness" / "snapshots").resolve(strict=False)
        if _is_within(resolved_target, snapshots_root):
            return "reading .harness/snapshots backup store is blocked"
        if resolved_target.name.lower() in _PROTECTED_FILE_NAMES_LOWER:
            return f"reading sensitive configuration/token file '{resolved_target.name}' is blocked"
        # Also block if any parent segment inside workspace is a protected file name
        try:
            rel_parts = resolved_target.relative_to(ws_root).parts
        except ValueError:
            return "path is outside active workspace"
        for part in rel_parts:
            if part.lower() in _PROTECTED_FILE_NAMES_LOWER:
                return f"reading sensitive configuration/token path '{part}' is blocked"
        return None

    def _resolve_confined(self, raw_path: str | None, ws_root: Path) -> Path:
        norm = _normalize_raw_path(raw_path or ".")
        p = Path(norm)
        candidate = p if p.is_absolute() else (ws_root / p)
        resolved = candidate.resolve(strict=False)
        if not _is_within(resolved, ws_root):
            raise PermissionError(
                f"Access denied: path '{raw_path}' resolves outside workspace '{ws_root}'"
            )
        reason = self._is_protected_path(resolved, ws_root)
        if reason:
            raise PermissionError(f"Access denied: {reason}")
        return resolved

    def _truncate_general(self, text: str, guide_hint: str) -> str:
        cap = self.max_output_chars
        if len(text) <= cap:
            return text
        notice = (
            f"\n\n... [output truncated: {len(text)} chars > limit {cap}; {guide_hint}] ..."
        )
        if len(notice) + 40 >= cap:
            return text[:cap]
        avail = cap - len(notice)
        head_len = (avail * 2) // 3
        tail_len = avail - head_len
        return f"{text[:head_len]}{notice}\n{text[-tail_len:]}"[:cap]

    def _iter_safe_files(self, target: Path, ws_root: Path, *, include_ignored: bool):
        if target.is_file():
            if not _is_link_or_junction(target) and self._is_protected_path(target, ws_root) is None:
                yield target
            return
        if not target.is_dir():
            return
        snapshots_root = (ws_root / ".harness" / "snapshots").resolve(strict=False)
        for dirpath, dirnames, filenames in os.walk(target, topdown=True, followlinks=False):
            cur_dir = Path(dirpath)
            rel_dir_posix = "." if cur_dir == ws_root else cur_dir.relative_to(ws_root).as_posix()
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                full_d = cur_dir / d
                if _is_link_or_junction(full_d):
                    continue
                res_d = full_d.resolve(strict=False)
                if not _is_within(res_d, ws_root) or _is_within(res_d, snapshots_root):
                    continue
                if not include_ignored and self._is_ignored_dir_name(d, rel_dir_posix):
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if fname.lower() in _PROTECTED_FILE_NAMES_LOWER:
                    continue
                fpath = cur_dir / fname
                if _is_link_or_junction(fpath):
                    continue
                res_f = fpath.resolve(strict=False)
                if not _is_within(res_f, ws_root) or self._is_protected_path(res_f, ws_root) is not None:
                    continue
                yield res_f

    def _exec_list_dir(self, args: dict[str, Any], ws_root: Path) -> dict[str, Any]:
        raw_path = str(args.get("path") or ".").strip() or "."
        target = self._resolve_confined(raw_path, ws_root)
        if not target.exists():
            return _text_result(f"Error: directory not found: {raw_path}", is_error=True)
        if not target.is_dir():
            return _text_result(f"Error: path is not a directory: {raw_path}", is_error=True)

        pattern = str(args.get("pattern") or "*").strip() or "*"
        recursive = bool(args.get("recursive", False))
        max_entries = max(1, min(int(args.get("max_entries") or 200), 2000))
        include_ignored = bool(args.get("include_ignored", False))
        snapshots_root = (ws_root / ".harness" / "snapshots").resolve(strict=False)

        rows: list[str] = []
        count = 0
        if not recursive:
            rel_target_posix = "." if target == ws_root else target.relative_to(ws_root).as_posix()
            with os.scandir(target) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
            for entry in entries:
                if entry.is_symlink() or _is_link_or_junction(entry.path):
                    continue
                res_e = Path(entry.path).resolve(strict=False)
                if not _is_within(res_e, ws_root) or _is_within(res_e, snapshots_root):
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if is_dir and not include_ignored and self._is_ignored_dir_name(entry.name, rel_target_posix):
                    continue
                if not is_dir and entry.name.lower() in _PROTECTED_FILE_NAMES_LOWER:
                    continue
                if not fnmatch.fnmatch(entry.name, pattern):
                    continue
                if count >= max_entries:
                    rows.append(f"... [truncated at {max_entries} entries]")
                    break
                kind = "DIR " if is_dir else "FILE"
                size = entry.stat(follow_symlinks=False).st_size if not is_dir else 0
                rows.append(f"{kind}  {size:>10}  {entry.name}")
                count += 1
        else:
            for dirpath, dirnames, filenames in os.walk(target, topdown=True, followlinks=False):
                cur_dir = Path(dirpath)
                rel_ws_posix = "." if cur_dir == ws_root else cur_dir.relative_to(ws_root).as_posix()
                kept_dirs: list[str] = []
                for d in sorted(dirnames):
                    full_d = cur_dir / d
                    if _is_link_or_junction(full_d):
                        continue
                    res_d = full_d.resolve(strict=False)
                    if not _is_within(res_d, ws_root) or _is_within(res_d, snapshots_root):
                        continue
                    if not include_ignored and self._is_ignored_dir_name(d, rel_ws_posix):
                        continue
                    kept_dirs.append(d)
                dirnames[:] = kept_dirs

                rel_dir = cur_dir.relative_to(target)
                for d in dirnames:
                    if not fnmatch.fnmatch(d, pattern):
                        continue
                    if count >= max_entries:
                        rows.append(f"... [truncated at {max_entries} entries]")
                        break
                    rel = d if str(rel_dir) == "." else (rel_dir / d).as_posix()
                    rows.append(f"DIR   {0:>10}  {rel}")
                    count += 1
                if count >= max_entries and rows and rows[-1].startswith("... [truncated"):
                    break

                for f in sorted(filenames):
                    if f.lower() in _PROTECTED_FILE_NAMES_LOWER:
                        continue
                    full_f = cur_dir / f
                    if _is_link_or_junction(full_f):
                        continue
                    res_f = full_f.resolve(strict=False)
                    if not _is_within(res_f, ws_root) or self._is_protected_path(res_f, ws_root) is not None:
                        continue
                    if not fnmatch.fnmatch(f, pattern):
                        continue
                    if count >= max_entries:
                        rows.append(f"... [truncated at {max_entries} entries]")
                        break
                    try:
                        size = res_f.stat().st_size
                    except OSError:
                        size = 0
                    rel = f if str(rel_dir) == "." else (rel_dir / f).as_posix()
                    rows.append(f"FILE  {size:>10}  {rel}")
                    count += 1
                if count >= max_entries and rows and rows[-1].startswith("... [truncated"):
                    break

        rel_disp = target.relative_to(ws_root).as_posix() if target != ws_root else "."
        header = f"[dir: {rel_disp} | entries: {count}]\n"
        body = "\n".join(rows) if rows else "(empty directory)"
        out = self._truncate_general(
            header + body,
            "narrow path/pattern or reduce max_entries",
        )
        return _text_result(out)

    def _exec_find_files(self, args: dict[str, Any], ws_root: Path) -> dict[str, Any]:
        raw_path = str(args.get("path") or ".").strip() or "."
        target = self._resolve_confined(raw_path, ws_root)
        if not target.exists():
            return _text_result(f"Error: path not found: {raw_path}", is_error=True)

        pattern = str(args.get("pattern") or "*").strip() or "*"
        cap = max(1, min(int(args.get("max_results") or 200), 1000))
        include_ignored = bool(args.get("include_ignored", False))

        matches: list[str] = []
        truncated = False
        match_base = target if target.is_dir() else ws_root
        for fpath in self._iter_safe_files(target, ws_root, include_ignored=include_ignored):
            rel_for_pat = fpath.relative_to(match_base).as_posix()
            if not _matches_glob(rel_for_pat, fpath.name, pattern):
                continue
            if len(matches) >= cap:
                truncated = True
                break
            matches.append(fpath.relative_to(ws_root).as_posix())

        rel_disp = target.relative_to(ws_root).as_posix() if target != ws_root else "."
        lines = [
            f"[root: {rel_disp} | pattern: {pattern} | count: {len(matches)}{' (truncated)' if truncated else ''}]"
        ]
        if matches:
            lines.extend(matches)
        else:
            lines.append("(no matching files)")
        if truncated:
            lines.append(f"... [truncated at {cap} results; narrow path or pattern]")
        out = self._truncate_general("\n".join(lines), "narrow path or pattern")
        return _text_result(out)

    def _exec_grep_search(self, args: dict[str, Any], ws_root: Path) -> dict[str, Any]:
        query = args.get("query")
        if not isinstance(query, str) or not query:
            return _text_result("Error: 'query' must be a non-empty string", is_error=True)

        raw_path = str(args.get("path") or ".").strip() or "."
        target = self._resolve_confined(raw_path, ws_root)
        if not target.exists():
            return _text_result(f"Error: path not found: {raw_path}", is_error=True)

        is_regex = bool(args.get("is_regex", False))
        case_sensitive = bool(args.get("case_sensitive", True))
        include = str(args.get("include") or "").strip()
        cap = max(1, min(int(args.get("max_matches") or 60), 300))
        ctx = max(0, min(int(args.get("context_lines") or 0), 3))
        include_ignored = bool(args.get("include_ignored", False))

        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            regex = re.compile(query if is_regex else re.escape(query), flags)
        except re.error as exc:
            return _text_result(f"Error: invalid regex: {exc}", is_error=True)

        files_scanned = 0
        matched_count = 0
        truncated = False
        out_lines: list[str] = []
        match_base = target if target.is_dir() else ws_root

        for fpath in self._iter_safe_files(target, ws_root, include_ignored=include_ignored):
            rel_for_inc = fpath.relative_to(match_base).as_posix()
            if include and not _matches_glob(rel_for_inc, fpath.name, include):
                continue
            try:
                if fpath.stat().st_size > _MAX_GREP_FILE_BYTES:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:_BINARY_CHECK_BYTES]:
                continue

            text, _ = _decode_bytes_auto(raw)
            files_scanned += 1
            lines = text.splitlines()
            disp = fpath.relative_to(ws_root).as_posix()

            for idx, line in enumerate(lines):
                if not regex.search(line):
                    continue
                if matched_count >= cap:
                    truncated = True
                    break
                matched_count += 1
                if ctx > 0:
                    start = max(0, idx - ctx)
                    end = min(len(lines), idx + ctx + 1)
                    for j in range(start, end):
                        marker = ":" if j == idx else "-"
                        snippet = lines[j]
                        if len(snippet) > _MAX_GREP_LINE_CHARS:
                            snippet = (
                                snippet[:_MAX_GREP_LINE_CHARS]
                                + f" ...(+{len(snippet) - _MAX_GREP_LINE_CHARS} chars)"
                            )
                        out_lines.append(f"{disp}:{j + 1}{marker} {snippet}")
                    if end - start > 1:
                        out_lines.append("--")
                else:
                    snippet = line
                    if len(snippet) > _MAX_GREP_LINE_CHARS:
                        snippet = (
                            snippet[:_MAX_GREP_LINE_CHARS]
                            + f" ...(+{len(snippet) - _MAX_GREP_LINE_CHARS} chars)"
                        )
                    out_lines.append(f"{disp}:{idx + 1}: {snippet}")

            if truncated:
                break

        header = (
            f"[query: {query!r} | matches: {matched_count} | files_scanned: {files_scanned}"
            f"{' | truncated' if truncated else ''}]"
        )
        body = "\n".join([header] + (out_lines if out_lines else ["(no matches)"]))
        if truncated:
            body += f"\n... [truncated at {cap} matches; narrow path or include filter]"
        out = self._truncate_general(
            body,
            "narrow grep query/include or inspect specific lines with read_file(start_line=..., end_line=...)",
        )
        return _text_result(out)

    def _exec_read_file(self, args: dict[str, Any], ws_root: Path) -> dict[str, Any]:
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return _text_result("Error: 'path' is required", is_error=True)

        target = self._resolve_confined(raw_path, ws_root)
        if _is_link_or_junction(target):
            return _text_result(f"Error: reading symlinks/junctions is blocked: {raw_path}", is_error=True)
        if not target.exists():
            return _text_result(f"Error: file not found: {raw_path}", is_error=True)
        if not target.is_file():
            return _text_result(f"Error: path is not a regular file: {raw_path}", is_error=True)

        raw = target.read_bytes()
        if b"\x00" in raw[:_BINARY_CHECK_BYTES]:
            return _text_result(
                f"Error: binary file cannot be read as text ({len(raw)} bytes): {raw_path}",
                is_error=True,
            )

        text, enc = _decode_bytes_auto(raw)
        lines = text.splitlines()
        total_lines = len(lines)
        start = max(1, int(args.get("start_line") or 1))
        end = min(total_lines, int(args.get("end_line") or total_lines)) if total_lines > 0 else 0
        selected = lines[start - 1 : end] if total_lines > 0 and start <= end else []

        with_line_numbers = bool(args.get("with_line_numbers", False))
        if with_line_numbers:
            body = "\n".join(f"{idx}: {ln}" for idx, ln in enumerate(selected, start=start))
        else:
            body = "\n".join(selected)

        rel_posix = target.relative_to(ws_root).as_posix()
        header = f"[path: {rel_posix} | encoding: {enc} | lines: {start}-{end}/{total_lines}]\n"
        full_out = header + body
        if len(full_out) <= self.max_output_chars:
            return _text_result(full_out)

        cap = self.max_output_chars
        guide_template = (
            f"\n\n... [truncated: {len(full_out)} chars > {cap} limit; "
            f"call read_file(path='{rel_posix}', start_line={{next_s}}, end_line={{next_e}}) "
            f"for segmented reading] ...\n"
        )
        # Reserve enough room for header + head snippet + guide + tail snippet within cap
        reserve = len(header) + len(guide_template) + 24
        if reserve >= cap:
            fallback = (
                f"{header}... [truncated; call read_file(path='{rel_posix}', "
                f"start_line={start}, end_line={min(total_lines, start + 50)})]"
            )
            return _text_result(fallback[:cap])

        avail_body = cap - len(header) - len(guide_template) - 16
        head_budget = max(40, (avail_body * 3) // 4)
        tail_budget = max(0, avail_body - head_budget)
        head_part = body[:head_budget]
        tail_part = body[-tail_budget:] if tail_budget > 0 else ""

        next_start = min(total_lines, start + head_part.count("\n") + 1)
        next_end = min(total_lines, next_start + 150)
        guide = (
            f"\n\n... [truncated: {len(full_out)} chars > {cap} limit; "
            f"call read_file(path='{rel_posix}', start_line={next_start}, end_line={next_end}) "
            f"for segmented reading] ...\n"
        )
        combined = header + head_part + guide + tail_part
        if len(combined) > cap:
            overflow = len(combined) - cap
            head_part = head_part[: max(0, len(head_part) - overflow)]
            combined = header + head_part + guide + tail_part
        return _text_result(combined[:cap])

    def call_tool(
        self,
        name: str,
        arguments: dict,
        *,
        workspace_override: Path | None = None,
    ) -> dict:
        """Executes list_dir | find_files | grep_search | read_file safely confined within workspace."""
        if not self.has_tool(name):
            return _text_result(f"Error: unsupported readonly tool '{name}'", is_error=True)
        args = arguments if isinstance(arguments, dict) else {}
        ws_root = Path(workspace_override).resolve() if workspace_override is not None else self._workspace.resolve()
        if not ws_root.is_dir():
            return _text_result(f"Error: workspace directory does not exist: {ws_root}", is_error=True)

        try:
            if name == "list_dir":
                return self._exec_list_dir(args, ws_root)
            if name == "find_files":
                return self._exec_find_files(args, ws_root)
            if name == "grep_search":
                return self._exec_grep_search(args, ws_root)
            if name == "read_file":
                return self._exec_read_file(args, ws_root)
        except PermissionError as exc:
            return _text_result(str(exc), is_error=True)
        except (ValueError, OSError) as exc:
            return _text_result(f"Error: {exc}", is_error=True)

        return _text_result(f"Error: unhandled tool '{name}'", is_error=True)

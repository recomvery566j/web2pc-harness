"""Git-independent workspace baseline snapshot, incremental unified diff audit, and byte-exact rollback."""

from __future__ import annotations

import codecs
import difflib
import fnmatch
import gzip
import hashlib
import json
import os
import shutil
import time
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Any

DEFAULT_IGNORE_DIRS: set[str] = {
    ".git", ".harness", ".mcp_snapshots", ".mcp_sessions", ".tmp_outputs", "__pycache__",
    "node_modules", ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache",
}
DEFAULT_IGNORE_REL_DIRS: tuple[str, ...] = (
    "runtime/cache",
    "Web2Pc-harness/logs",
    "Gemini-Windows-Mcp/logs",
)
DEFAULT_IGNORE_FILES: set[str] = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Cargo.lock", "poetry.lock",
}
DEFAULT_IGNORE_GLOBS: tuple[str, ...] = ("*.min.js", "*.min.css", "*.map", "*.pyc", "*.pyo")

_DEFAULT_IGNORE_DIRS_LOWER: frozenset[str] = frozenset(d.lower() for d in DEFAULT_IGNORE_DIRS)
_DEFAULT_IGNORE_REL_DIRS_LOWER: tuple[str, ...] = tuple(
    p.strip().replace("\\", "/").strip("/").lower()
    for p in DEFAULT_IGNORE_REL_DIRS
    if p.strip().replace("\\", "/").strip("/")
)
_DEFAULT_IGNORE_FILES_LOWER: frozenset[str] = frozenset(f.lower() for f in DEFAULT_IGNORE_FILES)
_BINARY_SAMPLE_BYTES = 8192
_HASH_CHUNK_BYTES = 65536
_FORBIDDEN_TAG_CHARS = frozenset('<>:"/\\|?*')

_KNOWN_BINARY_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff",
    ".pdf", ".zip", ".gz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".tgz",
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".whl", ".class", ".jar",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".wav", ".ogg", ".flac", ".avi", ".mov", ".mkv", ".webm",
    ".sqlite", ".sqlite3", ".db", ".o", ".obj", ".lib", ".a",
})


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


def _is_under_dir(target: Path, parent: Path) -> bool:
    try:
        t_norm = os.path.normcase(str(target.resolve(strict=False)))
        p_norm = os.path.normcase(str(parent.resolve(strict=False)))
        return os.path.commonpath([t_norm, p_norm]) == p_norm
    except ValueError:
        return False


def _is_strictly_under_dir(target: Path, parent: Path) -> bool:
    try:
        t_norm = os.path.normcase(str(target.resolve(strict=False)))
        p_norm = os.path.normcase(str(parent.resolve(strict=False)))
        return t_norm != p_norm and os.path.commonpath([t_norm, p_norm]) == p_norm
    except ValueError:
        return False


def _validate_tag_and_round(tag: str, round_num: int) -> tuple[str, int]:
    t = str(tag or "").strip()
    if (
        not t
        or len(t) > 128
        or t in (".", "..")
        or ".." in t
        or t.endswith((" ", "."))
        or any(ch in _FORBIDDEN_TAG_CHARS or ord(ch) < 32 for ch in t)
    ):
        raise ValueError(f"Invalid snapshot tag: {tag!r}")
    r = int(round_num)
    if r < 1:
        raise ValueError(f"Invalid round_num (must be >= 1): {round_num!r}")
    return t, r


def _snapshot_dir(ws_root: Path, tag: str, round_num: int) -> Path:
    safe_tag, r_num = _validate_tag_and_round(tag, round_num)
    snaps_base = ws_root / ".harness" / "snapshots"
    snap = snaps_base / f"{safe_tag}_r{r_num}"
    if not _is_strictly_under_dir(snap, snaps_base):
        raise ValueError(f"Snapshot path escaped snapshots directory: {snap}")
    return snap


def _self_runtime_rel_dir(ws_root: Path, runtime_dir: Path | None = None) -> str | None:
    """Return POSIX relative path of the harness runtime directory when strictly inside `ws_root`."""
    if os.environ.get("PC_HARNESS_INCLUDE_SELF_DIR", "").strip().lower() in ("1", "true", "yes"):
        return None
    rt = (runtime_dir or Path(__file__).resolve().parent).resolve(strict=False)
    ws = ws_root.resolve(strict=False)
    if not _is_strictly_under_dir(rt, ws):
        return None
    try:
        rel = rt.relative_to(ws).as_posix().strip("/")
    except ValueError:
        return None
    return rel or None


def _normalize_extra_ignore_dirs(
    extra_ignore_dirs: list[str] | set[str] | tuple[str, ...] | None,
    *,
    ws_root: Path | None = None,
    exclude_self_dir: bool = True,
) -> list[str]:
    items: list[str] = list(extra_ignore_dirs or ())
    if exclude_self_dir and ws_root is not None:
        self_rel = _self_runtime_rel_dir(ws_root)
        if self_rel:
            items.append(self_rel)
    if not items:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw or "").strip().replace("\\", "/").strip("/")
        if not s or s in (".", ".."):
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _should_ignore_dir(dirname: str, rel_dir_posix: str, extra_patterns: list[str]) -> bool:
    d_low = dirname.lower()
    if dirname in DEFAULT_IGNORE_DIRS or d_low in _DEFAULT_IGNORE_DIRS_LOWER:
        return True
    cand_rel = dirname if rel_dir_posix == "." else f"{rel_dir_posix}/{dirname}"
    cand_rel_low = cand_rel.lower()
    for rel_pat in _DEFAULT_IGNORE_REL_DIRS_LOWER:
        if cand_rel_low == rel_pat or cand_rel_low.endswith("/" + rel_pat):
            return True
    for pat in extra_patterns:
        pat_low = pat.lower()
        if "/" in pat_low:
            if any(ch in pat_low for ch in "*?["):
                if fnmatch.fnmatchcase(cand_rel_low, pat_low):
                    return True
            elif cand_rel_low == pat_low or cand_rel_low.startswith(pat_low + "/"):
                return True
        else:
            if any(ch in pat_low for ch in "*?["):
                if fnmatch.fnmatchcase(d_low, pat_low):
                    return True
            elif d_low == pat_low:
                return True
    return False


def _is_rel_ignored(rel_posix: str, extra_patterns: list[str]) -> bool:
    """Return True if any parent directory of `rel_posix` is ignored by default or extra patterns."""
    parts = rel_posix.split("/")[:-1]
    cur_rel = "."
    for d in parts:
        if _should_ignore_dir(d, cur_rel, extra_patterns):
            return True
        cur_rel = d if cur_rel == "." else f"{cur_rel}/{d}"
    return False


def _is_folded_filename(filename: str) -> bool:
    f_low = filename.lower()
    if filename in DEFAULT_IGNORE_FILES or f_low in _DEFAULT_IGNORE_FILES_LOWER:
        return True
    return any(fnmatch.fnmatchcase(f_low, g.lower()) for g in DEFAULT_IGNORE_GLOBS)


def _detect_binary(filename: str, sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    ext = os.path.splitext(filename)[1].lower()
    if ext in _KNOWN_BINARY_EXTS:
        return True
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            codecs.getincrementaldecoder(enc)("strict").decode(sample, final=False)
            return False
        except UnicodeDecodeError:
            continue
    return True


def _decode_text_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _inspect_file(
    fpath: Path,
    *,
    capture_bytes_limit: int = 0,
) -> tuple[dict[str, Any], bytes | None]:
    """Read file once to compute size, mtime_ns, sha256, binary/folded flags, and optional raw bytes."""
    st = fpath.stat(follow_symlinks=False)
    hasher = hashlib.sha256()
    sample_buf = bytearray()
    keep_raw = capture_bytes_limit >= 0 and st.st_size <= capture_bytes_limit
    raw_chunks: list[bytes] | None = [] if keep_raw else None
    actual_size = 0

    with open(fpath, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            actual_size += len(chunk)
            hasher.update(chunk)
            if len(sample_buf) < _BINARY_SAMPLE_BYTES:
                needed = _BINARY_SAMPLE_BYTES - len(sample_buf)
                sample_buf.extend(chunk[:needed])
            if raw_chunks is not None:
                if actual_size <= capture_bytes_limit:
                    raw_chunks.append(chunk)
                else:
                    raw_chunks = None

    sample = bytes(sample_buf)
    is_binary = _detect_binary(fpath.name, sample)
    is_folded = _is_folded_filename(fpath.name)
    meta = {
        "size": actual_size,
        "mtime_ns": st.st_mtime_ns,
        "sha256": hasher.hexdigest(),
        "is_binary": is_binary,
        "is_folded": is_folded,
    }
    raw_bytes = b"".join(raw_chunks) if raw_chunks is not None else None
    return meta, raw_bytes


def _scan_workspace(
    ws_root: Path,
    extra_ignore_patterns: list[str],
    *,
    capture_bytes_limit: int = -1,
) -> tuple[dict[str, dict[str, Any]], dict[str, bytes]]:
    files_map: dict[str, dict[str, Any]] = {}
    raw_cache: dict[str, bytes] = {}

    for dirpath, dirnames, filenames in os.walk(ws_root, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        try:
            rel_dir = cur_dir.relative_to(ws_root).as_posix()
        except ValueError:
            dirnames[:] = []
            continue

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            full_d = cur_dir / d
            if _is_link_or_junction(full_d):
                continue
            if _should_ignore_dir(d, rel_dir, extra_ignore_patterns):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            if _is_link_or_junction(fpath):
                continue
            try:
                if not fpath.is_file():
                    continue
                meta, raw_bytes = _inspect_file(fpath, capture_bytes_limit=capture_bytes_limit)
            except OSError:
                continue
            rel_posix = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            files_map[rel_posix] = meta
            if raw_bytes is not None:
                raw_cache[rel_posix] = raw_bytes

    return files_map, raw_cache


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


_MAX_CODEPOINT = 0x10FFFF


def _normalize_pattern_entry(raw: Any) -> tuple[str, bool, bool] | None:
    """
    Normalize a single scope pattern string.
    Returns (normalized_pattern, is_dir_prefix, is_glob) or None if blank.
    Root indicators ('.', './', '/') normalize to ('*', False, True).
    """
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return None
    while "//" in s:
        s = s.replace("//", "/")
    if s in (".", "./", "/"):
        return ("*", False, True)
    while s.startswith("./") or s.startswith("/"):
        s = s[2:] if s.startswith("./") else s[1:]
    if not s or s == ".":
        return ("*", False, True)
    is_dir_prefix = s.endswith("/")
    clean = s.rstrip("/")
    if not clean or clean == ".":
        return ("*", False, True)
    is_glob = any(ch in clean for ch in "*?[")
    return (clean, is_dir_prefix, is_glob)


def _normalize_scope_patterns(scope_files: list[str] | None) -> list[tuple[str, bool, bool]]:
    """Returns list of (normalized_pattern, is_dir_prefix, is_glob)."""
    if not scope_files:
        return []
    out: list[tuple[str, bool, bool]] = []
    for raw in scope_files:
        entry = _normalize_pattern_entry(raw)
        if entry is not None:
            out.append(entry)
    return out


def _norm_scope_case(s: str) -> str:
    return s.lower() if os.name == "nt" else s


def _matches_any_scope(rel_posix: str, patterns: list[tuple[str, bool, bool]]) -> bool:
    rel_cmp = _norm_scope_case(rel_posix)
    pure_rel = PurePosixPath(rel_cmp)
    for pat, is_dir_prefix, is_glob in patterns:
        pat_cmp = _norm_scope_case(pat)
        if is_glob:
            if fnmatch.fnmatchcase(rel_cmp, pat_cmp):
                return True
            if "/**/" in pat_cmp and fnmatch.fnmatchcase(rel_cmp, pat_cmp.replace("/**/", "/")):
                return True
            if pat_cmp.startswith("**/") and fnmatch.fnmatchcase(rel_cmp, pat_cmp[3:]):
                return True
            try:
                if pure_rel.match(pat_cmp):
                    return True
            except ValueError:
                pass
        elif is_dir_prefix:
            if rel_cmp == pat_cmp or rel_cmp.startswith(pat_cmp + "/"):
                return True
        else:
            if rel_cmp == pat_cmp or rel_cmp.startswith(pat_cmp + "/"):
                return True
    return False


def _is_unrestricted_pattern(pat: str) -> bool:
    segs = [seg for seg in pat.split("/") if seg]
    if not segs or pat in (".", "*", "**"):
        return True
    if all(seg == "**" for seg in segs):
        return True
    if len(segs) >= 2 and all(seg == "**" for seg in segs[:-1]) and segs[-1] in ("*", "**"):
        return True
    return False


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    sorted_ivs = sorted(intervals)
    merged: list[tuple[int, int]] = [sorted_ivs[0]]
    for lo, hi in sorted_ivs[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _complement_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged = _merge_intervals(intervals)
    res: list[tuple[int, int]] = []
    cur = 1
    for lo, hi in merged:
        if cur < lo:
            res.append((cur, min(lo - 1, _MAX_CODEPOINT)))
        cur = max(cur, hi + 1)
    if cur <= _MAX_CODEPOINT:
        res.append((cur, _MAX_CODEPOINT))
    return res


def _intervals_intersect(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> bool:
    ia = 0
    ib = 0
    while ia < len(a) and ib < len(b):
        a_lo, a_hi = a[ia]
        b_lo, b_hi = b[ib]
        if max(a_lo, b_lo) <= min(a_hi, b_hi):
            return True
        if a_hi < b_hi:
            ia += 1
        else:
            ib += 1
    return False


def _expand_case_insensitive_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out = list(intervals)
    for lo, hi in intervals:
        # Map any ASCII uppercase letters overlapped by [lo, hi] to lowercase
        uc_lo = max(lo, ord("A"))
        uc_hi = min(hi, ord("Z"))
        if uc_lo <= uc_hi:
            out.append((uc_lo + 32, uc_hi + 32))
        lc_lo = max(lo, ord("a"))
        lc_hi = min(hi, ord("z"))
        if lc_lo <= lc_hi:
            out.append((lc_lo - 32, lc_hi - 32))
    return _merge_intervals(out)


def _parse_fnmatch_class(stuff: str, case_insensitive: bool) -> list[tuple[int, int]]:
    neg = stuff.startswith("!")
    body = stuff[1:] if neg else stuff
    ivs: list[tuple[int, int]] = []
    k = 0
    n = len(body)
    while k < n:
        if k + 2 < n and body[k + 1] == "-":
            lo = ord(body[k])
            hi = ord(body[k + 2])
            if lo <= hi:
                ivs.append((max(1, lo), hi))
            k += 3
        else:
            cp = ord(body[k])
            if cp >= 1:
                ivs.append((cp, cp))
            k += 1
    if case_insensitive:
        ivs = _expand_case_insensitive_intervals(ivs)
    else:
        ivs = _merge_intervals(ivs)
    return _complement_intervals(ivs) if neg else ivs


def _tokenize_fnmatch(pat: str, *, case_insensitive: bool) -> list[list[tuple[int, int]] | None]:
    """
    Tokenize an fnmatch pattern into a list where None represents '*'
    and list[tuple[int, int]] represents a single-character interval set.
    """
    tokens: list[list[tuple[int, int]] | None] = []
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if not tokens or tokens[-1] is not None:
                tokens.append(None)
            i += 1
        elif ch == "?":
            tokens.append([(1, _MAX_CODEPOINT)])
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] == "!":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                cp = ord("[")
                tokens.append([(cp, cp)])
                i += 1
            else:
                tokens.append(_parse_fnmatch_class(pat[i + 1 : j], case_insensitive))
                i = j + 1
        else:
            if case_insensitive and ("A" <= ch <= "Z" or "a" <= ch <= "z"):
                lo = ord(ch.lower())
                hi = ord(ch.upper())
                tokens.append(_merge_intervals([(lo, lo), (hi, hi)]))
            else:
                cp = ord(ch)
                tokens.append([(cp, cp)])
            i += 1
    return tokens


def _fnmatch_patterns_intersect(pat_a: str, pat_b: str, *, case_insensitive: bool) -> bool:
    """Returns True iff there exists any non-empty string matched by both fnmatch patterns."""
    toks_a = _tokenize_fnmatch(pat_a, case_insensitive=case_insensitive)
    toks_b = _tokenize_fnmatch(pat_b, case_insensitive=case_insensitive)
    m = len(toks_a)
    n = len(toks_b)

    visited: set[tuple[int, int]] = {(0, 0)}
    queue: deque[tuple[int, int]] = deque([(0, 0)])

    def _enqueue(ni: int, nj: int) -> None:
        if (ni, nj) not in visited:
            visited.add((ni, nj))
            queue.append((ni, nj))

    while queue:
        i, j = queue.popleft()
        if i == m and j == n:
            return True
        ta = toks_a[i] if i < m else None
        tb = toks_b[j] if j < n else None

        if i < m and ta is None:
            _enqueue(i + 1, j)
            if j < n and tb is not None and len(tb) > 0:
                _enqueue(i, j + 1)

        if j < n and tb is None:
            _enqueue(i, j + 1)
            if i < m and ta is not None and len(ta) > 0:
                _enqueue(i + 1, j)

        if i < m and j < n and ta is not None and tb is not None:
            if _intervals_intersect(ta, tb):
                _enqueue(i + 1, j + 1)

    return False


def _expand_scope_variants(pat: str, is_glob: bool) -> list[str]:
    """Expand a normalized pattern into equivalent fnmatch patterns for intersection."""
    if not is_glob:
        return [pat, f"{pat}/*"]
    variants: list[str] = []
    seen: set[str] = set()
    stack = [pat]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        variants.append(cur)
        if cur.startswith("**/"):
            stack.append(cur[3:])
        idx = 0
        while True:
            pos = cur.find("/**/", idx)
            if pos < 0:
                break
            collapsed = cur[:pos] + "/" + cur[pos + 4 :]
            stack.append(collapsed)
            idx = pos + 1
    return variants


def check_scope_conflicts(
    scope_a: list[str] | None,
    scope_b: list[str] | None,
) -> list[str]:
    """
    Checks whether two concurrent tasks' `scope_files` patterns can overlap in the same workspace.
    Returns list of human-readable conflict descriptions (empty list `[]` means safely disjoint).
    """
    pats_a = _normalize_scope_patterns(scope_a)
    pats_b = _normalize_scope_patterns(scope_b)

    if not pats_a and not pats_b:
        return ["both scopes are empty/unrestricted"]
    if not pats_a:
        b_preview = ", ".join(p for p, _, _ in pats_b)
        return [f"unrestricted empty scope_a conflicts with scope_b ({b_preview})"]
    if not pats_b:
        a_preview = ", ".join(p for p, _, _ in pats_a)
        return [f"scope_a ({a_preview}) conflicts with unrestricted empty scope_b"]

    case_insensitive = os.name == "nt"
    conflicts: list[str] = []
    seen_msgs: set[str] = set()

    def _add_conflict(msg: str) -> None:
        if msg not in seen_msgs:
            seen_msgs.add(msg)
            conflicts.append(msg)

    for pat_a, _, is_glob_a in pats_a:
        unrest_a = _is_unrestricted_pattern(pat_a)
        vars_a = _expand_scope_variants(pat_a, is_glob_a) if not unrest_a else []
        cmp_a = _norm_scope_case(pat_a)

        for pat_b, _, is_glob_b in pats_b:
            unrest_b = _is_unrestricted_pattern(pat_b)
            if unrest_a:
                _add_conflict(f"unrestricted pattern {pat_a!r} conflicts with {pat_b!r}")
                continue
            if unrest_b:
                _add_conflict(f"{pat_a!r} conflicts with unrestricted pattern {pat_b!r}")
                continue

            cmp_b = _norm_scope_case(pat_b)
            if cmp_a == cmp_b:
                _add_conflict(f"exact overlap: {pat_a!r} == {pat_b!r}")
                continue

            vars_b = _expand_scope_variants(pat_b, is_glob_b)
            overlaps = False
            for va in vars_a:
                for vb in vars_b:
                    if _fnmatch_patterns_intersect(va, vb, case_insensitive=case_insensitive):
                        overlaps = True
                        break
                if overlaps:
                    break

            if overlaps:
                _add_conflict(f"scope overlap: {pat_a!r} <-> {pat_b!r}")

    return conflicts


def _normalize_detail_set(detail_files: list[str] | None) -> set[str]:
    if not detail_files:
        return set()
    out: set[str] = set()
    for raw in detail_files:
        s = str(raw or "").strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        s = s.strip("/")
        if s:
            out.add(s)
    return out


def _load_backup_bytes(snap_dir: Path, entry: dict[str, Any]) -> bytes | None:
    if not entry.get("backed_up"):
        return None
    backup_rel = entry.get("backup_rel")
    if not isinstance(backup_rel, str) or not backup_rel:
        return None
    bpath = (snap_dir / Path(backup_rel)).resolve(strict=False)
    if not _is_strictly_under_dir(bpath, snap_dir) or not bpath.is_file():
        return None
    raw = bpath.read_bytes()
    if entry.get("compression") == "gzip":
        return gzip.decompress(raw)
    return raw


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
    """
    ws_root = Path(workspace).resolve()
    if not ws_root.is_dir():
        raise ValueError(f"Workspace directory not found: {ws_root}")

    safe_tag, r_num = _validate_tag_and_round(tag, round_num)
    max_bytes = max(0, int(max_backup_bytes))
    extra_patterns = _normalize_extra_ignore_dirs(extra_ignore_dirs, ws_root=ws_root)

    snap_dir = _snapshot_dir(ws_root, safe_tag, r_num)
    files_dir = snap_dir / "files"
    if files_dir.exists():
        shutil.rmtree(files_dir, ignore_errors=True)
    files_dir.mkdir(parents=True, exist_ok=True)

    scanned, raw_cache = _scan_workspace(ws_root, extra_patterns, capture_bytes_limit=max_bytes)

    backed_up_count = 0
    manifest_files: dict[str, dict[str, Any]] = {}
    for rel_posix, meta in scanned.items():
        should_backup = (
            not meta["is_binary"]
            and not meta["is_folded"]
            and meta["size"] <= max_bytes
            and rel_posix in raw_cache
        )
        backup_rel: str | None = None
        if should_backup:
            backup_rel = f"files/{rel_posix}"
            dst = snap_dir / Path(backup_rel)
            if not _is_strictly_under_dir(dst, snap_dir):
                raise ValueError(f"Unsafe backup target path: {rel_posix}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw_cache[rel_posix])
            backed_up_count += 1

        manifest_files[rel_posix] = {
            "size": meta["size"],
            "mtime_ns": meta["mtime_ns"],
            "sha256": meta["sha256"],
            "is_binary": meta["is_binary"],
            "is_folded": meta["is_folded"],
            "backed_up": should_backup,
            "backup_rel": backup_rel,
        }

    captured_at = time.time()
    manifest = {
        "schema_version": "1.0",
        "tag": safe_tag,
        "round": r_num,
        "captured_at": captured_at,
        "max_backup_bytes": max_bytes,
        "extra_ignore_dirs": extra_patterns,
        "file_count": len(manifest_files),
        "backed_up_count": backed_up_count,
        "files": manifest_files,
    }
    _atomic_write_json(snap_dir / "manifest.json", manifest)

    return {
        "ok": True,
        "snapshot_dir": str(snap_dir),
        "file_count": len(manifest_files),
        "backed_up_count": backed_up_count,
        "captured_at": captured_at,
    }


def _render_file_diff(
    ws_root: Path,
    snap_dir: Path,
    rel: str,
    kind: str,
    base_meta: dict[str, Any] | None,
    cur_meta: dict[str, Any] | None,
    *,
    is_detailed: bool,
    max_lines_per_file: int,
    max_backup_bytes: int,
) -> tuple[str, bool]:
    """Render diff block for a single changed file; returns (block_text, was_truncated)."""
    base_bin = bool(base_meta and base_meta.get("is_binary"))
    cur_bin = bool(cur_meta and cur_meta.get("is_binary"))
    if base_bin or cur_bin:
        if kind == "added":
            return f"[binary added] {rel} ({cur_meta['size']} bytes)", False  # type: ignore[index]
        if kind == "deleted":
            return f"[binary deleted] {rel} ({base_meta['size']} bytes)", False  # type: ignore[index]
        return f"[binary modified] {rel} ({base_meta['size']} -> {cur_meta['size']} bytes)", False  # type: ignore[index]

    is_folded = bool(
        (base_meta and base_meta.get("is_folded"))
        or (cur_meta and cur_meta.get("is_folded"))
        or _is_folded_filename(Path(rel).name)
    )
    if is_folded and not is_detailed:
        if kind == "added":
            return f"[folded lock/minified added] {rel} ({cur_meta['size']} bytes)", False  # type: ignore[index]
        if kind == "deleted":
            return f"[folded lock/minified deleted] {rel} ({base_meta['size']} bytes)", False  # type: ignore[index]
        return (
            f"[folded lock/minified modified] {rel} ({base_meta['size']} -> {cur_meta['size']} bytes)",  # type: ignore[index]
            False,
        )

    old_lines: list[str] = []
    if kind in ("modified", "deleted"):
        assert base_meta is not None
        old_raw = _load_backup_bytes(snap_dir, base_meta)
        if old_raw is None:
            if is_detailed and kind == "modified" and cur_meta is not None:
                try:
                    cur_raw = (ws_root / Path(rel)).read_bytes()
                    cur_text = _decode_text_bytes(cur_raw)
                    cur_preview = "\n".join(f"+{ln}" for ln in cur_text.splitlines())
                    return (
                        f"--- a/{rel}\n+++ b/{rel}\n"
                        f"[baseline not backed up ({base_meta['size']} -> {cur_meta['size']} bytes); current content:]\n"
                        f"{cur_preview}"
                    ), False
                except OSError:
                    pass
            if kind == "deleted":
                return f"[unbacked file deleted] {rel} ({base_meta['size']} bytes)", False
            assert cur_meta is not None
            return f"[unbacked file modified] {rel} ({base_meta['size']} -> {cur_meta['size']} bytes)", False
        old_lines = _decode_text_bytes(old_raw).splitlines()

    new_lines: list[str] = []
    if kind in ("added", "modified"):
        assert cur_meta is not None
        if not is_detailed and cur_meta["size"] > max_backup_bytes:
            return (
                f"[large file {kind}] {rel} ({cur_meta['size']} bytes; pass detail_files=['{rel}'] to expand)",
                True,
            )
        try:
            new_raw = (ws_root / Path(rel)).read_bytes()
        except OSError:
            return f"[unreadable file {kind}] {rel}", False
        new_lines = _decode_text_bytes(new_raw).splitlines()

    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            lineterm="",
        )
    )

    if not diff_lines:
        if kind == "added":
            sz = cur_meta["size"] if cur_meta else 0
            return f"--- a/{rel}\n+++ b/{rel}\n[empty file added: {sz} bytes]", False
        if kind == "deleted":
            sz = base_meta["size"] if base_meta else 0
            return f"--- a/{rel}\n+++ b/{rel}\n[empty file deleted: {sz} bytes]", False
        old_sz = base_meta["size"] if base_meta else 0
        new_sz = cur_meta["size"] if cur_meta else 0
        return (
            f"--- a/{rel}\n+++ b/{rel}\n"
            f"[line-ending or encoding/BOM change: {old_sz} -> {new_sz} bytes]"
        ), False

    if not is_detailed and max_lines_per_file > 0 and len(diff_lines) > max_lines_per_file:
        plus_cnt = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
        minus_cnt = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
        omitted = len(diff_lines) - max_lines_per_file
        kept = diff_lines[:max_lines_per_file] + [
            f"... [{rel}: +{plus_cnt}/-{minus_cnt}, truncated {omitted} diff lines; pass detail_files=['{rel}'] to expand]"
        ]
        return "\n".join(kept), True

    return "\n".join(diff_lines), False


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
    Compares current workspace files against <workspace>/.harness/snapshots/<tag>_r<round_num>/manifest.json.
    Works with NO .git directory and ignores dirty files that were unmodified since snapshot capture.
    When `sibling_scopes` is provided and `scope_files` is non-empty, changed files outside `scope_files`
    that match `sibling_scopes` are recorded in `sibling_scoped_files` and excluded from this task's diff/stats.
    `extra_ignore_dirs` merges with `manifest["extra_ignore_dirs"]` so updated ignore lists apply immediately.
    """
    ws_root = Path(workspace).resolve()
    try:
        safe_tag, r_num = _validate_tag_and_round(tag, round_num)
        snap_dir = _snapshot_dir(ws_root, safe_tag, r_num)
    except ValueError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "tag": str(tag),
            "round": int(round_num),
            "added_files": [],
            "modified_files": [],
            "deleted_files": [],
            "changed_files": [],
            "out_of_scope_files": [],
            "sibling_scoped_files": [],
            "diff_text": "",
            "truncated": False,
            "stats": {"added": 0, "modified": 0, "deleted": 0},
        }

    manifest_path = snap_dir / "manifest.json"
    if not manifest_path.is_file():
        return {
            "ok": False,
            "error": f"Snapshot manifest not found: {manifest_path}",
            "tag": safe_tag,
            "round": r_num,
            "added_files": [],
            "modified_files": [],
            "deleted_files": [],
            "changed_files": [],
            "out_of_scope_files": [],
            "sibling_scoped_files": [],
            "diff_text": "",
            "truncated": False,
            "stats": {"added": 0, "modified": 0, "deleted": 0},
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw_baseline_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
    merged_extra = list(manifest.get("extra_ignore_dirs") or ())
    if extra_ignore_dirs:
        merged_extra.extend(extra_ignore_dirs)
    extra_patterns = _normalize_extra_ignore_dirs(merged_extra, ws_root=ws_root)
    baseline_files: dict[str, dict[str, Any]] = {
        rel: meta
        for rel, meta in raw_baseline_files.items()
        if not _is_rel_ignored(rel, extra_patterns)
    }
    max_backup_bytes = int(manifest.get("max_backup_bytes") or 524_288)

    current_files, _ = _scan_workspace(ws_root, extra_patterns, capture_bytes_limit=-1)

    added_files = sorted(rel for rel in current_files if rel not in baseline_files)
    deleted_files = sorted(rel for rel in baseline_files if rel not in current_files)
    modified_files = sorted(
        rel
        for rel, cur_meta in current_files.items()
        if rel in baseline_files
        and (
            cur_meta["size"] != baseline_files[rel]["size"]
            or cur_meta["sha256"] != baseline_files[rel]["sha256"]
        )
    )
    raw_changed_files = sorted(added_files + modified_files + deleted_files)

    scope_patterns = _normalize_scope_patterns(scope_files)
    sibling_patterns = _normalize_scope_patterns(sibling_scopes)
    sibling_scoped_files: list[str] = []

    if scope_patterns and sibling_patterns:
        sibling_scoped_set: set[str] = set()
        for rel in raw_changed_files:
            if not _matches_any_scope(rel, scope_patterns) and _matches_any_scope(rel, sibling_patterns):
                sibling_scoped_set.add(rel)
        if sibling_scoped_set:
            sibling_scoped_files = sorted(sibling_scoped_set)
            added_files = [f for f in added_files if f not in sibling_scoped_set]
            modified_files = [f for f in modified_files if f not in sibling_scoped_set]
            deleted_files = [f for f in deleted_files if f not in sibling_scoped_set]

    changed_files = sorted(added_files + modified_files + deleted_files)
    stats = {
        "added": len(added_files),
        "modified": len(modified_files),
        "deleted": len(deleted_files),
    }

    if scope_patterns:
        out_of_scope_files = [rel for rel in changed_files if not _matches_any_scope(rel, scope_patterns)]
    else:
        out_of_scope_files = []

    if not changed_files:
        return {
            "ok": True,
            "tag": safe_tag,
            "round": r_num,
            "added_files": added_files,
            "modified_files": modified_files,
            "deleted_files": deleted_files,
            "changed_files": changed_files,
            "out_of_scope_files": out_of_scope_files,
            "sibling_scoped_files": sibling_scoped_files,
            "diff_text": "",
            "truncated": False,
            "stats": stats,
        }

    added_set = set(added_files)
    deleted_set = set(deleted_files)
    detail_set = _normalize_detail_set(detail_files)

    ordered_files = (
        [f for f in changed_files if f in detail_set]
        + [f for f in changed_files if f not in detail_set]
        if detail_set
        else list(changed_files)
    )

    char_cap = max(120, int(max_inline_chars))
    line_cap = int(max_lines_per_file)
    truncated = False
    detailed_blocks: list[str] = []
    regular_blocks: list[str] = []

    for rel in ordered_files:
        kind = "added" if rel in added_set else ("deleted" if rel in deleted_set else "modified")
        is_det = rel in detail_set
        block, was_trunc = _render_file_diff(
            ws_root,
            snap_dir,
            rel,
            kind,
            baseline_files.get(rel),
            current_files.get(rel),
            is_detailed=is_det,
            max_lines_per_file=line_cap,
            max_backup_bytes=max_backup_bytes,
        )
        if was_trunc:
            truncated = True
        if is_det:
            detailed_blocks.append(block)
        else:
            regular_blocks.append(block)

    if detailed_blocks and not regular_blocks:
        diff_text = "\n\n".join(detailed_blocks)
    elif not detailed_blocks:
        assembled: list[str] = []
        used_chars = 0
        omitted_files = 0
        for idx, block in enumerate(regular_blocks):
            sep = 2 if assembled else 0
            if used_chars + sep + len(block) <= char_cap:
                assembled.append(block)
                used_chars += sep + len(block)
            else:
                truncated = True
                omitted_files = len(regular_blocks) - idx
                remaining = char_cap - used_chars - (2 if assembled else 0)
                notice = f"... [diff truncated at {char_cap} chars; {omitted_files} file(s) omitted — use detail_files]"
                if remaining >= len(notice) + 40:
                    slice_budget = remaining - len(notice) - 1
                    assembled.append(block[:slice_budget].rstrip("\n") + "\n" + notice)
                elif remaining >= len(notice):
                    assembled.append(notice)
                else:
                    raw_joined = "\n\n".join(assembled) if assembled else block
                    keep = max(0, char_cap - len(notice) - 1)
                    diff_text = (raw_joined[:keep].rstrip("\n") + "\n" + notice)[:char_cap]
                    break
                diff_text = "\n\n".join(assembled)
                break
        else:
            diff_text = "\n\n".join(assembled)
    else:
        det_text = "\n\n".join(detailed_blocks)
        rem_budget = max(0, char_cap - len(det_text) - 2)
        reg_kept: list[str] = []
        used = 0
        for idx, block in enumerate(regular_blocks):
            sep = 2 if reg_kept else 0
            if used + sep + len(block) <= rem_budget:
                reg_kept.append(block)
                used += sep + len(block)
            else:
                truncated = True
                omitted = len(regular_blocks) - idx
                reg_kept.append(f"... [{omitted} non-detailed file(s) omitted due to inline char limit]")
                break
        diff_text = det_text + ("\n\n" + "\n\n".join(reg_kept) if reg_kept else "")

    return {
        "ok": True,
        "tag": safe_tag,
        "round": r_num,
        "added_files": added_files,
        "modified_files": modified_files,
        "deleted_files": deleted_files,
        "changed_files": changed_files,
        "out_of_scope_files": out_of_scope_files,
        "sibling_scoped_files": sibling_scoped_files,
        "diff_text": diff_text,
        "truncated": truncated,
        "stats": stats,
    }


def _prune_empty_parents(start_dir: Path, ws_root: Path) -> None:
    cur = start_dir.resolve(strict=False)
    root = ws_root.resolve(strict=False)
    while _is_strictly_under_dir(cur, root):
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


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
    Deletes files added since snapshot <tag>_r<round_num>, and restores modified/deleted files
    that have a backup in the snapshot. Never touches files unchanged since baseline.
    If `only_files` is given, only operates on paths matching `only_files`.
    If `exclude_scopes` is given, never deletes or overwrites paths matching `exclude_scopes`,
    recording them in `skipped_sibling_files`.
    `extra_ignore_dirs` merges with `manifest["extra_ignore_dirs"]`.
    """
    ws_root = Path(workspace).resolve()
    try:
        safe_tag, r_num = _validate_tag_and_round(tag, round_num)
        snap_dir = _snapshot_dir(ws_root, safe_tag, r_num)
    except ValueError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "restored_files": [],
            "removed_added_files": [],
            "skipped_unbacked_files": [],
            "skipped_sibling_files": [],
        }

    manifest_path = snap_dir / "manifest.json"
    if not manifest_path.is_file():
        return {
            "ok": False,
            "error": f"Snapshot manifest not found: {manifest_path}",
            "restored_files": [],
            "removed_added_files": [],
            "skipped_unbacked_files": [],
            "skipped_sibling_files": [],
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw_baseline_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
    merged_extra = list(manifest.get("extra_ignore_dirs") or ())
    if extra_ignore_dirs:
        merged_extra.extend(extra_ignore_dirs)
    extra_patterns = _normalize_extra_ignore_dirs(merged_extra, ws_root=ws_root)
    baseline_files: dict[str, dict[str, Any]] = {
        rel: meta
        for rel, meta in raw_baseline_files.items()
        if not _is_rel_ignored(rel, extra_patterns)
    }

    only_patterns = _normalize_scope_patterns(only_files)
    exclude_patterns = _normalize_scope_patterns(exclude_scopes)

    current_files, _ = _scan_workspace(ws_root, extra_patterns, capture_bytes_limit=-1)

    removed_added_files: list[str] = []
    restored_files: list[str] = []
    skipped_unbacked_files: list[str] = []
    skipped_sibling_files: list[str] = []

    # 1. Remove files added after snapshot capture (and prune newly emptied parent dirs)
    for rel in sorted(current_files):
        if rel in baseline_files:
            continue
        if only_patterns and not _matches_any_scope(rel, only_patterns):
            continue
        if exclude_patterns and _matches_any_scope(rel, exclude_patterns):
            skipped_sibling_files.append(rel)
            continue
        target = (ws_root / Path(rel)).resolve(strict=False)
        if not _is_strictly_under_dir(target, ws_root):
            continue
        try:
            if target.is_file() or target.is_symlink():
                target.unlink()
                removed_added_files.append(rel)
                _prune_empty_parents(target.parent, ws_root)
        except OSError:
            pass

    # 2. Restore modified or deleted baseline files (never touch unchanged files!)
    for rel in sorted(baseline_files):
        base_meta = baseline_files[rel]
        cur_meta = current_files.get(rel)
        if (
            cur_meta is not None
            and cur_meta["size"] == base_meta["size"]
            and cur_meta["sha256"] == base_meta["sha256"]
        ):
            # Unchanged since snapshot capture (including pre-existing dirty files): leave untouched
            continue
        if only_patterns and not _matches_any_scope(rel, only_patterns):
            continue
        if exclude_patterns and _matches_any_scope(rel, exclude_patterns):
            skipped_sibling_files.append(rel)
            continue

        raw_backup = _load_backup_bytes(snap_dir, base_meta)
        if raw_backup is None:
            skipped_unbacked_files.append(rel)
            continue

        target = (ws_root / Path(rel)).resolve(strict=False)
        if not _is_strictly_under_dir(target, ws_root):
            skipped_unbacked_files.append(rel)
            continue

        if target.is_dir() and not _is_link_or_junction(target):
            shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_backup)
        restored_files.append(rel)

    return {
        "ok": True,
        "restored_files": sorted(restored_files),
        "removed_added_files": sorted(removed_added_files),
        "skipped_unbacked_files": sorted(skipped_unbacked_files),
        "skipped_sibling_files": sorted(skipped_sibling_files),
    }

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
from pathlib import Path, PurePosixPath
from typing import Any

DEFAULT_IGNORE_DIRS: set[str] = {
    ".git", ".harness", ".mcp_snapshots", ".tmp_outputs", "__pycache__",
    "node_modules", ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache",
}
DEFAULT_IGNORE_FILES: set[str] = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "Cargo.lock", "poetry.lock",
}
DEFAULT_IGNORE_GLOBS: tuple[str, ...] = ("*.min.js", "*.min.css", "*.map", "*.pyc", "*.pyo")

_DEFAULT_IGNORE_DIRS_LOWER: frozenset[str] = frozenset(d.lower() for d in DEFAULT_IGNORE_DIRS)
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


def _normalize_extra_ignore_dirs(extra_ignore_dirs: list[str] | set[str] | tuple[str, ...] | None) -> list[str]:
    if not extra_ignore_dirs:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in extra_ignore_dirs:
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


def _normalize_scope_patterns(scope_files: list[str] | None) -> list[tuple[str, bool, bool]]:
    """Returns list of (normalized_pattern, is_dir_prefix, is_glob)."""
    if not scope_files:
        return []
    out: list[tuple[str, bool, bool]] = []
    for raw in scope_files:
        s = str(raw or "").strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        if not s:
            continue
        if s == ".":
            out.append(("*", False, True))
            continue
        is_dir_prefix = s.endswith("/")
        clean = s.rstrip("/")
        if not clean:
            continue
        is_glob = any(ch in clean for ch in "*?[")
        out.append((clean, is_dir_prefix, is_glob))
    return out


def _matches_any_scope(rel_posix: str, patterns: list[tuple[str, bool, bool]]) -> bool:
    pure_rel = PurePosixPath(rel_posix)
    for pat, is_dir_prefix, is_glob in patterns:
        if is_glob:
            if fnmatch.fnmatchcase(rel_posix, pat):
                return True
            if "/**/" in pat and fnmatch.fnmatchcase(rel_posix, pat.replace("/**/", "/")):
                return True
            if pat.startswith("**/") and fnmatch.fnmatchcase(rel_posix, pat[3:]):
                return True
            try:
                if pure_rel.match(pat):
                    return True
            except ValueError:
                pass
        elif is_dir_prefix:
            if rel_posix == pat or rel_posix.startswith(pat + "/"):
                return True
        else:
            if rel_posix == pat or rel_posix.startswith(pat + "/"):
                return True
    return False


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
    extra_patterns = _normalize_extra_ignore_dirs(extra_ignore_dirs)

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
) -> dict:
    """
    Compares current workspace files against <workspace>/.harness/snapshots/<tag>_r<round_num>/manifest.json.
    Works with NO .git directory and ignores dirty files that were unmodified since snapshot capture.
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
            "diff_text": "",
            "truncated": False,
            "stats": {"added": 0, "modified": 0, "deleted": 0},
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    baseline_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
    extra_patterns = _normalize_extra_ignore_dirs(manifest.get("extra_ignore_dirs"))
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
    changed_files = sorted(added_files + modified_files + deleted_files)
    stats = {
        "added": len(added_files),
        "modified": len(modified_files),
        "deleted": len(deleted_files),
    }

    scope_patterns = _normalize_scope_patterns(scope_files)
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
) -> dict:
    """
    Deletes files added since snapshot <tag>_r<round_num>, and restores modified/deleted files
    that have a backup in the snapshot. Never touches files unchanged since baseline.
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
        }

    manifest_path = snap_dir / "manifest.json"
    if not manifest_path.is_file():
        return {
            "ok": False,
            "error": f"Snapshot manifest not found: {manifest_path}",
            "restored_files": [],
            "removed_added_files": [],
            "skipped_unbacked_files": [],
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    baseline_files: dict[str, dict[str, Any]] = manifest.get("files") or {}
    extra_patterns = _normalize_extra_ignore_dirs(manifest.get("extra_ignore_dirs"))

    current_files, _ = _scan_workspace(ws_root, extra_patterns, capture_bytes_limit=-1)

    removed_added_files: list[str] = []
    restored_files: list[str] = []
    skipped_unbacked_files: list[str] = []

    # 1. Remove files added after snapshot capture (and prune newly emptied parent dirs)
    for rel in sorted(current_files):
        if rel in baseline_files:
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
    }

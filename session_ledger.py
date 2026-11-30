"""Session-bound working memory ledger & background-compaction sentinel for Web2Pc-Harness.

Provides a confined, anti-compaction working-memory tool (`session_ledger`) and a
lightweight `<session_ledger_head ... />` sentinel for read-only Web Master sessions:
1. Binds a deterministic Markdown ledger per conversation (`.mcp_sessions/<key>.md`)
   split into a bounded hot `## SNAPSHOT` (<= 1,500 chars) and an append-only `## LEDGER`.
2. Exposes a strictly confined `session_ledger` MCP tool (`get` / `append` / `update_snapshot`)
   that can ONLY touch the current session's ledger file—preserving the Master's read-only
   boundary on project files while mechanically preventing amnesiac `## LEDGER` overwrites.
3. Emits a compact (~120-char) `<session_ledger_head ... />` sentinel on turn boundaries,
   periodic tool calls, or large output volume so the Master detects silent background
   compaction in O(1) without re-reading the ledger on normal turns.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

LOG = logging.getLogger("pc-harness-mcp.ledger")

DEFAULT_LEDGER_DIR_NAME = ".mcp_sessions"
DEFAULT_LEDGER_TURN_GAP_SEC = 12.0
DEFAULT_LEDGER_INJECT_EVERY_CALLS = 8
DEFAULT_LEDGER_INJECT_EVERY_OUTPUT_CHARS = 32000
DEFAULT_LEDGER_MAX_SNAPSHOT_CHARS = 1500
DEFAULT_LEDGER_MAX_RECENT_KEYS = 5
DEFAULT_LEDGER_MAX_KEYS_CHARS = 140

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_META_COMMENT_RE = re.compile(r"<!--\s*ledger\s*:(.*?)-->", re.IGNORECASE | re.DOTALL)
_REV_RE = re.compile(r"\brev\s*=\s*(\d+)", re.IGNORECASE)
_KEYS_RE = re.compile(r"\bkeys\s*=\s*(.+)$", re.IGNORECASE)
_SECTION_RE = re.compile(r"^##\s+(SNAPSHOT|LEDGER)\b.*$", re.IGNORECASE | re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+\.\s+)(.+)$")
_ENTRY_PREFIX_RE = re.compile(r"^\[R\d+\]\s*", re.IGNORECASE)

SESSION_LEDGER_TOOL_DEF: dict[str, Any] = {
    "name": "session_ledger",
    "description": (
        "读写当前会话绑定的工作记忆账本（.mcp_sessions/<cid>.md），用于对抗网页端不可见的后台上下文压缩。"
        "严格隔离在当前会话账本文件内，不影响主控对项目代码的只读审计边界。"
        "支持 action='get'（读取热快照或尾部流水）、action='append'（向只追加 ## LEDGER 追加 1~5 条事实发现，自动递增 rev）、"
        "action='update_snapshot'（仅整理顶部 ≤1500 字 ## SNAPSHOT，机械保留全部 ## LEDGER 历史不被覆盖）。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["get", "append", "update_snapshot"],
                "description": "操作类型：get 读取，append 追加流水，update_snapshot 整理热快照。",
            },
            "entries": {
                "type": "array",
                "items": {"type": "string"},
                "description": "action='append' 时必填：要追加到 ## LEDGER 的精简事实/发现/决策条目列表（建议 1~5 条）。",
            },
            "snapshot": {
                "type": "string",
                "description": "action='update_snapshot' 时必填：新的 ## SNAPSHOT 热状态正文（超限将自动截断至 max_snapshot_chars）。",
            },
            "keys": {
                "type": "string",
                "description": "可选：更新哨兵关键词摘要（如 '架构定稿 | 工单T1通过 | 剩余回归项'），用于后续回合零成本对账。",
            },
            "section": {
                "type": "string",
                "enum": ["snapshot", "all"],
                "description": "action='get' 时可选：snapshot（默认，仅读顶部热快照与最近若干条流水）或 all（读全文）。",
            },
            "tail_entries": {
                "type": "integer",
                "minimum": 0,
                "maximum": 50,
                "description": "action='get' 且 section='snapshot' 时附带的最近 LEDGER 条数（默认 8）。",
            },
        },
        "required": ["action"],
    },
}


def _clip(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").strip().split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


def _escape_attr(text: str) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _read_text_best_effort(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_sections(text: str) -> tuple[str, str]:
    matches = list(_SECTION_RE.finditer(text or ""))
    snapshot_body = ""
    ledger_body = ""
    for idx, m in enumerate(matches):
        name = m.group(1).upper()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if name == "SNAPSHOT" and not snapshot_body:
            snapshot_body = body
        elif name == "LEDGER":
            ledger_body = (ledger_body + "\n" + body).strip() if ledger_body else body
    return snapshot_body, ledger_body


def _extract_ledger_entries(ledger_body: str) -> list[str]:
    entries: list[str] = []
    for raw_line in (ledger_body or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("<!--"):
            continue
        m = _BULLET_RE.match(line)
        if m:
            entries.append(m.group(1).strip())
        elif line.startswith("### "):
            entries.append(line[4:].strip())
    return entries


def _render_ledger_doc(*, rev: int, keys: str, snapshot_body: str, ledger_body: str) -> str:
    header_parts = [f"rev={max(1, int(rev))}"]
    if keys.strip():
        header_parts.append(f"keys={keys.strip()}")
    header = f"<!-- ledger: {' | '.join(header_parts)} -->"
    snap = snapshot_body.strip() or "- （待整理）"
    led = ledger_body.strip()
    parts = [header, "## SNAPSHOT", snap, "", "## LEDGER"]
    if led:
        parts.append(led)
    return "\n".join(parts).rstrip() + "\n"


class SessionLedgerManager:
    """Tracks per-conversation working-memory ledgers and emits compaction sentinels."""

    def __init__(self, cfg: dict[str, Any] | None = None):
        lcfg = (cfg or {}).get("session_ledger") or {}
        self.enabled = bool(lcfg.get("enabled", True))
        raw_dir = str(lcfg.get("dir_name") or DEFAULT_LEDGER_DIR_NAME).strip().strip("\\/")
        self.dir_name = _SAFE_KEY_RE.sub("_", raw_dir) or DEFAULT_LEDGER_DIR_NAME
        self.turn_gap_sec = max(1.0, float(lcfg.get("turn_gap_sec", DEFAULT_LEDGER_TURN_GAP_SEC)))
        self.inject_every_calls = max(0, int(lcfg.get("inject_every_calls", DEFAULT_LEDGER_INJECT_EVERY_CALLS)))
        self.inject_every_output_chars = max(
            0, int(lcfg.get("inject_every_output_chars", DEFAULT_LEDGER_INJECT_EVERY_OUTPUT_CHARS))
        )
        self.max_snapshot_chars = max(
            400, int(lcfg.get("max_snapshot_chars", DEFAULT_LEDGER_MAX_SNAPSHOT_CHARS))
        )
        self.max_recent_keys = max(1, min(int(lcfg.get("max_recent_keys", DEFAULT_LEDGER_MAX_RECENT_KEYS)), 10))
        self.max_keys_chars = max(40, min(int(lcfg.get("max_keys_chars", DEFAULT_LEDGER_MAX_KEYS_CHARS)), 300))

        self.lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _file_stem(*, cid: str | None = None, tab_id: str | None = None, mcp_session_id: str | None = None) -> str:
        c = str(cid or "").strip()
        if c:
            return "cid-" + _SAFE_KEY_RE.sub("_", c)[:96]
        t = str(tab_id or "").strip()
        if t:
            return "tab-" + _SAFE_KEY_RE.sub("_", t)[:96]
        m = str(mcp_session_id or "").strip()
        if m:
            return "mcp-" + _SAFE_KEY_RE.sub("_", m)[:96]
        return "default"

    def resolve_ledger_path(
        self,
        active_ws: Path,
        *,
        cid: str | None = None,
        tab_id: str | None = None,
        mcp_session_id: str | None = None,
    ) -> Path:
        root = Path(active_ws).resolve(strict=False)
        stem = self._file_stem(cid=cid, tab_id=tab_id, mcp_session_id=mcp_session_id)
        return root / self.dir_name / f"{stem}.md"

    def bind_tab_to_conversation(
        self,
        tab_id: str,
        cid: str | None,
        *,
        active_ws: Path | None = None,
    ) -> None:
        tid = str(tab_id or "").strip()
        clean_cid = str(cid or "").strip() or None
        if not tid:
            return
        old_key = f"tab:{tid}"
        with self.lock:
            old_st = self.sessions.pop(old_key, None)
            if clean_cid and old_st is not None:
                new_key = f"cid:{clean_cid}"
                if new_key not in self.sessions:
                    old_st["session_key"] = new_key
                    self.sessions[new_key] = old_st

        if clean_cid and active_ws is not None:
            try:
                old_file = self.resolve_ledger_path(active_ws, tab_id=tid)
                new_file = self.resolve_ledger_path(active_ws, cid=clean_cid)
                if old_file.is_file() and not new_file.exists():
                    new_file.parent.mkdir(parents=True, exist_ok=True)
                    old_file.replace(new_file)
                    LOG.info("migrated session ledger %s -> %s", old_file.name, new_file.name)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("failed to migrate tab ledger %s -> %s: %s", tid, clean_cid, exc)

    def inspect_file(self, path: Path) -> dict[str, Any]:
        p = Path(path).resolve(strict=False)
        if not p.is_file():
            return {
                "exists": False,
                "path": str(p),
                "rev": 0,
                "entries": 0,
                "snapshot_chars": 0,
                "total_chars": 0,
                "sha256_prefix": "",
                "recent_keys": "",
                "snapshot_body": "",
                "ledger_body": "",
                "entry_list": [],
            }
        try:
            text = _read_text_best_effort(p)
        except OSError:
            return {
                "exists": False,
                "path": str(p),
                "rev": 0,
                "entries": 0,
                "snapshot_chars": 0,
                "total_chars": 0,
                "sha256_prefix": "",
                "recent_keys": "",
                "snapshot_body": "",
                "ledger_body": "",
                "entry_list": [],
            }

        sha_prefix = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
        snapshot_body, ledger_body = _extract_sections(text)
        entries = _extract_ledger_entries(ledger_body)

        rev = 0
        keys_str = ""
        meta_m = _META_COMMENT_RE.search(text[:2048])
        if meta_m:
            meta_inner = meta_m.group(1).strip()
            rev_m = _REV_RE.search(meta_inner)
            if rev_m:
                rev = int(rev_m.group(1))
            keys_m = _KEYS_RE.search(meta_inner)
            if keys_m:
                keys_str = _clip(keys_m.group(1).strip().strip("|").strip(), self.max_keys_chars)

        if rev <= 0:
            rev = len(entries) if entries else (1 if text.strip() else 0)

        if not keys_str:
            if entries:
                tail = entries[-self.max_recent_keys :]
                short_items = [_clip(_ENTRY_PREFIX_RE.sub("", item), 32) for item in tail]
                keys_str = _clip(" | ".join(short_items), self.max_keys_chars)
            elif snapshot_body:
                first_lines = [ln.strip("-*# ") for ln in snapshot_body.splitlines() if ln.strip()][:3]
                keys_str = _clip(" | ".join(first_lines), self.max_keys_chars)

        return {
            "exists": True,
            "path": str(p),
            "rev": rev,
            "entries": len(entries),
            "snapshot_chars": len(snapshot_body),
            "total_chars": len(text),
            "sha256_prefix": sha_prefix,
            "recent_keys": keys_str,
            "snapshot_body": snapshot_body,
            "ledger_body": ledger_body,
            "entry_list": entries,
        }

    def _rel_display_path(self, ledger_path: Path, active_ws: Path) -> str:
        try:
            rel = ledger_path.relative_to(Path(active_ws).resolve(strict=False))
            return rel.as_posix()
        except ValueError:
            return str(ledger_path)

    def call_tool(
        self,
        arguments: dict[str, Any],
        *,
        active_ws: Path,
        cid: str | None = None,
        tab_id: str | None = None,
        mcp_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute confined `session_ledger` MCP tool (`get` | `append` | `update_snapshot`)."""
        action = str(arguments.get("action") or "").strip().lower()
        if action not in ("get", "append", "update_snapshot"):
            return {
                "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"invalid action: {action}"}, ensure_ascii=False)}],
                "isError": True,
            }

        lpath = self.resolve_ledger_path(active_ws, cid=cid, tab_id=tab_id, mcp_session_id=mcp_session_id)
        rel_path = self._rel_display_path(lpath, active_ws)

        with self.lock:
            info = self.inspect_file(lpath)

            if action == "get":
                section = str(arguments.get("section") or "snapshot").strip().lower()
                tail_n = max(0, min(int(arguments.get("tail_entries", 8)), 50))
                if not info["exists"]:
                    payload = {
                        "ok": True,
                        "action": "get",
                        "exists": False,
                        "rel_path": rel_path,
                        "rev": 0,
                        "entries": 0,
                        "snapshot": "",
                        "recent_entries": [],
                    }
                    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

                if section == "all":
                    full_text = _read_text_best_effort(lpath)
                    payload = {
                        "ok": True,
                        "action": "get",
                        "exists": True,
                        "rel_path": rel_path,
                        "rev": info["rev"],
                        "entries": info["entries"],
                        "recent_keys": info["recent_keys"],
                        "content": full_text,
                    }
                else:
                    recent_entries = info["entry_list"][-tail_n:] if tail_n > 0 else []
                    payload = {
                        "ok": True,
                        "action": "get",
                        "exists": True,
                        "rel_path": rel_path,
                        "rev": info["rev"],
                        "entries": info["entries"],
                        "recent_keys": info["recent_keys"],
                        "snapshot": info["snapshot_body"],
                        "recent_entries": recent_entries,
                    }
                return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

            if action == "append":
                raw_entries = arguments.get("entries")
                if isinstance(raw_entries, str) and raw_entries.strip():
                    raw_entries = [raw_entries]
                if not isinstance(raw_entries, list) or not [x for x in raw_entries if str(x or "").strip()]:
                    return {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": "entries (non-empty list of strings) is required"}, ensure_ascii=False)}],
                        "isError": True,
                    }
                clean_new = [" ".join(str(x).strip().split()) for x in raw_entries if str(x or "").strip()]
                new_rev = max(info["rev"], info["entries"]) + 1
                formatted_lines = []
                for idx, line in enumerate(clean_new):
                    if _ENTRY_PREFIX_RE.match(line):
                        formatted_lines.append(f"- {line}")
                    else:
                        tag = f"R{new_rev}" if len(clean_new) == 1 else f"R{new_rev}.{idx + 1}"
                        formatted_lines.append(f"- [{tag}] {line}")

                old_led = info["ledger_body"].strip()
                new_led = (old_led + "\n" + "\n".join(formatted_lines)).strip() if old_led else "\n".join(formatted_lines)
                raw_keys = str(arguments.get("keys") or "").strip()
                eff_keys = _clip(raw_keys, self.max_keys_chars) if raw_keys else info["recent_keys"]
                doc = _render_ledger_doc(
                    rev=new_rev,
                    keys=eff_keys,
                    snapshot_body=info["snapshot_body"],
                    ledger_body=new_led,
                )
                lpath.parent.mkdir(parents=True, exist_ok=True)
                lpath.write_text(doc, encoding="utf-8", newline="\n")
                updated = self.inspect_file(lpath)
                payload = {
                    "ok": True,
                    "action": "append",
                    "rel_path": rel_path,
                    "added": len(formatted_lines),
                    "rev": updated["rev"],
                    "entries": updated["entries"],
                    "recent_keys": updated["recent_keys"],
                    "sha256_prefix": updated["sha256_prefix"],
                }
                return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

            # action == "update_snapshot"
            raw_snap = arguments.get("snapshot")
            if not isinstance(raw_snap, str) or not raw_snap.strip():
                return {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": "snapshot (non-empty string) is required"}, ensure_ascii=False)}],
                    "isError": True,
                }
            snap_text = raw_snap.strip()
            truncated = False
            if len(snap_text) > self.max_snapshot_chars:
                snap_text = snap_text[: self.max_snapshot_chars - 24].rstrip() + "\n...[snapshot truncated]"
                truncated = True
            new_rev = max(info["rev"], info["entries"]) + 1
            raw_keys = str(arguments.get("keys") or "").strip()
            eff_keys = _clip(raw_keys, self.max_keys_chars) if raw_keys else info["recent_keys"]
            doc = _render_ledger_doc(
                rev=new_rev,
                keys=eff_keys,
                snapshot_body=snap_text,
                ledger_body=info["ledger_body"],
            )
            lpath.parent.mkdir(parents=True, exist_ok=True)
            lpath.write_text(doc, encoding="utf-8", newline="\n")
            updated = self.inspect_file(lpath)
            payload = {
                "ok": True,
                "action": "update_snapshot",
                "rel_path": rel_path,
                "rev": updated["rev"],
                "entries_preserved": updated["entries"],
                "snapshot_chars": updated["snapshot_chars"],
                "truncated": truncated,
                "recent_keys": updated["recent_keys"],
                "sha256_prefix": updated["sha256_prefix"],
            }
            return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}

    def build_rules_protocol_block(
        self,
        *,
        active_ws: Path,
        cid: str | None = None,
        tab_id: str | None = None,
        mcp_session_id: str | None = None,
    ) -> str:
        if not self.enabled:
            return ""
        lpath = self.resolve_ledger_path(active_ws, cid=cid, tab_id=tab_id, mcp_session_id=mcp_session_id)
        info = self.inspect_file(lpath)
        rel_path = self._rel_display_path(lpath, active_ws)
        attrs = [
            f'path="{_escape_attr(rel_path)}"',
            f'exists="{str(info["exists"]).lower()}"',
            f'rev="{info["rev"]}"',
            f'entries="{info["entries"]}"',
            f'max_snapshot_chars="{self.max_snapshot_chars}"',
        ]
        if info["recent_keys"]:
            attrs.append(f'recent_keys="{_escape_attr(info["recent_keys"])}"')
        return (
            f"<session_ledger_protocol {' '.join(attrs)}>\n"
            "【主控会话工作账本与防压缩协议】\n"
            f"1. 本会话绑定账本：{rel_path}（通过受限工具 `session_ledger` 读写，不影响主控对项目代码的只读边界）。\n"
            "2. 写入节流：纯闲聊回合不写；在完成工单验收、关键架构决策或重要排查发现的回合结束前，"
            "调用 `session_ledger(action='append', entries=[...], keys='...')` 追加 1~5 条事实流水；"
            f"仅当决策变更或每 5~8 轮调用 `session_ledger(action='update_snapshot', snapshot=..., keys=...)` 整理顶部 ≤{self.max_snapshot_chars} 字热快照（自动保留全部历史流水）。\n"
            "3. 零浪费自检：收到 <session_ledger_head> 时核对 rev 与 recent_keys——记忆完全吻合则跳过读取；"
            "若出现陌生关键词或进度落后，说明已遭后台压缩，请先调用 `session_ledger(action='get')` 恢复热快照与近期流水。\n"
            "</session_ledger_protocol>"
        )

    def maybe_build_sentinel(
        self,
        *,
        session_key: str,
        active_ws: Path,
        cid: str | None = None,
        tab_id: str | None = None,
        mcp_session_id: str | None = None,
        is_self_write: bool = False,
        output_chars: int = 0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not self.enabled:
            return None

        ts = float(now) if now is not None else time.time()
        lpath = self.resolve_ledger_path(active_ws, cid=cid, tab_id=tab_id, mcp_session_id=mcp_session_id)
        info = self.inspect_file(lpath)

        with self.lock:
            st = self.sessions.get(session_key)
            if st is None:
                st = {
                    "session_key": session_key,
                    "last_seen_sha": "",
                    "last_call_at": 0.0,
                    "last_injected_at": 0.0,
                    "last_reason": "",
                    "calls_since_inject": 0,
                    "output_chars_since_inject": 0,
                    "total_sentinels": 0,
                }
                self.sessions[session_key] = st

            prev_call_at = float(st["last_call_at"])
            st["last_call_at"] = ts

            if not info["exists"]:
                st["last_seen_sha"] = ""
                return None

            cur_sha = info["sha256_prefix"]
            if is_self_write:
                st["last_seen_sha"] = cur_sha
                st["calls_since_inject"] = 0
                st["output_chars_since_inject"] = 0
                return None

            reason = ""
            if not st["last_seen_sha"]:
                reason = "initial"
            elif prev_call_at > 0 and (ts - prev_call_at) >= self.turn_gap_sec:
                reason = "turn_start"
            elif cur_sha != st["last_seen_sha"]:
                reason = "ledger_changed"
            else:
                st["calls_since_inject"] += 1
                st["output_chars_since_inject"] += max(0, int(output_chars or 0))
                if self.inject_every_calls > 0 and st["calls_since_inject"] >= self.inject_every_calls:
                    reason = "periodic_calls"
                elif (
                    self.inject_every_output_chars > 0
                    and st["output_chars_since_inject"] >= self.inject_every_output_chars
                ):
                    reason = "output_volume"

            if not reason:
                return None

            st["last_seen_sha"] = cur_sha
            st["last_injected_at"] = ts
            st["last_reason"] = reason
            st["calls_since_inject"] = 0
            st["output_chars_since_inject"] = 0
            st["total_sentinels"] += 1

        rel_path = self._rel_display_path(lpath, active_ws)
        cid_label = str(cid or tab_id or session_key)
        attrs = [
            f'reason="{reason}"',
            f'session="{_escape_attr(cid_label)}"',
            f'rev="{info["rev"]}"',
            f'entries="{info["entries"]}"',
            f'sha="{info["sha256_prefix"]}"',
            f'snapshot_chars="{info["snapshot_chars"]}"',
            f'path="{_escape_attr(rel_path)}"',
        ]
        if info["recent_keys"]:
            attrs.append(f'recent_keys="{_escape_attr(info["recent_keys"])}"')
        text = (
            f"<session_ledger_head {' '.join(attrs)} "
            'hint="若 rev/recent_keys 与当前记忆一致则跳过读取；若陌生或进度落后说明已遭后台压缩，请先调用 session_ledger(action=\'get\') 恢复" />'
        )
        return {
            "reason": reason,
            "text": text,
            "rev": info["rev"],
            "entries": info["entries"],
            "sha256_prefix": info["sha256_prefix"],
            "path": str(lpath),
        }

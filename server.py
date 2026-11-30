#!/usr/bin/env python3
"""Web2Pc-Harness (Gemini Harness Orchestrator) —— Web + 本地主从工作流独立编排 MCP 服务端（默认监听 0.0.0.0:15673）。

与单兵工作台底座 Gemini-Windows-Mcp (:15672) 物理分立、职责不同、不做融合；
双方前端统一由同一份油猴脚本 Gemini Local MCP Bridge 按槽位切换对接。
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import ipaddress
import json
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from bridge_lite import BridgeLiteManager  # noqa: E402
from orchestrator import HarnessOrchestrator  # noqa: E402
from protocol_oauth import (  # noqa: E402
    OAuthServer,
    extract_primary_token,
    generate_strong_local_token,
    is_placeholder_token,
    verify_local_admin,
    verify_mcp_request,
)
from snapshot_diff import DEFAULT_IGNORE_DIRS, DEFAULT_IGNORE_REL_DIRS  # noqa: E402
from session_ledger import (  # noqa: E402
    DEFAULT_LEDGER_DIR_NAME,
    DEFAULT_LEDGER_INJECT_EVERY_CALLS,
    DEFAULT_LEDGER_INJECT_EVERY_OUTPUT_CHARS,
    DEFAULT_LEDGER_MAX_KEYS_CHARS,
    DEFAULT_LEDGER_MAX_RECENT_KEYS,
    DEFAULT_LEDGER_MAX_SNAPSHOT_CHARS,
    DEFAULT_LEDGER_TURN_GAP_SEC,
    SESSION_LEDGER_TOOL_DEF,
    SessionLedgerManager,
)
from workspace_rules import WorkspaceRulesManager  # noqa: E402
from workspaces import WorkspaceBindingManager  # noqa: E402

IS_WINDOWS = os.name == "nt"
MCP_RUNTIME_SUBDIR = "Web2Pc-harness"
SERVER_NAME = "Web2Pc-harness"
SERVER_DISPLAY_NAME = "Web2Pc-Harness (Gemini Harness Orchestrator)"
SERVER_VERSION = "2.0.0"
SOLO_REPO_URL = "https://github.com/recomvery566j/Gemini-Windows-Mcp"
HARNESS_REPO_URL = "https://github.com/recomvery566j/web2pc-harness"
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"

LOG = logging.getLogger(SERVER_NAME)


def _default_clean_workspace_dir(src_dir: Path | None = None) -> Path:
    """若脚本已位于 Web2Pc-harness 子目录，默认回退到外层干净工作区目录；否则留在当前目录。"""
    base = (src_dir or HERE).resolve(strict=False)
    if base.name.lower() == MCP_RUNTIME_SUBDIR.lower():
        return base.parent.resolve(strict=False)
    return base


class WorkspaceSelectionCancelled(RuntimeError):
    """首次运行用户取消选择工作区且拒绝隐式回退时抛出。"""


DEFAULT_CONFIG: dict[str, Any] = {
    "listen": {
        "host": "0.0.0.0",
        "port": 15673,
        "bind_retry_sec": 30,
    },
    "auth": {
        "enabled": True,
        "token": "",
        "health_requires_auth": False,
    },
    "oauth": {
        "enabled": True,
        "public_base_url": "",
        "authorize_password": "",
        "access_token_ttl_sec": 28800,
        "refresh_token_ttl_sec": 2592000,
        "startup_tcp_check": False,
        "state_file": ".oauth_state.json",
    },
    "workspace": {
        "initialized": False,
        "default_dir": "",
        "root": "",
        "ignored_dirs": [],
        "max_backup_bytes": 524288,
        "max_output_chars": 32000,
    },
    "workspace_rules": {
        "enabled": True,
        "reinject_every_calls": 20,
        "reinject_every_output_chars": 96000,
        "max_total_chars": 24000,
    },
    "session_ledger": {
        "enabled": True,
        "dir_name": DEFAULT_LEDGER_DIR_NAME,
        "turn_gap_sec": DEFAULT_LEDGER_TURN_GAP_SEC,
        "inject_every_calls": DEFAULT_LEDGER_INJECT_EVERY_CALLS,
        "inject_every_output_chars": DEFAULT_LEDGER_INJECT_EVERY_OUTPUT_CHARS,
        "max_snapshot_chars": DEFAULT_LEDGER_MAX_SNAPSHOT_CHARS,
        "max_recent_keys": DEFAULT_LEDGER_MAX_RECENT_KEYS,
        "max_keys_chars": DEFAULT_LEDGER_MAX_KEYS_CHARS,
    },
    "harness": {
        "max_rework_rounds": 3,
        "idle_timeout_sec": 600,
        "wall_timeout_sec": 3600,
        "heartbeat_interval_sec": 15,
        "missed_heartbeat_limit": 2,
        "audit_max_inline_chars": 12000,
        "audit_max_lines_per_file": 120,
    },
    "drivers": {
        "preferred_order": ["host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait"],
        "probe_cache_ttl_sec": 60,
        "waiter_ttl_sec": 30,
        "idle_timeout_sec": 600,
        "wall_timeout_sec": 3600,
    },
    "log": {
        "file": "",
        "level": "INFO",
    },
}


# ---------------------------------------------------------------------------
# First-Run Workspace Bootstrap, Local Token Wizard & Public Dual-Stack Probe
# ---------------------------------------------------------------------------

def mask_token(token: str) -> str:
    tok = str(token or "").strip()
    if not tok:
        return ""
    if len(tok) <= 10:
        return "*" * len(tok)
    return f"{tok[:8]}...{tok[-4:]}"


def is_local_token_configured(cfg: dict[str, Any]) -> bool:
    auth_cfg = cfg.get("auth") or {}
    if not auth_cfg.get("enabled", True):
        return True
    tok = str(auth_cfg.get("token") or "").strip()
    return bool(tok) and not is_placeholder_token(tok)


def get_windows_desktop() -> Path:
    """获取当前用户真实的 Windows 桌面路径（兼容桌面重定向）。"""
    if IS_WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "Desktop")
                expanded = os.path.expandvars(str(raw or "").strip())
                if expanded:
                    return Path(expanded)
        except OSError:
            pass
    return Path.home() / "Desktop"


def _pick_folder_winforms(prompt_title: str, initial_dir: Path) -> Path | None:
    """弹出置顶 Windows 文件夹选择框；取消或失败返回 None。"""
    if not IS_WINDOWS:
        return None
    title_b64 = base64.b64encode(prompt_title.encode("utf-8")).decode("ascii")
    init_b64 = base64.b64encode(str(initial_dir).encode("utf-8")).decode("ascii")
    ps_script = f"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$title = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("{title_b64}"))
$initDir = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("{init_b64}"))
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.StartPosition = 'CenterScreen'
$owner.Width = 1
$owner.Height = 1
$owner.ShowInTaskbar = $false
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = $title
$dlg.UseDescriptionForTitle = $true
if (Test-Path -LiteralPath $initDir) {{ $dlg.SelectedPath = $initDir }}
$res = $dlg.ShowDialog($owner)
$owner.Dispose()
if ($res -eq [System.Windows.Forms.DialogResult]::OK -and $dlg.SelectedPath) {{
    Write-Output $dlg.SelectedPath
}}
"""
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    try:
        proc = subprocess.run(
            ["powershell.exe", "-STA", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        chosen = (proc.stdout or "").strip().splitlines()
        if proc.returncode == 0 and chosen and chosen[-1].strip():
            return Path(chosen[-1].strip())
    except Exception as exc:  # noqa: BLE001
        LOG.warning("folder picker failed: %s", exc)
    return None


def _sync_config_file(path: Path, updater: Any) -> dict[str, Any]:
    if path.is_file():
        with open(path, "r", encoding="utf-8-sig") as fh:
            disk = json.load(fh)
    else:
        disk = deep_merge(DEFAULT_CONFIG, {})
    updater(disk)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_cfg = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex[:8]}")
    tmp_cfg.write_text(json.dumps(disk, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_cfg.replace(path)
    return disk


def _resolve_mcp_runtime_dir(ws_dir: Path) -> Path:
    """工作区根目录保持洁净，所有 MCP 源码/配置统一放在 Web2Pc-harness 子目录下。"""
    resolved = ws_dir.resolve(strict=False)
    if resolved.name.lower() == MCP_RUNTIME_SUBDIR.lower():
        return resolved
    return resolved / MCP_RUNTIME_SUBDIR


def _resolve_synced_config_paths(config_path: Path, ws_dir_str: str) -> list[Path]:
    if not ws_dir_str:
        return []
    ws_path = Path(ws_dir_str)
    src_res = config_path.resolve(strict=False)
    out: list[Path] = []
    for cand in (_resolve_mcp_runtime_dir(ws_path) / "config.json", ws_path / "config.json"):
        if cand.is_file() and cand.resolve(strict=False) != src_res and cand not in out:
            out.append(cand)
    return out


def copy_all_assets_to_workspace(src_root: Path, dst_ws: Path) -> list[str]:
    """首次执行时将服务端全部源码、配置、文档、技能与测试一次性复制到独立 Web2Pc-harness 子目录内。"""
    src_resolved = src_root.resolve(strict=False)
    dst_resolved = dst_ws.resolve(strict=False)
    dst_resolved.mkdir(parents=True, exist_ok=True)
    (dst_resolved / "logs").mkdir(exist_ok=True)

    if src_resolved == dst_resolved:
        return []

    skip_dirs = frozenset({
        "__pycache__", ".pytest_cache", ".mypy_cache",
        ".harness", ".tmp_outputs", ".git", "logs", "tmp",
    })
    skip_files = frozenset({".oauth_state.json", "oauth_state.json"})
    copied: list[str] = []
    for root, dirnames, filenames in os.walk(src_resolved):
        root_path = Path(root)
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in skip_dirs and (root_path / d).resolve(strict=False) != dst_resolved
        ]
        rel_dir = root_path.relative_to(src_resolved)
        target_dir = dst_resolved / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in sorted(filenames):
            if fname in skip_files or fname.endswith((".pyc", ".pyo", ".tmp", ".bak", ".log", ".db", ".db-wal", ".db-shm")):
                continue
            src_file = root_path / fname
            dst_file = target_dir / fname
            shutil.copy2(src_file, dst_file)
            rel_file = fname if str(rel_dir) == "." else str(rel_dir / fname)
            copied.append(rel_file)
    return copied


def ensure_first_run_workspace(
    config_path: Path,
    requested_workspace: str | None = None,
    interactive: bool = True,
    use_gui: bool = True,
    allow_gui: bool | None = None,
    use_desktop_workspace: bool = False,
    desktop_dir: Path | None = None,
    source_root: Path | None = None,
) -> dict[str, Any]:
    """首次运行选择工作区：取消即中止；若已处于 Web2Pc-harness 子目录则自动回退到外层干净工作区。"""
    disk: dict[str, Any] = {}
    if config_path.is_file():
        with open(config_path, "r", encoding="utf-8-sig") as fh:
            disk = json.load(fh)

    src_root = (source_root or HERE).resolve(strict=False)
    in_runtime_subdir = src_root.name.lower() == MCP_RUNTIME_SUBDIR.lower()

    ws_sec = disk.get("workspace") or {}
    existing_dir = str(ws_sec.get("default_dir") or ws_sec.get("root") or "").strip()
    already_init = bool(ws_sec.get("initialized", False))
    if (already_init or existing_dir) and not requested_workspace and not use_desktop_workspace:
        fallback_ws = str(_default_clean_workspace_dir(src_root))
        return {
            "initialized_now": False,
            "workspace_dir": existing_dir or fallback_ws,
            "copied_files": [],
        }

    desktop_base = desktop_dir or get_windows_desktop()
    default_desktop_ws = desktop_base / f"{MCP_RUNTIME_SUBDIR}-workspace"
    gui_allowed = (
        (bool(interactive) and bool(use_gui) and IS_WINDOWS)
        if allow_gui is None
        else (bool(allow_gui) and bool(use_gui) and IS_WINDOWS)
    )

    chosen: Path | None = None
    source_mode = "outer_clean_dir"
    if requested_workspace and requested_workspace.strip():
        chosen = Path(os.path.expanduser(os.path.expandvars(requested_workspace.strip())))
        source_mode = "cli_argument"
    elif use_desktop_workspace:
        chosen = default_desktop_ws
        source_mode = "desktop_flag"
    else:
        gui_tried = False
        if gui_allowed:
            gui_tried = True
            picker_title = (
                f"{MCP_RUNTIME_SUBDIR} 首次运行：请选择工作区目录（取消则留在当前外层目录）"
                if in_runtime_subdir
                else f"{MCP_RUNTIME_SUBDIR} 首次运行：请选择工作区目录（点取消将中止初始化，不会自动建桌面目录）"
            )
            chosen = _pick_folder_winforms(picker_title, desktop_base)
            if chosen is not None:
                source_mode = "gui_picker"
        if chosen is None and interactive and not gui_tried:
            prompt_msg = (
                f"[{MCP_RUNTIME_SUBDIR} 首次运行] 请输入工作区路径（直接回车将留在当前外层干净目录 {src_root.parent}）："
                if in_runtime_subdir
                else f"[{MCP_RUNTIME_SUBDIR} 首次运行] 请输入工作区路径（例 D:\\MyWorkspace；直接回车将取消初始化）："
            )
            try:
                raw_in = input(prompt_msg).strip()
            except (EOFError, KeyboardInterrupt):
                raw_in = ""
            if raw_in:
                chosen = Path(os.path.expanduser(os.path.expandvars(raw_in)))
                source_mode = "console_input"

    if chosen is None:
        if in_runtime_subdir:
            chosen = src_root.parent
            source_mode = "outer_clean_dir"
        else:
            raise WorkspaceSelectionCancelled(
                "未选择工作区（已取消），未创建桌面默认目录或复制任何文件。"
                "请重新运行并选择文件夹，或显式传 --workspace \"<路径>\" / --use-desktop-workspace。"
            )

    ws_dir = chosen.resolve(strict=False)
    ws_dir.mkdir(parents=True, exist_ok=True)
    mcp_dir = _resolve_mcp_runtime_dir(ws_dir)
    mcp_dir.mkdir(parents=True, exist_ok=True)
    copied = copy_all_assets_to_workspace(src_root, mcp_dir)

    def apply_ws(cfg_obj: dict[str, Any]) -> None:
        w = cfg_obj.setdefault("workspace", {})
        w["initialized"] = True
        w["default_dir"] = str(ws_dir)
        w["root"] = str(ws_dir)
        cfg_obj.setdefault("log", {})["file"] = ""

    updated_disk = _sync_config_file(config_path, apply_ws)
    ws_cfg_path = mcp_dir / "config.json"
    if ws_cfg_path.resolve(strict=False) != config_path.resolve(strict=False):
        def copy_with_auth(cfg_obj: dict[str, Any]) -> None:
            apply_ws(cfg_obj)
            tok_val = str((updated_disk.get("auth") or {}).get("token") or "").strip()
            if tok_val and not is_placeholder_token(tok_val):
                cfg_obj.setdefault("auth", {})["token"] = tok_val
                cfg_obj["auth"]["enabled"] = bool(updated_disk["auth"].get("enabled", True))
        _sync_config_file(ws_cfg_path, copy_with_auth)

    return {
        "initialized_now": True,
        "mode": source_mode,
        "workspace_dir": str(ws_dir),
        "mcp_dir": str(mcp_dir),
        "copied_count": len(copied),
        "copied_files": copied,
    }


def issue_local_token(config_path: Path, rotate: bool = False) -> dict[str, Any]:
    """在连接 Google 服务前，于本机派发并持久化鉴权 token（pch_...）。"""
    disk: dict[str, Any] = {}
    if config_path.is_file():
        with open(config_path, "r", encoding="utf-8-sig") as fh:
            disk = json.load(fh)

    auth_sec = disk.get("auth") or {}
    existing = str(auth_sec.get("token") or "").strip()
    if existing and not is_placeholder_token(existing) and not rotate:
        return {
            "issued": False,
            "already_configured": True,
            "masked_token": mask_token(existing),
            "config_path": str(config_path),
        }

    new_token = "pch_" + secrets.token_urlsafe(24)

    def set_tok(cfg_obj: dict[str, Any]) -> None:
        a = cfg_obj.setdefault("auth", {})
        a["enabled"] = True
        a["token"] = new_token

    updated = _sync_config_file(config_path, set_tok)
    ws_sec = updated.get("workspace") or {}
    ws_dir_str = str(ws_sec.get("default_dir") or ws_sec.get("root") or "").strip()
    for ws_cfg_path in _resolve_synced_config_paths(config_path, ws_dir_str):
        _sync_config_file(ws_cfg_path, set_tok)

    if rotate:
        oauth_candidates = [config_path.parent / ".oauth_state.json", config_path.parent / "logs" / "oauth_state.json"]
        if ws_dir_str:
            rt_dir = _resolve_mcp_runtime_dir(Path(ws_dir_str))
            oauth_candidates.extend([rt_dir / ".oauth_state.json", rt_dir / "logs" / "oauth_state.json"])
        for oauth_state in oauth_candidates:
            if oauth_state.is_file():
                try:
                    state = json.loads(oauth_state.read_text(encoding="utf-8"))
                    state["tokens"] = {}
                    state["refresh_tokens"] = {}
                    tmp_state = oauth_state.with_suffix(".tmp")
                    tmp_state.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp_state.replace(oauth_state)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("failed clearing old oauth state during rotation: %s", exc)

    return {
        "issued": True,
        "rotated": bool(existing and not is_placeholder_token(existing)),
        "token": new_token,
        "masked_token": mask_token(new_token),
        "config_path": str(config_path),
    }


def _is_private_or_loopback_host(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if not h:
        return True
    if h in ("localhost", "ip6-localhost") or h.endswith((".local", ".lan", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast)
    except ValueError:
        return False


def _probe_edis_family(host: str, port: int, family: str, timeout_sec: float = 8.0) -> dict[str, Any]:
    payload = json.dumps({"target": host, "port": int(port), "family": family}).encode("utf-8")
    req = urllib.request.Request(
        "https://at.edisglobal.com/api/v1/port",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        st = str(data.get("status") or "").lower()
        if st == "open":
            return {
                "state": "open",
                "provider": "edisglobal",
                "family": family,
                "resolved": data.get("resolved"),
                "connect_ms": data.get("connectTimeMs"),
                "source": data.get("source"),
            }
        if st in ("closed", "timeout", "filtered", "unreachable"):
            return {
                "state": "timeout" if st == "timeout" else "closed",
                "provider": "edisglobal",
                "family": family,
                "resolved": data.get("resolved"),
                "detail": st,
                "source": data.get("source"),
            }
        return {"state": "api_error", "provider": "edisglobal", "family": family, "detail": st or "unknown"}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        if exc.code == 400 and ("family_unavailable" in body or "resolve" in body.lower() or "nxdomain" in body.lower()):
            return {"state": "dns_missing", "provider": "edisglobal", "family": family, "detail": body.strip()}
        return {"state": "api_error", "provider": "edisglobal", "family": family, "detail": f"HTTP {exc.code}: {body[:120]}"}
    except Exception as exc:  # noqa: BLE001
        return {"state": "api_error", "provider": "edisglobal", "family": family, "detail": str(exc)}


def _probe_globalping_family(host: str, port: int, scheme: str, family: str, timeout_sec: float = 12.0) -> dict[str, Any]:
    ip_ver = 6 if family == "6" else 4
    proto = "HTTPS" if (scheme or "").lower() == "https" else "HTTP"
    payload = json.dumps({
        "type": "http",
        "target": host,
        "locations": [{"continent": "NA", "limit": 1}, {"continent": "EU", "limit": 1}, {"continent": "AS", "limit": 1}],
        "measurementOptions": {
            "protocol": proto,
            "port": int(port),
            "request": {"path": "/health", "method": "GET"},
            "ipVersion": ip_ver,
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.globalping.io/v1/measurements",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=min(8.0, timeout_sec)) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        mid = meta.get("id")
        if not mid:
            return {"state": "api_error", "provider": "globalping", "family": family, "detail": "no measurement id"}
    except Exception as exc:  # noqa: BLE001
        return {"state": "api_error", "provider": "globalping", "family": family, "detail": str(exc)}

    deadline = time.monotonic() + max(4.0, timeout_sec)
    last_res = None
    while time.monotonic() < deadline:
        time.sleep(0.9)
        try:
            r2 = urllib.request.Request(
                f"https://api.globalping.io/v1/measurements/{mid}",
                headers={"User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}"},
            )
            with urllib.request.urlopen(r2, timeout=6.0) as resp2:
                last_res = json.loads(resp2.read().decode("utf-8"))
            if last_res.get("status") != "in-progress":
                break
        except Exception as exc:  # noqa: BLE001
            return {"state": "api_error", "provider": "globalping", "family": family, "detail": str(exc)}

    results = (last_res or {}).get("results") or []
    if not results:
        return {"state": "api_error", "provider": "globalping", "family": family, "detail": "empty results"}

    states: list[str] = []
    details: list[str] = []
    for item in results:
        res_obj = item.get("result") or {}
        code = res_obj.get("statusCode")
        raw = str(res_obj.get("rawOutput") or "")
        if isinstance(code, int) and code > 0:
            return {"state": "open", "provider": "globalping", "family": family, "detail": f"HTTP {code}"}
        upper = raw.upper()
        if any(tok in upper for tok in ("SELF_SIGNED", "UNABLE_TO_VERIFY", "CERT_", "TLS", "SSL")):
            if "ECONNREFUSED" not in upper and "ETIMEDOUT" not in upper:
                return {"state": "open", "provider": "globalping", "family": family, "detail": "TCP+TLS reached"}
        if "ENOTFOUND" in upper or "EAI_NONAME" in upper or "NO AAAA" in upper or "NO A RECORD" in upper:
            states.append("dns_missing")
        elif "ETIMEDOUT" in upper:
            states.append("timeout")
        elif "ECONNREFUSED" in upper or "EHOSTUNREACH" in upper or "ENETUNREACH" in upper:
            states.append("closed")
        else:
            states.append("api_error")
        if raw:
            details.append(raw.strip().splitlines()[0][:100])

    if "closed" in states:
        return {"state": "closed", "provider": "globalping", "family": family, "detail": "; ".join(details[:2])}
    if "timeout" in states:
        return {"state": "timeout", "provider": "globalping", "family": family, "detail": "; ".join(details[:2])}
    if states and all(s == "dns_missing" for s in states):
        return {"state": "dns_missing", "provider": "globalping", "family": family, "detail": "; ".join(details[:2])}
    return {"state": "api_error", "provider": "globalping", "family": family, "detail": "; ".join(details[:2]) or "inconclusive"}


def verify_public_tcp_reachability(
    public_base_url: str,
    *,
    probe_fn: Any = None,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    """从外网在线探测双栈（IPv6 + IPv4）TCP 可达性。"""
    raw = str(public_base_url or "").strip()
    if not raw:
        return {"status": "skipped", "reason": "empty_url"}
    parsed = urllib.parse.urlsplit(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").strip()
    if not host:
        return {"status": "skipped", "reason": "invalid_url", "url": raw}
    scheme = (parsed.scheme or "https").lower()
    port = parsed.port or (443 if scheme == "https" else 80)

    if _is_private_or_loopback_host(host):
        return {"status": "skipped", "reason": "private_or_loopback_host", "host": host, "port": port}

    def run_dual(fn: Any) -> dict[str, Any]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f6 = pool.submit(fn, host, port, "6")
            f4 = pool.submit(fn, host, port, "4")
            return {"ipv6": f6.result(), "ipv4": f4.result()}

    if probe_fn is not None:
        fam_res = run_dual(probe_fn)
    else:
        fam_res = run_dual(lambda h, p, fam: _probe_edis_family(h, p, fam, timeout_sec=min(8.0, timeout_sec)))
        if all((fam_res[k] or {}).get("state") == "api_error" for k in ("ipv6", "ipv4")):
            fam_res = run_dual(lambda h, p, fam: _probe_globalping_family(h, p, scheme, fam, timeout_sec=timeout_sec))

    s6 = str((fam_res["ipv6"] or {}).get("state") or "api_error")
    s4 = str((fam_res["ipv4"] or {}).get("state") or "api_error")
    open_families = [name for name, st in (("IPv6", s6), ("IPv4", s4)) if st == "open"]
    if open_families:
        return {"status": "reachable", "host": host, "port": port, "reachable_families": open_families, "families": fam_res}
    if s6 in ("closed", "timeout") or s4 in ("closed", "timeout") or (s6 == "dns_missing" and s4 == "dns_missing"):
        return {"status": "unreachable", "host": host, "port": port, "reachable_families": [], "families": fam_res}
    return {"status": "unavailable", "host": host, "port": port, "reachable_families": [], "families": fam_res}


# ---------------------------------------------------------------------------
# Config Loading & Helpers
# ---------------------------------------------------------------------------

def deep_merge(base: dict[str, Any], override: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def parse_listen_config(cfg: dict[str, Any]) -> tuple[str, int, int]:
    listen = cfg.get("listen")
    if isinstance(listen, str):
        host, _, port_s = listen.rpartition(":")
        return (host or "0.0.0.0"), int(port_s or 15673), 30
    if isinstance(listen, int):
        return "0.0.0.0", int(listen), 30
    if isinstance(listen, dict):
        host = str(listen.get("host") or "0.0.0.0").strip() or "0.0.0.0"
        port = int(listen.get("port") or 15673)
        retry = int(listen.get("bind_retry_sec") or 30)
        return host, port, retry
    return "0.0.0.0", 15673, 30


def load_or_init_config(
    config_path: Path | str | None = None,
    *,
    host_override: str | None = None,
    port_override: int | None = None,
    workspace_override: str | None = None,
    token_override: str | None = None,
    public_url_override: str | None = None,
    persist_generated_token: bool = False,
    auto_generate_token: bool = True,
) -> tuple[dict[str, Any], Path]:
    cfg_path = Path(config_path).resolve() if config_path else (HERE / "config.json")
    cfg_base = cfg_path.parent
    disk: dict[str, Any] = {}
    if cfg_path.is_file():
        with open(cfg_path, "r", encoding="utf-8-sig") as fh:
            disk = json.load(fh)

    cfg = deep_merge(DEFAULT_CONFIG, disk)
    if isinstance(cfg.get("listen"), str):
        h, p, r = parse_listen_config(cfg)
        cfg["listen"] = {"host": h, "port": p, "bind_retry_sec": r}

    if host_override:
        cfg.setdefault("listen", {})["host"] = str(host_override).strip()
    if port_override is not None:
        cfg.setdefault("listen", {})["port"] = int(port_override)
    if workspace_override:
        resolved_ws = str(Path(workspace_override).resolve())
        cfg.setdefault("workspace", {})["default_dir"] = resolved_ws
        cfg["workspace"]["root"] = resolved_ws
    if token_override:
        cfg.setdefault("auth", {})["token"] = str(token_override).strip()
    if public_url_override:
        cfg.setdefault("oauth", {})["public_base_url"] = str(public_url_override).strip().rstrip("/")

    ws_sec = cfg.setdefault("workspace", {})
    raw_def = str(ws_sec.get("default_dir") or "").strip()
    raw_root = str(ws_sec.get("root") or "").strip()
    existing_cfg_ws = ""
    for cand in (raw_def, raw_root):
        if cand and Path(cand).expanduser().is_dir():
            existing_cfg_ws = cand
            break
    if existing_cfg_ws:
        ws_sec["initialized"] = True
        ws_root = existing_cfg_ws
    else:
        ws_root = raw_def or raw_root
    if not ws_root:
        ws_root = str(_default_clean_workspace_dir(cfg_base))
    resolved_root = str(Path(ws_root).expanduser().resolve())
    ws_sec["default_dir"] = resolved_root
    ws_sec["root"] = resolved_root

    if not str((cfg.get("log") or {}).get("file") or "").strip():
        cfg.setdefault("log", {})["file"] = str(cfg_base / "logs" / "server.log")

    auth_sec = cfg.setdefault("auth", {})
    if auto_generate_token and auth_sec.get("enabled", True) and is_placeholder_token(auth_sec.get("token")):
        new_tok = generate_strong_local_token()
        auth_sec["token"] = new_tok
        if persist_generated_token:
            try:
                disk_out = deep_merge(cfg, {}) if not disk else dict(disk)
                disk_out.setdefault("auth", {})["token"] = new_tok
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cfg_path.with_name(f"{cfg_path.name}.tmp.{uuid.uuid4().hex[:8]}")
                tmp.write_text(json.dumps(disk_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                tmp.replace(cfg_path)
            except OSError as exc:
                LOG.warning("failed persisting auto-generated token to %s: %s", cfg_path, exc)

    return cfg, cfg_path


def setup_logging(cfg: dict[str, Any], base_dir: Path = HERE) -> None:
    log_cfg = cfg.get("log") or {}
    level = getattr(logging, str(log_cfg.get("level") or "INFO").upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    raw_file = str(log_cfg.get("file") or "").strip()
    if raw_file:
        lf = Path(raw_file)
        log_path = lf if lf.is_absolute() else (base_dir / lf)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
        except OSError:
            pass
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
        force=True,
    )


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 MCP Protocol Core
# ---------------------------------------------------------------------------

class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


_MSYS_IGNORE_RE = re.compile(r"^/([a-zA-Z])(?:/(.*))?$")
_ABS_DRIVE_IGNORE_RE = re.compile(r"^[a-zA-Z]:[\\/]")


def _normalize_ignore_entry(raw: str) -> str:
    """Normalize a user-provided directory name, glob, or relative/absolute path into an ignore pattern."""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if not s:
        return ""
    is_abs = bool(_ABS_DRIVE_IGNORE_RE.match(s) or _MSYS_IGNORE_RE.match(s) or s.startswith("\\\\") or s.startswith("/"))
    norm_sep = s.replace("\\", "/").rstrip("/")
    if not norm_sep:
        return ""
    if is_abs:
        norm_sep = norm_sep.rsplit("/", 1)[-1].strip()
    else:
        while norm_sep.startswith("./"):
            norm_sep = norm_sep[2:]
        norm_sep = norm_sep.strip("/")
    if norm_sep in ("", ".", ".."):
        return ""
    return norm_sep


class HarnessMcpCore:
    """JSON-RPC 2.0 MCP protocol dispatcher backed by `HarnessOrchestrator`."""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        orchestrator: HarnessOrchestrator | None = None,
        bridge: BridgeLiteManager | None = None,
        start_monitor: bool = True,
        state_dir: Path | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.started = time.time()
        self.stats: dict[str, Any] = {"requests": 0, "tool_calls": {}}
        self.lock = threading.Lock()

        eff_state_dir = (
            Path(state_dir).resolve(strict=False)
            if state_dir is not None
            else (Path(config_path).resolve(strict=False).parent if config_path is not None else HERE)
        )
        self.config_path: Path | None = (
            Path(config_path).resolve(strict=False)
            if config_path is not None
            else (eff_state_dir / "config.json" if state_dir is not None else None)
        )

        host, port, _ = parse_listen_config(cfg)
        loopback_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        server_base_url = f"http://{loopback_host}:{port}"
        local_tok = str((cfg.get("auth") or {}).get("token") or "").strip()
        ws_root = Path(str((cfg.get("workspace") or {}).get("root") or HERE.parent)).resolve()

        self.bridge = bridge if bridge is not None else BridgeLiteManager()
        self.workspaces = WorkspaceBindingManager(
            ws_root,
            store_path=eff_state_dir / ".harness_workspaces.json",
            folder_picker=_pick_folder_winforms if IS_WINDOWS else None,
        )
        self.rules = WorkspaceRulesManager(
            cfg,
            ws_root,
            store_path=eff_state_dir / ".harness_workspace_rules.json",
        )
        self.ledger = SessionLedgerManager(cfg)
        self.bridge.set_workspace_manager(self.workspaces)
        self.bridge.set_rules_manager(self.rules)
        self.bridge.set_ledger_manager(self.ledger)

        self.orchestrator = orchestrator or HarnessOrchestrator(
            workspace=ws_root,
            cfg=cfg,
            bridge=self.bridge,
            server_base_url=server_base_url,
            local_token=local_tok,
            start_monitor=start_monitor,
        )

    def _effective_ignored_dirs(self) -> list[str]:
        raw = (self.cfg.get("workspace") or {}).get("ignored_dirs") or []
        return [str(x).strip() for x in raw if str(x).strip()]

    def get_ignored_dirs_snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "ignored_dirs": self._effective_ignored_dirs(),
            "default_ignored": sorted(set(DEFAULT_IGNORE_DIRS) | set(DEFAULT_IGNORE_REL_DIRS)),
            "default_workspace": str(self.workspaces.default_dir),
        }

    def persist_ignored_dirs(self, entries: list[str]) -> list[str]:
        builtin_low = {d.lower() for d in DEFAULT_IGNORE_DIRS} | {
            r.strip().replace("\\", "/").strip("/").lower() for r in DEFAULT_IGNORE_REL_DIRS
        }
        clean: list[str] = []
        seen: set[str] = set()
        for raw in entries or ():
            norm = _normalize_ignore_entry(raw)
            if not norm:
                continue
            key = norm.lower()
            if key in builtin_low or key in seen:
                continue
            seen.add(key)
            clean.append(norm)

        self.cfg.setdefault("workspace", {})["ignored_dirs"] = list(clean)
        self.orchestrator.extra_ignore_dirs = list(clean)
        if getattr(self.orchestrator, "readonly", None) is not None:
            self.orchestrator.readonly.ignore_dirs = set(DEFAULT_IGNORE_DIRS) | set(clean)

        cfg_file = getattr(self, "config_path", None)
        if cfg_file is not None:
            def update_ign(obj: dict[str, Any]) -> None:
                obj.setdefault("workspace", {})["ignored_dirs"] = list(clean)
            try:
                _sync_config_file(Path(cfg_file), update_ign)
            except OSError as exc:
                LOG.warning("failed persisting ignored_dirs to %s: %s", cfg_file, exc)
        return clean

    def add_ignored_dirs(self, entries: list[str]) -> list[str]:
        cur = self._effective_ignored_dirs()
        return self.persist_ignored_dirs(cur + list(entries or ()))

    def remove_ignored_dir(self, target: str) -> list[str]:
        norm = _normalize_ignore_entry(target)
        key = norm.lower() if norm else str(target or "").strip().lower()
        cur = [x for x in self._effective_ignored_dirs() if x.lower() != key]
        return self.persist_ignored_dirs(cur)

    def close(self) -> None:
        self.orchestrator.close()

    def process_payload(
        self,
        payload: Any,
        mcp_session_id: str | None = None,
    ) -> tuple[int, Any]:
        with self.lock:
            self.stats["requests"] += 1
        if isinstance(payload, list):
            if not payload:
                return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Empty batch"}}
            responses = []
            for item in payload:
                resp = self._process_one(item, mcp_session_id=mcp_session_id)
                if resp is not None:
                    responses.append(resp)
            return (200, responses) if responses else (202, None)
        resp = self._process_one(payload, mcp_session_id=mcp_session_id)
        return (200, resp) if resp is not None else (202, None)

    def _process_one(self, msg: Any, mcp_session_id: str | None = None) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        msg_id = msg.get("id")
        method = msg.get("method")
        is_notification = "id" not in msg
        if not isinstance(method, str):
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }
        try:
            result = self.handle(method, msg.get("params"), mcp_session_id=mcp_session_id)
        except JsonRpcError as exc:
            if is_notification:
                return None
            err: dict[str, Any] = {"code": exc.code, "message": exc.message}
            if exc.data is not None:
                err["data"] = exc.data
            return {"jsonrpc": "2.0", "id": msg_id, "error": err}
        except Exception as exc:  # noqa: BLE001
            LOG.error("internal error in %s: %s\n%s", method, exc, traceback.format_exc())
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}}

        if is_notification or result is None:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def handle(self, method: str, params: dict[str, Any] | None, mcp_session_id: str | None = None) -> Any:  # noqa: ARG002
        params = params or {}
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "pc-harness-mcp: Master-Worker orchestration MCP server. "
                    "Call `harness_bootstrap` at session start to probe local worker tracks, inspect `worker_roster`, and read the Architect Contract. "
                    "Use `list_dir`/`find_files`/`grep_search`/`read_file` for read-only inspection, `harness_dispatch` or `harness_dispatch_batch` to "
                    "assign coding work to local workers (then STOP your turn immediately and wait for browser bridge wakeup), "
                    "`harness_audit` to inspect objective snapshot-based diffs, and `harness_resolve` to approve/rework/abort/answer. "
                    "Use `session_ledger` (`append` / `update_snapshot` / `get`) to maintain a compact per-session anti-compaction working ledger "
                    "(.mcp_sessions/<cid>.md); when `<session_ledger_head>` appears at the tail of tool outputs, check `rev`/`recent_keys`—"
                    "skip reading if memory matches, or call `session_ledger(action='get')` immediately if background compaction caused drift."
                ),
            }
        if method == "ping":
            return {}
        if method in (
            "notifications/initialized",
            "notifications/cancelled",
            "notifications/roots/list_changed",
        ):
            return None
        if method == "tools/list":
            tools = list(self.orchestrator.list_tools())
            if self.ledger.enabled:
                tools.append(SESSION_LEDGER_TOOL_DEF)
            return {"tools": tools}
        if method == "tools/call":
            if not isinstance(params, dict):
                raise JsonRpcError(-32602, "params must be an object")
            name = str(params.get("name") or "").strip()
            arguments = params.get("arguments") or {}
            if not name:
                raise JsonRpcError(-32602, "tool name is required")
            if not isinstance(arguments, dict):
                raise JsonRpcError(-32602, "arguments must be an object")
            with self.lock:
                self.stats["tool_calls"][name] = self.stats["tool_calls"].get(name, 0) + 1

            caller_ctx = self.bridge.resolve_caller_context()
            eff_ws = self.workspaces.resolve_active_dir(caller_ctx)
            session_key = WorkspaceRulesManager.resolve_session_key(caller_ctx, mcp_session_id)

            if name == "session_ledger" and self.ledger.enabled:
                result = self.ledger.call_tool(
                    arguments,
                    active_ws=eff_ws,
                    cid=caller_ctx.get("conversation_id"),
                    tab_id=caller_ctx.get("tab_id"),
                    mcp_session_id=mcp_session_id,
                )
            elif self.orchestrator.readonly.has_tool(name):
                try:
                    result = self.orchestrator.call_tool(name, arguments, workspace_override=eff_ws)
                except TypeError:
                    result = self.orchestrator.call_tool(name, arguments)
            elif name in ("harness_bootstrap", "harness_dispatch", "harness_dispatch_batch"):
                if eff_ws.resolve() != self.orchestrator.workspace.resolve():
                    active_h = self.orchestrator.get_active_harness()
                    if active_h is None:
                        self.orchestrator.set_workspace(eff_ws)
                        result = self.orchestrator.call_tool(name, arguments)
                    elif name in ("harness_dispatch", "harness_dispatch_batch"):
                        result = {
                            "content": [{
                                "type": "text",
                                "text": json.dumps({
                                    "ok": False,
                                    "error": "active_harness_in_other_workspace",
                                    "active_workspace": str(self.orchestrator.workspace),
                                    "target_workspace": str(eff_ws),
                                    "active_harness": active_h,
                                    "message": (
                                        f"当前工作区 ({self.orchestrator.workspace}) 仍有未结清的活跃工单 "
                                        f"({active_h.get('tag') or active_h.get('batch_id')})，"
                                        f"请先调用 harness_resolve 收口后再切换到新工作区 ({eff_ws}) 派单。"
                                    ),
                                }, ensure_ascii=False, indent=2),
                            }],
                            "isError": True,
                        }
                    else:
                        result = self.orchestrator.call_tool(name, arguments)
                else:
                    result = self.orchestrator.call_tool(name, arguments)
            else:
                result = self.orchestrator.call_tool(name, arguments)

            if isinstance(result, dict) and isinstance(result.get("content"), list):
                out_chars = sum(
                    len(item.get("text") or "")
                    for item in result["content"]
                    if isinstance(item, dict) and item.get("type") == "text"
                )
                extra_blocks: list[str] = []
                inj = self.rules.maybe_build_injection(
                    session_key=session_key,
                    cid=caller_ctx.get("conversation_id"),
                    tab_id=caller_ctx.get("tab_id"),
                    output_chars=out_chars,
                    default_rules_dir=eff_ws,
                )
                if inj:
                    extra_blocks.append(inj["text"])
                    if inj.get("reason") != "rules_removed":
                        proto_block = self.ledger.build_rules_protocol_block(
                            active_ws=eff_ws,
                            cid=caller_ctx.get("conversation_id"),
                            tab_id=caller_ctx.get("tab_id"),
                            mcp_session_id=mcp_session_id,
                        )
                        if proto_block:
                            extra_blocks.append(proto_block)

                is_ledger_write = (
                    name == "session_ledger"
                    and str(arguments.get("action") or "").strip().lower() in ("append", "update_snapshot")
                )
                sentinel = self.ledger.maybe_build_sentinel(
                    session_key=session_key,
                    active_ws=eff_ws,
                    cid=caller_ctx.get("conversation_id"),
                    tab_id=caller_ctx.get("tab_id"),
                    mcp_session_id=mcp_session_id,
                    is_self_write=is_ledger_write,
                    output_chars=out_chars,
                )
                if sentinel:
                    extra_blocks.append(sentinel["text"])

                if extra_blocks:
                    result = dict(result)
                    content_list = list(result["content"])
                    content_list.append({"type": "text", "text": "\n\n".join(extra_blocks)})
                    result["content"] = content_list
            return result
        if method in ("resources/list", "resources/templates/list"):
            return {"resources": [], "resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        if method == "logging/setLevel":
            return {}
        if method == "completion/complete":
            return {"completion": {"values": [], "total": 0, "hasMore": False}}
        raise JsonRpcError(-32601, f"Method not found: {method}")


# ---------------------------------------------------------------------------
# SSE Session & Threading HTTP Server
# ---------------------------------------------------------------------------

class SseSession:
    def __init__(self, sid: str, core: HarnessMcpCore) -> None:
        self.sid = sid
        self.core = core
        self.inbox: queue.Queue[str | None] = queue.Queue()
        self.outbox: queue.Queue[Any] = queue.Queue()
        self.closed = False
        self.worker = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.worker.start()

    def _run(self) -> None:
        while not self.closed:
            item = self.inbox.get()
            if item is None:
                continue
            try:
                payload = json.loads(item)
            except json.JSONDecodeError:
                self.outbox.put({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            _, resp = self.core.process_payload(payload, mcp_session_id=self.sid)
            if resp is not None:
                self.outbox.put(resp)


class HarnessHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        core: HarnessMcpCore,
        cfg: dict[str, Any],
        oauth_state_dir: Path | None = None,
    ) -> None:
        self.cfg = cfg
        super().__init__(server_address, handler_cls)
        self.core = core
        self.oauth = OAuthServer(cfg, state_dir=oauth_state_dir or HERE)
        # Keep local server_base_url aligned if bound to ephemeral port 0 in tests
        actual_host, actual_port = self.server_address[:2]
        loop_host = "127.0.0.1" if actual_host in ("0.0.0.0", "::", "") else actual_host
        if hasattr(self.core.orchestrator.drivers, "server_base_url"):
            self.core.orchestrator.drivers.server_base_url = f"http://{loop_host}:{actual_port}"
        self.sse_sessions: dict[str, SseSession] = {}
        self.sse_lock = threading.Lock()

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc_type, _, _ = sys.exc_info()
        if exc_type in (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            LOG.debug("client %s disconnected early (%s)", client_address, exc_type.__name__)
            return
        super().handle_error(request, client_address)

    def server_close(self) -> None:
        try:
            orch = getattr(self.core, "orchestrator", None)
            if orch is not None and hasattr(orch, "close"):
                orch.close()
            if hasattr(self.core, "close"):
                self.core.close()
        finally:
            super().server_close()


class HarnessRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"{SERVER_NAME}/{SERVER_VERSION}"
    server: HarnessHTTPServer

    _QUIET_PATHS = frozenset({
        "/bridge/session",
        "/bridge/heartbeat",
        "/bridge/tasks",
        "/worker/wait_poll",
        "/worker/heartbeat",
    })

    def _client_ip(self) -> str:
        return str(self.client_address[0])

    def _query_string(self) -> str:
        return urllib.parse.urlsplit(self.path).query

    def _query_dict(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(self._query_string())

    def _guard_mcp(self) -> bool:
        if verify_mcp_request(self.headers, self._query_string(), oauth_server=self.server.oauth):
            return True
        meta_url = (
            f"{self.server.oauth.resolve_base_url(self.headers, self.server.server_address[:2])}"
            "/.well-known/oauth-protected-resource"
        )
        self._drain_request_body()
        self.close_connection = True
        self._respond_json(
            401,
            {"error": "unauthorized", "error_description": "missing or invalid token"},
            {
                "WWW-Authenticate": f'Bearer realm="{SERVER_NAME}", resource_metadata="{meta_url}"',
                "Connection": "close",
            },
        )
        return False

    def _guard_local_admin(self) -> bool:
        if verify_local_admin(self.headers, self._query_string(), oauth_server=self.server.oauth):
            return True
        is_oauth_caller = verify_mcp_request(self.headers, self._query_string(), oauth_server=self.server.oauth)
        self._drain_request_body()
        self.close_connection = True
        self._respond_json(
            403 if is_oauth_caller else 401,
            {
                "error": "local_admin_token_required",
                "error_description": "Local /bridge/* and /worker/* endpoints strictly require local auth.token and reject remote OAuth tokens.",
            },
            {"Connection": "close"},
        )
        return False

    def _drain_request_body(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        remaining = max(0, length)
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(remaining, 65536))
            except (OSError, ValueError):
                break
            if not chunk:
                break
            remaining -= len(chunk)

    def _read_body(self) -> bytes:
        transfer = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer:
            return self._read_chunked_body()
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        if length > 20 * 1024 * 1024:
            raise ValueError("request body too large")
        return self.rfile.read(length)

    def _read_chunked_body(self) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            size = int(line.split(b";")[0], 16)
            if size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += size
            if total > 20 * 1024 * 1024:
                raise ValueError("chunked body too large")
            data = self.rfile.read(size)
            chunks.append(data)
            self.rfile.read(2)
        return b"".join(chunks)

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(data, dict):
            raise ValueError("JSON object expected")
        return data

    def _parse_form(self) -> dict[str, Any]:
        raw = self._read_body().decode("utf-8", "replace")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            data = json.loads(raw or "{}")
            return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}
        return {k: v[0] if v else "" for k, v in urllib.parse.parse_qs(raw).items()}

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _respond_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()

    def _respond_text(
        self,
        status: int,
        text: str,
        content_type: str = "text/plain; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()

    def _sse_headers(self, status: int = 200, session_id: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._cors_headers()
        if session_id:
            self.send_header("Mcp-Session-Id", session_id)
        self.end_headers()
        self.wfile.flush()

    def _sse_send(self, obj: Any) -> None:
        data = json.dumps(obj, ensure_ascii=False)
        self.wfile.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _sse_ping(self) -> None:
        self.wfile.write(b": ping\n\n")
        self.wfile.flush()

    @staticmethod
    def _wellknown_kind(path: str) -> str | None:
        for kind in ("oauth-protected-resource", "oauth-authorization-server", "openid-configuration"):
            if f"/.well-known/{kind}" in path:
                return kind
        return None

    # ------------------------------------------------------------------
    # HTTP Verb Dispatchers
    # ------------------------------------------------------------------

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/healthz", "/health"):
            self._respond_json(200, {"ok": True})
            return
        if path == "/mcp":
            if verify_mcp_request(self.headers, self._query_string(), oauth_server=self.server.oauth):
                self.send_response(200)
            else:
                meta = (
                    f"{self.server.oauth.resolve_base_url(self.headers, self.server.server_address[:2])}"
                    "/.well-known/oauth-protected-resource"
                )
                self.send_response(401)
                self.send_header("WWW-Authenticate", f'Bearer realm="{SERVER_NAME}", resource_metadata="{meta}"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self) -> None:
        if not self._guard_mcp():
            return
        path = self.path.split("?", 1)[0]
        if path == "/mcp":
            self.send_response(204)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._respond_json(404, {"error": "not found"})

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        wk = self._wellknown_kind(path)
        if wk == "oauth-protected-resource":
            meta = self.server.oauth.protected_resource_metadata(self.headers, self.server.server_address[:2])
            self._respond_json(200, meta)
            return
        if wk in ("oauth-authorization-server", "openid-configuration"):
            meta = self.server.oauth.auth_server_metadata(self.headers, self.server.server_address[:2])
            self._respond_json(200, meta)
            return

        if path == "/authorize":
            params = {k: v[0] for k, v in self._query_dict().items() if v}
            status, html_body = self.server.oauth.render_authorize_page(
                params,
                workspace_root=str(self.server.core.orchestrator.workspace),
            )
            self._respond_text(status, html_body, "text/html; charset=utf-8")
            return

        if path in ("/healthz", "/health"):
            if (self.server.cfg.get("auth") or {}).get("health_requires_auth", False):
                if not self._guard_mcp():
                    return
            orch = self.server.core.orchestrator
            self._respond_json(200, {
                "ok": True,
                "server": SERVER_NAME,
                "version": SERVER_VERSION,
                "uptime_sec": round(time.time() - self.server.core.started, 1),
                "listen": list(self.server.server_address[:2]),
                "workspace": str(orch.workspace),
                "tools": [t["name"] for t in orch.list_tools()],
                "active_harness": orch.get_active_harness(),
            })
            return

        if path.startswith("/bridge/"):
            if not self._guard_local_admin():
                return
            self._handle_bridge_get(path)
            return

        if path.startswith("/worker/"):
            if not self._guard_local_admin():
                return
            self._handle_worker_get(path)
            return

        if not self._guard_mcp():
            return
        if path in ("/", "/index.html"):
            self._respond_text(200, self._index_html(), "text/html; charset=utf-8")
            return
        if path == "/mcp":
            self.close_connection = True
            self._respond_json(
                405,
                {"error": "GET /mcp SSE stream is disabled; use POST /mcp"},
                {"Allow": "POST, DELETE, OPTIONS", "Connection": "close"},
            )
            return
        if path == "/sse":
            self._handle_sse_stream()
            return
        self._respond_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/register":
            try:
                payload = self._read_json_body()
                resp = self.server.oauth.register_client(payload)
            except (ValueError, json.JSONDecodeError) as exc:
                self._respond_json(400, {"error": "invalid_client_metadata", "error_description": str(exc)})
                return
            self._respond_json(201, resp)
            return

        if path in ("/authorize", "/authorize/confirm"):
            try:
                form = self._parse_form()
            except (ValueError, json.JSONDecodeError) as exc:
                self._respond_text(400, f"bad form: {exc}", "text/html; charset=utf-8")
                return
            status, headers, body = self.server.oauth.handle_authorize_submit(form)
            if status == 302:
                self.send_response(302)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._respond_text(status, body, "text/html; charset=utf-8")
            return

        if path == "/token":
            try:
                form = self._parse_form()
            except (ValueError, json.JSONDecodeError) as exc:
                self._respond_json(400, {"error": "invalid_request", "error_description": str(exc)})
                return
            status, body_obj = self.server.oauth.handle_token_request(form, self.headers)
            self._respond_json(status, body_obj)
            return

        if path.startswith("/bridge/"):
            if not self._guard_local_admin():
                return
            self._handle_bridge_post(path)
            return

        if path.startswith("/worker/"):
            if not self._guard_local_admin():
                return
            self._handle_worker_post(path)
            return

        if not self._guard_mcp():
            return
        if path == "/mcp":
            self._handle_mcp_post()
            return
        if path == "/messages":
            self._handle_legacy_message()
            return
        self._drain_request_body()
        self._respond_json(404, {"error": "not found"}, {"Connection": "close"})
        self.close_connection = True

    # ------------------------------------------------------------------
    # `/bridge/*` Handlers
    # ------------------------------------------------------------------

    def _handle_bridge_get(self, path: str) -> None:
        core = self.server.core
        bridge = core.bridge
        if path == "/bridge/status":
            self._respond_json(200, bridge.status_snapshot())
            return
        if path == "/bridge/workspaces":
            self._respond_json(200, core.workspaces.snapshot(bridge))
            return
        if path == "/bridge/rules":
            self._respond_json(200, core.rules.snapshot(bridge))
            return
        if path == "/bridge/ignored_dirs":
            self._respond_json(200, core.get_ignored_dirs_snapshot())
            return
        if path == "/bridge/public_url":
            oauth_cfg = core.cfg.get("oauth") or {}
            _, port_now, _ = parse_listen_config(core.cfg)
            self._respond_json(200, {
                "public_base_url": str(oauth_cfg.get("public_base_url") or "").strip(),
                "startup_tcp_check": bool(oauth_cfg.get("startup_tcp_check", False)),
                "listen_port": port_now,
            })
            return
        if path == "/bridge/tasks":
            qd = self._query_dict()
            tab_id = (qd.get("tab_id") or [""])[0].strip()
            cid = (qd.get("conversation_id") or [""])[0].strip() or None
            if not tab_id:
                self._respond_json(400, {"ok": False, "error": "tab_id is required"})
                return
            self._respond_json(200, bridge.poll_tasks(tab_id, cid))
            return
        if path in (
            "/bridge/gemini-local-mcp-bridge.user.js",
            "/bridge/pc-mcp-dual-bridge.user.js",
            "/bridge/pc-work-mcp-gemini.user.js",
        ):
            self._handle_bridge_userscript()
            return
        self._respond_json(404, {"ok": False, "error": "bridge endpoint not found"})

    def _handle_bridge_post(self, path: str) -> None:
        core = self.server.core
        bridge = core.bridge
        try:
            payload = self._read_json_body()
            if path in ("/bridge/session", "/bridge/heartbeat"):
                self._respond_json(200, bridge.register_session(payload))
                return
            if path == "/bridge/workspaces":
                self._handle_bridge_workspaces_post(payload)
                return
            if path == "/bridge/rules":
                self._handle_bridge_rules_post(payload)
                return
            if path == "/bridge/ignored_dirs":
                self._handle_bridge_ignored_dirs_post(payload)
                return
            if path == "/bridge/nudge_audit":
                self._respond_json(200, bridge.nudge_audit(payload))
                return
            if path == "/bridge/check_public_url":
                self._handle_bridge_check_public_url_post(payload)
                return
            if path == "/bridge/task_result":
                self._respond_json(200, bridge.report_task_result(payload))
                return
            if path.startswith("/bridge/tasks/") and path.endswith("/complete"):
                parts = [seg for seg in path.split("/") if seg]
                if len(parts) == 4:
                    self._respond_json(200, bridge.complete_task(parts[2], payload))
                    return
        except KeyError as exc:
            self._respond_json(404, {"ok": False, "error": str(exc)})
            return
        except (ValueError, json.JSONDecodeError) as exc:
            self._respond_json(400, {"ok": False, "error": str(exc)})
            return
        self._respond_json(404, {"ok": False, "error": "bridge endpoint not found"})

    def _handle_bridge_workspaces_post(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "bind").strip().lower()
        mgr = self.server.core.workspaces
        if action == "pick_folder":
            res = mgr.pick_and_save_workspace(
                conversation_id=payload.get("conversation_id"),
                tab_id=payload.get("tab_id"),
                bind=bool(payload.get("bind", True)),
                scope=str(payload.get("scope") or "persistent"),
                url=str(payload.get("url") or ""),
                title=str(payload.get("title") or ""),
                initial_dir=str(payload.get("initial_dir") or ""),
            )
            self._respond_json(200, res)
            return
        if action == "add_saved":
            saved = mgr.add_saved_workspace(
                str(payload.get("workspace_dir") or ""),
                label=str(payload.get("label") or ""),
            )
            self._respond_json(200, {"ok": True, "saved": saved})
            return
        if action == "remove_saved":
            removed = mgr.remove_saved_workspace(str(payload.get("workspace_dir") or ""))
            self._respond_json(200, {"ok": True, "removed": removed})
            return
        if action == "bind":
            binding = mgr.bind_workspace(
                conversation_id=payload.get("conversation_id"),
                tab_id=payload.get("tab_id"),
                workspace_dir=str(payload.get("workspace_dir") or ""),
                scope=str(payload.get("scope") or "persistent"),
                url=str(payload.get("url") or ""),
                title=str(payload.get("title") or ""),
                save_to_list=bool(payload.get("save_to_list", True)),
            )
            self._respond_json(200, {"ok": True, "binding": binding})
            return
        if action == "unbind":
            binding = mgr.unbind_workspace(
                conversation_id=payload.get("conversation_id"),
                tab_id=payload.get("tab_id"),
            )
            self._respond_json(200, {"ok": True, "binding": binding})
            return
        raise ValueError(f"unsupported action: {action!r}")

    def _handle_bridge_rules_post(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "reset_session").strip().lower()
        rules = self.server.core.rules
        if action == "set_rules_dir":
            res = rules.set_conversation_rules_dir(
                conversation_id=payload.get("conversation_id"),
                tab_id=payload.get("tab_id"),
                rules_dir=str(payload.get("rules_dir") or ""),
                scope=str(payload.get("scope") or "persistent"),
            )
            self._respond_json(200, {"ok": True, "result": res})
            return
        if action == "reset_session":
            cleared = rules.force_reset_session(
                conversation_id=payload.get("conversation_id"),
                tab_id=payload.get("tab_id"),
                session_key=payload.get("session_key"),
            )
            self._respond_json(200, {"ok": True, "reset": cleared})
            return
        raise ValueError(f"unsupported action: {action!r}")

    def _handle_bridge_ignored_dirs_post(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "add").strip().lower()
        core = self.server.core
        if action == "pick_folder":
            if not IS_WINDOWS:
                raise ValueError("native folder picker is only available on Windows")
            chosen = _pick_folder_winforms("选择要加入忽略检索列表的目录（将按目录名屏蔽）", core.orchestrator.workspace)
            if chosen is None:
                self._respond_json(200, {"cancelled": True, **core.get_ignored_dirs_snapshot()})
                return
            core.add_ignored_dirs([chosen.name])
            self._respond_json(200, {"cancelled": False, "added": [chosen.name], **core.get_ignored_dirs_snapshot()})
            return
        if action == "add":
            raw_list = payload.get("dirs")
            items: list[str] = []
            if isinstance(raw_list, list):
                items.extend(str(x or "") for x in raw_list)
            if payload.get("dir"):
                items.append(str(payload["dir"]))
            if not items:
                raise ValueError("dir or dirs is required")
            core.add_ignored_dirs(items)
            self._respond_json(200, core.get_ignored_dirs_snapshot())
            return
        if action == "remove":
            target = str(payload.get("dir") or "").strip()
            if not target:
                raise ValueError("dir is required")
            core.remove_ignored_dir(target)
            self._respond_json(200, core.get_ignored_dirs_snapshot())
            return
        if action == "set":
            raw_list = payload.get("dirs")
            if not isinstance(raw_list, list):
                raise ValueError("dirs array is required")
            core.persist_ignored_dirs([str(x or "") for x in raw_list])
            self._respond_json(200, core.get_ignored_dirs_snapshot())
            return
        raise ValueError(f"unsupported action: {action!r}")

    def _handle_bridge_check_public_url_post(self, payload: dict[str, Any]) -> None:
        oauth_cfg = self.server.core.cfg.setdefault("oauth", {})
        raw_url = str(payload.get("public_base_url") or "").strip().rstrip("/")
        target_url = raw_url or str(oauth_cfg.get("public_base_url") or "").strip().rstrip("/")
        save = bool(payload.get("save", False))
        saved = False
        if save:
            if raw_url and not raw_url.startswith(("http://", "https://")):
                raise ValueError("public_base_url must start with http:// or https://")
            oauth_cfg["public_base_url"] = raw_url
            if getattr(self.server, "oauth", None) is not None:
                self.server.oauth.configured_base = raw_url
            cfg_file = getattr(self.server.core, "config_path", None)
            if cfg_file:
                def set_pub(obj: dict[str, Any]) -> None:
                    obj.setdefault("oauth", {})["public_base_url"] = raw_url
                _sync_config_file(Path(cfg_file), set_pub)
            saved = True
            target_url = raw_url
        if not target_url:
            self._respond_json(200, {
                "ok": True,
                "saved": saved,
                "public_base_url": "",
                "check": {
                    "status": "empty",
                    "reason": "未填写公网入口 URL；请先填写公网域名与端口（如 https://example.com:15673）再测试。",
                    "reachable_families": [],
                    "families": {},
                },
            })
            return
        chk = verify_public_tcp_reachability(target_url)
        self._respond_json(200, {
            "ok": True,
            "saved": saved,
            "public_base_url": target_url,
            "check": chk,
        })

    def _handle_bridge_userscript(self) -> None:
        script_path = HERE / "userscript" / "gemini-local-mcp-bridge.user.js"
        if not script_path.is_file():
            script_path = HERE / "userscript" / "pc-mcp-dual-bridge.user.js"
        host = (self.headers.get("Host") or "").strip() or f"127.0.0.1:{self.server.server_address[1]}"
        proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
        base_url = f"{proto}://{host}"
        token = extract_primary_token(self.headers, self._query_string()) or self.server.oauth.local_token()

        if script_path.is_file():
            txt = script_path.read_text(encoding="utf-8")
        else:
            txt = (
                "// ==UserScript==\n"
                "// @name         pc-mcp Dual Bridge\n"
                "// @match        https://gemini.google.com/*\n"
                "// ==/UserScript==\n"
                'const EMBEDDED_HARNESS_BASE_URL = "__PC_HARNESS_MCP_BASE_URL__";\n'
                'const EMBEDDED_HARNESS_TOKEN = "__PC_HARNESS_MCP_TOKEN__";\n'
            )

        esc_url = json.dumps(base_url)[1:-1]
        esc_tok = json.dumps(token)[1:-1]
        harness_url_placeholders = (
            "__PC_HARNESS_MCP_BASE_URL__",
            "__PC_MCP_HARNESS_BASE_URL__",
            "__PC_MCP_HARNESS_URL__",
            "__HARNESS_BASE_URL__",
            "__PC_DUAL_BRIDGE_HARNESS_URL__",
        )
        harness_tok_placeholders = (
            "__PC_HARNESS_MCP_TOKEN__",
            "__PC_MCP_HARNESS_TOKEN__",
            "__HARNESS_TOKEN__",
            "__PC_DUAL_BRIDGE_HARNESS_TOKEN__",
        )

        matched_specific = any(p in txt for p in harness_url_placeholders)
        for ph in harness_url_placeholders:
            txt = txt.replace(ph, esc_url)
        for ph in harness_tok_placeholders:
            txt = txt.replace(ph, esc_tok)

        if not matched_specific:
            txt = txt.replace("__PC_MCP_BASE_URL__", esc_url).replace("__PC_MCP_TOKEN__", esc_tok)
            txt = txt.replace("__PC_WORK_MCP_BASE_URL__", esc_url).replace("__PC_WORK_MCP_TOKEN__", esc_tok)

        txt = txt.replace("__EMBEDDED_DEFAULT_SLOT__", "harness")
        self._respond_text(200, txt, "application/javascript; charset=utf-8")

    # ------------------------------------------------------------------
    # `/worker/*` Handlers
    # ------------------------------------------------------------------

    def _handle_worker_get(self, path: str) -> None:
        orch = self.server.core.orchestrator
        try:
            if path == "/worker/status":
                self._respond_json(200, orch.worker_status())
                return
            if path == "/worker/answer":
                qd = self._query_dict()
                tag = (qd.get("tag") or [""])[0].strip()
                raw_round = (qd.get("round") or [""])[0].strip()
                round_num = int(raw_round) if raw_round else None
                self._respond_json(200, orch.worker_get_answer(tag, round_num))
                return
        except KeyError as exc:
            self._respond_json(404, {"ok": False, "error": str(exc)})
            return
        except ValueError as exc:
            self._respond_json(400, {"ok": False, "error": str(exc)})
            return
        self._respond_json(404, {"ok": False, "error": "worker endpoint not found"})

    def _handle_worker_post(self, path: str) -> None:
        orch = self.server.core.orchestrator
        try:
            payload = self._read_json_body()
            if path == "/worker/wait_poll":
                self._respond_json(200, orch.worker_wait_poll(payload))
                return
            if path == "/worker/heartbeat":
                self._respond_json(200, orch.worker_heartbeat(payload))
                return
            if path == "/worker/ask":
                self._respond_json(200, orch.worker_ask(payload))
                return
            if path == "/worker/report":
                self._respond_json(200, orch.worker_report(payload))
                return
        except KeyError as exc:
            self._respond_json(404, {"ok": False, "error": str(exc)})
            return
        except (ValueError, json.JSONDecodeError) as exc:
            self._respond_json(400, {"ok": False, "error": str(exc)})
            return
        self._respond_json(404, {"ok": False, "error": "worker endpoint not found"})

    # ------------------------------------------------------------------
    # `/mcp`, `/sse`, `/messages` Handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _log_mcp_rpc(payload: Any, resp_status: int, t0: float) -> None:
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        if isinstance(payload, dict):
            method_name = str(payload.get("method") or "-")
            if method_name == "tools/call":
                params = payload.get("params")
                tool_name = (params.get("name") if isinstance(params, dict) else None) or "-"
                LOG.info("mcp-rpc: method=tools/call tool=%s status=%s (%dms)", tool_name, resp_status, elapsed_ms)
            else:
                LOG.info("mcp-rpc: method=%s status=%s (%dms)", method_name, resp_status, elapsed_ms)
        else:
            kind = f"batch[{len(payload)}]" if isinstance(payload, list) else type(payload).__name__
            LOG.info("mcp-rpc: method=%s status=%s (%dms)", kind, resp_status, elapsed_ms)

    def _handle_mcp_post(self) -> None:
        try:
            body = self._read_body()
            payload = json.loads(body.decode("utf-8", "replace") if body else "{}")
        except (ValueError, json.JSONDecodeError) as exc:
            self._respond_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
            )
            return

        accept = self.headers.get("Accept") or ""
        want_sse = "text/event-stream" in accept and "application/json" not in accept
        incoming_sid = (self.headers.get("Mcp-Session-Id") or "").strip() or None
        session_id = incoming_sid or f"mcp-{uuid.uuid4().hex}"
        t0 = time.perf_counter()

        if not want_sse:
            status, resp = self.server.core.process_payload(payload, mcp_session_id=incoming_sid)
            self._log_mcp_rpc(payload, status, t0)
            if resp is None:
                self.send_response(202)
                self._cors_headers()
                self.send_header("Mcp-Session-Id", session_id)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._respond_json(status, resp, {"Mcp-Session-Id": session_id})
            return

        outcome: queue.Queue[bool] = queue.Queue()
        holder: dict[str, Any] = {"status": 200, "resp": None}

        def work() -> None:
            try:
                st, rp = self.server.core.process_payload(payload, mcp_session_id=incoming_sid)
                holder["status"], holder["resp"] = st, rp
            except Exception as exc:  # noqa: BLE001
                holder["status"] = 500
                holder["resp"] = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
            finally:
                outcome.put(True)

        threading.Thread(target=work, daemon=True).start()
        self._sse_headers(200, session_id)
        try:
            while True:
                try:
                    outcome.get(timeout=10.0)
                    break
                except queue.Empty:
                    self._sse_ping()
            self._log_mcp_rpc(payload, int(holder["status"]), t0)
            if holder["resp"] is not None:
                self._sse_send(holder["resp"])
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.close_connection = True

    def _handle_mcp_sse_stream(self) -> None:
        self._sse_headers(200, self.headers.get("Mcp-Session-Id"))
        deadline = time.time() + 600.0
        try:
            while time.time() < deadline:
                self._sse_ping()
                time.sleep(15.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.close_connection = True

    def _handle_sse_stream(self) -> None:
        sid = f"sse-{uuid.uuid4().hex}"
        session = SseSession(sid, self.server.core)
        with self.server.sse_lock:
            self.server.sse_sessions[sid] = session
        session.start()
        self._sse_headers(200)
        try:
            self.wfile.write(f"event: endpoint\ndata: /messages?sessionId={sid}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not session.closed:
                try:
                    item = session.outbox.get(timeout=15.0)
                except queue.Empty:
                    self._sse_ping()
                    continue
                if item is None:
                    continue
                self.wfile.write(f"event: message\ndata: {json.dumps(item, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            session.closed = True
            session.inbox.put(None)
            with self.server.sse_lock:
                self.server.sse_sessions.pop(sid, None)
            self.close_connection = True

    def _handle_legacy_message(self) -> None:
        qd = self._query_dict()
        sid = (qd.get("sessionId") or [""])[0].strip()
        with self.server.sse_lock:
            session = self.server.sse_sessions.get(sid)
        if not session:
            self._respond_json(404, {"error": "unknown sessionId"})
            return
        raw_body = self._read_body().decode("utf-8", "replace")
        try:
            json.loads(raw_body)
        except json.JSONDecodeError as exc:
            self._respond_json(400, {"error": f"parse error: {exc}"})
            return
        session.inbox.put(raw_body)
        self.send_response(202)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _index_html(self) -> str:
        orch = self.server.core.orchestrator
        host, port = self.server.server_address[:2]
        items = "".join(
            f"<li><code>{html.escape(t['name'])}</code> — {html.escape(t.get('description', ''))}</li>"
            for t in orch.list_tools()
        )
        return (
            f"<!doctype html><html><head><meta charset='utf-8'><title>{SERVER_NAME} {SERVER_VERSION}</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:820px;margin:2rem auto;line-height:1.6}</style>"
            f"</head><body><h1>{SERVER_NAME} {SERVER_VERSION}</h1>"
            f"<p>Listening on <code>{host}:{port}</code> · Workspace: <code>{html.escape(str(orch.workspace))}</code></p>"
            f"<h2>Tools ({len(orch.list_tools())})</h2><ul>{items}</ul></body></html>"
        )

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        req_path = (getattr(self, "path", "") or "").split("?", 1)[0]
        try:
            code_num = int(code)
        except (TypeError, ValueError):
            code_num = 0
        if code_num in (200, 204) and (
            req_path in self._QUIET_PATHS or getattr(self, "command", "") == "OPTIONS"
        ):
            LOG.debug('%s "%s" %s %s', self._client_ip(), self.requestline, code, size)
            return
        super().log_request(code, size)

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s %s", self._client_ip(), fmt % args)


# ---------------------------------------------------------------------------
# Factory & CLI Entrypoint
# ---------------------------------------------------------------------------

def make_server(
    cfg: dict[str, Any],
    *,
    core: HarnessMcpCore | None = None,
    oauth_state_dir: Path | None = None,
    config_path: Path | None = None,
) -> tuple[HarnessHTTPServer, str, int]:
    host, port, retry_sec = parse_listen_config(cfg)
    eff_state_dir = oauth_state_dir or (Path(config_path).resolve(strict=False).parent if config_path else None)
    mcp_core = core or HarnessMcpCore(cfg, state_dir=eff_state_dir, config_path=config_path)
    if config_path is not None:
        mcp_core.config_path = Path(config_path)  # type: ignore[attr-defined]
    elif getattr(mcp_core, "config_path", None) is None and eff_state_dir is not None:
        mcp_core.config_path = Path(eff_state_dir).resolve(strict=False) / "config.json"  # type: ignore[attr-defined]
    deadline = time.time() + max(0, retry_sec)
    while True:
        try:
            srv = HarnessHTTPServer((host, port), HarnessRequestHandler, mcp_core, cfg, oauth_state_dir=oauth_state_dir)
            actual_host, actual_port = srv.server_address[:2]
            return srv, str(actual_host), int(actual_port)
        except OSError as exc:
            if port == 0 or time.time() >= deadline:
                mcp_core.close()
                raise
            LOG.warning("bind %s:%s failed (%s); retrying in 2s", host, port, exc)
            time.sleep(2.0)


def _print_issued_token_banner(res: dict[str, Any], cfg_path: Path) -> None:
    cfg_now, _ = load_or_init_config(cfg_path, auto_generate_token=False)
    ws_sec = cfg_now.get("workspace") or {}
    ws_dir = str(ws_sec.get("default_dir") or ws_sec.get("root") or _default_clean_workspace_dir(cfg_path.parent))
    mcp_dir = _resolve_mcp_runtime_dir(Path(ws_dir)) if (ws_sec.get("default_dir") or ws_sec.get("root")) else HERE
    if not (mcp_dir / "server.py").is_file():
        mcp_dir = Path(ws_dir) if (Path(ws_dir) / "server.py").is_file() else HERE
    _, port_now, _ = parse_listen_config(cfg_now)
    ws_cfg_path = mcp_dir / "config.json"
    print("\n" + "=" * 74)
    print(f"【{SERVER_DISPLAY_NAME} · 本地鉴权 Token（仅首次生成/轮换时明文打印）】")
    print(f"  鉴权 Token : {res['token']}")
    print(f"  同步已写入 : {ws_cfg_path}")
    print("  保存提示   : 连接 Google OAuth 授权页、Bearer 鉴权与油猴脚本均需使用该 Token，请妥善保存切勿泄露。")
    print("=" * 74)
    print("\n已在本地派发鉴权 token。下一步：")
    print(f"1. 后续从安装目录启动服务：python \"{mcp_dir / 'server.py'}\"")
    print("2. 连接 Google / Gemini 自定义 MCP 时，将该 token 作为 Bearer Token 或 OAuth 授权页口令。")
    print(
        f"3. 【必装】安装统一油猴桥接脚本 Gemini Local MCP Bridge（自动注入本机主从槽位地址与 Token）：\n"
        f"   http://127.0.0.1:{port_now}/bridge/gemini-local-mcp-bridge.user.js?token={res['token']}\n"
        f"   （注：本脚本与姐妹单兵项目 Gemini-Windows-Mcp [:15672] 共用，面板内明确区分两个独立后端、不做融合。）"
    )


def _prompt_optional_public_url(cfg_path: Path, explicit_url: str | None = None) -> None:
    public_url = (explicit_url or "").strip().rstrip("/")
    if not public_url and sys.stdin.isatty():
        cur_cfg, _ = load_or_init_config(cfg_path, auto_generate_token=False)
        if not str((cur_cfg.get("oauth") or {}).get("public_base_url") or "").strip():
            try:
                entered = input(
                    "[可选] 若已配置公网反代域名连接 Google MCP，请输入公网入口 URL（如 https://example.com:15673，尚无或仅本机请回车）："
                ).strip().rstrip("/")
                if entered:
                    public_url = entered
            except (EOFError, KeyboardInterrupt):
                pass
    if public_url:
        def set_pub(obj: dict[str, Any]) -> None:
            obj.setdefault("oauth", {})["public_base_url"] = public_url
        updated = _sync_config_file(cfg_path, set_pub)
        ws_sec = updated.get("workspace") or {}
        ws_dir_str = str(ws_sec.get("default_dir") or ws_sec.get("root") or "").strip()
        for ws_cfg in _resolve_synced_config_paths(cfg_path, ws_dir_str):
            _sync_config_file(ws_cfg, set_pub)


def _run_interactive_token_wizard(cfg_path: Path, effective_cfg_path: Path) -> bool:
    print(f"\n[{SERVER_NAME} 首次启动向导] 检测到尚未在本地派发鉴权 Token（连接 Google 服务前必须先完成本地派发）。")
    try:
        ans = input("是否现在自动生成并保存本机鉴权 Token？[Y/n]（直接回车生成，输入 n 退出）: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if ans in ("n", "no"):
        return False
    _prompt_optional_public_url(cfg_path)
    res = issue_local_token(cfg_path, rotate=False)
    if effective_cfg_path.resolve(strict=False) != cfg_path.resolve(strict=False) and res.get("issued"):
        def sync_tok(obj: dict[str, Any]) -> None:
            a = obj.setdefault("auth", {})
            a["enabled"] = True
            a["token"] = res["token"]
        _sync_config_file(effective_cfg_path, sync_tok)
    if res.get("issued"):
        _print_issued_token_banner(res, effective_cfg_path)
    try:
        go = input("\n请确认已复制保存上述 Token，按回车键立即启动 Web2Pc-harness 服务（输入 q 暂不启动并退出）: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return go not in ("q", "quit", "exit")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{SERVER_DISPLAY_NAME} —— 主从工作流编排 MCP 服务端")
    parser.add_argument("--config", default=None, help="配置文件路径（默认同目录 config.json）")
    parser.add_argument("--host", default=None, help="覆盖监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口（默认 15673）")
    parser.add_argument("--workspace", default=None, help="指定工作区目录（首次运行时跳过交互选择）")
    parser.add_argument("--use-desktop-workspace", action="store_true", help=f"显式在当前用户桌面创建 {MCP_RUNTIME_SUBDIR}-workspace 作为首次工作区")
    parser.add_argument("--no-gui", action="store_true", help="首次选择工作区时不弹出 Windows 文件夹选择框")
    parser.add_argument("--token", default=None, help="覆盖本地 auth.token")
    parser.add_argument("--public-url", default=None, help="设置或覆盖 oauth.public_base_url（反代/隧道公网地址）")
    parser.add_argument("--issue-token", action="store_true", help="在本地派发并保存鉴权 token（连接 Google 服务前必须执行）")
    parser.add_argument("--rotate-token", action="store_true", help="重新派发新的鉴权 token 并作废旧 OAuth 会话")
    parser.add_argument("--token-status", action="store_true", help="查看当前本地鉴权 token 配置状态")
    parser.add_argument("--check-public-url", nargs="?", const="", default=None, help="从外网双栈 TCP 探测公网入口是否可达")
    parser.add_argument("--skip-tcp-check", action="store_true", help="启动时跳过外网公网地址双栈 TCP 自检锁")
    parser.add_argument("--dry-run", action="store_true", help="打印生效配置后退出")
    args = parser.parse_args(argv)

    using_default_config = args.config is None
    cfg_path = Path(args.config) if args.config else (HERE / "config.json")
    tty_interactive = sys.stdin.isatty()
    effective_cfg_path = cfg_path

    def pause_if_double_clicked() -> None:
        if using_default_config and tty_interactive:
            try:
                input("按回车键退出...")
            except (EOFError, KeyboardInterrupt):
                pass

    if not args.dry_run and not args.token_status and args.check_public_url is None:
        try:
            ws_init = ensure_first_run_workspace(
                cfg_path,
                requested_workspace=args.workspace,
                interactive=tty_interactive,
                use_gui=not args.no_gui,
                allow_gui=not args.no_gui,
                use_desktop_workspace=args.use_desktop_workspace,
            )
        except WorkspaceSelectionCancelled as exc:
            print(f"[工作区未初始化] {exc}")
            pause_if_double_clicked()
            return 2
        if ws_init.get("initialized_now"):
            print(
                f"[工作区已初始化] 模式={ws_init['mode']} | 工作区={ws_init['workspace_dir']} "
                f"| MCP 安装目录={ws_init.get('mcp_dir', ws_init['workspace_dir'])} "
                f"| 已一次性复制 {ws_init['copied_count']} 个文件"
            )
            if using_default_config and ws_init.get("mcp_dir"):
                cand_cfg = Path(ws_init["mcp_dir"]) / "config.json"
                if cand_cfg.is_file():
                    effective_cfg_path = cand_cfg

    if args.issue_token or args.rotate_token:
        _prompt_optional_public_url(cfg_path, args.public_url)
        res = issue_local_token(cfg_path, rotate=args.rotate_token)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if res.get("issued"):
            _print_issued_token_banner(res, cfg_path)
        else:
            print("\n已存在本地鉴权 token；如需轮换并作废旧会话，请加 --rotate-token。")
            print(f"（如忘记完整 token，可打开 {MCP_RUNTIME_SUBDIR}\\config.json 查看 auth.token 字段。）")
        return 0

    cfg, effective_cfg_path = load_or_init_config(
        effective_cfg_path,
        host_override=args.host,
        port_override=args.port,
        workspace_override=args.workspace,
        token_override=args.token,
        public_url_override=args.public_url,
        persist_generated_token=False,
        auto_generate_token=False,
    )

    if args.token_status:
        tok = str((cfg.get("auth") or {}).get("token") or "").strip()
        print(json.dumps({
            "auth_enabled": bool((cfg.get("auth") or {}).get("enabled", True)),
            "token_issued": is_local_token_configured(cfg),
            "masked_token": mask_token(tok),
            "config_path": str(effective_cfg_path),
        }, ensure_ascii=False, indent=2))
        return 0

    if args.check_public_url is not None:
        target_url = (args.check_public_url or "").strip() or str((cfg.get("oauth") or {}).get("public_base_url") or "").strip()
        chk = verify_public_tcp_reachability(target_url)
        print(json.dumps(chk, ensure_ascii=False, indent=2))
        return 2 if chk.get("status") == "unreachable" else 0

    if not args.dry_run and not is_local_token_configured(cfg):
        if using_default_config and tty_interactive:
            if not _run_interactive_token_wizard(cfg_path, effective_cfg_path):
                print(f"已退出；待需要连接时可随时双击运行或执行 python server.py --issue-token。")
                return 2
            cfg, effective_cfg_path = load_or_init_config(
                effective_cfg_path,
                host_override=args.host,
                port_override=args.port,
                workspace_override=args.workspace,
                token_override=args.token,
                public_url_override=args.public_url,
                persist_generated_token=False,
                auto_generate_token=False,
            )
        else:
            setup_logging(cfg, base_dir=effective_cfg_path.parent)
            LOG.error(
                "auth.enabled=true but auth.token is empty —— 拒绝启动。"
                "请先在本地运行: python \"%s\" --issue-token --config \"%s\"",
                Path(__file__).name,
                effective_cfg_path,
            )
            return 2

    if args.dry_run:
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0

    setup_logging(cfg, base_dir=effective_cfg_path.parent)

    srv, host, port = make_server(cfg, oauth_state_dir=effective_cfg_path.parent, config_path=effective_cfg_path)
    LOG.info(
        "%s %s listening on http://%s:%s/mcp (workspace=%s)",
        SERVER_NAME,
        SERVER_VERSION,
        host,
        port,
        srv.core.orchestrator.workspace,
    )

    oauth_cfg = cfg.get("oauth") or {}
    pub_url = str(oauth_cfg.get("public_base_url") or "").strip()
    if oauth_cfg.get("enabled", True) and pub_url and oauth_cfg.get("startup_tcp_check", False) and not args.skip_tcp_check:
        LOG.info("正在执行公网入口外网双栈 TCP 自检: %s", pub_url)
        chk = verify_public_tcp_reachability(pub_url)
        if chk.get("status") == "unreachable":
            LOG.error("[自检锁拦截] 外网双栈 TCP 探测显示 %s 无法连通！请检查防火墙 admin\\add-firewall.ps1 与反代。", pub_url)
            srv.shutdown()
            srv.server_close()
            return 2

    def shutdown_handler(signum: int, _frame: Any) -> None:
        LOG.info("signal %s received, shutting down", signum)
        threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, shutdown_handler)
            except (ValueError, OSError):
                pass

    srv_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    srv_thread.start()
    try:
        while srv_thread.is_alive():
            srv_thread.join(timeout=0.5)
    except KeyboardInterrupt:
        srv.shutdown()
    finally:
        srv.server_close()
        LOG.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

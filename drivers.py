"""Four-track worker driver abstraction, 0-token static probes, and process governance."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("pc-harness-mcp.drivers")
IS_WINDOWS = os.name == "nt"

DEFAULT_IDLE_TIMEOUT_SEC = 600.0
DEFAULT_WALL_TIMEOUT_SEC = 3600.0
DEFAULT_EXIT_GRACE_SEC = 0.8
DEFAULT_WAITER_TTL_SEC = 35.0
DEFAULT_PROBE_CACHE_TTL_SEC = 60.0

DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PATH",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "USERNAME",
    "USER",
    "LOGNAME",
    "COMPUTERNAME",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "LANG",
    "LC_ALL",
    "TERM",
    "COLORTERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "VIRTUAL_ENV",
    "PYTHONPATH",
)

FORBIDDEN_ENV_KEYS: set[str] = {
    "PC_HARNESS_ADMIN_SECRET",
    "PC_HARNESS_OAUTH_CLIENT_SECRET",
}

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DIGEST_FENCE_RE = re.compile(
    r"===DIGEST===\s*(.*?)(?:===END_DIGEST===|\Z)",
    re.DOTALL,
)
_SECRET_REDACT_RE = re.compile(
    r"(?i)(bearer\s+|x-auth-token\s*[:=]\s*|pc_harness_token\s*=\s*)([A-Za-z0-9._\-~+/=]{8,})"
)

ACP_CANDIDATE_PROFILES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("acpx", ()),
    ("dsh", ("--profile", "acp")),
    ("agy_acp_server", ()),
    ("agy_acp_server.exe", ()),
    ("codex-acp", ()),
    ("claude-agent-acp", ()),
)

TIER_BY_DRIVER: dict[str, str] = {
    "host_bridge": "L3+",
    "acp_stdio": "L3",
    "spawn_cli": "L2",
    "mailbox_wait": "L1",
}

READY_DRIVER_PRIORITY: tuple[str, ...] = (
    "host_bridge",
    "mailbox_wait",
    "acp_stdio",
    "spawn_cli",
)


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomically write JSON data as UTF-8 via temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_name = f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:10]}.tmp"
    tmp_path = target.parent / tmp_name
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def read_json_safe(path: Path, default: Any = None) -> Any:
    """Safely read UTF-8 JSON file; returns default on missing/corrupt/IO errors."""
    target = Path(path)
    if not target.is_file():
        return default
    try:
        raw = target.read_bytes()
    except OSError:
        return default
    if not raw:
        return default
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return default


def is_pid_alive(pid: int | None) -> bool:
    """Check whether a local process PID is currently alive (0-subprocess on Windows)."""
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if pid_int == os.getpid():
        return True

    if IS_WINDOWS:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            # ERROR_ACCESS_DENIED (5) means process exists under higher privilege
            return err == 5
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _popen_platform_kwargs() -> dict[str, Any]:
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def kill_process_tree(pid: int) -> bool:
    """Terminate a process and all of its descendants (`taskkill /F /T /PID` on Windows)."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if not is_pid_alive(pid_int):
        return False

    killed = False
    if IS_WINDOWS:
        try:
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid_int)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            killed = res.returncode == 0 or not is_pid_alive(pid_int)
        except Exception:  # noqa: BLE001
            pass
        if not killed and is_pid_alive(pid_int):
            try:
                os.kill(pid_int, signal.SIGTERM)
                killed = True
            except OSError:
                pass
        return killed or not is_pid_alive(pid_int)

    try:
        pgid = os.getpgid(pid_int)
        os.killpg(pgid, signal.SIGKILL)
        return True
    except Exception:  # noqa: BLE001
        try:
            os.kill(pid_int, signal.SIGKILL)
            return True
        except OSError:
            return not is_pid_alive(pid_int)


def build_worker_env(
    extra_env: dict | None = None,
    allowlist: list[str] | None = None,
) -> dict[str, str]:
    """Build sanitized worker environment with allowlist + anti-recursion guard."""
    allowed_upper = {k.upper() for k in (allowlist if allowlist is not None else DEFAULT_ENV_ALLOWLIST)}
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        key_up = key.upper()
        if key_up in FORBIDDEN_ENV_KEYS:
            continue
        if key_up in allowed_upper and val is not None:
            env[key] = str(val)

    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PC_HARNESS_WORKER"] = "1"

    # Guarantee loopback requests bypass local proxy rules
    no_proxy_items = [x.strip() for x in env.get("NO_PROXY", env.get("no_proxy", "")).split(",") if x.strip()]
    for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        if host not in no_proxy_items:
            no_proxy_items.append(host)
    joined_no_proxy = ",".join(no_proxy_items)
    env["NO_PROXY"] = joined_no_proxy
    env["no_proxy"] = joined_no_proxy

    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                env.pop(str(k), None)
            else:
                env[str(k)] = str(v)
    env["PC_HARNESS_WORKER"] = "1"
    return env


def _redact_secrets(text: str, extra_secret: str = "") -> str:
    if not text:
        return ""
    cleaned = _SECRET_REDACT_RE.sub(r"\1[REDACTED]", text)
    if extra_secret and len(extra_secret) >= 6:
        cleaned = cleaned.replace(extra_secret, "[REDACTED]")
    return cleaned


def extract_digest(raw_text: str, max_chars: int = 600) -> str:
    """Extract content inside ===DIGEST=== ... ===END_DIGEST=== (or to end), else tail summary."""
    limit = max(32, int(max_chars or 600))
    if not raw_text:
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _redact_secrets(cleaned)

    matches = list(_DIGEST_FENCE_RE.finditer(cleaned))
    if matches:
        body = matches[-1].group(1).strip()
        if body:
            if len(body) <= limit:
                return body
            return body[: limit - 3].rstrip() + "..."

    non_empty_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not non_empty_lines:
        return ""
    tail_lines = non_empty_lines[-12:]
    summary = "\n".join(tail_lines)
    if len(summary) <= limit:
        return summary
    return "..." + summary[-(limit - 3) :].lstrip()


def _resolve_executable(exe: str, workspace: Path | None = None) -> str | None:
    """Resolve an executable name or path on the current OS without invoking a shell."""
    if not exe or not isinstance(exe, str):
        return None
    candidate = exe.strip()
    if not candidate:
        return None

    p = Path(candidate).expanduser()
    if p.is_absolute() and p.is_file():
        return str(p)
    if workspace is not None and ("/" in candidate or "\\" in candidate):
        rel = (workspace / p).resolve()
        if rel.is_file():
            return str(rel)

    found = shutil.which(candidate)
    if found:
        return found
    if IS_WINDOWS and not p.suffix:
        for ext in (".exe", ".ps1", ".cmd", ".bat"):
            found_ext = shutil.which(candidate + ext)
            if found_ext:
                return found_ext
    return None


def _is_npm_shim_script(path: Path) -> bool:
    """Return True if `.cmd`/`.bat`/`.ps1` looks like an npm/pnpm/yarn Node shim."""
    try:
        p = path if isinstance(path, Path) else Path(path)
        if p.suffix.lower() not in (".cmd", ".bat", ".ps1"):
            return False
        with open(p, "rb") as fh:
            head = fh.read(4096)
        low = head.decode("utf-8", "replace").lower()
    except Exception:  # noqa: BLE001
        return False
    return any(
        marker in low
        for marker in ("node_modules", "%~dp0\\node", "$basedir/node", "node_exe")
    )


def normalize_spawn_argv(
    argv: list[str],
    workspace: Path | None = None,
    *,
    shell_mode: str = "auto",
    prefer_stdio: bool = False,
) -> tuple[list[str] | None, str | None]:
    """
    Validate and normalize argv for `subprocess.Popen(..., shell=False)`.
    On Windows:
      - `shell_mode`: `"auto"` (default), `"cmd"`, or `"powershell"` (case-insensitive).
      - When `prefer_stdio=True` (all `acp_stdio` probe/deep_probe/run calls), or `shell_mode == "cmd"`,
        or `_is_npm_shim_script` is True (with `shell_mode != "powershell"`):
        prefer sibling `.cmd`/`.bat` over `.ps1` and launch via `[comspec, "/d", "/c", resolved, ...]`
        so JSON-RPC `stdin` streams cleanly to `node.exe`.
      - Otherwise in `"auto"`/`"powershell"` mode, `.ps1` (or `.cmd`/`.bat` with a sibling non-npm `.ps1`)
        is wrapped with `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <path>`.
    """
    if not isinstance(argv, list) or not argv:
        return None, "argv must be a non-empty list of strings"
    str_argv = [str(x) for x in argv]
    resolved0 = _resolve_executable(str_argv[0], workspace=workspace)
    if not resolved0:
        return None, f"executable not found: {str_argv[0]}"

    mode = str(shell_mode or "auto").strip().lower()
    if mode not in ("auto", "cmd", "powershell"):
        mode = "auto"

    rest = str_argv[1:]
    if IS_WINDOWS:
        res_path = Path(resolved0)
        suffix_low = res_path.suffix.lower()
        sibling_ps1 = res_path.with_suffix(".ps1")
        is_npm_shim = _is_npm_shim_script(res_path) or (
            suffix_low in (".cmd", ".bat") and sibling_ps1.is_file() and _is_npm_shim_script(sibling_ps1)
        )
        use_cmd_mode = bool(prefer_stdio) or mode == "cmd" or (is_npm_shim and mode != "powershell")

        if use_cmd_mode:
            if suffix_low == ".ps1":
                for ext in (".cmd", ".bat"):
                    sib_cmd = res_path.with_suffix(ext)
                    if sib_cmd.is_file():
                        resolved0 = str(sib_cmd)
                        suffix_low = ext
                        break
            if suffix_low in (".cmd", ".bat"):
                comspec = os.environ.get("COMSPEC") or _resolve_executable("cmd.exe") or "cmd.exe"
                return [comspec, "/d", "/c", resolved0, *rest], None
        else:
            if suffix_low in (".cmd", ".bat") and sibling_ps1.is_file():
                resolved0 = str(sibling_ps1)
                suffix_low = ".ps1"

        if suffix_low == ".ps1":
            pwsh = _resolve_executable("powershell.exe") or "powershell.exe"
            return [
                pwsh,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                resolved0,
                *rest,
            ], None
        if suffix_low in (".cmd", ".bat"):
            comspec = os.environ.get("COMSPEC") or _resolve_executable("cmd.exe") or "cmd.exe"
            return [comspec, "/d", "/c", resolved0, *rest], None

    return [resolved0, *rest], None


def _decode_chunk(chunk: bytes) -> str:
    if not chunk:
        return ""
    for enc in ("utf-8", "gbk", "cp1252"):
        try:
            return chunk.decode(enc)
        except UnicodeDecodeError:
            continue
    return chunk.decode("utf-8", "replace")


def _loopback_opener() -> urllib.request.OpenerDirector:
    """HTTP opener that strictly bypasses system/env proxies for local loopback endpoints."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fallback_classify_probe(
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
    """Built-in fallback classifier matching `attribution.classify_probe` contract."""
    parts: list[str] = []
    if body is not None:
        if isinstance(body, (dict, list)):
            try:
                parts.append(json.dumps(body, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                parts.append(str(body))
        else:
            parts.append(str(body))
    if sse_error is not None:
        if isinstance(sse_error, (dict, list)):
            try:
                parts.append(json.dumps(sse_error, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                parts.append(str(sse_error))
        else:
            parts.append(str(sse_error))
    if stderr:
        parts.append(str(stderr))
    if exception is not None:
        parts.append(str(exception))
    combined = "\n".join(p for p in parts if p).strip()
    low = combined.lower()
    model_list = list(models) if isinstance(models, list) else []
    model_str = str(model_id or "").strip()

    if status in (401, 403) or any(
        kw in low for kw in ("unauthorized", "invalid api key", "invalid_api_key", "auth_failed", "authentication", "invalid token", "forbidden", "login required")
    ):
        return {
            "ok": False,
            "kind": "auth_failed",
            "reason": "鉴权失败（401/403 或无效凭据）",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if any(
        kw in low
        for kw in (
            "insufficient_quota",
            "quota_exhausted",
            "quota exceeded",
            "quota exhausted",
            "exceeded your current quota",
            "billing",
            "credit balance",
            "out of quota",
        )
    ):
        return {
            "ok": False,
            "kind": "quota_exhausted",
            "reason": "额度已耗尽（quota_exhausted）",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if status == 429 or any(
        kw in low for kw in ("rate_limit", "rate limit", "too many requests", "resource_exhausted", "ratelimit", "429")
    ):
        return {
            "ok": False,
            "kind": "rate_limited",
            "reason": "请求触发限流（429 / rate_limited）",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if any(
        kw in low for kw in ("model_not_found", "model not found", "no_model", "no model", "unknown model", "invalid model")
    ):
        return {
            "ok": False,
            "kind": "no_model",
            "reason": "未找到可用模型或模型名无效",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if status is not None and status >= 400:
        return {
            "ok": False,
            "kind": "http_error",
            "reason": f"HTTP 错误（状态码 {status}）",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if exception is not None:
        if isinstance(exception, (TimeoutError, socket.timeout, ConnectionError, OSError, urllib.error.URLError)) or any(
            kw in low for kw in ("timed out", "timeout", "refused", "unreachable", "not found", "eof", "exited")
        ):
            return {
                "ok": False,
                "kind": "unreachable",
                "reason": f"目标不可达或超时：{str(exception)[:160]}",
                "model_id": model_str,
                "detail": combined[:500],
                "models": model_list,
            }
        return {
            "ok": False,
            "kind": "http_error",
            "reason": f"请求异常：{str(exception)[:160]}",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if sse_error is not None or (isinstance(body, dict) and "error" in body):
        if any(kw in low for kw in ("timed out", "timeout", "refused", "unreachable", "not found", "eof", "exited")):
            return {
                "ok": False,
                "kind": "unreachable",
                "reason": f"Worker 不可达或提前退出：{combined[:160]}",
                "model_id": model_str,
                "detail": combined[:500],
                "models": model_list,
            }
        return {
            "ok": False,
            "kind": "http_error",
            "reason": f"协议返回错误：{combined[:160]}",
            "model_id": model_str,
            "detail": combined[:500],
            "models": model_list,
        }

    if content is not None:
        if not str(content).strip():
            return {
                "ok": False,
                "kind": "empty_output",
                "reason": "Worker 响应为空输出",
                "model_id": model_str,
                "detail": combined[:500],
                "models": model_list,
            }
        return {
            "ok": True,
            "kind": "ok",
            "reason": "连通性探测成功",
            "model_id": model_str,
            "detail": str(content).strip()[:500],
            "models": model_list,
        }

    return {
        "ok": True,
        "kind": "ok",
        "reason": "连通性探测成功",
        "model_id": model_str,
        "detail": combined[:500],
        "models": model_list,
    }


class _PendingInteraction:
    """Thread-safe holder for an in-flight `03_awaiting_approval` gate."""

    def __init__(self, tag: str, round_num: int, options_raw: list[Any] | None = None) -> None:
        self.tag = tag
        self.round_num = round_num
        self.options_raw = list(options_raw or [])
        self.event = threading.Event()
        self.answer: str | None = None
        self.cancelled: bool = False


class DriverRegistry:
    """Manages 4-track worker probing, task dispatching, interaction gating, and tree abort."""

    def __init__(
        self,
        workspace: Path,
        config: dict | None = None,
        server_base_url: str = "http://127.0.0.1:15673",
        local_token: str = "",
        on_driver_event: Callable[[dict], None] | None = None,
        on_driver_log: Callable[[str, int, str, str], None] | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve(strict=False)
        self._fallback_workspace = self.workspace
        self.config: dict[str, Any] = dict(config or {})
        self.server_base_url = (server_base_url or "http://127.0.0.1:15673").rstrip("/")
        self.local_token = str(local_token or "")
        self._event_cb = on_driver_event
        self._log_cb = on_driver_log

        self._lock = threading.RLock()
        self._probe_cache: dict[str, Any] | None = None
        self._probe_cache_key: tuple[Any, ...] | None = None
        self._active_runs: dict[str, dict[str, Any]] = {}
        self._pending_gates: dict[tuple[str, int], _PendingInteraction] = {}
        self._external_reports: set[tuple[str, int]] = set()
        self._detected_models: dict[str, str] = {}
        self._probe_latency_ms: dict[str, int] = {}

    def set_workspace(self, workspace: Path) -> None:
        with self._lock:
            self.workspace = Path(workspace).resolve(strict=False)
            self._probe_cache = None
            self._probe_cache_key = None

    def set_event_callback(self, cb: Callable[[dict], None]) -> None:
        with self._lock:
            self._event_cb = cb

    def set_log_callback(self, cb: Callable[[str, int, str, str], None] | None) -> None:
        with self._lock:
            self._log_cb = cb

    def _emit_log(self, tag: str, round_num: int, stream: str, line: str) -> None:
        cb = self._log_cb
        if cb is None:
            return
        safe_line = _redact_secrets(str(line), self.local_token)
        try:
            cb(str(tag), int(round_num), str(stream), safe_line)
        except Exception:  # noqa: BLE001
            pass

    def notify_external_report(self, tag: str, round_num: int) -> None:
        """Optional hint from server when `/worker/report` arrives before process exit."""
        with self._lock:
            self._external_reports.add((str(tag), int(round_num)))

    def _emit_event(self, payload: dict[str, Any]) -> None:
        cb = self._event_cb
        if cb is None:
            return
        event = {
            "tag": str(payload.get("tag", "")),
            "round": int(payload.get("round", 1)),
            "driver": str(payload.get("driver", "")),
            "worker_session_id": payload.get("worker_session_id"),
            "model_id": str(payload.get("model_id") or ""),
            "status": str(payload.get("status", "failed")),
            "digest": _redact_secrets(str(payload.get("digest", "")), self.local_token),
            "verify_exit_code": payload.get("verify_exit_code"),
            "verify_summary": str(payload.get("verify_summary", "")),
            "question": payload.get("question"),
            "raw_log_path": payload.get("raw_log_path"),
        }
        try:
            cb(event)
        except Exception:  # noqa: BLE001
            LOG.exception("Unhandled error in on_driver_event callback for tag=%s", event["tag"])

    # ------------------------------------------------------------------
    # Configuration & 0-Token Probe
    # ------------------------------------------------------------------

    def _load_worker_profile(self) -> dict[str, Any]:
        prof_path = self.workspace / ".harness" / "worker_profile.json"
        data = read_json_safe(prof_path, default={})
        if (not isinstance(data, dict) or not data) and self._fallback_workspace != self.workspace:
            fb_path = self._fallback_workspace / ".harness" / "worker_profile.json"
            fb_data = read_json_safe(fb_path, default={})
            if isinstance(fb_data, dict) and fb_data:
                data = fb_data
        return data if isinstance(data, dict) else {}

    def _file_mtime_ns(self, path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return -1

    def _merged_track_cfg(
        self,
        track_name: str,
        profile: dict[str, Any],
        cfg_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg_drivers = self.config.get("drivers")
        base = dict(cfg_drivers.get(track_name, {})) if isinstance(cfg_drivers, dict) and isinstance(cfg_drivers.get(track_name), dict) else {}
        prof_drivers = profile.get("drivers")
        if isinstance(prof_drivers, dict) and isinstance(prof_drivers.get(track_name), dict):
            base.update(prof_drivers[track_name])
        if isinstance(profile.get(track_name), dict):
            base.update(profile[track_name])
        if isinstance(cfg_override, dict):
            base_env = dict(base.get("env")) if isinstance(base.get("env"), dict) else {}
            for k, v in cfg_override.items():
                if k == "env" and isinstance(v, dict):
                    base_env.update(v)
                    base["env"] = base_env
                else:
                    base[k] = v
        return base

    def _find_worker_override(self, worker_id: str, profile: dict[str, Any]) -> dict[str, Any] | None:
        wid = str(worker_id or "").strip()
        if not wid:
            return None
        merged: dict[str, Any] = {}
        for src in (self.config.get("workers"), profile.get("workers")):
            if isinstance(src, list):
                for item in src:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(item.get("worker_id") or item.get("id") or "").strip()
                    if item_id == wid:
                        base_env = dict(merged.get("env")) if isinstance(merged.get("env"), dict) else {}
                        for k, v in item.items():
                            if k == "env" and isinstance(v, dict):
                                base_env.update(v)
                                merged["env"] = base_env
                            else:
                                merged[k] = v
        return merged or None

    def probe_all(self, force_refresh: bool = False) -> dict:
        """0-Token static probe across 4 tracks: host_bridge, acp_stdio, spawn_cli, mailbox_wait."""
        now = time.time()
        prof_path = self.workspace / ".harness" / "worker_profile.json"
        if not prof_path.is_file() and self._fallback_workspace != self.workspace:
            fb_prof = self._fallback_workspace / ".harness" / "worker_profile.json"
            if fb_prof.is_file():
                prof_path = fb_prof
        waiters_path = self.workspace / ".harness" / "runtime" / "waiters.json"
        profile = self._load_worker_profile()
        hb_cfg = self._merged_track_cfg("host_bridge", profile)
        disc_path = Path(
            hb_cfg.get("discovery_path")
            or os.environ.get("DSH_MCP_DISCOVERY_PATH")
            or (Path.home() / ".dsh" / "mcp-bridge.json")
        ).expanduser()

        state_sig = (
            str(self.workspace),
            self._file_mtime_ns(prof_path),
            self._file_mtime_ns(waiters_path),
            self._file_mtime_ns(disc_path),
        )
        ttl_sec = float(self.config.get("drivers", {}).get("probe_cache_ttl_sec", DEFAULT_PROBE_CACHE_TTL_SEC))

        with self._lock:
            if (
                not force_refresh
                and self._probe_cache is not None
                and self._probe_cache_key == state_sig
                and (now - float(self._probe_cache.get("probed_at", 0.0))) < ttl_sec
            ):
                # Check if mailbox_wait TTL could have expired since probed_at
                mw = self._probe_cache["tracks"]["mailbox_wait"]
                if not mw["ready"]:
                    return json.loads(json.dumps(self._probe_cache))

        tracks = {
            "host_bridge": self._probe_host_bridge(profile, disc_path),
            "acp_stdio": self._probe_acp_stdio(profile),
            "spawn_cli": self._probe_spawn_cli(profile),
            "mailbox_wait": self._probe_mailbox_wait(profile, waiters_path, now),
        }

        preferred = profile.get("preferred_driver")
        if not preferred and isinstance(self.config.get("drivers"), dict):
            preferred = self.config["drivers"].get("preferred_driver")

        recommended: str | None = None
        if isinstance(preferred, str) and preferred in tracks and tracks[preferred]["ready"]:
            recommended = preferred
        else:
            for drv_name in READY_DRIVER_PRIORITY:
                if tracks[drv_name]["ready"]:
                    recommended = drv_name
                    break

        effective_tier = TIER_BY_DRIVER[recommended] if recommended else "L0"
        result = {
            "effective_tier": effective_tier,
            "recommended_driver": recommended,
            "tracks": tracks,
            "probed_at": now,
        }
        with self._lock:
            self._probe_cache = result
            self._probe_cache_key = state_sig
        return json.loads(json.dumps(result))

    def _probe_host_bridge(self, profile: dict[str, Any], disc_path: Path) -> dict[str, Any]:
        cfg = self._merged_track_cfg("host_bridge", profile)
        if cfg.get("enabled") is False:
            return {
                "tier": "L3+",
                "available": False,
                "ready": False,
                "reason": "disabled by configuration",
                "detail": {"discovery_path": str(disc_path)},
            }
        disc = read_json_safe(disc_path)
        if not isinstance(disc, dict):
            return {
                "tier": "L3+",
                "available": False,
                "ready": False,
                "reason": f"discovery file not found: {disc_path}",
                "detail": {"discovery_path": str(disc_path)},
            }

        running = bool(disc.get("running"))
        pid = disc.get("pid")
        host = str(disc.get("host") or "127.0.0.1").strip()
        port_raw = disc.get("port")
        try:
            port = int(port_raw)
        except (TypeError, ValueError):
            port = 0

        if not running:
            return {
                "tier": "L3+",
                "available": False,
                "ready": False,
                "reason": "mcp-bridge discovery record has running=false",
                "detail": {"discovery_path": str(disc_path), "pid": pid, "port": port},
            }
        if not is_pid_alive(pid):
            return {
                "tier": "L3+",
                "available": False,
                "ready": False,
                "reason": f"bridge host pid {pid} is not alive",
                "detail": {"discovery_path": str(disc_path), "pid": pid, "port": port},
            }
        if port <= 0 or port > 65535:
            return {
                "tier": "L3+",
                "available": False,
                "ready": False,
                "reason": f"invalid bridge port: {port_raw}",
                "detail": {"discovery_path": str(disc_path), "pid": pid},
            }

        # IMPORTANT: Pure TCP socket connect check ONLY (or JSON-RPC POST ping if requested).
        # NEVER send `GET /mcp` because `dsh-mcp-bridge` responds 405 Method Not Allowed to GET!
        tcp_timeout = float(cfg.get("connect_timeout_sec", 0.8))
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        try:
            with socket.create_connection((connect_host, port), timeout=tcp_timeout):
                pass
        except OSError as exc:
            return {
                "tier": "L3+",
                "available": False,
                "ready": False,
                "reason": f"TCP connect {connect_host}:{port} failed: {exc}",
                "detail": {"discovery_path": str(disc_path), "pid": pid, "host": connect_host, "port": port},
            }

        url = str(disc.get("url") or f"http://{connect_host}:{port}/mcp")
        return {
            "tier": "L3+",
            "available": True,
            "ready": True,
            "reason": f"live host bridge online at {connect_host}:{port} (pid={pid})",
            "detail": {
                "discovery_path": str(disc_path),
                "pid": int(pid),
                "host": connect_host,
                "port": port,
                "url": url,
                "instance_id": disc.get("instanceId"),
            },
        }

    def _resolve_acp_argv(
        self,
        profile: dict[str, Any],
        cfg_override: dict[str, Any] | None = None,
    ) -> tuple[list[str] | None, str | None, bool]:
        """Returns (raw_argv, matched_binary_path, explicitly_configured_ready)."""
        cfg_drivers = self.config.get("drivers") if isinstance(self.config.get("drivers"), dict) else {}
        cfg_acp = cfg_drivers.get("acp_stdio") if isinstance(cfg_drivers.get("acp_stdio"), dict) else {}
        prof_acp: dict[str, Any] = {}
        if isinstance(profile.get("drivers"), dict) and isinstance(profile["drivers"].get("acp_stdio"), dict):
            prof_acp.update(profile["drivers"]["acp_stdio"])
        if isinstance(profile.get("acp_stdio"), dict):
            prof_acp.update(profile["acp_stdio"])

        merged = {**cfg_acp, **prof_acp}
        if isinstance(cfg_override, dict):
            merged.update(cfg_override)
        explicit_disabled = merged.get("enabled") is False
        explicit_ready = (
            not explicit_disabled
            and (
                prof_acp.get("enabled") is True
                or prof_acp.get("auto_spawn") is True
                or bool(prof_acp.get("argv"))
                or cfg_acp.get("enabled") is True
                or cfg_acp.get("auto_spawn") is True
                or (isinstance(cfg_override, dict) and (cfg_override.get("enabled") is True or bool(cfg_override.get("argv"))))
                or profile.get("preferred_driver") == "acp_stdio"
            )
        )

        custom_argv = merged.get("argv")
        if isinstance(custom_argv, list) and custom_argv:
            exe = _resolve_executable(str(custom_argv[0]), workspace=self.workspace)
            if exe:
                return [str(x) for x in custom_argv], exe, explicit_ready
            return [str(x) for x in custom_argv], None, False

        for bin_name, default_args in ACP_CANDIDATE_PROFILES:
            exe = _resolve_executable(bin_name, workspace=self.workspace)
            if exe:
                return [bin_name, *default_args], exe, explicit_ready

        return None, None, False

    def _probe_acp_stdio(self, profile: dict[str, Any]) -> dict[str, Any]:
        merged = self._merged_track_cfg("acp_stdio", profile)
        raw_argv, exe_path, is_ready = self._resolve_acp_argv(profile)
        if merged.get("enabled") is False:
            return {
                "tier": "L3",
                "available": bool(exe_path),
                "ready": False,
                "reason": "acp_stdio disabled in configuration",
                "detail": {"executable": exe_path, "argv": raw_argv},
            }
        if not exe_path or not raw_argv:
            return {
                "tier": "L3",
                "available": False,
                "ready": False,
                "reason": "no ACP binary (acpx/dsh/codex-acp/claude-agent-acp) found",
                "detail": {"argv": raw_argv},
            }
        norm_argv, err = normalize_spawn_argv(
            raw_argv,
            workspace=self.workspace,
            shell_mode=str(merged.get("shell_mode") or "auto"),
            prefer_stdio=True,
        )
        if err or not norm_argv:
            return {
                "tier": "L3",
                "available": False,
                "ready": False,
                "reason": err or "failed to normalize ACP argv",
                "detail": {"argv": raw_argv},
            }
        reason = (
            f"ACP stdio ready ({Path(exe_path).name})"
            if is_ready
            else f"ACP binary available ({Path(exe_path).name}); set acp_stdio.enabled=true in worker_profile.json to activate"
        )
        return {
            "tier": "L3",
            "available": True,
            "ready": bool(is_ready),
            "reason": reason,
            "detail": {
                "executable": exe_path,
                "argv": raw_argv,
                "normalized_argv": norm_argv,
            },
        }

    def _resolve_spawn_cli_argv(
        self,
        profile: dict[str, Any],
        cfg_override: dict[str, Any] | None = None,
    ) -> list[str] | None:
        cfg = self._merged_track_cfg("spawn_cli", profile, cfg_override=cfg_override)
        argv = cfg.get("argv") or profile.get("spawn_cmd")
        if isinstance(argv, list) and argv:
            return [str(x) for x in argv]
        return None

    def _probe_spawn_cli(self, profile: dict[str, Any]) -> dict[str, Any]:
        cfg = self._merged_track_cfg("spawn_cli", profile)
        raw_argv = self._resolve_spawn_cli_argv(profile)
        if not raw_argv:
            return {
                "tier": "L2",
                "available": False,
                "ready": False,
                "reason": "spawn_cli argv not configured",
                "detail": {},
            }
        norm_argv, err = normalize_spawn_argv(
            raw_argv,
            workspace=self.workspace,
            shell_mode=str(cfg.get("shell_mode") or "auto"),
        )
        if err or not norm_argv:
            return {
                "tier": "L2",
                "available": False,
                "ready": False,
                "reason": err or f"argv[0] not executable: {raw_argv[0]}",
                "detail": {"argv": raw_argv},
            }
        enabled = cfg.get("enabled") is not False
        return {
            "tier": "L2",
            "available": True,
            "ready": enabled,
            "reason": "spawn_cli command verified" if enabled else "spawn_cli disabled",
            "detail": {"argv": raw_argv, "normalized_argv": norm_argv},
        }

    def _probe_mailbox_wait(self, profile: dict[str, Any], waiters_path: Path, now: float) -> dict[str, Any]:
        cfg = self._merged_track_cfg("mailbox_wait", profile)
        if cfg.get("enabled") is False:
            return {
                "tier": "L1",
                "available": False,
                "ready": False,
                "reason": "mailbox_wait disabled",
                "detail": {"active_waiters": 0},
            }
        ttl = float(cfg.get("waiter_ttl_sec", DEFAULT_WAITER_TTL_SEC))
        raw = read_json_safe(waiters_path, default=None)
        entries: list[dict[str, Any]] = []
        if isinstance(raw, dict):
            container = raw.get("waiters", raw)
            if isinstance(container, dict):
                for wid, val in container.items():
                    if isinstance(val, dict):
                        item = dict(val)
                        item.setdefault("worker_id", str(wid))
                        entries.append(item)
                    elif isinstance(val, (int, float)):
                        entries.append({"worker_id": str(wid), "last_seen": float(val)})
            elif isinstance(container, list):
                entries.extend(x for x in container if isinstance(x, dict))
        elif isinstance(raw, list):
            entries.extend(x for x in raw if isinstance(x, dict))

        active_waiters: list[dict[str, Any]] = []
        for item in entries:
            ts_raw = (
                item.get("last_seen")
                if item.get("last_seen") is not None
                else item.get("last_heartbeat", item.get("updated_at", item.get("ts")))
            )
            try:
                age = now - float(ts_raw)
            except (TypeError, ValueError):
                continue
            if age <= ttl:
                pid_val = item.get("pid")
                if pid_val is not None and not is_pid_alive(pid_val):
                    continue
                active_waiters.append(
                    {
                        "worker_id": str(item.get("worker_id", "unknown")),
                        "session_id": item.get("session_id"),
                        "age_sec": round(max(0.0, age), 2),
                    }
                )

        count = len(active_waiters)
        if count > 0:
            return {
                "tier": "L1",
                "available": True,
                "ready": True,
                "reason": f"{count} active waiter(s) online (<= {int(ttl)}s)",
                "detail": {"active_waiters": count, "waiters": active_waiters},
            }
        return {
            "tier": "L1",
            "available": False,
            "ready": False,
            "reason": f"no active waiters within {int(ttl)}s in waiters.json",
            "detail": {"active_waiters": 0, "waiters_path": str(waiters_path)},
        }

    # ------------------------------------------------------------------
    # Multi-Worker Roster & On-Demand Deep Probe
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_acp_model_id(result_obj: Any) -> str:
        """Passively extract model_id from ACP session/new or session/load result (READ-ONLY)."""
        if not isinstance(result_obj, dict):
            return ""
        models = result_obj.get("models")
        if isinstance(models, dict):
            cur = models.get("currentModelId") or models.get("current_model_id")
            if isinstance(cur, str) and cur.strip():
                return cur.strip()
        config_opts = result_obj.get("configOptions")
        if isinstance(config_opts, list):
            for opt in config_opts:
                if isinstance(opt, dict) and str(opt.get("id") or "") == "model":
                    val = opt.get("currentValue") or opt.get("value")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        for key in ("model_id", "modelId", "model"):
            val = result_obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    @staticmethod
    def _extract_acp_tool_update_line(params: Any) -> str:
        """Extract concise log line for ACP tool_call / tool_call_update notifications."""
        if not isinstance(params, dict):
            return ""
        upd = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(upd.get("sessionUpdate") or upd.get("type") or "")
        if "tool_call" not in kind and "toolCall" not in upd:
            return ""
        tc = upd.get("toolCall") if isinstance(upd.get("toolCall"), dict) else upd
        title = str(tc.get("title") or tc.get("name") or tc.get("toolCallId") or kind or "tool_call").strip()
        status = str(tc.get("status") or "").strip()
        return f"[tool] {title} ({status})" if status else f"[tool] {title}"

    def _collect_custom_workers(self, profile: dict[str, Any]) -> list[dict[str, Any]]:
        """Collect custom worker definitions from config['workers'] and profile['workers'], merging by worker_id."""
        by_id: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for src in (self.config.get("workers"), profile.get("workers")):
            if not isinstance(src, list):
                continue
            for item in src:
                if not isinstance(item, dict):
                    continue
                wid = str(item.get("worker_id") or item.get("id") or "").strip()
                if not wid:
                    continue
                if wid not in by_id:
                    by_id[wid] = {}
                    order.append(wid)
                base_env = dict(by_id[wid].get("env")) if isinstance(by_id[wid].get("env"), dict) else {}
                for k, v in item.items():
                    if k == "env" and isinstance(v, dict):
                        base_env.update(v)
                        by_id[wid]["env"] = base_env
                    else:
                        by_id[wid][k] = v
        return [by_id[wid] for wid in order]

    def get_worker_roster(self, probe_result: dict | None = None) -> list[dict]:
        """Build structured multi-worker capability roster for `harness_bootstrap()`."""
        probe = probe_result if isinstance(probe_result, dict) else self.probe_all(force_refresh=False)
        tracks = probe.get("tracks") if isinstance(probe.get("tracks"), dict) else {}
        profile = self._load_worker_profile()
        custom_workers = self._collect_custom_workers(profile)
        custom_by_id: dict[str, dict[str, Any]] = {
            str(w.get("worker_id") or w.get("id")): w for w in custom_workers
        }

        with self._lock:
            detected_models = dict(self._detected_models)
            probe_latencies = dict(self._probe_latency_ms)

        default_names = {
            "host_bridge": "Host Bridge (GUI)",
            "acp_stdio": "ACP Stdio Worker",
            "spawn_cli": "Spawn CLI Worker",
            "mailbox_wait": "Mailbox Waiter",
        }
        default_caps = {
            "host_bridge": ["code", "test", "gui", "session_resume"],
            "acp_stdio": ["code", "test", "session_resume", "permission_gate"],
            "spawn_cli": ["code", "test", "cli"],
            "mailbox_wait": ["code", "test", "waiter_pull"],
        }
        standard_tracks = ("host_bridge", "acp_stdio", "spawn_cli", "mailbox_wait")

        def _default_concurrency(drv: str, cfg_obj: dict[str, Any], track_info: dict[str, Any]) -> int:
            if cfg_obj.get("concurrency") is not None:
                try:
                    return int(cfg_obj["concurrency"])
                except (TypeError, ValueError):
                    pass
            if drv in ("acp_stdio", "spawn_cli"):
                return 3
            if drv == "host_bridge":
                return 1
            if drv == "mailbox_wait":
                detail = track_info.get("detail") if isinstance(track_info.get("detail"), dict) else {}
                try:
                    active_w = int(detail.get("active_waiters", 0))
                except (TypeError, ValueError):
                    active_w = 0
                return max(1, active_w or 1)
            return 1

        def _build_custom_entry(w: dict[str, Any], wid: str) -> dict[str, Any]:
            drv = str(w.get("driver") or (wid if wid in TIER_BY_DRIVER else "acp_stdio")).strip()
            track_info = tracks.get(drv) if isinstance(tracks.get(drv), dict) else {}
            track_cfg = self._merged_track_cfg(drv, profile, cfg_override=w) if drv in TIER_BY_DRIVER else dict(w)
            tier = str(w.get("tier") or track_info.get("tier") or TIER_BY_DRIVER.get(drv, "L0"))

            if w.get("enabled") is False:
                avail = False
                ready = False
                reason = str(w.get("reason") or "disabled by configuration")
            elif drv in ("acp_stdio", "spawn_cli") and isinstance(w.get("argv"), list) and w["argv"]:
                norm_argv, err = normalize_spawn_argv(
                    [str(x) for x in w["argv"]],
                    workspace=self.workspace,
                    shell_mode=str(track_cfg.get("shell_mode") or "auto"),
                    prefer_stdio=(drv == "acp_stdio"),
                )
                if err or not norm_argv:
                    avail = False
                    ready = False
                    reason = str(err or f"invalid argv for {wid}")
                else:
                    avail = True
                    ready = True
                    reason = str(w.get("reason") or f"{drv} custom worker ({Path(str(w['argv'][0])).name})")
            elif drv in TIER_BY_DRIVER:
                avail = bool(track_info.get("available", False))
                ready = bool(track_info.get("ready", False))
                if not ready and avail and w.get("enabled") is True:
                    ready = True
                reason = str(w.get("reason") or track_info.get("reason") or "")
            else:
                avail = False
                ready = False
                reason = f"unknown driver: {drv}"

            caps_raw = w.get("capabilities")
            caps = (
                [str(c) for c in caps_raw]
                if isinstance(caps_raw, list)
                else list(default_caps.get(drv, ["code", "test"]))
            )
            has_custom_argv = isinstance(w.get("argv"), list) and bool(w["argv"])
            model_hint = str(
                w.get("model_id")
                or w.get("model")
                or track_cfg.get("model_id")
                or track_cfg.get("model")
                or detected_models.get(wid)
                or (detected_models.get(drv) if not has_custom_argv else "")
                or ""
            )
            entry: dict[str, Any] = {
                "worker_id": wid,
                "name": str(w.get("name") or default_names.get(wid, wid)),
                "driver": drv,
                "tier": tier,
                "ready": bool(ready),
                "available": bool(avail),
                "concurrency": _default_concurrency(drv, w, track_info),
                "capabilities": caps,
                "model_id": model_hint,
                "reason": reason,
            }
            if wid in probe_latencies:
                entry["probe_latency_ms"] = probe_latencies[wid]
            elif not has_custom_argv and drv in probe_latencies:
                entry["probe_latency_ms"] = probe_latencies[drv]
            return entry

        roster: list[dict[str, Any]] = []
        for track_name in standard_tracks:
            if track_name in custom_by_id:
                roster.append(_build_custom_entry(custom_by_id[track_name], track_name))
                continue
            track_info = tracks.get(track_name) if isinstance(tracks.get(track_name), dict) else {}
            cfg = self._merged_track_cfg(track_name, profile)
            caps_raw = cfg.get("capabilities")
            caps = [str(c) for c in caps_raw] if isinstance(caps_raw, list) else list(default_caps[track_name])
            model_hint = str(
                cfg.get("model_id")
                or cfg.get("model")
                or detected_models.get(track_name)
                or ""
            )
            entry = {
                "worker_id": track_name,
                "name": str(cfg.get("name") or default_names[track_name]),
                "driver": track_name,
                "tier": str(track_info.get("tier") or TIER_BY_DRIVER[track_name]),
                "ready": bool(track_info.get("ready", False)),
                "available": bool(track_info.get("available", False)),
                "concurrency": _default_concurrency(track_name, cfg, track_info),
                "capabilities": caps,
                "model_id": model_hint,
                "reason": str(track_info.get("reason") or ""),
            }
            if track_name in probe_latencies:
                entry["probe_latency_ms"] = probe_latencies[track_name]
            roster.append(entry)

        for w in custom_workers:
            wid = str(w.get("worker_id") or w.get("id") or "").strip()
            if wid and wid not in standard_tracks:
                roster.append(_build_custom_entry(w, wid))

        return roster

    @staticmethod
    def _extract_error_http_status(err_obj: Any) -> int | None:
        if not isinstance(err_obj, dict):
            return None
        for key in ("status", "httpStatus", "http_status", "statusCode"):
            val = err_obj.get(key)
            if isinstance(val, int) and 100 <= val < 600:
                return val
        code = err_obj.get("code")
        if isinstance(code, int) and 400 <= code < 600:
            return code
        data = err_obj.get("data")
        if isinstance(data, dict):
            return DriverRegistry._extract_error_http_status(data)
        return None

    def deep_probe(
        self,
        driver_name: str | None = None,
        timeout_sec: float = 60.0,
    ) -> dict:
        """On-demand real connectivity / model probe (NEVER called by probe_all)."""
        t0 = time.monotonic()
        try:
            from attribution import classify_probe as _classify  # type: ignore[import-not-found]
        except ImportError:
            _classify = _fallback_classify_probe

        profile = self._load_worker_profile()
        probe = self.probe_all(force_refresh=False)
        worker_override: dict[str, Any] | None = None
        chosen = driver_name
        if not chosen:
            chosen = probe.get("recommended_driver")
        elif chosen not in TIER_BY_DRIVER:
            worker_override = self._find_worker_override(str(chosen), profile)
            if worker_override and worker_override.get("driver") in TIER_BY_DRIVER:
                chosen = str(worker_override["driver"])

        def _finish(drv: str, res: dict[str, Any]) -> dict[str, Any]:
            latency_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            ok_flag = bool(res.get("ok", False))
            if ok_flag and drv in TIER_BY_DRIVER:
                with self._lock:
                    self._probe_latency_ms[str(drv)] = latency_ms
                    if isinstance(worker_override, dict):
                        wid = str(worker_override.get("worker_id") or worker_override.get("id") or "").strip()
                        if wid:
                            self._probe_latency_ms[wid] = latency_ms
            return {
                "ok": ok_flag,
                "driver": str(drv),
                "kind": str(res.get("kind") or ("ok" if ok_flag else "unreachable")),
                "reason": str(res.get("reason") or ""),
                "model_id": str(res.get("model_id") or ""),
                "latency_ms": latency_ms,
                "detail": str(res.get("detail") or ""),
            }

        if not chosen or chosen not in TIER_BY_DRIVER:
            err_msg = f"unknown or unready driver: {driver_name or 'none'}"
            res = _classify(exception=ConnectionError(err_msg))
            return _finish(str(driver_name or "none"), res)

        cfg = self._merged_track_cfg(chosen, profile, cfg_override=worker_override)
        eff_timeout = float(timeout_sec)
        if timeout_sec == 60.0 and cfg.get("deep_probe_timeout_sec") is not None:
            try:
                eff_timeout = max(1.0, float(cfg["deep_probe_timeout_sec"]))
            except (TypeError, ValueError):
                pass

        if chosen == "acp_stdio":
            return _finish("acp_stdio", self._deep_probe_acp_stdio(profile, worker_override, eff_timeout, _classify))
        if chosen == "host_bridge":
            return _finish("host_bridge", self._deep_probe_host_bridge(profile, worker_override, eff_timeout, _classify))
        if chosen == "spawn_cli":
            raw_argv = self._resolve_spawn_cli_argv(profile, cfg_override=worker_override)
            norm_argv, err = (
                normalize_spawn_argv(
                    raw_argv,
                    workspace=self.workspace,
                    shell_mode=str(cfg.get("shell_mode") or "auto"),
                )
                if raw_argv
                else (None, "spawn_cli argv not configured")
            )
            if cfg.get("enabled") is False:
                res = _classify(exception=ConnectionError("spawn_cli disabled"))
            elif err or not norm_argv:
                res = _classify(exception=FileNotFoundError(err or "spawn_cli executable not found"))
            else:
                res = _classify(status=200, content=f"spawn_cli executable verified: {norm_argv[0]}")
            return _finish("spawn_cli", res)
        if chosen == "mailbox_wait":
            waiters_path = self.workspace / ".harness" / "runtime" / "waiters.json"
            mw = self._probe_mailbox_wait(profile, waiters_path, time.time())
            if mw.get("ready"):
                res = _classify(status=200, content=str(mw.get("reason") or "active waiter online"))
            else:
                res = _classify(exception=ConnectionError(str(mw.get("reason") or "no active waiters")))
            return _finish("mailbox_wait", res)

        res = _classify(exception=ConnectionError(f"unsupported driver: {chosen}"))
        return _finish(str(chosen), res)

    def _deep_probe_host_bridge(
        self,
        profile: dict[str, Any],
        worker_override: dict[str, Any] | None,
        timeout_sec: float,
        classify_fn: Callable[..., dict[str, Any]],
    ) -> dict[str, Any]:
        cfg = self._merged_track_cfg("host_bridge", profile, cfg_override=worker_override)
        if cfg.get("enabled") is False:
            return classify_fn(exception=ConnectionError("host_bridge disabled by configuration"))
        disc_path = Path(
            cfg.get("discovery_path")
            or os.environ.get("DSH_MCP_DISCOVERY_PATH")
            or (Path.home() / ".dsh" / "mcp-bridge.json")
        ).expanduser()
        disc = read_json_safe(disc_path)
        if not isinstance(disc, dict) or not disc.get("running"):
            return classify_fn(exception=ConnectionError(f"host_bridge discovery unavailable at {disc_path}"))
        if not is_pid_alive(disc.get("pid")):
            return classify_fn(exception=ConnectionError(f"bridge host pid {disc.get('pid')} is not alive"))

        host = str(disc.get("host") or "127.0.0.1")
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        port = int(disc.get("port") or 0)
        url = str(disc.get("url") or f"http://{connect_host}:{port}/mcp")
        token = str(disc.get("token") or cfg.get("token") or "")
        rpc_timeout = max(0.5, min(float(timeout_sec), 10.0))

        try:
            ping_resp = self._host_bridge_rpc(url, token, "ping", {}, timeout=rpc_timeout)
            if "error" in ping_resp:
                err_obj = ping_resp["error"]
                return classify_fn(
                    status=self._extract_error_http_status(err_obj),
                    body={"error": err_obj},
                    sse_error=err_obj,
                )
            tools_resp = self._host_bridge_rpc(url, token, "tools/list", {}, timeout=rpc_timeout)
            if "error" in tools_resp:
                err_obj = tools_resp["error"]
                return classify_fn(
                    status=self._extract_error_http_status(err_obj),
                    body={"error": err_obj},
                    sse_error=err_obj,
                )
            tools_res = tools_resp.get("result") if isinstance(tools_resp.get("result"), dict) else {}
            tools_list = tools_res.get("tools") if isinstance(tools_res.get("tools"), list) else []
            return classify_fn(
                status=200,
                body=tools_resp,
                content=f"host_bridge ping + tools/list OK ({len(tools_list)} tools)",
            )
        except urllib.error.HTTPError as http_exc:
            err_body = ""
            try:
                err_body = http_exc.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            return classify_fn(status=http_exc.code, body=err_body or str(http_exc))
        except Exception as exc:  # noqa: BLE001
            return classify_fn(exception=exc)

    def _deep_probe_acp_stdio(
        self,
        profile: dict[str, Any],
        worker_override: dict[str, Any] | None,
        timeout_sec: float,
        classify_fn: Callable[..., dict[str, Any]],
    ) -> dict[str, Any]:
        cfg = self._merged_track_cfg("acp_stdio", profile, cfg_override=worker_override)
        raw_argv, exe_path, _ = self._resolve_acp_argv(profile, cfg_override=worker_override)
        if not raw_argv or not exe_path:
            return classify_fn(exception=FileNotFoundError("no ACP executable configured or discovered"))
        norm_argv, err = normalize_spawn_argv(
            raw_argv,
            workspace=self.workspace,
            shell_mode=str(cfg.get("shell_mode") or "auto"),
            prefer_stdio=True,
        )
        if err or not norm_argv:
            return classify_fn(exception=FileNotFoundError(err or "failed to normalize ACP argv"))

        extra_env = dict(cfg.get("env")) if isinstance(cfg.get("env"), dict) else {}
        worker_env = build_worker_env(extra_env=extra_env, allowlist=cfg.get("env_allowlist"))
        try:
            proc = subprocess.Popen(
                norm_argv,
                cwd=str(self.workspace),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=worker_env,
                shell=False,
                **_popen_platform_kwargs(),
            )
        except Exception as exc:  # noqa: BLE001
            return classify_fn(exception=exc)

        stdin_lock = threading.Lock()
        rpc_lock = threading.Lock()
        pending_rpc: dict[Any, dict[str, Any]] = {}
        assistant_chunks: list[str] = []
        stderr_chunks: list[str] = []
        id_seq = {"val": 0}
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        session_id: str | None = None
        detected_model = ""
        models_list: list[Any] = []

        def _stderr_reader() -> None:
            if proc.stderr is None:
                return
            try:
                for raw_line in iter(proc.stderr.readline, b""):
                    if not raw_line:
                        break
                    stderr_chunks.append(_decode_chunk(raw_line))
            except Exception:  # noqa: BLE001
                pass

        def _stdout_reader() -> None:
            if proc.stdout is None:
                return
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    if not raw_line:
                        break
                    txt = _decode_chunk(raw_line).strip()
                    if not txt:
                        continue
                    try:
                        msg = json.loads(txt)
                    except json.JSONDecodeError:
                        assistant_chunks.append(txt + "\n")
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if "method" in msg and "id" in msg and msg["id"] is not None:
                        req_id = msg["id"]
                        method = str(msg.get("method") or "")
                        if method == "ping":
                            self._acp_write_json(proc, stdin_lock, {"jsonrpc": "2.0", "id": req_id, "result": {}})
                        elif method in ("session/request_permission", "approval/request", "user-questions/request"):
                            self._acp_write_json(
                                proc,
                                stdin_lock,
                                {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}, "cancelled": True}},
                            )
                        else:
                            self._acp_write_json(
                                proc,
                                stdin_lock,
                                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported: {method}"}},
                            )
                        continue
                    if "method" in msg:
                        method = str(msg.get("method") or "")
                        if method in ("session/update", "notifications/message"):
                            piece = self._extract_acp_update_text(msg.get("params"))
                            if piece:
                                assistant_chunks.append(piece)
                        continue
                    resp_id = msg.get("id")
                    with rpc_lock:
                        slot = pending_rpc.get(resp_id)
                        if slot is None and resp_id is not None:
                            slot = pending_rpc.get(str(resp_id))
                        if slot is not None:
                            slot["response"] = msg
                            slot["event"].set()
            except Exception:  # noqa: BLE001
                pass
            finally:
                with rpc_lock:
                    for slot in pending_rpc.values():
                        slot["eof"] = True
                        slot["event"].set()

        def _call_rpc(method: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
            with rpc_lock:
                id_seq["val"] += 1
                req_id = id_seq["val"]
                ev = threading.Event()
                slot: dict[str, Any] = {"event": ev, "response": None, "eof": False}
                pending_rpc[req_id] = slot
                pending_rpc[str(req_id)] = slot

            if not self._acp_write_json(proc, stdin_lock, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}):
                with rpc_lock:
                    pending_rpc.pop(req_id, None)
                    pending_rpc.pop(str(req_id), None)
                return None, f"failed to write `{method}` to ACP stdin"

            try:
                while not ev.wait(0.05):
                    if time.monotonic() >= deadline:
                        return None, f"ACP deep_probe timed out after {timeout_sec}s during {method}"
                    if slot["eof"] or (proc.poll() is not None and not ev.is_set()):
                        drain_deadline = time.monotonic() + 2.0
                        while not ev.is_set() and not slot["eof"] and time.monotonic() < drain_deadline:
                            ev.wait(0.05)
                        if not ev.is_set():
                            return None, f"ACP server exited (code={proc.returncode}) before `{method}` response"
                return slot["response"], None
            finally:
                with rpc_lock:
                    pending_rpc.pop(req_id, None)
                    pending_rpc.pop(str(req_id), None)

        t_out = threading.Thread(target=_stdout_reader, daemon=True)
        t_err = threading.Thread(target=_stderr_reader, daemon=True)
        t_out.start()
        t_err.start()

        try:
            init_resp, init_err = _call_rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                    "clientInfo": {"name": "Web2Pc-harness", "version": "2.0.0"},
                },
            )
            stderr_text = "".join(stderr_chunks)
            if init_err or not init_resp or "error" in init_resp:
                err_obj = (init_resp or {}).get("error") if isinstance(init_resp, dict) else None
                return classify_fn(
                    status=self._extract_error_http_status(err_obj),
                    body={"error": err_obj} if err_obj is not None else None,
                    stderr=stderr_text,
                    sse_error=err_obj or init_err,
                    exception=TimeoutError(init_err) if init_err and "timed out" in init_err else None,
                )

            new_resp, new_err = _call_rpc("session/new", {"cwd": str(self.workspace), "mcpServers": []})
            stderr_text = "".join(stderr_chunks)
            if new_err or not new_resp or "error" in new_resp:
                err_obj = (new_resp or {}).get("error") if isinstance(new_resp, dict) else None
                return classify_fn(
                    status=self._extract_error_http_status(err_obj),
                    body={"error": err_obj} if err_obj is not None else None,
                    stderr=stderr_text,
                    sse_error=err_obj or new_err,
                    exception=TimeoutError(new_err) if new_err and "timed out" in new_err else None,
                )

            res_obj = new_resp.get("result") if isinstance(new_resp.get("result"), dict) else {}
            session_id = str(res_obj.get("sessionId") or res_obj.get("session_id") or "")
            # STRICT: Read-only passive model extraction; NEVER send session/set_config_option!
            detected_model = self._extract_acp_model_id(res_obj)
            if detected_model:
                with self._lock:
                    self._detected_models["acp_stdio"] = detected_model
                    if isinstance(worker_override, dict):
                        wid = str(worker_override.get("worker_id") or worker_override.get("id") or "").strip()
                        if wid:
                            self._detected_models[wid] = detected_model
            models_meta = res_obj.get("models")
            if isinstance(models_meta, dict) and isinstance(models_meta.get("availableModels"), list):
                models_list = list(models_meta["availableModels"])

            if not session_id:
                return classify_fn(
                    stderr=stderr_text,
                    sse_error="session/new returned empty sessionId",
                    model_id=detected_model,
                    models=models_list,
                )

            prompt_resp, prompt_err = _call_rpc(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "只回复两个字符：OK"}],
                },
            )
            stderr_text = "".join(stderr_chunks)
            if prompt_err or not prompt_resp or "error" in prompt_resp:
                err_obj = (prompt_resp or {}).get("error") if isinstance(prompt_resp, dict) else None
                status_hint = self._extract_error_http_status(err_obj)
                return classify_fn(
                    status=status_hint,
                    body={"error": err_obj} if err_obj is not None else None,
                    stderr=stderr_text,
                    sse_error=None if status_hint is not None else (err_obj or prompt_err),
                    exception=TimeoutError(prompt_err) if prompt_err and "timed out" in prompt_err else None,
                    model_id=detected_model,
                    models=models_list,
                )

            prompt_res = prompt_resp.get("result") if isinstance(prompt_resp.get("result"), dict) else {}
            result_text = self._extract_acp_result_text(prompt_res)
            streamed_text = "".join(assistant_chunks)
            combined = "\n".join(x for x in (streamed_text.strip(), result_text.strip()) if x).strip()
            stop_reason = str(prompt_res.get("stopReason") or "end_turn")
            if stop_reason in ("error", "failed", "cancelled"):
                return classify_fn(
                    body=prompt_res,
                    stderr=stderr_text,
                    sse_error=f"ACP stopReason={stop_reason}",
                    model_id=detected_model,
                    models=models_list,
                )
            return classify_fn(
                status=200,
                body=prompt_res,
                stderr=stderr_text,
                model_id=detected_model,
                content=combined,
                models=models_list,
            )
        finally:
            if session_id and proc.poll() is None:
                self._acp_write_json(
                    proc,
                    stdin_lock,
                    {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}},
                )
                time.sleep(0.03)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:  # noqa: BLE001
                        pass
            kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)

    # ------------------------------------------------------------------
    # Dispatch & Track Runners
    # ------------------------------------------------------------------

    def dispatch_task(
        self,
        task: dict,
        prompt_markdown: str,
        driver_name: str | None = None,
    ) -> dict:
        """Write prompt_r<round>.md and dispatch task via selected driver."""
        tag = str(task.get("tag") or "").strip()
        if not tag:
            return {
                "ok": False,
                "driver": driver_name or "none",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": "task['tag'] is required",
            }
        round_num = int(task.get("round") or 1)
        run_dir = self.workspace / ".harness" / "runs" / tag
        run_dir.mkdir(parents=True, exist_ok=True)
        prompt_path = run_dir / f"prompt_r{round_num}.md"
        raw_log_path = run_dir / f"raw_r{round_num}.log"
        prompt_path.write_text(prompt_markdown or "", encoding="utf-8", newline="\n")
        rel_raw_log = f".harness/runs/{tag}/raw_r{round_num}.log"

        with self._lock:
            self._external_reports.discard((tag, round_num))

        probe = self.probe_all(force_refresh=True)
        profile = self._load_worker_profile()
        wb = task.get("worker_binding") if isinstance(task.get("worker_binding"), dict) else {}
        worker_id = str(wb.get("worker_id") or "").strip()
        worker_override = self._find_worker_override(worker_id, profile) if worker_id else None
        override_driver = (
            str(worker_override.get("driver")).strip()
            if isinstance(worker_override, dict) and worker_override.get("driver")
            else None
        )
        chosen = driver_name or wb.get("driver") or override_driver or probe["recommended_driver"]
        if chosen and chosen not in TIER_BY_DRIVER:
            return {
                "ok": False,
                "driver": str(chosen),
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": f"unknown driver: {chosen}",
            }
        if not chosen:
            return {
                "ok": False,
                "driver": "none",
                "mode": "unready",
                "pid": None,
                "worker_session_id": None,
                "error": "No worker track is ready (effective_tier=L0). Start `python worker_ctl.py wait` or enable a driver.",
            }

        existing_session_id = wb.get("worker_session_id")

        if chosen == "mailbox_wait":
            return {
                "ok": True,
                "driver": "mailbox_wait",
                "mode": "queued_for_waiter",
                "pid": None,
                "worker_session_id": existing_session_id,
                "error": None,
            }
        if chosen == "spawn_cli":
            return self._dispatch_spawn_cli(
                tag=tag,
                round_num=round_num,
                prompt_markdown=prompt_markdown,
                prompt_path=prompt_path,
                raw_log_path=raw_log_path,
                rel_raw_log=rel_raw_log,
                profile=profile,
                worker_id=worker_id,
                worker_override=worker_override,
            )
        if chosen == "acp_stdio":
            return self._dispatch_acp_stdio(
                tag=tag,
                round_num=round_num,
                prompt_markdown=prompt_markdown,
                prompt_path=prompt_path,
                raw_log_path=raw_log_path,
                rel_raw_log=rel_raw_log,
                existing_session_id=existing_session_id,
                profile=profile,
                worker_id=worker_id,
                worker_override=worker_override,
            )
        if chosen == "host_bridge":
            return self._dispatch_host_bridge(
                tag=tag,
                round_num=round_num,
                prompt_markdown=prompt_markdown,
                raw_log_path=raw_log_path,
                rel_raw_log=rel_raw_log,
                existing_session_id=existing_session_id,
                profile=profile,
                worker_id=worker_id,
                worker_override=worker_override,
            )
        return {
            "ok": False,
            "driver": str(chosen),
            "mode": "error",
            "pid": None,
            "worker_session_id": None,
            "error": f"unsupported driver: {chosen}",
        }

    # ------------------------------------------------------------------
    # Track C: `spawn_cli` (Dual timers + Exit auto-fallback report)
    # ------------------------------------------------------------------

    def _dispatch_spawn_cli(
        self,
        *,
        tag: str,
        round_num: int,
        prompt_markdown: str,
        prompt_path: Path,
        raw_log_path: Path,
        rel_raw_log: str,
        profile: dict[str, Any],
        worker_id: str = "",
        worker_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._merged_track_cfg("spawn_cli", profile, cfg_override=worker_override)
        raw_argv = self._resolve_spawn_cli_argv(profile, cfg_override=worker_override)
        if not raw_argv:
            return {
                "ok": False,
                "driver": "spawn_cli",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": "spawn_cli argv is not configured",
            }

        substituted_argv: list[str] = []
        replacements = {
            "{prompt_file}": str(prompt_path),
            "{prompt}": prompt_markdown,
            "{tag}": tag,
            "{round}": str(round_num),
            "{workspace}": str(self.workspace),
        }
        for token in raw_argv:
            item = str(token)
            for placeholder, val in replacements.items():
                if placeholder in item:
                    item = item.replace(placeholder, val)
            substituted_argv.append(item)

        if cfg.get("append_prompt") is True:
            substituted_argv.extend(["--", prompt_markdown])

        norm_argv, err = normalize_spawn_argv(
            substituted_argv,
            workspace=self.workspace,
            shell_mode=str(cfg.get("shell_mode") or "auto"),
        )
        if err or not norm_argv:
            return {
                "ok": False,
                "driver": "spawn_cli",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": err or "failed to normalize spawn_cli argv",
            }

        session_id = f"cli_{uuid.uuid4().hex[:10]}"
        extra_env = {
            "PC_HARNESS_URL": self.server_base_url,
            "PC_HARNESS_TOKEN": self.local_token,
            "PC_HARNESS_TAG": tag,
            "PC_HARNESS_ROUND": str(round_num),
            "PC_HARNESS_SESSION_ID": session_id,
            "PC_HARNESS_DRIVER": "spawn_cli",
            "PC_HARNESS_PROMPT_FILE": str(prompt_path),
            "PC_HARNESS_RAW_LOG": rel_raw_log,
        }
        if worker_id:
            extra_env["PC_HARNESS_WORKER_ID"] = worker_id
        if isinstance(cfg.get("env"), dict):
            for k, v in cfg["env"].items():
                extra_env[str(k)] = str(v)
        worker_env = build_worker_env(extra_env=extra_env, allowlist=cfg.get("env_allowlist"))

        idle_timeout = float(cfg.get("idle_timeout_sec", DEFAULT_IDLE_TIMEOUT_SEC))
        wall_timeout = float(cfg.get("wall_timeout_sec", DEFAULT_WALL_TIMEOUT_SEC))
        exit_grace = float(cfg.get("exit_grace_sec", DEFAULT_EXIT_GRACE_SEC))

        raw_log_path.write_text("", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                norm_argv,
                cwd=str(self.workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=worker_env,
                shell=False,
                **_popen_platform_kwargs(),
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "driver": "spawn_cli",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": f"Popen failed: {exc}",
            }

        abort_event = threading.Event()
        run_rec = {
            "tag": tag,
            "round": round_num,
            "driver": "spawn_cli",
            "worker_id": worker_id,
            "model_id": str(cfg.get("model_id") or cfg.get("model") or ""),
            "proc": proc,
            "pid": proc.pid,
            "worker_session_id": session_id,
            "abort_event": abort_event,
        }
        with self._lock:
            self._active_runs[tag] = run_rec

        monitor = threading.Thread(
            target=self._monitor_spawn_cli,
            kwargs={
                "tag": tag,
                "round_num": round_num,
                "proc": proc,
                "session_id": session_id,
                "raw_log_path": raw_log_path,
                "rel_raw_log": rel_raw_log,
                "idle_timeout": idle_timeout,
                "wall_timeout": wall_timeout,
                "exit_grace": exit_grace,
                "abort_event": abort_event,
            },
            daemon=True,
            name=f"spawn-cli-{tag}-r{round_num}",
        )
        monitor.start()

        return {
            "ok": True,
            "driver": "spawn_cli",
            "mode": "spawned",
            "pid": proc.pid,
            "worker_session_id": session_id,
            "error": None,
        }

    def _monitor_spawn_cli(
        self,
        *,
        tag: str,
        round_num: int,
        proc: subprocess.Popen,
        session_id: str,
        raw_log_path: Path,
        rel_raw_log: str,
        idle_timeout: float,
        wall_timeout: float,
        exit_grace: float,
        abort_event: threading.Event,
    ) -> None:
        log_lock = threading.Lock()
        state = {"last_activity": time.monotonic()}
        started = state["last_activity"]
        chunks: list[str] = []

        def _pump(pipe, stream_name: str, prefix: str = "") -> None:
            if pipe is None:
                return
            line_buf = ""
            try:
                while True:
                    data = os.read(pipe.fileno(), 4096)
                    if not data:
                        break
                    text = _decode_chunk(data)
                    safe_text = _redact_secrets(text, self.local_token)
                    with log_lock:
                        state["last_activity"] = time.monotonic()
                        chunks.append(safe_text)
                        try:
                            with open(raw_log_path, "a", encoding="utf-8", newline="\n") as fh:
                                if prefix:
                                    fh.write(prefix)
                                fh.write(safe_text)
                                fh.flush()
                        except OSError:
                            pass
                    line_buf += safe_text.replace("\r\n", "\n").replace("\r", "\n")
                    while "\n" in line_buf:
                        ln, line_buf = line_buf.split("\n", 1)
                        if ln:
                            self._emit_log(tag, round_num, stream_name, ln)
            except Exception:  # noqa: BLE001
                pass
            finally:
                if line_buf:
                    self._emit_log(tag, round_num, stream_name, line_buf)
                try:
                    pipe.close()
                except Exception:  # noqa: BLE001
                    pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, "stdout", ""), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, "stderr", ""), daemon=True)
        t_out.start()
        t_err.start()

        timeout_reason: str | None = None
        while proc.poll() is None:
            if abort_event.wait(0.05):
                kill_process_tree(proc.pid)
                break
            now_mono = time.monotonic()
            with log_lock:
                idle_elapsed = now_mono - state["last_activity"]
            wall_elapsed = now_mono - started
            if idle_elapsed >= idle_timeout:
                timeout_reason = f"spawn_cli idle timeout exceeded ({idle_timeout:.1f}s without output)"
                kill_process_tree(proc.pid)
                break
            if wall_elapsed >= wall_timeout:
                timeout_reason = f"spawn_cli wall timeout exceeded ({wall_timeout:.1f}s)"
                kill_process_tree(proc.pid)
                break

        try:
            proc.wait(timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        t_out.join(timeout=1.5)
        t_err.join(timeout=1.5)

        with self._lock:
            cur = self._active_runs.get(tag)
            if cur and cur.get("proc") is proc:
                self._active_runs.pop(tag, None)

        if abort_event.is_set():
            return

        if timeout_reason:
            full_text = "".join(chunks)
            tail = extract_digest(full_text, max_chars=450)
            digest = f"{timeout_reason}\n{tail}".strip() if tail else timeout_reason
            self._emit_event(
                {
                    "tag": tag,
                    "round": round_num,
                    "driver": "spawn_cli",
                    "worker_session_id": session_id,
                    "status": "failed",
                    "digest": digest,
                    "verify_exit_code": proc.returncode,
                    "verify_summary": timeout_reason,
                    "question": None,
                    "raw_log_path": rel_raw_log,
                }
            )
            return

        # Wait grace window so any explicit `worker_ctl.py report` sent just before exit lands first
        if abort_event.wait(max(0.0, exit_grace)):
            return
        with self._lock:
            if (tag, round_num) in self._external_reports:
                return

        rc = proc.returncode if proc.returncode is not None else -1
        full_text = "".join(chunks)
        has_fence = bool(_DIGEST_FENCE_RE.search(full_text))
        digest = extract_digest(full_text)
        if rc == 0 and has_fence:
            status = "done"
            digest = digest or "Completed with ===DIGEST=== block."
        elif rc == 0:
            status = "exited_without_report"
            digest = digest or "Worker process exited (code 0) without explicit report or ===DIGEST=== fence."
        else:
            status = "failed"
            digest = digest or f"Worker process failed with exit code {rc}."

        self._emit_event(
            {
                "tag": tag,
                "round": round_num,
                "driver": "spawn_cli",
                "worker_session_id": session_id,
                "status": status,
                "digest": digest,
                "verify_exit_code": rc if status == "failed" else None,
                "verify_summary": f"process exit_code={rc}",
                "question": None,
                "raw_log_path": rel_raw_log,
            }
        )

    # ------------------------------------------------------------------
    # Track B: `acp_stdio` (JSON-RPC 2.0 over stdio + permission gate)
    # ------------------------------------------------------------------

    def _dispatch_acp_stdio(
        self,
        *,
        tag: str,
        round_num: int,
        prompt_markdown: str,
        prompt_path: Path,
        raw_log_path: Path,
        rel_raw_log: str,
        existing_session_id: str | None,
        profile: dict[str, Any],
        worker_id: str = "",
        worker_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._merged_track_cfg("acp_stdio", profile, cfg_override=worker_override)
        raw_argv, _, _ = self._resolve_acp_argv(profile, cfg_override=worker_override)
        if not raw_argv:
            return {
                "ok": False,
                "driver": "acp_stdio",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": "no ACP executable configured or discovered",
            }
        norm_argv, err = normalize_spawn_argv(
            raw_argv,
            workspace=self.workspace,
            shell_mode=str(cfg.get("shell_mode") or "auto"),
            prefer_stdio=True,
        )
        if err or not norm_argv:
            return {
                "ok": False,
                "driver": "acp_stdio",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": err or "failed to normalize ACP argv",
            }

        extra_env = {
            "PC_HARNESS_URL": self.server_base_url,
            "PC_HARNESS_TOKEN": self.local_token,
            "PC_HARNESS_TAG": tag,
            "PC_HARNESS_ROUND": str(round_num),
            "PC_HARNESS_DRIVER": "acp_stdio",
            "PC_HARNESS_PROMPT_FILE": str(prompt_path),
            "PC_HARNESS_RAW_LOG": rel_raw_log,
        }
        if worker_id:
            extra_env["PC_HARNESS_WORKER_ID"] = worker_id
        if isinstance(cfg.get("env"), dict):
            for k, v in cfg["env"].items():
                extra_env[str(k)] = str(v)
        worker_env = build_worker_env(extra_env=extra_env, allowlist=cfg.get("env_allowlist"))

        idle_timeout = float(cfg.get("idle_timeout_sec", DEFAULT_IDLE_TIMEOUT_SEC))
        wall_timeout = float(cfg.get("wall_timeout_sec", DEFAULT_WALL_TIMEOUT_SEC))
        handshake_timeout = float(cfg.get("handshake_timeout_sec", 15.0))
        include_thoughts = bool(cfg.get("include_thoughts", False))
        log_thoughts = bool(cfg.get("log_thoughts", False))

        raw_log_path.write_text("", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                norm_argv,
                cwd=str(self.workspace),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=worker_env,
                shell=False,
                **_popen_platform_kwargs(),
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "driver": "acp_stdio",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": f"ACP Popen failed: {exc}",
            }

        abort_event = threading.Event()
        handshake_done = threading.Event()
        configured_model = str(cfg.get("model_id") or cfg.get("model") or "")
        handshake_state: dict[str, Any] = {
            "ok": False,
            "session_id": None,
            "mode": "session_new",
            "model_id": configured_model,
            "error": None,
        }
        stdin_lock = threading.Lock()

        run_rec: dict[str, Any] = {
            "tag": tag,
            "round": round_num,
            "driver": "acp_stdio",
            "worker_id": worker_id,
            "model_id": configured_model,
            "proc": proc,
            "pid": proc.pid,
            "worker_session_id": existing_session_id,
            "abort_event": abort_event,
            "stdin_lock": stdin_lock,
        }
        with self._lock:
            self._active_runs[tag] = run_rec

        worker_thread = threading.Thread(
            target=self._run_acp_session,
            kwargs={
                "tag": tag,
                "round_num": round_num,
                "proc": proc,
                "stdin_lock": stdin_lock,
                "prompt_markdown": prompt_markdown,
                "existing_session_id": existing_session_id,
                "raw_log_path": raw_log_path,
                "rel_raw_log": rel_raw_log,
                "idle_timeout": idle_timeout,
                "wall_timeout": wall_timeout,
                "include_thoughts": include_thoughts,
                "log_thoughts": log_thoughts,
                "abort_event": abort_event,
                "handshake_done": handshake_done,
                "handshake_state": handshake_state,
                "run_rec": run_rec,
            },
            daemon=True,
            name=f"acp-stdio-{tag}-r{round_num}",
        )
        worker_thread.start()

        if not handshake_done.wait(timeout=handshake_timeout):
            abort_event.set()
            kill_process_tree(proc.pid)
            return {
                "ok": False,
                "driver": "acp_stdio",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": f"ACP initialize/session handshake timed out after {handshake_timeout}s",
            }
        if not handshake_state["ok"]:
            abort_event.set()
            kill_process_tree(proc.pid)
            return {
                "ok": False,
                "driver": "acp_stdio",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": str(handshake_state.get("error") or "ACP handshake failed"),
            }

        return {
            "ok": True,
            "driver": "acp_stdio",
            "mode": str(handshake_state["mode"]),
            "pid": proc.pid,
            "worker_session_id": handshake_state["session_id"],
            "model_id": str(handshake_state.get("model_id") or ""),
            "error": None,
        }

    def _acp_write_json(self, proc: subprocess.Popen, stdin_lock: threading.Lock, obj: dict[str, Any]) -> bool:
        if proc.stdin is None or proc.poll() is not None:
            return False
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with stdin_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
                return True
            except OSError:
                return False

    _ACP_THOUGHT_KINDS: tuple[str, ...] = (
        "agent_thought_chunk",
        "thought_chunk",
        "reasoning_chunk",
        "thought",
    )

    @staticmethod
    def _extract_acp_content_text(upd: dict[str, Any]) -> str:
        content = upd.get("content")
        if isinstance(content, dict):
            if content.get("type") in (None, "text") and isinstance(content.get("text"), str):
                return content["text"]
        elif isinstance(content, list):
            parts = [
                c["text"]
                for c in content
                if isinstance(c, dict) and c.get("type") in (None, "text") and isinstance(c.get("text"), str)
            ]
            if parts:
                return "".join(parts)
        for key in ("text", "delta", "chunk"):
            if isinstance(upd.get(key), str):
                return upd[key]
        return ""

    @staticmethod
    def _extract_acp_update_text(params: Any, *, include_thoughts: bool = False) -> str:
        """Extract streamed assistant text from diverse ACP `session/update` payload shapes."""
        if not isinstance(params, dict):
            return ""
        upd = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(upd.get("sessionUpdate") or upd.get("type") or "")
        # Ignore echoed user message chunks and (by default) reasoning/thought chunks
        if kind == "user_message_chunk":
            return ""
        if not include_thoughts and kind in DriverRegistry._ACP_THOUGHT_KINDS:
            return ""
        return DriverRegistry._extract_acp_content_text(upd)

    @staticmethod
    def _extract_acp_thought_text(params: Any) -> str:
        """Extract reasoning/thought chunk text from ACP `session/update` payload."""
        if not isinstance(params, dict):
            return ""
        upd = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(upd.get("sessionUpdate") or upd.get("type") or "")
        if kind not in DriverRegistry._ACP_THOUGHT_KINDS:
            return ""
        return DriverRegistry._extract_acp_content_text(upd)

    @staticmethod
    def _extract_acp_result_text(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        for key in ("text", "output", "message", "summary"):
            if isinstance(result.get(key), str) and result[key]:
                return result[key]
        content = result.get("content")
        if isinstance(content, list):
            return "".join(
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and isinstance(c.get("text"), str)
            )
        if isinstance(content, dict) and isinstance(content.get("text"), str):
            return content["text"]
        return ""

    @staticmethod
    def _parse_permission_question(params: Any) -> tuple[str, list[str], list[Any]]:
        if not isinstance(params, dict):
            return "Permission approval requested by ACP worker", ["allow", "deny"], []
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        prompt_str = str(
            params.get("prompt")
            or params.get("question")
            or params.get("title")
            or params.get("message")
            or tool_call.get("title")
            or tool_call.get("name")
            or "ACP worker requested permission approval"
        )
        raw_options = params.get("options")
        labels: list[str] = []
        raw_list: list[Any] = []
        if isinstance(raw_options, list) and raw_options:
            raw_list = raw_options
            for opt in raw_options:
                if isinstance(opt, dict):
                    lbl = opt.get("optionId") or opt.get("id") or opt.get("name") or opt.get("label")
                    if lbl:
                        labels.append(str(lbl))
                elif opt is not None:
                    labels.append(str(opt))
        if not labels:
            labels = ["allow", "deny"]
        return prompt_str, labels, raw_list

    @staticmethod
    def _build_permission_result(answer: str | None, cancelled: bool, raw_options: list[Any]) -> dict[str, Any]:
        if cancelled or answer is None:
            return {"outcome": {"outcome": "cancelled"}, "cancelled": True}

        ans = str(answer).strip()
        ans_low = ans.lower()
        selected_id = ans

        dict_opts = [o for o in raw_options if isinstance(o, dict)]
        if dict_opts:
            matched: str | None = None
            for opt in dict_opts:
                oid = str(opt.get("optionId") or opt.get("id") or "")
                name = str(opt.get("name") or opt.get("label") or "")
                if ans_low in (oid.lower(), name.lower()) and oid:
                    matched = oid
                    break
            if matched is None:
                want_allow = ans_low in ("allow", "approve", "approved", "yes", "y", "ok", "true", "allow_once", "allow-once")
                want_deny = ans_low in ("deny", "reject", "rejected", "no", "n", "false", "cancel")
                for opt in dict_opts:
                    oid = str(opt.get("optionId") or opt.get("id") or "")
                    kind = str(opt.get("kind") or oid).lower()
                    if want_allow and ("allow" in kind or "approve" in kind):
                        matched = oid
                        break
                    if want_deny and ("reject" in kind or "deny" in kind):
                        matched = oid
                        break
            if matched:
                selected_id = matched

        return {
            "outcome": {
                "outcome": "selected",
                "optionId": selected_id,
            },
            "optionId": selected_id,
            "answer": ans,
        }

    def _run_acp_session(
        self,
        *,
        tag: str,
        round_num: int,
        proc: subprocess.Popen,
        stdin_lock: threading.Lock,
        prompt_markdown: str,
        existing_session_id: str | None,
        raw_log_path: Path,
        rel_raw_log: str,
        idle_timeout: float,
        wall_timeout: float,
        include_thoughts: bool = False,
        log_thoughts: bool = False,
        abort_event: threading.Event,
        handshake_done: threading.Event,
        handshake_state: dict[str, Any],
        run_rec: dict[str, Any],
    ) -> None:
        log_lock = threading.Lock()
        activity = {"last": time.monotonic(), "awaiting_gate": False}
        started = activity["last"]
        pending_rpc: dict[Any, dict[str, Any]] = {}
        rpc_lock = threading.Lock()
        assistant_chunks: list[str] = []
        stderr_chunks: list[str] = []
        id_seq = {"val": 0}

        def _append_log(line: str) -> None:
            safe = _redact_secrets(line, self.local_token)
            with log_lock:
                activity["last"] = time.monotonic()
                try:
                    with open(raw_log_path, "a", encoding="utf-8", newline="\n") as fh:
                        fh.write(safe if safe.endswith("\n") else safe + "\n")
                        fh.flush()
                except OSError:
                    pass

        def _stderr_reader() -> None:
            if proc.stderr is None:
                return
            try:
                for raw_line in iter(proc.stderr.readline, b""):
                    if not raw_line:
                        break
                    txt = _decode_chunk(raw_line)
                    stderr_chunks.append(txt)
                    clean_ln = txt.rstrip("\r\n")
                    _append_log(f"[stderr] {clean_ln}")
                    if clean_ln:
                        self._emit_log(tag, round_num, "stderr", clean_ln)
            except Exception:  # noqa: BLE001
                pass

        def _stdout_reader() -> None:
            if proc.stdout is None:
                return
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    if not raw_line:
                        break
                    txt = _decode_chunk(raw_line).strip()
                    if not txt:
                        continue
                    _append_log(txt)
                    try:
                        msg = json.loads(txt)
                    except json.JSONDecodeError:
                        assistant_chunks.append(txt + "\n")
                        self._emit_log(tag, round_num, "stdout", txt)
                        continue
                    if not isinstance(msg, dict):
                        continue

                    # 1. Server-initiated JSON-RPC Request (has both 'id' and 'method')
                    if "method" in msg and "id" in msg and msg["id"] is not None:
                        req_id = msg["id"]
                        method = str(msg.get("method") or "")
                        params = msg.get("params")
                        if method in (
                            "session/request_permission",
                            "approval/request",
                            "user-questions/request",
                        ):
                            threading.Thread(
                                target=_handle_permission_gate,
                                args=(req_id, params),
                                daemon=True,
                            ).start()
                        elif method == "ping":
                            self._acp_write_json(proc, stdin_lock, {"jsonrpc": "2.0", "id": req_id, "result": {}})
                        else:
                            self._acp_write_json(
                                proc,
                                stdin_lock,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                                },
                            )
                        continue

                    # 2. JSON-RPC Notification ('method' without 'id')
                    if "method" in msg:
                        method = str(msg.get("method") or "")
                        if method in ("session/update", "notifications/message"):
                            params = msg.get("params")
                            piece = self._extract_acp_update_text(params, include_thoughts=include_thoughts)
                            if piece:
                                assistant_chunks.append(piece)
                                for ln in piece.splitlines():
                                    if ln:
                                        self._emit_log(tag, round_num, "acp", ln)
                            else:
                                thought_piece = self._extract_acp_thought_text(params) if log_thoughts else ""
                                if thought_piece:
                                    for ln in thought_piece.splitlines():
                                        if ln:
                                            self._emit_log(tag, round_num, "thought", ln)
                                else:
                                    tool_ln = self._extract_acp_tool_update_line(params)
                                    if tool_ln:
                                        self._emit_log(tag, round_num, "acp", tool_ln)
                        continue

                    # 3. JSON-RPC Response ('id' without 'method')
                    resp_id = msg.get("id")
                    with rpc_lock:
                        slot = pending_rpc.get(resp_id)
                        if slot is None and resp_id is not None:
                            slot = pending_rpc.get(str(resp_id))
                        if slot is not None:
                            slot["response"] = msg
                            slot["event"].set()
            except Exception:  # noqa: BLE001
                pass
            finally:
                with rpc_lock:
                    for slot in pending_rpc.values():
                        slot["eof"] = True
                        slot["event"].set()

        def _handle_permission_gate(req_id: Any, params: Any) -> None:
            prompt_str, option_labels, raw_options = self._parse_permission_question(params)
            gate = _PendingInteraction(tag=tag, round_num=round_num, options_raw=raw_options)
            with self._lock:
                self._pending_gates[(tag, round_num)] = gate
                cur_sid = run_rec.get("worker_session_id")
                cur_model = str(run_rec.get("model_id") or "")
            with log_lock:
                activity["awaiting_gate"] = True

            self._emit_log(tag, round_num, "acp", f"[permission] {prompt_str}")
            self._emit_event(
                {
                    "tag": tag,
                    "round": round_num,
                    "driver": "acp_stdio",
                    "worker_session_id": cur_sid,
                    "model_id": cur_model,
                    "status": "awaiting_approval",
                    "digest": f"Awaiting approval: {prompt_str[:240]}",
                    "verify_exit_code": None,
                    "verify_summary": "",
                    "question": {"prompt": prompt_str, "options": option_labels},
                    "raw_log_path": rel_raw_log,
                }
            )

            while not gate.event.wait(0.1):
                if abort_event.is_set() or proc.poll() is not None:
                    gate.cancelled = True
                    break
                if (time.monotonic() - started) >= wall_timeout:
                    gate.cancelled = True
                    break

            with log_lock:
                activity["awaiting_gate"] = False
                activity["last"] = time.monotonic()
            with self._lock:
                if self._pending_gates.get((tag, round_num)) is gate:
                    self._pending_gates.pop((tag, round_num), None)

            res_payload = self._build_permission_result(gate.answer, gate.cancelled, raw_options)
            self._acp_write_json(
                proc,
                stdin_lock,
                {"jsonrpc": "2.0", "id": req_id, "result": res_payload},
            )

        def _call_rpc(method: str, params: dict[str, Any], wait_for_turn: bool = False) -> tuple[dict[str, Any] | None, str | None]:
            with rpc_lock:
                id_seq["val"] += 1
                req_id = id_seq["val"]
                ev = threading.Event()
                slot: dict[str, Any] = {"event": ev, "response": None, "eof": False}
                pending_rpc[req_id] = slot
                pending_rpc[str(req_id)] = slot

            sent = self._acp_write_json(
                proc,
                stdin_lock,
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            )
            if not sent:
                return None, f"failed to write JSON-RPC `{method}` to ACP stdin"

            try:
                while not ev.wait(0.05):
                    if abort_event.is_set():
                        return None, "aborted"
                    now_m = time.monotonic()
                    if (now_m - started) >= wall_timeout:
                        return None, f"ACP wall timeout ({wall_timeout:.1f}s) during {method}"
                    with log_lock:
                        in_gate = activity["awaiting_gate"]
                        idle_el = now_m - activity["last"]
                    if not in_gate and idle_el >= idle_timeout:
                        return None, f"ACP idle timeout ({idle_timeout:.1f}s) during {method}"
                    if slot["eof"] or (proc.poll() is not None and not ev.is_set()):
                        drain_deadline = time.monotonic() + 2.0
                        while not ev.is_set() and not slot["eof"] and time.monotonic() < drain_deadline:
                            ev.wait(0.05)
                        if not ev.is_set():
                            return None, f"ACP server exited (code={proc.returncode}) before `{method}` response"
                return slot["response"], None
            finally:
                with rpc_lock:
                    pending_rpc.pop(req_id, None)
                    pending_rpc.pop(str(req_id), None)

        t_out = threading.Thread(target=_stdout_reader, daemon=True)
        t_err = threading.Thread(target=_stderr_reader, daemon=True)
        t_out.start()
        t_err.start()

        try:
            init_resp, init_err = _call_rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "Web2Pc-harness", "version": "2.0.0"},
                },
            )
            if init_err or not init_resp or "error" in init_resp:
                err_detail = init_err or json.dumps((init_resp or {}).get("error"))
                handshake_state["error"] = f"ACP initialize failed: {err_detail}"
                handshake_done.set()
                return

            session_id: str | None = None
            mode = "session_new"
            detected_model = str(run_rec.get("model_id") or "")
            if existing_session_id:
                load_resp, load_err = _call_rpc(
                    "session/load",
                    {
                        "sessionId": str(existing_session_id),
                        "cwd": str(self.workspace),
                        "mcpServers": [],
                    },
                )
                if not load_err and load_resp and "error" not in load_resp:
                    res_obj = load_resp.get("result") if isinstance(load_resp.get("result"), dict) else {}
                    session_id = str(res_obj.get("sessionId") or res_obj.get("session_id") or existing_session_id)
                    mode = "session_resumed"
                    m_hint = self._extract_acp_model_id(res_obj)
                    if m_hint:
                        detected_model = m_hint

            if not session_id:
                new_resp, new_err = _call_rpc(
                    "session/new",
                    {
                        "cwd": str(self.workspace),
                        "mcpServers": [],
                    },
                )
                if new_err or not new_resp or "error" in new_resp:
                    err_detail = new_err or json.dumps((new_resp or {}).get("error"))
                    handshake_state["error"] = f"ACP session/new failed: {err_detail}"
                    handshake_done.set()
                    return
                res_obj = new_resp.get("result") if isinstance(new_resp.get("result"), dict) else {}
                session_id = str(
                    res_obj.get("sessionId")
                    or res_obj.get("session_id")
                    or f"acp_{uuid.uuid4().hex[:10]}"
                )
                mode = "session_new"
                m_hint = self._extract_acp_model_id(res_obj)
                if m_hint:
                    detected_model = m_hint

            if detected_model:
                with self._lock:
                    self._detected_models["acp_stdio"] = detected_model
                    wid = str(run_rec.get("worker_id") or "").strip()
                    if wid:
                        self._detected_models[wid] = detected_model

            run_rec["worker_session_id"] = session_id
            run_rec["model_id"] = detected_model
            handshake_state["ok"] = True
            handshake_state["session_id"] = session_id
            handshake_state["mode"] = mode
            handshake_state["model_id"] = detected_model
            handshake_done.set()

            prompt_resp, prompt_err = _call_rpc(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt_markdown}],
                },
                wait_for_turn=True,
            )
            if abort_event.is_set():
                return

            streamed_text = "".join(assistant_chunks)
            if prompt_err or not prompt_resp or "error" in prompt_resp:
                err_msg = prompt_err or json.dumps((prompt_resp or {}).get("error"))
                stderr_tail = extract_digest("".join(stderr_chunks), max_chars=240)
                combined_err = f"{err_msg}\n{stderr_tail}".strip() if stderr_tail else str(err_msg)
                self._emit_event(
                    {
                        "tag": tag,
                        "round": round_num,
                        "driver": "acp_stdio",
                        "worker_session_id": session_id,
                        "model_id": detected_model,
                        "status": "failed",
                        "digest": extract_digest(combined_err) or combined_err[:500],
                        "verify_exit_code": proc.returncode,
                        "verify_summary": str(err_msg)[:200],
                        "question": None,
                        "raw_log_path": rel_raw_log,
                    }
                )
                return

            result_obj = prompt_resp.get("result")
            result_text = self._extract_acp_result_text(result_obj)
            combined_output = f"{streamed_text}\n{result_text}".strip() if result_text else streamed_text
            digest = extract_digest(combined_output) or "ACP session/prompt turn completed."
            stop_reason = result_obj.get("stopReason") if isinstance(result_obj, dict) else "end_turn"
            status = "failed" if stop_reason in ("error", "failed", "cancelled") else "done"

            self._emit_event(
                {
                    "tag": tag,
                    "round": round_num,
                    "driver": "acp_stdio",
                    "worker_session_id": session_id,
                    "model_id": detected_model,
                    "status": status,
                    "digest": digest,
                    "verify_exit_code": None,
                    "verify_summary": f"stopReason={stop_reason}",
                    "question": None,
                    "raw_log_path": rel_raw_log,
                }
            )
        finally:
            handshake_done.set()
            kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:  # noqa: BLE001
                        pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            with self._lock:
                cur = self._active_runs.get(tag)
                if cur is run_rec:
                    self._active_runs.pop(tag, None)
                gate = self._pending_gates.pop((tag, round_num), None)
                if gate is not None:
                    gate.cancelled = True
                    gate.event.set()

    # ------------------------------------------------------------------
    # Track A: `host_bridge` (Loopback HTTP JSON-RPC 2.0 `POST /mcp`)
    # ------------------------------------------------------------------

    def _host_bridge_rpc(
        self,
        url: str,
        token: str,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Execute JSON-RPC 2.0 POST against `http://127.0.0.1:<port>/mcp` (JSON + SSE compatible)."""
        req_id = uuid.uuid4().hex[:10]
        body = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        opener = _loopback_opener()
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read().decode("utf-8", "replace")

        if "text/event-stream" in ctype:
            last_data: dict[str, Any] | None = None
            for line in raw.splitlines():
                line_s = line.strip()
                if line_s.startswith("data:"):
                    payload_s = line_s[5:].strip()
                    if not payload_s:
                        continue
                    try:
                        parsed = json.loads(payload_s)
                        if isinstance(parsed, dict):
                            last_data = parsed
                    except json.JSONDecodeError:
                        continue
            if last_data is not None:
                return last_data
            raise RuntimeError("Empty SSE response from host_bridge")

        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise RuntimeError("Non-object JSON-RPC response from host_bridge")
        return parsed

    def _dispatch_host_bridge(
        self,
        *,
        tag: str,
        round_num: int,
        prompt_markdown: str,
        raw_log_path: Path,
        rel_raw_log: str,
        existing_session_id: str | None,
        profile: dict[str, Any],
        worker_id: str = "",
        worker_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._merged_track_cfg("host_bridge", profile, cfg_override=worker_override)
        disc_path = Path(
            cfg.get("discovery_path")
            or os.environ.get("DSH_MCP_DISCOVERY_PATH")
            or (Path.home() / ".dsh" / "mcp-bridge.json")
        ).expanduser()
        disc = read_json_safe(disc_path)
        if not isinstance(disc, dict) or not disc.get("running"):
            return {
                "ok": False,
                "driver": "host_bridge",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": f"host_bridge discovery unavailable at {disc_path}",
            }

        host = str(disc.get("host") or "127.0.0.1")
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        port = int(disc.get("port") or 0)
        url = str(disc.get("url") or f"http://{connect_host}:{port}/mcp")
        token = str(disc.get("token") or cfg.get("token") or "")
        bridge_pid = int(disc["pid"]) if disc.get("pid") else None

        try:
            ping_resp = self._host_bridge_rpc(url, token, "ping", {}, timeout=5.0)
            if "error" in ping_resp:
                raise RuntimeError(str(ping_resp["error"]))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "driver": "host_bridge",
                "mode": "error",
                "pid": None,
                "worker_session_id": None,
                "error": f"host_bridge JSON-RPC ping failed: {exc}",
            }

        session_id = existing_session_id or cfg.get("session_id")
        abort_event = threading.Event()
        run_rec = {
            "tag": tag,
            "round": round_num,
            "driver": "host_bridge",
            "worker_id": worker_id,
            "model_id": str(cfg.get("model_id") or cfg.get("model") or ""),
            "pid": None,  # Never kill host GUI process on task abort!
            "host_pid": bridge_pid,
            "url": url,
            "token": token,
            "worker_session_id": session_id,
            "abort_event": abort_event,
        }
        with self._lock:
            self._active_runs[tag] = run_rec

        raw_log_path.write_text("", encoding="utf-8")
        t = threading.Thread(
            target=self._run_host_bridge_turn,
            kwargs={
                "tag": tag,
                "round_num": round_num,
                "url": url,
                "token": token,
                "prompt_markdown": prompt_markdown,
                "session_id": session_id,
                "raw_log_path": raw_log_path,
                "rel_raw_log": rel_raw_log,
                "cfg": cfg,
                "abort_event": abort_event,
                "run_rec": run_rec,
            },
            daemon=True,
            name=f"host-bridge-{tag}-r{round_num}",
        )
        t.start()

        return {
            "ok": True,
            "driver": "host_bridge",
            "mode": "host_rpc",
            "pid": None,
            "worker_session_id": session_id,
            "error": None,
        }

    def _run_host_bridge_turn(
        self,
        *,
        tag: str,
        round_num: int,
        url: str,
        token: str,
        prompt_markdown: str,
        session_id: str | None,
        raw_log_path: Path,
        rel_raw_log: str,
        cfg: dict[str, Any],
        abort_event: threading.Event,
        run_rec: dict[str, Any],
    ) -> None:
        wall_timeout = float(cfg.get("wall_timeout_sec", DEFAULT_WALL_TIMEOUT_SEC))
        tool_name = str(cfg.get("send_tool") or "dsh_send_message")
        model_hint = str(run_rec.get("model_id") or "")
        try:
            if not session_id:
                create_tool = str(cfg.get("create_session_tool") or "dsh_create_session")
                try:
                    c_resp = self._host_bridge_rpc(
                        url,
                        token,
                        "tools/call",
                        {"name": create_tool, "arguments": {"cwd": str(self.workspace)}},
                        timeout=15.0,
                    )
                    c_res = c_resp.get("result") if isinstance(c_resp.get("result"), dict) else {}
                    structured = c_res.get("structuredContent") if isinstance(c_res.get("structuredContent"), dict) else {}
                    session_id = structured.get("sessionId") or structured.get("id")
                    if not session_id and isinstance(c_res.get("content"), list):
                        for block in c_res["content"]:
                            if isinstance(block, dict) and isinstance(block.get("text"), str):
                                try:
                                     maybe = json.loads(block["text"])
                                     if isinstance(maybe, dict):
                                         session_id = maybe.get("sessionId") or maybe.get("id")
                                except json.JSONDecodeError:
                                    pass
                    if session_id:
                        run_rec["worker_session_id"] = str(session_id)
                except Exception:  # noqa: BLE001
                    pass

            tool_args: dict[str, Any] = {"message": prompt_markdown, "wait": True, "timeoutMs": int(wall_timeout * 1000)}
            if session_id:
                tool_args["sessionId"] = session_id
            if isinstance(cfg.get("extra_tool_args"), dict):
                tool_args.update(cfg["extra_tool_args"])

            resp = self._host_bridge_rpc(
                url,
                token,
                "tools/call",
                {"name": tool_name, "arguments": tool_args},
                timeout=wall_timeout + 30.0,
            )
            if abort_event.is_set():
                return

            safe_dump = _redact_secrets(json.dumps(resp, ensure_ascii=False, indent=2), token)
            raw_log_path.write_text(safe_dump + "\n", encoding="utf-8")

            if "error" in resp:
                err_str = json.dumps(resp["error"], ensure_ascii=False)
                self._emit_log(tag, round_num, "host_bridge", err_str)
                self._emit_event(
                    {
                        "tag": tag,
                        "round": round_num,
                        "driver": "host_bridge",
                        "worker_session_id": session_id,
                        "model_id": model_hint,
                        "status": "failed",
                        "digest": extract_digest(err_str) or err_str[:400],
                        "verify_exit_code": None,
                        "verify_summary": "host_bridge RPC error",
                        "question": None,
                        "raw_log_path": rel_raw_log,
                    }
                )
                return

            res_obj = resp.get("result") if isinstance(resp.get("result"), dict) else {}
            is_err = bool(res_obj.get("isError"))
            texts: list[str] = []
            for block in res_obj.get("content", []) if isinstance(res_obj.get("content"), list) else []:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    texts.append(block["text"])
            joined = "\n".join(texts).strip() or safe_dump
            for ln in joined.splitlines():
                if ln:
                    self._emit_log(tag, round_num, "host_bridge", ln)
            self._emit_event(
                {
                    "tag": tag,
                    "round": round_num,
                    "driver": "host_bridge",
                    "worker_session_id": session_id,
                    "model_id": model_hint,
                    "status": "failed" if is_err else "done",
                    "digest": extract_digest(joined) or "host_bridge call completed.",
                    "verify_exit_code": None,
                    "verify_summary": "host_bridge tools/call",
                    "question": None,
                    "raw_log_path": rel_raw_log,
                }
            )
        except Exception as exc:  # noqa: BLE001
            if abort_event.is_set():
                return
            self._emit_log(tag, round_num, "host_bridge", f"host_bridge request failed: {exc}")
            self._emit_event(
                {
                    "tag": tag,
                    "round": round_num,
                    "driver": "host_bridge",
                    "worker_session_id": session_id,
                    "model_id": model_hint,
                    "status": "failed",
                    "digest": f"host_bridge request failed: {exc}",
                    "verify_exit_code": None,
                    "verify_summary": "exception",
                    "question": None,
                    "raw_log_path": rel_raw_log,
                }
            )
        finally:
            with self._lock:
                if self._active_runs.get(tag) is run_rec:
                    self._active_runs.pop(tag, None)

    # ------------------------------------------------------------------
    # Interaction Gate & Task Abort
    # ------------------------------------------------------------------

    def answer_interaction(self, tag: str, round_num: int, answer: str) -> dict:
        """Deliver answer to pending permission/question gate (in-memory Event + answer_r<round>.json)."""
        tag_s = str(tag)
        rnd = int(round_num)
        ans_str = str(answer)
        ans_path = self.workspace / ".harness" / "runs" / tag_s / f"answer_r{rnd}.json"
        atomic_write_json(
            ans_path,
            {
                "ok": True,
                "tag": tag_s,
                "round": rnd,
                "answered": True,
                "answer": ans_str,
                "status": "running",
                "answered_at": time.time(),
            },
        )

        delivered_mem = False
        with self._lock:
            gate = self._pending_gates.get((tag_s, rnd))
            if gate is None:
                # Fallback if round_num differed slightly
                for (g_tag, _), cand in self._pending_gates.items():
                    if g_tag == tag_s:
                        gate = cand
                        break
            if gate is not None:
                gate.answer = ans_str
                gate.cancelled = False
                gate.event.set()
                delivered_mem = True

        return {
            "ok": True,
            "tag": tag_s,
            "round": rnd,
            "delivered_in_memory": delivered_mem,
            "answer_file": str(ans_path),
        }

    def abort_task(self, task: dict) -> dict:
        """Cancel ACP/Host session if active, kill process tree if pid present, resolve pending gates as cancelled."""
        tag_s = str(task.get("tag") or "")
        rnd = int(task.get("round") or 1)
        wb = task.get("worker_binding") if isinstance(task.get("worker_binding"), dict) else {}
        task_pid = wb.get("pid")

        with self._lock:
            run_rec = self._active_runs.pop(tag_s, None)
            cancelled_gates = False
            for key in list(self._pending_gates.keys()):
                if key[0] == tag_s:
                    gate = self._pending_gates.pop(key)
                    gate.cancelled = True
                    gate.answer = None
                    gate.event.set()
                    cancelled_gates = True

        if tag_s:
            ans_path = self.workspace / ".harness" / "runs" / tag_s / f"answer_r{rnd}.json"
            try:
                atomic_write_json(
                    ans_path,
                    {
                        "ok": True,
                        "tag": tag_s,
                        "round": rnd,
                        "answered": False,
                        "answer": None,
                        "status": "aborted",
                        "aborted_at": time.time(),
                    },
                )
            except OSError:
                pass

        killed = False
        if run_rec is not None:
            abort_ev = run_rec.get("abort_event")
            if isinstance(abort_ev, threading.Event):
                abort_ev.set()

            drv = run_rec.get("driver")
            proc = run_rec.get("proc")
            sid = run_rec.get("worker_session_id") or wb.get("worker_session_id")

            if drv == "acp_stdio" and isinstance(proc, subprocess.Popen):
                stdin_lock = run_rec.get("stdin_lock") or threading.Lock()
                if sid:
                    self._acp_write_json(
                        proc,
                        stdin_lock,
                        {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": str(sid)}},
                    )
                    time.sleep(0.05)
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                killed = kill_process_tree(proc.pid) or killed
            elif drv == "host_bridge" and sid:
                try:
                    self._host_bridge_rpc(
                        str(run_rec.get("url") or ""),
                        str(run_rec.get("token") or ""),
                        "tools/call",
                        {"name": "dsh_abort_session", "arguments": {"sessionId": str(sid)}},
                        timeout=3.0,
                    )
                except Exception:  # noqa: BLE001
                    pass
            elif isinstance(proc, subprocess.Popen):
                killed = kill_process_tree(proc.pid) or killed

        if task_pid is not None and (run_rec is None or run_rec.get("driver") != "host_bridge"):
            killed = kill_process_tree(task_pid) or killed

        return {
            "ok": True,
            "tag": tag_s,
            "killed": bool(killed),
            "cancelled_interaction": cancelled_gates,
        }

    def wait_idle(self, timeout: float = 3.0) -> bool:
        """Wait up to `timeout` seconds for active driver background threads to release log handles."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            with self._lock:
                if not self._active_runs:
                    return True
            time.sleep(0.02)
        with self._lock:
            return not self._active_runs

#!/usr/bin/env python3
"""pc-harness-mcp —— Web + 本地主从工作流独立编排 MCP 服务端（默认监听 0.0.0.0:15673）。

装配全部 HTTP / OAuth 2.0 / MCP Streamable HTTP & SSE / 油猴双槽位桥 / 本地 Worker 路由，
严格执行双层鉴权隔离（/mcp 与 /sse 允许本地 auth.token 或 OAuth Bearer；/bridge/* 与 /worker/*
仅允许本机 auth.token）。
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import queue
import signal
import sys
import threading
import time
import traceback
import urllib.parse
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

SERVER_NAME = "pc-harness-mcp"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"

LOG = logging.getLogger(SERVER_NAME)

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
        "state_file": ".oauth_state.json",
    },
    "workspace": {
        "root": str(HERE.parent),
        "ignored_dirs": [],
        "max_backup_bytes": 524288,
        "max_output_chars": 32000,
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
        "file": "logs/server.log",
        "level": "INFO",
    },
}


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
    persist_generated_token: bool = True,
) -> tuple[dict[str, Any], Path]:
    cfg_path = Path(config_path).resolve() if config_path else (HERE / "config.json")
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
        cfg.setdefault("workspace", {})["root"] = str(Path(workspace_override).resolve())
    if token_override:
        cfg.setdefault("auth", {})["token"] = str(token_override).strip()

    ws_sec = cfg.setdefault("workspace", {})
    ws_root = str(ws_sec.get("root") or ws_sec.get("default_dir") or HERE.parent).strip()
    ws_sec["root"] = str(Path(ws_root).resolve())

    auth_sec = cfg.setdefault("auth", {})
    if auth_sec.get("enabled", True) and is_placeholder_token(auth_sec.get("token")):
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


class HarnessMcpCore:
    """JSON-RPC 2.0 MCP protocol dispatcher backed by `HarnessOrchestrator`."""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        orchestrator: HarnessOrchestrator | None = None,
        bridge: BridgeLiteManager | None = None,
        start_monitor: bool = True,
    ) -> None:
        self.cfg = cfg
        self.started = time.time()
        self.stats: dict[str, Any] = {"requests": 0, "tool_calls": {}}
        self.lock = threading.Lock()

        host, port, _ = parse_listen_config(cfg)
        loopback_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        server_base_url = f"http://{loopback_host}:{port}"
        local_tok = str((cfg.get("auth") or {}).get("token") or "").strip()
        ws_root = Path(str((cfg.get("workspace") or {}).get("root") or HERE.parent)).resolve()

        self.bridge = bridge if bridge is not None else BridgeLiteManager()
        self.orchestrator = orchestrator or HarnessOrchestrator(
            workspace=ws_root,
            cfg=cfg,
            bridge=self.bridge,
            server_base_url=server_base_url,
            local_token=local_tok,
            start_monitor=start_monitor,
        )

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
                    "Call `harness_bootstrap` at session start to probe local worker tracks and read the Architect Contract. "
                    "Use `list_dir`/`find_files`/`grep_search`/`read_file` for read-only inspection, `harness_dispatch` to "
                    "assign coding work to the local worker (then STOP your turn immediately and wait for browser bridge wakeup), "
                    "`harness_audit` to inspect objective snapshot-based diffs, and `harness_resolve` to approve/rework/abort/answer."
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
            return {"tools": self.orchestrator.list_tools()}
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
            return self.orchestrator.call_tool(name, arguments)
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
        self.core.close()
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
            accept = self.headers.get("Accept") or ""
            if "text/event-stream" in accept:
                self._handle_mcp_sse_stream()
                return
            self._respond_json(
                405,
                {"error": "GET not supported on /mcp without Accept: text/event-stream; POST JSON-RPC there"},
                {"Allow": "POST, DELETE, OPTIONS"},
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
        bridge = self.server.core.bridge
        if path == "/bridge/status":
            self._respond_json(200, bridge.status_snapshot())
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
        if path in ("/bridge/pc-mcp-dual-bridge.user.js", "/bridge/pc-work-mcp-gemini.user.js"):
            self._handle_bridge_userscript()
            return
        self._respond_json(404, {"ok": False, "error": "bridge endpoint not found"})

    def _handle_bridge_post(self, path: str) -> None:
        bridge = self.server.core.bridge
        try:
            payload = self._read_json_body()
            if path in ("/bridge/session", "/bridge/heartbeat"):
                self._respond_json(200, bridge.register_session(payload))
                return
            if path == "/bridge/nudge_audit":
                self._respond_json(200, bridge.nudge_audit(payload))
                return
            if path == "/bridge/task_result":
                self._respond_json(200, bridge.report_task_result(payload))
                return
            if path.startswith("/bridge/tasks/") and path.endswith("/complete"):
                parts = [seg for seg in path.split("/") if seg]
                # /bridge/tasks/<id>/complete -> parts = ['bridge', 'tasks', '<id>', 'complete']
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

    def _handle_bridge_userscript(self) -> None:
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

        if not want_sse:
            status, resp = self.server.core.process_payload(payload, mcp_session_id=incoming_sid)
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
) -> tuple[HarnessHTTPServer, str, int]:
    host, port, retry_sec = parse_listen_config(cfg)
    mcp_core = core or HarnessMcpCore(cfg)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pc-harness-mcp —— 主从工作流编排 MCP 服务端")
    parser.add_argument("--config", default=None, help="配置文件路径（默认同目录 config.json）")
    parser.add_argument("--host", default=None, help="覆盖监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口（默认 15673）")
    parser.add_argument("--workspace", default=None, help="动态覆盖目标工作区根目录")
    parser.add_argument("--token", default=None, help="覆盖本地 auth.token")
    parser.add_argument("--dry-run", action="store_true", help="打印生效配置后退出")
    args = parser.parse_args(argv)

    cfg, cfg_path = load_or_init_config(
        args.config,
        host_override=args.host,
        port_override=args.port,
        workspace_override=args.workspace,
        token_override=args.token,
        persist_generated_token=not args.dry_run,
    )

    if args.dry_run:
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0

    setup_logging(cfg, base_dir=cfg_path.parent)

    srv, host, port = make_server(cfg, oauth_state_dir=cfg_path.parent)
    LOG.info(
        "%s %s listening on http://%s:%s/mcp (workspace=%s)",
        SERVER_NAME,
        SERVER_VERSION,
        host,
        port,
        srv.core.orchestrator.workspace,
    )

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

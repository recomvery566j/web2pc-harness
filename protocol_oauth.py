"""OAuth 2.0 Authorization Server, Protected Resource Metadata, and Dual-Tier Auth Guards for pc-harness-mcp."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import threading
import time
import urllib.parse
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

LOG = logging.getLogger("pc-harness-mcp.oauth")
HERE = Path(__file__).resolve().parent

TOKEN_PLACEHOLDERS = frozenset({"", "__AUTO_GENERATE__", "CHANGE_ME", "YOUR_TOKEN_HERE"})

_DEFAULT_OAUTH_INSTANCE: OAuthServer | None = None


def is_placeholder_token(token: str | None) -> bool:
    return str(token or "").strip() in TOKEN_PLACEHOLDERS


def generate_strong_local_token() -> str:
    return "pch_" + secrets.token_urlsafe(24)


def _header_get(headers: Mapping[str, Any] | None, name: str) -> str:
    if not headers:
        return ""
    # HTTPMessage supports case-insensitive .get(); plain dicts may not.
    direct = headers.get(name)
    if direct is not None:
        return str(direct).strip()
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target and v is not None:
            return str(v).strip()
    return ""


def _query_get_token(query: str | Mapping[str, Any] | None) -> str:
    if not query:
        return ""
    if isinstance(query, str):
        qs = query.lstrip("?")
        parsed = urllib.parse.parse_qs(qs)
        vals = parsed.get("token") or []
        return str(vals[0]).strip() if vals else ""
    if isinstance(query, Mapping):
        raw = query.get("token")
        if isinstance(raw, (list, tuple)):
            return str(raw[0]).strip() if raw else ""
        if raw is not None:
            return str(raw).strip()
    return ""


def extract_request_tokens(
    headers: Mapping[str, Any] | None,
    query: str | Mapping[str, Any] | None = None,
) -> list[str]:
    """Extract candidate auth tokens in priority order: Authorization Bearer, X-Auth-Token, ?token=."""
    out: list[str] = []
    auth = _header_get(headers, "Authorization")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            out.append(tok)
    x_tok = _header_get(headers, "X-Auth-Token")
    if x_tok and x_tok not in out:
        out.append(x_tok)
    q_tok = _query_get_token(query)
    if q_tok and q_tok not in out:
        out.append(q_tok)
    return out


def extract_primary_token(
    headers: Mapping[str, Any] | None,
    query: str | Mapping[str, Any] | None = None,
) -> str:
    tokens = extract_request_tokens(headers, query)
    return tokens[0] if tokens else ""


class OAuthServer:
    """RFC 8414 / RFC 9728 / RFC 7591 / RFC 7636 (PKCE S256) OAuth 2.0 Server + Dual Guards."""

    def __init__(self, cfg: dict[str, Any], state_dir: Path | None = None) -> None:
        global _DEFAULT_OAUTH_INSTANCE
        self.cfg = cfg
        o = cfg.get("oauth") or {}
        self.enabled = bool(o.get("enabled", True))
        self.configured_base = str(o.get("public_base_url") or "").strip().rstrip("/")
        self._password = str(o.get("authorize_password") or "").strip()
        self.access_ttl = max(60, int(o.get("access_token_ttl_sec", 28800)))
        self.refresh_ttl = max(600, int(o.get("refresh_token_ttl_sec", 2592000)))

        base_dir = (state_dir or HERE).resolve()
        raw_state_file = str(o.get("state_file") or ".oauth_state.json").strip()
        sf = Path(raw_state_file)
        self.state_file = sf if sf.is_absolute() else (base_dir / sf)

        self.clients: dict[str, dict[str, Any]] = {}
        self.codes: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, float] = {}
        self.refresh_tokens: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self._load_state()
        _DEFAULT_OAUTH_INSTANCE = self

    def auth_enabled(self) -> bool:
        return bool((self.cfg.get("auth") or {}).get("enabled", True))

    def local_token(self) -> str:
        return str((self.cfg.get("auth") or {}).get("token") or "").strip()

    def password(self) -> str:
        if self._password:
            return self._password
        return self.local_token()

    def _load_state(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            now = time.time()
            self.clients = dict(data.get("clients") or {})
            self.tokens = {
                str(k): float(v)
                for k, v in (data.get("tokens") or {}).items()
                if isinstance(v, (int, float)) and float(v) >= now
            }
            self.refresh_tokens = {
                str(k): dict(v)
                for k, v in (data.get("refresh_tokens") or {}).items()
                if isinstance(v, dict) and float(v.get("exp", 0)) >= now
            }
        except Exception as exc:  # noqa: BLE001
            LOG.warning("failed to load oauth state from %s: %s", self.state_file, exc)

    def _save_state_locked(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(f"{self.state_file.name}.tmp.{uuid.uuid4().hex[:8]}")
            payload = {
                "clients": self.clients,
                "tokens": self.tokens,
                "refresh_tokens": self.refresh_tokens,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.state_file)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("failed to save oauth state to %s: %s", self.state_file, exc)

    def _purge_locked(self, now: float) -> None:
        for k in [k for k, v in self.tokens.items() if v < now]:
            self.tokens.pop(k, None)
        for k in [k for k, v in self.refresh_tokens.items() if float(v.get("exp", 0)) < now]:
            self.refresh_tokens.pop(k, None)
        for k in [k for k, v in self.codes.items() if float(v.get("exp", 0)) < now]:
            self.codes.pop(k, None)

    def resolve_base_url(
        self,
        headers: Mapping[str, Any] | None = None,
        server_address: tuple[str, int] | None = None,
        default_scheme: str = "https",
    ) -> str:
        if self.configured_base:
            return self.configured_base
        fwd_raw = _header_get(headers, "Forwarded")
        fwd_host = ""
        fwd_proto = ""
        if fwd_raw:
            first = fwd_raw.split(",")[0]
            for seg in first.split(";"):
                k, _, v = seg.strip().partition("=")
                k = k.lower()
                v = v.strip().strip('"')
                if k == "host" and v:
                    fwd_host = v
                elif k == "proto" and v:
                    fwd_proto = v

        x_host = _header_get(headers, "X-Forwarded-Host").split(",")[0].strip()
        host_hdr = _header_get(headers, "Host")
        host = fwd_host or x_host or host_hdr

        x_proto = _header_get(headers, "X-Forwarded-Proto").split(",")[0].strip()
        if fwd_proto or x_proto:
            proto = fwd_proto or x_proto
        elif host.startswith(("127.0.0.1", "localhost", "[::1]")):
            proto = "http"
        else:
            proto = default_scheme

        fwd_port = _header_get(headers, "X-Forwarded-Port").split(",")[0].strip()
        if host and fwd_port and ":" not in host.rsplit("]", 1)[-1] and fwd_port not in ("80", "443"):
            host = f"{host}:{fwd_port}"
        if not host and server_address:
            h, p = server_address[:2]
            if h == "0.0.0.0":
                h = "127.0.0.1"
            host = f"{h}:{p}"
            if h == "127.0.0.1":
                proto = "http"
        return f"{proto}://{host}".rstrip("/")

    def protected_resource_metadata(
        self,
        headers: Mapping[str, Any] | None = None,
        server_address: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        base = self.resolve_base_url(headers, server_address)
        return {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp"],
        }

    def auth_server_metadata(
        self,
        headers: Mapping[str, Any] | None = None,
        server_address: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        base = self.resolve_base_url(headers, server_address)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "registration_endpoint": f"{base}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256", "plain"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "scopes_supported": ["mcp"],
            "service_documentation": f"{base}/",
        }

    def register_client(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        data = payload if isinstance(payload, dict) else {}
        uris = data.get("redirect_uris") or []
        if isinstance(uris, str):
            uris = [uris]
        uris = [str(u).strip() for u in uris if str(u or "").strip()]
        if not uris:
            raise ValueError("redirect_uris is required")

        method = str(data.get("token_endpoint_auth_method") or "client_secret_post").strip()
        client_id = "client_" + uuid.uuid4().hex[:16]
        secret = secrets.token_urlsafe(32) if method != "none" else ""
        client_name = str(data.get("client_name") or "").strip()
        now = time.time()

        with self.lock:
            if len(self.clients) >= 200:
                oldest = min(self.clients.items(), key=lambda kv: float(kv[1].get("created", 0)))[0]
                self.clients.pop(oldest, None)
            self.clients[client_id] = {
                "secret": secret,
                "redirect_uris": uris,
                "name": client_name,
                "auth_method": method,
                "created": now,
            }
            self._save_state_locked()

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(now),
            "client_name": client_name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": method,
        }
        if secret:
            resp["client_secret"] = secret
            resp["client_secret_expires_at"] = 0
        return resp

    def render_authorize_page(self, params: Mapping[str, str], workspace_root: str = "") -> tuple[int, str]:
        client_id = str(params.get("client_id") or "").strip()
        with self.lock:
            client = dict(self.clients.get(client_id) or {})
        if not client:
            return 400, "unknown client_id"

        reg_uris = client.get("redirect_uris") or []
        redirect_uri = str(params.get("redirect_uri") or "").strip() or (reg_uris[0] if reg_uris else "")
        if redirect_uri not in reg_uris:
            return 400, "redirect_uri not registered"

        fields = (
            "response_type",
            "client_id",
            "redirect_uri",
            "state",
            "code_challenge",
            "code_challenge_method",
            "scope",
            "resource",
        )
        effective_params = dict(params)
        effective_params["redirect_uri"] = redirect_uri
        hidden = "".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(str(effective_params.get(k, "")))}">'
            for k in fields
        )
        name = client.get("name") or client_id
        ws_note = f"<p>当前主从工作区：<code>{html.escape(workspace_root)}</code></p>" if workspace_root else ""
        page = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>pc-harness-mcp 授权确认</title>
<style>body{{font-family:system-ui,sans-serif;max-width:540px;margin:3rem auto;line-height:1.6;padding:0 1rem}}
input[type=password]{{width:100%;padding:.55rem;margin:.5rem 0;box-sizing:border-box}}
button{{padding:.55rem 1.3rem;font-size:1rem;cursor:pointer}}</style></head><body>
<h2>pc-harness-mcp 主从编排连接器授权</h2>
<p>客户端：<code>{html.escape(str(name))}</code></p>
{ws_note}
<p style="font-size:.9rem;color:#555">注意：OAuth 仅授予 <code>/mcp</code> 编排与只读探针权限；本地 <code>/bridge/*</code> 与 <code>/worker/*</code> 仅接受本机 <code>auth.token</code>。</p>
<form method="post" action="/authorize">{hidden}
<label>请输入本机鉴权 Token（<code>config.json</code> 的 <code>auth.token</code>）
<input type="password" name="password" autofocus required></label>
<div><button type="submit">确认授权</button></div>
</form></body></html>"""
        return 200, page

    def handle_authorize_submit(self, form: Mapping[str, Any]) -> tuple[int, dict[str, str], str]:
        """Validate authorize form submission; returns (status, headers, body)."""
        expected = self.password()
        given = str(form.get("password") or "")
        if not expected or is_placeholder_token(expected) or not hmac.compare_digest(given, expected):
            return 403, {}, "口令错误（bad password / token）"

        client_id = str(form.get("client_id") or "").strip()
        with self.lock:
            client = dict(self.clients.get(client_id) or {})
        if not client:
            return 400, {}, "unknown client_id"

        reg_uris = client.get("redirect_uris") or []
        redirect_uri = str(form.get("redirect_uri") or "").strip() or (reg_uris[0] if reg_uris else "")
        if redirect_uri not in reg_uris:
            return 400, {}, "redirect_uri not registered"

        code = self.issue_authorization_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            challenge=str(form.get("code_challenge") or ""),
            method=str(form.get("code_challenge_method") or ""),
            scope=str(form.get("scope") or "mcp") or "mcp",
        )
        q: dict[str, str] = {"code": code}
        state = str(form.get("state") or "")
        if state:
            q["state"] = state
        sep = "&" if "?" in redirect_uri else "?"
        location = redirect_uri + sep + urllib.parse.urlencode(q)
        return 302, {"Location": location}, ""

    def issue_authorization_code(
        self,
        client_id: str,
        redirect_uri: str,
        challenge: str = "",
        method: str = "",
        scope: str = "mcp",
    ) -> str:
        code = secrets.token_urlsafe(32)
        norm_method = "S256" if str(method or "").strip().upper() == "S256" else (str(method or "").strip() or "plain")
        with self.lock:
            self._purge_locked(time.time())
            self.codes[code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "challenge": str(challenge or "").strip(),
                "method": norm_method,
                "scope": scope or "mcp",
                "exp": time.time() + 300.0,
            }
        return code

    def check_client_secret(
        self,
        client: Mapping[str, Any],
        form: Mapping[str, Any],
        headers: Mapping[str, Any] | None = None,
    ) -> bool:
        if client.get("auth_method") == "none" or not client.get("secret"):
            return True
        secret = str(form.get("client_secret") or "")
        auth = _header_get(headers, "Authorization")
        if auth.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace")
                basic_secret = decoded.partition(":")[2]
                secret = secret or basic_secret
            except Exception:  # noqa: BLE001
                pass
        return bool(secret) and hmac.compare_digest(secret, str(client["secret"]))

    def redeem_code(
        self,
        code: str,
        client_id: str,
        redirect_uri: str,
        verifier: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        with self.lock:
            entry = self.codes.pop(str(code or "").strip(), None)
        if not entry:
            return None, "invalid_grant"
        if float(entry["exp"]) < time.time():
            return None, "code expired"
        if entry["client_id"] != client_id:
            return None, "client mismatch"
        if entry["redirect_uri"] and redirect_uri and entry["redirect_uri"] != redirect_uri:
            return None, "redirect_uri mismatch"

        challenge = str(entry.get("challenge") or "")
        if challenge:
            method = str(entry.get("method") or "plain").upper()
            if method == "S256":
                calc = base64.urlsafe_b64encode(
                    hashlib.sha256(str(verifier or "").encode("utf-8")).digest()
                ).decode("ascii").rstrip("=")
            elif method == "PLAIN":
                calc = str(verifier or "")
            else:
                return None, f"unsupported code_challenge_method: {method}"
            if not hmac.compare_digest(calc, challenge):
                return None, "invalid code_verifier"
        return entry, None

    def issue_tokens(self, client_id: str, scope: str = "mcp") -> tuple[str, str]:
        access = "at_" + secrets.token_urlsafe(32)
        refresh = "rt_" + secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self._purge_locked(now)
            self.tokens[access] = now + self.access_ttl
            self.refresh_tokens[refresh] = {
                "client_id": client_id,
                "scope": scope or "mcp",
                "exp": now + self.refresh_ttl,
            }
            self._save_state_locked()
        return access, refresh

    def refresh_access_token(self, refresh_token: str) -> tuple[str, str, str] | None:
        now = time.time()
        with self.lock:
            entry = self.refresh_tokens.pop(str(refresh_token or "").strip(), None)
            if entry is not None:
                self._save_state_locked()
        if not entry or float(entry.get("exp", 0)) < now:
            return None
        scope = str(entry.get("scope") or "mcp")
        access, new_refresh = self.issue_tokens(str(entry["client_id"]), scope=scope)
        return access, new_refresh, scope

    def handle_token_request(
        self,
        form: Mapping[str, Any],
        headers: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        grant = str(form.get("grant_type") or "").strip()
        if grant == "authorization_code":
            client_id = str(form.get("client_id") or "").strip()
            if not client_id:
                auth = _header_get(headers, "Authorization")
                if auth.lower().startswith("basic "):
                    try:
                        decoded = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace")
                        client_id = decoded.partition(":")[0]
                    except Exception:  # noqa: BLE001
                        pass
            with self.lock:
                client = dict(self.clients.get(client_id) or {})
            if not client:
                return 401, {"error": "invalid_client"}
            if not self.check_client_secret(client, form, headers):
                return 401, {"error": "invalid_client", "error_description": "bad client secret"}
            entry, err = self.redeem_code(
                code=str(form.get("code") or ""),
                client_id=client_id,
                redirect_uri=str(form.get("redirect_uri") or ""),
                verifier=str(form.get("code_verifier") or ""),
            )
            if err or entry is None:
                return 400, {"error": "invalid_grant", "error_description": err or "invalid_grant"}
            scope = str(entry.get("scope") or "mcp")
            access, refresh = self.issue_tokens(client_id, scope=scope)
            return 200, {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": self.access_ttl,
                "refresh_token": refresh,
                "scope": scope,
            }

        if grant == "refresh_token":
            rotated = self.refresh_access_token(str(form.get("refresh_token") or ""))
            if not rotated:
                return 400, {"error": "invalid_grant", "error_description": "bad or expired refresh token"}
            access, refresh, scope = rotated
            return 200, {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": self.access_ttl,
                "refresh_token": refresh,
                "scope": scope,
            }

        return 400, {"error": "unsupported_grant_type"}

    def valid_oauth_token(self, token: str) -> bool:
        if not self.enabled or not token:
            return False
        now = time.time()
        with self.lock:
            exp = self.tokens.get(token)
            if exp is None:
                return False
            if exp < now:
                self.tokens.pop(token, None)
                return False
            return True

    def verify_local_admin(
        self,
        headers: Mapping[str, Any] | None,
        query: str | Mapping[str, Any] | None = None,
    ) -> bool:
        """Strictly allow ONLY the local auth.token (never OAuth access tokens)."""
        if not self.auth_enabled():
            return True
        want = self.local_token()
        if not want or is_placeholder_token(want):
            return False
        for candidate in extract_request_tokens(headers, query):
            try:
                if hmac.compare_digest(candidate, want):
                    return True
            except TypeError:
                continue
        return False

    def verify_mcp_request(
        self,
        headers: Mapping[str, Any] | None,
        query: str | Mapping[str, Any] | None = None,
    ) -> bool:
        """Allow either local auth.token OR a valid OAuth 2.0 Bearer access token."""
        if self.verify_local_admin(headers, query):
            return True
        if not self.auth_enabled():
            return True
        for candidate in extract_request_tokens(headers, query):
            if self.valid_oauth_token(candidate):
                return True
        return False


def verify_local_admin(
    headers: Mapping[str, Any] | None,
    query: str | Mapping[str, Any] | None = None,
    *,
    local_token: str | None = None,
    oauth_server: OAuthServer | None = None,
    auth_enabled: bool | None = None,
) -> bool:
    """Module-level dual-tier guard: strictly requires local auth.token for /bridge/* and /worker/*."""
    srv = oauth_server or _DEFAULT_OAUTH_INSTANCE
    if local_token is None and auth_enabled is None and srv is not None:
        return srv.verify_local_admin(headers, query)
    enabled = True if auth_enabled is None else bool(auth_enabled)
    if not enabled:
        return True
    want = str(local_token if local_token is not None else (srv.local_token() if srv else "")).strip()
    if not want or is_placeholder_token(want):
        return False
    for candidate in extract_request_tokens(headers, query):
        try:
            if hmac.compare_digest(candidate, want):
                return True
        except TypeError:
            continue
    return False


def verify_mcp_request(
    headers: Mapping[str, Any] | None,
    query: str | Mapping[str, Any] | None = None,
    *,
    local_token: str | None = None,
    oauth_server: OAuthServer | None = None,
    auth_enabled: bool | None = None,
) -> bool:
    """Module-level dual-tier guard: allows local auth.token OR valid OAuth Bearer token for /mcp & /sse."""
    if verify_local_admin(
        headers,
        query,
        local_token=local_token,
        oauth_server=oauth_server,
        auth_enabled=auth_enabled,
    ):
        return True
    srv = oauth_server or _DEFAULT_OAUTH_INSTANCE
    if srv is not None:
        for candidate in extract_request_tokens(headers, query):
            if srv.valid_oauth_token(candidate):
                return True
    return False

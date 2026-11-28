"""8-kind failure classifier and exact secret sanitizer (pure Python stdlib)."""

from __future__ import annotations

import json
import re
from typing import Any

ATTRIBUTION_KINDS: tuple[str, ...] = (
    "ok",
    "no_model",
    "rate_limited",
    "quota_exhausted",
    "auth_failed",
    "empty_output",
    "unreachable",
    "http_error",
)

QUOTA_RE = re.compile(
    r"(insufficient[_ ]?quota|quota[ _]?(exceeded|exhausted)|余额不足|额度不足|额度已用完|"
    r"credit balance is too low|exceeded your current quota|billing)",
    re.I,
)
AUTH_RE = re.compile(
    r"(invalid[_ ]?api[_ ]?key|unauthorized|authentication|鉴权失败|api key|"
    r"invalid token|forbidden|permission denied)",
    re.I,
)
RATE_RE = re.compile(
    r"(rate[_ ]?limit|too many requests|请求过于频繁|限流)",
    re.I,
)
MODEL_RE = re.compile(
    r"(model[ _]?not[ _]?found|no such model|model .*does not exist|"
    r"model .*not .*exist|unknown model|invalid model|unsupported model|"
    r"模型不存在|模型不可用|未选择模型|no model selected)",
    re.I,
)

_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "clientsecret",
        "accesstoken",
        "refreshtoken",
        "authtoken",
        "localtoken",
        "bearertoken",
        "apikey",
        "privatekey",
        "authorization",
        "cookie",
    }
)

_BEARER_RE = re.compile(r"\bBearer\s+(?!\*\*\*REDACTED\*\*\*)([^\s,;\"']+)", re.I)
_KEY_PREFIX_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})"
)

_UNREACHABLE_EXC_NAMES = frozenset(
    {
        "URLError",
        "ConnectionRefusedError",
        "ConnectTimeout",
        "ReadTimeout",
        "NewConnectionError",
    }
)


def _short(text: Any, n: int = 300) -> str:
    s = str(text or "").strip().replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s{2,}", " ", s)
    return s[:n] + ("…" if len(s) > n else "")


def _body_message(body: Any) -> str:
    if not body:
        return ""
    raw = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    try:
        obj = json.loads(raw) if isinstance(body, str) else body
    except Exception:
        return _short(raw)
    if isinstance(obj, dict):
        for key in ("error", "message", "detail", "msg"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return _short(val)
            if isinstance(val, dict):
                for subkey in ("message", "detail", "type", "code"):
                    subval = val.get(subkey)
                    if isinstance(subval, str) and subval.strip():
                        return _short(subval)
        errors = obj.get("errors")
        if isinstance(errors, list) and errors:
            return _short(errors[0])
    return _short(raw)


def _available_models_hint(models: list[Any] | None) -> str:
    if not models:
        return ""
    ids: list[str] = []
    for item in models[:8]:
        if isinstance(item, dict):
            ids.append(str(item.get("id") or item.get("model") or item.get("name") or ""))
        elif isinstance(item, str):
            ids.append(item)
    clean_ids = [i for i in ids if i]
    if not clean_ids:
        return ""
    suffix = "…" if len(models) > 8 else ""
    return "可用模型：" + "、".join(clean_ids) + suffix


def _result(
    *,
    ok: bool,
    kind: str,
    reason: str,
    model_id: str,
    detail: str,
    models: list[Any] | None,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "kind": kind,
        "reason": reason,
        "model_id": model_id,
        "detail": detail,
        "models": list(models) if models else [],
    }


def classify_probe(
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
    """Pure function classifying probe/connection outcome into one of ATTRIBUTION_KINDS."""
    if exception is not None:
        name = type(exception).__name__
        err = str(exception)
        low = err.lower()
        if (
            isinstance(exception, (ConnectionError, TimeoutError))
            or "timed out" in low
            or "timeout" in low
            or "refused" in low
            or "unreachable" in low
            or "getaddrinfo failed" in low
            or name in _UNREACHABLE_EXC_NAMES
        ):
            return _result(
                ok=False,
                kind="unreachable",
                reason="网络/服务不可达：连不上目标地址，请检查地址、端口或本地服务状态",
                model_id=model_id,
                detail=_short(f"{name}: {err}"),
                models=models,
            )
        return _result(
            ok=False,
            kind="http_error",
            reason=f"请求异常：{name}",
            model_id=model_id,
            detail=_short(err),
            models=models,
        )

    if sse_error:
        raw_sse = sse_error if isinstance(sse_error, str) else json.dumps(sse_error, ensure_ascii=False)
        if RATE_RE.search(raw_sse):
            return _result(
                ok=False,
                kind="rate_limited",
                reason="流式响应限流：请求过于频繁，请稍后重试或降低并发",
                model_id=model_id,
                detail=_short(raw_sse),
                models=models,
            )
        if QUOTA_RE.search(raw_sse):
            return _result(
                ok=False,
                kind="quota_exhausted",
                reason="额度不足/余额耗尽：流式响应报告了配额或计费问题",
                model_id=model_id,
                detail=_short(raw_sse),
                models=models,
            )
        if AUTH_RE.search(raw_sse):
            return _result(
                ok=False,
                kind="auth_failed",
                reason="鉴权失败：网关或上游拒绝了凭证",
                model_id=model_id,
                detail=_short(raw_sse),
                models=models,
            )
        if MODEL_RE.search(raw_sse):
            hint = _available_models_hint(models) or "请在配置里选择有效模型"
            return _result(
                ok=False,
                kind="no_model",
                reason=f"模型不可用：{hint}",
                model_id=model_id,
                detail=_short(raw_sse),
                models=models,
            )
        return _result(
            ok=False,
            kind="http_error",
            reason="流式响应报错",
            model_id=model_id,
            detail=_short(raw_sse),
            models=models,
        )

    body_msg = _body_message(body)
    stderr_msg = _short(stderr)
    msg = body_msg or stderr_msg
    body_raw = body if isinstance(body, str) else ""
    blob = f"{msg} {body_raw} {stderr or ''}".strip()

    if status is not None:
        if status == 200:
            if content is None or not str(content).strip():
                return _result(
                    ok=False,
                    kind="empty_output",
                    reason="建连成功但模型没有返回任何内容（可能模型空响应或上游静默失败）",
                    model_id=model_id,
                    detail=msg,
                    models=models,
                )
            return _result(
                ok=True,
                kind="ok",
                reason="连接正常",
                model_id=model_id,
                detail=_short(str(content), 200),
                models=models,
            )
        if status == 429 or RATE_RE.search(blob):
            return _result(
                ok=False,
                kind="rate_limited",
                reason="HTTP 429 限流：请求过于频繁，请稍后重试或降低并发",
                model_id=model_id,
                detail=msg,
                models=models,
            )
        if status == 402 or QUOTA_RE.search(blob):
            return _result(
                ok=False,
                kind="quota_exhausted",
                reason="HTTP 402 / 额度不足：余额或配额已耗尽",
                model_id=model_id,
                detail=msg,
                models=models,
            )
        if status in (401, 403) or AUTH_RE.search(blob):
            return _result(
                ok=False,
                kind="auth_failed",
                reason=f"HTTP {status} 鉴权失败：凭证无效、缺失或无权限",
                model_id=model_id,
                detail=msg,
                models=models,
            )
        if MODEL_RE.search(blob):
            hint = _available_models_hint(models)
            return _result(
                ok=False,
                kind="no_model",
                reason="未选择模型或模型 ID 无效。" + hint,
                model_id=model_id,
                detail=msg,
                models=models,
            )
        return _result(
            ok=False,
            kind="http_error",
            reason=f"HTTP {status}：服务返回错误",
            model_id=model_id,
            detail=msg,
            models=models,
        )

    if RATE_RE.search(blob):
        return _result(
            ok=False,
            kind="rate_limited",
            reason="触发限流：请求过于频繁，请稍后重试或降低并发",
            model_id=model_id,
            detail=msg,
            models=models,
        )
    if QUOTA_RE.search(blob):
        return _result(
            ok=False,
            kind="quota_exhausted",
            reason="额度不足/余额耗尽：响应或标准错误中报告了配额问题",
            model_id=model_id,
            detail=msg,
            models=models,
        )
    if AUTH_RE.search(blob):
        return _result(
            ok=False,
            kind="auth_failed",
            reason="鉴权失败：凭证无效、缺失或被拒绝",
            model_id=model_id,
            detail=msg,
            models=models,
        )
    if MODEL_RE.search(blob):
        hint = _available_models_hint(models)
        return _result(
            ok=False,
            kind="no_model",
            reason="未选择模型或模型 ID 无效。" + hint,
            model_id=model_id,
            detail=msg,
            models=models,
        )

    if content is not None and str(content).strip():
        return _result(
            ok=True,
            kind="ok",
            reason="连接正常",
            model_id=model_id,
            detail=_short(str(content), 200),
            models=models,
        )

    if not msg:
        return _result(
            ok=False,
            kind="empty_output",
            reason="没有任何响应内容",
            model_id=model_id,
            detail="",
            models=models,
        )
    return _result(
        ok=False,
        kind="http_error",
        reason="服务返回未知错误（无 HTTP 状态码）",
        model_id=model_id,
        detail=msg,
        models=models,
    )


def _normalize_key(key: Any) -> str:
    return str(key).replace("_", "").replace("-", "").lower()


def _scrub_string(text: str, ordered_secrets: tuple[str, ...]) -> str:
    out = text
    for secret in ordered_secrets:
        if secret in out:
            out = out.replace(secret, "***REDACTED***")
    out = _BEARER_RE.sub("Bearer ***REDACTED***", out)
    out = _KEY_PREFIX_RE.sub("***REDACTED***", out)
    return out


def sanitize_sensitive_values(
    obj: Any,
    extra_secrets: list[str] | tuple[str, ...] | set[str] = (),
) -> Any:
    """Recursively sanitizes dicts/lists/tuples/strings without false positives on token counts."""
    ordered_secrets = tuple(
        sorted(
            {str(s) for s in (extra_secrets or ()) if isinstance(s, str) and len(s) >= 6},
            key=len,
            reverse=True,
        )
    )

    def _walk(val: Any) -> Any:
        if isinstance(val, dict):
            cleaned: dict[Any, Any] = {}
            for k, v in val.items():
                if _normalize_key(k) in _SENSITIVE_KEYS:
                    if isinstance(v, str):
                        cleaned[k] = "***REDACTED***" if v else v
                    else:
                        cleaned[k] = _walk(v)
                else:
                    cleaned[k] = _walk(v)
            return cleaned
        if isinstance(val, list):
            return [_walk(item) for item in val]
        if isinstance(val, tuple):
            return tuple(_walk(item) for item in val)
        if isinstance(val, str):
            return _scrub_string(val, ordered_secrets)
        return val

    return _walk(obj)

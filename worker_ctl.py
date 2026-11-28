#!/usr/bin/env python3
"""Pure-stdlib local worker messenger CLI (`status`, `poll`, `wait`, `heartbeat`, `ask`, `report`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_PORT = 15673
_DIGEST_FENCE_RE = re.compile(r"===DIGEST===\s*(.*?)(?:===END_DIGEST===|\Z)", re.DOTALL)


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass


def _read_config_safe(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        raw = config_path.read_bytes()
    except OSError:
        return {}
    for enc in ("utf-8-sig", "utf-8"):
        try:
            obj = json.loads(raw.decode(enc))
            return obj if isinstance(obj, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return {}


def _normalize_client_host(host: str) -> str:
    h = (host or "").strip()
    if h in ("", "0.0.0.0", "::", "[::]", "*"):
        return "127.0.0.1"
    return h


def _url_from_listen_cfg(listen: Any) -> str | None:
    if isinstance(listen, int) and 0 < listen <= 65535:
        return f"http://127.0.0.1:{listen}"
    if isinstance(listen, str) and listen.strip():
        s = listen.strip()
        if s.startswith(("http://", "https://")):
            parsed = urllib.parse.urlsplit(s)
            host = _normalize_client_host(parsed.hostname or "127.0.0.1")
            port = parsed.port or DEFAULT_PORT
            return f"{parsed.scheme}://{host}:{port}"
        if ":" in s:
            host_part, port_part = s.rsplit(":", 1)
            try:
                port = int(port_part)
                return f"http://{_normalize_client_host(host_part)}:{port}"
            except ValueError:
                return None
        try:
            return f"http://127.0.0.1:{int(s)}"
        except ValueError:
            return None
    if isinstance(listen, dict):
        host = _normalize_client_host(str(listen.get("host") or "127.0.0.1"))
        try:
            port = int(listen.get("port") or DEFAULT_PORT)
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        return f"http://{host}:{port}"
    return None


def resolve_connection(
    url_arg: str | None = None,
    token_arg: str | None = None,
    config_path: Path | None = None,
) -> tuple[str, str]:
    """
    Resolve `(base_url, token)` with priority:
      1. Explicit CLI `--url` / `--token`
      2. Env `PC_HARNESS_URL` / `PC_HARNESS_TOKEN`
      3. Sibling `config.json` (`listen` + `auth.token`)
      4. Default `http://127.0.0.1:15673` with empty token
    """
    cfg_file = Path(config_path) if config_path else (HERE / "config.json")
    cfg = _read_config_safe(cfg_file)

    raw_url = url_arg or os.environ.get("PC_HARNESS_URL") or _url_from_listen_cfg(cfg.get("listen"))
    base_url = (raw_url or f"http://127.0.0.1:{DEFAULT_PORT}").rstrip("/")

    if token_arg is not None:
        token = str(token_arg)
    elif os.environ.get("PC_HARNESS_TOKEN") is not None:
        token = str(os.environ.get("PC_HARNESS_TOKEN") or "")
    else:
        auth_cfg = cfg.get("auth")
        if isinstance(auth_cfg, dict) and auth_cfg.get("token") is not None:
            token = str(auth_cfg.get("token") or "")
        elif cfg.get("auth_token") is not None:
            token = str(cfg.get("auth_token") or "")
        else:
            token = ""

    return base_url, token


def http_json(
    method: str,
    base_url: str,
    path: str,
    token: str = "",
    body: dict[str, Any] | None = None,
    timeout: float = 35.0,
) -> dict[str, Any]:
    """Perform a proxy-free HTTP JSON request to `/worker/*`."""
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["X-Auth-Token"] = token

    data: bytes | None = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            if not raw.strip():
                return {"ok": True}
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}
    except urllib.error.HTTPError as exc:
        err_raw = ""
        try:
            err_raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        if err_raw.strip():
            try:
                parsed_err = json.loads(err_raw)
                if isinstance(parsed_err, dict):
                    parsed_err.setdefault("ok", False)
                    parsed_err.setdefault("http_status", exc.code)
                    return parsed_err
            except json.JSONDecodeError:
                pass
        return {
            "ok": False,
            "http_status": exc.code,
            "error": err_raw.strip() or f"HTTP {exc.code}: {exc.reason}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": str(exc),
        }


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _default_worker_id() -> str:
    env_wid = os.environ.get("PC_HARNESS_WORKER_ID")
    if env_wid:
        return env_wid
    host = socket.gethostname() or "local"
    return f"worker-{host}-{os.getpid()}"


def _default_session_id() -> str:
    env_sid = os.environ.get("PC_HARNESS_SESSION_ID")
    if env_sid:
        return env_sid
    return f"wsess_{uuid.uuid4().hex[:12]}"


def _clean_digest(text: str, max_chars: int = 600) -> str:
    s = (text or "").strip()
    m = list(_DIGEST_FENCE_RE.finditer(s))
    if m:
        s = m[-1].group(1).strip()
    if len(s) > max_chars:
        return s[: max_chars - 3].rstrip() + "..."
    return s


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace, base_url: str, token: str) -> int:
    resp = http_json("GET", base_url, "/worker/status", token=token, timeout=args.http_timeout)
    _print_json(resp)
    return 0 if resp.get("ok") else 1


def cmd_poll(args: argparse.Namespace, base_url: str, token: str) -> int:
    worker_id = args.worker_id or _default_worker_id()
    session_id = args.session_id or _default_session_id()
    resp = http_json(
        "POST",
        base_url,
        "/worker/wait_poll",
        token=token,
        body={
            "worker_id": worker_id,
            "session_id": session_id,
            "poll_only": True,
        },
        timeout=args.http_timeout,
    )
    if resp.get("claimed") and args.out_prompt and isinstance(resp.get("prompt_markdown"), str):
        out_p = Path(args.out_prompt)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(resp["prompt_markdown"], encoding="utf-8", newline="\n")
    _print_json(resp)
    return 0 if resp.get("ok") else 1


def cmd_wait(args: argparse.Namespace, base_url: str, token: str) -> int:
    worker_id = args.worker_id or _default_worker_id()
    session_id = args.session_id or _default_session_id()
    interval = max(0.05, float(args.interval))
    max_wait = float(args.timeout)
    started = time.monotonic()

    if not args.quiet:
        sys.stderr.write(
            f"[worker_ctl] waiting on {base_url} (worker_id={worker_id}, session_id={session_id})...\n"
        )
        sys.stderr.flush()

    while True:
        req_timeout = args.http_timeout
        if max_wait > 0:
            rem = max_wait - (time.monotonic() - started)
            if rem <= 0:
                _print_json(
                    {
                        "ok": True,
                        "claimed": False,
                        "timed_out": True,
                        "task": None,
                        "prompt_markdown": None,
                    }
                )
                return 2
            req_timeout = min(req_timeout, max(1.0, rem + 1.0))

        resp = http_json(
            "POST",
            base_url,
            "/worker/wait_poll",
            token=token,
            body={
                "worker_id": worker_id,
                "session_id": session_id,
                "poll_only": False,
            },
            timeout=req_timeout,
        )

        if resp.get("http_status") in (401, 403):
            _print_json(resp)
            return 1

        if resp.get("ok") and resp.get("claimed") and resp.get("task") is not None:
            if args.out_prompt and isinstance(resp.get("prompt_markdown"), str):
                out_p = Path(args.out_prompt)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(resp["prompt_markdown"], encoding="utf-8", newline="\n")
            _print_json(resp)
            return 0

        if max_wait > 0:
            rem = max_wait - (time.monotonic() - started)
            if rem <= 0:
                _print_json(
                    {
                        "ok": True,
                        "claimed": False,
                        "timed_out": True,
                        "task": None,
                        "prompt_markdown": None,
                    }
                )
                return 2
            time.sleep(min(interval, rem))
        else:
            time.sleep(interval)


def cmd_heartbeat(args: argparse.Namespace, base_url: str, token: str) -> int:
    tag = (args.tag or os.environ.get("PC_HARNESS_TAG") or "").strip()
    if not tag:
        _print_json({"ok": False, "error": "--tag or PC_HARNESS_TAG is required"})
        return 1
    session_id = args.session_id or os.environ.get("PC_HARNESS_SESSION_ID") or ""
    resp = http_json(
        "POST",
        base_url,
        "/worker/heartbeat",
        token=token,
        body={"tag": tag, "worker_session_id": session_id},
        timeout=args.http_timeout,
    )
    _print_json(resp)
    return 0 if resp.get("ok") else 1


def cmd_ask(args: argparse.Namespace, base_url: str, token: str) -> int:
    tag = (args.tag or os.environ.get("PC_HARNESS_TAG") or "").strip()
    if not tag:
        _print_json({"ok": False, "error": "--tag or PC_HARNESS_TAG is required"})
        return 1

    prompt_text = (args.prompt or args.prompt_pos or "").strip()
    if not prompt_text:
        _print_json({"ok": False, "error": "--prompt is required for `ask`"})
        return 1

    options: list[str] = []
    for group in args.options or []:
        if isinstance(group, list):
            options.extend(str(x) for x in group if str(x).strip())
        elif str(group).strip():
            options.append(str(group).strip())

    ask_resp = http_json(
        "POST",
        base_url,
        "/worker/ask",
        token=token,
        body={
            "tag": tag,
            "prompt": prompt_text,
            "options": options,
        },
        timeout=args.http_timeout,
    )
    if not ask_resp.get("ok"):
        _print_json(ask_resp)
        return 1

    if args.no_wait:
        _print_json(ask_resp)
        return 0

    round_num = int(ask_resp.get("round") or args.round or os.environ.get("PC_HARNESS_ROUND") or 1)
    poll_interval = max(0.05, float(args.poll_interval))
    max_wait = float(args.timeout)
    started = time.monotonic()

    if not args.quiet:
        sys.stderr.write(
            f"[worker_ctl] question submitted for {tag} (round {round_num}); awaiting architect answer...\n"
        )
        sys.stderr.flush()

    query = urllib.parse.urlencode({"tag": tag, "round": round_num})
    answer_path = f"/worker/answer?{query}"

    while True:
        ans_resp = http_json("GET", base_url, answer_path, token=token, timeout=args.http_timeout)
        if ans_resp.get("http_status") in (401, 403, 404):
            _print_json(ans_resp)
            return 1

        if ans_resp.get("ok") and ans_resp.get("answered") is True:
            out = {
                "ok": True,
                "tag": tag,
                "round": round_num,
                "answered": True,
                "answer": ans_resp.get("answer"),
                "status": ans_resp.get("status", "running"),
            }
            _print_json(out)
            return 0

        status_val = str(ans_resp.get("status") or "")
        if status_val in ("aborted", "cancelled", "failed"):
            out = {
                "ok": False,
                "tag": tag,
                "round": round_num,
                "answered": False,
                "answer": ans_resp.get("answer"),
                "status": status_val,
                "error": f"task entered terminal state `{status_val}` while awaiting approval",
            }
            _print_json(out)
            return 1

        if max_wait > 0:
            rem = max_wait - (time.monotonic() - started)
            if rem <= 0:
                _print_json(
                    {
                        "ok": False,
                        "tag": tag,
                        "round": round_num,
                        "answered": False,
                        "answer": None,
                        "timed_out": True,
                        "error": f"timed out after {max_wait}s waiting for answer",
                    }
                )
                return 2
            time.sleep(min(poll_interval, rem))
        else:
            time.sleep(poll_interval)


def cmd_report(args: argparse.Namespace, base_url: str, token: str) -> int:
    tag = (args.tag or os.environ.get("PC_HARNESS_TAG") or "").strip()
    if not tag:
        _print_json({"ok": False, "error": "--tag or PC_HARNESS_TAG is required"})
        return 1

    round_num: int | None = args.round
    if round_num is None and os.environ.get("PC_HARNESS_ROUND"):
        try:
            round_num = int(os.environ["PC_HARNESS_ROUND"])
        except ValueError:
            round_num = None

    digest_text = args.digest or ""
    if not digest_text and args.digest_file:
        digest_text = Path(args.digest_file).read_text(encoding="utf-8")
    if digest_text == "-":
        digest_text = sys.stdin.read()
    digest_clean = _clean_digest(digest_text)
    if not digest_clean:
        _print_json({"ok": False, "error": "--digest (non-empty summary) is required for `report`"})
        return 1

    driver = args.driver or os.environ.get("PC_HARNESS_DRIVER") or "mailbox_wait"
    session_id = args.session_id or os.environ.get("PC_HARNESS_SESSION_ID") or None
    raw_log_path = args.raw_log_path or os.environ.get("PC_HARNESS_RAW_LOG") or None

    body = {
        "tag": tag,
        "round": round_num,
        "driver": driver,
        "worker_session_id": session_id,
        "status": args.status,
        "digest": digest_clean,
        "verify_exit_code": args.verify_exit_code,
        "verify_summary": args.verify_summary or "",
        "raw_log_path": raw_log_path,
    }
    resp = http_json("POST", base_url, "/worker/report", token=token, body=body, timeout=args.http_timeout)
    _print_json(resp)
    return 0 if resp.get("ok") else 1


# ---------------------------------------------------------------------------
# CLI Argument Parser
# ---------------------------------------------------------------------------


def _build_common_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--url", default=None, help="Server base URL (overrides PC_HARNESS_URL and config.json)")
    parent.add_argument("--token", default=None, help="Local X-Auth-Token (overrides PC_HARNESS_TOKEN and config.json)")
    parent.add_argument("--config", default=None, help="Path to config.json fallback")
    parent.add_argument("--http-timeout", type=float, default=35.0, help="Per-request HTTP timeout in seconds")
    parent.add_argument("--quiet", "-q", action="store_true", help="Suppress stderr progress messages")
    return parent


def build_parser() -> argparse.ArgumentParser:
    common = _build_common_parent()
    parser = argparse.ArgumentParser(
        prog="worker_ctl.py",
        description="Local Worker Messenger CLI for pc-harness-mcp (:15673)",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # status
    sub.add_parser("status", parents=[common], help="Check /worker/status health and active task state")

    # poll (and alias claim)
    for name in ("poll", "claim"):
        p_poll = sub.add_parser(name, parents=[common], help="Non-blocking single poll to claim a queued task")
        p_poll.add_argument("--worker-id", default=None, help="Worker identifier")
        p_poll.add_argument("--session-id", default=None, help="Worker session identifier")
        p_poll.add_argument("--out-prompt", default=None, help="Optional file path to save claimed prompt_markdown")

    # wait
    p_wait = sub.add_parser("wait", parents=[common], help="Block waiting to claim the next queued task (0-Token sleep)")
    p_wait.add_argument("--worker-id", default=None, help="Worker identifier")
    p_wait.add_argument("--session-id", default=None, help="Worker session identifier")
    p_wait.add_argument("--interval", type=float, default=1.5, help="Poll interval seconds when unclaimed")
    p_wait.add_argument("--timeout", type=float, default=0.0, help="Max wait seconds (0 = wait indefinitely)")
    p_wait.add_argument("--out-prompt", default=None, help="Optional file path to save claimed prompt_markdown")

    # heartbeat
    p_hb = sub.add_parser("heartbeat", parents=[common], help="Send liveness heartbeat for an active task")
    p_hb.add_argument("--tag", default=None, help="Task tag (e.g. T-1128-01)")
    p_hb.add_argument("--session-id", "--worker-session-id", dest="session_id", default=None, help="Worker session ID")

    # ask
    p_ask = sub.add_parser("ask", parents=[common], help="Submit approval/clarification question and await answer")
    p_ask.add_argument("--tag", default=None, help="Task tag")
    p_ask.add_argument("--round", type=int, default=None, help="Optional round number override")
    p_ask.add_argument("--prompt", "-p", default=None, help="Question or approval prompt text")
    p_ask.add_argument("prompt_pos", nargs="?", default=None, help="Positional question prompt fallback")
    p_ask.add_argument(
        "--options",
        "--option",
        dest="options",
        nargs="+",
        action="append",
        default=[],
        help="Selectable options for the architect/human",
    )
    p_ask.add_argument("--no-wait", action="store_true", help="Return immediately after POST /worker/ask")
    p_ask.add_argument("--poll-interval", type=float, default=1.0, help="Seconds between GET /worker/answer polls")
    p_ask.add_argument("--timeout", type=float, default=1800.0, help="Max seconds to wait for answer (0 = infinite)")

    # report
    p_rep = sub.add_parser("report", parents=[common], help="Submit round completion/failure digest report")
    p_rep.add_argument("--tag", default=None, help="Task tag")
    p_rep.add_argument("--round", type=int, default=None, help="Task round number")
    p_rep.add_argument("--driver", default=None, help="Driver name (default: mailbox_wait)")
    p_rep.add_argument("--session-id", "--worker-session-id", dest="session_id", default=None, help="Worker session ID")
    p_rep.add_argument("--status", choices=("done", "failed"), default="done", help="Outcome status")
    p_rep.add_argument("--digest", default=None, help="Concise digest summary (or '-' to read stdin)")
    p_rep.add_argument("--digest-file", default=None, help="Read digest text from UTF-8 file")
    p_rep.add_argument("--verify-exit-code", type=int, default=None, help="Exit code of verify_cmd")
    p_rep.add_argument("--verify-summary", default="", help="Short summary of test/verify run")
    p_rep.add_argument("--raw-log-path", default=None, help="Optional relative path to raw log file")

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    # Support global flags passed either before or after subcommand:
    parser = build_parser()
    # Parse cleanly even when --url/--token is supplied before subcommand
    raw_args = list(sys.argv[1:] if argv is None else argv)
    # Extract pre-subcommand global flags if present so subparser defaults don't overwrite them with None
    pre_url: str | None = None
    pre_token: str | None = None
    pre_config: str | None = None
    args = parser.parse_args(raw_args)

    # Check if user passed --url / --token / --config before subcommand (overwritten by subparser's default=None)
    sub_idx = -1
    subcommands = {"status", "poll", "claim", "wait", "heartbeat", "ask", "report"}
    for idx, tok in enumerate(raw_args):
        if tok in subcommands:
            sub_idx = idx
            break
    if sub_idx > 0:
        i = 0
        while i < sub_idx:
            tok = raw_args[i]
            if tok == "--url" and i + 1 < sub_idx:
                pre_url = raw_args[i + 1]
                i += 2
                continue
            if tok.startswith("--url="):
                pre_url = tok.split("=", 1)[1]
            elif tok == "--token" and i + 1 < sub_idx:
                pre_token = raw_args[i + 1]
                i += 2
                continue
            elif tok.startswith("--token="):
                pre_token = tok.split("=", 1)[1]
            elif tok == "--config" and i + 1 < sub_idx:
                pre_config = raw_args[i + 1]
                i += 2
                continue
            elif tok.startswith("--config="):
                pre_config = tok.split("=", 1)[1]
            i += 1

    eff_url_arg = args.url if args.url is not None else pre_url
    eff_token_arg = args.token if args.token is not None else pre_token
    eff_cfg_arg = args.config if args.config is not None else pre_config

    base_url, token = resolve_connection(
        url_arg=eff_url_arg,
        token_arg=eff_token_arg,
        config_path=Path(eff_cfg_arg) if eff_cfg_arg else None,
    )

    cmd = args.command
    if cmd == "status":
        return cmd_status(args, base_url, token)
    if cmd in ("poll", "claim"):
        return cmd_poll(args, base_url, token)
    if cmd == "wait":
        return cmd_wait(args, base_url, token)
    if cmd == "heartbeat":
        return cmd_heartbeat(args, base_url, token)
    if cmd == "ask":
        return cmd_ask(args, base_url, token)
    if cmd == "report":
        return cmd_report(args, base_url, token)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

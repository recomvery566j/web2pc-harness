"""Browser Userscript Bridge Lite manager for pc-harness-mcp.

Preserves Turn-1 delayed conversation_id rebinding (`awaiting_cid`: bind `tab_id` first
when `/app` has no session ID yet, then atomically rebind once `register_session` or
`poll_tasks` reports the real `conversation_id`), enqueues `continue_turn` wakeups with
`harness_meta`, exposes live `active_harness` badge state on `GET /bridge/tasks`, and
supports manual `POST /bridge/nudge_audit`.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

LOG = logging.getLogger("pc-harness-mcp.bridge")

_CID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")


def clean_conversation_id(raw: Any) -> str | None:
    if not raw:
        return None
    val = str(raw).strip()
    if not val or not _CID_SAFE_RE.match(val):
        return None
    return val


class BridgeLiteManager:
    """Thread-safe session & wakeup coordinator between HarnessOrchestrator and Tampermonkey."""

    def __init__(
        self,
        get_active_harness: Callable[[], dict[str, Any] | None] | None = None,
        on_cid_bound: Callable[[str, str], None] | None = None,
        on_nudge_audit: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        tab_ttl_sec: float = 30.0,
        task_ttl_sec: float = 1800.0,
        workspace_mgr: Any = None,
        rules_mgr: Any = None,
        ledger_mgr: Any = None,
    ) -> None:
        self._get_active_harness = get_active_harness
        self._on_cid_bound = on_cid_bound
        self._on_nudge_audit = on_nudge_audit
        self.workspace_mgr = workspace_mgr
        self.rules_mgr = rules_mgr
        self.ledger_mgr = ledger_mgr
        self.tab_ttl_sec = max(5.0, float(tab_ttl_sec))
        self.task_ttl_sec = max(60.0, float(task_ttl_sec))

        self.lock = threading.Lock()
        self.tabs: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.active_tab_id: str | None = None
        self.active_conversation_id: str | None = None

    def set_active_harness_provider(self, cb: Callable[[], dict[str, Any] | None] | None) -> None:
        self._get_active_harness = cb

    def set_cid_bound_callback(self, cb: Callable[[str, str], None] | None) -> None:
        self._on_cid_bound = cb

    def set_nudge_callback(self, cb: Callable[[dict[str, Any]], dict[str, Any]] | None) -> None:
        self._on_nudge_audit = cb

    def set_workspace_manager(self, mgr: Any) -> None:
        self.workspace_mgr = mgr

    def set_rules_manager(self, mgr: Any) -> None:
        self.rules_mgr = mgr

    def set_ledger_manager(self, mgr: Any) -> None:
        self.ledger_mgr = mgr

    def resolve_caller_context(self) -> dict[str, str | None]:
        """Return `{conversation_id, tab_id}` prioritizing a unique generating tab, else active tab."""
        now = time.time()
        with self.lock:
            self._prune_locked(now)
            gen_tabs = [t for t in self.tabs.values() if t.get("is_generating")]
            if len(gen_tabs) == 1:
                gt = gen_tabs[0]
                return {
                    "conversation_id": gt.get("conversation_id") or None,
                    "tab_id": gt.get("tab_id") or None,
                }
            if self.active_tab_id and self.active_tab_id in self.tabs:
                at = self.tabs[self.active_tab_id]
                return {
                    "conversation_id": at.get("conversation_id") or self.active_conversation_id,
                    "tab_id": at.get("tab_id") or self.active_tab_id,
                }
            return {
                "conversation_id": self.active_conversation_id,
                "tab_id": self.active_tab_id,
            }

    def _build_workspace_and_rules_meta(
        self,
        *,
        cid: str | None,
        tab_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        ws_info: dict[str, Any] | None = None
        eff_ws: Path | None = None
        if self.workspace_mgr is not None:
            try:
                ws_info = self.workspace_mgr.get_effective_workspace(cid=cid, tab_id=tab_id)
                if ws_info and ws_info.get("workspace_dir"):
                    eff_ws = Path(ws_info["workspace_dir"])
            except Exception as exc:  # noqa: BLE001
                LOG.warning("get_effective_workspace failed: %s", exc)
        rules_status: dict[str, Any] | None = None
        if self.rules_mgr is not None:
            try:
                skey = f"cid:{cid}" if cid else f"tab:{tab_id}"
                rules_status = self.rules_mgr.peek_status(
                    session_key=skey,
                    cid=cid,
                    tab_id=tab_id,
                    default_rules_dir=eff_ws,
                )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("rules peek_status failed: %s", exc)
        return ws_info, rules_status

    def _get_active_harness_safe(self) -> dict[str, Any] | None:
        if self._get_active_harness is None:
            return None
        try:
            res = self._get_active_harness()
            if isinstance(res, dict):
                out = dict(res)
                out["tag"] = str(res.get("tag") or "")
                out["round"] = int(res.get("round") or 1)
                out["status"] = str(res.get("status") or "")
                out["title"] = str(res.get("title") or "")
                return out
        except Exception as exc:  # noqa: BLE001
            LOG.warning("active_harness callback failed: %s", exc)
        return None

    def _prune_locked(self, now: float) -> None:
        stale_tabs = [
            tid for tid, rec in self.tabs.items()
            if (now - float(rec["updated_at"])) > self.tab_ttl_sec
        ]
        for tid in stale_tabs:
            self.tabs.pop(tid, None)

        if self.active_tab_id and self.active_tab_id not in self.tabs:
            self.active_tab_id = None
            if self.tabs:
                latest = max(self.tabs.values(), key=lambda r: float(r["updated_at"]))
                self.active_tab_id = latest["tab_id"]

        stale_tasks = [
            kid for kid, task in self.tasks.items()
            if task["status"] in ("completed", "failed", "cancelled")
            and (now - float(task["updated_at"])) > self.task_ttl_sec
        ]
        for kid in stale_tasks:
            self.tasks.pop(kid, None)

    def _rebind_awaiting_tasks_locked(self, tab_id: str, cid: str, now: float) -> list[str]:
        resolved_ids: list[str] = []
        for task in self.tasks.values():
            if task["status"] != "awaiting_cid":
                continue
            bound_tab = task.get("target_tab_id")
            if bound_tab == tab_id or not bound_tab or bound_tab not in self.tabs:
                task["target_conversation_id"] = cid
                task["target_tab_id"] = tab_id
                task["status"] = "queued"
                task["updated_at"] = now
                resolved_ids.append(task["task_id"])
        return resolved_ids

    def register_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Register or refresh browser tab heartbeat & perform Turn-1 delayed cid rebinding."""
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        tab_id = str(payload.get("tab_id") or "").strip()
        if not tab_id:
            raise ValueError("tab_id is required")

        cid = clean_conversation_id(payload.get("conversation_id"))
        url = str(payload.get("url") or "")
        if "/_/" in url:
            return {
                "ok": True,
                "ignored": True,
                "tab_id": tab_id,
                "conversation_id": cid,
                "active_conversation_id": self.active_conversation_id,
                "resolved_tasks": [],
                "active_harness": self._get_active_harness_safe(),
            }

        now = time.time()
        cid_changed = False
        prev_cid: str | None = None
        with self.lock:
            self._prune_locked(now)
            prev = self.tabs.get(tab_id)
            prev_cid = prev.get("conversation_id") if prev else None
            rec = {
                "tab_id": tab_id,
                "conversation_id": cid,
                "url": url,
                "title": str(payload.get("title") or ""),
                "is_generating": bool(payload.get("is_generating", False)),
                "focused": bool(payload.get("focused", False)),
                "updated_at": now,
                "first_seen_at": prev["first_seen_at"] if prev else now,
            }
            self.tabs[tab_id] = rec

            if (
                self.active_tab_id is None
                or self.active_tab_id == tab_id
                or rec["focused"]
                or rec["is_generating"]
                or prev is None
                or (prev and prev.get("conversation_id") != cid and cid)
            ):
                self.active_tab_id = tab_id
                if cid:
                    self.active_conversation_id = cid

            if cid and (prev is None or prev.get("conversation_id") != cid):
                cid_changed = True

            resolved_ids: list[str] = []
            if cid:
                resolved_ids = self._rebind_awaiting_tasks_locked(tab_id, cid, now)

        if self.workspace_mgr is not None:
            try:
                if cid:
                    self.workspace_mgr.bind_tab_to_conversation(tab_id, cid, url=url, title=rec["title"])
                elif prev_cid:
                    self.workspace_mgr.bind_tab_to_conversation(tab_id, None, url=url, title=rec["title"])
            except Exception as exc:  # noqa: BLE001
                LOG.warning("workspace_mgr.bind_tab_to_conversation failed: %s", exc)
        if self.rules_mgr is not None:
            try:
                if cid:
                    self.rules_mgr.bind_tab_to_conversation(tab_id, cid)
                elif prev_cid:
                    self.rules_mgr.bind_tab_to_conversation(tab_id, None)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("rules_mgr.bind_tab_to_conversation failed: %s", exc)

        if self.ledger_mgr is not None:
            try:
                ws_dir = None
                if self.workspace_mgr is not None:
                    ws_dir = Path(self.workspace_mgr.get_effective_workspace(cid=cid, tab_id=tab_id)["workspace_dir"])
                if cid:
                    self.ledger_mgr.bind_tab_to_conversation(tab_id, cid, active_ws=ws_dir)
                elif prev_cid:
                    self.ledger_mgr.bind_tab_to_conversation(tab_id, None, active_ws=ws_dir)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("ledger_mgr.bind_tab_to_conversation failed: %s", exc)

        if cid and (cid_changed or resolved_ids) and self._on_cid_bound is not None:
            try:
                self._on_cid_bound(tab_id, cid)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("on_cid_bound callback failed: %s", exc)

        ws_info, rules_status = self._build_workspace_and_rules_meta(cid=cid, tab_id=tab_id)
        return {
            "ok": True,
            "tab_id": tab_id,
            "conversation_id": cid,
            "active_conversation_id": self.active_conversation_id,
            "resolved_tasks": resolved_ids,
            "active_harness": self._get_active_harness_safe(),
            "workspace": ws_info,
            "workspace_binding": ws_info,
            "rules_status": rules_status,
        }

    # Alias for pc-work-mcp userscript compatibility (`/bridge/heartbeat`)
    heartbeat = register_session

    def _pick_target_locked(
        self,
        requested_cid: str | None = None,
        requested_tab_id: str | None = None,
    ) -> tuple[str | None, str | None, bool]:
        """Return `(target_cid, target_tab_id, awaiting_cid)`."""
        cid = clean_conversation_id(requested_cid)
        tab_id = str(requested_tab_id or "").strip() or None

        if cid:
            for tab in self.tabs.values():
                if tab.get("conversation_id") == cid:
                    return cid, tab["tab_id"], False
            return cid, tab_id, False

        if tab_id:
            tab = self.tabs.get(tab_id)
            if tab and tab.get("conversation_id"):
                return tab["conversation_id"], tab_id, False
            return None, tab_id, True

        gen_tabs = [t for t in self.tabs.values() if t.get("is_generating")]
        if len(gen_tabs) == 1:
            gt = gen_tabs[0]
            if gt.get("conversation_id"):
                return gt["conversation_id"], gt["tab_id"], False
            return None, gt["tab_id"], True

        if self.active_tab_id and self.active_tab_id in self.tabs:
            tab = self.tabs[self.active_tab_id]
            if tab.get("conversation_id"):
                return tab["conversation_id"], tab["tab_id"], False
            return None, tab["tab_id"], True

        if self.tabs:
            latest = max(self.tabs.values(), key=lambda r: float(r["updated_at"]))
            if latest.get("conversation_id"):
                return latest["conversation_id"], latest["tab_id"], False
            return None, latest["tab_id"], True

        if self.active_conversation_id:
            return self.active_conversation_id, None, False

        return None, None, True

    def capture_web_binding(
        self,
        conversation_id: str | None = None,
        tab_id: str | None = None,
    ) -> dict[str, Any]:
        """Capture current web session binding for a newly dispatched task."""
        now = time.time()
        with self.lock:
            self._prune_locked(now)
            target_cid, target_tab_id, awaiting = self._pick_target_locked(conversation_id, tab_id)
            return {
                "conversation_id": target_cid,
                "tab_id": target_tab_id,
                "awaiting_cid": awaiting,
            }

    def enqueue_wakeup(
        self,
        prompt: str,
        *,
        conversation_id: str | None = None,
        tab_id: str | None = None,
        harness_meta: dict[str, Any] | None = None,
        delay_sec: int = 3,
        jitter_max_sec: int = 1,
        turn_index: int = 1,
        max_auto_turns: int = 5,
        supersede_pending: bool = False,
    ) -> dict[str, Any]:
        """Enqueue a `continue_turn` browser wakeup task with optional `harness_meta`."""
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ValueError("wakeup prompt is required")

        now = time.time()
        task_id = "wake_" + uuid.uuid4().hex[:12]
        meta = dict(harness_meta or {})

        with self.lock:
            self._prune_locked(now)
            target_cid, target_tab_id, awaiting = self._pick_target_locked(conversation_id, tab_id)

            if supersede_pending:
                for old in self.tasks.values():
                    if old.get("type") != "continue_turn":
                        continue
                    if old.get("status") not in ("awaiting_cid", "queued"):
                        continue
                    same_target = (
                        (target_cid and old.get("target_conversation_id") == target_cid)
                        or (not target_cid and target_tab_id and old.get("target_tab_id") == target_tab_id)
                    )
                    if same_target:
                        old["status"] = "cancelled"
                        old["error"] = "superseded_by_newer_wakeup"
                        old["updated_at"] = now

            task = {
                "task_id": task_id,
                "type": "continue_turn",
                "kind": "continue_turn",
                "status": "awaiting_cid" if awaiting else "queued",
                "target_conversation_id": target_cid,
                "target_tab_id": target_tab_id,
                "claimed_by_tab": None,
                "open_dispatched": False,
                "prompt": clean_prompt,
                "harness_meta": meta,
                "delay_sec": max(1, min(int(delay_sec if delay_sec is not None else 3), 60)),
                "jitter_max_sec": max(0, min(int(jitter_max_sec if jitter_max_sec is not None else 1), 10)),
                "turn_index": int(turn_index),
                "max_auto_turns": int(max_auto_turns),
                "created_at": now,
                "updated_at": now,
                "result": None,
                "error": None,
            }
            self.tasks[task_id] = task
            return self._public_task(task)

    def poll_tasks(self, tab_id: str, conversation_id: str | None = None) -> dict[str, Any]:
        """Poll queued wakeup tasks for `(tab_id, conversation_id)` and include live `active_harness`."""
        clean_tab = str(tab_id or "").strip()
        if not clean_tab:
            raise ValueError("tab_id is required")
        cid = clean_conversation_id(conversation_id)
        now = time.time()
        newly_bound_cid = False

        with self.lock:
            self._prune_locked(now)
            if clean_tab in self.tabs:
                prev_cid = self.tabs[clean_tab].get("conversation_id")
                self.tabs[clean_tab]["updated_at"] = now
                if cid:
                    self.tabs[clean_tab]["conversation_id"] = cid
                    self.active_conversation_id = cid
                    if prev_cid != cid:
                        newly_bound_cid = True
            else:
                self.tabs[clean_tab] = {
                    "tab_id": clean_tab,
                    "conversation_id": cid,
                    "url": "",
                    "title": "",
                    "is_generating": False,
                    "focused": False,
                    "updated_at": now,
                    "first_seen_at": now,
                }
                if self.active_tab_id is None:
                    self.active_tab_id = clean_tab
                if cid:
                    self.active_conversation_id = cid
                    newly_bound_cid = True

            if cid:
                resolved = self._rebind_awaiting_tasks_locked(clean_tab, cid, now)
                if resolved:
                    newly_bound_cid = True

            leader_tab_id = self.active_tab_id
            if not leader_tab_id and self.tabs:
                leader_tab_id = max(self.tabs.values(), key=lambda r: float(r["updated_at"]))["tab_id"]

            claimed_tasks: list[dict[str, Any]] = []
            actions: list[dict[str, Any]] = []

            for task in self.tasks.values():
                if task["status"] != "queued":
                    continue
                target_cid = task.get("target_conversation_id")

                # Case 1: Current tab matches target conversation_id -> claim immediately
                if target_cid and cid == target_cid:
                    task["status"] = "running"
                    task["claimed_by_tab"] = clean_tab
                    task["updated_at"] = now
                    pub = self._public_task(task)
                    claimed_tasks.append(pub)
                    actions.append({"action": task["kind"], "task": pub})
                    break

                # Case 2: Target conversation_id is not open in any live tab -> ask leader tab to open it
                if target_cid and not task.get("open_dispatched"):
                    cid_open_anywhere = any(
                        t.get("conversation_id") == target_cid for t in self.tabs.values()
                    )
                    if not cid_open_anywhere and clean_tab == leader_tab_id:
                        task["open_dispatched"] = True
                        task["updated_at"] = now
                        open_url = f"https://gemini.google.com/app/{target_cid}"
                        actions.append({
                            "action": "open_conversation",
                            "conversation_id": target_cid,
                            "url": open_url,
                            "task_id": task["task_id"],
                        })
                        break

                # Case 3: Fallback task bound directly to this tab without target_cid
                if not target_cid and (task.get("target_tab_id") == clean_tab or not task.get("target_tab_id")):
                    task["status"] = "running"
                    task["claimed_by_tab"] = clean_tab
                    task["updated_at"] = now
                    pub = self._public_task(task)
                    claimed_tasks.append(pub)
                    actions.append({"action": task["kind"], "task": pub})
                    break

        if newly_bound_cid and cid:
            if self.workspace_mgr is not None:
                try:
                    self.workspace_mgr.bind_tab_to_conversation(clean_tab, cid)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("workspace_mgr.bind_tab_to_conversation failed during poll: %s", exc)
            if self.rules_mgr is not None:
                try:
                    self.rules_mgr.bind_tab_to_conversation(clean_tab, cid)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("rules_mgr.bind_tab_to_conversation failed during poll: %s", exc)
            if self.ledger_mgr is not None:
                try:
                    ws_dir = None
                    if self.workspace_mgr is not None:
                        ws_dir = Path(self.workspace_mgr.get_effective_workspace(cid=cid, tab_id=clean_tab)["workspace_dir"])
                    self.ledger_mgr.bind_tab_to_conversation(clean_tab, cid, active_ws=ws_dir)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("ledger_mgr.bind_tab_to_conversation failed during poll: %s", exc)
            if self._on_cid_bound is not None:
                try:
                    self._on_cid_bound(clean_tab, cid)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("on_cid_bound callback failed during poll: %s", exc)

        ws_info, rules_status = self._build_workspace_and_rules_meta(cid=cid, tab_id=clean_tab)
        return {
            "ok": True,
            "tab_id": clean_tab,
            "conversation_id": cid,
            "tasks": claimed_tasks,
            "actions": actions,
            "active_harness": self._get_active_harness_safe(),
            "workspace": ws_info,
            "workspace_binding": ws_info,
            "rules_status": rules_status,
        }

    def complete_task(self, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Complete or update a polled bridge task (`POST /bridge/tasks/<id>/complete`)."""
        clean_id = str(task_id or "").strip()
        data = payload if isinstance(payload, dict) else {}
        if not clean_id:
            clean_id = str(data.get("task_id") or "").strip()
        if not clean_id:
            raise ValueError("task_id is required")

        raw_status = str(data.get("status") or "completed").strip().lower()
        if raw_status in ("done", "ok", "success"):
            status = "completed"
        elif raw_status in ("running", "completed", "failed", "cancelled"):
            status = raw_status
        else:
            raise ValueError(f"invalid task status: {raw_status!r}")

        now = time.time()
        with self.lock:
            task = self.tasks.get(clean_id)
            if not task:
                raise KeyError(f"unknown task_id: {clean_id}")
            if task["status"] == "cancelled" and status != "cancelled":
                pub = self._public_task(task)
                return {"ok": True, "task": pub, **pub}

            task["status"] = status
            task["updated_at"] = now
            cid = clean_conversation_id(data.get("conversation_id"))
            if cid:
                task["target_conversation_id"] = cid
            if "result" in data and data["result"] is not None:
                task["result"] = data["result"]
            if data.get("error"):
                task["error"] = str(data["error"])
            pub = self._public_task(task)
            return {"ok": True, "task": pub, **pub}

    def report_task_result(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Alias compatible with `POST /bridge/task_result`."""
        if not isinstance(payload, dict):
            raise ValueError("JSON object expected")
        tid = str(payload.get("task_id") or "").strip()
        return self.complete_task(tid, payload)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.lock:
            task = self.tasks.get(str(task_id or "").strip())
            return self._public_task(task) if task else None

    def nudge_audit(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Handle manual `POST /bridge/nudge_audit` from the userscript pill."""
        data = payload if isinstance(payload, dict) else {}
        if self._on_nudge_audit is not None:
            return self._on_nudge_audit(data)

        cid = clean_conversation_id(data.get("conversation_id"))
        tab_id = str(data.get("tab_id") or "").strip() or None
        active = self._get_active_harness_safe()
        tag = str(data.get("tag") or (active or {}).get("tag") or "").strip()
        round_num = int((active or {}).get("round") or 1)
        note = str(data.get("note") or data.get("message") or "").strip()

        if tag:
            prompt = (
                f"[Harness 手动催审 | tag: {tag} | R{round_num}] "
                f"用户告知本地从端工作区修改已就绪。请立即调用 `harness_audit(tag=\"{tag}\")` 进行客观增量 Diff 验收，"
                f"验收后调用 `harness_resolve` 收口。"
            )
        else:
            prompt = (
                "[Harness 手动催审] 用户告知本地从端修改已就绪。请调用 `harness_audit()` 进行客观增量 Diff 验收并收口。"
            )
        if note:
            prompt += f"\n附言：{note}"

        wakeup = self.enqueue_wakeup(
            prompt,
            conversation_id=cid,
            tab_id=tab_id,
            harness_meta={
                "source": "nudge_audit",
                "tag": tag or None,
                "round": round_num,
            },
            supersede_pending=True,
        )
        return {
            "ok": True,
            "queued": True,
            "task": wakeup,
            "active_harness": active,
        }

    def status_snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self.lock:
            self._prune_locked(now)
            tabs = [
                {
                    "tab_id": rec["tab_id"],
                    "conversation_id": rec["conversation_id"],
                    "url": rec["url"],
                    "title": rec["title"],
                    "is_generating": rec["is_generating"],
                    "focused": rec.get("focused", False),
                    "age_sec": round(now - float(rec["updated_at"]), 1),
                }
                for rec in sorted(self.tabs.values(), key=lambda r: float(r["updated_at"]), reverse=True)
            ]
            recent_tasks = [
                self._public_task(t)
                for t in sorted(self.tasks.values(), key=lambda x: float(x["updated_at"]), reverse=True)[:20]
            ]
            active_tab = self.active_tab_id
            active_cid = self.active_conversation_id

        return {
            "ok": True,
            "connected_tabs": len(tabs),
            "active_tab_id": active_tab,
            "active_conversation_id": active_cid,
            "tabs": tabs,
            "tasks": recent_tasks,
            "active_harness": self._get_active_harness_safe(),
        }

    @staticmethod
    def _public_task(task: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": task["task_id"],
            "task_id": task["task_id"],
            "type": task["type"],
            "kind": task["kind"],
            "status": task["status"],
            "prompt": task.get("prompt", ""),
            "harness_meta": dict(task.get("harness_meta") or {}),
            "target_conversation_id": task.get("target_conversation_id"),
            "target_tab_id": task.get("target_tab_id"),
            "conversation_id": task.get("target_conversation_id"),
            "tab_id": task.get("target_tab_id"),
            "delay_sec": task.get("delay_sec", 3),
            "jitter_max_sec": task.get("jitter_max_sec", 1),
            "turn_index": task.get("turn_index", 1),
            "max_auto_turns": task.get("max_auto_turns", 5),
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "result": task.get("result"),
            "error": task.get("error"),
        }

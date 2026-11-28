"""Unit tests for store.py and attribution.py."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from attribution import ATTRIBUTION_KINDS, classify_probe, sanitize_sensitive_values
from store import (
    ACTIVE_STATUSES,
    FINAL_CLOSED_STATUSES,
    TERMINAL_WORK_STATUSES,
    TaskStore,
)


def _sample_task(
    tag: str,
    *,
    batch_id: str | None = None,
    worker_id: str | None = None,
    driver: str = "acp_stdio",
    status: str = "queued",
    round_num: int = 1,
    depends_on: list[str] | None = None,
    scope_files: list[str] | None = None,
    created_at: float | None = None,
    updated_at: float | None = None,
) -> dict:
    now = time.time()
    task: dict = {
        "tag": tag,
        "batch_id": batch_id,
        "round": round_num,
        "status": status,
        "resolution": None,
        "created_at": created_at if created_at is not None else now,
        "updated_at": updated_at if updated_at is not None else now,
        "worker_binding": {
            "driver": driver,
        },
        "spec": {
            "title": f"Task {tag}",
            "objective": f"Do work for {tag}",
            "scope_files": scope_files or [],
        },
    }
    if worker_id is not None:
        task["worker_binding"]["worker_id"] = worker_id
    if depends_on is not None:
        task["depends_on"] = depends_on
    return task


class TestTaskStore(unittest.TestCase):
    def test_status_constants(self) -> None:
        self.assertEqual(ACTIVE_STATUSES, ("waiting_deps", "queued", "running", "awaiting_approval"))
        self.assertEqual(TERMINAL_WORK_STATUSES, ("done", "failed", "skipped_dep_failed"))
        self.assertEqual(FINAL_CLOSED_STATUSES, ("approved", "aborted"))

    def test_wal_pragmas_and_windows_tempdir_cleanup(self) -> None:
        tmpdir = Path(tempfile.mkdtemp(prefix="harness_store_test_"))
        db_path = tmpdir / ".harness" / "harness.db"
        store = TaskStore(db_path)
        try:
            mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
            sync = store._conn.execute("PRAGMA synchronous").fetchone()[0]
            busy = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
            self.assertIn(int(sync), (1, 2))
            self.assertEqual(int(busy), 5000)

            store.upsert_task(_sample_task("T-1128-01", batch_id="B-1128-01", worker_id="dsh-coder"))
            got = store.get_task("T-1128-01")
            self.assertIsNotNone(got)
            self.assertEqual(got["batch_id"], "B-1128-01")
            self.assertEqual(got["worker_id"], "dsh-coder")
            self.assertEqual(got["driver"], "acp_stdio")
        finally:
            store.close()
            store.close()  # idempotent close

        # On Windows, an unclosed SQLite WAL handle triggers WinError 32 here.
        shutil.rmtree(tmpdir)
        self.assertFalse(tmpdir.exists())

    def test_context_manager_and_upsert_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "harness.db"
            with TaskStore(db_path) as store:
                # Minimal task relying on fallbacks
                minimal = {
                    "tag": "T-MIN-01",
                    "worker_binding": {"driver": "spawn_cli"},
                    "spec": {
                        "depends_on": ["T-MIN-00"],
                        "scope_files": ["src/a.py"],
                    },
                }
                store.upsert_task(minimal)
                got = store.get_task("T-MIN-01")
                self.assertIsNotNone(got)
                self.assertEqual(got["driver"], "spawn_cli")
                self.assertEqual(got["worker_id"], "spawn_cli")
                self.assertEqual(got["round"], 1)
                self.assertEqual(got["status"], "queued")
                self.assertEqual(got["depends_on"], ["T-MIN-00"])

                # Delete returns True then False
                self.assertTrue(store.delete_task("T-MIN-01"))
                self.assertFalse(store.delete_task("T-MIN-01"))
                self.assertIsNone(store.get_task("T-MIN-01"))

    def test_list_tasks_and_count_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TaskStore(Path(tmp) / "harness.db") as store:
                store.upsert_task(_sample_task("T-02", batch_id="B-1", worker_id="w1", status="queued", created_at=20.0))
                store.upsert_task(_sample_task("T-01", batch_id="B-1", worker_id="w1", status="running", created_at=10.0))
                store.upsert_task(_sample_task("T-03", batch_id="B-1", worker_id="w2", status="awaiting_approval", created_at=30.0))
                store.upsert_task(_sample_task("T-04", batch_id="B-2", worker_id="w1", status="waiting_deps", created_at=40.0))
                store.upsert_task(_sample_task("T-05", batch_id="B-2", worker_id="w1", status="done", created_at=50.0))

                ordered = store.list_tasks(batch_id="B-1")
                self.assertEqual([t["tag"] for t in ordered], ["T-01", "T-02", "T-03"])
                self.assertEqual(store.list_tasks(statuses=[]), [])

                # count_active default excludes queued and waiting_deps
                self.assertEqual(store.count_active(), 2)
                self.assertEqual(store.count_active(include_queued=True), 3)
                self.assertEqual(store.count_active(worker_id="w1"), 1)
                self.assertEqual(store.count_active(worker_id="w1", include_queued=True), 2)
                self.assertEqual(store.count_active(worker_id="w2"), 1)
                self.assertEqual(store.count_active(driver="acp_stdio", include_queued=True), 3)

    def test_logs_incremental_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TaskStore(Path(tmp) / "harness.db") as store:
                id1 = store.append_log("T-01", "line 1", round_num=1, stream="stdout", ts=100.0)
                id2 = store.append_log("T-01", "x" * 4500, round_num=1, stream="stderr", ts=101.0)
                id3 = store.append_log("T-01", "round 2 line", round_num=2, stream="stdout", ts=102.0)

                all_logs = store.get_logs("T-01")
                self.assertEqual([e["id"] for e in all_logs], [id1, id2, id3])
                self.assertLessEqual(len(all_logs[1]["line"]), 4000)
                self.assertIn("truncated", all_logs[1]["line"])

                after = store.get_logs("T-01", after_id=id1)
                self.assertEqual([e["id"] for e in after], [id2, id3])

                r2 = store.get_logs("T-01", round_num=2)
                self.assertEqual(len(r2), 1)
                self.assertEqual(r2[0]["line"], "round 2 line")

    def test_concurrent_multithread_upserts_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TaskStore(Path(tmp) / "harness.db") as store:
                errors: list[BaseException] = []

                def worker(idx: int) -> None:
                    try:
                        tag = f"T-CONC-{idx:02d}"
                        for step in range(15):
                            status = "running" if step < 14 else "done"
                            store.upsert_task(
                                _sample_task(
                                    tag,
                                    batch_id="B-CONC",
                                    worker_id=f"w-{idx % 3}",
                                    status=status,
                                    updated_at=float(step),
                                )
                            )
                            store.append_log(tag, f"step {step}", round_num=1)
                    except BaseException as exc:  # pragma: no cover
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                self.assertEqual(errors, [])
                tasks = store.list_tasks(batch_id="B-CONC")
                self.assertEqual(len(tasks), 8)
                self.assertTrue(all(t["status"] == "done" for t in tasks))
                for i in range(8):
                    self.assertEqual(len(store.get_logs(f"T-CONC-{i:02d}")), 15)

    def test_import_legacy_dir_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            (root / "01_queued").mkdir(parents=True)
            (root / "04_done").mkdir(parents=True)
            (root / "05_failed").mkdir(parents=True)

            (root / "01_queued" / "T-LEG-01.json").write_text(
                json.dumps(_sample_task("T-LEG-01", status="queued", updated_at=1.0)),
                encoding="utf-8",
            )
            (root / "04_done" / "T-LEG-02.json").write_text(
                json.dumps(_sample_task("T-LEG-02", status="done", updated_at=5.0)),
                encoding="utf-8",
            )
            # Malformed JSON & missing tag should be ignored safely
            (root / "05_failed" / "broken.json").write_text("{not json", encoding="utf-8")
            (root / "05_failed" / "notag.json").write_text('{"status": "failed"}', encoding="utf-8")

            with TaskStore(Path(tmp) / "harness.db") as store:
                # Pre-existing task should not be overwritten by legacy import
                store.upsert_task(_sample_task("T-LEG-01", status="running", updated_at=99.0))
                imported = store.import_legacy_dir_tasks(root)
                self.assertEqual(imported, 1)
                self.assertEqual(store.get_task("T-LEG-01")["status"], "running")
                self.assertEqual(store.get_task("T-LEG-02")["status"], "done")
                self.assertEqual(store.import_legacy_dir_tasks(root), 0)
                self.assertEqual(store.import_legacy_dir_tasks(Path(tmp) / "missing"), 0)


class TestAttribution(unittest.TestCase):
    def test_all_8_classify_probe_kinds(self) -> None:
        seen_kinds: set[str] = set()

        r_ok = classify_probe(status=200, content="OK", model_id="m1")
        self.assertTrue(r_ok["ok"])
        self.assertEqual(r_ok["kind"], "ok")
        seen_kinds.add(r_ok["kind"])

        r_empty = classify_probe(status=200, content="   ", model_id="m1")
        self.assertFalse(r_empty["ok"])
        self.assertEqual(r_empty["kind"], "empty_output")
        seen_kinds.add(r_empty["kind"])

        r_rate = classify_probe(status=429, body={"error": "too many requests"})
        self.assertEqual(r_rate["kind"], "rate_limited")
        seen_kinds.add(r_rate["kind"])

        r_quota = classify_probe(status=402, body={"error": {"message": "insufficient_quota"}})
        self.assertEqual(r_quota["kind"], "quota_exhausted")
        seen_kinds.add(r_quota["kind"])

        r_auth = classify_probe(status=401, body={"message": "invalid api key"})
        self.assertEqual(r_auth["kind"], "auth_failed")
        seen_kinds.add(r_auth["kind"])

        r_model = classify_probe(status=404, body={"error": "model_not_found"}, models=["gpt-4o"])
        self.assertEqual(r_model["kind"], "no_model")
        self.assertIn("gpt-4o", r_model["reason"])
        seen_kinds.add(r_model["kind"])

        r_unreach = classify_probe(exception=urllib.error.URLError("Connection refused"))
        self.assertEqual(r_unreach["kind"], "unreachable")
        seen_kinds.add(r_unreach["kind"])

        r_http = classify_probe(status=500, body={"error": "internal server error"})
        self.assertEqual(r_http["kind"], "http_error")
        seen_kinds.add(r_http["kind"])

        self.assertEqual(seen_kinds, set(ATTRIBUTION_KINDS))

    def test_classify_probe_sse_and_stderr_branches(self) -> None:
        self.assertEqual(
            classify_probe(sse_error={"error": "exceeded your current quota"})["kind"],
            "quota_exhausted",
        )
        self.assertEqual(
            classify_probe(sse_error="invalid token")["kind"],
            "auth_failed",
        )
        self.assertEqual(
            classify_probe(stderr="Error: unknown model 'foo-1'")["kind"],
            "no_model",
        )
        self.assertEqual(
            classify_probe(exception=TimeoutError("timed out"))["kind"],
            "unreachable",
        )
        self.assertEqual(
            classify_probe(content="OK")["kind"],
            "ok",
        )

    def test_sanitize_sensitive_values_precision(self) -> None:
        payload = {
            "usage": {
                "max_tokens": 4096,
                "token_count": 1200,
                "prompt_tokens": 500,
                "completion_tokens": 700,
                "total_tokens": 1200,
            },
            "auth": {
                "local_token": "tok_local_999999",
                "api_key": "sk-proj-1234567890abcdef1234",
                "Authorization": "Bearer secret123",
                "client-secret": "cs-value",
                "cookie": "sid=xyz",
                "empty_secret": "",
            },
            "logs": [
                "curl -H 'Authorization: Bearer secret123' https://example.com",
                "leaked sk-1234567890abcdef123456 and ghp_AbCdEfGhIjKlMnOpQrSt123456 and AIzaSyA1234567890abcdefghijklmno",
                ("tuple_item", "custom_tok=myCustomSecret99", "short=abcde"),
            ],
        }
        cleaned = sanitize_sensitive_values(
            payload,
            extra_secrets=["myCustomSecret99", "abcde"],  # "abcde" < 6 chars must NOT be scrubbed
        )

        # Normal token telemetry keys MUST remain untouched
        self.assertEqual(cleaned["usage"]["max_tokens"], 4096)
        self.assertEqual(cleaned["usage"]["token_count"], 1200)
        self.assertEqual(cleaned["usage"]["prompt_tokens"], 500)
        self.assertEqual(cleaned["usage"]["completion_tokens"], 700)
        self.assertEqual(cleaned["usage"]["total_tokens"], 1200)

        # Sensitive keys redacted
        self.assertEqual(cleaned["auth"]["local_token"], "***REDACTED***")
        self.assertEqual(cleaned["auth"]["api_key"], "***REDACTED***")
        self.assertEqual(cleaned["auth"]["Authorization"], "***REDACTED***")
        self.assertEqual(cleaned["auth"]["client-secret"], "***REDACTED***")
        self.assertEqual(cleaned["auth"]["cookie"], "***REDACTED***")
        self.assertEqual(cleaned["auth"]["empty_secret"], "")

        # String scrubbing across nested lists/tuples
        self.assertIn("Bearer ***REDACTED***", cleaned["logs"][0])
        self.assertNotIn("secret123", cleaned["logs"][0])
        self.assertEqual(
            cleaned["logs"][1],
            "leaked ***REDACTED*** and ***REDACTED*** and ***REDACTED***",
        )
        self.assertIsInstance(cleaned["logs"][2], tuple)
        self.assertEqual(cleaned["logs"][2][1], "custom_tok=***REDACTED***")
        self.assertEqual(cleaned["logs"][2][2], "short=abcde")


if __name__ == "__main__":
    unittest.main()

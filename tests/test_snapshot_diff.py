"""Unit tests for snapshot_diff.py and readonly_tools.py (stdlib only, no .git dependency)."""

from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import snapshot_diff  # noqa: E402
from readonly_tools import ReadonlyToolset  # noqa: E402
from snapshot_diff import (  # noqa: E402
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_FILES,
    DEFAULT_IGNORE_GLOBS,
    capture_baseline,
    check_scope_conflicts,
    compute_audit_diff,
    rollback_to_baseline,
)


class TestSnapshotDiffAndRollback(unittest.TestCase):
    """Covers Git-less snapshot baseline, audit diff, scope check, folding/detail, and byte-exact rollback."""

    def test_interface_constants_and_signatures(self) -> None:
        self.assertIsInstance(DEFAULT_IGNORE_DIRS, set)
        self.assertIsInstance(DEFAULT_IGNORE_FILES, set)
        self.assertIsInstance(DEFAULT_IGNORE_GLOBS, tuple)
        for must_dir in (".git", ".harness", "node_modules", "__pycache__", ".venv"):
            self.assertIn(must_dir, DEFAULT_IGNORE_DIRS)
        self.assertIn("package-lock.json", DEFAULT_IGNORE_FILES)
        self.assertIn("*.min.js", DEFAULT_IGNORE_GLOBS)

        sig_cap = inspect.signature(capture_baseline)
        self.assertEqual(
            list(sig_cap.parameters.keys()),
            ["workspace", "tag", "round_num", "extra_ignore_dirs", "max_backup_bytes"],
        )
        self.assertEqual(sig_cap.parameters["round_num"].default, 1)
        self.assertIsNone(sig_cap.parameters["extra_ignore_dirs"].default)
        self.assertEqual(sig_cap.parameters["max_backup_bytes"].default, 524_288)

        sig_diff = inspect.signature(compute_audit_diff)
        self.assertEqual(
            list(sig_diff.parameters.keys()),
            [
                "workspace",
                "tag",
                "round_num",
                "scope_files",
                "detail_files",
                "max_inline_chars",
                "max_lines_per_file",
                "sibling_scopes",
                "extra_ignore_dirs",
            ],
        )
        self.assertEqual(sig_diff.parameters["round_num"].default, 1)
        self.assertIsNone(sig_diff.parameters["scope_files"].default)
        self.assertIsNone(sig_diff.parameters["detail_files"].default)
        self.assertEqual(sig_diff.parameters["max_inline_chars"].default, 12_000)
        self.assertEqual(sig_diff.parameters["max_lines_per_file"].default, 120)
        self.assertEqual(sig_diff.parameters["sibling_scopes"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(sig_diff.parameters["sibling_scopes"].default)
        self.assertEqual(sig_diff.parameters["extra_ignore_dirs"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(sig_diff.parameters["extra_ignore_dirs"].default)

        sig_rb = inspect.signature(rollback_to_baseline)
        self.assertEqual(
            list(sig_rb.parameters.keys()),
            ["workspace", "tag", "round_num", "only_files", "exclude_scopes", "extra_ignore_dirs"],
        )
        self.assertEqual(sig_rb.parameters["round_num"].default, 1)
        self.assertEqual(sig_rb.parameters["only_files"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(sig_rb.parameters["only_files"].default)
        self.assertEqual(sig_rb.parameters["exclude_scopes"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(sig_rb.parameters["exclude_scopes"].default)
        self.assertEqual(sig_rb.parameters["extra_ignore_dirs"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(sig_rb.parameters["extra_ignore_dirs"].default)

        sig_sc = inspect.signature(check_scope_conflicts)
        self.assertEqual(list(sig_sc.parameters.keys()), ["scope_a", "scope_b"])

        sig_ro = inspect.signature(ReadonlyToolset.__init__)
        self.assertEqual(
            list(sig_ro.parameters.keys()),
            ["self", "workspace", "ignore_dirs", "max_output_chars"],
        )
        self.assertEqual(sig_ro.parameters["max_output_chars"].default, 32_000)

    def test_gitless_add_modify_delete_and_dirty_files_not_reported(self) -> None:
        """1) No .git dir: added/modified/deleted tracked accurately; pre-existing dirty files ignored if unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Pre-existing dirty files before task dispatch (no .git directory at all)
            (ws / "dirty_uncommitted.py").write_text("x = 42  # local dirty edit\n", encoding="utf-8")
            (ws / "sub").mkdir()
            (ws / "sub" / "same_bytes.txt").write_bytes(b"keep-exact-bytes\r\n")

            # Files that worker will modify or delete
            (ws / "src").mkdir()
            (ws / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (ws / "legacy.txt").write_text("obsolete\n", encoding="utf-8")

            # Ignored directories should never pollute manifest or diff
            (ws / "node_modules" / "pkg").mkdir(parents=True)
            (ws / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
            (ws / "custom_cache").mkdir()
            (ws / "custom_cache" / "temp.dat").write_text("cached\n", encoding="utf-8")

            cap = capture_baseline(ws, "T-1128-01", round_num=1, extra_ignore_dirs=["custom_cache"])
            self.assertTrue(cap["ok"])
            self.assertEqual(cap["file_count"], 4)
            self.assertEqual(cap["backed_up_count"], 4)
            self.assertIsInstance(cap["captured_at"], float)

            snap_dir = Path(cap["snapshot_dir"])
            self.assertEqual(snap_dir, ws.resolve() / ".harness" / "snapshots" / "T-1128-01_r1")
            self.assertTrue((snap_dir / "manifest.json").is_file())

            # Immediately after capture with zero edits -> empty diff
            clean_diff = compute_audit_diff(ws, "T-1128-01", round_num=1)
            self.assertTrue(clean_diff["ok"])
            self.assertEqual(clean_diff["changed_files"], [])
            self.assertEqual(clean_diff["diff_text"], "")
            self.assertFalse(clean_diff["truncated"])

            # Simulate worker modifications:
            # - rewrite sub/same_bytes.txt with identical bytes (even if mtime changes, sha256+size match -> NOT modified)
            (ws / "sub" / "same_bytes.txt").write_bytes(b"keep-exact-bytes\r\n")
            # - modify src/calc.py
            (ws / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            # - delete legacy.txt
            (ws / "legacy.txt").unlink()
            # - add src/helper.py
            (ws / "src" / "helper.py").write_text("HELPER = True\n", encoding="utf-8")
            # - touch ignored directories
            (ws / "node_modules" / "pkg" / "index.js").write_text("module.exports = 2;\n", encoding="utf-8")
            (ws / "custom_cache" / "new.dat").write_text("ignored\n", encoding="utf-8")

            audit = compute_audit_diff(ws, "T-1128-01", round_num=1)
            self.assertTrue(audit["ok"])
            self.assertEqual(audit["tag"], "T-1128-01")
            self.assertEqual(audit["round"], 1)
            self.assertEqual(audit["added_files"], ["src/helper.py"])
            self.assertEqual(audit["modified_files"], ["src/calc.py"])
            self.assertEqual(audit["deleted_files"], ["legacy.txt"])
            self.assertEqual(audit["changed_files"], ["legacy.txt", "src/calc.py", "src/helper.py"])
            self.assertNotIn("dirty_uncommitted.py", audit["changed_files"])
            self.assertNotIn("sub/same_bytes.txt", audit["changed_files"])
            self.assertEqual(audit["stats"], {"added": 1, "modified": 1, "deleted": 1})
            self.assertIn("--- a/src/calc.py", audit["diff_text"])
            self.assertIn("+++ b/src/calc.py", audit["diff_text"])
            self.assertIn("-    return a - b", audit["diff_text"])
            self.assertIn("+    return a + b", audit["diff_text"])
            self.assertIn("+HELPER = True", audit["diff_text"])

    def test_lockfile_minified_binary_folding_and_detail_files_expansion(self) -> None:
        """2) Lockfiles, minified globs, and binary files fold to 1-line summaries; detail_files expands full diff."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "package-lock.json").write_text('{"name":"demo","lockfileVersion":3,"a":1}\n', encoding="utf-8")
            (ws / "app.min.js").write_text("function a(){return 1;}\n", encoding="utf-8")
            (ws / "assets").mkdir()
            (ws / "assets" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-old")
            long_orig = "".join(f"line_{i:03d} = {i}\n" for i in range(200))
            (ws / "big_module.py").write_text(long_orig, encoding="utf-8")

            cap = capture_baseline(ws, "T-FOLD", round_num=2)
            # Only big_module.py is a non-binary, non-folded text file
            self.assertEqual(cap["file_count"], 4)
            self.assertEqual(cap["backed_up_count"], 1)

            # Modify all 4 + add yarn.lock and new binary
            (ws / "package-lock.json").write_text(
                '{"name":"demo","lockfileVersion":3,"a":2,"extra":"' + ("x" * 500) + '"}\n',
                encoding="utf-8",
            )
            (ws / "app.min.js").write_text("function a(){return 2;}" + ("var z=0;" * 80) + "\n", encoding="utf-8")
            (ws / "assets" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-new-bytes-12345")
            (ws / "yarn.lock").write_text("# yarn lockfile v1\npkg@1.0.0:\n  version \"1.0.0\"\n", encoding="utf-8")
            long_new = "".join(f"line_{i:03d} = {i * 10}\n" for i in range(200))
            (ws / "big_module.py").write_text(long_new, encoding="utf-8")

            res = compute_audit_diff(ws, "T-FOLD", round_num=2, max_lines_per_file=40)
            self.assertTrue(res["ok"])
            self.assertEqual(
                res["changed_files"],
                ["app.min.js", "assets/icon.png", "big_module.py", "package-lock.json", "yarn.lock"],
            )
            self.assertTrue(res["truncated"])
            # Folded single-line summaries present; raw lockfile spam & binary bytes absent
            self.assertIn("[folded lock/minified modified] package-lock.json", res["diff_text"])
            self.assertIn("[folded lock/minified modified] app.min.js", res["diff_text"])
            self.assertIn("[folded lock/minified added] yarn.lock", res["diff_text"])
            self.assertIn("[binary modified] assets/icon.png", res["diff_text"])
            self.assertNotIn("lockfileVersion", res["diff_text"])
            self.assertNotIn("IHDR-new", res["diff_text"])
            self.assertNotIn("+line_199 = 1990", res["diff_text"])

            # Now explicitly request full expansion via detail_files
            expanded = compute_audit_diff(
                ws,
                "T-FOLD",
                round_num=2,
                max_lines_per_file=40,
                detail_files=["big_module.py", "yarn.lock"],
            )
            self.assertIn("+line_001 = 10", expanded["diff_text"])
            self.assertIn("+line_199 = 1990", expanded["diff_text"])
            self.assertIn("+# yarn lockfile v1", expanded["diff_text"])

            # Also verify max_inline_chars hard cap when not using detail_files
            budget_res = compute_audit_diff(ws, "T-FOLD", round_num=2, max_inline_chars=350)
            self.assertTrue(budget_res["truncated"])
            self.assertLessEqual(len(budget_res["diff_text"]), 350)

    def test_scope_files_out_of_scope_detection(self) -> None:
        """3) scope_files supports exact POSIX path, directory prefix, fnmatch globs, and None/[] unlimited."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src" / "core").mkdir(parents=True)
            (ws / "tests").mkdir()
            (ws / "docs").mkdir()
            (ws / "src" / "allowed.py").write_text("a = 1\n", encoding="utf-8")
            (ws / "src" / "forbidden.py").write_text("b = 1\n", encoding="utf-8")
            (ws / "src" / "core" / "engine.py").write_text("e = 1\n", encoding="utf-8")

            capture_baseline(ws, "T-SCOPE", round_num=1)

            (ws / "src" / "allowed.py").write_text("a = 2\n", encoding="utf-8")
            (ws / "src" / "forbidden.py").write_text("b = 2\n", encoding="utf-8")
            (ws / "src" / "core" / "engine.py").write_text("e = 2\n", encoding="utf-8")
            (ws / "tests" / "test_unit.py").write_text("assert True\n", encoding="utf-8")
            (ws / "docs" / "README.md").write_text("# Doc\n", encoding="utf-8")

            scoped = compute_audit_diff(
                ws,
                "T-SCOPE",
                round_num=1,
                scope_files=["src/allowed.py", "src/core/", "tests/*.py"],
            )
            self.assertEqual(scoped["out_of_scope_files"], ["docs/README.md", "src/forbidden.py"])

            unscoped_none = compute_audit_diff(ws, "T-SCOPE", round_num=1, scope_files=None)
            self.assertEqual(unscoped_none["out_of_scope_files"], [])

            unscoped_empty = compute_audit_diff(ws, "T-SCOPE", round_num=1, scope_files=[])
            self.assertEqual(unscoped_empty["out_of_scope_files"], [])

    def test_rollback_byte_exact_crlf_and_added_cleanup(self) -> None:
        """4) rollback_to_baseline preserves CRLF/LF bytes, deletes added files + empty dirs, skips unbacked."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            crlf_bytes = b"Write-Host 'hello'\r\n$x = 1\r\n"
            lf_bytes = b"#!/usr/bin/env bash\necho ok\n"
            dirty_bytes = b"pre-existing dirty file\r\ndo not touch\n"
            oversized_orig = b"A" * 2048

            (ws / "scripts").mkdir()
            (ws / "scripts" / "run.ps1").write_bytes(crlf_bytes)
            (ws / "scripts" / "run.sh").write_bytes(lf_bytes)
            (ws / "dirty_untouched.txt").write_bytes(dirty_bytes)
            (ws / "oversized.log").write_bytes(oversized_orig)

            cap = capture_baseline(ws, "T-ROLL", round_num=1, max_backup_bytes=1024)
            self.assertEqual(cap["file_count"], 4)
            self.assertEqual(cap["backed_up_count"], 3)  # oversized.log excluded from backup

            dirty_mtime_before = (ws / "dirty_untouched.txt").stat().st_mtime_ns

            # Corrupt CRLF -> LF, delete run.sh, modify oversized.log, add nested files
            (ws / "scripts" / "run.ps1").write_bytes(b"Write-Host 'broken'\n")
            (ws / "scripts" / "run.sh").unlink()
            (ws / "oversized.log").write_bytes(b"B" * 2048)
            (ws / "new_pkg" / "deep" / "inner").mkdir(parents=True)
            (ws / "new_pkg" / "deep" / "inner" / "temp.py").write_text("TEMP = 1\n", encoding="utf-8")

            rb = rollback_to_baseline(ws, "T-ROLL", round_num=1)
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["restored_files"], ["scripts/run.ps1", "scripts/run.sh"])
            self.assertEqual(rb["removed_added_files"], ["new_pkg/deep/inner/temp.py"])
            self.assertEqual(rb["skipped_unbacked_files"], ["oversized.log"])

            # Verify exact byte restoration (including CRLF vs LF)
            self.assertEqual((ws / "scripts" / "run.ps1").read_bytes(), crlf_bytes)
            self.assertEqual((ws / "scripts" / "run.sh").read_bytes(), lf_bytes)
            # Verify empty parent dirs cleaned up, but workspace root remains intact
            self.assertFalse((ws / "new_pkg").exists())
            self.assertTrue(ws.is_dir())
            # Verify pre-existing dirty file was never touched
            self.assertEqual((ws / "dirty_untouched.txt").read_bytes(), dirty_bytes)
            self.assertEqual((ws / "dirty_untouched.txt").stat().st_mtime_ns, dirty_mtime_before)


class TestReadonlyToolset(unittest.TestCase):
    """5) Covers list_dir, find_files, grep_search, read_file, path traversal guard, and sensitive file shield."""

    def test_four_tools_and_security_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as outer_tmp:
            outer = Path(outer_tmp)
            outside_secret = outer / "outside_secret.txt"
            outside_secret.write_text("TOP_SECRET_OUTSIDE_WORKSPACE\n", encoding="utf-8")

            ws = outer / "workspace"
            ws.mkdir()
            (ws / "src").mkdir()
            (ws / "src" / "main.py").write_text(
                "def greet(name: str) -> str:\n    return f'Hello, {name}!'\n",
                encoding="utf-8",
            )
            (ws / "src" / "chinese_gbk.txt").write_bytes("中文编码测试行\n第二行内容\n".encode("gbk"))
            (ws / "assets.bin").write_bytes(b"\x00\x01\x02SECRET_IN_BIN")

            # Sensitive files & snapshot backup store inside workspace
            (ws / "config.json").write_text('{"auth": {"token": "pcmcp_SUPER_SECRET_TOKEN"}}\n', encoding="utf-8")
            (ws / ".oauth_state.json").write_text('{"refresh_token": "oauth_SECRET_999"}\n', encoding="utf-8")
            capture_baseline(ws, "T-SEC", round_num=1)

            toolset = ReadonlyToolset(ws, max_output_chars=32_000)

            # Schema & registration checks
            defs = toolset.tool_definitions()
            self.assertEqual([d["name"] for d in defs], ["list_dir", "find_files", "grep_search", "read_file"])
            for tname in ("list_dir", "find_files", "grep_search", "read_file"):
                self.assertTrue(toolset.has_tool(tname))
            self.assertFalse(toolset.has_tool("write_file"))

            # 1) list_dir
            ls_res = toolset.call_tool("list_dir", {"path": ".", "recursive": True})
            self.assertFalse(ls_res["isError"])
            ls_text = ls_res["content"][0]["text"]
            self.assertIn("src/main.py", ls_text)
            self.assertNotIn("config.json", ls_text)
            self.assertNotIn(".oauth_state.json", ls_text)
            self.assertNotIn(".harness", ls_text)

            # 2) find_files
            ff_res = toolset.call_tool("find_files", {"pattern": "*.py"})
            self.assertFalse(ff_res["isError"])
            self.assertIn("src/main.py", ff_res["content"][0]["text"])

            # Even with include_ignored=True, protected token files and .harness/snapshots stay hidden
            ff_ign = toolset.call_tool("find_files", {"include_ignored": True})
            self.assertFalse(ff_ign["isError"])
            ff_ign_text = ff_ign["content"][0]["text"]
            self.assertNotIn("config.json", ff_ign_text)
            self.assertNotIn(".oauth_state.json", ff_ign_text)
            self.assertNotIn(".harness/snapshots", ff_ign_text)

            # 3) grep_search
            grep_res = toolset.call_tool(
                "grep_search",
                {"query": "greet\\(", "is_regex": True, "context_lines": 1},
            )
            self.assertFalse(grep_res["isError"])
            self.assertIn("src/main.py:1:", grep_res["content"][0]["text"])

            # Grep must never leak tokens from config.json / .oauth_state.json / .harness/snapshots
            grep_tok = toolset.call_tool(
                "grep_search",
                {"query": "SECRET", "include_ignored": True},
            )
            self.assertFalse(grep_tok["isError"])
            self.assertIn("(no matches)", grep_tok["content"][0]["text"])
            self.assertNotIn("pcmcp_SUPER_SECRET_TOKEN", grep_tok["content"][0]["text"])
            self.assertNotIn("oauth_SECRET_999", grep_tok["content"][0]["text"])

            # 4) read_file (UTF-8 + GBK + line range + line numbers)
            rf_res = toolset.call_tool(
                "read_file",
                {"path": "src/main.py", "start_line": 2, "end_line": 2, "with_line_numbers": True},
            )
            self.assertFalse(rf_res["isError"])
            self.assertIn("2:     return f'Hello, {name}!'", rf_res["content"][0]["text"])

            gbk_res = toolset.call_tool("read_file", {"path": "src/chinese_gbk.txt"})
            self.assertFalse(gbk_res["isError"])
            self.assertIn("中文编码测试行", gbk_res["content"][0]["text"])

            # Binary file read rejected cleanly
            bin_res = toolset.call_tool("read_file", {"path": "assets.bin"})
            self.assertTrue(bin_res["isError"])

            # Path traversal outside workspace blocked across all 4 tools
            for bad_path in ("../outside_secret.txt", "src/../../outside_secret.txt", str(outside_secret)):
                for tool_name, extra in (
                    ("read_file", {}),
                    ("list_dir", {}),
                    ("find_files", {}),
                    ("grep_search", {"query": "TOP_SECRET"}),
                ):
                    payload = {"path": bad_path, **extra}
                    denied = toolset.call_tool(tool_name, payload)
                    self.assertTrue(denied["isError"], f"{tool_name} failed to block {bad_path}")
                    self.assertNotIn("TOP_SECRET_OUTSIDE_WORKSPACE", denied["content"][0]["text"])

            # Direct reads of sensitive internal paths blocked
            for protected_rel in (
                "config.json",
                ".oauth_state.json",
                ".harness/snapshots",
                ".harness/snapshots/T-SEC_r1/manifest.json",
            ):
                denied = toolset.call_tool("read_file", {"path": protected_rel})
                self.assertTrue(denied["isError"], f"Expected block for {protected_rel}")

    def test_read_file_truncation_and_segmented_guidance_and_set_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            ws1 = Path(tmp1)
            ws2 = Path(tmp2)
            big_text = "\n".join(f"row {i:04d}: " + ("x" * 40) for i in range(1, 201))
            (ws1 / "large.txt").write_text(big_text, encoding="utf-8")
            (ws2 / "switched.txt").write_text("workspace-two-ok\n", encoding="utf-8")

            small_cap_tools = ReadonlyToolset(ws1, max_output_chars=550)
            res = small_cap_tools.call_tool("read_file", {"path": "large.txt"})
            self.assertFalse(res["isError"])
            txt = res["content"][0]["text"]
            self.assertLessEqual(len(txt), 550)
            self.assertIn("start_line=", txt)
            self.assertIn("end_line=", txt)

            small_cap_tools.set_workspace(ws2)
            res_old = small_cap_tools.call_tool("read_file", {"path": "large.txt"})
            self.assertTrue(res_old["isError"])
            res_new = small_cap_tools.call_tool("read_file", {"path": "switched.txt"})
            self.assertFalse(res_new["isError"])
            self.assertIn("workspace-two-ok", res_new["content"][0]["text"])


class TestConcurrentScopeIsolation(unittest.TestCase):
    """Covers v2.0 check_scope_conflicts, compute_audit_diff(sibling_scopes=...), and selective rollback."""

    def test_check_scope_conflicts_disjoint_and_overlapping_cases(self) -> None:
        # Disjoint files, directories, and globs
        self.assertEqual(check_scope_conflicts(["src/a.py"], ["src/b.py"]), [])
        self.assertEqual(check_scope_conflicts(["src"], ["src_other/a.py"]), [])
        self.assertEqual(check_scope_conflicts(["frontend/*.ts"], ["backend/*.py"]), [])
        self.assertEqual(check_scope_conflicts(["frontend/*.py"], ["backend/*.py"]), [])
        self.assertEqual(check_scope_conflicts(["tests/test_a_*.py"], ["tests/test_b_*.py"]), [])
        self.assertEqual(check_scope_conflicts(["*.py"], ["*.ts"]), [])

        # Exact matches & path normalization (backslashes, leading ./ or /, trailing /)
        self.assertTrue(check_scope_conflicts(["src/a.py"], ["src/a.py"]))
        self.assertTrue(check_scope_conflicts([r".\src\a.py"], ["/src/a.py"]))
        self.assertTrue(check_scope_conflicts(["src/"], ["src"]))

        if os.name == "nt":
            self.assertTrue(check_scope_conflicts(["Src/Mod_A.py"], ["src/mod_a.py"]))

        # Directory prefix containment & **
        self.assertTrue(check_scope_conflicts(["src"], ["src/sub/a.py"]))
        self.assertTrue(check_scope_conflicts(["src/"], ["src/a.py"]))
        self.assertTrue(check_scope_conflicts(["src/**"], ["src/sub/a.py"]))
        self.assertTrue(check_scope_conflicts(["src"], ["src/**"]))

        # Non-glob vs glob and dir prefix vs glob
        self.assertTrue(check_scope_conflicts(["tests/test_foo.py"], ["tests/test_*.py"]))
        self.assertTrue(check_scope_conflicts(["server.py"], ["*.py"]))
        self.assertTrue(check_scope_conflicts(["src/server.py"], ["*.py"]))
        self.assertTrue(check_scope_conflicts(["tests"], ["tests/*.py"]))

        # Glob vs glob intersection (common witness path vs disjoint patterns)
        self.assertTrue(check_scope_conflicts(["tests/test_*.py"], ["tests/*_api.py"]))
        self.assertTrue(check_scope_conflicts(["tests/test_*.py"], ["tests/*_auth.py"]))
        self.assertTrue(check_scope_conflicts(["src/**/foo.py"], ["src/foo.py"]))
        self.assertTrue(check_scope_conflicts(["**/foo.py"], ["foo.py"]))

        # Empty / None / unrestricted wildcards always conflict
        self.assertTrue(check_scope_conflicts(None, ["src/a.py"]))
        self.assertTrue(check_scope_conflicts(["src/a.py"], []))
        self.assertTrue(check_scope_conflicts(None, None))
        self.assertTrue(check_scope_conflicts(["   "], ["src/a.py"]))
        for wild in ("*", "**", "**/*", ".", "/", "./"):
            self.assertTrue(
                check_scope_conflicts([wild], ["src/a.py"]),
                f"Expected unrestricted wildcard {wild!r} to conflict",
            )
            self.assertTrue(
                check_scope_conflicts(["src/a.py"], [wild]),
                f"Expected unrestricted wildcard {wild!r} to conflict",
            )

    def test_concurrent_audit_diff_sibling_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "mod_a.py").write_text("A = 1\n", encoding="utf-8")
            (ws / "mod_b.py").write_text("B = 1\n", encoding="utf-8")
            (ws / "clean.py").write_text("C = 1\n", encoding="utf-8")

            capture_baseline(ws, "T-01", round_num=1)
            capture_baseline(ws, "T-02", round_num=1)

            # Default run without sibling_scopes includes sibling_scoped_files == []
            no_sib = compute_audit_diff(ws, "T-01", round_num=1)
            self.assertEqual(no_sib["sibling_scoped_files"], [])
            err_res = compute_audit_diff(ws, "T-MISSING", round_num=1)
            self.assertFalse(err_res["ok"])
            self.assertEqual(err_res["sibling_scoped_files"], [])

            # Concurrent edits by T-01 and T-02
            (ws / "mod_a.py").write_text("A = 2\n", encoding="utf-8")
            (ws / "mod_b.py").write_text("B = 2\n", encoding="utf-8")

            audit_t01 = compute_audit_diff(
                ws,
                "T-01",
                round_num=1,
                scope_files=["mod_a.py"],
                sibling_scopes=["mod_b.py"],
            )
            self.assertTrue(audit_t01["ok"])
            self.assertEqual(audit_t01["modified_files"], ["mod_a.py"])
            self.assertEqual(audit_t01["added_files"], [])
            self.assertEqual(audit_t01["deleted_files"], [])
            self.assertEqual(audit_t01["changed_files"], ["mod_a.py"])
            self.assertEqual(audit_t01["out_of_scope_files"], [])
            self.assertEqual(audit_t01["sibling_scoped_files"], ["mod_b.py"])
            self.assertEqual(audit_t01["stats"], {"added": 0, "modified": 1, "deleted": 0})
            self.assertIn("mod_a.py", audit_t01["diff_text"])
            self.assertNotIn("mod_b.py", audit_t01["diff_text"])

            # Now introduce a rogue out-of-scope edit
            (ws / "rogue.txt").write_text("rogue edit\n", encoding="utf-8")
            audit_rogue = compute_audit_diff(
                ws,
                "T-01",
                round_num=1,
                scope_files=["mod_a.py"],
                sibling_scopes=["mod_b.py"],
            )
            self.assertEqual(audit_rogue["added_files"], ["rogue.txt"])
            self.assertEqual(audit_rogue["modified_files"], ["mod_a.py"])
            self.assertEqual(audit_rogue["changed_files"], ["mod_a.py", "rogue.txt"])
            self.assertEqual(audit_rogue["out_of_scope_files"], ["rogue.txt"])
            self.assertEqual(audit_rogue["sibling_scoped_files"], ["mod_b.py"])
            self.assertEqual(audit_rogue["stats"], {"added": 1, "modified": 1, "deleted": 0})
            self.assertIn("rogue.txt", audit_rogue["diff_text"])
            self.assertNotIn("mod_b.py", audit_rogue["diff_text"])

            # When ONLY sibling file changed relative to scope, changed_files becomes []
            (ws / "mod_a.py").write_text("A = 1\n", encoding="utf-8")
            (ws / "rogue.txt").unlink()
            audit_only_sib = compute_audit_diff(
                ws,
                "T-01",
                round_num=1,
                scope_files=["mod_a.py"],
                sibling_scopes=["mod_b.py"],
            )
            self.assertTrue(audit_only_sib["ok"])
            self.assertEqual(audit_only_sib["changed_files"], [])
            self.assertEqual(audit_only_sib["out_of_scope_files"], [])
            self.assertEqual(audit_only_sib["sibling_scoped_files"], ["mod_b.py"])
            self.assertEqual(audit_only_sib["diff_text"], "")
            self.assertEqual(audit_only_sib["stats"], {"added": 0, "modified": 0, "deleted": 0})

    def test_concurrent_rollback_exclude_scopes_and_only_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "mod_a.py").write_text("A = 1\n", encoding="utf-8")
            (ws / "mod_b.py").write_text("B = 1\n", encoding="utf-8")
            (ws / "deleted_b.py").write_text("DEL_B = 1\n", encoding="utf-8")

            capture_baseline(ws, "T-01", round_num=1)

            # T-01 edits mod_a.py and creates rogue.txt
            (ws / "mod_a.py").write_text("A = 999\n", encoding="utf-8")
            (ws / "rogue.txt").write_text("rogue\n", encoding="utf-8")
            # T-02 edits mod_b.py, adds sib/added_b.py, deletes deleted_b.py
            (ws / "mod_b.py").write_text("B = 2\n", encoding="utf-8")
            (ws / "sib").mkdir()
            (ws / "sib" / "added_b.py").write_text("NEW_B = 1\n", encoding="utf-8")
            (ws / "deleted_b.py").unlink()

            rb = rollback_to_baseline(
                ws,
                "T-01",
                round_num=1,
                exclude_scopes=["mod_b.py", "sib/", "deleted_b.py"],
            )
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["restored_files"], ["mod_a.py"])
            self.assertEqual(rb["removed_added_files"], ["rogue.txt"])
            self.assertEqual(
                rb["skipped_sibling_files"],
                ["deleted_b.py", "mod_b.py", "sib/added_b.py"],
            )

            # Verify T-01's edits reverted & rogue deleted, while T-02's files untouched
            self.assertEqual((ws / "mod_a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertFalse((ws / "rogue.txt").exists())
            self.assertEqual((ws / "mod_b.py").read_text(encoding="utf-8"), "B = 2\n")
            self.assertEqual((ws / "sib" / "added_b.py").read_text(encoding="utf-8"), "NEW_B = 1\n")
            self.assertFalse((ws / "deleted_b.py").exists())

            # Verify only_files restricts rollback and exclude_scopes still wins on overlap
            (ws / "mod_a.py").write_text("A = 888\n", encoding="utf-8")
            (ws / "rogue2.txt").write_text("keep\n", encoding="utf-8")
            rb_only = rollback_to_baseline(
                ws,
                "T-01",
                round_num=1,
                only_files=["mod_a.py", "mod_b.py"],
                exclude_scopes=["mod_b.py"],
            )
            self.assertTrue(rb_only["ok"])
            self.assertEqual(rb_only["restored_files"], ["mod_a.py"])
            self.assertEqual(rb_only["removed_added_files"], [])
            self.assertEqual(rb_only["skipped_sibling_files"], ["mod_b.py"])
            self.assertEqual((ws / "mod_a.py").read_text(encoding="utf-8"), "A = 1\n")
            self.assertTrue((ws / "rogue2.txt").exists())
            self.assertEqual((ws / "mod_b.py").read_text(encoding="utf-8"), "B = 2\n")

    def test_runtime_cache_default_ignored_and_audit_extra_ignore_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "app.py").write_text("X = 1\n", encoding="utf-8")
            cache_dir = ws / "agy-billion-context" / "runtime" / "cache" / "billion-context"
            cache_dir.mkdir(parents=True)
            (cache_dir / ".advisory-check").write_text("t0\n", encoding="utf-8")
            (ws / "custom_cache").mkdir()
            (ws / "custom_cache" / "old.dat").write_text("v1\n", encoding="utf-8")

            capture_baseline(ws, "T-IGN", round_num=1)

            # Mutate runtime/cache, add post-snapshot custom_cache noise, and edit in-scope file
            (cache_dir / ".advisory-check").write_text("t1\n", encoding="utf-8")
            (cache_dir / ".release-notes-check").write_text("r1\n", encoding="utf-8")
            (ws / "custom_cache" / "old.dat").write_text("v2\n", encoding="utf-8")
            (ws / "custom_cache" / "new.dat").write_text("v3\n", encoding="utf-8")
            (ws / "src" / "app.py").write_text("X = 2\n", encoding="utf-8")

            # Without extra_ignore_dirs: runtime/cache is already ignored by default, custom_cache is reported
            audit_default = compute_audit_diff(ws, "T-IGN", round_num=1, scope_files=["src/app.py"])
            self.assertTrue(audit_default["ok"])
            self.assertEqual(audit_default["changed_files"], ["custom_cache/new.dat", "custom_cache/old.dat", "src/app.py"])
            self.assertEqual(audit_default["out_of_scope_files"], ["custom_cache/new.dat", "custom_cache/old.dat"])

            # With extra_ignore_dirs=["custom_cache"]: post-snapshot custom_cache noise is filtered out cleanly
            audit_filtered = compute_audit_diff(
                ws,
                "T-IGN",
                round_num=1,
                scope_files=["src/app.py"],
                extra_ignore_dirs=["custom_cache"],
            )
            self.assertTrue(audit_filtered["ok"])
            self.assertEqual(audit_filtered["changed_files"], ["src/app.py"])
            self.assertEqual(audit_filtered["deleted_files"], [])
            self.assertEqual(audit_filtered["out_of_scope_files"], [])

            # Rollback with extra_ignore_dirs also preserves ignored directories
            rb = rollback_to_baseline(ws, "T-IGN", round_num=1, extra_ignore_dirs=["custom_cache"])
            self.assertTrue(rb["ok"])
            self.assertEqual(rb["restored_files"], ["src/app.py"])
            self.assertEqual(rb["removed_added_files"], [])
            self.assertEqual((ws / "custom_cache" / "new.dat").read_text(encoding="utf-8"), "v3\n")
            self.assertEqual((cache_dir / ".release-notes-check").read_text(encoding="utf-8"), "r1\n")


if __name__ == "__main__":
    unittest.main()

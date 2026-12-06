"""Offline MCP stdio JSON-RPC, FCPXML, single/dual-pane AX layout, and open-source hygiene tests."""

from __future__ import annotations

import ast
import json
import os
import pathlib
import py_compile
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from unittest.mock import Mock, patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from jianying_mcp.bridge import JianyingBridge, compute_layout_anchors  # noqa: E402
from jianying_mcp.config import get_config  # noqa: E402
from jianying_mcp.idle_guard import IdleYieldGuard, UserTouchYield, UserTouchYieldAfterCommit, run_with_idle_resume  # noqa: E402
from jianying_mcp.protocol import McpStdioServer  # noqa: E402
from jianying_mcp.report import ReportSessionLedger, anonymize_value, generate_dual_report  # noqa: E402
from jianying_mcp.server import create_server  # noqa: E402


EXPECTED_TOOLS_V03 = {
    "jianying_shortcut",
    "jianying_cut_clip",
    "jianying_compile_plan",
    "jianying_run_compiled_plan",
    "jianying_health_check",
    "jianying_get_timeline_status",
    "jianying_open_draft",
    "jianying_return_home",
    "jianying_build_fcpxml",
    "jianying_import_fcpxml",
    "jianying_import_media",
    "jianying_import_srt",
    "jianying_edit_subtitle",
    "jianying_style_subtitles",
    "jianying_seek",
    "jianying_select_clip",
    "jianying_timeline_command",
    "jianying_set_transform",
    "jianying_read_transform",
    "jianying_set_visual_properties",
    "jianying_reverse_clip",
    "jianying_compound_clip",
    "jianying_copy_paste_attributes",
    "jianying_set_color_adjust",
    "jianying_set_speed",
    "jianying_set_clip_animation",
    "jianying_set_audio_inspector",
    "jianying_apply_panel_card",
    "jianying_export",
    "jianying_restore_export_defaults",
    "jianying_search_catalog",
    "jianying_keymap_status",
    "jianying_keymap_install",
    "jianying_keymap_rollback",
    "jianying_start_report_session",
    "jianying_record_media_selection",
    "jianying_get_session_trace",
    "jianying_generate_report",
}

EXPECTED_RESOURCES = {
    "jianying://catalog/effects",
    "jianying://catalog/transitions",
    "jianying://keymap/shortcuts",
    "jianying://report/schema",
}

BINARY_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".wav", ".mp3", ".aac"}

_GENERIC_PATH_LEAK_RE = re.compile(
    r"(?:/Users/(?!\.\.\.)[A-Za-z0-9._-]+|/home/(?!\.\.\.)[A-Za-z0-9._-]+|/Volumes/[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


def _fold_ast_constant_strings(py_text: str) -> list[str]:
    """Extract constant and binary '+' folded string literals from Python AST."""
    tree = ast.parse(py_text)

    def _eval_str(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = _eval_str(node.left)
            right = _eval_str(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    out: list[str] = []
    for node in ast.walk(tree):
        val = _eval_str(node)
        if val is not None:
            out.append(val)
    return out


def _build_banned_cmd_patterns() -> dict[str, re.Pattern[str]]:
    raw_terms = [
        ("banned_capture_1", "screen" + "shot"),
        ("banned_capture_2", "screen" + "capture"),
        ("banned_delete_cmd", "rm -" + "rf"),
    ]
    return {label: re.compile(re.escape(term), re.IGNORECASE) for label, term in raw_terms}


def _send_ndjson(proc: subprocess.Popen[bytes], obj: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _read_protocol_bytes(proc: subprocess.Popen[bytes], *, deadline: float, length: int | None = None) -> bytes:
    """Read one line or an exact body without unbounded buffered pipe reads."""
    assert proc.stdout is not None
    pending = getattr(proc, "_protocol_pending", None)
    if pending is None:
        pending = bytearray()
        proc._protocol_pending = pending
    while True:
        count = pending.find(b"\n") + 1 if length is None else length
        if (length is None and count > 0) or (length is not None and len(pending) >= count):
            result = bytes(pending[:count])
            del pending[:count]
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([proc.stdout.fileno()], [], [], remaining)[0]:
            raise AssertionError("Timed out reading MCP protocol response")
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            raise AssertionError("Unexpected EOF reading MCP protocol response")
        pending.extend(chunk)


def _read_ndjson(proc: subprocess.Popen[bytes], timeout_sec: float = 10.0) -> dict:
    line = _read_protocol_bytes(proc, deadline=time.monotonic() + timeout_sec)
    return json.loads(line.decode("utf-8"))


def _send_content_length(proc: subprocess.Popen[bytes], obj: dict) -> None:
    assert proc.stdin is not None
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    proc.stdin.write(header + body)
    proc.stdin.flush()


def _read_content_length(proc: subprocess.Popen[bytes], timeout_sec: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout_sec
    length = None
    while True:
        hdr = _read_protocol_bytes(proc, deadline=deadline)
        if hdr in (b"\r\n", b"\n"):
            break
        if hdr.lower().startswith(b"content-length:"):
            length = int(hdr.split(b":", 1)[1].strip())
    if length is None or length < 0:
        raise AssertionError("Invalid Content-Length response header")
    body = _read_protocol_bytes(proc, deadline=deadline, length=length)
    return json.loads(body.decode("utf-8"))


class HygieneAndPackagingTests(unittest.TestCase):
    def test_zero_bytecode_banned_commands_and_generic_path_hygiene(self) -> None:
        banned_cmd_patterns = _build_banned_cmd_patterns()
        checked_all_files = 0
        checked_non_patch_files = 0
        violations: list[str] = []

        for path in sorted(REPO_ROOT.rglob("*")):
            rel = path.relative_to(REPO_ROOT)
            if ".git" in rel.parts or path.name == ".DS_Store":
                continue
            if "__pycache__" in rel.parts or path.suffix.lower() in (".pyc", ".pyo"):
                violations.append(f"{rel}:unexpected bytecode artifact in repository")
                continue
            if any(part in ("build", "dist") or part.endswith(".egg-info") for part in rel.parts):
                violations.append(f"{rel}:unexpected build artifact directory in repository")
                continue
            if not path.is_file():
                continue
            checked_all_files += 1
            if path.suffix.lower() in BINARY_EXTS:
                raw_bytes = path.read_bytes()
                ascii_runs = re.findall(rb"[\x20-\x7e]{5,}", raw_bytes)
                text = "\n".join(run.decode("ascii", errors="ignore") for run in ascii_runs)
                for m in _GENERIC_PATH_LEAK_RE.finditer(text):
                    violations.append(f"{rel}:binary matched generic path {m.group(0)}")
                continue
            text = path.read_text(encoding="utf-8")
            # Outside self-test synthetic strings and report anonymizer regex docs/code, reject host home/volume leaks
            if rel.parts[0] != "tests" and rel.name != "report.py":
                for m in _GENERIC_PATH_LEAK_RE.finditer(text):
                    line_no = text.count("\n", 0, m.start()) + 1
                    violations.append(f"{rel}:{line_no} matched generic host path {m.group(0)}")

            if path.suffix.lower() != ".patch":
                checked_non_patch_files += 1
                for label, pat in banned_cmd_patterns.items():
                    for m in pat.finditer(text):
                        line_no = text.count("\n", 0, m.start()) + 1
                        violations.append(f"{rel}:{line_no} matched {label}")
                if path.suffix.lower() == ".py" and rel.parts[0] != "tests":
                    for folded in _fold_ast_constant_strings(text):
                        if rel.name != "report.py" and _GENERIC_PATH_LEAK_RE.search(folded):
                            violations.append(f"{rel}:AST constant matched generic host path")
                        if rel.name != "bridge.py":
                            for label, pat in banned_cmd_patterns.items():
                                if pat.search(folded):
                                    violations.append(f"{rel}:AST constant matched {label}")

        self.assertGreaterEqual(checked_all_files, 24)
        self.assertGreaterEqual(checked_non_patch_files, 16)
        self.assertEqual(violations, [], f"Desensitization/hygiene violations: {violations}")

    def test_py_compile_all_python_files_isolated(self) -> None:
        py_files = [
            p
            for p in sorted(REPO_ROOT.rglob("*.py"))
            if "__pycache__" not in p.parts
        ]
        self.assertGreaterEqual(len(py_files), 12)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            for idx, p in enumerate(py_files):
                py_compile.compile(str(p), cfile=str(tmp / f"mod_{idx}.pyc"), doraise=True)

    def test_license_notice_gitignore_and_native_patches(self) -> None:
        self.assertFalse(
            (REPO_ROOT / "bin").exists(),
            "Open-source repo must remain 100% binary-free (bin/ should not exist)",
        )
        gitignore = REPO_ROOT / ".gitignore"
        self.assertTrue(gitignore.is_file())
        self.assertIn("bin/", gitignore.read_text(encoding="utf-8"))

        lic = REPO_ROOT / "LICENSE"
        notice = REPO_ROOT / "NOTICE"
        disclaimer = REPO_ROOT / "DISCLAIMER.md"
        contributing = REPO_ROOT / "CONTRIBUTING.md"
        apache_lic = REPO_ROOT / "native" / "LICENSE-APACHE-2.0"
        self.assertTrue(lic.is_file())
        self.assertIn("Mozilla Public License Version 2.0", lic.read_text(encoding="utf-8"))
        self.assertTrue(apache_lic.is_file())
        apache_txt = apache_lic.read_text(encoding="utf-8")
        self.assertIn("Apache License", apache_txt)
        self.assertIn("Version 2.0, January 2004", apache_txt)
        self.assertIn("Copyright [yyyy] [name of copyright owner]", apache_txt)
        # The upstream license stays an unpersonalized Apache template. Check all
        # declaration lines, so any concrete owner/year is rejected without naming
        # an individual. Native patches retain deletion-side upstream context.
        declarations = re.findall(
            r"(?im)^\s*(?:copyright\b(?!\s+(?:notice|license)\b)|©)[^\r\n]*$",
            apache_txt,
        )
        self.assertEqual(
            [line.strip() for line in declarations],
            ["Copyright [yyyy] [name of copyright owner]"],
        )
        self.assertTrue(notice.is_file())
        notice_txt = notice.read_text(encoding="utf-8")
        self.assertIn("Mozilla Public License", notice_txt)
        self.assertIn("Apache License, Version 2.0", notice_txt)
        self.assertIn("native/LICENSE-APACHE-2.0", notice_txt)
        self.assertIn("Experimental", notice_txt)
        self.assertIn("agent-desktop", notice_txt)
        self.assertIn("b0b7277", notice_txt)
        self.assertIn("native/build_native.py", notice_txt)

        self.assertTrue(disclaimer.is_file())
        disc_txt = disclaimer.read_text(encoding="utf-8")
        self.assertIn("NOT affiliated with", disc_txt)
        self.assertIn("Experimental Beta", disc_txt)
        self.assertTrue(contributing.is_file())
        contrib_txt = contributing.read_text(encoding="utf-8")
        self.assertIn("MPL-2.0", contrib_txt)
        self.assertIn("Apache-2.0", contrib_txt)
        self.assertIn("internal/private", contrib_txt)

        src_py_files = sorted((REPO_ROOT / "src" / "jianying_mcp").glob("*.py"))
        self.assertGreaterEqual(len(src_py_files), 11)
        for py_path in src_py_files:
            head_txt = py_path.read_text(encoding="utf-8")[:400]
            self.assertIn("Mozilla Public", head_txt, f"Missing MPL-2.0 Exhibit A header in {py_path.name}")
            self.assertIn("https://mozilla.org/MPL/2.0/", head_txt, f"Missing MPL URL in {py_path.name}")

        native_dir = REPO_ROOT / "native"
        build_script = native_dir / "build_native.py"
        self.assertTrue(build_script.is_file())
        expected_patches = [
            "agent-desktop-v1.3.1-lease-hook.patch",
            "agent-desktop-v1.3.1-stdio-bridge.patch",
            "agent-desktop-v1.3.1-guarded-cli.patch",
            "agent-desktop-v1.3.1-guarded-observe.patch",
            "agent-desktop-v1.3.1-guarded-press.patch",
            "agent-desktop-v1.3.1-guarded-page-scroll.patch",
            "agent-desktop-v1.3.1-guarded-discovery.patch",
            "agent-desktop-v1.3.1-guarded-profile.patch",
        ]
        for patch_name in expected_patches:
            self.assertTrue((native_dir / patch_name).is_file(), f"Missing patch: {patch_name}")

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        help_proc = subprocess.run(
            [sys.executable, "-B", str(build_script), "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--prepare-only", help_proc.stdout)

    def test_isolated_installed_package_resources_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pkg_site = pathlib.Path(tmpdir) / "site"
            shutil.copytree(SRC_DIR / "jianying_mcp", pkg_site / "jianying_mcp")
            script = (
                "import json; "
                "from jianying_mcp.config import get_config, health_check, load_ax_selectors; "
                "from jianying_mcp.catalog import load_catalog; "
                "from jianying_mcp.keymap import load_bundled_keymap; "
                "cfg = get_config(); "
                "h = health_check(cfg); "
                "assert h['ok'], h; "
                "assert not h['native_patches']['source_checkout_present']; "
                "assert len(load_catalog(cfg)) == 40; "
                "assert 'top_tabs' in load_ax_selectors(cfg); "
                "assert 'sequence' in load_bundled_keymap(cfg); "
                "print(json.dumps({'ok': True, 'data_dir': str(cfg.data_dir)}))"
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmpdir,
                "PYTHONPATH": str(pkg_site),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [sys.executable, "-B", "-c", script],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertIn(str(pkg_site), out["data_dir"])


class OpenSourceInfrastructureTests(unittest.TestCase):
    INFRASTRUCTURE_FILES = (
        ".github/workflows/ci.yml",
        ".github/ISSUE_TEMPLATE/config.yml",
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/ISSUE_TEMPLATE/feature_request.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        "CHANGELOG.md",
    )
    TEST_COMMAND = "PYTHONDONTWRITEBYTECODE=1 python3 -B -W error -m unittest discover -s tests"

    def read_repo_text(self, relative_path: str) -> str:
        path = REPO_ROOT / relative_path
        self.assertTrue(path.is_file(), relative_path)
        return path.read_bytes().decode("utf-8")

    def workflow_job(self, name: str) -> str:
        workflow = self.read_repo_text(".github/workflows/ci.yml")
        match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [\w-]+:|\Z)", workflow, re.M | re.S)
        self.assertIsNotNone(match, name)
        return match.group(1)

    def test_infrastructure_files_are_utf8_and_yaml_has_no_tabs(self) -> None:
        for relative_path in self.INFRASTRUCTURE_FILES:
            with self.subTest(path=relative_path):
                text = self.read_repo_text(relative_path)
                self.assertTrue(text.strip())
                self.assertFalse(text.startswith("\ufeff"))
                if relative_path.endswith(".yml"):
                    self.assertNotIn("\t", text)

    def test_ci_triggers_permissions_matrix_and_clean_checks(self) -> None:
        workflow = self.read_repo_text(".github/workflows/ci.yml")
        self.assertRegex(workflow, r"(?m)^on:\n  push:\n    branches: \[main\]\n  pull_request:\n    branches: \[main\]")
        self.assertRegex(workflow, r"(?m)^permissions: \{ contents: read \}$")
        self.assertIn("concurrency:\n  group: ${{ github.workflow }}-${{ github.ref }}\n  cancel-in-progress: true", workflow)
        self.assertNotIn("${{ github.event", workflow)
        linux = self.workflow_job("test-and-hygiene")
        self.assertIn("runs-on: ubuntu-latest", linux)
        self.assertIn('python-version: ["3.10", "3.11", "3.12", "3.13"]', linux)
        self.assertIn("python-version: ${{ matrix.python-version }}", linux)
        self.assertIn(self.TEST_COMMAND + " -v", linux)
        macos = self.workflow_job("macos-arm64-smoke")
        self.assertRegex(macos, r"(?m)^\s*runs-on:\s*macos-15\s*$")
        self.assertNotIn("macos-14", workflow)
        self.assertIn('python-version: "3.12"', macos)
        self.assertIn(self.TEST_COMMAND + " -q", macos)
        for job in (linux, macos, self.workflow_job("package-and-install")):
            with self.subTest(job=job.splitlines()[0]):
                self.assertIn('test -z "$(git status --short)"', job)
                self.assertIn("persist-credentials: false", job)

    def test_ci_archive_checks_and_installed_cli_are_isolated(self) -> None:
        package = self.workflow_job("package-and-install")
        for field in (
            "runs-on: ubuntu-latest", 'python-version: "3.12"',
            "python3 -m pip install build",
            "working-directory: ${{ runner.temp }}/source-check",
            'python3 -m build --outdir "${{ runner.temp }}/dist-check" .',
            "import zipfile", "import tarfile", 'dist.glob("*.whl")', 'dist.glob("*.tar.gz")',
            'assert len(wheels) == len(sdists) == 1',
            'assert "__pycache__" not in path.parts',
            'assert path.suffix not in {".pyc", ".pyo"}',
            'required = {"CHANGELOG.md", "LICENSE", "NOTICE", "native/LICENSE-APACHE-2.0"}',
            'assert required <= relative_names',
            'python3 -m venv "${{ runner.temp }}/venv-check"',
            '-m pip install --no-deps "${{ runner.temp }}/dist-check/"*.whl',
            "working-directory: ${{ runner.temp }}/venv-check", "unset PYTHONPATH",
            '/bin/jianying-mcp" --version', '/bin/jianying-mcp" --health',
            'assert health["ok"] is True', 'assert health["safety"]["zero_image_capture"] is True',
        ):
            with self.subTest(field=field):
                self.assertIn(field, package)
        scripts = re.findall(r"<<'PY'\n(.*?)^          PY$", package, re.M | re.S)
        self.assertEqual(len(scripts), 2)
        for script in scripts:
            source = "\n".join(line[10:] for line in script.splitlines())
            compile(source, "ci-inline-python", "exec")

    def test_bilingual_issue_forms_fields_and_choices(self) -> None:
        config = self.read_repo_text(".github/ISSUE_TEMPLATE/config.yml")
        self.assertEqual(config.strip(), "blank_issues_enabled: false")
        bug = self.read_repo_text(".github/ISSUE_TEMPLATE/bug_report.yml")
        feature = self.read_repo_text(".github/ISSUE_TEMPLATE/feature_request.yml")
        for form, expected_ids in (
            (bug, {"summary", "hardware", "macos_version", "jianying_version", "python_version",
                   "mcp_client", "timeline_layout", "health_output", "reproduction", "execution_receipt", "preflight"}),
            (feature, {"category", "use_case", "expected_behavior", "entitlement_gates"}),
        ):
            ids = re.findall(r"(?m)^    id: ([a-z_]+)$", form)
            self.assertEqual(set(ids), expected_ids)
            self.assertEqual(len(ids), len(set(ids)))
            for key in ("name:", "description:", "title:", "body:", "attributes:", "label:", "required: true"):
                self.assertIn(key, form)
            self.assertRegex(form, r"[\u4e00-\u9fff]")
        for choice in ("Claude Desktop", "Cursor", "Codex", "Antigravity", "Other",
                       "Single-pane (timeline_roots == 1)", "Dual-pane (timeline_roots == 2)", "Unknown"):
            self.assertIn("        - " + choice + "\n", bug)
        for field in ("Apple Silicon Mac (M1/M2/M3/M4)", "jianying-mcp --health",
                      "~/...", "remove personal paths", "macOS Accessibility permission",
                      "no private information", "DISCLAIMER.md"):
            self.assertIn(field, bug)
        self.assertEqual(bug.count("          required: true"), 3)
        for choice in ("New MCP Tool", "Zero-Credit Semantic Card", "Install & Setup UX",
                       "CapCut macOS Compatibility", "Documentation"):
            self.assertIn("        - " + choice + "\n", feature)
        for field in ("zero-vision", "VIP/credit", "allow_paid=False"):
            self.assertIn(field, feature)

    def test_pr_checklist_covers_tests_licensing_privacy_and_zero_vision(self) -> None:
        template = self.read_repo_text(".github/PULL_REQUEST_TEMPLATE.md")
        for field in ("Summary / 改动摘要", "Test results / 测试执行结果", self.TEST_COMMAND + " -v",
                      "src/jianying_mcp/*.py", "MPL-2.0 Exhibit A", "No compiled binaries",
                      "No private information, personal paths, drafts, or source media",
                      "No desktop pixel grabs or visual recognition calls", "no warnings"):
            self.assertIn(field, template)
        self.assertGreaterEqual(template.count("- [ ] "), 4)

    def test_changelog_release_facts_and_distribution_references(self) -> None:
        changelog = self.read_repo_text("CHANGELOG.md")
        for field in ("Keep a Changelog", "## [Unreleased]", "## [0.3.0b1] - 2026-12-04",
                      "GitHub Actions CI", "Issue Forms", "PR checklist", "READMEs", "MANIFEST.in",
                      "standard-library", "38 MCP tools", "4 resources", "123", "Custom1",
                      "20 compiled", "40 zero-credit", "FCPXML 1.11", "UTF-8 SRT",
                      "Dual execution reports", "IdleYieldGuard", "MPL-2.0 AND Apache-2.0", "demo-preview.webp"):
            with self.subTest(field=field):
                self.assertIn(field, changelog)
        test_count = unittest.defaultTestLoader.discover(str(REPO_ROOT / "tests")).countTestCases()
        for name, label, count_pattern in (
            ("README.md", "Changelog", r"(\d+)\s+offline unit tests"),
            ("README.zh-CN.md", "更新日志", r"(\d+)\s+项离线单元测试"),
        ):
            with self.subTest(readme=name):
                text = self.read_repo_text(name)
                self.assertIn(f"[{label}](CHANGELOG.md)", text.splitlines()[6])
                counts = re.findall(count_pattern, text)
                self.assertEqual(len(counts), 1)
                self.assertEqual(int(counts[0]), test_count)
        manifest = self.read_repo_text("MANIFEST.in").splitlines()[0].split()
        self.assertEqual(manifest[0], "include")
        self.assertIn("CHANGELOG.md", manifest[1:])


class LayoutAdaptationTests(unittest.TestCase):
    def test_single_pane_and_dual_pane_adaptation(self) -> None:
        bridge = JianyingBridge(cfg=get_config())

        # Single-pane layout on a shifted 1440x900 window
        single_bounds = {"x": 100.0, "y": 50.0, "width": 1440.0, "height": 900.0}
        single_snap = {
            "tree": {
                "name": "root",
                "children": [
                    {"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1450.0, "y": 58.0, "width": 60.0, "height": 24.0}},
                    {"name": "MainTimeLineRoot", "bounds": {"x": 110.0, "y": 590.0, "width": 1420.0, "height": 340.0}},
                    {"name": "TimeLineRulerAdsorb", "bounds": {"x": 420.0, "y": 600.0, "width": 14.0, "height": 14.0}},
                    {"name": "currentProgress", "description": "currentProgress|00:00:01:15"},
                    {"name": "totalProgress", "description": "totalProgress|00:00:04:00"},
                    {"name": "MTLSVideoP:clip1", "bounds": {"x": 200.0, "y": 660.0, "width": 300.0, "height": 40.0}},
                    {"name": "MTLSTextP:sub1", "bounds": {"x": 200.0, "y": 620.0, "width": 150.0, "height": 24.0}},
                ],
            }
        }
        st_single = bridge.extract_status("w-1", single_bounds, single_snap, pane="auto")
        self.assertEqual(st_single["timeline_mode"], "single_pane")
        self.assertEqual(st_single["timeline_root_count"], 1)
        self.assertEqual(st_single["active_pane"], "single")
        self.assertEqual(st_single["track_counts"], {"MTLSTextP": 1, "MTLSVideoP": 1})
        self.assertEqual(st_single["playhead_x"], 420.0)

        # Dual-pane layout on 2056x1227 window: left pane vs right pane filtering
        dual_bounds = {"x": 0.0, "y": 39.0, "width": 2056.0, "height": 1227.0}
        dual_snap = {
            "tree": {
                "name": "root",
                "children": [
                    {"name": "MainTimeLineRoot", "bounds": {"x": 10.0, "y": 760.0, "width": 1000.0, "height": 480.0}},
                    {"name": "MainTimeLineRoot", "bounds": {"x": 1040.0, "y": 760.0, "width": 1005.0, "height": 480.0}},
                    {"name": "TimeLineRulerAdsorb", "bounds": {"x": 220.0, "y": 774.0, "width": 14.0, "height": 14.0}},
                    {"name": "TimeLineRulerAdsorb", "bounds": {"x": 1280.0, "y": 774.0, "width": 14.0, "height": 14.0}},
                    {"name": "MTLSVideoP:left_clip", "bounds": {"x": 120.0, "y": 850.0, "width": 400.0, "height": 40.0}},
                    {"name": "MTLSVideoP:right_clip", "bounds": {"x": 1100.0, "y": 850.0, "width": 300.0, "height": 40.0}},
                    {"name": "MTLSAudioP:right_aud", "bounds": {"x": 1100.0, "y": 910.0, "width": 300.0, "height": 30.0}},
                ],
            }
        }
        st_right = bridge.extract_status("w-2", dual_bounds, dual_snap, pane="auto")
        self.assertEqual(st_right["timeline_mode"], "dual_pane")
        self.assertEqual(st_right["timeline_root_count"], 2)
        self.assertEqual(st_right["active_pane"], "right")
        self.assertEqual(st_right["track_counts"], {"MTLSAudioP": 1, "MTLSVideoP": 1})
        self.assertEqual(st_right["tracks"]["MTLSVideoP"][0]["name"], "MTLSVideoP:right_clip")
        self.assertEqual(st_right["playhead_x"], 1280.0)

        st_left = bridge.extract_status("w-2", dual_bounds, dual_snap, pane="left")
        self.assertEqual(st_left["active_pane"], "left")
        self.assertEqual(st_left["track_counts"], {"MTLSVideoP": 1})
        self.assertEqual(st_left["tracks"]["MTLSVideoP"][0]["name"], "MTLSVideoP:left_clip")
        self.assertEqual(st_left["playhead_x"], 220.0)

        anchors = compute_layout_anchors(single_bounds, single_snap["tree"]["children"])
        self.assertGreater(anchors["inspector_min_x"], 950.0)
        self.assertLess(anchors["panel_max_y"], 590.0)

    def test_spinbox_empty_guard_aborts_paste(self) -> None:
        bridge = JianyingBridge(cfg=get_config())
        bridge._read_spinbox_xy = lambda x, y: "__JY_SPIN_EMPTY__"  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError) as ctx:
            bridge._write_spinbox_xy(100.0, 200.0, -100)
        self.assertIn("__JY_SPIN_EMPTY__", str(ctx.exception))

    def test_spinbox_integer_float_formatting(self) -> None:
        bridge = JianyingBridge(cfg=get_config())
        pasted: list[str] = []
        cur_val = ["0"]
        select_all_flags: list[bool] = []
        bridge._read_spinbox_xy = lambda x, y: cur_val[0]  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda w=None: None  # type: ignore[method-assign]
        bridge.mouse_click = lambda x, y, count=1: None  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]

        def fake_paste(commit_return: bool = True, select_all: bool = True) -> None:
            select_all_flags.append(select_all)
            if pasted:
                cur_val[0] = pasted[-1]

        bridge._paste_and_commit = fake_paste  # type: ignore[method-assign]

        import jianying_mcp.bridge as bridge_mod

        orig_guard = bridge_mod.clipboard_guard

        class _CaptureGuard:
            def __init__(self, text: str) -> None:
                pasted.append(text)

            def __enter__(self) -> None:
                return None

            def __exit__(self, *args: object) -> None:
                return None

        bridge_mod.clipboard_guard = _CaptureGuard  # type: ignore[assignment]
        try:
            res = bridge._write_spinbox_xy(100.0, 200.0, -50.0)
        finally:
            bridge_mod.clipboard_guard = orig_guard
        self.assertEqual(pasted, ["-50"])
        self.assertEqual(select_all_flags, [False])
        self.assertEqual(res["written"], "-50")
        self.assertEqual(res["after"], "-50")

    def test_set_visual_properties_skips_expanded_blend_header_and_resets_same_opacity(self) -> None:
        bridge = JianyingBridge(cfg=get_config())
        bounds = {"x": 100.0, "y": 50.0, "width": 1440.0, "height": 900.0}
        nodes = [
            {"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1450.0, "y": 58.0, "width": 60.0, "height": 24.0}},
            {"name": "MainTimeLineRoot", "bounds": {"x": 110.0, "y": 590.0, "width": 1420.0, "height": 340.0}},
            {"name": "MTLSVideoP:clip1", "bounds": {"x": 200.0, "y": 660.0, "width": 300.0, "height": 40.0}},
            {"name": "video_screen", "bounds": {"x": 1120.0, "y": 90.0, "width": 60.0, "height": 24.0}},
            {"name": "automationtransformGroup", "bounds": {"x": 1120.0, "y": 150.0, "width": 380.0, "height": 180.0}},
            {"name": "automation", "bounds": {"x": 1120.0, "y": 340.0, "width": 380.0, "height": 24.0}},
            {"name": "automationmixModelCombobox", "bounds": {"x": 1240.0, "y": 375.0, "width": 140.0, "height": 24.0}},
            {"name": "", "role": "statictext", "bounds": {"x": 1390.0, "y": 410.0, "width": 70.0, "height": 22.0}},
        ]
        snap = {"tree": {"name": "root", "children": nodes}}
        anchors = compute_layout_anchors(bounds, nodes)
        clicks: list[tuple[float, float]] = []
        writes: list[str] = []
        state = {"op": "50"}

        bridge.ensure_ready = lambda: ("w-1", bounds, snap, False)  # type: ignore[method-assign]
        bridge.observe = lambda wid: {"data": {"snapshot": snap}}  # type: ignore[method-assign]
        bridge._select_inspector_tab = lambda wid, b, names, subtab_name=None: ("video_screen", nodes, anchors)  # type: ignore[method-assign]
        bridge._blur_inspector_keep_selection = lambda wid, b, tab: None  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]
        bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y))  # type: ignore[method-assign]
        bridge._read_spinbox_xy = lambda x, y: state["op"]  # type: ignore[method-assign]

        def fake_write(x: float, y: float, value: str | int | float) -> dict[str, str]:
            before = state["op"]
            txt = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
            state["op"] = txt
            writes.append(txt)
            return {"before": before, "written": txt, "after": state["op"]}

        bridge._write_spinbox_xy = fake_write  # type: ignore[method-assign]

        res = bridge.set_visual_properties(opacity=50.0)
        self.assertEqual(clicks, [], "Must NOT click blend header when automationmixModelCombobox is already visible")
        self.assertEqual(writes, ["100", "50"])
        self.assertEqual(res["actions"]["opacity"], {"before": "100", "written": "50", "after": "50"})


class McpStdioProtocolTests(unittest.TestCase):
    def _spawn_server(self) -> subprocess.Popen[bytes]:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["JIANYING_MCP_IDLE_SEC"] = "10.0"
        env["JIANYING_MCP_ALLOW_PAID"] = "0"
        return subprocess.Popen(
            [sys.executable, "-B", "-m", "jianying_mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def test_stdio_ndjson_protocol_2025_06_18_and_tools(self) -> None:
        proc = self._spawn_server()
        try:
            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "unit-test", "version": "1.0"},
                    },
                },
            )
            init_resp = _read_ndjson(proc)
            self.assertEqual(init_resp["id"], 1)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "jianying-mcp")
            self.assertEqual(init_resp["result"]["serverInfo"]["version"], "0.3.0b1")
            self.assertIn("Experimental Beta", init_resp["result"]["instructions"])

            _send_ndjson(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
            ping_resp = _read_ndjson(proc)
            self.assertEqual(ping_resp["result"], {})

            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
            tools_resp = _read_ndjson(proc)
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertEqual(tool_names, EXPECTED_TOOLS_V03)

            _send_ndjson(proc, {"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}})
            res_resp = _read_ndjson(proc)
            res_uris = {r["uri"] for r in res_resp["result"]["resources"]}
            self.assertEqual(res_uris, EXPECTED_RESOURCES)

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "resources/read",
                    "params": {"uri": "jianying://catalog/effects"},
                },
            )
            eff_res = _read_ndjson(proc)
            eff_payload = json.loads(eff_res["result"]["contents"][0]["text"])
            self.assertEqual(eff_payload["count"], 20)

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 501,
                    "method": "resources/read",
                    "params": {"uri": "jianying://catalog/transitions"},
                },
            )
            tr_res = _read_ndjson(proc)
            tr_payload = json.loads(tr_res["result"]["contents"][0]["text"])
            self.assertEqual(tr_payload["count"], 20)
            self.assertTrue(
                all(
                    c["card_id"].startswith("T")
                    and c["kind"] == "transition"
                    and c["entitlement"] == "free"
                    and c["temporal_envelope"]["alignment"] == "overlap_center"
                    for c in tr_payload["cards"]
                )
            )

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "jianying_health_check", "arguments": {}},
                },
            )
            health_resp = _read_ndjson(proc)
            self.assertFalse(health_resp["result"]["isError"])
            health = json.loads(health_resp["result"]["content"][0]["text"])
            self.assertTrue(health["ok"])
            self.assertIsInstance(health["ready_for_live_automation"], bool)
            self.assertTrue(health["native_patches"]["build_script"])
            self.assertTrue(health["native_patches"]["all_patches_present"])
            self.assertEqual(health["native_patches"]["expected_patch_count"], 8)
            self.assertTrue(health["safety"]["zero_image_capture"])
            self.assertFalse(health["safety"]["allow_paid"])

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "jianying_search_catalog",
                        "arguments": {"query": "模糊", "hazard_free_only": True},
                    },
                },
            )
            cat_resp = _read_ndjson(proc)
            cat = json.loads(cat_resp["result"]["content"][0]["text"])
            self.assertGreaterEqual(cat["matched_count"], 2)
            self.assertTrue(all(c["entitlement"] == "free" for c in cat["cards"]))

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 701,
                    "method": "tools/call",
                    "params": {
                        "name": "jianying_search_catalog",
                        "arguments": {"kind": "transition", "query": "擦除", "hazard_free_only": True},
                    },
                },
            )
            tr_cat_resp = _read_ndjson(proc)
            tr_cat = json.loads(tr_cat_resp["result"]["content"][0]["text"])
            self.assertEqual(tr_cat["total_catalog_cards"], 40)
            self.assertGreaterEqual(tr_cat["matched_count"], 5)
            self.assertTrue(all(c["kind"] == "transition" and c["entitlement"] == "free" for c in tr_cat["cards"]))

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 702,
                    "method": "tools/call",
                    "params": {"name": "jianying_set_color_adjust", "arguments": {}},
                },
            )
            col_err_resp = _read_ndjson(proc)
            self.assertTrue(col_err_resp["result"]["isError"])

            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "jianying_keymap_status", "arguments": {}},
                },
            )
            km_resp = _read_ndjson(proc)
            km = json.loads(km_resp["result"]["content"][0]["text"])
            self.assertEqual(km["validation"]["total_commands"], 123)
            self.assertEqual(km["validation"]["collisions"], {})

            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = pathlib.Path(tmpdir)
                out_xml = tmp / "sample_timeline.fcpxml"
                cfg = get_config()
                media_path = tmp / "dummy.mp4"
                overrides = None
                if cfg.ffmpeg and cfg.ffprobe:
                    subprocess.run(
                        [
                            cfg.ffmpeg,
                            "-y",
                            "-f",
                            "lavfi",
                            "-i",
                            "color=c=0x1030CC:s=1280x720:r=30:d=2.0",
                            "-f",
                            "lavfi",
                            "-i",
                            "sine=f=440:r=48000:d=2.0",
                            "-c:v",
                            "libx264",
                            "-pix_fmt",
                            "yuv420p",
                            "-c:a",
                            "aac",
                            str(media_path),
                        ],
                        check=True,
                        capture_output=True,
                    )
                else:
                    overrides = {
                        str(media_path): {
                            "path": str(media_path),
                            "width": 1280,
                            "height": 720,
                            "fps": 30,
                            "duration_s": 2.0,
                            "has_video": True,
                            "has_audio": True,
                            "audio_channels": 2,
                            "audio_rate": 48000,
                        }
                    }

                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {
                            "name": "jianying_build_fcpxml",
                            "arguments": {
                                "output_path": str(out_xml),
                                "source_path": str(media_path),
                                "project_name": "unit_test_fcpxml",
                                "clips": [
                                    {"start_s": 1.0, "duration_s": 1.0, "name": "TailSlice"},
                                    {"start_s": 0.0, "duration_s": 0.5, "name": "HeadSlice"},
                                ],
                                **({"media_overrides": overrides} if overrides else {}),
                            },
                        },
                    },
                )
                fcp_resp = _read_ndjson(proc)
                self.assertFalse(fcp_resp["result"]["isError"], fcp_resp)
                fcp_info = json.loads(fcp_resp["result"]["content"][0]["text"])
                self.assertTrue(fcp_info["ok"])
                self.assertEqual(fcp_info["total_frames"], 45)
                self.assertEqual(fcp_info["clip_count"], 2)
                self.assertTrue(out_xml.is_file())
                xml_root = ET.fromstring(out_xml.read_text(encoding="utf-8"))
                self.assertEqual(xml_root.attrib.get("version"), "1.11")
                asset_clips = xml_root.findall(".//asset-clip")
                self.assertEqual(len(asset_clips), 2)
                self.assertEqual(asset_clips[0].attrib["start"], "30/30s")
                self.assertEqual(asset_clips[1].attrib["offset"], "30/30s")

                # Report schema resource + session report tools over live stdio MCP
                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 901,
                        "method": "resources/read",
                        "params": {"uri": "jianying://report/schema"},
                    },
                )
                rsch = json.loads(_read_ndjson(proc)["result"]["contents"][0]["text"])
                self.assertEqual(len(rsch["human_sections"]), 5)

                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 902,
                        "method": "tools/call",
                        "params": {
                            "name": "jianying_start_report_session",
                            "arguments": {"project_title": "单元测试成片", "theme": "轻快混剪"},
                        },
                    },
                )
                self.assertFalse(_read_ndjson(proc)["result"]["isError"])

                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 903,
                        "method": "tools/call",
                        "params": {
                            "name": "jianying_record_media_selection",
                            "arguments": {
                                "source_path": "/Users/demo_creator/clips/sample_shot.mp4",
                                "source_start_s": 1.0,
                                "source_end_s": 4.0,
                                "timeline_start_s": 0.0,
                                "timeline_end_s": 3.0,
                                "reason": "画面平稳、节奏明快",
                            },
                        },
                    },
                )
                self.assertFalse(_read_ndjson(proc)["result"]["isError"])

                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 904,
                        "method": "tools/call",
                        "params": {"name": "jianying_get_session_trace", "arguments": {"anonymize_paths": True}},
                    },
                )
                tr_info = json.loads(_read_ndjson(proc)["result"]["content"][0]["text"])
                self.assertEqual(len(tr_info["media_selections"]), 1)
                self.assertNotIn("demo_creator", json.dumps(tr_info, ensure_ascii=False))

                _send_ndjson(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 905,
                        "method": "tools/call",
                        "params": {
                            "name": "jianying_generate_report",
                            "arguments": {
                                "output_dir": str(tmp),
                                "stem": "mcp_stdio_demo",
                                "open_human_report": False,
                                "anonymize_paths": True,
                            },
                        },
                    },
                )
                gen_out = json.loads(_read_ndjson(proc)["result"]["content"][0]["text"])
                self.assertTrue(gen_out["ok"])
                self.assertFalse(gen_out["opened_machine_json"])
                self.assertTrue(pathlib.Path(gen_out["human_html_path"]).is_file())
                self.assertTrue(pathlib.Path(gen_out["human_markdown_path"]).is_file())
                self.assertTrue(pathlib.Path(gen_out["machine_json_path"]).is_file())

            if proc.stdin:
                proc.stdin.close()
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

    def test_stdio_content_length_framing_2024_11_05(self) -> None:
        proc = self._spawn_server()
        try:
            _send_content_length(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "legacy-client", "version": "0.1"},
                    },
                },
            )
            init_resp = _read_content_length(proc)
            self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")

            _send_content_length(proc, {"jsonrpc": "2.0", "id": 11, "method": "ping", "params": {}})
            ping_resp = _read_content_length(proc)
            self.assertEqual(ping_resp["result"], {})

            # JSON 'null' must return -32600 without terminating the server before the next request
            body_null = b"null"
            assert proc.stdin is not None
            proc.stdin.write(f"Content-Length: {len(body_null)}\r\n\r\n".encode("ascii") + body_null)
            proc.stdin.flush()
            null_resp = _read_content_length(proc)
            self.assertEqual(null_resp["error"]["code"], -32600)

            _send_content_length(proc, {"jsonrpc": "2.0", "id": 12, "method": "ping", "params": {}})
            ping2_resp = _read_content_length(proc)
            self.assertEqual(ping2_resp["result"], {})

            if proc.stdin:
                proc.stdin.close()
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

    def test_animation_and_export_hold_schemas_and_dispatch(self) -> None:
        fake_bridge = Mock()
        fake_bridge.set_clip_animation.return_value = {"ok": True}
        fake_bridge.export_blind.return_value = {"ok": True}
        with patch("jianying_mcp.server.JianyingBridge", return_value=fake_bridge), patch(
            "jianying_mcp.server.run_with_idle_resume", side_effect=lambda _step, fn, **_kw: fn()
        ):
            srv = create_server(get_config())
            animation = srv.tools["jianying_set_clip_animation"]
            schema = animation.input_schema
            self.assertEqual(schema["required"], ["card_name"])
            self.assertFalse(schema["additionalProperties"])
            props = schema["properties"]
            self.assertEqual(props["category"], {"type": "string", "enum": ["入场", "出场", "组合"], "default": "入场"})
            self.assertEqual(props["card_name"], {"type": "string", "minLength": 1})
            self.assertEqual(props["duration_s"], {"type": "number", "exclusiveMinimum": 0})
            self.assertEqual(props["pane"]["enum"], ["auto", "right", "left"])
            self.assertEqual(props["pane"]["default"], "auto")
            export = srv.tools["jianying_export"]
            hold_prop = export.input_schema["properties"]["hold_completion_sec"]
            self.assertEqual(hold_prop["type"], "number")
            self.assertEqual(hold_prop["minimum"], 0)
            self.assertEqual(hold_prop["default"], 0.0)

            for tool_name, bad_args in (
                ("jianying_set_clip_animation", {}),
                ("jianying_set_clip_animation", {"card_name": ""}),
                ("jianying_set_clip_animation", {"card_name": "渐显", "category": "其他"}),
                ("jianying_set_clip_animation", {"card_name": "渐显", "duration_s": 0}),
                ("jianying_set_clip_animation", {"card_name": "渐显", "duration_s": -1}),
                ("jianying_set_clip_animation", {"card_name": "渐显", "duration_s": "0.5"}),
                ("jianying_set_clip_animation", {"card_name": "渐显", "pane": "middle"}),
                ("jianying_set_clip_animation", {"card_name": "渐显", "unknown": True}),
                ("jianying_export", {"title": "demo", "dest_dir": "/tmp/demo", "hold_completion_sec": -1}),
                ("jianying_export", {"title": "demo", "dest_dir": "/tmp/demo", "hold_completion_sec": "2.5"}),
            ):
                with self.subTest(tool=tool_name, args=bad_args):
                    response = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": bad_args}})
                    self.assertEqual(response["error"]["code"], -32602)
            fake_bridge.set_clip_animation.assert_not_called()
            fake_bridge.export_blind.assert_not_called()

            animation.handler({"card_name": "渐显"})
            fake_bridge.set_clip_animation.assert_called_once_with(category="入场", card_name="渐显", duration_s=None, pane="auto")
            animation.handler({"category": "出场", "card_name": "渐隐", "duration_s": 0.75, "pane": "right"})
            fake_bridge.set_clip_animation.assert_called_with(category="出场", card_name="渐隐", duration_s=0.75, pane="right")
            export.handler({"title": "demo", "dest_dir": "/tmp/demo", "hold_completion_sec": 2.5})
            self.assertEqual(fake_bridge.export_blind.call_args.kwargs["hold_completion_sec"], 2.5)
            export.handler({"title": "demo", "dest_dir": "/tmp/demo"})
            self.assertEqual(fake_bridge.export_blind.call_args.kwargs["hold_completion_sec"], 0.0)

    def test_strict_schema_validation_rejects_bad_types_before_handler(self) -> None:
        srv = create_server(get_config())
        calls: list[dict[str, object]] = []
        srv.add_tool(
            name="test_spy_bool",
            description="Spy tool",
            input_schema={
                "type": "object",
                "properties": {"apply_all": {"type": "boolean"}},
                "additionalProperties": False,
            },
            handler=lambda args: calls.append(args) or {"ok": True},
        )
        resp_bad = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "test_spy_bool", "arguments": {"apply_all": "false"}},
            }
        )
        assert resp_bad is not None
        self.assertEqual(resp_bad["error"]["code"], -32602)
        self.assertEqual(calls, [])

        # Also validate built-in color schema declares light_sense/whites/blacks/particles & rejects unknown keys
        color_tool = srv.tools["jianying_set_color_adjust"]
        props = color_tool.input_schema["properties"]
        for expected_key in ("light_sense", "whites", "blacks", "particles"):
            self.assertIn(expected_key, props)
        bad_color = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "jianying_set_color_adjust", "arguments": {"unknown_slider": 5}},
            }
        )
        assert bad_color is not None
        self.assertEqual(bad_color["error"]["code"], -32602)

        # Validate nested jianying_build_fcpxml schema & direct Python API build_fcpxml parity
        from jianying_mcp.fcpxml_builder import build_fcpxml
        with tempfile.TemporaryDirectory() as btmp:
            xml_target = pathlib.Path(btmp) / "should_not_exist.fcpxml"
            for bad_kwargs in (
                {"source_path": "/tmp/a.mp4", "clips": [{"has_audio": "false", "source_duration_s": 5.0}]},
                {"source_path": "/tmp/a.mp4", "clips": [{"extra_unknown": 1}]},
                {"source_path": "/tmp/a.mp4", "media_overrides": {"/tmp/a.mp4": {"has_video": "false", "duration_s": 2.0, "width": 1280, "height": 720, "fps": 30}}},
            ):
                with self.assertRaises(ValueError):
                    build_fcpxml(xml_target, **bad_kwargs)
                self.assertFalse(xml_target.exists(), "Invalid direct build_fcpxml args must not write output")

        bad_fcpxml_audio = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {
                    "name": "jianying_build_fcpxml",
                    "arguments": {
                        "output_path": "/tmp/x.fcpxml",
                        "source_path": "/tmp/a.mp4",
                        "clips": [{"has_audio": "false", "source_duration_s": 5.0}],
                    },
                },
            }
        )
        assert bad_fcpxml_audio is not None
        self.assertEqual(bad_fcpxml_audio["error"]["code"], -32602)

        bad_fcpxml_extra = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {
                    "name": "jianying_build_fcpxml",
                    "arguments": {
                        "output_path": "/tmp/x.fcpxml",
                        "source_path": "/tmp/a.mp4",
                        "clips": [{"extra_unknown": 1}],
                    },
                },
            }
        )
        assert bad_fcpxml_extra is not None
        self.assertEqual(bad_fcpxml_extra["error"]["code"], -32602)

        bad_fcpxml_offset = srv.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 203,
                "method": "tools/call",
                "params": {
                    "name": "jianying_build_fcpxml",
                    "arguments": {
                        "output_path": "/tmp/x.fcpxml",
                        "source_path": "/tmp/a.mp4",
                        "clips": [{"offset_s": -2}],
                    },
                },
            }
        )
        assert bad_fcpxml_offset is not None
        self.assertEqual(bad_fcpxml_offset["error"]["code"], -32602)

        # Handler returning ok=False surfaces isError=True
        srv.add_tool(
            name="test_abort",
            description="Abort spy",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda args: {"ok": False, "aborted_vip_interlock": True},
        )
        abort_resp = srv.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "test_abort", "arguments": {}}}
        )
        assert abort_resp is not None
        self.assertTrue(abort_resp["result"]["isError"])


class ClipAnimationAndExportHoldTests(unittest.TestCase):
    def _animation_fixture(self, category="入场", card_name="渐显", spin=True):
        cfg = get_config()
        cfg.allow_paid = False
        bridge = JianyingBridge(cfg=cfg)
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = Mock()
        bridge.raise_frontmost_window = Mock()
        bridge.mouse_click = Mock()
        bridge.select_clip = Mock()
        bridge.get_blocking_modals_ax = Mock(return_value=[])
        bridge.dismiss_blocking_modals = Mock(return_value=[])
        bridge._blur_inspector_keep_selection = Mock()
        bridge._write_spinbox_xy = Mock(return_value={"before": "0.5", "written": "0.75", "after": "0.75"})
        card_bounds = {"x": 920, "y": 220, "width": 62, "height": 62}
        nodes = [
            {"name": f"VESettingPanelSubTabControl:{category}", "bounds": {"x": 900, "y": 130, "width": 60, "height": 25}},
            {"name": f"OnlineResourceInfoView:{card_name}", "bounds": card_bounds},
        ]
        after_nodes = list(nodes)
        spin_name = "automationrightSpinBox" if category == "出场" else "automationleftSpinBox"
        if spin:
            after_nodes.append({"name": spin_name, "value": "0.5", "bounds": {"x": 920, "y": 500, "width": 70, "height": 24}})
        bounds = {"x": 0, "y": 0, "width": 1200, "height": 800}
        bridge.ensure_ready = Mock(return_value=("w1", bounds, {"tree": {"children": nodes}}, []))
        bridge.extract_status = Mock(return_value={"inspector_sample": [{"name": "video_base"}], "track_counts": {"MTLSVideoP": 1}})
        bridge._select_inspector_tab = Mock(return_value=("video_animation", nodes, {"inspector_min_x": 850, "timeline_top_y": 600}))
        bridge.observe = Mock(return_value={"data": {"snapshot": {"tree": {"children": after_nodes}}}})
        return bridge, nodes, after_nodes, card_bounds, spin_name

    def test_free_in_and_out_animation_verify_spinbox_and_duration(self) -> None:
        for category, card_name in (("入场", "渐显"), ("出场", "渐隐"), ("组合", "渐显")):
            for duration in (None, 0.75):
                with self.subTest(category=category, duration=duration), patch("jianying_mcp.bridge.find_card_by_name", return_value={"entitlement": "free_verified"}):
                    bridge, _nodes, _after_nodes, card, spin_name = self._animation_fixture(category, card_name)
                    result = bridge.set_clip_animation(category=f" {category} ", card_name=f" {card_name} ", duration_s=duration)
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["tab"], "video_animation")
                    self.assertEqual(result["category"], category)
                    self.assertEqual(result["card_name"], card_name)
                    self.assertEqual(result["card_bounds"], card)
                    self.assertEqual(result["spinbox_name"], spin_name)
                    self.assertEqual(result["after_counts"], {"MTLSVideoP": 1})
                    bridge.mouse_click.assert_called_once_with(951.0, 251.0)
                    bridge._select_inspector_tab.assert_called_once_with("w1", bridge.ensure_ready.return_value[1], ("video_animation",), subtab_name=category)
                    bridge._blur_inspector_keep_selection.assert_called_once()
                    if duration is None:
                        bridge._write_spinbox_xy.assert_not_called()
                    else:
                        bridge._write_spinbox_xy.assert_called_once()
                        self.assertEqual(bridge._write_spinbox_xy.call_args.args[-1], duration)
                        self.assertEqual(result["duration"], bridge._write_spinbox_xy.return_value)

    def test_animation_validates_input_before_ax_or_click(self) -> None:
        for bad_args in (
            {"category": "其他", "card_name": "渐显"},
            {"category": "入场", "card_name": "  "},
            {"card_name": "渐显", "duration_s": 0},
            {"card_name": "渐显", "duration_s": -0.5},
            {"card_name": "渐显", "duration_s": "invalid"},
            {"card_name": "渐显", "duration_s": float("nan")},
            {"card_name": "渐显", "duration_s": float("inf")},
        ):
            with self.subTest(args=bad_args):
                bridge, *_ = self._animation_fixture()
                with self.assertRaises(ValueError):
                    bridge.set_clip_animation(**bad_args)
                bridge.ensure_ready.assert_not_called()
                bridge.mouse_click.assert_not_called()

    def test_animation_paid_catalog_and_card_markers_refused_before_click(self) -> None:
        bridge, *_ = self._animation_fixture()
        with patch("jianying_mcp.bridge.find_card_by_name", return_value={"entitlement": "paid"}):
            with self.assertRaises(ValueError):
                bridge.set_clip_animation(card_name="渐显")
        bridge.ensure_ready.assert_not_called()
        bridge.mouse_click.assert_not_called()

        for marker_source in ("card", "title", "overlay"):
            with self.subTest(source=marker_source), patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
                bridge, nodes, _after, card, _spin = self._animation_fixture()
                if marker_source == "card":
                    nodes[1]["description"] = "ViP animation"
                else:
                    nodes.append({"name": "OnlineResourceInfoViewTitle:渐显" if marker_source == "title" else "VIP", "value": "ViP", "bounds": {"x": card["x"], "y": card["y"] + 60, "width": 62, "height": 20}})
                with self.assertRaisesRegex(ValueError, "VIP/paid animation"):
                    bridge.set_clip_animation(card_name="渐显")
                bridge.mouse_click.assert_not_called()

    def test_animation_requires_tab_subtab_card_and_activation(self) -> None:
        with patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
            bridge, *_ = self._animation_fixture()
            bridge._select_inspector_tab.side_effect = RuntimeError("Inspector tab ('video_animation',) not found")
            with self.assertRaisesRegex(RuntimeError, "video_animation"):
                bridge.set_clip_animation(card_name="渐显")
            bridge.mouse_click.assert_not_called()

            bridge, nodes, *_ = self._animation_fixture()
            nodes.pop(0)
            with self.assertRaisesRegex(RuntimeError, "Animation subtab '入场' not found"):
                bridge.set_clip_animation(card_name="渐显")
            bridge.mouse_click.assert_not_called()

            bridge, nodes, *_ = self._animation_fixture()
            nodes.pop(1)
            with self.assertRaises(RuntimeError):
                bridge.set_clip_animation(card_name="渐显")
            bridge.mouse_click.assert_not_called()

            bridge, *_ = self._animation_fixture(spin=False)
            with self.assertRaises(RuntimeError):
                bridge.set_clip_animation(card_name="渐显")
            bridge.mouse_click.assert_called_once()

    def test_animation_selects_video_if_inspector_is_not_video(self) -> None:
        bridge, *_ = self._animation_fixture()
        bridge.extract_status.return_value = {"inspector_sample": [{"name": "text_text"}], "track_counts": {"MTLSVideoP": 1}}
        with patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
            bridge.set_clip_animation(card_name="渐显", pane="right")
        bridge.select_clip.assert_called_once_with("MTLSVideoP", 0, pane="right")

    def test_animation_scrolls_card_into_view_and_supports_label_fallback(self) -> None:
        with patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
            bridge, nodes, after_nodes, card, _spin = self._animation_fixture()
            target = nodes.pop(1)
            nodes.append({"name": "inspector_scroll", "role": "scrollbar", "bounds": {"x": 1180, "y": 160, "width": 8, "height": 400}})
            bridge._scroll_inspector_node_into_view = Mock(return_value=(target, after_nodes))
            result = bridge.set_clip_animation(card_name="渐显")
            self.assertTrue(result["ok"])
            bridge._scroll_inspector_node_into_view.assert_called_once()
            bridge.mouse_click.assert_called_once_with(card["x"] + 31, card["y"] + 31)

            bridge, nodes, after_nodes, _card, _spin = self._animation_fixture()
            nodes[1]["name"] = "OnlineResourceInfoViewTitle:渐显"
            self.assertTrue(bridge.set_clip_animation(card_name="渐显")["ok"])

    def test_animation_download_wait_rechecks_ax_and_does_not_click_twice(self) -> None:
        bridge, nodes, after_nodes, card, _spin = self._animation_fixture()
        overlay = {"name": "OnlineResourceInfoViewDownloadBtn", "bounds": dict(card)}
        nodes.append(overlay)
        pending = {"data": {"snapshot": {"tree": {"children": list(nodes)}}}}
        ready = {"data": {"snapshot": {"tree": {"children": after_nodes}}}}
        bridge.observe.side_effect = [pending, ready]
        with patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
            self.assertTrue(bridge.set_clip_animation(card_name="渐显")["ok"])
        self.assertEqual(bridge.observe.call_count, 2)
        self.assertEqual(bridge.get_blocking_modals_ax.call_count, 2)
        bridge.mouse_click.assert_called_once()

    def test_animation_selected_marker_can_verify_activation_but_not_duration(self) -> None:
        for duration in (None, 0.75):
            with self.subTest(duration=duration), patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
                bridge, _nodes, after_nodes, _card, _spin = self._animation_fixture(spin=False)
                after_nodes[1] = dict(after_nodes[1], selected=True)
                if duration is None:
                    result = bridge.set_clip_animation(card_name="渐显")
                    self.assertTrue(result["ok"])
                    self.assertFalse(result["spinbox_detected"])
                    self.assertIsNone(result["duration"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "duration spinbox not found"):
                        bridge.set_clip_animation(card_name="渐显", duration_s=duration)
                bridge._write_spinbox_xy.assert_not_called()

    def test_animation_none_needs_no_spinbox_and_modals_abort(self) -> None:
        with patch("jianying_mcp.bridge.find_card_by_name", return_value=None):
            bridge, *_ = self._animation_fixture(card_name="无", spin=False)
            self.assertTrue(bridge.set_clip_animation(card_name="无")["ok"])
            bridge._write_spinbox_xy.assert_not_called()
            bridge, *_ = self._animation_fixture()
            bridge.get_blocking_modals_ax.return_value = [{"name": "VIP", "text": "VIP required"}]
            with self.assertRaises((ValueError, RuntimeError)):
                bridge.set_clip_animation(card_name="渐显")
            bridge.dismiss_blocking_modals.assert_called_once()

    def test_export_hold_occurs_after_file_ready_before_dismiss_and_zero_skips(self) -> None:
        for hold in (2.5, 0.0):
            with self.subTest(hold=hold), tempfile.TemporaryDirectory() as tmpdir:
                cfg = get_config()
                cfg.allow_paid = False
                cfg.ffprobe = None
                cfg.candidate_export_dirs = [pathlib.Path(tmpdir)]
                bridge = JianyingBridge(cfg=cfg)
                bridge.guard.quiet_seconds = 0.0
                events = []
                export_file = pathlib.Path(tmpdir) / "demo.mp4"
                bridge.guard.guarded_sleep = lambda seconds: events.append(("sleep", seconds, export_file.exists()))
                bridge.raise_frontmost_window = Mock()
                bridge._paste_and_commit = Mock()
                bridge._inspect_post_export_dialogs = Mock(return_value=[])
                bridge.dismiss_export_dialogs = lambda: events.append(("dismiss", None, export_file.exists())) or []
                bridge.ensure_ready = Mock(return_value=("w1", {}, {"tree": {"children": [{"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1100, "y": 20, "width": 60, "height": 28}}]}}, []))
                bridge._click_open_export_dialog = Mock(return_value=[{"name": "导出", "bounds": {"x": 300, "y": 150, "width": 600, "height": 500}, "elements": [
                    {"name": "ExportFileNameInput", "description": "ExportFileNameInput", "bounds": {"x": 500, "y": 220, "width": 160, "height": 24}},
                    {"name": "ExportOkBtn", "bounds": {"x": 760, "y": 600, "width": 80, "height": 30}},
                ]}])

                def click(x, y, count=1):
                    if (x, y) == (800.0, 615.0):
                        export_file.write_bytes(b"fresh-export")

                bridge.mouse_click = click
                with patch("jianying_mcp.bridge.clipboard_guard", side_effect=lambda _text: nullcontext()), patch("jianying_mcp.bridge.time.sleep"):
                    result = bridge.export_blind("demo", tmpdir, hold_completion_sec=hold)
                self.assertTrue(result["ok"])
                self.assertEqual(result["hold_completion_sec"], hold)
                dismiss_index = next(i for i, event in enumerate(events) if event[0] == "dismiss")
                holds = [(i, event) for i, event in enumerate(events) if event[:2] == ("sleep", 2.5)]
                if hold:
                    self.assertEqual(len(holds), 1)
                    self.assertLess(holds[0][0], dismiss_index)
                    self.assertTrue(holds[0][1][2], "Completion hold requires a confirmed export file")
                else:
                    self.assertEqual(holds, [])
                    self.assertNotIn(("sleep", 0.0, True), events)


class BridgeSafetyAndRegressionTests(unittest.TestCase):
    def test_export_interlock_fail_closed_and_cleanup_safety(self) -> None:
        cfg = get_config()
        cfg.allow_paid = False
        bridge = JianyingBridge(cfg=cfg)
        bridge.guard.quiet_seconds = 0.0
        clicks: list[tuple[float, float]] = []
        bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y))  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda name=None: None  # type: ignore[method-assign]
        bridge.dismiss_export_dialogs = lambda: ["closed"]  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]
        snap_main = {
            "tree": {
                "name": "Main",
                "role": "window",
                "bounds": {"x": 0, "y": 0, "width": 1200, "height": 800},
                "children": [
                    {
                        "name": "MainWindowTitleBarExportBtn",
                        "role": "button",
                        "bounds": {"x": 1100, "y": 20, "width": 60, "height": 28},
                    }
                ],
            }
        }
        bridge.ensure_ready = lambda draft_name=None: ("w1", {"x": 0, "y": 0, "width": 1200, "height": 800}, snap_main, [])  # type: ignore[method-assign]

        # 1. Empty export window list -> abort BEFORE any confirm click
        bridge.get_export_windows_ax = lambda: []  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as tmpdir:
            res_unreadable = bridge.export_blind("sample", tmpdir)
        self.assertFalse(res_unreadable["ok"])
        self.assertTrue(res_unreadable["aborted_vip_interlock"])
        self.assertEqual(len(clicks), 1, "Only the initial titlebar Export button click may run")

        # 2. VIP marker appears AFTER preset configuration -> abort fail-closed
        clicks.clear()
        clean_win = {
            "name": "导出",
            "bounds": {"x": 300, "y": 150, "width": 600, "height": 500},
            "elements": [
                {"name": "ExportFileNameInput", "description": "ExportFileNameInput", "class": "text field", "bounds": {"x": 500, "y": 220, "width": 160, "height": 24}, "value": ""},
                {"name": "ExportOkBtn", "class": "button", "bounds": {"x": 760, "y": 600, "width": 80, "height": 30}, "title": "导出"},
            ],
        }
        vip_win = {
            "name": "导出",
            "bounds": {"x": 300, "y": 150, "width": 600, "height": 500},
            "elements": [
                {"name": "VipTag", "title": "VIP 4K 专享", "description": "VIP", "value": "", "class": "text", "bounds": {"x": 400, "y": 300, "width": 80, "height": 20}},
                {"name": "ExportOkBtn", "class": "button", "bounds": {"x": 760, "y": 600, "width": 80, "height": 30}, "title": "导出"},
            ],
        }
        win_seq = iter([[clean_win], [vip_win]])
        bridge.get_export_windows_ax = lambda: next(win_seq)  # type: ignore[method-assign]
        bridge._configure_export_dialog = lambda *a, **kw: {"sharpness": "4k"}  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as tmpdir:
            res_post_vip = bridge.export_blind("sample", tmpdir, sharpness="4k")
        self.assertFalse(res_post_vip["ok"])
        self.assertTrue(res_post_vip["aborted_vip_interlock"])
        self.assertEqual(res_post_vip["reason"], "vip_marker_detected_after_preset_config")
        self.assertEqual(len(clicks), 1, "Must NEVER click ExportOkBtn after post-preset VIP hit")

        # 3. Cleanup safety: dest == subdir or subdir containing existing files MUST NOT trash/delete exported video
        clicks.clear()
        with tempfile.TemporaryDirectory() as tmpdir:
            dest_dir = pathlib.Path(tmpdir) / "out_title"
            dest_dir.mkdir()
            preexisting = dest_dir / "keep_me.txt"
            preexisting.write_text("important", encoding="utf-8")
            exported_file = dest_dir / "out_title.mp4"
            cfg.candidate_export_dirs = [pathlib.Path(tmpdir)]
            cfg.ffprobe = None
            bridge.get_export_windows_ax = lambda: [clean_win]  # type: ignore[method-assign]
            bridge._paste_and_commit = lambda commit_return=False, select_all=True: None  # type: ignore[method-assign]
            bridge._inspect_post_export_dialogs = lambda: []  # type: ignore[method-assign]
            bridge.observe = lambda wid: {"ok": True, "data": {"ref_count": 1}}  # type: ignore[method-assign]

            def fake_export_click(x: float, y: float, count: int = 1) -> None:
                clicks.append((x, y))
                if abs(x - 800.0) <= 5.0 and abs(y - 615.0) <= 5.0:
                    exported_file.write_bytes(b"\x00\x00\x00\x20ftypmp42demo")

            bridge.mouse_click = fake_export_click  # type: ignore[method-assign]
            import jianying_mcp.bridge as bridge_mod
            orig_run = bridge_mod.subprocess.run
            bridge_mod.subprocess.run = lambda *a, **kw: subprocess.CompletedProcess([], 0, b"", b"")  # type: ignore[assignment]
            try:
                res_ok = bridge.export_blind("out_title", dest_dir)
            finally:
                bridge_mod.subprocess.run = orig_run  # type: ignore[assignment]
            self.assertTrue(res_ok["ok"])
            self.assertTrue(exported_file.is_file(), "Exported file must remain intact when dest == subdir")
            self.assertTrue(preexisting.is_file(), "Existing files in subdir must NEVER be trashed")

    def test_toggle_boolean_states_fail_closed_and_respect_state(self) -> None:
        cfg = get_config()
        bridge = JianyingBridge(cfg=cfg)
        bridge.guard.quiet_seconds = 0.0
        clicks: list[tuple[float, float]] = []
        bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y))  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda name=None: None  # type: ignore[method-assign]
        bridge._press_key_system_events = lambda combo: None  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]
        bridge.ensure_ready = lambda: ("w1", {"x": 0, "y": 0, "width": 1200, "height": 800}, {"tree": {}}, [])  # type: ignore[method-assign]
        bridge.extract_status = lambda wid, b, snap, pane="auto": {  # type: ignore[method-assign]
            "inspector_sample": [{"name": "video_base"}],
            "total_progress": "00:00:10:00",
            "track_counts": {"MTLSVideoP": 1},
        }
        bridge._write_spinbox_xy = lambda x, y, v: {"before": "1.0x", "written": "2.0x", "after": "2.0x"}  # type: ignore[method-assign]
        bridge._blur_inspector_keep_selection = lambda *a, **kw: None  # type: ignore[method-assign]

        # Unreadable checkbox state -> NotImplementedError without clicking
        unreadable_nodes = [
            {"name": "videoSpeedSpinBox", "bounds": {"x": 950, "y": 150, "width": 70, "height": 24}},
            {"name": "automationtoneChangeCheckBox", "bounds": {"x": 920, "y": 220, "width": 20, "height": 20}},
        ]
        bridge._select_inspector_tab = lambda wid, b, tabs, subtab_name=None: (  # type: ignore[method-assign]
            "video_speed",
            unreadable_nodes,
            {"inspector_min_x": 850},
        )
        bridge.observe = lambda wid: {"ok": True, "data": {"snapshot": {"tree": {"children": unreadable_nodes}}}}  # type: ignore[method-assign]
        with self.assertRaises(NotImplementedError):
            bridge.set_speed(2.0, tone_change=False)
        self.assertEqual(clicks, [])

        # Readable already-False checkbox with tone_change=False -> zero clicks!
        tc_state = {"val": 0}
        def cur_nodes():
            return [
                {"name": "videoSpeedSpinBox", "bounds": {"x": 950, "y": 150, "width": 70, "height": 24}},
                {"name": "automationtoneChangeCheckBox", "value": tc_state["val"], "bounds": {"x": 920, "y": 220, "width": 20, "height": 20}},
            ]
        bridge._select_inspector_tab = lambda wid, b, tabs, subtab_name=None: ("video_speed", cur_nodes(), {"inspector_min_x": 850})  # type: ignore[method-assign]
        bridge.observe = lambda wid: {"ok": True, "data": {"snapshot": {"tree": {"children": cur_nodes()}}}}  # type: ignore[method-assign]
        res_same = bridge.set_speed(2.0, tone_change=False)
        self.assertFalse(res_same["tone_change"]["clicked"])
        self.assertEqual(clicks, [])

        # Also test non-idempotent pre-check in set_speed: unreadable checkbox aborts BEFORE speed spinbox write!
        speed_writes: list[float] = []
        bridge._write_spinbox_xy = lambda x, y, v: (speed_writes.append(float(v)), {"written": str(v)})[1]  # type: ignore[method-assign]
        bridge._select_inspector_tab = lambda wid, b, tabs, subtab_name=None: (  # type: ignore[method-assign]
            "video_speed",
            unreadable_nodes,
            {"inspector_min_x": 850},
        )
        bridge.observe = lambda wid: {"ok": True, "data": {"snapshot": {"tree": {"children": unreadable_nodes}}}}  # type: ignore[method-assign]
        with self.assertRaises(NotImplementedError):
            bridge.set_speed(2.0, tone_change=False)
        self.assertEqual(speed_writes, [], "Must NOT write speed before checking tone_change readability")

        # Restore readable cur_nodes() & _write_spinbox_xy mock before res_flip
        bridge._select_inspector_tab = lambda wid, b, tabs, subtab_name=None: ("video_speed", cur_nodes(), {"inspector_min_x": 850})  # type: ignore[method-assign]
        bridge.observe = lambda wid: {"ok": True, "data": {"snapshot": {"tree": {"children": cur_nodes()}}}}  # type: ignore[method-assign]
        bridge._write_spinbox_xy = lambda x, y, v: {"before": "1.0x", "written": "2.0x", "after": "2.0x"}  # type: ignore[method-assign]

        # Mismatched state -> clicks once and verifies flipped state
        bridge.mouse_click = lambda x, y, count=1: (clicks.append((x, y)), tc_state.__setitem__("val", 1))  # type: ignore[method-assign]
        res_flip = bridge.set_speed(2.0, tone_change=True)
        self.assertTrue(res_flip["tone_change"]["clicked"])
        self.assertEqual(len(clicks), 1)

        # Mutating GUI command (mouse-click) returning TIMEOUT must NEVER auto-retry
        import jianying_mcp.bridge as bridge_mod
        ad_calls = {"n": 0}
        orig_sub_run = bridge_mod.subprocess.run
        bridge_mod.subprocess.run = lambda *a, **kw: (  # type: ignore[assignment]
            ad_calls.__setitem__("n", ad_calls["n"] + 1),
            subprocess.CompletedProcess([], 0, '{"ok": false, "error": {"code": "TIMEOUT", "message": "TIMEOUT"}}', ""),
        )[1]
        bridge.cfg.agent_desktop = "/bin/echo"
        bridge.guard.quiet_seconds = 0.0
        bridge.dismiss_blocking_modals = lambda: []  # type: ignore[method-assign]
        try:
            with self.assertRaises(RuntimeError):
                bridge._run_ad("mouse-click", "--headed", "--xy", "10,10")
            self.assertEqual(ad_calls["n"], 1, "Mutating GUI _run_ad must never retry on TIMEOUT")
        finally:
            bridge_mod.subprocess.run = orig_sub_run  # type: ignore[assignment]

    def test_idle_guard_precision_and_no_blind_non_idempotent_replay(self) -> None:
        import jianying_mcp.idle_guard as ig_mod
        now = {"t": 100.0}
        idle = {"any": 20.0, "hid": 20.0, "scroll": 20.0}
        guard = IdleYieldGuard(quiet_seconds=10.0)
        guard.get_cursor_pos = lambda: (100.0, 100.0)  # type: ignore[method-assign]
        guard.get_idle = lambda s, et: idle["scroll"] if et == guard.K_SCROLL_WHEEL else idle["any"]  # type: ignore[method-assign]
        guard.active = True

        orig_mono = ig_mod.time.monotonic
        ig_mod.time.monotonic = lambda: now["t"]  # type: ignore[assignment]
        try:
            idle["any"] = 0.0
            idle["hid"] = 0.0
            guard.end_ai_action()

            # Check keypress 5ms after AI end at 10ms, 40ms, 500ms, 1000ms (no blind window!)
            for check_dt in (0.010, 0.040, 0.500, 1.000):
                guard.active = True
                now["t"] = 100.0
                idle["any"] = 0.0
                idle["scroll"] = 10.0
                guard.end_ai_action()
                now["t"] = 100.0 + check_dt
                idle["any"] = check_dt - 0.005
                idle["scroll"] = 10.0 + check_dt
                with self.assertRaises(UserTouchYield):
                    guard.check_or_yield()

            # Check scroll 5ms after AI end at 10ms, 40ms, 500ms, 1000ms
            for check_dt in (0.010, 0.040, 0.500, 1.000):
                guard.active = True
                now["t"] = 100.0
                idle["any"] = 0.0
                idle["scroll"] = 10.0
                guard.end_ai_action()
                now["t"] = 100.0 + check_dt
                idle["any"] = check_dt
                idle["scroll"] = check_dt - 0.005
                with self.assertRaises(UserTouchYield):
                    guard.check_or_yield()

            # Normal silence (idle & scroll both advance 1:1 with wall clock) does not false-positive
            guard.active = True
            idle["any"] = 0.01
            idle["scroll"] = 20.0
            now["t"] = 100.0
            guard.end_ai_action()
            now["t"] = 101.00
            idle["any"] = 1.01
            idle["scroll"] = 21.00
            guard.check_or_yield()
        finally:
            ig_mod.time.monotonic = orig_mono  # type: ignore[assignment]

        # Nested commit scopes: inner run_with_idle_resume must NOT erase outer committed flag
        calls = {"n": 0}
        guard2 = IdleYieldGuard(quiet_seconds=0.1)
        guard2.get_any_idle = lambda: 20.0  # type: ignore[method-assign]
        guard2.get_hid_idle = lambda: 20.0  # type: ignore[method-assign]
        guard2.get_scroll_idle = lambda: 20.0  # type: ignore[method-assign]
        guard2.get_cursor_pos = lambda: (100.0, 100.0)  # type: ignore[method-assign]

        def outer_mutating() -> None:
            calls["n"] += 1
            guard2.mark_committed("outer_edit")
            run_with_idle_resume("inner_idempotent_read", lambda: "ok", guard=guard2, idempotent=True)
            raise UserTouchYield("mouse_moved_after_nested_read")

        with self.assertRaises(UserTouchYieldAfterCommit):
            run_with_idle_resume("outer_non_idem", outer_mutating, guard=guard2, idempotent=False)
        self.assertEqual(calls["n"], 1, "Outer non-idempotent op must NEVER replay after nested run_with_idle_resume")
        self.assertTrue(guard2.yield_events[-1]["aborted_after_commit"])
        self.assertFalse(guard2.yield_events[-1]["resumed"])

        # Pre-call interruption between separate MCP calls (g.active=True before fn starts) MUST wait & auto-resume
        between_state = {"idle": 0.2, "calls": 0}
        guard_between = IdleYieldGuard(quiet_seconds=0.1)
        guard_between.active = True
        guard_between.last_ai_end_mono = 1000.0
        guard_between.idle_at_ai_end = 10.0
        guard_between.hid_idle_at_ai_end = 10.0
        guard_between.scroll_idle_at_ai_end = 10.0
        guard_between.get_cursor_pos = lambda: (100.0, 100.0)  # type: ignore[method-assign]
        guard_between.get_scroll_idle = lambda: 20.0  # type: ignore[method-assign]
        guard_between.get_hid_idle = lambda: between_state["idle"]  # type: ignore[method-assign]
        guard_between.get_any_idle = lambda: between_state["idle"]  # type: ignore[method-assign]

        def _pre_call_fn() -> str:
            between_state["calls"] += 1
            return "resumed_ok"

        def _flip_idle(_exc: UserTouchYield) -> None:
            between_state["idle"] = 5.0

        res_between = run_with_idle_resume(
            "between_calls_step",
            _pre_call_fn,
            guard=guard_between,
            on_yield=_flip_idle,
            idempotent=False,
        )
        self.assertEqual(res_between, "resumed_ok")
        self.assertEqual(between_state["calls"], 1)
        self.assertTrue(guard_between.yield_events[-1]["resumed"])
        self.assertFalse(guard_between.yield_events[-1]["aborted_after_commit"])

        # Cross-channel input during synchronous GUI call (keypress 5ms before pointer call ends -> NOT absorbed!)
        now_call = {"t": 200.0}
        chan = {"key": 20.0, "scroll": 20.0, "hid": 20.0, "any": 20.0}
        guard3 = IdleYieldGuard(quiet_seconds=10.0)
        guard3.active = True
        guard3.get_cursor_pos = lambda: (100.0, 100.0)  # type: ignore[method-assign]
        guard3.get_key_idle = lambda: chan["key"]  # type: ignore[method-assign]
        guard3.get_scroll_idle = lambda: chan["scroll"]  # type: ignore[method-assign]
        guard3.get_hid_idle = lambda: chan["hid"]  # type: ignore[method-assign]
        guard3.get_any_idle = lambda: chan["any"]  # type: ignore[method-assign]
        ig_mod.time.monotonic = lambda: now_call["t"]  # type: ignore[assignment]
        try:
            guard3.end_ai_action()
            now_call["t"] = 200.10
            chan["key"] = 20.10
            chan["scroll"] = 20.10
            chan["hid"] = 20.10
            chan["any"] = 20.10
            guard3.begin_ai_action("pointer")
            # Simulate pointer click resetting hid/any + human keypress 5ms before synchronous call returns
            now_call["t"] = 200.30
            chan["key"] = 0.005
            chan["hid"] = 0.015
            chan["any"] = 0.005
            chan["scroll"] = 20.30
            with self.assertRaises(UserTouchYield):
                guard3.end_ai_action("pointer")
        finally:
            ig_mod.time.monotonic = orig_mono  # type: ignore[assignment]


class DualReportAndGuardTests(unittest.TestCase):
    def test_dual_report_opens_only_human_report_and_scrubs_paths(self) -> None:
        import jianying_mcp.report as report_mod

        ledger = ReportSessionLedger()
        ledger.reset(project_title="演示短片", theme="科技快剪", aspect_ratio="16:9 横屏")
        ledger.record_media_selection(
            source_path="/Users/sample_operator/Movies/shot01.mp4",
            source_start_s=2.0,
            source_end_s=7.0,
            timeline_start_s=0.0,
            timeline_end_s=5.0,
            reason="主体居中、画质清晰",
        )
        ledger.record_operation(
            "jianying_apply_panel_card",
            {"tab": "转场", "card_name": "丝滑转场"},
            {"ok": True, "placement": "镜头1-2之间"},
            duration_ms=420.5,
        )
        ledger.record_operation(
            "jianying_apply_panel_card",
            {"tab": "特效", "card_name": "PaidCard"},
            {"ok": False, "aborted_vip_interlock": True, "reason": "VIP"},
            status="aborted",
            error="VIP",
            duration_ms=30.0,
        )
        ledger.record_operation(
            "jianying_set_color_adjust",
            {"params": {"contrast": 8, "saturation": 10}},
            {"ok": True, "auto_enabled": True},
            duration_ms=180.0,
        )
        ledger.record_operation(
            "jianying_set_visual_properties",
            {"canvas_ratio": "16:9", "opacity": 90, "mirror": False},
            {"ok": True},
            duration_ms=120.0,
        )
        ledger.record_operation(
            "jianying_set_transform",
            {"scale": 108, "pos_x": 0, "pos_y": -10, "rotate": 0},
            {"ok": True},
            duration_ms=110.0,
        )
        ledger.record_operation(
            "jianying_export",
            {"title": "demo_out", "dest_dir": "/Volumes/EXT_STORE/Exports", "sharpness": "1080p", "fmt": "mp4"},
            {"ok": True, "exported_path": "/Users/sample_operator/Movies/demo_out.mp4"},
            duration_ms=2500.0,
        )

        # Normalized builder clip ledger check (single top-level source_path + omitted end_s -> non-negative ranges)
        ledger_fcpx = ReportSessionLedger()
        ledger_fcpx.reset(project_title="BuilderNorm")
        ledger_fcpx.record_operation(
            "jianying_build_fcpxml",
            {"output_path": "/tmp/o.fcpxml", "source_path": "/Users/sample_operator/clips/shot.mp4", "clips": [{"start_s": 2.0}]},
            {
                "ok": True,
                "fps": 30,
                "total_frames": 240,
                "total_duration_s": 8.0,
                "clips": [
                    {
                        "name": "Clip-01",
                        "source_path": "/Users/sample_operator/clips/shot.mp4",
                        "offset_s": 0.0,
                        "start_s": 2.0,
                        "duration_s": 8.0,
                    }
                ],
            },
            duration_ms=50.0,
        )
        fcpx_data = ledger_fcpx.build_report_data()
        self.assertEqual(fcpx_data["media_selections"][0]["source_start_s"], 2.0)
        self.assertEqual(fcpx_data["media_selections"][0]["source_end_s"], 10.0)
        self.assertEqual(fcpx_data["media_selections"][0]["timeline_end_s"], 8.0)

        # Anonymizer edge cases: spaced usernames, encoded file:// URIs, key collision disambiguation, short username "on"
        orig_user = os.environ.get("USER")
        os.environ["USER"] = "on"
        try:
            scrubbed_map = anonymize_value({
                "root_user": "/Users/alice",
                "spaced_user": "/Users/Alice Smith/Private Project/clip.mp4",
                "inline_spaced_root_punct": "账户目录 /Users/Alice Smith，请核对",
                "inline_spaced_root_cjk": "账户目录 /Users/Alice Smith 请核对",
                "inline_spaced_vol": "Volume /Volumes/Team Drive，已挂载",
                "inline_cjk_spaced_user": "请检查 /Users/张 三，请核对",
                "inline_mixed_spaced_user": "请检查 /Users/Alice 张，请核对",
                "inline_mixed_spaced_user_prose": "请检查 /Users/Alice 张 请核对",
                "inline_cjk_spaced_vol": "请检查 /Volumes/团队 资料盘，已挂载",
                "inline_cjk_spaced_vol_prose": "请检查 /Volumes/团队 资料盘 已挂载",
                "inline_surname_yu": "请检查 /Users/Alice 于，请核对",
                "encoded_uri": "file:///Users/Alice%20Smith/Private/clip.mp4",
                "root_vol": "/Volumes/My Drive",
                "sub_vol": "/Volumes/My Drive/Session Alpha/clip 01.mp4",
                "home_lin": "/home/bob/work/a.py",
                "smb_root": "smb://nas.local/share",
                "unc_sub": "\\\\server\\share\\folder\\clip.mp4",
                "uri_file": "file:///Users/alice",
                "/Users/alice/a.mp4": 1,
                "/Users/bob/a.mp4": 2,
                "/Users/alice/key_shot.mp4": "action on button condition",
            })
        finally:
            if orig_user is None:
                os.environ.pop("USER", None)
            else:
                os.environ["USER"] = orig_user

        self.assertEqual(scrubbed_map["root_user"], "[LOCAL_WORKSPACE]")
        self.assertEqual(scrubbed_map["spaced_user"], "[LOCAL_WORKSPACE]/clip.mp4")
        self.assertEqual(scrubbed_map["inline_spaced_root_punct"], "账户目录 [LOCAL_WORKSPACE]，请核对")
        self.assertEqual(scrubbed_map["inline_spaced_root_cjk"], "账户目录 [LOCAL_WORKSPACE] 请核对")
        self.assertEqual(scrubbed_map["inline_spaced_vol"], "Volume [EXTERNAL_MEDIA]，已挂载")
        self.assertEqual(scrubbed_map["inline_cjk_spaced_user"], "请检查 [LOCAL_WORKSPACE]，请核对")
        self.assertEqual(scrubbed_map["inline_mixed_spaced_user"], "请检查 [LOCAL_WORKSPACE]，请核对")
        self.assertEqual(scrubbed_map["inline_mixed_spaced_user_prose"], "请检查 [LOCAL_WORKSPACE] 请核对")
        self.assertEqual(scrubbed_map["inline_cjk_spaced_vol"], "请检查 [EXTERNAL_MEDIA]，已挂载")
        self.assertEqual(scrubbed_map["inline_cjk_spaced_vol_prose"], "请检查 [EXTERNAL_MEDIA] 已挂载")
        self.assertEqual(scrubbed_map["inline_surname_yu"], "请检查 [LOCAL_WORKSPACE]，请核对")
        self.assertEqual(scrubbed_map["encoded_uri"], "file://[LOCAL_WORKSPACE]/clip.mp4")
        self.assertEqual(scrubbed_map["root_vol"], "[EXTERNAL_MEDIA]")
        self.assertEqual(scrubbed_map["sub_vol"], "[EXTERNAL_MEDIA]/clip 01.mp4")
        self.assertEqual(scrubbed_map["home_lin"], "[LOCAL_WORKSPACE]/a.py")
        self.assertEqual(scrubbed_map["smb_root"], "[NETWORK_SHARE]")
        self.assertEqual(scrubbed_map["unc_sub"], "[NETWORK_SHARE]/clip.mp4")
        self.assertEqual(scrubbed_map["uri_file"], "file://[LOCAL_WORKSPACE]")
        self.assertEqual(scrubbed_map["[LOCAL_WORKSPACE]/a.mp4"], 1)
        self.assertEqual(scrubbed_map["[LOCAL_WORKSPACE]/a.mp4#2"], 2)
        self.assertEqual(scrubbed_map["[LOCAL_WORKSPACE]/key_shot.mp4"], "action on button condition")

        # Empty ledger & unexported ledger (even with overrides.export_path) must never claim "全部步骤...均已自动完成"
        empty_ledger = ReportSessionLedger()
        empty_ledger.reset(project_title="Empty")
        empty_advice = " ".join(empty_ledger.build_report_data()["anomalies_and_advice"]["manual_review_suggestions"])
        self.assertNotIn("全部步骤", empty_advice)

        split_only = ReportSessionLedger()
        split_only.reset(project_title="NoExport")
        split_only.record_operation("jianying_timeline_command", {"cmd": "split"}, {"ok": True})
        no_export_advice = " ".join(
            split_only.build_report_data(overrides={"export_path": "/tmp/nonexistent.mp4"})["anomalies_and_advice"]["manual_review_suggestions"]
        )
        self.assertNotIn("全部步骤", no_export_advice)

        # Post-commit abort yield must NOT falsely claim "静默后恢复"
        abort_ledger = ReportSessionLedger()
        abort_ledger.reset(project_title="AbortAfterCommit")
        abort_ledger.record_operation(
            "jianying_apply_panel_card",
            {"tab": "转场", "card_name": "丝滑转场"},
            status="error",
            error="UserTouchYieldAfterCommit: refusing automatic replay",
        )
        abort_advice = " ".join(
            abort_ledger.build_report_data(
                yield_events=[{"step": "mcp:apply_panel_card", "reason": "key", "aborted_after_commit": True, "resumed": False, "outcome": "aborted_after_commit", "timestamp": "21:05:00"}]
            )["anomalies_and_advice"]["manual_review_suggestions"]
        )
        self.assertIn("立即停手中止", abort_advice)
        self.assertNotIn("静默后恢复", abort_advice)

        # Uncataloged card must report unknown / unverified rather than free + no hazard
        uncat_ledger = ReportSessionLedger()
        uncat_ledger.reset(project_title="Uncataloged")
        uncat_ledger.record_operation(
            "jianying_apply_panel_card",
            {"tab": "特效", "card_name": "CustomUnlistedEffect"},
            {"ok": True},
        )
        uncat_ledger.record_operation("jianying_timeline_command", {"cmd": "split"}, {"ok": True})
        uncat_data = uncat_ledger.build_report_data()
        self.assertEqual(uncat_data["effects_and_packaging"]["effects"][0]["entitlement"], "unknown")
        self.assertIn("未核实", uncat_data["effects_and_packaging"]["effects"][0]["hazard"])
        self.assertIn("分割片段", uncat_data["operations"][1]["summary_zh"])
        self.assertNotIn("split", uncat_data["operations"][1]["summary_zh"])
        uncat_md = report_mod.render_human_markdown(uncat_data)
        self.assertIn("未知／未核实", uncat_md)
        self.assertNotIn("零积分免费", uncat_md)

        opened_cmds: list[list[str]] = []
        orig_run = report_mod.subprocess.run

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            opened_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        report_mod.subprocess.run = fake_run  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                res = generate_dual_report(
                    ledger,
                    output_dir=tmpdir,
                    stem="demo_edit",
                    yield_events=[{"step": "mcp:export", "reason": "mouse_moved", "timestamp": "21:05:00"}],
                    overrides={"project_title": "<script>alert(1)</script>"},
                    open_human_report=True,
                    anonymize_paths=True,
                )
                self.assertEqual(len(opened_cmds), 1)
                self.assertEqual(opened_cmds[0][0], "/usr/bin/open")
                self.assertTrue(opened_cmds[0][1].endswith("_report.html"))
                self.assertFalse(opened_cmds[0][1].endswith("_report.json"))
                self.assertFalse(res["opened_machine_json"])
                self.assertTrue(res["opened_human_report"])

                md_txt = pathlib.Path(res["human_markdown_path"]).read_text(encoding="utf-8")
                html_txt = pathlib.Path(res["human_html_path"]).read_text(encoding="utf-8")
                json_txt = pathlib.Path(res["machine_json_path"]).read_text(encoding="utf-8")

                for section_heading in ("一、成片概览", "二、素材选用清单", "三、操作执行流水", "四、效果与包装明细", "五、异常、避坑与人工建议"):
                    self.assertIn(section_heading, md_txt)
                    self.assertIn(section_heading, html_txt)

                self.assertNotIn("<script>alert(1)</script>", html_txt)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_txt)
                self.assertNotIn("scale=", md_txt)
                self.assertNotIn("pos_x=", md_txt)
                self.assertIn("缩放构图第 1 次", html_txt)
                self.assertIn("画幅与显示属性第 1 次", html_txt)
                self.assertNotIn("全部步骤自动完成", md_txt)
                self.assertIn("demo_out.mp4", html_txt)
                parsed_json = json.loads(json_txt)
                self.assertEqual(parsed_json["effects_and_packaging"]["transitions"][0]["card_id"], "T002")
                self.assertEqual(parsed_json["effects_and_packaging"]["transitions"][0]["subtitle_safety"], "safe")
                self.assertEqual(len(parsed_json["anomalies_and_advice"]["skipped_paid_items"]), 1)
                self.assertIn("width=device-width", html_txt)
                for combined in (md_txt, html_txt, json_txt):
                    self.assertNotIn("sample_operator", combined)
                    self.assertNotIn("EXT_STORE", combined)

                # Simulate /usr/bin/open failure -> opened_human_report=False
                report_mod.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "denied")  # type: ignore[assignment]
                res_open_fail = generate_dual_report(ledger, output_dir=tmpdir, stem="demo_open_fail", open_human_report=True)
                self.assertFalse(res_open_fail["opened_human_report"])
                self.assertIn("denied", res_open_fail["open_error"])
        finally:
            report_mod.subprocess.run = orig_run  # type: ignore[assignment]

    def test_style_subtitles_apply_all_false_raises_not_implemented(self) -> None:
        bridge = JianyingBridge(cfg=get_config())
        with self.assertRaises(NotImplementedError):
            bridge.style_subtitles(font_size=8, apply_all=False)

    def test_bridge_osascript_cross_channel_and_mixed_yield_counts(self) -> None:
        import jianying_mcp.bridge as bridge_mod
        import jianying_mcp.idle_guard as guard_mod
        import jianying_mcp.report as report_mod
        from jianying_mcp.report import ReportSessionLedger, generate_dual_report

        bridge = JianyingBridge(cfg=get_config())
        guard = bridge.guard
        now = [200.0]
        cursor = [(100.0, 200.0)]
        hid_idle = [20.0]
        key_idle = [20.0]
        scroll_idle = [20.0]

        orig_monotonic = guard_mod.time.monotonic
        orig_run = bridge_mod.subprocess.run
        orig_get_any = guard.get_any_idle
        orig_get_hid = guard.get_hid_idle
        orig_get_key = guard.get_key_idle
        orig_get_scroll = guard.get_scroll_idle
        orig_get_cursor = guard.get_cursor_pos

        guard_mod.time.monotonic = lambda: now[0]  # type: ignore[assignment]
        guard.get_any_idle = lambda: min(hid_idle[0], key_idle[0], scroll_idle[0])  # type: ignore[method-assign]
        guard.get_hid_idle = lambda: hid_idle[0]  # type: ignore[method-assign]
        guard.get_key_idle = lambda: key_idle[0]  # type: ignore[method-assign]
        guard.get_scroll_idle = lambda: scroll_idle[0]  # type: ignore[method-assign]
        guard.get_cursor_pos = lambda: cursor[0]  # type: ignore[method-assign]

        try:
            # 1) key code 36 auto-classified as keyboard: 5ms AI keypress is allowed, concurrent cursor drift still yields
            def fake_key_plus_cursor(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                now[0] += 0.03
                hid_idle[0] = 0.005
                key_idle[0] = 0.005
                cursor[0] = (148.0, 200.0)
                return subprocess.CompletedProcess([], 0, "", "")

            bridge_mod.subprocess.run = fake_key_plus_cursor  # type: ignore[assignment]
            with self.assertRaises(UserTouchYield):
                bridge._osascript('tell application "System Events" to key code 36', mutate=True)

            # Reset guard state for next call
            guard.active = False
            cursor[0] = (148.0, 200.0)
            hid_idle[0] = 20.0
            key_idle[0] = 20.0
            scroll_idle[0] = 20.0

            # 2) activate auto-classified as non_input: 5ms physical keypress right before return MUST raise UserTouchYield
            def fake_activate_plus_key(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                now[0] += 0.05
                hid_idle[0] = 0.005
                key_idle[0] = 0.005
                return subprocess.CompletedProcess([], 0, "", "")

            bridge_mod.subprocess.run = fake_activate_plus_key  # type: ignore[assignment]
            with self.assertRaises(UserTouchYield):
                bridge._osascript(f'tell application "{bridge.cfg.process_name}" to activate', mutate=True)

            # 3) click menu item auto-classified as non_input: 5ms physical keypress also triggers UserTouchYield
            guard.active = False
            hid_idle[0] = 20.0
            key_idle[0] = 20.0
            with self.assertRaises(UserTouchYield):
                bridge._osascript(
                    f'tell application "System Events" to tell process "{bridge.cfg.process_name}" to click menu item "返回首页" of menu 1',
                    mutate=True,
                )
        finally:
            guard_mod.time.monotonic = orig_monotonic  # type: ignore[assignment]
            bridge_mod.subprocess.run = orig_run  # type: ignore[assignment]
            guard.get_any_idle = orig_get_any  # type: ignore[method-assign]
            guard.get_hid_idle = orig_get_hid  # type: ignore[method-assign]
            guard.get_key_idle = orig_get_key  # type: ignore[method-assign]
            guard.get_scroll_idle = orig_get_scroll  # type: ignore[method-assign]
            guard.get_cursor_pos = orig_get_cursor  # type: ignore[method-assign]

        # 4) Mixed yield breakdown: 2 resumed + 1 aborted (and 1 resumed + 2 aborted) must never subtract n_abort twice
        ledger = ReportSessionLedger()
        ledger.reset(project_title="MixedYieldDemo")
        ledger.record_operation(
            "jianying_export",
            {"title": "MixedYieldDemo"},
            {"ok": False, "error": "UserTouchYieldAfterCommit: interrupted after export confirm"},
            status="aborted",
        )
        orig_rep_run = report_mod.subprocess.run
        report_mod.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "")  # type: ignore[assignment]
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                res_2_1 = generate_dual_report(
                    ledger,
                    output_dir=tmpdir,
                    stem="mixed_2_1",
                    open_human_report=False,
                    yield_events=[
                        {"step": "mcp:apply_1", "reason": "mouse_moved", "resumed": True, "aborted_after_commit": False, "outcome": "resumed", "timestamp": "21:01:00"},
                        {"step": "mcp:apply_2", "reason": "hid_active", "resumed": True, "aborted_after_commit": False, "outcome": "resumed", "timestamp": "21:02:00"},
                        {"step": "mcp:export", "reason": "key_pressed", "resumed": False, "aborted_after_commit": True, "outcome": "aborted_after_commit", "timestamp": "21:03:00"},
                    ],
                )
                md_2_1 = pathlib.Path(res_2_1["human_markdown_path"]).read_text(encoding="utf-8")
                self.assertIn("执行期间共检测到 3 次键鼠物理介入：其中 2 次在静默后恢复，另有 1 次因发生于不可逆操作提交后", md_2_1)
                self.assertNotIn("其中 1 次在静默后恢复", md_2_1)

                ledger_1_2 = ReportSessionLedger()
                ledger_1_2.reset(project_title="MixedYield12")
                ledger_1_2.record_operation(
                    "jianying_apply_panel_card",
                    {"tab": "转场", "card_name": "闪黑"},
                    {"ok": False, "error": "UserTouchYieldAfterCommit: refusing automatic replay"},
                    status="aborted",
                )
                ledger_1_2.record_operation(
                    "jianying_export",
                    {"title": "MixedYield12"},
                    {"ok": False, "error": "UserTouchYieldAfterCommit: interrupted after export confirm"},
                    status="aborted",
                )
                res_1_2 = generate_dual_report(
                    ledger_1_2,
                    output_dir=tmpdir,
                    stem="mixed_1_2",
                    open_human_report=False,
                    yield_events=[
                        {"step": "mcp:apply_1", "reason": "mouse_moved", "resumed": True, "aborted_after_commit": False, "outcome": "resumed", "timestamp": "21:01:00"},
                        {"step": "mcp:card_commit", "reason": "key_pressed", "resumed": False, "aborted_after_commit": True, "outcome": "aborted_after_commit", "timestamp": "21:02:00"},
                        {"step": "mcp:export", "reason": "mouse_moved", "resumed": False, "aborted_after_commit": True, "outcome": "aborted_after_commit", "timestamp": "21:03:00"},
                    ],
                )
                md_1_2 = pathlib.Path(res_1_2["human_markdown_path"]).read_text(encoding="utf-8")
                self.assertIn("执行期间共检测到 3 次键鼠物理介入：其中 1 次在静默后恢复，另有 2 次因发生于不可逆操作提交后", md_1_2)
        finally:
            report_mod.subprocess.run = orig_rep_run  # type: ignore[assignment]

    def test_import_media_and_srt_add_to_timeline_unpack_three_tuple(self) -> None:
        bridge = JianyingBridge(cfg=get_config())
        win_bounds = {"x": 0.0, "y": 0.0, "width": 1440.0, "height": 900.0}
        card_bounds = {"x": 180.0, "y": 200.0, "width": 120.0, "height": 80.0}

        media_snap = {
            "tree": {
                "name": "Root",
                "children": [
                    {
                        "name": "material.library.item.0.demo_clip.mp4",
                        "role": "group",
                        "bounds": card_bounds,
                    }
                ],
            }
        }
        srt_snap = {
            "tree": {
                "name": "Root",
                "children": [
                    {
                        "name": "EffectItemView:demo_captions.srt",
                        "role": "group",
                        "bounds": card_bounds,
                    }
                ],
            }
        }

        srt_snap["tree"]["children"].append({"name": "MainTimeLineRoot"})
        bridge.get_main_window = lambda: ("win-1", win_bounds)
        bridge.get_blocking_modals_ax = lambda: []
        bridge.list_jy_windows = lambda: [{'id':'win-1','title':'Editor','bounds':win_bounds}]
        bridge.switch_tab = lambda *a, **kw: {"tab": a[0], "tree_main": []}  # type: ignore[method-assign]
        bridge.select_sub_tree = lambda *a, **kw: {"sub": a}  # type: ignore[method-assign]
        bridge.select_tree = lambda *a, **kw: {"tree": a}  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda *a, **kw: None  # type: ignore[method-assign]
        bridge.hover = lambda *a, **kw: {"ok": True}  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]

        clicks: list[tuple[float, float]] = []

        def fake_mouse_click(x: float, y: float, **kwargs: object) -> dict[str, object]:
            clicks.append((x, y))
            return {"ok": True, "x": x, "y": y}

        bridge.mouse_click = fake_mouse_click  # type: ignore[method-assign]

        # 1) Real import_media(add_to_timeline=True) + real _click_card_plus
        media_status_calls = [0]
        bridge.ensure_ready = lambda *a, **kw: ("win-1", win_bounds, media_snap, None)  # type: ignore[method-assign]
        bridge.observe = lambda wid: {"data": {"snapshot": media_snap}}  # type: ignore[method-assign]

        def fake_media_status(wid: str, bounds: dict, snap: dict, pane: str = "auto") -> dict:
            media_status_calls[0] += 1
            count = 1 if media_status_calls[0] <= 2 else 2
            return {
                "track_counts": {"Video": count},
                "total_progress": "00:05" if count == 1 else "00:10",
                "current_progress": "00:00",
                "timeline_mode": "single_pane",
            }

        bridge.extract_status = fake_media_status  # type: ignore[method-assign]
        res_media = bridge.import_media("/nonexistent_ci_placeholder/demo_clip.mp4", add_to_timeline=True, pane="single")
        self.assertTrue(res_media["added_to_timeline"])
        self.assertEqual(res_media["clicked_plus"], (290.0, 272.0))
        self.assertFalse(res_media["resumed_after_commit"])
        self.assertEqual(res_media["before_counts"], {"Video": 1})
        self.assertEqual(res_media["after_counts"], {"Video": 2})
        self.assertEqual(res_media["total_progress"], "00:10")
        self.assertEqual(len(clicks), 2)

        # 2) Real import_srt(add_to_timeline=True) + real _click_card_plus
        clicks.clear()
        srt_status_calls = [0]
        bridge.ensure_ready = lambda *a, **kw: ("win-1", win_bounds, srt_snap, None)  # type: ignore[method-assign]
        bridge.observe = lambda wid: {"data": {"snapshot": srt_snap}}  # type: ignore[method-assign]

        def fake_srt_status(wid: str, bounds: dict, snap: dict, pane: str = "auto") -> dict:
            srt_status_calls[0] += 1
            count = 0 if srt_status_calls[0] <= 2 else 1
            return {
                "track_counts": {"MTLSTextP": count},
                "total_progress": "00:05",
                "current_progress": "00:00",
                "timeline_mode": "single_pane",
            }

        bridge.extract_status = fake_srt_status  # type: ignore[method-assign]
        res_srt = bridge.import_srt("/nonexistent_ci_placeholder/demo_captions.srt", add_to_timeline=True, pane="single")
        self.assertTrue(res_srt["added_to_timeline"])
        self.assertEqual(res_srt["clicked_plus"], (290.0, 272.0))
        self.assertFalse(res_srt["resumed_after_commit"])
        self.assertEqual(res_srt["before_counts"], {"MTLSTextP": 0})
        self.assertEqual(res_srt["after_counts"], {"MTLSTextP": 1})
        self.assertEqual(len(clicks), 2)

    def test_select_inspector_tab_retries_after_horizontal_tab_scroll(self) -> None:
        bridge = JianyingBridge(cfg=get_config())
        win_bounds = {"x": 612.0, "y": 44.0, "width": 1440.0, "height": 1180.0}
        bridge.raise_frontmost_window = lambda *a, **kw: None  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]

        snap_edge = {
            "tree": {
                "name": "Root",
                "children": [
                    {"name": "MainTimeLineRoot", "role": "group", "bounds": {"x": 621.0, "y": 701.0, "width": 1422.0, "height": 514.0}},
                    {"name": "video_adjust", "role": "statictext", "bounds": {"x": 1995.0, "y": 81.0, "width": 50.0, "height": 42.0}},
                    {"name": "automation_VESettingPanelSubTabControl:keying", "role": "statictext", "bounds": {"x": 1778.0, "y": 136.0, "width": 84.0, "height": 24.0}},
                ],
            }
        }
        snap_scrolled_still_screen = {
            "tree": {
                "name": "Root",
                "children": [
                    {"name": "MainTimeLineRoot", "role": "group", "bounds": {"x": 621.0, "y": 701.0, "width": 1422.0, "height": 514.0}},
                    {"name": "video_adjust", "role": "statictext", "bounds": {"x": 1890.0, "y": 81.0, "width": 50.0, "height": 42.0}},
                    {"name": "automation_VESettingPanelSubTabControl:keying", "role": "statictext", "bounds": {"x": 1778.0, "y": 136.0, "width": 84.0, "height": 24.0}},
                ],
            }
        }
        snap_adjust_active = {
            "tree": {
                "name": "Root",
                "children": [
                    {"name": "MainTimeLineRoot", "role": "group", "bounds": {"x": 621.0, "y": 701.0, "width": 1422.0, "height": 514.0}},
                    {"name": "video_adjust", "role": "statictext", "bounds": {"x": 1890.0, "y": 81.0, "width": 50.0, "height": 42.0}},
                    {"name": "automation_VESettingPanelSubTabControl:hsl", "role": "statictext", "bounds": {"x": 1761.0, "y": 136.0, "width": 67.0, "height": 24.0}},
                    {"name": "VESettingPanelSubTabControl:基础", "role": "statictext", "bounds": {"x": 1702.0, "y": 140.0, "width": 51.0, "height": 16.0}},
                ],
            }
        }

        clicks: list[tuple[float, float]] = []

        def fake_click(x: float, y: float, **kwargs: object) -> dict[str, object]:
            clicks.append((x, y))
            return {"ok": True, "x": x, "y": y}

        bridge.mouse_click = fake_click  # type: ignore[method-assign]
        snaps = [snap_edge, snap_scrolled_still_screen, snap_scrolled_still_screen, snap_adjust_active, snap_adjust_active]
        idx = [0]

        def fake_observe(wid: str) -> dict[str, object]:
            pos = min(idx[0], len(snaps) - 1)
            idx[0] += 1
            return {"data": {"snapshot": snaps[pos]}}

        bridge.observe = fake_observe  # type: ignore[method-assign]
        chosen, _, _ = bridge._select_inspector_tab("w-1", win_bounds, ("video_adjust",), subtab_name="基础")
        self.assertEqual(chosen, "video_adjust")
        self.assertEqual(len(clicks), 3)
        self.assertLessEqual(clicks[0][0], 2024)
        self.assertEqual(clicks[1], (1915, 102))

    def test_read_spinbox_uses_triple_click_without_global_cmd_a(self) -> None:
        import jianying_mcp.bridge as bridge_mod

        bridge = JianyingBridge(cfg=get_config())
        bridge.raise_frontmost_window = lambda *a, **kw: None  # type: ignore[method-assign]
        bridge.guard.guarded_sleep = lambda sec: None  # type: ignore[method-assign]
        clicks: list[tuple[float, float, int]] = []
        scripts: list[str] = []

        def fake_click(x: float, y: float, count: int = 1) -> None:
            clicks.append((x, y, count))

        bridge.mouse_click = fake_click  # type: ignore[method-assign]
        bridge._osascript = lambda script, mutate=False, action_kind="auto": scripts.append(script)  # type: ignore[method-assign]

        orig_guard = bridge_mod.clipboard_guard
        orig_check_output = bridge_mod.subprocess.check_output

        class _NoopClip:
            def __init__(self, _val: str) -> None:
                pass

            def __enter__(self) -> None:
                return None

            def __exit__(self, *args: object) -> None:
                return None

        bridge_mod.clipboard_guard = _NoopClip  # type: ignore[assignment]
        bridge_mod.subprocess.check_output = lambda *a, **kw: "-12"  # type: ignore[assignment]
        try:
            got = bridge._read_spinbox_xy(1950.0, 436.0)
        finally:
            bridge_mod.clipboard_guard = orig_guard  # type: ignore[assignment]
            bridge_mod.subprocess.check_output = orig_check_output  # type: ignore[assignment]

        self.assertEqual(got, "-12")
        self.assertEqual(clicks, [(1950.0, 436.0, 3)])
        self.assertEqual(len(scripts), 1)
        self.assertIn("key code 8", scripts[0])
        self.assertNotIn("key code 0", scripts[0])

    def test_configure_export_dialog_raises_export_window_and_recovers_toggle(self) -> None:
        bridge = JianyingBridge()
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        raised: list[str | None] = []
        bridge.raise_frontmost_window = lambda w=None: raised.append(w)  # type: ignore[method-assign]

        state = {"video_on": True, "probe_calls": 0, "popup_open": False}
        clicks: list[tuple[float, float]] = []

        def fake_click(x: float, y: float, count: int = 1) -> None:
            clicks.append((x, y))
            if abs(x - 1382.0) <= 5.0 and abs(y - 468.0) <= 5.0:
                state["video_on"] = not state["video_on"]
                state["popup_open"] = False
            elif abs(x - 1548.0) <= 5.0 and abs(y - 539.0) <= 5.0:
                # Simulate initial transient probe failure once before first vgrp toggle.
                state["probe_calls"] += 1
                if state["probe_calls"] >= 3 and state["video_on"]:
                    state["popup_open"] = True
                else:
                    state["popup_open"] = False
            elif abs(x - 1092.0) <= 5.0 and abs(y - 294.0) <= 5.0:
                state["popup_open"] = False

        bridge.mouse_click = fake_click  # type: ignore[method-assign]
        bridge.hover = lambda _x, _y: None  # type: ignore[method-assign]
        bridge._find_dropdown_popups = (  # type: ignore[method-assign]
            lambda: [{"bounds": {"x": 1408.0, "y": 530.0, "width": 280.0, "height": 448.0}}]
            if state["popup_open"]
            else []
        )
        export_win = {
            "name": "导出-demo_project",
            "bounds": {"x": 1012.0, "y": 274.0, "width": 640.0, "height": 720.0},
            "elements": [
                {"description": "automationvideoPanelSettingsGroup", "bounds": {"x": 1372.0, "y": 456.0, "width": 264.0, "height": 282.0}},
                {"description": "automationaudioPanelSettingsGroup", "bounds": {"x": 1372.0, "y": 826.0, "width": 264.0, "height": 98.0}},
                {"description": "ExportSharpnessInput", "bounds": {"x": 1460.0, "y": 528.0, "width": 176.0, "height": 22.0}},
                {"description": "AudioFormatInput", "bounds": {"x": 1460.0, "y": 864.0, "width": 176.0, "height": 22.0}},
            ],
        }
        res = bridge._configure_export_dialog(export_win, sharpness="1080p", audio_only=False)
        self.assertTrue(state["video_on"])
        self.assertTrue(res["applied_toggles"]["video_on"])
        self.assertEqual(res["sharpness"]["desc"], "ExportSharpnessInput")
        self.assertTrue(raised)
        self.assertTrue(all(w == "导出-demo_project" for w in raised), msg=f"unexpected raise targets: {raised}")

    def test_export_blind_avoids_staging_collision_and_handles_post_submit_modals(self) -> None:
        import jianying_mcp.bridge as bridge_mod

        cfg = get_config()
        cfg.allow_paid = False
        cfg.ffprobe = None
        bridge = JianyingBridge(cfg=cfg)
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda _w=None: None  # type: ignore[method-assign]
        bridge._paste_and_commit = lambda commit_return=False: None  # type: ignore[method-assign]
        bridge.dismiss_export_dialogs = lambda: ["closed"]  # type: ignore[method-assign]
        bridge._inspect_post_export_dialogs = Mock(return_value=[])
        bridge.observe = lambda _wid: {"ok": True, "data": {"ref_count": 1}}  # type: ignore[method-assign]
        bridge.ensure_ready = lambda _d=None: (  # type: ignore[method-assign]
            "w1",
            {"x": 0, "y": 0, "width": 1200, "height": 800},
            {"tree": {"children": [{"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1100, "y": 20, "width": 60, "height": 28}}]}},
            [],
        )

        # 1. Staging dir already has `sample/sample.mp4` -> must pick non-colliding export_stem and preserve prior file.
        with tempfile.TemporaryDirectory() as tmpdir:
            sticky_parent = pathlib.Path(tmpdir) / "sticky"
            prior_dir = sticky_parent / "sample"
            prior_dir.mkdir(parents=True)
            prior_file = prior_dir / "sample.mp4"
            prior_file.write_bytes(b"prior-untouched")
            dest_dir = pathlib.Path(tmpdir) / "dest"
            cfg.candidate_export_dirs = [sticky_parent]
            pasted_stems: list[str] = []

            class _FakeClip:
                def __init__(self, val: str) -> None:
                    pasted_stems.append(val)

                def __enter__(self) -> None:
                    return None

                def __exit__(self, *args: object) -> None:
                    return None

            def fake_click(x: float, y: float, count: int = 1) -> None:
                if abs(x - 800.0) <= 2.0 and abs(y - 615.0) <= 2.0 and pasted_stems:
                    stem = pasted_stems[-1]
                    out_sub = sticky_parent / stem
                    out_sub.mkdir(parents=True, exist_ok=True)
                    (out_sub / f"{stem}.mp4").write_bytes(b"fresh-demo-video")
                    (out_sub / f"{stem}.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nok\n", encoding="utf-8")

            bridge.mouse_click = fake_click  # type: ignore[method-assign]
            export_win = {
                "name": "导出-demo",
                "bounds": {"x": 300, "y": 150, "width": 600, "height": 500},
                "elements": [
                    {"name": "", "description": "ExportPathInput", "value": str(prior_dir), "bounds": {"x": 500, "y": 190, "width": 160, "height": 22}},
                    {"name": "ExportFileNameInput", "description": "ExportFileNameInput", "class": "text field", "bounds": {"x": 500, "y": 220, "width": 160, "height": 24}, "value": ""},
                    {"name": "ExportOkBtn", "class": "button", "bounds": {"x": 760, "y": 600, "width": 80, "height": 30}},
                ],
            }
            bridge.get_export_windows_ax = lambda: [export_win]  # type: ignore[method-assign]
            orig_clip = bridge_mod.clipboard_guard
            bridge_mod.clipboard_guard = _FakeClip  # type: ignore[assignment]
            try:
                res_stage = bridge.export_blind("sample", dest_dir, timeout_sec=10)
            finally:
                bridge_mod.clipboard_guard = orig_clip  # type: ignore[assignment]

            self.assertTrue(res_stage["ok"])
            self.assertEqual(len(pasted_stems), 1)
            self.assertNotEqual(pasted_stems[0], "sample")
            self.assertTrue(pasted_stems[0].startswith("sample_mcp_"))
            self.assertEqual(prior_file.read_bytes(), b"prior-untouched")
            self.assertEqual((dest_dir / "sample.mp4").read_bytes(), b"fresh-demo-video")
            self.assertTrue((dest_dir / "sample.srt").is_file())
            self.assertFalse((sticky_parent / pasted_stems[0]).exists())

        # 2. Post-submit VIP alert triggers fast fail-closed abort instead of waiting out timeout_sec.
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_sticky = pathlib.Path(tmpdir) / "clean_sticky"
            empty_sticky.mkdir()
            dest_dir = pathlib.Path(tmpdir) / "dest"
            cfg.candidate_export_dirs = [empty_sticky]
            clicks: list[tuple[float, float]] = []
            bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y))  # type: ignore[method-assign]
            bridge._inspect_post_export_dialogs = lambda: [  # type: ignore[method-assign]
                {"name": "", "text": "开通VIP会员解锁导出", "confirm_xy": [500.0, 400.0], "cancel_xy": [420.0, 400.0]}
            ]
            export_win["elements"][0]["value"] = str(empty_sticky)
            orig_clip = bridge_mod.clipboard_guard
            orig_sleep = bridge_mod.time.sleep
            bridge_mod.clipboard_guard = lambda _v: type("_N", (), {"__enter__": lambda s: None, "__exit__": lambda s, *a: None})()  # type: ignore[assignment]
            bridge_mod.time.sleep = lambda _s: None  # type: ignore[assignment]
            try:
                res_vip = bridge.export_blind("sample", dest_dir, timeout_sec=30)
            finally:
                bridge_mod.clipboard_guard = orig_clip  # type: ignore[assignment]
                bridge_mod.time.sleep = orig_sleep  # type: ignore[assignment]
            self.assertFalse(res_vip["ok"])
            self.assertTrue(res_vip["aborted_vip_interlock"])
            self.assertEqual(res_vip["reason"], "vip_marker_detected_after_export_submit")
            self.assertIn((420.0, 400.0), clicks)

        # 3. Post-submit "文件已存在" alert aborts cleanly when overwrite=False.
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_sticky = pathlib.Path(tmpdir) / "clean_sticky"
            empty_sticky.mkdir()
            dest_dir = pathlib.Path(tmpdir) / "dest"
            cfg.candidate_export_dirs = [empty_sticky]
            clicks = []
            bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y))  # type: ignore[method-assign]
            bridge._inspect_post_export_dialogs = lambda: [  # type: ignore[method-assign]
                {"name": "", "text": "文件已存在 是否覆盖", "confirm_xy": [510.0, 410.0], "cancel_xy": [410.0, 410.0]}
            ]
            export_win["elements"][0]["value"] = str(empty_sticky)
            orig_clip = bridge_mod.clipboard_guard
            orig_sleep = bridge_mod.time.sleep
            bridge_mod.clipboard_guard = lambda _v: type("_N", (), {"__enter__": lambda s: None, "__exit__": lambda s, *a: None})()  # type: ignore[assignment]
            bridge_mod.time.sleep = lambda _s: None  # type: ignore[assignment]
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    bridge.export_blind("sample", dest_dir, timeout_sec=30, overwrite=False)
            finally:
                bridge_mod.clipboard_guard = orig_clip  # type: ignore[assignment]
                bridge_mod.time.sleep = orig_sleep  # type: ignore[assignment]
            self.assertIn("already exists", str(ctx.exception))
            self.assertIn((410.0, 410.0), clicks)

    def test_restore_export_defaults_retries_open_dialog(self) -> None:
        bridge = JianyingBridge()
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        raised: list[str | None] = []
        bridge.raise_frontmost_window = lambda w=None: raised.append(w)  # type: ignore[method-assign]
        bridge.ensure_ready = lambda: (  # type: ignore[method-assign]
            "w1",
            {"x": 0, "y": 0, "width": 1200, "height": 800},
            {"tree": {"children": [{"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1100, "y": 20, "width": 60, "height": 28}}]}},
            [],
        )
        clicks: list[tuple[float, float]] = []
        bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y))  # type: ignore[method-assign]
        # First click's 3 poll checks return [], second click's first poll check returns ExportDialog.
        responses = iter([[], [], [], [{"name": "导出-demo", "bounds": {"x": 0, "y": 0, "width": 640, "height": 720}, "elements": [{"name": "x"}]}]])
        bridge.get_export_windows_ax = lambda: next(responses, [])  # type: ignore[method-assign]
        configured: list[dict[str, object]] = []
        bridge._configure_export_dialog = lambda win, **kw: configured.append(kw) or {"sharpness": "1080p"}  # type: ignore[method-assign]
        bridge.dismiss_export_dialogs = lambda: ["closed"]  # type: ignore[method-assign]

        res = bridge.restore_export_defaults()
        self.assertTrue(res["restored"])
        self.assertEqual(len(clicks), 2)
        self.assertEqual(len(raised), 2)
        self.assertEqual(configured[0]["sharpness"], "1080P")
        self.assertEqual(configured[0]["fps"], 30)
        self.assertEqual(configured[0]["fmt"], "MP4")
        self.assertFalse(configured[0]["audio_only"])

    def test_export_blind_overwrite_false_blocks_existing_dest_without_overwriting(self) -> None:
        import jianying_mcp.bridge as bridge_mod

        cfg = get_config()
        cfg.allow_paid = False
        cfg.ffprobe = None
        bridge = JianyingBridge(cfg=cfg)
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda _w=None: None  # type: ignore[method-assign]
        bridge._paste_and_commit = lambda commit_return=False, select_all=True: None  # type: ignore[method-assign]
        bridge.dismiss_export_dialogs = lambda: []  # type: ignore[method-assign]
        bridge._inspect_post_export_dialogs = lambda: []  # type: ignore[method-assign]
        bridge.ensure_ready = lambda _d=None: (  # type: ignore[method-assign]
            "w1",
            {"x": 0, "y": 0, "width": 1200, "height": 800},
            {"tree": {"children": [{"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1100, "y": 20, "width": 60, "height": 28}}]}},
            [],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            sticky = pathlib.Path(tmpdir) / "sticky"
            dest_dir = pathlib.Path(tmpdir) / "dest"
            sticky.mkdir()
            dest_dir.mkdir()
            existing_mp4 = dest_dir / "sample.mp4"
            existing_mp4.write_bytes(b"original-video-must-stay")
            cfg.candidate_export_dirs = [sticky]
            bridge.mouse_click = lambda _x, _y, count=1: None  # type: ignore[method-assign]
            bridge.get_export_windows_ax = lambda: [  # type: ignore[method-assign]
                {
                    "name": "导出-demo",
                    "bounds": {"x": 300, "y": 150, "width": 600, "height": 500},
                    "elements": [
                        {"name": "", "description": "ExportPathInput", "value": str(sticky), "bounds": {"x": 500, "y": 190, "width": 160, "height": 22}},
                        {"name": "ExportFileNameInput", "description": "ExportFileNameInput", "class": "text field", "bounds": {"x": 500, "y": 220, "width": 160, "height": 24}, "value": ""},
                        {"name": "ExportOkBtn", "class": "button", "bounds": {"x": 760, "y": 600, "width": 80, "height": 30}},
                    ],
                }
            ]
            with self.assertRaises(RuntimeError) as ctx:
                bridge.export_blind("sample", dest_dir, overwrite=False)
            self.assertIn("already exists", str(ctx.exception))
            self.assertEqual(existing_mp4.read_bytes(), b"original-video-must-stay")

            # Also verify _move_export_artifact refuses overwrite atomically when racing.
            src_mp4 = sticky / "new.mp4"
            src_mp4.write_bytes(b"replacement")
            with self.assertRaises(RuntimeError):
                bridge._move_export_artifact(src_mp4, existing_mp4, overwrite=False)
            self.assertEqual(existing_mp4.read_bytes(), b"original-video-must-stay")
            self.assertTrue(src_mp4.is_file())
            orig_unlink = bridge_mod.pathlib.Path.unlink
            self.assertIsNotNone(orig_unlink)

    def test_export_blind_rejects_stale_file_and_checks_post_submit_vip_modal(self) -> None:
        import jianying_mcp.bridge as bridge_mod

        cfg = get_config()
        cfg.allow_paid = False
        cfg.ffprobe = None
        bridge = JianyingBridge(cfg=cfg)
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda _w=None: None  # type: ignore[method-assign]
        bridge._paste_and_commit = lambda commit_return=False, select_all=True: None  # type: ignore[method-assign]
        bridge.dismiss_export_dialogs = lambda: ["closed"]  # type: ignore[method-assign]
        bridge.ensure_ready = lambda _d=None: (  # type: ignore[method-assign]
            "w1",
            {"x": 0, "y": 0, "width": 1200, "height": 800},
            {"tree": {"children": [{"name": "MainWindowTitleBarExportBtn", "bounds": {"x": 1100, "y": 20, "width": 60, "height": 28}}]}},
            [],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            sticky = pathlib.Path(tmpdir) / "sticky"
            dest_dir = sticky / "sample"
            dest_dir.mkdir(parents=True)
            # Pre-create stale output matching exact export_stem (`sample`) inside dest_dir with mtime within 0.5s;
            # must STILL be rejected by pre-existing snapshot AND must NOT skip post-submit VIP modal checks.
            stale_mp4 = dest_dir / "sample.mp4"
            stale_mp4.write_bytes(b"stale-preexisting")
            now = bridge_mod.time.time()
            os.utime(stale_mp4, (now - 0.5, now - 0.5))
            cfg.candidate_export_dirs = [sticky]
            bridge.mouse_click = lambda _x, _y, count=1: None  # type: ignore[method-assign]
            bridge.get_export_windows_ax = lambda: [  # type: ignore[method-assign]
                {
                    "name": "导出-demo",
                    "bounds": {"x": 300, "y": 150, "width": 600, "height": 500},
                    "elements": [
                        {"name": "ExportFileNameInput", "description": "ExportFileNameInput", "class": "text field", "bounds": {"x": 500, "y": 220, "width": 160, "height": 24}, "value": ""},
                        {"name": "ExportOkBtn", "class": "button", "bounds": {"x": 760, "y": 600, "width": 80, "height": 30}},
                    ],
                }
            ]
            modal_checks: list[int] = []

            def fake_inspect() -> list[dict[str, object]]:
                modal_checks.append(1)
                return [{"name": "", "text": "开通VIP会员解锁导出", "confirm_xy": [1, 1], "cancel_xy": [2, 2]}]

            bridge._inspect_post_export_dialogs = fake_inspect  # type: ignore[method-assign]
            orig_sleep = bridge_mod.time.sleep
            bridge_mod.time.sleep = lambda _s: None  # type: ignore[assignment]
            try:
                with patch("jianying_mcp.bridge.clipboard_guard", side_effect=lambda _text: nullcontext()):
                    res = bridge.export_blind("sample", dest_dir, timeout_sec=10, overwrite=True)
            finally:
                bridge_mod.time.sleep = orig_sleep  # type: ignore[assignment]
            self.assertFalse(res["ok"])
            self.assertTrue(res["aborted_vip_interlock"])
            self.assertEqual(res["reason"], "vip_marker_detected_after_export_submit")
            self.assertGreaterEqual(len(modal_checks), 1)
            self.assertEqual(stale_mp4.read_bytes(), b"stale-preexisting")

    def test_select_inspector_tab_raises_when_expected_markers_never_activate(self) -> None:
        bridge = JianyingBridge()
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda _w=None: None  # type: ignore[method-assign]
        bridge.mouse_click = lambda _x, _y, count=1: None  # type: ignore[method-assign]
        wrong_snap = {
            "tree": {
                "children": [
                    {"name": "MainTimeLineRoot", "bounds": {"x": 10.0, "y": 600.0, "width": 1420.0, "height": 290.0}},
                    {"name": "video_adjust", "bounds": {"x": 1200.0, "y": 80.0, "width": 60.0, "height": 24.0}},
                    {"name": "automation_VESettingPanelSubTabControl:keying", "bounds": {"x": 1200.0, "y": 140.0, "width": 70.0, "height": 24.0}},
                ]
            }
        }
        bridge.observe = lambda _wid: {"data": {"snapshot": wrong_snap}}  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError) as ctx:
            bridge._select_inspector_tab(
                "w-1", {"x": 0.0, "y": 0.0, "width": 1440.0, "height": 900.0}, ("video_adjust",), subtab_name="基础"
            )
        self.assertIn("failed verification", str(ctx.exception))

    def test_write_spinbox_uses_no_global_cmd_a_and_raises_on_readback_mismatch(self) -> None:
        import jianying_mcp.bridge as bridge_mod

        bridge = JianyingBridge()
        bridge.guard.quiet_seconds = 0.0
        bridge.guard.guarded_sleep = lambda _sec: None  # type: ignore[method-assign]
        bridge.raise_frontmost_window = lambda _w=None: None  # type: ignore[method-assign]
        clicks: list[tuple[float, float, int]] = []
        bridge.mouse_click = lambda x, y, count=1: clicks.append((x, y, count))  # type: ignore[method-assign]
        scripts: list[str] = []
        bridge._osascript = lambda s, mutate=False, action_kind="non_input": scripts.append(s) or ""  # type: ignore[method-assign]
        read_seq = iter(["0", "0", "0"])
        bridge._read_spinbox_xy = lambda x, y: next(read_seq, "0")  # type: ignore[method-assign]

        orig_guard = bridge_mod.clipboard_guard
        bridge_mod.clipboard_guard = lambda _v: type("_N", (), {"__enter__": lambda s: None, "__exit__": lambda s, *a: None})()  # type: ignore[assignment]
        try:
            with self.assertRaises(RuntimeError) as ctx:
                bridge._write_spinbox_xy(1950.0, 436.0, 99)
        finally:
            bridge_mod.clipboard_guard = orig_guard  # type: ignore[assignment]

        self.assertIn("verification failed", str(ctx.exception))
        self.assertEqual(clicks, [(1950.0, 436.0, 3), (1950.0, 436.0, 3)])
        self.assertEqual(len(scripts), 2)
        for s in scripts:
            self.assertIn("key code 9", s)
            self.assertNotIn("key code 0", s)


class ShortcutCompilerTests(unittest.TestCase):
    def test_full_custom1_and_legacy_compatibility(self):
        from jianying_mcp.compiler import compile_keymap, export_legacy_cmd_keys, resolve_shortcut
        from jianying_mcp.bridge import CMD_KEYS
        compiled = compile_keymap()
        self.assertEqual(compiled['total_commands'], 123)
        self.assertEqual(compiled['bound_commands'], 122)
        self.assertEqual(compiled['collisions'], {})
        self.assertEqual(len(compiled['keyboard_commands']), 115)
        self.assertEqual(len(compiled['non_keyboard_commands']), 8)
        self.assertEqual(set(compiled['keyboard_commands']) | set(compiled['non_keyboard_commands']), set(compiled['commands']))
        self.assertEqual(len(export_legacy_cmd_keys()), 29)
        self.assertEqual(export_legacy_cmd_keys(), CMD_KEYS)
        expected = dict(zip(
            'home end next-cut prev-cut cut batch-cut trim-left trim-right detach-audio freeze toggle-visible select-all delete undo redo zoom-fit vol-down vol-up main-magnet auto-snap step-10f back-10f step-1f back-1f save compound dissolve-compound copy-attr paste-attr'.split(),
            ['home','end','down','up','cmd+b','cmd+shift+b','q','w','cmd+shift+s','cmd+alt+f','v','cmd+a','backspace','cmd+z','cmd+shift+z','shift+z','cmd+,','cmd+.','p','n','shift+right','shift+left','right','left','cmd+s','alt+g','alt+shift+g','cmd+shift+c','cmd+shift+v']))
        self.assertEqual(CMD_KEYS, expected)
        for command, record in compiled['commands'].items():
            self.assertTrue(re.search('[\u4e00-\u9fff]', record['label_zh']), command)
            if record['is_keyboard']:
                resolved = resolve_shortcut('clipboard-cut' if command == 'cut' else command)
                self.assertEqual(resolved['chord'], record['chord'])
                self.assertTrue(resolved['chord'].isascii())
                self.assertTrue(resolved['display_key'])
            else:
                with self.assertRaises(RuntimeError):
                    resolve_shortcut(command)
        with self.assertRaises(ValueError):
            resolve_shortcut('does-not-exist')

    def test_qt_tokens_keycaps_and_non_keyboard(self):
        from jianying_mcp.compiler import compile_keymap, resolve_shortcut
        cases = {'Ctrl+Shift+B':'cmd+shift+b','Ctrl+Alt+Q':'cmd+alt+q','Ctrl+.':'cmd+.',
                 'Ctrl+，':'cmd+,','Ctrl+。':'cmd+.','Ctrl+；':'cmd+;','Ctrl+·':'cmd+`',
                 'Ctrl+【':'cmd+[','Ctrl+】':'cmd+]','Ctrl+Plus':'cmd+=','Ctrl++':'cmd+=',
                 'Ctrl+=':'cmd+=','Meta+Left':'ctrl+left','-':'-', 'Return':'return',
                 'Escape':'escape','Backspace':'backspace','Del':'delete','Space':'space',
                 'Up':'up','Down':'down','Left':'left','Right':'right','Home':'home','End':'end'}
        for raw, expected in cases.items():
            with self.subTest(raw=raw), patch('jianying_mcp.compiler.load_bundled_keymap', return_value={'sequence': {'test':[raw]}}):
                self.assertEqual(resolve_shortcut('test')['chord'], expected)
        for raw in (['Wheel'], ['Ctrl+Wheel'], ['LeftMouseButton'], ['Ctrl_hold'], [], ['Alt'], ['Ctrl+I', 'Ctrl_hold']):
            with self.subTest(raw=raw), patch('jianying_mcp.compiler.load_bundled_keymap', return_value={'sequence': {'test':raw}}):
                self.assertIn('test', compile_keymap()['non_keyboard_commands'])
                with self.assertRaises(RuntimeError):
                    resolve_shortcut('test')
        caps = {'import':'⌘I','cut':'⌘B','batch-cut':'⌘⇧B','speed':'⌘R','export':'⌘E',
                'return-home':'⌘⌥Q','detach-audio':'⌘⇧S','freeze':'⌘⌥F'}
        for alias, expected in caps.items():
            self.assertEqual(resolve_shortcut(alias)['display_key'], expected)

    def test_plan_lowering_guards_and_telemetry(self):
        from jianying_mcp.compiler import compile_plan
        ops = [{'op':'import_media','abs_path':'/tmp/example.mp4'},
               {'op':'cut','clip_name':'example.mp4','timecode':'00:00:02:00','index':1},
               {'op':'batch_cut'}, {'op':'speed','speed':2},
               {'op':'export','title':'result','dest_dir':'/tmp'}, {'op':'return_home'},
               {'op':'next_cut'}, {'op':'prev_cut'}, {'op':'shortcut','command':'frame-grab'},
               {'op':'transform','scale':110}]
        ir = compile_plan(ops)
        self.assertEqual(ir, compile_plan(ops))
        self.assertEqual(ir['entry_ready'], {'mode':'ensure_ready','fast':True})
        self.assertEqual([s['index'] for s in ir['steps']], list(range(12)))
        selected, seek, cut = ir['steps'][1:4]
        self.assertEqual(selected['op'], 'select_clip')
        self.assertEqual(selected['args']['clip_name'], 'example.mp4')
        self.assertEqual(selected['args']['index'], 1)
        self.assertEqual(seek['op'], 'seek')
        self.assertTrue(seek['keep_selection'])
        self.assertTrue(seek['post_check']['selection_required'])
        self.assertEqual(cut['post_check'], {'track_prefix':'MTLSVideoP','min_count_delta':1,
            'selection_required':True,'index':1,'clip_name':'example.mp4'})
        self.assertTrue(cut['keep_selection'])
        self.assertEqual([s['chord'] for s in ir['steps'] if s['mode']=='shortcut'],
                         ['cmd+i','cmd+b','cmd+shift+b','cmd+r','cmd+e','cmd+alt+q','down','up','cmd+alt+s'])
        self.assertEqual(ir['summary']['total_steps'], 12)
        self.assertEqual(ir['summary']['shortcut_steps'], 9)
        self.assertEqual(ir['summary']['ax_control_steps'], 3)
        self.assertEqual(ir['summary']['shortcut_ratio'], .75)
        self.assertIn('cutoff', ir['summary']['used_custom1_commands'])
        self.assertEqual(compile_plan([])['summary']['shortcut_ratio'], 0)
        self.assertNotIn('op', cut['args'])
        self.assertEqual(ops[1]['op'], 'cut')

    def test_all_plan_modes_validation_and_collision_detection(self):
        from jianying_mcp.compiler import compile_plan, compile_keymap
        for op, args in [('color',{'params':{'temp':0}}), ('audio',{}), ('animation',{'category':'入场','card_name':'渐显'}),
                         ('panel_card',{'tab':'特效','card_name':'模糊'}),('import_srt',{'abs_path':'/tmp/c.srt'}),
                         ('style_subtitles',{}), ('build_fcpxml',{'output_path':'/tmp/a.fcpxml','source_path':'/tmp/a.mp4'}),
                         ('import_fcpxml',{'abs_path':'/tmp/a.fcpxml'})]:
            with self.subTest(op=op):
                step = compile_plan([{'op':op,**args}])['steps'][0]
                self.assertEqual(step['mode'], 'fcpxml' if 'fcpxml' in op else 'ax_control')
        for bad in (None, {}, [{}], [{'op':'unknown'}], [{'op':'shortcut','command':'scrollTrackH'}],
                    [{'op':'speed','speed':0}], [{'op':'import_media'}], [{'op':'cut','index':-1}]):
            with self.subTest(bad=bad), self.assertRaises((ValueError,RuntimeError)):
                compile_plan(bad)
        with patch('jianying_mcp.compiler.load_bundled_keymap', return_value={'sequence':{'one':['Ctrl+.'],'two':['Ctrl+。']}}):
            self.assertEqual(compile_keymap()['collisions'], {'cmd+.':['one','two']})


class ShortcutBridgeTests(unittest.TestCase):
    def make_bridge(self):
        bridge = JianyingBridge(cfg=get_config(), guard=Mock())
        bridge.guard.guarded_sleep = Mock()
        bridge._run_ad = Mock(return_value={'ok':True})
        bridge._osascript = Mock(return_value='')
        bridge.raise_frontmost_window = Mock()
        bridge.mouse_click = Mock()
        self.bounds = {'x':0,'y':0,'width':1400,'height':900}
        self.snap = {'tree': {'name':'Editor','children':[{'name':'MainTimeLineRoot'}]}}
        bridge.observe = Mock(return_value={'data':{'snapshot':self.snap}})
        bridge.ensure_ready = Mock(return_value=('w1',self.bounds,self.snap,[]))
        bridge.get_main_window = Mock(return_value=('w1',self.bounds))
        bridge.extract_status = Mock(side_effect=lambda *a, **kw: self.status())
        bridge.focus_timeline = Mock()
        bridge.dismiss_open_panel = Mock(return_value=[])
        bridge.dismiss_export_dialogs = Mock(return_value=[])
        bridge.dismiss_blocking_modals = Mock(return_value=[])
        bridge.get_blocking_modals_ax = Mock(return_value=[])
        bridge.list_jy_windows = Mock(return_value=[{'id':'w1','title':'Editor','bounds':self.bounds,'is_focused':True}])
        return bridge

    @staticmethod
    def status(count=1, inspector=True, audio=0):
        return {'track_counts':{'MTLSVideoP':count,'MTLSAudioP':audio}, 'tracks':{
                    'MTLSVideoP':[{'name':'MTLSVideoP:demo.mp4','selected':inspector,
                        'bounds':{'x':300,'y':730,'width':120,'height':60}}],
                    'MTLSAudioP':[{'name':'MTLSAudioP:demo.wav','selected':inspector and audio>0,
                        'bounds':{'x':300,'y':800,'width':120,'height':60}}] if audio else []},
                'current_progress':'00:00:01:00','total_progress':'00:00:10:00',
                'timeline_mode':'single_pane','playhead_x':500,
                'inspector_sample':[{'name':'video_base'}] if inspector else []}

    def test_fast_ready_skips_cleanup_and_focused_raise(self):
        bridge = self.make_bridge()
        bridge.list_jy_windows = Mock(return_value=[{'title':'Editor','bounds':self.bounds,'is_focused':True}])
        bridge.get_blocking_modals_ax = Mock(return_value=[])
        result = JianyingBridge.ensure_ready(bridge, fast=True)
        self.assertEqual(result[0], 'w1')
        bridge.guard.check_or_yield.assert_called_once()
        bridge.get_blocking_modals_ax.assert_called_once()
        bridge.dismiss_open_panel.assert_not_called()
        bridge.dismiss_export_dialogs.assert_not_called()
        bridge.dismiss_blocking_modals.assert_not_called()
        bridge.raise_frontmost_window.assert_not_called()

    def test_slow_ready_cleanup_once_and_fast_path_fails_closed(self):
        for scenario in ('slow','multi','dialog','failed','sheet','unfocused'):
            with self.subTest(scenario=scenario):
                bridge = self.make_bridge()
                wins = [{'title':'Editor','bounds':self.bounds,'is_focused':scenario!='unfocused'}]
                if scenario=='multi':
                    wins.append({'title':'extra'})
                if scenario=='dialog':
                    wins[0]['title']='导出视频'
                bridge.list_jy_windows = Mock(return_value=wins)
                if scenario=='dialog':
                    def dismiss_export():
                        wins[0]['title']='Editor'
                        return []
                    bridge.dismiss_export_dialogs.side_effect=dismiss_export
                if scenario=='failed':
                    bridge.observe.side_effect = [RuntimeError('unavailable'), {'data':{'snapshot':self.snap}}]
                if scenario=='sheet':
                    bad = {'tree':{'name':'Editor','children':[{'name':'保存更改','role':'sheet'}]}}
                    bridge.observe.side_effect = [{'data':{'snapshot':bad}}, {'data':{'snapshot':self.snap}}]
                if scenario in ('dialog','failed','sheet'):
                    with self.assertRaises(RuntimeError):
                        JianyingBridge.ensure_ready(bridge, fast=True)
                else:
                    JianyingBridge.ensure_ready(bridge, fast=scenario!='slow')
                for method in (bridge.dismiss_open_panel,bridge.dismiss_export_dialogs,bridge.dismiss_blocking_modals):
                    self.assertEqual(method.call_count, 1 if scenario=='slow' else 0)
                if scenario=='unfocused':
                    bridge.raise_frontmost_window.assert_called_once()

    def test_timeline_cut_protects_selection_and_verifies_split(self):
        bridge = self.make_bridge()
        bridge.extract_status.side_effect = [self.status(1),self.status(2)]
        result = bridge.timeline_cmd('cut')
        self.assertTrue(result['keep_selection'])
        bridge.focus_timeline.assert_not_called()
        bridge._run_ad.assert_called_once_with('press','--window-id','w1','--headed','cmd+b')
        bridge.ensure_ready.assert_called_once_with(fast=True)
        bridge.extract_status.side_effect = [self.status(1),self.status(1)]
        with self.assertRaisesRegex(RuntimeError,'clip count unchanged'):
            bridge.timeline_cmd('cut')

    def test_selection_dependent_aliases_and_navigation(self):
        commands = ['trim-left','cutRight','detach-audio','freeze','toggle-visible','delete',
                    'copy-attr','pasteSegAttribute','compound','segmentRemoveCombination','crop','replaceFragment']
        for command in commands:
            with self.subTest(command=command):
                bridge=self.make_bridge()
                self.assertTrue(bridge.timeline_cmd(command)['keep_selection'])
                bridge.focus_timeline.assert_not_called()
        bridge=self.make_bridge()
        bridge.timeline_cmd('next-cut')
        bridge.focus_timeline.assert_called_once()
        self.assertEqual(bridge._run_ad.call_args.args[-1], 'down')
        bridge=self.make_bridge()
        bridge.timeline_cmd('crop', keep_selection=False)
        bridge.focus_timeline.assert_called_once()

    def test_shortcut_nonkeyboard_never_presses_and_audio_target_counts(self):
        bridge=self.make_bridge()
        for command in ('scrollTrackH','addKeyframe','disableAlignment'):
            with self.subTest(command=command), self.assertRaises(RuntimeError):
                bridge.run_shortcut(command)
        bridge.ensure_ready.assert_not_called()
        bridge._run_ad.assert_not_called()
        bridge._last_selected_clip=('MTLSAudioP',0)
        bridge.extract_status.side_effect = [self.status(audio=1),self.status(audio=2)]
        self.assertEqual(bridge.timeline_cmd('cutoff')['after_counts']['MTLSAudioP'],2)
        bridge=self.make_bridge()
        bridge.extract_status.side_effect = [self.status(1,audio=2),self.status(1,audio=3)]
        bridge.run_shortcut('batchCut')
        self.assertEqual(bridge._run_ad.call_args.args[-1], 'cmd+shift+b')
        bridge.extract_status.side_effect = [self.status(1),self.status(1)]
        with self.assertRaises(RuntimeError):
            bridge.run_shortcut('batchCut')

    def test_select_clip_exact_then_substring_and_bounds(self):
        bridge=self.make_bridge()
        names=['MTLSVideoP:demo.mp4.bak','MTLSVideoP:demo.mp4','MTLSVideoP:demo.mp4']
        items=[{'name':name,'selected':False,'bounds':{'x':300+i*150,'y':730,'width':120,'height':60}} for i,name in enumerate(names)]
        state=self.status()
        state['tracks']={'MTLSVideoP':items}
        def click_clip(x,y,count=1):
            for item in items:
                item['selected'] = item['bounds']['x'] <= x <= item['bounds']['x'] + item['bounds']['width']
        bridge.mouse_click.side_effect = click_clip
        bridge.extract_status.side_effect=None
        bridge.extract_status.return_value=state
        out=bridge.select_clip(clip_name='demo.mp4',index=1)
        self.assertEqual(out['matched_clip_name'],'MTLSVideoP:demo.mp4')
        self.assertEqual(bridge._last_selected_clip_name,'MTLSVideoP:demo.mp4')
        self.assertTrue(out['selected_verified'])
        self.assertGreater(out['clicked'][0],500)
        with self.assertRaisesRegex(RuntimeError,'visible clips'):
            bridge.select_clip(clip_name='missing.mp4')
        with self.assertRaisesRegex(RuntimeError,'out of range'):
            bridge.select_clip(clip_name='demo.mp4',index=2)
        self.assertEqual(bridge.select_clip('MTLSVideoP',0)['selected'],names[0])
        self.assertEqual(bridge.select_clip(clip_name='.bak')['selected'],names[0])

    def test_cut_clip_named_seek_reselect_and_count_guard(self):
        for batch in (False,True):
            with self.subTest(batch=batch):
                bridge, state, selections = VerifiedCompilerRegressionTests._recovery_bridge(self)
                result=bridge.cut_clip(clip_name='demo.mp4',index=1,timecode='00:00:02:00',batch=batch)
                self.assertEqual(result['after_counts']['MTLSVideoP'],3)
                self.assertEqual(selections, [('MTLSVideoP','demo.mp4',1)] * 2)
                self.assertEqual(bridge.seek_tc.call_count,2)
                self.assertEqual(bridge._run_ad.call_args.args[-1], 'cmd+shift+b' if batch else 'cmd+b')
        bridge=self.make_bridge()
        bridge.select_clip=Mock(return_value={'selected':'MTLSVideoP:demo.mp4','selected_verified':True})
        with self.assertRaisesRegex(RuntimeError,'clip count unchanged'):
            bridge.cut_clip(clip_name='demo.mp4')

    def test_seek_zoom_fit_recovers_missing_playhead_only(self):
        for playhead in (None, 500):
            with self.subTest(playhead_x=playhead):
                bridge = self.make_bridge()
                selection = {'clip_name':'MTLSVideoP:demo.mp4'}
                bridge._verified_live_selection = selection
                status = {**self.status(), 'playhead_x':playhead}
                statuses = [status, status, status]
                if playhead is None:
                    statuses.append({**status, 'playhead_x':360,
                                     'current_progress':'00:00:01:01'})
                bridge.extract_status.side_effect = statuses
                def press(*args, **kwargs):
                    self.assertEqual(args, ('press','--window-id','w1','--headed','shift+z'))
                    self.assertIsNone(bridge._verified_live_selection)
                    return {'ok':True}
                bridge._run_ad.side_effect = press
                result = bridge.seek_tc('00:00:01:00', keep_selection=True)
                self.assertTrue(result['exact'])
                if playhead is None:
                    bridge._run_ad.assert_called_once_with(
                        'press','--window-id','w1','--headed','shift+z')
                    bridge.guard.guarded_sleep.assert_called_once_with(0.25)
                    self.assertIsNone(bridge._verified_live_selection)
                    self.assertEqual(result['after_playhead_x'], 360)
                    self.assertEqual(result['after_progress'], '00:00:01:01')
                    self.assertEqual(result['frame_error'], -1)
                    self.assertEqual(bridge.observe.call_count, 3)
                else:
                    bridge._run_ad.assert_not_called()
                    bridge.guard.guarded_sleep.assert_not_called()
                    self.assertIs(bridge._verified_live_selection, selection)
                    self.assertEqual(result['after_playhead_x'], 500)
                    self.assertEqual(result['frame_error'], 0)
                    self.assertEqual(bridge.observe.call_count, 2)

    def test_import_media_shortcut_without_category_traversal(self):
        bridge=self.make_bridge()
        bridge.switch_tab=Mock()
        bridge.select_sub_tree=Mock()
        bridge._get_open_panel_window=Mock(return_value={'id':'open'})
        card={'name':'material.library.item.demo.mp4','bounds':{'x':180,'y':200,'width':120,'height':80}}
        after={'tree':{'children':[card]}}
        bridge.observe.return_value={'data':{'snapshot':after}}
        def drive(path, trigger):
            trigger()
            return {'filename':path.name}
        bridge._drive_open_panel_with_path=Mock(side_effect=drive)
        result=bridge.import_media('/tmp/demo.mp4')
        self.assertFalse(result['already_in_library'])
        bridge._run_ad.assert_called_once_with('press','--window-id','w1','--headed','cmd+i')
        bridge.switch_tab.assert_not_called()
        bridge.select_sub_tree.assert_not_called()
        bridge.ensure_ready.assert_called_once_with(fast=True)

    def test_speed_shortcut_success_and_fallback(self):
        for success in (True,False):
            with self.subTest(success=success):
                bridge=self.make_bridge()
                nodes=[{'name':'videoSpeedSpinBox','bounds':{'x':1100,'y':150,'width':70,'height':24}}]
                bridge.observe.return_value={'data':{'snapshot':{'tree':{'children':nodes if success else []}}}}
                bridge._select_inspector_tab=Mock(return_value=('video_speed',nodes,{'inspector_min_x':1000}))
                bridge._write_spinbox_xy=Mock(return_value={'after':'2.0'})
                bridge._blur_inspector_keep_selection=Mock()
                result=bridge.set_speed(2.0)
                self.assertEqual(result['requested_mode'],'shortcut')
                self.assertEqual(result['actual_mode'],'shortcut' if success else 'fallback_ax')
                self.assertEqual(bridge._run_ad.call_args.args[-1],'cmd+r')
                self.assertEqual(bridge._select_inspector_tab.call_count,0 if success else 1)
                bridge._write_spinbox_xy.assert_called_once()

    def test_export_shortcut_and_ax_fallback(self):
        for success in (True,False):
            with self.subTest(success=success), tempfile.TemporaryDirectory() as tmpdir:
                bridge=self.make_bridge()
                bridge.cfg.candidate_export_dirs=[]
                button={'name':'MainWindowTitleBarExportBtn','bounds':{'x':1100,'y':20,'width':60,'height':28}}
                self.snap['tree']['children'].append(button)
                dialog={'name':'导出','bounds':{},'elements':[{'name':'VipTag','title':'VIP'}]}
                bridge.get_export_windows_ax=Mock(return_value=[dialog] if success else [])
                bridge._click_open_export_dialog=Mock(return_value=[dialog])
                bridge._abort_or_fail_export=Mock(return_value={'ok':False})
                result=bridge.export_blind('demo',tmpdir)
                self.assertFalse(result['ok'])
                self.assertEqual(result['requested_mode'],'shortcut')
                self.assertEqual(result['actual_mode'],'shortcut' if success else 'fallback_ax')
                self.assertEqual(bridge._run_ad.call_args.args[-1],'cmd+e')
                self.assertEqual(bridge._click_open_export_dialog.call_count,0 if success else 1)

    def test_return_home_shortcut_and_menu_fallback(self):
        for success in (True,False):
            with self.subTest(success=success):
                bridge=self.make_bridge()
                home={'tree':{'children':[{'name':f'Home{i}'} for i in range(12)]}}
                editor_obs={'data':{'snapshot':self.snap}}
                home_obs={'data':{'snapshot':home}}
                bridge.observe.side_effect=[editor_obs,home_obs] if success else [editor_obs]*4+[home_obs]
                result=bridge.return_to_home()
                self.assertEqual(result['requested_mode'],'shortcut')
                self.assertEqual(result['actual_mode'],'shortcut' if success else 'fallback_menu')
                self.assertEqual(bridge._run_ad.call_args.args[-1],'cmd+alt+q')
                self.assertEqual(bridge._osascript.call_count,0 if success else 1)

    def test_shortcut_trigger_failures_allow_fallback_and_yield_propagates(self):
        for error in (RuntimeError('bad'),OSError('missing'),ValueError('json'),subprocess.TimeoutExpired('ad',1)):
            bridge=self.make_bridge()
            bridge._run_ad.side_effect=error
            self.assertFalse(bridge._try_shortcut('w1','export'))
        bridge=self.make_bridge()
        bridge._run_ad.side_effect=UserTouchYield('user touched')
        with self.assertRaises(UserTouchYield):
            bridge._try_shortcut('w1','export')

    def test_compiled_dispatch_one_entry_ready_and_enforces_postchecks(self):
        bridge=self.make_bridge()
        bridge.select_clip=Mock(return_value={'selected':'MTLSVideoP:demo.mp4','selected_verified':True})
        def seek(target_tc, **kwargs):
            state=self.status()
            state['current_progress']=target_tc
            bridge.extract_status.side_effect=None
            bridge.extract_status.return_value=state
            return {'exact':True}
        bridge.seek_tc=Mock(side_effect=seek)
        bridge.run_shortcut=Mock(return_value={'before_counts':{'MTLSVideoP':1},'after_counts':{'MTLSVideoP':2}})
        ops=[{'op':'cut','clip_name':'demo.mp4','timecode':'00:00:02:00'}]
        result=bridge.execute_compiled_plan(ops)
        self.assertTrue(result['ok'])
        self.assertEqual(len(result['steps']),3)
        bridge.ensure_ready.assert_called_once_with(fast=True)
        bridge.seek_tc.assert_called_once_with(target_tc='00:00:02:00',fps=30,keep_selection=True,pane='auto')
        self.assertIsNone(bridge._ready_cache)
        bridge.run_shortcut.return_value={'before_counts':{'MTLSVideoP':1},'after_counts':{'MTLSVideoP':1}}
        with self.assertRaisesRegex(RuntimeError,'post-check'):
            bridge.execute_compiled_plan(ops)
        bridge=self.make_bridge()
        bridge.export_blind=Mock(return_value={'ok':False,'reason':'blocked'})
        with self.assertRaisesRegex(RuntimeError,'blocked'):
            bridge.execute_compiled_plan([{'op':'export','title':'a','dest_dir':'/tmp'}])
        self.assertIsNone(bridge._ready_cache)

    def test_compiled_real_shortcut_reuses_readiness_and_validates_before_gui(self):
        bridge=self.make_bridge()
        result=bridge.execute_compiled_plan([{'op':'shortcut','command':'crop'},{'op':'next_cut'}])
        self.assertEqual(len(result['steps']),2)
        bridge.ensure_ready.assert_called_once_with(fast=True)
        self.assertEqual([call.args[-1] for call in bridge._run_ad.call_args_list],['cmd+alt+x','escape','down'])
        bridge.ensure_ready.reset_mock()
        with self.assertRaises(ValueError):
            bridge.execute_compiled_plan([{'op':'shortcut','command':'crop'},{'op':'missing'}])
        bridge.ensure_ready.assert_not_called()

    def test_new_tool_schemas_dispatch_and_chinese_labels(self):
        from jianying_mcp.report import _TOOL_NAME_ZH
        fake=Mock()
        with patch('jianying_mcp.server.JianyingBridge',return_value=fake), patch('jianying_mcp.server.run_with_idle_resume',side_effect=lambda step,fn,**kw:fn()):
            srv=create_server()
            self.assertEqual(set(srv.tools),EXPECTED_TOOLS_V03)
            self.assertEqual(len(srv.tools),38)
            self.assertFalse(EXPECTED_TOOLS_V03-set(_TOOL_NAME_ZH))
            ir=srv.tools['jianying_compile_plan'].handler({'ops':[{'op':'cut','clip_name':'demo.mp4'}]})
            self.assertEqual(ir['summary']['shortcut_steps'],1)
            fake.ensure_ready.assert_not_called()
            fake._run_ad.assert_not_called()
            srv.tools['jianying_timeline_command'].handler({'cmd':'cut'})
            fake.timeline_cmd.assert_called_once_with('cut',keep_selection=None,pane='auto')
            srv.tools['jianying_select_clip'].handler({'prefix':'MTLSVideoP','clip_name':'demo.mp4'})
            self.assertEqual(fake.select_clip.call_args.kwargs['clip_name'],'demo.mp4')
            srv.tools['jianying_shortcut'].handler({'command':'crop'})
            fake.run_shortcut.assert_called_once_with('crop',keep_selection=True,verify_track_delta=None,pane='auto')
            srv.tools['jianying_cut_clip'].handler({'clip_name':'demo.mp4'})
            self.assertEqual(fake.cut_clip.call_args.kwargs['clip_name'],'demo.mp4')
            srv.tools['jianying_run_compiled_plan'].handler({'ops':[]})
            fake.execute_compiled_plan.assert_called_once_with([],pane='auto')

    def test_powerbox_detected_on_first_poll_without_focused_snapshot(self):
        bridge=self.make_bridge()
        bridge.list_jy_windows=Mock(return_value=[])
        panel={'bounds':{'x':100,'y':100,'width':600,'height':400},
               'goto_sheet':{'x':120,'y':120,'width':300,'height':80}}
        panels=iter([panel,panel])
        bridge._find_open_panel_cgwindow=Mock(side_effect=lambda:next(panels,None))
        bridge._get_open_panel_window=Mock(return_value=None)
        bridge._type_unicode_hid=Mock()
        trigger=Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            path=pathlib.Path(tmpdir)/'demo.mp4'
            path.write_bytes(b'test')
            result=bridge._drive_open_panel_with_path(path,trigger)
        self.assertTrue(result['used_cgwindow_fallback'])
        trigger.assert_called_once()
        bridge.list_jy_windows.assert_called_once()
        bridge._run_ad.assert_not_called()

    def test_import_srt_reuses_verified_window_and_selection_guards_abort(self):
        bridge=self.make_bridge()
        card={'name':'EffectItemView:demo.srt','bounds':{'x':180,'y':200,'width':120,'height':80}}
        self.snap['tree']['children'].append(card)
        bridge.switch_tab=Mock(return_value={})
        bridge.select_tree=Mock()
        self.assertTrue(bridge.import_srt('/tmp/demo.srt')['already_in_library'])
        bridge.ensure_ready.assert_called_once_with(fast=True)
        bridge=self.make_bridge()
        bridge.select_clip=Mock(return_value={'selected':'MTLSVideoP:demo.mp4','selected_verified':False})
        bridge.extract_status.side_effect=lambda *a,**kw:self.status(inspector=False)
        with self.assertRaisesRegex(RuntimeError,'selection'):
            bridge.cut_clip(clip_name='demo.mp4')
        bridge._run_ad.assert_not_called()

    def test_plan_dispatches_all_parameter_flows_and_refreshes_import_window(self):
        bridge=self.make_bridge()
        mappings={'import_media':'import_media','speed':'set_speed','transform':'set_transform',
                  'color':'set_color_adjust','audio':'set_audio_inspector','animation':'set_clip_animation',
                  'panel_card':'apply_panel_card','import_srt':'import_srt','style_subtitles':'style_subtitles'}
        ops=[{'op':'import_media','path':'/tmp/demo.mp4'},{'op':'speed','speed':2},
             {'op':'transform','scale':110},{'op':'color','params':{'temp':2}}, {'op':'audio','mute':True},
             {'op':'animation','card_name':'渐显'}, {'op':'panel_card','tab':'特效','card_name':'模糊'},
             {'op':'import_srt','path':'/tmp/demo.srt'},{'op':'style_subtitles','font_size':24}]
        for method in mappings.values():
            setattr(bridge,method,Mock(return_value={'ok':True}))
        bridge.execute_compiled_plan(ops,pane='right')
        bridge.ensure_ready.assert_called_once_with(fast=True)
        for method in mappings.values():
            getattr(bridge,method).assert_called_once()
            self.assertEqual(getattr(bridge,method).call_args.kwargs['pane'],'right')
        bridge.import_media.assert_called_once_with(abs_path='/tmp/demo.mp4',pane='right')
        bridge=self.make_bridge()
        bridge.import_fcpxml=Mock(return_value={'window_id':'w2'})
        bridge.get_main_window.return_value=('w2',self.bounds)
        bridge.ensure_ready.return_value=('w2',self.bounds,self.snap,[])
        bridge.execute_compiled_plan([{'op':'import_fcpxml','path':'/tmp/test.fcpxml'},{'op':'shortcut','command':'crop'}])
        self.assertEqual(bridge._run_ad.call_args.args[2],'w2')
        bridge.ensure_ready.assert_called_once_with(fast=True)

    def test_plan_compiler_rejects_bad_args_before_entry_and_preserves_pane(self):
        from jianying_mcp.compiler import compile_plan
        for bad in ({'op':'speed','speed':float('nan')},{'op':'cut','fps':float('inf')},
                    {'op':'import_media','path':'a','abs_path':'b'},{'op':'seek','timecode':'a','target_tc':'b'},
                    {'op':'transform','unknown':1},{'op':'cut','pane':'bad'}):
            with self.subTest(bad=bad):
                bridge=self.make_bridge()
                with self.assertRaises(ValueError):
                    bridge.execute_compiled_plan([{'op':'shortcut','command':'crop'},bad])
                bridge.ensure_ready.assert_not_called()
        ir=compile_plan([{'op':'cut','clip_name':'audio.wav','timecode':'00:00:02:00',
                          'track_prefix':'MTLSAudioP','pane':'left','batch':True}])
        self.assertEqual(ir['steps'][-1]['custom1_command_id'],'batchCut')
        self.assertTrue(all(s['args']['pane']=='left' for s in ir['steps']))
        self.assertEqual(ir['steps'][1]['post_check']['track_prefix'],'MTLSAudioP')
        bridge=self.make_bridge()
        bridge.set_transform=Mock(return_value={'ok':True})
        bridge.execute_compiled_plan([{'op':'transform','scale':90,'pane':'left'}],pane='right')
        bridge.set_transform.assert_called_once_with(scale=90,pane='left')

    def test_compiled_export_real_flow_calls_ready_once(self):
        bridge=self.make_bridge()
        dialog={'name':'导出','bounds':{'x':300,'y':150,'width':600,'height':500},'elements':[
            {'name':'ExportFileNameInput','description':'ExportFileNameInput','bounds':{'x':500,'y':220,'width':160,'height':24}},
            {'name':'ExportOkBtn','bounds':{'x':760,'y':600,'width':80,'height':30}}]}
        bridge.get_export_windows_ax=Mock(return_value=[dialog])
        bridge._paste_and_commit=Mock()
        bridge._inspect_post_export_dialogs=Mock(return_value=[])
        bridge.cfg.ffprobe=None
        with tempfile.TemporaryDirectory() as tmpdir, patch('jianying_mcp.bridge.clipboard_guard',side_effect=lambda text:nullcontext()), patch('jianying_mcp.bridge.time.sleep'), patch('jianying_mcp.bridge.run_with_idle_resume',side_effect=lambda step,fn,**kw:fn()):
            bridge.cfg.candidate_export_dirs=[pathlib.Path(tmpdir)]
            def click(x,y,count=1):
                if (x,y)==(800.0,615.0):
                    (pathlib.Path(tmpdir)/'demo.mp4').write_bytes(b'fresh-export')
            bridge.mouse_click=Mock(side_effect=click)
            result=bridge.execute_compiled_plan([{'op':'export','title':'demo','dest_dir':tmpdir}])
        self.assertTrue(result['ok'])
        bridge.ensure_ready.assert_called_once_with(fast=True)

    def test_untimed_named_cut_preserves_playhead_before_initial_selection(self):
        from jianying_mcp.compiler import compile_plan
        for compiled in (False, True):
            for batch in (False, True):
                for fps in (30, 60):
                    with self.subTest(compiled=compiled, batch=batch, fps=fps):
                        bridge = self.make_bridge()
                        state = {'tc':'00:00:02:00', 'selected':False, 'count':1, 'cut_at':None}
                        def status(*args, **kwargs):
                            return {**self.status(state['count'], inspector=state['selected']),
                                    'current_progress':state['tc']}
                        def select_clip(**kwargs):
                            state.update(tc='00:00:00:15', selected=True)
                            return {'selected':'MTLSVideoP:demo.mp4', 'selected_verified':True}
                        def seek(target_tc, **kwargs):
                            state['tc'] = target_tc
                            return {'exact':True}
                        def press(*args, **kwargs):
                            if args[-1] in ('cmd+b', 'cmd+shift+b'):
                                self.assertTrue(state['selected'])
                                state['cut_at'] = state['tc']
                                state['count'] += 1
                            return {'ok':True}
                        bridge.extract_status.side_effect = status
                        bridge.select_clip = Mock(side_effect=select_clip)
                        bridge.seek_tc = Mock(side_effect=seek)
                        bridge._run_ad.side_effect = press
                        args = {'clip_name':'demo.mp4', 'fps':fps, 'pane':'right'}
                        if compiled:
                            ops = [{'op':'batch_cut' if batch else 'cut', **args}]
                            selection = compile_plan(ops)['steps'][0]
                            self.assertEqual(selection['op'], 'select_clip')
                            self.assertTrue(selection['post_check']['preserve_playhead'])
                            self.assertEqual(selection['post_check']['fps'], fps)
                            self.assertTrue(bridge.execute_compiled_plan(ops)['ok'])
                        else:
                            bridge.cut_clip(**args, batch=batch)
                        self.assertEqual(state['cut_at'], '00:00:02:00')
                        bridge.select_clip.assert_called_once_with(
                            prefix='MTLSVideoP', index=0, clip_name='demo.mp4', pane='right')
                        bridge.seek_tc.assert_called_once_with(
                            '00:00:02:00', fps=fps, keep_selection=True, pane='right')

    def test_generic_cut_uses_live_audio_selection_over_stale_video_selector(self):
        for method, requested_track in (('run_shortcut', None), ('timeline_cmd', None),
                                        ('run_shortcut', 'MTLSAudioP'),
                                        ('run_shortcut', 'MTLSVideoP')):
            with self.subTest(method=method, requested_track=requested_track):
                bridge = self.make_bridge()
                bridge._last_selected_selector = {'track_prefix':'MTLSVideoP', 'clip_name':'demo.mp4', 'index':0}
                bridge._last_selected_clip = ('MTLSVideoP', 0)
                state = {'audio':2}
                def status(*args, **kwargs):
                    result = self.status(audio=state['audio'], inspector=False)
                    result['tracks']['MTLSAudioP'] = [
                        {'name':f'MTLSAudioP:audio{i}.wav', 'selected':i == 1}
                        for i in range(state['audio'])]
                    return result
                def press(*args, **kwargs):
                    if args[-1] == 'cmd+b':
                        state['audio'] += 1
                    return {'ok':True}
                bridge.extract_status.side_effect = status
                bridge._run_ad.side_effect = press
                kwargs = {'verify_track_delta':requested_track} if requested_track else {}
                if requested_track == 'MTLSVideoP':
                    with self.assertRaisesRegex(RuntimeError, 'verified target clip selection'):
                        bridge.run_shortcut('cut', **kwargs)
                    bridge._run_ad.assert_not_called()
                else:
                    result = getattr(bridge, method)('cut', **kwargs)
                    self.assertEqual(result['verified_track_prefix'], 'MTLSAudioP')
                    self.assertEqual(result['before_counts']['MTLSAudioP'], 2)
                    self.assertEqual(result['after_counts']['MTLSAudioP'], 3)
                    self.assertEqual(result['after_counts']['MTLSVideoP'], 1)

    def test_probed_first_clip_fps_rejects_slice_before_new_project(self):
        bridge = self.make_bridge()
        def probe(path, ffprobe_bin=None):
            self.assertEqual(ffprobe_bin, bridge.cfg.ffprobe)
            return {'path':str(path), 'fps':60 if path.name == 'first.mp4' else 24,
                    'duration_s':1.0, 'width':1920, 'height':1080}
        with patch('jianying_mcp.fcpxml_builder.probe_media', side_effect=probe) as media_probe, \
             patch('jianying_mcp.fcpxml_builder.build_fcpxml') as build:
            with self.assertRaisesRegex(ValueError, 'slice exceeds'):
                bridge.execute_compiled_plan([
                    {'op':'shortcut','command':'newProject'},
                    {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml',
                     'clips':[{'source_path':'first.mp4','duration_s':1.0},
                              {'source_path':'second.mp4','duration_s':1.04}]}])
            self.assertEqual([call.args[0] for call in media_probe.call_args_list],
                             [pathlib.Path('first.mp4'), pathlib.Path('second.mp4')])
            build.assert_not_called()
        bridge.ensure_ready.assert_not_called()
        bridge.get_main_window.assert_not_called()
        bridge.observe.assert_not_called()
        bridge._run_ad.assert_not_called()



class CgWindowProbeRegressionTests(unittest.TestCase):
    def make_bridge(self):
        return JianyingBridge(cfg=get_config(), guard=Mock())

    def test_cg_probe_starts_healthy(self):
        self.assertIs(self.make_bridge()._cg_probe_ok, True)

    def test_cg_probe_none_confirms_absence_and_recovers_health(self):
        bridge = self.make_bridge()
        bridge._cg_probe_ok = False
        with patch('jianying_mcp.bridge.subprocess.run',
                   return_value=subprocess.CompletedProcess(['swift'], 0, 'NONE\n', '')):
            self.assertIsNone(bridge._find_open_panel_cgwindow())
        self.assertIs(bridge._cg_probe_ok, True)

    def test_cg_probe_valid_panel_recovers_health_without_ax_window_query(self):
        bridge = self.make_bridge()
        bridge._cg_probe_ok = False
        bridge.list_jy_windows = Mock()
        panel = {'title':'打开', 'bounds':{'x':10, 'y':20, 'width':600, 'height':400},
                 'goto_sheet':{'x':30, 'y':40, 'width':400, 'height':240}}
        with patch('jianying_mcp.bridge.subprocess.run', return_value=subprocess.CompletedProcess(
                ['swift'], 0, json.dumps(panel) + '\n', '')):
            self.assertEqual(bridge._find_open_panel_cgwindow(), {'id':None, **panel})
        self.assertIs(bridge._cg_probe_ok, True)
        bridge.list_jy_windows.assert_not_called()

    def test_cg_probe_failures_are_distinct_from_confirmed_absence(self):
        failures = [
            subprocess.TimeoutExpired(['swift'], 8),
            subprocess.SubprocessError('probe failed'),
            OSError('swift unavailable'),
            subprocess.CompletedProcess(['swift'], 1, 'NONE\n', 'failed'),
            subprocess.CompletedProcess(['swift'], 0, '', ''),
            subprocess.CompletedProcess(['swift'], 0, ' \n', ''),
        ]
        failures.extend(subprocess.CompletedProcess(['swift'], 0, payload, '') for payload in (
            'not JSON', 'null', '[]', '{}', '{"bounds":[]}',
            '{"bounds":{"width":100}}', '{"bounds":{"width":"600"}}',
        ))
        for failure in failures:
            with self.subTest(failure=failure):
                bridge = self.make_bridge()
                bridge._cg_probe_ok = True
                kwargs = {'side_effect':failure} if isinstance(failure, Exception) else {'return_value':failure}
                with patch('jianying_mcp.bridge.subprocess.run', **kwargs):
                    self.assertIsNone(bridge._find_open_panel_cgwindow())
                self.assertIs(bridge._cg_probe_ok, False)

    def test_goto_wait_requires_healthy_probe_before_accepting_absence(self):
        bridge = self.make_bridge()
        retry_polls = []
        retry = Mock(side_effect=lambda:retry_polls.append(bridge._find_open_panel_cgwindow.call_count))
        observations = iter([(False, None)] * 3 + [(True, None)])
        def probe():
            bridge._cg_probe_ok, panel = next(observations)
            return panel
        bridge._find_open_panel_cgwindow = Mock(side_effect=probe)
        bridge._wait_goto_dismissed(retry, mode_label='test')
        self.assertEqual(bridge._find_open_panel_cgwindow.call_count, 4)
        self.assertEqual([call.args for call in bridge.guard.guarded_sleep.call_args_list], [(0.12,)] * 4)
        retry.assert_called_once_with()
        self.assertEqual(retry_polls, [3])

    def test_goto_wait_accepts_legacy_mock_without_probe_flag(self):
        bridge = self.make_bridge()
        del bridge._cg_probe_ok
        bridge._find_open_panel_cgwindow = Mock(return_value=None)
        retry = Mock()
        bridge._wait_goto_dismissed(retry, mode_label='test')
        bridge._find_open_panel_cgwindow.assert_called_once_with()
        retry.assert_not_called()


class PowerboxHidRegressionTests(unittest.TestCase):
    """Powerbox remains usable when its GoTo field cannot be accessed via AX."""

    def make_panel_bridge(self, *, width=500, returns_to_dismiss=1, reveal_on=None,
                          accessible=False, ax_set_success=True, confirms_to_accept=1):
        bridge = JianyingBridge(cfg=get_config(), guard=Mock())
        sheet = {'x':120, 'y':130, 'width':width, 'height':80}
        panel = {'id':'powerbox', 'title':'打开', 'accessible':accessible,
                 'bounds':{'x':100, 'y':100, 'width':600, 'height':400}}
        state = {'open':True, 'goto':reveal_on is None, 'returns':0, 'reveals':0,
                 'activation_states':[], 'confirms':0}
        events = []

        def current():
            if not state['open']:
                return None
            return {**panel, **({'goto_sheet':sheet} if state['goto'] else {})}

        def script(text, **kwargs):
            events.append(('script', text))
            if ' to activate' in text:
                state['activation_states'].append(state['goto'])
            if 'key code 5 using' in text:
                state['reveals'] += 1
                if reveal_on is None or state['reveals'] >= reveal_on:
                    state['goto'] = True
            if 'key code 36' in text:
                state['returns'] += 1
                if state['returns'] >= returns_to_dismiss:
                    state['goto'] = False

        def click(x, y, count=1):
            events.append(('click', x, y, count))
            if (x, y) == (640.0, 468.0):
                self.assertFalse(state['goto'], 'must dismiss GoTo before confirming')
                state['confirms'] += 1
                if state['confirms'] >= confirms_to_accept:
                    state['open'] = False

        bridge.list_jy_windows = Mock(side_effect=lambda:[current()])
        bridge._find_open_panel_cgwindow = Mock(side_effect=current)
        bridge._get_open_panel_window = Mock(side_effect=current)
        bridge._run_ad = Mock(return_value={'ok':False, 'error':{'code':'ACTION_NOT_SUPPORTED'}})
        if accessible:
            def run_ad(command, *args, **kwargs):
                if command == 'snapshot':
                    field = {'ref_id':'path', 'role':'textfield',
                             'native_id':{'value':'PathTextField'},
                             'bounds':{'x':130, 'y':140, 'width':280, 'height':24}}
                    return {'ok':True, 'data':{'tree':{'children':[field] if state['goto'] else []}}}
                if command == 'set-value':
                    events.append(('set-value', *args))
                return {'ok':ax_set_success}
            bridge._run_ad.side_effect = run_ad
        bridge._osascript = Mock(side_effect=script)
        bridge.mouse_click = Mock(side_effect=click)
        bridge._type_unicode_hid = Mock(side_effect=lambda text:events.append(('type', text)))
        bridge._paste_and_commit = Mock()
        bridge.guard.guarded_sleep.side_effect = lambda delay:events.append(('sleep', delay))
        bridge.dismiss_open_panel = Mock()
        return bridge, state, events

    def test_xpc_fallback_does_not_activate_when_goto_sheet_is_already_open(self):
        bridge, state, events = self.make_panel_bridge(accessible=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / 'demo.mp4'
            path.write_bytes(b'test')
            result = bridge._drive_open_panel_with_path(path, Mock())
        self.assertTrue(result['goto_already_open'])
        self.assertEqual(result['path_method'], 'hid_unicode_fallback')
        self.assertEqual(state['activation_states'], [])
        self.assertEqual(state['reveals'], 0)
        self.assertIn(('type', str(path.resolve())), events)

    def test_ax_path_activates_after_set_value_success_but_not_hid_fallback(self):
        for success in (True, False):
            with self.subTest(ax_set_success=success), tempfile.TemporaryDirectory() as tmpdir:
                bridge, state, events = self.make_panel_bridge(accessible=True, ax_set_success=success)
                path = pathlib.Path(tmpdir) / 'demo.mp4'
                path.write_bytes(b'test')
                result = bridge._drive_open_panel_with_path(path, Mock())
                self.assertEqual(result['path_method'], 'ax_set_value' if success else 'hid_unicode_fallback')
                self.assertEqual(state['activation_states'], [True] if success else [])
                self.assertIn(('set-value', 'path', str(path.resolve())),
                              [call.args for call in bridge._run_ad.call_args_list])
                if success:
                    activate = f'tell application "{bridge.cfg.process_name}" to activate'
                    set_index = events.index(('set-value', 'path', str(path.resolve())))
                    self.assertEqual(events[set_index + 1:set_index + 3],
                                     [('sleep', 0.2), ('script', activate)])
                    return_index = next(i for i, e in enumerate(events)
                                        if e[0] == 'script' and 'key code 36' in e[1])
                    self.assertLess(set_index + 2, return_index)
                    bridge._osascript.assert_any_call(activate, mutate=True)
                self.assertFalse(state['open'])

    def test_xpc_fallback_replaces_path_and_waits_before_relative_confirm(self):
        for width in (500, 80):
            with self.subTest(sheet_width=width), tempfile.TemporaryDirectory() as tmpdir:
                bridge, state, events = self.make_panel_bridge(width=width)
                path = pathlib.Path(tmpdir) / '素材-演示😀.mp4'
                path.write_bytes(b'test')
                trigger = Mock()
                result = bridge._drive_open_panel_with_path(path, trigger)
                trigger.assert_called_once()
                bridge._type_unicode_hid.assert_called_once_with(str(path.resolve()))
                bridge._paste_and_commit.assert_not_called()
                self.assertEqual(result['path_method'], 'hid_unicode_fallback')
                self.assertEqual(result['confirm_method'], 'relative_ok_click')
                self.assertTrue(any(c.args[0] == 'snapshot' for c in bridge._run_ad.call_args_list))
                click_index = events.index(('click', 120 + min(210.0, width * 0.45), 152.0, 3))
                backspace_index = next(i for i, e in enumerate(events) if e[0] == 'script' and 'key code 51' in e[1])
                type_index = events.index(('type', str(path.resolve())))
                autocomplete_index = events.index(('sleep', 0.7))
                return_index = next(i for i, e in enumerate(events) if e[0] == 'script' and 'key code 36' in e[1])
                self.assertEqual(events[click_index:return_index + 1], [
                    events[click_index], ('sleep', 0.15), events[backspace_index],
                    ('sleep', 0.15), events[type_index], ('sleep', 0.7), events[return_index],
                ])
                settle_index = events.index(('sleep', 0.40))
                confirm_index = events.index(('click', 640.0, 468.0, 1))
                self.assertEqual(sorted((click_index, backspace_index, type_index, autocomplete_index,
                                         return_index, settle_index, confirm_index)),
                                 [click_index, backspace_index, type_index, autocomplete_index,
                                  return_index, settle_index, confirm_index])
                self.assertFalse(state['open'])
                bridge.dismiss_open_panel.assert_not_called()

    def test_confirm_failure_cleans_up_and_raises_after_one_path_retry(self):
        for accessible in (False, True):
            with self.subTest(accessible=accessible), tempfile.TemporaryDirectory() as tmpdir:
                bridge, state, events = self.make_panel_bridge(
                    accessible=accessible, confirms_to_accept=99)
                path = pathlib.Path(tmpdir) / 'demo.mp4'
                path.write_bytes(b'test')
                trigger = Mock()
                with self.assertRaisesRegex(RuntimeError, re.escape(
                        "macOS NSOpenPanel did not accept file selection for 'demo.mp4' "
                        "(panel remained open after confirm)")):
                    bridge._drive_open_panel_with_path(path, trigger)
                trigger.assert_called_once_with()
                bridge.dismiss_open_panel.assert_called_once_with()
                self.assertTrue(state['open'])
                self.assertEqual(state['confirms'], 2)
                self.assertEqual(state['reveals'], 1)
                self.assertEqual(state['returns'], 4)
                self.assertEqual(events.count(('sleep', 0.40)), 2)
                self.assertEqual(bridge._type_unicode_hid.call_count, 1 if accessible else 2)
                bridge._type_unicode_hid.assert_called_with(str(path.resolve()))

    def test_confirm_retry_reenters_path_and_succeeds_without_cleanup(self):
        for accessible in (False, True):
            with self.subTest(accessible=accessible), tempfile.TemporaryDirectory() as tmpdir:
                bridge, state, events = self.make_panel_bridge(
                    accessible=accessible, confirms_to_accept=2)
                path = pathlib.Path(tmpdir) / 'demo.mp4'
                path.write_bytes(b'test')
                result = bridge._drive_open_panel_with_path(path, Mock())
                self.assertEqual(result['imported_file'], str(path.resolve()))
                self.assertEqual(result['confirm_method'], 'relative_ok_click')
                self.assertFalse(state['open'])
                self.assertEqual(state['confirms'], 2)
                self.assertEqual(state['reveals'], 1)
                self.assertEqual(state['returns'], 3)
                self.assertEqual(events.count(('sleep', 0.40)), 2)
                self.assertEqual(bridge._type_unicode_hid.call_count, 1 if accessible else 2)
                bridge._type_unicode_hid.assert_called_with(str(path.resolve()))
                bridge.dismiss_open_panel.assert_not_called()

    def test_confirm_waits_for_panel_to_disappear_before_retrying(self):
        bridge, state, _ = self.make_panel_bridge(confirms_to_accept=99)
        sleep = bridge.guard.guarded_sleep.side_effect
        polls = []

        def delayed_close(delay):
            sleep(delay)
            if state['confirms'] and delay == 0.3:
                polls.append(delay)
                if len(polls) == 2:
                    state['open'] = False

        bridge.guard.guarded_sleep.side_effect = delayed_close
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / 'demo.mp4'
            path.write_bytes(b'test')
            bridge._drive_open_panel_with_path(path, Mock())
        self.assertEqual(len(polls), 2)
        self.assertEqual(state['confirms'], 1)
        self.assertEqual(state['reveals'], 0)
        bridge._type_unicode_hid.assert_called_once()
        bridge.dismiss_open_panel.assert_not_called()

    def test_confirm_does_not_treat_failed_probe_as_panel_acceptance(self):
        bridge, state, _ = self.make_panel_bridge()
        click = bridge.mouse_click.side_effect

        def failed_probe_after_confirm(x, y, count=1):
            click(x, y, count)
            if not state['open']:
                bridge._cg_probe_ok = False

        bridge.mouse_click.side_effect = failed_probe_after_confirm
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / 'demo.mp4'
            path.write_bytes(b'test')
            with self.assertRaisesRegex(RuntimeError, 'confirmation probe failed'):
                bridge._drive_open_panel_with_path(path, Mock())
        self.assertEqual(state['confirms'], 1)
        self.assertEqual(state['reveals'], 0)
        bridge.dismiss_open_panel.assert_not_called()

    def test_xpc_fallback_retries_return_for_autocomplete(self):
        bridge, state, _ = self.make_panel_bridge(returns_to_dismiss=2)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / 'demo.srt'
            path.write_text('test', encoding='utf-8')
            result = bridge._drive_open_panel_with_path(path, Mock())
        self.assertEqual(state['returns'], 2)
        self.assertEqual(result['confirm_method'], 'relative_ok_click')
        bridge._type_unicode_hid.assert_called_once()

    def test_xpc_fallback_reveals_missing_sheet_before_typing(self):
        # The third shortcut exercises the fallback after the first two attempts.
        for reveal_on in (1, 3):
            with self.subTest(reveal_on=reveal_on), tempfile.TemporaryDirectory() as tmpdir:
                bridge, state, events = self.make_panel_bridge(reveal_on=reveal_on)
                path = pathlib.Path(tmpdir) / 'demo.mp4'
                path.write_bytes(b'test')
                result = bridge._drive_open_panel_with_path(path, Mock())
                self.assertEqual(state['reveals'], reveal_on)
                self.assertEqual(result['path_method'], 'hid_unicode_fallback')
                self.assertEqual(state['activation_states'], [False] * (1 if reveal_on == 1 else 2))
                reveal_index = max(i for i, e in enumerate(events)
                                   if e[0] == 'script' and 'key code 5 using' in e[1])
                click_index = next(i for i, e in enumerate(events) if e[0] == 'click' and e[3] == 3)
                self.assertFalse(any(e[0] == 'script' and ' to activate' in e[1]
                                     for e in events[reveal_index + 1:]))
                settle_delay = 0.35 if reveal_on == 1 else 0.45
                self.assertIn(('sleep', settle_delay), events[reveal_index + 1:click_index])
                if reveal_on == 3:
                    self.assertEqual(events[reveal_index - 3:reveal_index], [
                        ('script', f'tell application "{bridge.cfg.process_name}" to activate'),
                        ('sleep', 0.2), ('click', 400.0, 118.0, 1),
                    ])
                self.assertTrue(any(event[0] == 'type' for event in events))

    def test_xpc_fallback_aborts_without_sheet_or_when_sheet_stays_open(self):
        for kwargs in ({'reveal_on':99}, {'returns_to_dismiss':99}):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as tmpdir:
                bridge, state, events = self.make_panel_bridge(**kwargs)
                path = pathlib.Path(tmpdir) / 'demo.mp4'
                path.write_bytes(b'test')
                with self.assertRaisesRegex(RuntimeError, 'GoTo|Go to|go.to|goto'):
                    bridge._drive_open_panel_with_path(path, Mock())
                self.assertNotIn(('click', 640.0, 468.0, 1), events)
                self.assertTrue(state['open'])
                if 'reveal_on' in kwargs:
                    bridge._type_unicode_hid.assert_not_called()
                    self.assertEqual(state['reveals'], 3)

    def test_ax_path_aborts_after_eight_polls_when_goto_stays_open(self):
        bridge, state, events = self.make_panel_bridge(accessible=True, returns_to_dismiss=99)
        current = bridge._find_open_panel_cgwindow.side_effect
        polls = []
        def probe():
            if state['returns']:
                polls.append(state['returns'])
            return current()
        bridge._find_open_panel_cgwindow.side_effect = probe
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / 'demo.mp4'
            path.write_bytes(b'test')
            with self.assertRaisesRegex(RuntimeError, r'GoTo sheet did not dismiss or probe failed \(ax_set_value\)'):
                bridge._drive_open_panel_with_path(path, Mock())
        self.assertEqual(len(polls), 8)
        self.assertEqual(polls, [1, 1, 1, 2, 2, 2, 2, 2])
        self.assertEqual(state['returns'], 2)
        self.assertNotIn(('click', 640.0, 468.0, 1), events)
        self.assertFalse(any(call.args[0] == 'click' for call in bridge._run_ad.call_args_list))
        self.assertTrue(state['open'])
        bridge.dismiss_open_panel.assert_not_called()

    def test_ax_and_hid_paths_abort_on_cgwindow_probe_failure(self):
        failures = {
            'timeout': subprocess.TimeoutExpired(['swift'], 8),
            'nonzero': subprocess.CompletedProcess(['swift'], 1, 'NONE\n', 'failed'),
            'invalid_json': subprocess.CompletedProcess(['swift'], 0, 'not JSON', ''),
        }
        for accessible in (True, False):
            mode = 'ax_set_value' if accessible else 'hid_unicode_fallback'
            for kind, failure in failures.items():
                with self.subTest(mode=mode, failure=kind), tempfile.TemporaryDirectory() as tmpdir:
                    bridge, state, events = self.make_panel_bridge(accessible=accessible)
                    current = bridge._find_open_panel_cgwindow.side_effect
                    def probe():
                        if not state['returns']:
                            return current()
                        return JianyingBridge._find_open_panel_cgwindow(bridge)
                    bridge._find_open_panel_cgwindow.side_effect = probe
                    path = pathlib.Path(tmpdir) / 'demo.mp4'
                    path.write_bytes(b'test')
                    kwargs = {'side_effect':failure} if isinstance(failure, Exception) else {'return_value':failure}
                    with patch('jianying_mcp.bridge.subprocess.run', **kwargs) as run:
                        with self.assertRaisesRegex(RuntimeError, re.escape(
                                f'macOS NSOpenPanel GoTo sheet did not dismiss or probe failed ({mode})')):
                            bridge._drive_open_panel_with_path(path, Mock())
                    self.assertEqual(run.call_count, 8)
                    self.assertIs(bridge._cg_probe_ok, False)
                    self.assertEqual(state['returns'], 2)
                    self.assertNotIn(('click', 640.0, 468.0, 1), events)
                    self.assertFalse(any(call.args[0] == 'click' for call in bridge._run_ad.call_args_list))
                    self.assertTrue(state['open'])
                    bridge.dismiss_open_panel.assert_not_called()

    def test_unicode_hid_posts_ascii_cjk_and_surrogate_pairs_and_releases_events(self):
        bridge = JianyingBridge(cfg=get_config(), guard=Mock())
        cg, cf = Mock(), Mock()
        created, typed, posted, released, pauses = [], [], [], [], []

        def create(source, keycode, down):
            event = len(created) + 1
            created.append((event, source, keycode, down))
            return event

        cg.CGEventCreateKeyboardEvent.side_effect = create
        cg.CGEventKeyboardSetUnicodeString.side_effect = lambda event, size, units:typed.append(
            (event, tuple(units[i] for i in range(size))))
        cg.CGEventPost.side_effect = lambda tap, event:posted.append((tap, event))
        cf.CFRelease.side_effect = released.append
        text = '/a/素材😀.srt'
        def sleep(delay):
            bridge.guard.begin_ai_action.assert_called_once_with('keyboard')
            bridge.guard.end_ai_action.assert_not_called()
            pauses.append((delay, len(posted), len(released)))

        with patch('jianying_mcp.bridge._ensure_cg', return_value=(cg, cf)), \
                patch('jianying_mcp.bridge.time.sleep', side_effect=sleep):
            bridge._type_unicode_hid(text)
        expected_units = []
        for char in text:
            raw = char.encode('utf-16-le')
            units = tuple(int.from_bytes(raw[i:i + 2], 'little') for i in range(0, len(raw), 2))
            expected_units.extend([units, units])
        self.assertEqual([units for _, units in typed], expected_units)
        self.assertEqual([down for _, _, _, down in created], [True, False] * len(text))
        self.assertTrue(all(source is None and keycode == 0 for _, source, keycode, _ in created))
        self.assertEqual(posted, [(0, event) for event, *_ in created])
        self.assertEqual(released, [event for event, *_ in created])
        self.assertEqual(pauses, [(0.006, 2 * i, 2 * i) for i in range(1, len(text) + 1)])
        bridge.guard.begin_ai_action.assert_called_once_with('keyboard')
        bridge.guard.end_ai_action.assert_called_once_with('keyboard')
        bridge.guard.mark_committed.assert_any_call('hid_unicode')

    def test_unicode_hid_custom_delay_and_nonpositive_delay(self):
        for delay in (0.02, 0, -0.001):
            with self.subTest(delay=delay):
                bridge = JianyingBridge(cfg=get_config(), guard=Mock())
                cg, cf = Mock(), Mock()
                with patch('jianying_mcp.bridge._ensure_cg', return_value=(cg, cf)), \
                        patch('jianying_mcp.bridge.time.sleep') as sleep:
                    bridge._type_unicode_hid('中😀', char_delay_s=delay)
                self.assertEqual(cg.CGEventPost.call_count, 4)
                self.assertEqual([call.args for call in sleep.call_args_list],
                                 [(delay,), (delay,)] if delay > 0 else [])

    def test_unicode_hid_releases_each_event_and_ends_guard_on_failure(self):
        for failure in ('create', 'set', 'post', 'second_create', 'null_event', 'init'):
            with self.subTest(failure=failure):
                bridge = JianyingBridge(cfg=get_config(), guard=Mock())
                cg, cf = Mock(), Mock()
                cg.CGEventCreateKeyboardEvent.return_value = 123
                error = RuntimeError('injected HID failure')
                if failure == 'create':
                    cg.CGEventCreateKeyboardEvent.side_effect = error
                elif failure == 'set':
                    cg.CGEventKeyboardSetUnicodeString.side_effect = error
                elif failure == 'post':
                    cg.CGEventPost.side_effect = error
                elif failure == 'second_create':
                    cg.CGEventCreateKeyboardEvent.side_effect = [123, error]
                elif failure == 'null_event':
                    cg.CGEventCreateKeyboardEvent.return_value = None
                with patch('jianying_mcp.bridge._ensure_cg', return_value=(cg, cf),
                           side_effect=error if failure == 'init' else None):
                    with self.assertRaises(RuntimeError):
                        bridge._type_unicode_hid('中')
                bridge.guard.begin_ai_action.assert_called_once_with('keyboard')
                bridge.guard.end_ai_action.assert_called_once_with('keyboard')
                if failure in ('set', 'post', 'second_create'):
                    cf.CFRelease.assert_called_once_with(123)
                else:
                    cf.CFRelease.assert_not_called()


class VerifiedCompilerRegressionTests(unittest.TestCase):
    """Offline reproductions for the nine verified compiler-review findings."""

    def make_bridge(self):
        bridge = ShortcutBridgeTests.make_bridge(self)
        bridge.get_blocking_modals_ax = Mock(return_value=[])
        bridge.list_jy_windows = Mock(return_value=[
            {'id':'w1','title':'Editor','bounds':self.bounds,'is_focused':True}])
        return bridge

    status = staticmethod(ShortcutBridgeTests.status)

    def test_protocol_reads_timeout_for_missing_line_and_truncated_body(self):
        from types import SimpleNamespace
        for payload, reader in ((b'{"id":1}', _read_ndjson),
                                (b'Content-Length: 40\r\n\r\n{}', _read_content_length)):
            with self.subTest(payload=payload):
                read_fd, write_fd = os.pipe()
                with os.fdopen(read_fd, 'rb') as stdout:
                    try:
                        os.write(write_fd, payload)
                        proc = SimpleNamespace(stdout=stdout)
                        started = time.monotonic()
                        with self.assertRaisesRegex(AssertionError, 'Timed out'):
                            reader(proc, timeout_sec=0.03)
                        self.assertLess(time.monotonic() - started, 1.0)
                    finally:
                        os.close(write_fd)

    def test_protocol_reader_preserves_prefetched_responses(self):
        from types import SimpleNamespace
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, 'rb') as stdout:
            try:
                os.write(write_fd, b'{"id":1}\n{"id":2}\n')
                proc = SimpleNamespace(stdout=stdout)
                self.assertEqual(_read_ndjson(proc, timeout_sec=0.1), {'id':1})
                self.assertEqual(_read_ndjson(proc, timeout_sec=0.1), {'id':2})
            finally:
                os.close(write_fd)

    def test_invalid_late_arguments_abort_before_step_zero(self):
        invalid = [
            {'op':'animation'}, {'op':'animation','card_name':17},
            {'op':'animation','card_name':'渐显','category':'unsupported'},
            {'op':'transform','scale':'110'}, {'op':'transform','keyframe':'false'},
            {'op':'color','params':{'temp':'red'}}, {'op':'audio','mute':'false'},
            {'op':'speed','speed':2,'tone_change':'false'},
            {'op':'export','title':'x','dest_dir':'/tmp','overwrite':'false'},
            {'op':'style_subtitles','apply_all':'false'}, {'op':'style_subtitles','apply_all':False},
            {'op':'import_media','path':'/tmp/a.mp4','add_to_timeline':'false'},
            {'op':'select_clip','prefix':9}, {'op':'seek','timecode':'invalid'},
            {'op':'panel_card','tab':'特效','card_name':False},
            {'op':'return_home','timeout_sec':'30'},
            {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml','clips':[{'has_audio':'false'}]},
            {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml','source_path':'/tmp/a.mp4',
                'media_overrides':{'/tmp/a.mp4':{'width':1920}}},
            {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml','source_path':'/tmp/a.mp4',
                'clips':[{'start_s':2,'end_s':1}],
                'media_overrides':{'/tmp/a.mp4':{'path':'/tmp/a.mp4','width':1920,'height':1080,'fps':30,'duration_s':10.0}}},
            {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml','source_path':'/tmp/a.mp4',
                'clips':[{'start_s':9,'duration_s':3,'source_duration_s':10}],'width':1920,'height':1080},
        ]
        for bad in invalid:
            with self.subTest(bad=bad):
                bridge = self.make_bridge()
                with self.assertRaises((ValueError, RuntimeError)):
                    bridge.execute_compiled_plan([{'op':'shortcut','command':'crop'}, bad])
                bridge.ensure_ready.assert_not_called()
                bridge._run_ad.assert_not_called()

    def test_server_rejects_invalid_late_step_before_gui_wrapper(self):
        fake = Mock()
        with patch('jianying_mcp.server.JianyingBridge', return_value=fake), \
             patch('jianying_mcp.server.run_with_idle_resume') as gui:
            server = create_server()
            with self.assertRaises((ValueError, RuntimeError)):
                server.tools['jianying_run_compiled_plan'].handler({
                    'ops':[{'op':'shortcut','command':'crop'},{'op':'animation'}]})
            gui.assert_not_called()
            fake.execute_compiled_plan.assert_not_called()

    def test_direct_bridge_string_booleans_are_rejected_before_gui(self):
        bridge = self.make_bridge()
        with self.assertRaises(ValueError):
            bridge.export_blind('existing', '/tmp', overwrite='false')
        with self.assertRaises(ValueError):
            bridge.set_audio_inspector(mute='false')
        bridge.ensure_ready.assert_not_called()
        bridge._run_ad.assert_not_called()

    def test_cached_editor_rejects_sheet_modal_window_change_and_home(self):
        for changed in ('sheet','modal','identity','bounds','home','open_window','export_window'):
            with self.subTest(changed=changed):
                bridge = self.make_bridge()
                state = ('w1', dict(self.bounds), self.snap, [])
                with bridge._reuse_ready(state):
                    if changed == 'sheet':
                        self.snap['tree']['children'].append({'name':'Blocked','role':'sheet'})
                    elif changed == 'modal':
                        bridge.get_blocking_modals_ax.return_value = [{'name':'Blocking'}]
                    elif changed == 'identity':
                        bridge.get_main_window.return_value = ('w2', self.bounds)
                    elif changed == 'bounds':
                        bridge.get_main_window.return_value = ('w1', {**self.bounds,'width':900})
                    elif changed == 'home':
                        self.snap['tree']['children'] = [{'name':'HomePageDraft'}]
                    else:
                        bridge.list_jy_windows.return_value.append({'id':'dialog','title':'打开' if changed == 'open_window' else '导出视频'})
                    with self.assertRaises(RuntimeError):
                        bridge.run_shortcut('crop')
                bridge._run_ad.assert_not_called()

    def test_cold_fast_editor_rejects_blocking_modal_without_cleanup(self):
        for block in ('sheet', 'external'):
            with self.subTest(block=block):
                bridge = self.make_bridge()
                bridge.ensure_ready = lambda **kwargs: JianyingBridge.ensure_ready(bridge, **kwargs)
                if block == 'sheet':
                    self.snap['tree']['children'].append({'role':'sheet','name':'Block'})
                else:
                    bridge.get_blocking_modals_ax.return_value = [{'name':'Block'}]
                with self.assertRaises(RuntimeError):
                    bridge.run_shortcut('crop')
                bridge._run_ad.assert_not_called()
                bridge.dismiss_blocking_modals.assert_not_called()
                bridge.dismiss_open_panel.assert_not_called()
                bridge.dismiss_export_dialogs.assert_not_called()

    def test_return_home_then_crop_rejected_without_sending_crop(self):
        bridge = self.make_bridge()
        def home(**kwargs):
            self.snap['tree']['children'] = [{'name':'HomePageDraft'}]
            bridge.ensure_ready.return_value = ('w1', self.bounds, self.snap, [])
            return {'on_home':True}
        bridge.return_to_home = Mock(side_effect=home)
        with self.assertRaises(RuntimeError):
            bridge.execute_compiled_plan([{'op':'return_home'},{'op':'shortcut','command':'crop'}])
        bridge.return_to_home.assert_called_once()
        bridge._run_ad.assert_not_called()

    def test_offscreen_named_clip_never_clamped_into_selected_success(self):
        bridge = self.make_bridge()
        status = self.status()
        status['tracks'] = {'MTLSVideoP':[
            {'name':'MTLSVideoP:offscreen.mp4','bounds':{'x':4000,'y':730,'width':120,'height':60},'selected':False}]}
        bridge.extract_status.side_effect = None
        bridge.extract_status.return_value = status
        with self.assertRaises(RuntimeError):
            bridge.select_clip(clip_name='offscreen.mp4')
        bridge.mouse_click.assert_not_called()

    def test_static_inspector_headers_do_not_prove_target_selection(self):
        bridge = self.make_bridge()
        status = self.status()
        status['tracks'] = {'MTLSVideoP':[
            {'name':'MTLSVideoP:demo.mp4','bounds':{'x':300,'y':730,'width':120,'height':60},'selected':False}]}
        status['inspector_sample'] = [{'name':'video_base'}, {'name':'设置'}, {'name':'Editor'}]
        bridge.extract_status.side_effect = None
        bridge.extract_status.return_value = status
        try:
            result = bridge.select_clip(clip_name='demo.mp4')
        except RuntimeError:
            return
        self.assertFalse(result['selected_verified'])

    def _recovery_bridge(self):
        bridge = self.make_bridge()
        state = {'selected':1,'tc':'00:00:01:00','seeks':0,'count':2,'cut':False}
        selections = []
        def status(*args, **kwargs):
            result = self.status(state['count'])
            result['current_progress'] = state['tc']
            result['tracks'] = {'MTLSVideoP':[
                {'name':'MTLSVideoP:demo.mp4',
                 'bounds':{'x':300+i*180,'y':730,'width':120,'height':60},
                 'selected':state['selected'] == i} for i in range(2)]}
            return result
        def select_clip(prefix='MTLSVideoP', index=0, clip_name=None, pane='auto'):
            selections.append((prefix, clip_name, index))
            state.update(selected=index, tc='00:00:01:00')
            return {'selected':'MTLSVideoP:demo.mp4','matched_clip_name':'MTLSVideoP:demo.mp4','selected_verified':True}
        def seek(target_tc, fps=30, keep_selection=False, pane='auto'):
            state['seeks'] += 1
            state['tc'] = target_tc
            if state['seeks'] == 1:
                state['selected'] = None
            return {'exact':True,'after_progress':target_tc}
        def press(*args, **kwargs):
            if args[-1] in ('cmd+b','cmd+shift+b'):
                self.assertEqual(state['tc'], '00:00:02:00')
                self.assertEqual(state['selected'], 1)
                state.update(count=3, cut=True)
            return {'ok':True}
        bridge.extract_status.side_effect = status
        bridge.select_clip = Mock(side_effect=select_clip)
        bridge.seek_tc = Mock(side_effect=seek)
        bridge._run_ad.side_effect = press
        return bridge, state, selections

    def test_recovery_reseeks_and_preserves_duplicate_index_direct_and_compiled(self):
        for compiled in (False, True):
            for batch in (False, True):
                with self.subTest(compiled=compiled,batch=batch):
                    bridge, state, selections = self._recovery_bridge()
                    args = {'clip_name':'demo.mp4','index':1,'timecode':'00:00:02:00','batch':batch}
                    result = (bridge.execute_compiled_plan([{'op':'cut',**args}]) if compiled
                              else bridge.cut_clip(**args))
                    self.assertTrue(state['cut'])
                    self.assertGreaterEqual(state['seeks'], 2)
                    self.assertGreaterEqual(len(selections), 2)
                    self.assertTrue(all(index == 1 for _, _, index in selections))
                    self.assertTrue(result.get('ok', True))

    def test_cut_rejects_other_selected_clip_even_with_growing_track_count(self):
        bridge, state, _ = self._recovery_bridge()
        def wrong_selection(**kwargs):
            state['selected'] = 0
            return {'selected':'MTLSVideoP:demo.mp4','selected_verified':True}
        bridge.select_clip.side_effect = wrong_selection
        with self.assertRaises(RuntimeError):
            bridge.cut_clip(clip_name='demo.mp4', index=1)
        self.assertFalse(state['cut'])

    def test_parse_valid_tc_checks_format_ranges_and_conversion(self):
        from jianying_mcp.bridge import _parse_valid_tc
        for raw_tc in (None, '', 123, 'not-a-timecode', '0:00:00:00',
                       '00:00:00:00\n', '00:60:00:00', '00:00:60:00', '00:00:02:30',
                       '00:00:02:99', '00:00:00:-1'):
            with self.subTest(raw_tc=raw_tc):
                self.assertIsNone(_parse_valid_tc(raw_tc, 30))
        for raw_tc, fps in (('00:00:00:00', 30), ('123:59:59:29', 30),
                            ('00:00:02:59', 60)):
            with self.subTest(raw_tc=raw_tc, fps=fps):
                self.assertIs(_parse_valid_tc(raw_tc, fps), raw_tc)
        with patch('jianying_mcp.bridge.tc_to_frames', side_effect=ValueError('unreadable')):
            self.assertIsNone(_parse_valid_tc('00:00:02:00', 30))

    def test_untimed_cut_aborts_before_selection_when_current_progress_unreadable(self):
        for compiled in (False, True):
            for batch in (False, True):
                for raw_tc in (None, '', 'not-a-timecode', '00:00:02:99'):
                    with self.subTest(compiled=compiled, batch=batch, raw_tc=raw_tc):
                        bridge = self.make_bridge()
                        bridge.extract_status.side_effect = lambda *a, **kw: {
                            **self.status(), 'current_progress':raw_tc}
                        bridge.select_clip = Mock(return_value={
                            'selected':'MTLSVideoP:demo.mp4', 'selected_verified':True})
                        bridge.seek_tc = Mock()
                        with self.assertRaisesRegex(RuntimeError, 'current_progress'):
                            if compiled:
                                bridge.execute_compiled_plan([
                                    {'op':'batch_cut' if batch else 'cut', 'clip_name':'demo.mp4'}])
                            else:
                                bridge.cut_clip(clip_name='demo.mp4', batch=batch)
                        bridge.select_clip.assert_not_called()
                        bridge.seek_tc.assert_not_called()
                        bridge._run_ad.assert_not_called()

    def test_next_cut_then_named_cut_aborts_on_invalid_navigation_progress(self):
        for raw_tc in ('not-a-timecode', '00:00:02:99', '', None):
            with self.subTest(raw_tc=raw_tc):
                bridge = self.make_bridge()
                state = {'tc':'00:00:01:00'}
                def press(*args, **kwargs):
                    if args[-1] == 'down':
                        state['tc'] = raw_tc
                    return {'ok':True}
                bridge.extract_status.side_effect = lambda *a, **kw: {
                    **self.status(), 'current_progress':state['tc']}
                bridge._run_ad.side_effect = press
                bridge.select_clip = Mock(return_value={'selected_verified':True})
                bridge.seek_tc = Mock(return_value={'exact':True})
                bridge._verify_cut_context = Mock(wraps=bridge._verify_cut_context)
                with self.assertRaisesRegex(RuntimeError, 'current_progress'):
                    bridge.execute_compiled_plan([
                        {'op':'next_cut'}, {'op':'cut', 'clip_name':'demo.mp4'}])
                bridge.select_clip.assert_not_called()
                bridge.seek_tc.assert_not_called()
                bridge._verify_cut_context.assert_not_called()
                self.assertIn('down', [call.args[-1] for call in bridge._run_ad.call_args_list])
                self.assertNotIn('cmd+b', [call.args[-1] for call in bridge._run_ad.call_args_list])

    def test_seek_then_untimed_cut_rejects_cached_target_at_cut_fps(self):
        for selector in ({'clip_name':'demo.mp4'}, {}):
            with self.subTest(selector=selector):
                bridge = self.make_bridge()
                bridge.select_clip = Mock(return_value={'selected_verified':True})
                bridge.seek_tc = Mock(return_value={'exact':True})
                bridge._verify_cut_context = Mock(wraps=bridge._verify_cut_context)
                bridge.run_shortcut = Mock(wraps=bridge.run_shortcut)
                with self.assertRaises(RuntimeError):
                    bridge.execute_compiled_plan([
                        {'op':'seek', 'timecode':'00:00:02:29', 'fps':30},
                        {'op':'cut', 'fps':24, **selector}])
                bridge.select_clip.assert_not_called()
                bridge.seek_tc.assert_called_once_with(
                    target_tc='00:00:02:29', fps=30, keep_selection=True, pane='auto')
                bridge._verify_cut_context.assert_not_called()
                bridge.run_shortcut.assert_not_called()
                bridge._run_ad.assert_not_called()

    def test_cut_recovery_aborts_before_selection_when_current_progress_unreadable(self):
        for raw_tc in (None, '', 'not-a-timecode', '00:00:02:99'):
            with self.subTest(raw_tc=raw_tc):
                bridge = self.make_bridge()
                bridge.extract_status.side_effect = lambda *a, **kw: {
                    **self.status(inspector=False), 'current_progress':raw_tc}
                bridge.select_clip = Mock(return_value={
                    'selected':'MTLSVideoP:demo.mp4', 'selected_verified':True})
                bridge.seek_tc = Mock()
                with self.assertRaisesRegex(RuntimeError, 'current_progress'):
                    bridge._verify_cut_context(
                        {'track_prefix':'MTLSVideoP', 'clip_name':'demo.mp4', 'index':0},
                        None, 30, 'auto')
                bridge.select_clip.assert_not_called()
                bridge.seek_tc.assert_not_called()
                bridge._run_ad.assert_not_called()

    def test_cut_recovery_reseeks_when_post_selection_progress_is_invalid(self):
        for raw_tc in (None, '', 'not-a-timecode', '00:00:02:99'):
            with self.subTest(raw_tc=raw_tc):
                bridge = self.make_bridge()
                expected_tc = '00:00:02:00'
                bridge.extract_status.side_effect = [
                    {**self.status(inspector=False), 'current_progress':expected_tc},
                    {**self.status(), 'current_progress':raw_tc},
                    {**self.status(), 'current_progress':expected_tc},
                ]
                bridge.select_clip = Mock(return_value={'selected_verified':True})
                bridge.seek_tc = Mock(return_value={'exact':True})
                _, _, status = bridge._verify_cut_context(
                    {'track_prefix':'MTLSVideoP', 'clip_name':'demo.mp4', 'index':0},
                    None, 30, 'auto')
                self.assertEqual(status['current_progress'], expected_tc)
                bridge.select_clip.assert_called_once()
                bridge.seek_tc.assert_called_once_with(
                    expected_tc, fps=30, keep_selection=True, pane='auto')
                bridge._run_ad.assert_not_called()

    def test_missing_media_aborts_compiled_plan_before_new_project(self):
        bridge = self.make_bridge()
        bridge.cfg.ffprobe = 'ffprobe'
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch('jianying_mcp.fcpxml_builder.build_fcpxml') as build:
            source = str(pathlib.Path(tmpdir) / 'nonexistent.mp4')
            with self.assertRaisesRegex(FileNotFoundError, 'Media file not found'):
                bridge.execute_compiled_plan([
                    {'op':'shortcut', 'command':'newProject'},
                    {'op':'build_fcpxml', 'output_path':str(pathlib.Path(tmpdir) / 'a.fcpxml'),
                     'source_path':source}])
            build.assert_not_called()
        bridge.ensure_ready.assert_not_called()
        bridge.get_main_window.assert_not_called()
        bridge.observe.assert_not_called()
        bridge._run_ad.assert_not_called()

    def test_verify_media_reraises_probe_failure_but_dry_run_keeps_fallback(self):
        from jianying_mcp.compiler import compile_plan
        ops = [{'op':'build_fcpxml', 'output_path':'/tmp/a.fcpxml',
                'source_path':'/tmp/a.mp4'}]
        for reason in ('Media file not found', 'ffprobe binary not found'):
            with self.subTest(reason=reason):
                error = FileNotFoundError(reason)
                with patch('jianying_mcp.fcpxml_builder.probe_media', side_effect=error):
                    self.assertEqual(compile_plan(ops)['steps'][0]['op'], 'build_fcpxml')
                    self.assertEqual(compile_plan(ops, verify_media=False)['steps'][0]['op'], 'build_fcpxml')
                    with self.assertRaises(FileNotFoundError) as raised:
                        compile_plan(ops, verify_media=True)
                    self.assertIs(raised.exception, error)

    def test_offline_build_and_home_import_do_not_require_open_editor(self):
        bridge = self.make_bridge()
        bridge.ensure_ready.side_effect = AssertionError('No editor may be required')
        with patch('jianying_mcp.fcpxml_builder.build_fcpxml', return_value={'ok':True}) as build:
            result = bridge.execute_compiled_plan([{'op':'build_fcpxml','output_path':'/tmp/a.fcpxml','source_path':'/tmp/a.mp4',
                                                   'media_overrides':{'/tmp/a.mp4':{'path':'/tmp/a.mp4','width':1920,'height':1080,'fps':30,'duration_s':2.0}}}])
        self.assertTrue(result['ok'])
        build.assert_called_once()
        bridge.ensure_ready.assert_not_called()
        bridge.get_main_window.assert_not_called()
        bridge._run_ad.assert_not_called()
        home = {'tree':{'name':'Home','children':[{'name':'HomePageDraft'}]}}
        bridge.observe.return_value = {'data':{'snapshot':home}}
        bridge.import_fcpxml = Mock(return_value={'ok':True,'window_id':'w2'})
        result = bridge.execute_compiled_plan([{'op':'import_fcpxml','path':'/tmp/a.fcpxml'}])
        self.assertTrue(result['ok'])
        bridge.import_fcpxml.assert_called_once()
        bridge.ensure_ready.assert_not_called()

    def test_home_new_project_shortcut_and_server_offline_wrapper(self):
        bridge = self.make_bridge()
        bridge.ensure_ready.side_effect = AssertionError("No editor may be required")
        bridge.observe.return_value = {'data':{'snapshot':{'tree':{'name':'Home','children':[]}}}}
        result = bridge.execute_compiled_plan([{'op':'shortcut','command':'newProject'}])
        self.assertTrue(result['ok'])
        bridge.ensure_ready.assert_not_called()
        self.assertEqual(bridge._run_ad.call_args.args[-1], 'cmd+n')
        with patch('jianying_mcp.server.JianyingBridge', return_value=bridge), \
             patch('jianying_mcp.server.run_with_idle_resume') as gui, \
             patch('jianying_mcp.fcpxml_builder.build_fcpxml', return_value={'ok':True}):
            server = create_server()
            server.tools['jianying_run_compiled_plan'].handler({'ops':[
                {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml','source_path':'/tmp/a.mp4',
                 'media_overrides':{'/tmp/a.mp4':{'path':'/tmp/a.mp4','width':1920,'height':1080,'fps':30,'duration_s':2.0}}}]})
            gui.assert_not_called()

    def test_shortcut_fallback_telemetry_and_strict_mode(self):
        for strict in (False,True):
            with self.subTest(strict=strict):
                bridge = self.make_bridge()
                bridge._run_ad.side_effect = RuntimeError('shortcut transport failed')
                nodes = [{'name':'videoSpeedSpinBox','bounds':{'x':1100,'y':150,'width':70,'height':24}}]
                bridge._select_inspector_tab = Mock(return_value=('video_speed',nodes,{'inspector_min_x':1000}))
                bridge._write_spinbox_xy = Mock(return_value={'after':'2.0'})
                bridge._blur_inspector_keep_selection = Mock()
                if strict:
                    with self.assertRaises(RuntimeError):
                        bridge.execute_compiled_plan([{'op':'speed','speed':2}], strict_shortcuts=True)
                    bridge._select_inspector_tab.assert_not_called()
                else:
                    step = bridge.execute_compiled_plan([{'op':'speed','speed':2}])['steps'][0]
                    self.assertEqual(step['requested_mode'], 'shortcut')
                    self.assertEqual(step['actual_mode'], 'fallback_ax')
                    self.assertEqual(step['mode'], step['actual_mode'])
                    self.assertIn('shortcut transport failed', str(step['exception_summary']))
                    self.assertTrue(step['fallback_reason'])

    def test_report_registers_successful_and_partially_completed_compiled_substeps(self):
        steps = [
            {'index':0,'op':'transform','args':{'scale':110},'result':{},'ok':True},
            {'index':1,'op':'color','args':{'params':{'temp':2}},'result':{},'ok':True},
            {'index':2,'op':'audio','args':{'volume_db':-3},'result':{},'ok':True},
            {'index':3,'op':'speed','args':{'speed':2},'result':{'speed':2},'ok':True},
            {'index':4,'op':'cut','args':{'clip_name':'demo.mp4','index':1},'result':{'after_counts':{'MTLSVideoP':3}},'ok':True},
            {'index':5,'op':'export','args':{'title':'demo','dest_dir':'/tmp','fmt':'mp4'},'result':{'ok':True,'exported_path':'/tmp/demo.mp4'},'ok':True},
        ]
        for partial in (False,True):
            with self.subTest(partial=partial):
                ledger = ReportSessionLedger()
                returned = list(steps)
                if partial:
                    returned.append({'index':6,'op':'export','args':{'title':'failed','dest_dir':'/tmp'},'result':{},'ok':False,'error':'blocked'})
                ledger.record_operation('jianying_run_compiled_plan', {'ops':[]},
                    {'ok':not partial,'steps':returned}, status='error' if partial else 'ok', error='blocked' if partial else None)
                self.assertEqual(ledger.transforms, [{'scale':110}])
                self.assertEqual(ledger.color_adjustments[0]['params'], {'temp':2})
                self.assertEqual(ledger.audio_and_bgm[0]['detail']['volume_db'], -3)
                self.assertEqual(ledger.export_path, '/tmp/demo.mp4')
                tools = [entry['tool'] for entry in ledger.operations]
                for tool in ('jianying_set_speed','jianying_cut_clip','jianying_export'):
                    self.assertIn(tool, tools)
                self.assertEqual(sum(entry['status'] == 'error' for entry in ledger.operations), 2 if partial else 0)

    def test_executor_partial_failure_preserves_prior_steps_for_server_report(self):
        bridge = self.make_bridge()
        bridge.set_transform = Mock(return_value={'ok':True})
        bridge.set_audio_inspector = Mock(side_effect=RuntimeError('late audio failure'))
        ops = [{'op':'transform','scale':110},{'op':'audio','mute':False}]
        with self.assertRaises(RuntimeError) as caught:
            bridge.execute_compiled_plan(ops)
        partial = caught.exception.partial_result
        self.assertFalse(partial['ok'])
        self.assertTrue(partial['steps'][0]['ok'])
        self.assertEqual(partial['steps'][0]['args']['scale'], 110)
        self.assertFalse(partial['steps'][-1]['ok'])
        bridge.guard.yield_events = []
        bridge.execute_compiled_plan = Mock(side_effect=caught.exception)
        with patch('jianying_mcp.server.JianyingBridge', return_value=bridge), \
             patch('jianying_mcp.server.run_with_idle_resume', side_effect=lambda step,fn,**kw:fn()):
            server = create_server()
            with self.assertRaisesRegex(RuntimeError, 'late audio failure'):
                server.tools['jianying_run_compiled_plan'].handler({'ops':ops})
            trace = server.tools['jianying_get_session_trace'].handler({})
        self.assertEqual(trace['effects_and_packaging']['transforms'], [{'scale':110}])

    def test_navigation_invalidates_compiled_seek_before_untimed_cut(self):
        navigation = [{'op':'next_cut'}, {'op':'prev_cut'}] + [
            {'op':'shortcut','command':command} for command in (
                'nextCutPoint','prevCutPoint','locateFirstFrame','locateLastFrame',
                'nextFrame','prevFrame','largeNextFrame','largePreFrame',
                'nextTimeMark','prevTimeMark','togglePlay','speedPlayForward',
                'speedPlayBackward','speedPlayPause','preview')]
        for nav in navigation:
            with self.subTest(nav=nav):
                bridge = self.make_bridge()
                state = {'tc':'00:00:00:00','count':1,'cut_at':None}
                def status(*args, **kwargs):
                    return {**self.status(state['count']), 'current_progress':state['tc']}
                def seek(target_tc, **kwargs):
                    state['tc'] = target_tc
                    return {'exact':True}
                def press(*args, **kwargs):
                    if args[-1] == 'cmd+b':
                        state['cut_at'] = state['tc']
                        state['count'] += 1
                    elif args[-1] != 'escape':
                        state['tc'] = '00:00:02:00'
                    return {'ok':True}
                bridge.extract_status.side_effect = status
                bridge.seek_tc = Mock(side_effect=seek)
                bridge._run_ad.side_effect = press
                result = bridge.execute_compiled_plan([
                    {'op':'seek','timecode':'00:00:01:00'}, nav, {'op':'cut'}])
                self.assertTrue(result['ok'])
                self.assertEqual(state['cut_at'], '00:00:02:00')
                bridge.seek_tc.assert_called_once()

    def test_color_recovery_preserves_named_duplicate_index(self):
        for inspector_present in (True, False):
            with self.subTest(inspector_present=inspector_present):
                bridge = self.make_bridge()
                state = {'selected':None}
                def status(*args, **kwargs):
                    result = self.status(3, inspector=inspector_present)
                    result['tracks'] = {'MTLSVideoP':[
                        {'name':'MTLSVideoP:'+name,'selected':state['selected'] == i,
                         'bounds':{'x':300+i*180,'y':730,'width':120,'height':60}}
                        for i, name in enumerate(('intro','demo','demo'))]}
                    return result
                def click(x, y, **kwargs):
                    if y > 700:
                        state['selected'] = int((x-300)//180)
                bridge.extract_status.side_effect = status
                bridge.mouse_click.side_effect = click
                self.assertTrue(bridge.select_clip(clip_name='demo', index=1)['selected_verified'])
                self.assertEqual(state['selected'], 2)
                bridge.select_clip = Mock(wraps=bridge.select_clip)
                bridge._select_inspector_tab = Mock(return_value=('video_adjust',[],{}))
                box = {'bounds':{'x':1200,'y':200,'width':70,'height':24}}
                bridge._scroll_inspector_node_into_view = Mock(return_value=(box,[]))
                bridge._read_spinbox_xy = Mock(side_effect=['__JY_SPIN_EMPTY__','0'])
                bridge._write_spinbox_xy = Mock(return_value={'after':'2'})
                bridge._blur_inspector_keep_selection = Mock()
                result = bridge.set_color_adjust({'temp':2})
                self.assertTrue(result['ok'])
                self.assertEqual(state['selected'], 2)
                self.assertEqual(bridge.select_clip.call_count, 1 if inspector_present else 2)
                for call in bridge.select_clip.call_args_list:
                    self.assertEqual(call.kwargs, {
                        'prefix':'MTLSVideoP','index':1,'clip_name':'demo','pane':'auto'})

    def test_real_guard_server_preserves_completed_transform_after_commit_yield(self):
        bridge = self.make_bridge()
        bridge.guard = IdleYieldGuard(quiet_seconds=0)
        def transform(**kwargs):
            bridge.guard.mark_committed('transform')
            return {'ok':True}
        def audio(**kwargs):
            bridge.guard.mark_committed('audio')
            raise UserTouchYield('physical input after audio commit')
        bridge.set_transform = Mock(side_effect=transform)
        bridge.set_audio_inspector = Mock(side_effect=audio)
        with patch('jianying_mcp.server.JianyingBridge', return_value=bridge):
            server = create_server()
            with self.assertRaises(UserTouchYieldAfterCommit) as caught:
                server.tools['jianying_run_compiled_plan'].handler({'ops':[
                    {'op':'transform','scale':110}, {'op':'audio','mute':False}]})
            trace = server.tools['jianying_get_session_trace'].handler({})
        self.assertIs(caught.exception.partial_result, caught.exception.__cause__.partial_result)
        self.assertEqual([step['ok'] for step in caught.exception.partial_result['steps']], [True,False])
        self.assertEqual(trace['effects_and_packaging']['transforms'], [{'scale':110}])
        self.assertTrue(bridge.guard.yield_events[-1]['aborted_after_commit'])
        self.assertEqual(bridge.guard._commit_stack, [])
        bridge.set_transform.assert_called_once()
        bridge.set_audio_inspector.assert_called_once()

    def test_server_recovers_partial_trace_from_cycle_safe_exception_chain(self):
        for link in ('__cause__', '__context__'):
            with self.subTest(link=link):
                bridge = self.make_bridge()
                bridge.guard = IdleYieldGuard(quiet_seconds=0)
                outer, inner, cycle = RuntimeError('outer'), RuntimeError('inner'), RuntimeError('cycle')
                inner.partial_result = {'ok':False, 'steps':[
                    {'op':'transform','args':{'scale':110},'result':{'ok':True},'ok':True}]}
                setattr(outer, link, inner)
                setattr(outer, '__context__' if link == '__cause__' else '__cause__', cycle)
                cycle.__cause__ = outer
                bridge.execute_compiled_plan = Mock(side_effect=outer)
                with patch('jianying_mcp.server.JianyingBridge', return_value=bridge):
                    server = create_server()
                    with self.assertRaisesRegex(RuntimeError, 'outer'):
                        server.tools['jianying_run_compiled_plan'].handler({'ops':[{'op':'transform','scale':110}]})
                    trace = server.tools['jianying_get_session_trace'].handler({})
                self.assertEqual(trace['effects_and_packaging']['transforms'], [{'scale':110}])

    def test_compiled_shortcut_cut_infers_audio_and_subtitle_track_delta(self):
        from jianying_mcp.compiler import compile_plan
        self.assertEqual(compile_plan([{'op':'shortcut','command':'cut'}])['steps'][0]['post_check'],
                         {'min_count_delta':1,'infer_track_prefix':True})
        for prefix in ('MTLSAudioP', 'MTLSTextP'):
            for delta in (0, 1):
                with self.subTest(prefix=prefix, delta=delta):
                    bridge = self.make_bridge()
                    state = {'count':1}
                    def status(*args, **kwargs):
                        result = self.status(0, inspector=False)
                        result['track_counts'] = {prefix:state['count']}
                        result['tracks'] = {prefix:[{'name':prefix+':demo','selected':True,
                            'bounds':{'x':300,'y':730,'width':120,'height':60}}]}
                        return result
                    def press(*args, **kwargs):
                        if args[-1] == 'cmd+b':
                            state['count'] += delta
                        return {'ok':True}
                    bridge.extract_status.side_effect = status
                    bridge._run_ad.side_effect = press
                    if delta:
                        result = bridge.execute_compiled_plan([{'op':'shortcut','command':'cut'}])
                        self.assertTrue(result['ok'])
                        cut = result['steps'][0]['result']
                        self.assertEqual(cut['verified_track_prefix'], prefix)
                        self.assertEqual(cut['before_counts'][prefix], 1)
                        self.assertEqual(cut['after_counts'][prefix], 2)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'clip count unchanged'):
                            bridge.execute_compiled_plan([{'op':'shortcut','command':'cut'}])

    def test_navigation_selection_recovery_preserves_new_playhead(self):
        navigation = [{'op':'next_cut'}, {'op':'prev_cut'}] + [
            {'op':'shortcut','command':command} for command in (
                'nextCutPoint','prevCutPoint','locateFirstFrame','locateLastFrame',
                'nextFrame','prevFrame','largeNextFrame','largePreFrame',
                'nextTimeMark','prevTimeMark','togglePlay','speedPlayForward',
                'speedPlayBackward','speedPlayPause','preview')]
        for nav in navigation:
            with self.subTest(nav=nav):
                bridge = self.make_bridge()
                state = {'tc':'00:00:00:00','selected':True,'count':1,'cut_at':None}
                def status(*args, **kwargs):
                    return {**self.status(state['count'], inspector=state['selected']),
                            'current_progress':state['tc']}
                def select_clip(**kwargs):
                    state.update(tc='00:00:00:15', selected=True)
                    return {'selected_verified':True}
                def seek(target_tc, **kwargs):
                    state['tc'] = target_tc
                    return {'exact':True}
                def press(*args, **kwargs):
                    if args[-1] == 'cmd+b':
                        self.assertTrue(state['selected'])
                        state['cut_at'] = state['tc']
                        state['count'] += 1
                    elif args[-1] != 'escape':
                        state.update(tc='00:00:02:00', selected=False)
                    return {'ok':True}
                bridge.extract_status.side_effect = status
                bridge.select_clip = Mock(side_effect=select_clip)
                bridge.seek_tc = Mock(side_effect=seek)
                bridge._run_ad.side_effect = press
                bridge._verify_cut_context = Mock(wraps=bridge._verify_cut_context)
                result = bridge.execute_compiled_plan([
                    {'op':'select_clip'}, {'op':'seek','timecode':'00:00:01:00'},
                    nav, {'op':'cut'}])
                self.assertTrue(result['ok'])
                self.assertEqual(state['cut_at'], '00:00:02:00')
                self.assertEqual(bridge.select_clip.call_count, 2)
                self.assertEqual(bridge._verify_cut_context.call_args.args[1], '00:00:02:00')
                self.assertEqual(bridge.seek_tc.call_args.args[0], '00:00:02:00')
        # With no explicit seek target, snapshot the pre-recovery observation.
        bridge, state, _ = self._recovery_bridge()
        state.update(selected=None, tc='00:00:02:00', seeks=1)
        _, _, observed = bridge._verify_cut_context(
            {'track_prefix':'MTLSVideoP','index':1}, None, 30, 'auto')
        self.assertEqual(observed['current_progress'], '00:00:02:00')
        bridge.seek_tc.assert_called_once_with('00:00:02:00', fps=30, keep_selection=True, pane='auto')

    def test_track_only_cut_selects_audio_before_split(self):
        from jianying_mcp.compiler import compile_plan
        for selected in ('video', 1):
            with self.subTest(selected=selected):
                bridge = self.make_bridge()
                state = {'selected':selected,'audio':2,'tc':'00:00:01:00'}
                events = []
                def status(*args, **kwargs):
                    result = self.status(audio=state['audio'])
                    result['current_progress'] = state['tc']
                    result['tracks']['MTLSVideoP'][0]['selected'] = state['selected'] == 'video'
                    result['tracks']['MTLSAudioP'] = [
                        {'name':f'MTLSAudioP:audio{i}', 'selected':state['selected'] == i}
                        for i in range(2)]
                    return result
                def select_clip(prefix, index=0, **kwargs):
                    events.append(('select', prefix, index))
                    state.update(selected=index, tc='00:00:00:00')
                    return {'selected_verified':True}
                def seek(target_tc, **kwargs):
                    state['tc'] = target_tc
                    return {'exact':True}
                def press(*args, **kwargs):
                    if args[-1] == 'cmd+b':
                        events.append(('cut', state['selected'], state['tc']))
                        self.assertIs(type(state['selected']), int)
                        state['audio'] += 1
                    return {'ok':True}
                bridge.extract_status.side_effect = status
                bridge.select_clip = Mock(side_effect=select_clip)
                bridge.seek_tc = Mock(side_effect=seek)
                bridge._run_ad.side_effect = press
                ops = [{'op':'cut','track_prefix':'MTLSAudioP'}]
                self.assertIsNone(compile_plan(ops)['steps'][-1]['post_check']['index'])
                self.assertTrue(bridge.execute_compiled_plan(ops)['ok'])
                self.assertEqual(events[-1], ('cut', 0 if selected == 'video' else 1, '00:00:01:00'))
                if selected == 'video':
                    self.assertEqual(events[0], ('select','MTLSAudioP',0))
                else:
                    bridge.select_clip.assert_not_called()

    def test_import_clears_stale_clip_and_live_audio_wins_shortcut_inference(self):
        for imported in (True, False):
            with self.subTest(imported=imported):
                bridge = self.make_bridge()
                bridge._last_selected_clip = ('MTLSVideoP', 0)
                bridge._last_selected_selector = ({'track_prefix':'MTLSVideoP','index':0}
                                                  if imported else None)
                state = {'audio':1}
                def status(*args, **kwargs):
                    result = self.status(audio=state['audio'])
                    result['tracks']['MTLSVideoP'][0]['selected'] = False
                    return result
                def press(*args, **kwargs):
                    if args[-1] == 'cmd+b':
                        state['audio'] += 1
                    return {'ok':True}
                bridge.extract_status.side_effect = status
                bridge._run_ad.side_effect = press
                bridge.import_fcpxml = Mock(return_value={'ok':True})
                ops = ([{'op':'import_fcpxml','path':'/tmp/a.fcpxml'}] if imported else [])
                result = bridge.execute_compiled_plan(ops + [{'op':'shortcut','command':'cut'}])
                self.assertTrue(result['ok'])
                self.assertEqual(result['steps'][-1]['result']['verified_track_prefix'], 'MTLSAudioP')
                if imported:
                    self.assertIsNone(bridge._last_selected_selector)
                    self.assertIsNone(bridge._last_selected_clip)

    def test_colliding_override_keys_reject_slice_before_new_project(self):
        for include_path in (False, True):
            with self.subTest(include_path=include_path):
                bridge = self.make_bridge()
                metadata = {'path':'demo.mp4'} if include_path else {}
                with patch('jianying_mcp.fcpxml_builder.build_fcpxml') as build:
                    with self.assertRaisesRegex(ValueError, 'slice exceeds' if include_path else 'path'):
                        bridge.execute_compiled_plan([
                            {'op':'shortcut','command':'newProject'},
                            {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml',
                             'clips':[{'source_path':'./demo.mp4','duration_s':5.0}],
                             'media_overrides':{
                                 'demo.mp4':{**metadata,'duration_s':1.0},
                                 './demo.mp4':{**metadata,'duration_s':10.0}}}])
                    build.assert_not_called()
                bridge.ensure_ready.assert_not_called()
                bridge.get_main_window.assert_not_called()
                bridge._run_ad.assert_not_called()

    def test_mixed_fps_slice_rejected_on_timeline_grid_before_new_project(self):
        bridge = self.make_bridge()
        with patch('jianying_mcp.fcpxml_builder.build_fcpxml') as build:
            with self.assertRaisesRegex(ValueError, 'slice exceeds'):
                bridge.execute_compiled_plan([
                    {'op':'shortcut','command':'newProject'},
                    {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml',
                     'clips':[{'source_path':'first.mp4','duration_s':1.0},
                              {'source_path':'second.mp4','duration_s':1.04}],
                     'media_overrides':{
                         'first.mp4':{'path':'first.mp4','fps':60,'duration_s':1.0},
                         'second.mp4':{'path':'second.mp4','fps':24,'duration_s':1.0}}}])
            build.assert_not_called()
        bridge.ensure_ready.assert_not_called()
        bridge.get_main_window.assert_not_called()
        bridge._run_ad.assert_not_called()

    def test_fcpxml_normalized_override_rejects_slice_before_new_project(self):
        # The minimal override must fail upfront too; supplying path reaches
        # duration validation rather than the existing metadata schema check.
        for metadata in ({'duration_s':1.0}, {'path':'demo.mp4','duration_s':1.0}):
            for source_key in ('source_path', 'media_path'):
                with self.subTest(metadata=metadata, source_key=source_key):
                    bridge = self.make_bridge()
                    with patch('jianying_mcp.fcpxml_builder.build_fcpxml') as build:
                        with self.assertRaisesRegex(ValueError, 'slice exceeds' if 'path' in metadata else 'path'):
                            bridge.execute_compiled_plan([
                                {'op':'shortcut','command':'newProject'},
                                {'op':'build_fcpxml','output_path':'/tmp/a.fcpxml',
                                 'clips':[{source_key:'./demo.mp4','duration_s':5.0}],
                                 'media_overrides':{'demo.mp4':metadata}}])
                        build.assert_not_called()
                    bridge.ensure_ready.assert_not_called()
                    bridge.get_main_window.assert_not_called()
                    bridge._run_ad.assert_not_called()


class StatelessMtlsRegressionTests(unittest.TestCase):
    """Jianying 12.0 static MTLS nodes need a freshly verified click context."""

    make_bridge = ShortcutBridgeTests.make_bridge
    status = staticmethod(ShortcutBridgeTests.status)

    def stateless_status(self, prefix='MTLSVideoP', markers=('video_screen',), **updates):
        result = self.status()
        result.update(window_id='w1', active_pane='single', playhead_x=360)
        result['tracks'] = {prefix: [
            {'name':prefix + ':demo.mp4', 'selected':False, 'ax_selected':None,
             'bounds':{'x':300,'y':730,'width':120,'height':60}}]}
        result['track_counts'] = {prefix:1}
        result['inspector_sample'] = [{'name':name,'role':'statictext'} for name in markers]
        result.update(updates)
        return result

    @staticmethod
    def seed_selection(bridge, prefix='MTLSVideoP', clip_name=None, index=0, bounds=None):
        bridge._verified_live_selection = {
            'window_id':'w1', 'active_pane':'single', 'track_prefix':prefix,
            'clip_name':clip_name or prefix + ':demo.mp4', 'track_index':index,
            'bounds':dict(bounds if bounds is not None else
                          {'x':300,'y':730,'width':120,'height':60})}

    def test_extract_status_preserves_static_inspector_and_raw_ax_selection(self):
        bridge = JianyingBridge(cfg=get_config(), guard=Mock())
        bounds = {'x':0,'y':0,'width':1440,'height':900}
        nodes = [
            {'name':'MainTimeLineRoot','bounds':{'x':10,'y':590,'width':1420,'height':300}},
            {'name':'MTLSVideoP:demo.mp4','role':'statictext',
             'bounds':{'x':200,'y':690,'width':200,'height':40}},
            {'name':'MTLSAudioP:demo.wav','role':'statictext','selected':True,
             'bounds':{'x':200,'y':750,'width':200,'height':30}},
            {'name':'MTLSTextP:caption','role':'statictext','states':['unselected'],
             'bounds':{'x':200,'y':640,'width':200,'height':30}}]
        markers = ['video_screen','video_speed','video_animation','video_adjust',
                   'video_audio','audio_volume','text_style','automationtransformGroup',
                   'multiple_selection_properties']
        for i, name in enumerate(markers):
            nodes.append({'name':name,'role':'statictext',
                          'bounds':{'x':1120,'y':90+i*25,'width':100,'height':20}})
        nodes.append({'name':'video_heading','role':'heading',
                      'bounds':{'x':1120,'y':350,'width':100,'height':20}})
        result = bridge.extract_status('w1', bounds, {'tree':{'children':nodes}})
        self.assertEqual([item['name'] for item in result['inspector_sample']], markers)
        self.assertEqual(result['inspector_count'], len(markers))
        self.assertIsNone(result['tracks']['MTLSVideoP'][0]['ax_selected'])
        self.assertFalse(result['tracks']['MTLSVideoP'][0]['selected'])
        self.assertIs(result['tracks']['MTLSAudioP'][0]['ax_selected'], True)
        self.assertIs(result['tracks']['MTLSTextP'][0]['ax_selected'], False)

    def test_stateless_mode_requires_nonempty_and_every_clip_explicitly_unknown(self):
        bridge = self.make_bridge()
        self.assertIsNone(bridge._verified_live_selection)
        self.assertFalse(bridge._is_stateless_mtls_mode({}))
        self.assertFalse(bridge._is_stateless_mtls_mode({'tracks':{'MTLSVideoP':[]}}))
        self.assertFalse(bridge._is_stateless_mtls_mode(self.status()))
        unknown = self.stateless_status()
        self.assertTrue(bridge._is_stateless_mtls_mode(unknown))
        for extra in ({'selected':False}, {'ax_selected':True}, {'ax_selected':False}):
            with self.subTest(extra=extra):
                mixed = {**unknown, 'tracks':{**unknown['tracks'], 'MTLSAudioP':[extra]}}
                self.assertFalse(bridge._is_stateless_mtls_mode(mixed))
        unknown['tracks']['MTLSAudioP'] = [{'ax_selected':None}]
        self.assertTrue(bridge._is_stateless_mtls_mode(unknown))

    def test_inspector_matches_track_type_and_rejects_multiple_selection(self):
        bridge = self.make_bridge()
        for prefix, marker in (('MTLSVideoP','video_screen'), ('MTLSAudioP','audio_volume'),
                               ('MTLSAudioP','video_audio'), ('MTLSTextP','text_style'),
                               ('MTLSSubtitleP','text_style')):
            with self.subTest(prefix=prefix, marker=marker):
                state = self.stateless_status(prefix, (marker,))
                self.assertTrue(bridge._inspector_matches_track(state, prefix))
                state['inspector_sample'].append({'name':'multiple_selection_properties'})
                self.assertFalse(bridge._inspector_matches_track(state, prefix))
        for prefix, marker in (('MTLSVideoP','text_style'), ('MTLSAudioP','video_screen'),
                               ('MTLSTextP','audio_volume'), ('MTLSSubtitleP','video_screen')):
            self.assertFalse(bridge._inspector_matches_track(
                self.stateless_status(prefix, (marker,)), prefix))
        self.assertFalse(bridge._inspector_matches_track({}, 'MTLSVideoP'))

    def test_stateless_select_escapes_once_before_click_and_records_verified_context(self):
        for initial_markers in (('video_screen',), ('multiple_selection_properties',)):
            for prefix, marker in (('MTLSVideoP','video_screen'), ('MTLSAudioP','audio_volume'),
                                   ('MTLSTextP','text_style')):
                with self.subTest(initial=initial_markers, prefix=prefix):
                    bridge = self.make_bridge()
                    before = self.stateless_status(prefix, initial_markers)
                    after = self.stateless_status(prefix, (marker,))
                    bridge.extract_status.side_effect = [before, after]
                    calls = Mock()
                    calls.attach_mock(bridge._run_ad, 'press')
                    calls.attach_mock(bridge.mouse_click, 'click')
                    result = bridge.select_clip(prefix=prefix)
                    self.assertTrue(result['selected_verified'])
                    self.assertEqual([call[0] for call in calls.mock_calls], ['press','click'])
                    bridge._run_ad.assert_called_once_with('press','--window-id','w1','--headed','escape')
                    self.assertEqual(bridge._verified_live_selection, {
                        'window_id':'w1', 'active_pane':'single', 'track_prefix':prefix,
                        'clip_name':prefix + ':demo.mp4', 'track_index':0,
                        'bounds':{'x':300,'y':730,'width':120,'height':60}})
                    self.assertIsNot(bridge._verified_live_selection['bounds'],
                                     after['tracks'][prefix][0]['bounds'])
                    self.assertTrue(bridge._selection_matches(after, {'track_prefix':prefix,'index':0}))

    def test_stateless_select_rejects_missing_multiple_or_wrong_inspector_and_changed_target(self):
        for markers, changed in (((), False), (('multiple_selection_properties',), False),
                                  (('video_screen','multiple_selection_properties'), False),
                                  (('text_style',), False), (('video_screen',), True)):
            with self.subTest(markers=markers, changed=changed):
                bridge = self.make_bridge()
                self.seed_selection(bridge)
                after = self.stateless_status(markers=markers)
                if changed:
                    after['tracks']['MTLSVideoP'][0]['name'] = 'MTLSVideoP:replacement.mp4'
                bridge.extract_status.side_effect = [self.stateless_status(), after]
                result = bridge.select_clip()
                self.assertFalse(result['selected_verified'])
                self.assertIsNone(bridge._verified_live_selection)

    def test_stateless_selection_matches_window_pane_pool_and_inspector(self):
        bridge = self.make_bridge()
        state = self.stateless_status()
        selector = {'track_prefix':'MTLSVideoP','clip_name':'demo.mp4','index':0}
        self.assertFalse(bridge._selection_matches(state, selector))
        self.seed_selection(bridge)
        self.assertTrue(bridge._selection_matches(state))
        self.assertTrue(bridge._selection_matches(state, selector))
        self.assertTrue(bridge._selection_matches(state, {**selector, 'index':None}))
        for updates in ({'window_id':'other'}, {'active_pane':'right'},
                        {'inspector_sample':[]},
                        {'inspector_sample':[{'name':'video_screen'},{'name':'multiple_selection_properties'}]}):
            with self.subTest(updates=updates):
                changed = {**state, **updates}
                self.assertFalse(bridge._selection_matches(changed, selector))
                self.assertFalse(bridge._selection_matches(changed))
        self.assertFalse(bridge._selection_matches(state, {**selector,'track_prefix':'MTLSAudioP'}))
        self.assertFalse(bridge._selection_matches(state, {**selector,'clip_name':'missing'}))
        self.assertFalse(bridge._selection_matches(state, {**selector,'index':1}))
        self.assertFalse(bridge._selection_matches(state, {**selector,'index':-1}))
        state['tracks']['MTLSVideoP'].insert(0, {
            'name':'MTLSVideoP:other.mp4','ax_selected':None,'selected':False})
        self.assertFalse(bridge._selection_matches(state, {'index':0}))
        self.assertFalse(bridge._selection_matches(state, {'index':1}))
        self.assertFalse(bridge._selection_matches(state))
        self.seed_selection(bridge, index=1)
        self.assertTrue(bridge._selection_matches(state, {'index':1}))
        self.assertTrue(bridge._selection_matches(state, {'index':None}))
        self.assertTrue(bridge._selection_matches({**state, 'window_id':None, 'active_pane':None}))

    def test_explicit_ax_boolean_selection_ignores_stateless_cache(self):
        bridge = self.make_bridge()
        self.seed_selection(bridge, clip_name='MTLSVideoP:wrong.mp4')
        for selected in (False, True):
            state = self.status(inspector=selected)
            self.assertEqual(bridge._selection_matches(state, {'index':0}), selected)
            self.assertEqual(bridge._selection_matches(state), selected)
            state['tracks']['MTLSVideoP'][0]['ax_selected'] = selected
            self.assertEqual(bridge._selection_matches(state, {'index':0}), selected)

    def test_stateless_select_records_track_index_after_name_filtering(self):
        bridge = self.make_bridge()
        state = self.stateless_status()
        state['tracks']['MTLSVideoP'].insert(0, {
            'name':'MTLSVideoP:other.mp4', 'ax_selected':None, 'selected':False,
            'bounds':{'x':150,'y':730,'width':120,'height':60}})
        bridge.extract_status.side_effect = lambda *a, **kw: state
        self.assertTrue(bridge.select_clip(clip_name='demo.mp4')['selected_verified'])
        self.assertEqual(bridge._verified_live_selection['track_index'], 1)
        self.assertTrue(bridge._selection_matches(state, {'clip_name':'demo.mp4','index':0}))

    def test_stateless_select_rechecks_post_click_explicit_ax_selection(self):
        for selected in (False, True):
            with self.subTest(ax_selected=selected):
                bridge = self.make_bridge()
                self.seed_selection(bridge)
                before = self.stateless_status()
                after = self.stateless_status()
                after['tracks']['MTLSVideoP'][0]['ax_selected'] = selected
                after['tracks']['MTLSVideoP'][0]['selected'] = selected
                bridge.extract_status.side_effect = [before, after]
                result = bridge.select_clip()
                self.assertEqual(result['selected_verified'], selected)
                self.assertIsNone(bridge._verified_live_selection)
                bridge.mouse_click.assert_called_once()
                if not selected:
                    self.assertIsNone(bridge._last_selected_selector)

    def test_stateless_selection_without_selector_revalidates_cached_clip_and_bounds(self):
        for change in ('disappeared', 'name', 'x', 'y', 'width', 'height'):
            with self.subTest(change=change):
                bridge = self.make_bridge()
                state = self.stateless_status()
                self.seed_selection(bridge)
                self.assertTrue(bridge._selection_matches(state, None))
                target = state['tracks']['MTLSVideoP'][0]
                if change == 'disappeared':
                    state['tracks']['MTLSVideoP'].clear()
                    # Keep a stateless track present, so the stateless branch
                    # itself must reject the vanished cached video clip.
                    state['tracks']['MTLSAudioP'] = [{'name':'MTLSAudioP:other.wav',
                        'ax_selected':None, 'selected':False,
                        'bounds':{'x':300,'y':800,'width':120,'height':40}}]
                elif change == 'name':
                    target['name'] = 'MTLSVideoP:replacement.mp4'
                else:
                    target['bounds'][change] += 2.01
                self.assertFalse(bridge._selection_matches(state, None))

        bridge = self.make_bridge()
        state = self.stateless_status()
        self.seed_selection(bridge)
        for key in ('x','y','width','height'):
            state['tracks']['MTLSVideoP'][0]['bounds'][key] += 2.0
        self.assertTrue(bridge._selection_matches(state, None))

    def test_stateless_selection_rejects_incomplete_cached_identity(self):
        for key in ('track_prefix','track_index','clip_name','bounds'):
            with self.subTest(missing=key):
                bridge = self.make_bridge()
                self.seed_selection(bridge)
                bridge._verified_live_selection.pop(key)
                self.assertFalse(bridge._selection_matches(self.stateless_status(), None))

    def test_stateless_selection_duplicate_names_use_track_entry_identity(self):
        bridge = self.make_bridge()
        state = self.stateless_status()
        first = state['tracks']['MTLSVideoP'][0]
        first['name'] = 'MTLSVideoP:Demo-A.mp4'
        second = {**first, 'bounds':{**first['bounds'], 'x':450}}
        state['tracks']['MTLSVideoP'].append(second)
        self.seed_selection(bridge, clip_name=second['name'], index=1, bounds=second['bounds'])
        selector = {'track_prefix':'MTLSVideoP','clip_name':'Demo-A.mp4','index':0}
        self.assertFalse(bridge._selection_matches(state, selector))
        self.assertTrue(bridge._selection_matches(state, {**selector, 'index':1}))
        self.assertTrue(bridge._selection_matches(state, {**selector, 'index':None}))
        self.assertTrue(bridge._selection_matches(state, {'clip_name':'Demo-A.mp4'}))
        # Equal dictionaries returned by a selector are not the same observed
        # clip entry and cannot satisfy the identity requirement.
        bridge._selector_items = Mock(return_value=[dict(second)])
        for index in (0, None):
            self.assertFalse(bridge._selection_matches(state, {**selector, 'index':index}))

    def test_stateless_cut_context_requires_playhead_inside_exact_target_bounds(self):
        selector = {'track_prefix':'MTLSVideoP','clip_name':'demo.mp4','index':0}
        clip_bounds = {'x':296,'y':730,'width':128,'height':60}
        for x in (296, 300, 360, 420, 424, 295.9, 424.1, 425):
            with self.subTest(playhead_x=x):
                bridge = self.make_bridge()
                state = self.stateless_status(playhead_x=x)
                state['tracks']['MTLSVideoP'][0]['bounds'] = dict(clip_bounds)
                bridge.extract_status.side_effect = lambda *a, **kw: state
                self.seed_selection(bridge, bounds=clip_bounds)
                if 296 <= x <= 424:
                    self.assertEqual(bridge._verify_cut_context(selector, None, 30, 'auto')[2], state)
                else:
                    with self.assertRaisesRegex(RuntimeError, '^Cut playhead lies outside the target clip$'):
                        bridge._verify_cut_context(selector, None, 30, 'auto')
                bridge._run_ad.assert_not_called()
        bridge = self.make_bridge()
        state = self.status()
        state['playhead_x'] = 999
        bridge.extract_status.side_effect = lambda *a, **kw: state
        self.assertEqual(bridge._verify_cut_context(selector, None, 30, 'auto')[2], state)

    def test_stateless_cut_bounds_reject_missing_playhead_and_selector_index_bypasses(self):
        selectors = (None, {'track_prefix':'MTLSVideoP','clip_name':'demo.mp4'},
                     {'track_prefix':'MTLSVideoP','clip_name':'demo.mp4','index':None},
                     {'track_prefix':'MTLSVideoP','clip_name':'demo.mp4','index':0})
        for selector in selectors:
            for playhead in ('absent', None, 425):
                with self.subTest(selector=selector, playhead=playhead):
                    bridge = self.make_bridge()
                    state = self.stateless_status(playhead_x=playhead)
                    if playhead == 'absent':
                        state.pop('playhead_x')
                    clip_bounds = {'x':296,'y':730,'width':128,'height':60}
                    state['tracks']['MTLSVideoP'][0]['bounds'] = clip_bounds
                    self.seed_selection(bridge, bounds=clip_bounds)
                    bridge.extract_status.side_effect = lambda *a, **kw: state
                    message = ('Cut playhead lies outside the target clip' if playhead == 425
                               else 'Cannot verify cut position: playhead_x missing in stateless mode')
                    with self.assertRaisesRegex(RuntimeError, '^' + message + '$'):
                        bridge._verify_cut_context(selector, None, 30, 'auto')
                    bridge._run_ad.assert_not_called()

    def test_stateless_direct_cut_shortcuts_reject_outside_or_missing_playhead(self):
        for command in ('cutoff','batchCut'):
            for track in (None, 'MTLSVideoP'):
                for playhead in (425, None):
                    with self.subTest(command=command, track=track, playhead=playhead):
                        bridge = self.make_bridge()
                        state = self.stateless_status(playhead_x=playhead)
                        clip_bounds = {'x':296,'y':730,'width':128,'height':60}
                        state['tracks']['MTLSVideoP'][0]['bounds'] = clip_bounds
                        self.seed_selection(bridge, bounds=clip_bounds)
                        bridge.extract_status.side_effect = lambda *a, **kw: state
                        message = ('Cut playhead lies outside the target clip' if playhead == 425
                                   else 'Cannot verify cut position: playhead_x missing in stateless mode')
                        with self.assertRaisesRegex(RuntimeError, '^' + message + '$'):
                            bridge.run_shortcut(command, verify_track_delta=track)
                        bridge._run_ad.assert_not_called()

    def test_stateless_cut_clip_zoom_fit_refreshes_before_reselection(self):
        for recovered in (True, False):
            for timecode in (None, '00:00:01:00'):
                for batch in (False, True):
                    with self.subTest(recovered=recovered, timecode=timecode, batch=batch):
                        bridge = self.make_bridge()
                        self.seed_selection(bridge)
                        state = self.stateless_status(playhead_x=None)
                        fit_snap = {'tree':{'name':'Editor after zoom','children':[
                            {'name':'MainTimeLineRoot'}]}}
                        bridge.extract_status.side_effect = lambda *a, **kw: {
                            **state, 'track_counts':dict(state['track_counts'])}
                        def press(*args, **kwargs):
                            if args[-1] == 'shift+z':
                                self.assertIsNone(bridge._verified_live_selection)
                                state['playhead_x'] = 360 if recovered else None
                                state['tracks']['MTLSVideoP'][0]['bounds'] = {
                                    'x':320,'y':730,'width':180,'height':60}
                                bridge.observe.return_value = {'data':{'snapshot':fit_snap}}
                            elif args[-1] in ('cmd+b','cmd+shift+b'):
                                self.assertTrue(bridge._selection_matches(state))
                                state['track_counts'] = {'MTLSVideoP':2}
                            return {'ok':True}
                        bridge._run_ad.side_effect = press
                        real_select = bridge.select_clip
                        def select(**kwargs):
                            self.assertIsNone(bridge._verified_live_selection)
                            self.assertIs(bridge._ready_cache['state'][2], fit_snap)
                            self.assertEqual(bridge._run_ad.call_args.args[-1], 'shift+z')
                            return real_select(**kwargs)
                        bridge.select_clip = Mock(side_effect=select)
                        if recovered:
                            result = bridge.cut_clip(
                                clip_name='demo.mp4', timecode=timecode, batch=batch)
                            self.assertEqual(result['after_counts'], {'MTLSVideoP':2})
                            self.assertIsNone(bridge._verified_live_selection)
                        else:
                            with self.assertRaisesRegex(RuntimeError,
                                    '^Cannot verify cut position: playhead_x missing in stateless mode$'):
                                bridge.cut_clip(clip_name='demo.mp4', timecode=timecode, batch=batch)
                        bridge.select_clip.assert_called_once_with(
                            prefix='MTLSVideoP', index=0, clip_name='demo.mp4', pane='auto')
                        bridge.mouse_click.assert_called_once_with(410, 760)
                        chords = [call.args[-1] for call in bridge._run_ad.call_args_list]
                        expected = ['shift+z','escape']
                        if recovered:
                            expected.append('cmd+shift+b' if batch else 'cmd+b')
                        self.assertEqual(chords, expected)

    def test_stateless_cut_context_converges_after_seek_zoom_fit_reselection(self):
        bridge = self.make_bridge()
        state = self.stateless_status(playhead_x=None)
        bridge.extract_status.side_effect = lambda *a, **kw: state
        def click(*args, **kwargs):
            state['current_progress'] = '00:00:01:00'
        bridge.mouse_click.side_effect = click
        bridge.select_clip = Mock(wraps=bridge.select_clip)
        def seek_step(*args, **kwargs):
            state['current_progress'] = '00:00:02:00'
        bridge._press_key_repeat = Mock(side_effect=seek_step)
        def press(*args, **kwargs):
            if args[-1] == 'shift+z':
                self.assertIsNone(bridge._verified_live_selection)
                state['playhead_x'] = 360
                state['tracks']['MTLSVideoP'][0]['bounds'] = {
                    'x':320,'y':730,'width':180,'height':60}
            return {'ok':True}
        bridge._run_ad.side_effect = press
        bridge.seek_tc = Mock(wraps=bridge.seek_tc)
        selector = {'track_prefix':'MTLSVideoP','clip_name':'demo.mp4','index':0}
        _, _, verified = bridge._verify_cut_context(selector, '00:00:02:00', 30, 'auto')
        self.assertEqual(verified['current_progress'], '00:00:02:00')
        self.assertEqual(verified['playhead_x'], 360)
        self.assertTrue(bridge._selection_matches(verified, selector))
        self.assertEqual(bridge.select_clip.call_count, 2)
        self.assertEqual(bridge.seek_tc.call_count, 2)
        self.assertEqual([call.args[-1] for call in bridge._run_ad.call_args_list],
                         ['escape','shift+z','escape'])

    def test_zoom_shortcuts_invalidate_verified_selection_even_on_failure(self):
        for command in ('zoomIn','zoomOut','quicklyAdjustZoomFit'):
            for outcome in ('success','rejected','raised'):
                with self.subTest(command=command, outcome=outcome):
                    bridge = self.make_bridge()
                    self.seed_selection(bridge)
                    if outcome == 'raised':
                        bridge._run_ad.side_effect = RuntimeError('zoom failed')
                    elif outcome == 'rejected':
                        bridge._run_ad.return_value = {'ok':False}
                    if outcome == 'success':
                        result = bridge.run_shortcut(command)
                        self.assertEqual(result['command_id'], command)
                    else:
                        with self.assertRaises(RuntimeError):
                            bridge.run_shortcut(command)
                    self.assertIsNone(bridge._verified_live_selection)
                    bridge._run_ad.assert_called_once()

    def test_stateless_cut_clip_and_cut_shortcut_clear_cache_after_success(self):
        for method in ('cut_clip', 'run_shortcut'):
            for batch in (False, True):
                with self.subTest(method=method, batch=batch):
                    bridge = self.make_bridge()
                    state = self.stateless_status()
                    bridge.extract_status.side_effect = lambda *a, **kw: {
                        **state, 'track_counts':dict(state['track_counts'])}
                    def press(*args, **kwargs):
                        if args[-1] in ('cmd+b','cmd+shift+b'):
                            state['track_counts'] = {'MTLSVideoP':2}
                        return {'ok':True}
                    bridge._run_ad.side_effect = press
                    if method == 'cut_clip':
                        result = bridge.cut_clip(clip_name='demo.mp4', batch=batch)
                    else:
                        bridge.select_clip()
                        result = bridge.run_shortcut('batchCut' if batch else 'cutoff')
                    self.assertEqual(result['after_counts'], {'MTLSVideoP':2})
                    self.assertIsNone(bridge._verified_live_selection)

    def _media_bridge(self):
        bridge = self.make_bridge()
        self.seed_selection(bridge)
        self.snap['tree']['children'].append({
            'name':'material.library.item.demo.mp4',
            'bounds':{'x':180,'y':200,'width':120,'height':80}})
        state = self.stateless_status()
        bridge.extract_status.side_effect = lambda *a, **kw: state
        bridge._click_card_plus = Mock(return_value=(state, (290,272), False))
        return bridge, state

    def test_import_media_add_rejects_no_timeline_change_and_clears_selection(self):
        bridge, _ = self._media_bridge()
        with self.assertRaisesRegex(RuntimeError, r"Media card click '\+' did not change timeline track counts or duration"):
            bridge.import_media('/tmp/demo.mp4', add_to_timeline=True)
        self.assertIsNone(bridge._verified_live_selection)

    def test_import_media_add_accepts_count_duration_or_resumed_commit_and_clears_selection(self):
        for change in ('counts','duration','resumed'):
            with self.subTest(change=change):
                bridge, before = self._media_bridge()
                after = {**before}
                if change == 'counts':
                    after['track_counts'] = {'MTLSVideoP':2}
                elif change == 'duration':
                    after['total_progress'] = '00:00:20:00'
                bridge._click_card_plus.return_value = (after, (290,272), change == 'resumed')
                result = bridge.import_media('/tmp/demo.mp4', add_to_timeline=True)
                self.assertTrue(result['added_to_timeline'])
                self.assertEqual(result['total_progress'], after['total_progress'])
                self.assertIsNone(bridge._verified_live_selection)

    def test_import_media_library_only_preserves_verified_selection(self):
        bridge, _ = self._media_bridge()
        cache = dict(bridge._verified_live_selection)
        self.assertFalse(bridge.import_media('/tmp/demo.mp4')['added_to_timeline'])
        self.assertEqual(bridge._verified_live_selection, cache)
        bridge._click_card_plus.assert_not_called()

    def test_apply_panel_card_clears_verified_live_selection(self):
        bridge = self.make_bridge()
        self.seed_selection(bridge)
        card = {'x':180,'y':200,'width':120,'height':80}
        bridge.switch_tab = Mock(return_value={'tab':'root_effect'})
        bridge._search_in_panel = Mock(return_value=False)
        bridge._find_candidate_cards = Mock(return_value=[card])
        bridge._card_has_vip_marker = Mock(return_value=[])
        bridge._click_card_plus = Mock(return_value=(self.stateless_status(), (290,272), False))
        with patch('jianying_mcp.bridge.find_card_by_name', return_value=None), \
             patch('jianying_mcp.bridge.run_with_idle_resume', side_effect=lambda name, fn, **kw: fn()):
            bridge.apply_panel_card('effect', 'test card')
        self.assertIsNone(bridge._verified_live_selection)

    def test_focus_and_srt_timeline_boundaries_invalidate_verified_selection(self):
        bridge = self.make_bridge()
        self.seed_selection(bridge)
        JianyingBridge.focus_timeline(bridge, 'w1', self.snap, self.bounds)
        self.assertIsNone(bridge._verified_live_selection)
        bridge._import_srt_ready = Mock(return_value={'added_to_timeline':True})
        for add in (False, True):
            self.seed_selection(bridge)
            bridge.import_srt('/tmp/demo.srt', add_to_timeline=add)
            self.assertEqual(bridge._verified_live_selection is None, add)

    def test_small_card_plus_retries_only_if_first_click_has_no_count_or_duration_change(self):
        for first_change in (None, 'counts', 'duration'):
            with self.subTest(first_change=first_change):
                bridge = self.make_bridge()
                bridge.hover = Mock()
                before = self.stateless_status()
                after = {**before, 'track_counts':{'MTLSVideoP':2}}
                if first_change == 'duration':
                    after = {**before, 'total_progress':'00:00:20:00'}
                bridge.extract_status.side_effect = ([before, before, after] if first_change is None
                                                     else [before, after])
                result, clicked, resumed = bridge._click_card_plus(
                    'w1', self.bounds, {'x':180,'y':200,'width':120,'height':80})
                self.assertEqual(result, after)
                expected = [(240,240),(290,272)] + ([(286,268)] if first_change is None else [])
                self.assertEqual([call.args for call in bridge.mouse_click.call_args_list], expected)
                self.assertEqual(clicked, (286,268) if first_change is None else (290,272))
                self.assertFalse(resumed)

    def test_stateless_cut_clip_rejects_outside_playhead_before_cut_chord(self):
        bridge = self.make_bridge()
        state = self.stateless_status(playhead_x=425)
        bridge.extract_status.side_effect = lambda *a, **kw: state
        with self.assertRaises(RuntimeError):
            bridge.cut_clip(clip_name='demo.mp4')
        self.assertEqual([call.args[-1] for call in bridge._run_ad.call_args_list], ['escape'])

    def test_failed_cut_chord_still_invalidates_verified_selection(self):
        for method in ('cut_clip', 'run_shortcut'):
            with self.subTest(method=method):
                bridge = self.make_bridge()
                state = self.stateless_status()
                bridge.extract_status.side_effect = lambda *a, **kw: state
                bridge._run_ad.side_effect = lambda *a, **kw: {'ok':a[-1] != 'cmd+b'}
                with self.assertRaises(RuntimeError):
                    if method == 'cut_clip':
                        bridge.cut_clip(clip_name='demo.mp4')
                    else:
                        bridge.select_clip()
                        bridge.run_shortcut('cutoff')
                self.assertIsNone(bridge._verified_live_selection)

    def test_home_open_draft_fcpxml_and_compiled_app_invalidate_verified_selection(self):
        bridge = self.make_bridge()
        self.seed_selection(bridge)
        bridge.observe.return_value = {'data':{'snapshot':{'tree':{'name':'Home'}}}}
        self.assertTrue(bridge.return_to_home()['on_home'])
        self.assertIsNone(bridge._verified_live_selection)

        bridge = self.make_bridge()
        self.seed_selection(bridge)
        bridge._return_to_home_with_snap = Mock(return_value=('w1',self.bounds,self.snap))
        bridge._open_draft_from_home = Mock(return_value=('w1',self.bounds,self.snap))
        bridge.extract_status.side_effect = lambda *a, **kw: {**self.status(), 'timeline_root_count':1}
        self.assertEqual(bridge.open_draft('demo')['draft_name'], 'demo')
        self.assertIsNone(bridge._verified_live_selection)

        bridge = self.make_bridge()
        self.seed_selection(bridge)
        with tempfile.TemporaryDirectory() as tmpdir:
            absent = str(pathlib.Path(tmpdir) / 'missing.fcpxml')
            with self.assertRaises(FileNotFoundError):
                bridge.import_fcpxml(absent)
        self.assertIsNone(bridge._verified_live_selection)

        bridge = self.make_bridge()
        self.seed_selection(bridge)
        def return_home(**kwargs):
            self.assertIsNone(bridge._verified_live_selection)
            return {'on_home':True}
        bridge.return_to_home = Mock(side_effect=return_home)
        self.assertTrue(bridge.execute_compiled_plan([{'op':'return_home'}])['ok'])
        self.assertIsNone(bridge._verified_live_selection)


if __name__ == "__main__":
    unittest.main()

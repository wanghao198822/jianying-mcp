# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Standard-library, offline installation, client setup, and release checks."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from jianying_mcp import config, installer  # noqa: E402

BINARIES = ("agent-desktop", "agent-desktop-macos-helper")
PAYLOAD = b"#!/bin/sh\nexit 0\n"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def native_archive(path: pathlib.Path, *, manifest_style: str = "files",
                   bad_manifest: bool = False, helper: bool = True,
                   extra: tarfile.TarInfo | None = None) -> pathlib.Path:
    files = {BINARIES[0]: PAYLOAD, "LICENSE-APACHE-2.0": b"license\n", "NOTICE": b"notice\n"}
    if helper:
        files[BINARIES[1]] = PAYLOAD
    sums = {name: digest(data) for name, data in files.items() if name in BINARIES}
    if bad_manifest:
        sums[BINARIES[0]] = "0" * 64
    if manifest_style:
        records = sums if manifest_style == "sha256" else {
            name: {"sha256": value} for name, value in sums.items()
        }
        files["MANIFEST.json"] = json.dumps({manifest_style: records}).encode()
    with tarfile.open(path, "w:gz") as archive:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        for name, data in files.items():
            member = tarfile.TarInfo("./" + name)
            member.size = len(data)
            member.mode = 0o600
            archive.addfile(member, io.BytesIO(data))
        if extra is not None:
            archive.addfile(extra, io.BytesIO(b"x" * extra.size) if extra.isfile() else None)
    return path


def minimal_wheel(path: pathlib.Path) -> pathlib.Path:
    """Make an installable wheel directly, without build backends or downloads."""
    wheel = path / "jianying_mcp-0.3.0b1-py3-none-any.whl"
    metadata = "jianying_mcp-0.3.0b1.dist-info"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for source in (SRC_DIR / "jianying_mcp").rglob("*"):
            if source.is_file() and "__pycache__" not in source.parts and source.suffix not in {".pyc", ".pyo"}:
                archive.write(source, source.relative_to(SRC_DIR).as_posix())
        archive.writestr(metadata + "/METADATA", "Metadata-Version: 2.1\nName: jianying-mcp\nVersion: 0.3.0b1\nRequires-Python: >=3.10\n")
        archive.writestr(metadata + "/WHEEL", "Wheel-Version: 1.0\nGenerator: stdlib-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(metadata + "/entry_points.txt", "[console_scripts]\njianying-mcp = jianying_mcp.__main__:main\n")
        archive.writestr(metadata + "/RECORD", "")
    return wheel


class UserBinaryDiscoveryTests(unittest.TestCase):
    def test_user_bin_override_expands_home(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"HOME": temp, "JIANYING_MCP_BIN_DIR": "~/custom/../native"}):
            self.assertEqual(config.resolve_user_bin_dir(), pathlib.Path(temp).resolve() / "native")

    def test_default_bin_locations(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=pathlib.Path(temp).resolve()), patch.dict(os.environ, {"JIANYING_MCP_BIN_DIR": ""}):
            for system, relative in (("darwin", "Library/Application Support/jianying-mcp/bin/macos-arm64"), ("linux", ".local/share/jianying-mcp/bin/macos-arm64")):
                with self.subTest(system=system), patch.object(config.sys, "platform", system):
                    self.assertEqual(config.resolve_user_bin_dir(), pathlib.Path(temp).resolve() / relative)

    def test_four_lookup_priorities_and_companion(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            candidates = [root / "override", root / "checkout/bin/macos-arm64", root / "user", root / "path"]
            for folder in candidates:
                folder.mkdir(parents=True)
                for name in BINARIES:
                    (folder / name).write_bytes(PAYLOAD)
            with patch.dict(os.environ, {"JIANYING_MCP_AGENT_DESKTOP": str(candidates[0] / BINARIES[0])}), patch.object(config, "resolve_user_bin_dir", return_value=candidates[2]), patch.object(config.shutil, "which", return_value=str(candidates[3] / BINARIES[0])):
                for index, folder in enumerate(candidates):
                    with self.subTest(priority=index):
                        result = config.find_agent_desktop(root / "checkout")
                        self.assertEqual(result, tuple(str(folder / name) for name in BINARIES))
                    for name in BINARIES:
                        (folder / name).unlink()
                with patch.object(config.shutil, "which", return_value=None):
                    self.assertEqual(config.find_agent_desktop(root / "checkout"), (None, None))

    def test_missing_helper_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            binary = pathlib.Path(temp).resolve() / BINARIES[0]
            binary.write_bytes(PAYLOAD)
            with patch.dict(os.environ, {"JIANYING_MCP_AGENT_DESKTOP": str(binary)}):
                self.assertEqual(config.find_agent_desktop(pathlib.Path(temp).resolve()), (str(binary), None))


class RepositoryAndChecksumTests(unittest.TestCase):
    def test_explicit_repo_precedes_environment(self) -> None:
        with patch.dict(os.environ, {"JIANYING_MCP_REPO": "other/project"}):
            self.assertEqual(installer.detect_github_repo(explicit_repo="acme/jianying-mcp"), "acme/jianying-mcp")

    def test_repository_environment(self) -> None:
        with patch.dict(os.environ, {"JIANYING_MCP_REPO": "example-owner/jianying-mcp"}):
            self.assertEqual(installer.detect_github_repo(), "example-owner/jianying-mcp")

    def test_git_remote_url_forms(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"JIANYING_MCP_REPO": ""}):
            root = pathlib.Path(temp).resolve()
            (root / ".git").mkdir()
            for url in ("https://github.com/acme/jianying-mcp.git", "git@github.com:acme/jianying-mcp.git", "ssh://git@github.com/acme/jianying-mcp.git", "https://github.com/acme/jianying-mcp"):
                with self.subTest(url=url), patch.object(installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, url + "\n", "")) as run:
                    self.assertEqual(installer.detect_github_repo(root), "acme/jianying-mcp")
                    self.assertIn("remote", run.call_args.args[0])
                    self.assertIn("get-url", run.call_args.args[0])

    def test_reject_invalid_repository(self) -> None:
        for repo in ("owner", "a/b/c", "../repo", "a/..", "a../repo", "https://github.com/a/b", "a/b?x", "a/b\n"):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                installer.detect_github_repo(explicit_repo=repo)

    def test_missing_repository_is_actionable(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"JIANYING_MCP_REPO": ""}), patch.object(installer.subprocess, "run", side_effect=OSError("no git")):
            with self.assertRaisesRegex(ValueError, r"--repo|JIANYING_MCP_REPO"):
                installer.detect_github_repo(pathlib.Path(temp).resolve())

    def test_checksum_formats_and_comments(self) -> None:
        value = digest(PAYLOAD)
        parsed = installer.parse_sha256sums(f"# checksums\n\n{value.upper()}  ./one\n{value} *two\n")
        self.assertEqual(parsed, {"one": value, "two": value})

    def test_checksum_rejects_bad_rows_and_conflicting_duplicates(self) -> None:
        for text in ("bad  one", "g" * 64 + "  one", "0" * 63 + "  one", "0" * 64 + "  one\n" + "1" * 64 + "  one"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                installer.parse_sha256sums(text)

    def test_verify_digest_success_tamper_and_invalid_hex(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp).resolve() / "data"
            path.write_bytes(PAYLOAD)
            self.assertEqual(installer.verify_sha256(path, digest(PAYLOAD).upper()), digest(PAYLOAD))
            for expected in ("0" * 64, "x", "g" * 64):
                with self.subTest(expected=expected), self.assertRaises(ValueError):
                    installer.verify_sha256(path, expected)


class NativeArchiveTests(unittest.TestCase):
    def test_extract_and_permissions_for_manifest_formats(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for style in ("files", "binaries", "sha256"):
                with self.subTest(style=style):
                    archive = native_archive(root / (style + ".tar.gz"), manifest_style=style)
                    destination = root / (style + "-out")
                    result = installer.safe_extract_native_tarball(archive, destination)
                    self.assertIsInstance(result, dict)
                    for name in BINARIES:
                        self.assertEqual((destination / name).read_bytes(), PAYLOAD)
                        self.assertEqual((destination / name).stat().st_mode & 0o777, 0o755)
                    for name in ("LICENSE-APACHE-2.0", "NOTICE"):
                        self.assertEqual((destination / name).stat().st_mode & 0o777, 0o644)

    def test_manifest_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            with self.assertRaises(ValueError):
                installer.safe_extract_native_tarball(native_archive(root / "bad.tar.gz", bad_manifest=True), root / "out")

    def test_missing_helper_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            with self.assertRaises(ValueError):
                installer.safe_extract_native_tarball(native_archive(root / "bad.tar.gz", helper=False), root / "out")

    def test_unsafe_member_names_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for index, name in enumerate(("../outside", "/absolute", "C:/outside", "dir\\outside", "safe/../../outside")):
                member = tarfile.TarInfo(name)
                member.size = 1
                with self.subTest(name=name), self.assertRaises(ValueError):
                    installer.safe_extract_native_tarball(native_archive(root / f"bad-{index}.tar.gz", extra=member), root / f"out-{index}")
            self.assertFalse((root / "outside").exists())

    def test_links_and_special_members_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for index, kind in enumerate((tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE)):
                member = tarfile.TarInfo("link")
                member.type = kind
                member.linkname = BINARIES[0]
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    installer.safe_extract_native_tarball(native_archive(root / f"bad-{index}.tar.gz", extra=member), root / f"out-{index}")

    def test_member_count_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = root / "many.tar.gz"
            with tarfile.open(archive, "w:gz") as stream:
                for index in range(100):
                    member = tarfile.TarInfo(f"member-{index}")
                    stream.addfile(member, io.BytesIO())
            with self.assertRaises(ValueError):
                installer.safe_extract_native_tarball(archive, root / "out")


    def test_uncompressed_size_limit_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = root / "large.tar.gz"
            with tarfile.open(archive, "w:gz") as stream:
                member = tarfile.TarInfo("oversized")
                member.size = 129 * 1024 * 1024
                # A header alone exercises the advertised-size limit before data reads.
                stream.fileobj.write(member.tobuf())
            with self.assertRaises(ValueError):
                installer.safe_extract_native_tarball(archive, root / "out")
            self.assertFalse((root / "out/oversized").exists())


class NativeInstallTests(unittest.TestCase):
    def test_offline_install_and_health_use_custom_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / "native.tar.gz")
            with patch.object(config, "resolve_package_root", return_value=root / "installed-package"):
                result = installer.install_native_binaries(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=root / "bin")
            self.assertTrue(result["ok"])
            self.assertEqual(pathlib.Path(result["bin_dir"]), root / "bin")
            self.assertTrue(result["health"]["binaries"]["agent_desktop_executable"])
            self.assertTrue(result["health"]["binaries"]["agent_desktop_helper_executable"])
            self.assertFalse(result["health"]["native_patches"]["source_checkout_present"])
            self.assertEqual(result["health"]["binaries"]["agent_desktop"], str(root / "bin" / BINARIES[0]))

    def test_idempotent_install_does_not_extract_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / "native.tar.gz")
            args = dict(bin_dir=root / "bin", archive_path=archive, sha256=digest(archive.read_bytes()), release_tag="v1.0.0")
            installer.install_native_binaries(**args)
            with patch.object(installer, "safe_extract_native_tarball") as extract:
                result = installer.install_native_binaries(**args)
            self.assertEqual(result["status"], "already_installed")
            self.assertTrue(result["skipped"])
            extract.assert_not_called()

    def test_sibling_checksums_are_enforced_before_extract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / "native.tar.gz")
            (root / installer.CHECKSUMS_NAME).write_text("0" * 64 + "  " + archive.name + "\n")
            with patch.object(installer, "safe_extract_native_tarball") as extract, self.assertRaises(ValueError):
                installer.install_native_binaries(archive_path=archive, bin_dir=root / "bin")
            extract.assert_not_called()

    def test_failed_force_install_preserves_existing_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / "bin"
            target.mkdir()
            for name in BINARIES:
                (target / name).write_bytes(b"old usable binary")
                (target / name).chmod(0o755)
            archive = native_archive(root / "bad.tar.gz", bad_manifest=True)
            before = {name: (target / name).read_bytes() for name in BINARIES}
            for checksum in (digest(archive.read_bytes()), "0" * 64):
                with self.subTest(checksum=checksum), self.assertRaises(ValueError):
                    installer.install_native_binaries(archive_path=archive, sha256=checksum, bin_dir=target, force=True)
                self.assertEqual(before, {name: (target / name).read_bytes() for name in BINARIES})

    def test_missing_archive_is_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            with self.assertRaises((ValueError, FileNotFoundError)):
                installer.install_native_binaries(archive_path=root / "missing.tar.gz", bin_dir=root / "bin")


    def test_online_download_order_checksum_and_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            payload = native_archive(root / "native.tar.gz").read_bytes()
            urls = []

            def download(url, path, timeout_s, max_bytes):
                urls.append(url)
                if url.endswith(installer.CHECKSUMS_NAME):
                    path.write_text(digest(payload) + "  " + installer.NATIVE_TARBALL_NAME + "\n")
                else:
                    path.write_bytes(payload)

            with patch.object(installer, "_download", side_effect=download):
                result = installer.install_native_binaries(repo="acme/jianying-mcp", release_tag="v0.3.0b1", bin_dir=root / "bin")
            self.assertTrue(result["ok"])
            self.assertEqual(urls, ["https://github.com/acme/jianying-mcp/releases/download/v0.3.0b1/" + name for name in (installer.CHECKSUMS_NAME, installer.NATIVE_TARBALL_NAME)])

    def test_online_missing_checksum_conflict_and_tamper_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            payload = native_archive(root / "native.tar.gz").read_bytes()
            for mode in ("missing", "conflict", "tamper"):
                calls = []

                def download(url, path, timeout_s, max_bytes):
                    calls.append(url)
                    if "api.github.com" in url:
                        path.write_text(json.dumps({"tag_name": "v1.0.0"}))
                    elif url.endswith(installer.CHECKSUMS_NAME):
                        filename = "other.tar.gz" if mode == "missing" else installer.NATIVE_TARBALL_NAME
                        path.write_text(digest(payload) + "  " + filename + "\n")
                    else:
                        path.write_bytes(payload + b"tampered")

                with self.subTest(mode=mode), patch.object(installer, "_download", side_effect=download):
                    with self.assertRaisesRegex(ValueError, "python3 native/build_native.py"):
                        installer.install_native_binaries(repo="acme/jianying-mcp", bin_dir=root / mode, sha256="0" * 64 if mode == "conflict" else None)
                    self.assertEqual(len(calls), 3 if mode == "tamper" else 2)
                    self.assertFalse((root / mode / BINARIES[0]).exists())

    def test_online_failure_has_source_build_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.object(installer, "_download", side_effect=OSError("not found")):
            with self.assertRaisesRegex(ValueError, "python3 native/build_native.py"):
                installer.install_native_binaries(repo="acme/jianying-mcp", bin_dir=pathlib.Path(temp).resolve() / "bin")

    def test_redirect_handler_rejects_untrusted_targets(self) -> None:
        import urllib.request
        handler = installer._SafeRedirectHandler()
        request = urllib.request.Request("https://github.com/acme/jianying-mcp")
        for url in ("http://github.com/file", "https://example.com/file", "https://github.com.example.com/file", "https://github.com@evil.example/file", "https://github.com:444/file"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                handler.redirect_request(request, None, 302, "Found", {}, url)
        for host in installer.ALLOWED_DOWNLOAD_HOSTS:
            with self.subTest(host=host):
                redirected = handler.redirect_request(request, None, 302, "Found", {}, "https://" + host + "/file")
                self.assertEqual(redirected.full_url, "https://" + host + "/file")


    def test_second_swap_failure_restores_both_existing_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / "bin"
            target.mkdir()
            for name in BINARIES:
                (target / name).write_bytes(b"original binary")
                (target / name).chmod(0o755)
            archive = native_archive(root / "native.tar.gz")
            replace = os.replace
            calls = []

            def fail_second_swap(source, destination):
                calls.append((source, destination))
                if destination == target / BINARIES[1] and pathlib.Path(source).is_symlink():
                    raise RuntimeError("simulated swap failure")
                return replace(source, destination)

            with patch.object(installer.os, "replace", side_effect=fail_second_swap):
                with self.assertRaises(RuntimeError):
                    installer.install_native_binaries(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target, force=True)
            self.assertFalse((target / ".jianying-mcp-current").is_symlink())
            for name in BINARIES:
                self.assertEqual((target / name).read_bytes(), b"original binary")
                self.assertTrue(os.access(target / name, os.X_OK))
                self.assertFalse((target / name).is_symlink())


class ClientConfigurationTests(unittest.TestCase):
    def test_all_clients_build_safe_config(self) -> None:
        for client in ("claude", "cursor", "antigravity", "codex"):
            with self.subTest(client=client):
                result = installer.build_client_config(client, command="custom-jianying")
                self.assertIsInstance(result, dict)
                text = json.dumps(result)
                for field in ("custom-jianying", "JIANYING_MCP_IDLE_SEC", "10.0", "JIANYING_MCP_ALLOW_PAID", '"0"'):
                    self.assertIn(field, text)
                self.assertNotIn("PYTHONPATH", text)

    def test_default_config_paths_and_preview_are_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=pathlib.Path(temp).resolve()):
            expected = {
                "claude": "Library/Application Support/Claude/claude_desktop_config.json",
                "cursor": ".cursor/mcp.json",
                "antigravity": ".gemini/antigravity/mcp_config.json",
                "codex": ".codex/config.toml",
            }
            for client, relative in expected.items():
                with self.subTest(client=client):
                    result = installer.setup_client_config(client)
                    self.assertTrue(result["ok"])
                    self.assertFalse(result["applied"])
                    self.assertFalse(result["exists"])
                    self.assertEqual(pathlib.Path(result["config_path"]), pathlib.Path(temp).resolve() / relative)
                    self.assertIn("snippet", result)
                    self.assertIn("merged_preview", result)
            self.assertEqual(list(pathlib.Path(temp).resolve().iterdir()), [])

    def test_command_resolution_path_then_home_then_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=pathlib.Path(temp).resolve()):
            binary = pathlib.Path(temp).resolve() / ".local/bin/jianying-mcp"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(PAYLOAD)
            with patch.object(installer.shutil, "which", return_value="/opt/bin/jianying-mcp"):
                self.assertIn("/opt/bin/jianying-mcp", json.dumps(installer.build_client_config("cursor")))
            with patch.object(installer.shutil, "which", return_value=None):
                self.assertIn(str(binary), json.dumps(installer.build_client_config("cursor")))
                binary.unlink()
                self.assertIn('"jianying-mcp"', json.dumps(installer.build_client_config("cursor")))

    def test_json_apply_backup_merge_and_unique_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for client in ("claude", "cursor", "antigravity"):
                with self.subTest(client=client):
                    target = root / (client + ".json")
                    original = json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "keep"}, "jianying": {"command": "old"}}})
                    target.write_text(original)
                    installer.setup_client_config(client, apply=True, config_path=target, command="new-command")
                    content = json.loads(target.read_text())
                    self.assertEqual(content["theme"], "dark")
                    self.assertEqual(content["mcpServers"]["other"], {"command": "keep"})
                    self.assertEqual(content["mcpServers"]["jianying"]["command"], "new-command")
                    self.assertEqual([p.read_text() for p in root.glob(target.name + ".bak.*")], [original])
                    installer.setup_client_config(client, apply=True, config_path=target, command="newer-command")
                    self.assertEqual(len(list(root.glob(target.name + ".bak.*"))), 2)

    def test_json_empty_file_and_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / "config.json"
            target.write_text("")
            installer.setup_client_config("cursor", apply=True, config_path=target)
            self.assertIn("jianying", json.loads(target.read_text())["mcpServers"])
            target.write_text("{ broken json")
            with self.assertRaises(ValueError):
                installer.setup_client_config("cursor", apply=True, config_path=target)
            self.assertEqual(target.read_text(), "{ broken json")

    def test_toml_sections_preserve_unrelated_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp).resolve() / "config.toml"
            original = '# keep title\nmodel = "example"\n\n[mcp_servers.other]\ncommand = "keep"\n\n[mcp_servers.jianying]\ncommand = "old"\n\n[mcp_servers.jianying.env]\nSTALE = "yes"\n\n[projects."/path/to/project"]\ntrust_level = "trusted"\n'
            target.write_text(original)
            preview = installer.setup_client_config("codex", config_path=target, command="new-command")
            self.assertFalse(preview["applied"])
            self.assertEqual(target.read_text(), original)
            installer.setup_client_config("codex", apply=True, config_path=target, command="new-command")
            content = target.read_text()
            for retained in ('# keep title\nmodel = "example"', '[mcp_servers.other]\ncommand = "keep"', '[projects."/path/to/project"]\ntrust_level = "trusted"'):
                self.assertIn(retained, content)
            self.assertEqual(content.count("[mcp_servers.jianying]"), 1)
            self.assertEqual(content.count("[mcp_servers.jianying.env]"), 1)
            self.assertNotIn('command = "old"', content)
            self.assertEqual(next(target.parent.glob("config.toml.bak.*")).read_text(), original)
            if sys.version_info >= (3, 11):
                import tomllib
                parsed = tomllib.loads(content)
                self.assertEqual(parsed["mcp_servers"]["jianying"]["command"], "new-command")
                self.assertEqual(parsed["mcp_servers"]["other"]["command"], "keep")

    def test_invalid_client_rejected(self) -> None:
        with self.assertRaises(ValueError):
            installer.build_client_config("unknown")


    def test_toml_unrelated_array_tables_survive_update(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp).resolve() / "config.toml"
            retained = '[[other]]\nname = "keep"\n\n[[other]]\nname = "second"\n'
            target.write_text('[mcp_servers.jianying]\ncommand = "old"\n\n' + retained)
            installer.setup_client_config("codex", apply=True, config_path=target)
            self.assertIn(retained, target.read_text())
            if sys.version_info >= (3, 11):
                import tomllib
                self.assertEqual(len(tomllib.loads(target.read_text())["other"]), 2)

    def test_toml_quoted_table_keys_preserve_other_sections(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp).resolve() / "config.toml"
            retained = "[projects.'a.b']\nx = 1\n"
            target.write_text('["mcp_servers"."jianying"]\ncommand = "old"\n\n' + retained)
            installer.setup_client_config("codex", apply=True, config_path=target, command="updated")
            self.assertIn(retained, target.read_text())
            if sys.version_info >= (3, 11):
                import tomllib
                parsed = tomllib.loads(target.read_text())
                self.assertEqual(parsed["projects"]["a.b"]["x"], 1)
                self.assertEqual(parsed["mcp_servers"]["jianying"]["command"], "updated")

    def test_toml_multiline_strings_do_not_create_table_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp).resolve() / "config.toml"
            for delimiter in (chr(34) * 3, chr(39) * 3):
                retained = 'description = ' + delimiter + '\n[mcp_servers.jianying]\ncommand = "inside text"\n' + delimiter + '\n'
                target.write_text(retained + '\n[mcp_servers.jianying]\ncommand = "old"\n')
                installer.setup_client_config("codex", apply=True, config_path=target)
                self.assertIn(retained, target.read_text())
                if sys.version_info >= (3, 11):
                    import tomllib
                    self.assertIn("inside text", tomllib.loads(target.read_text())["description"])

    def test_toml_unsupported_inline_and_dotted_keys_fail_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for index, original in enumerate(('mcp_servers = { jianying = { command = "old" } }\n', 'mcp_servers.jianying.command = "old"\n')):
                target = root / f"config-{index}.toml"
                target.write_text(original)
                with self.subTest(original=original), self.assertRaises(ValueError):
                    installer.setup_client_config("codex", apply=True, config_path=target)
                self.assertEqual(target.read_text(), original)
                self.assertEqual(list(root.glob(target.name + ".bak.*")), [])


class InstallationCliAndReleaseTests(unittest.TestCase):
    def run_cli(self, args: list[str], home: pathlib.Path) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, HOME=str(home), PYTHONPATH=str(SRC_DIR), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-B", "-W", "error", "-m", "jianying_mcp", *args], cwd=home, env=env, text=True, capture_output=True, timeout=30)

    def test_install_cli_offline_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / "native.tar.gz")
            proc = self.run_cli(["--install-native", "--archive", str(archive), "--sha256", digest(archive.read_bytes()), "--bin-dir", str(root / "bin")], root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])
            for name in BINARIES:
                self.assertTrue(os.access(root / "bin" / name, os.X_OK))

    def test_setup_cli_preview_and_apply_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / "client.json"
            args = ["--setup-client", "cursor", "--config-path", str(target), "--command", "custom-jianying"]
            proc = self.run_cli(args, root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(json.loads(proc.stdout)["applied"])
            self.assertFalse(target.exists())
            proc = self.run_cli(args + ["--apply"], root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["applied"])
            self.assertEqual(json.loads(target.read_text())["mcpServers"]["jianying"]["command"], "custom-jianying")

    def test_cli_bad_checksum_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / "native.tar.gz")
            proc = self.run_cli(["--install-native", "--archive", str(archive), "--sha256", "0" * 64, "--bin-dir", str(root / "bin")], root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertRegex(proc.stdout + proc.stderr, r"(?i)sha|checksum|digest")

    def test_cli_corrupt_archive_reports_json_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = root / "invalid.tar.gz"
            archive.write_bytes(b"not an archive")
            proc = self.run_cli(["--install-native", "--archive", str(archive), "--bin-dir", str(root / "bin")], root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("Traceback", proc.stderr)
            error = json.loads(proc.stderr)
            self.assertFalse(error["ok"])
            self.assertTrue(error["error"])

    def test_shell_permissions_syntax_and_cross_platform_plan(self) -> None:
        script = REPO_ROOT / "scripts/install.sh"
        self.assertTrue(script.is_file())
        self.assertEqual(script.stat().st_mode & 0o777, 0o755)
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            env = dict(os.environ, HOME=temp, PYTHONDONTWRITEBYTECODE="1")
            proc = subprocess.run(["bash", str(script), "--dry-run", "--repo", "acme/jianying-mcp", "--version", "v0.3.0b1", "--venv-dir", str(root / "venv"), "--bin-dir", str(root / "bin")], cwd=root, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("acme/jianying-mcp", proc.stdout)
            self.assertIn("v0.3.0b1", proc.stdout)
            self.assertIn(str(root / "venv"), proc.stdout)
            self.assertEqual(list(root.iterdir()), [])

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64", "requires macOS Apple Silicon")
    def test_shell_real_offline_wheel_and_native_install(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            wheel = minimal_wheel(root)
            archive = native_archive(root / "native.tar.gz")
            env = dict(os.environ, HOME=temp, PYTHONDONTWRITEBYTECODE="1", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1", UV_OFFLINE="1")
            env.pop("PYTHONPATH", None)
            proc = subprocess.run(["bash", str(REPO_ROOT / "scripts/install.sh"), "--from-local", str(wheel), "--native-archive", str(archive), "--native-sha256", digest(archive.read_bytes()), "--venv-dir", str(root / "venv"), "--bin-dir", str(root / "bin")], cwd=root, env=env, text=True, capture_output=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for name in BINARIES:
                self.assertEqual((root / "bin" / name).read_bytes(), PAYLOAD)
            health = subprocess.run([str(root / "venv/bin/jianying-mcp"), "--health"], cwd=root, env=dict(env, JIANYING_MCP_BIN_DIR=str(root / "bin")), text=True, capture_output=True, timeout=20)
            self.assertEqual(health.returncode, 0, health.stderr)
            output = json.loads(health.stdout)
            self.assertTrue(output["binaries"]["agent_desktop_executable"])
            self.assertFalse(output["native_patches"]["source_checkout_present"])
        self.assertFalse((REPO_ROOT / "build").exists())
        self.assertFalse((REPO_ROOT / "dist").exists())
        self.assertFalse((REPO_ROOT / "bin").exists())

    def test_release_workflow_contract(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_bytes().decode("utf-8")
        self.assertNotIn("\t", workflow)
        self.assertRegex(workflow, r"(?m)^name: Release$")
        self.assertRegex(workflow, r"(?m)^permissions: \{ contents: read \}$")
        self.assertRegex(workflow, r"(?m)^\s*runs-on:\s*macos-15\s*$")
        self.assertNotIn("macos-14", workflow)
        for required in ("workflow_dispatch:", "concurrency:", 'PYTHONDONTWRITEBYTECODE: "1"', "build-python-dist:", "build-native-macos-arm64:", "publish-release:", "actions/upload-artifact@v7", "actions/download-artifact@v8", "actions/checkout@v6", "actions/setup-python@v6", "persist-credentials: false", "${{ github.repository }}", "SHA256SUMS.txt", "MANIFEST.json", "b0b7277bea09b770ef9d1fb45aad667bc432cd57", "lipo -archs", "merge-multiple: true", "contents: write", "git archive HEAD"):
            with self.subTest(required=required):
                self.assertIn(required, workflow)
        self.assertEqual(workflow.count("actions/checkout@v6"), workflow.count("persist-credentials: false"))
        self.assertIn("scripts/install.sh", (REPO_ROOT / "MANIFEST.in").read_text().splitlines()[0])



class ReleaseGateRegressionTests(unittest.TestCase):
    def _publish(self, tag: str, root: pathlib.Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        script = "\n".join(line[10:] for line in workflow.rsplit("        run: |\n", 1)[1].split("\n") if line)
        fake = root / "gh"
        fake.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$CAPTURE"\n')
        fake.chmod(0o755)
        capture = root / "args.txt"
        if capture.exists():
            capture.unlink()
        env = dict(os.environ, PATH=str(root), CAPTURE=str(capture), RELEASE_TAG=tag,
                   RELEASE_DIST=str(root), RELEASE_NOTES=str(root / "notes.md"))
        proc = subprocess.run(["/bin/bash", "-c", script], env=env, text=True, capture_output=True, timeout=10)
        return proc, capture.read_text().splitlines() if capture.exists() else []

    def test_release_tag_classification_executes_publish_script(self) -> None:
        tags = {"v1.0.0.dev1": True, "v0.3.0b1": True, "v1.0.0": False,
                "v1.0.0-alpha.1": True, "v1.0.0rc1": True, "v2.3.4beta2": True,
                "v1.0.0.post1": False, "v1.0.0-post1": False,
                "v1.0.0a1.post1.dev1": True}
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for tag, prerelease in tags.items():
                with self.subTest(tag=tag):
                    proc, args = self._publish(tag, root)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(args[:3], ["release", "create", tag])
                    self.assertEqual("--prerelease" in args, prerelease)

    def test_release_rejects_unsupported_tags_before_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for tag in ("v1.0", "1.0.0", "v1.0.0-preview1", "v1.0.0-alpha..1", "v1.0.0garbage", "v1.0.0\n",
                        "v1.0.0b1rc1", "v1.0.0dev1b2", "v1.0.0aa1", "v1.0.0post1post2",
                        "v1.0.0alpha", "v1.0.0-foo"):
                with self.subTest(tag=tag):
                    proc, args = self._publish(tag, root)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("Unsupported release tag", proc.stderr)
                    self.assertEqual(args, [])

    def test_release_publish_requires_push_even_for_tag_dispatch(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        job = workflow.split("  publish-release:\n", 1)[1]
        self.assertRegex(job, r"(?m)^    if: github\.event_name == 'push' && startsWith\(github\.ref, 'refs/tags/v'\)$")
        self.assertIn("manual builds do not publish", workflow)

    def test_release_push_checkout_ignores_dispatch_input(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        jobs = dict(re.findall(r"(?ms)^  ([a-z][a-z0-9-]+):\n(.*?)(?=^  [a-z][a-z0-9-]+:\n|\Z)", workflow))
        checkout = "ref: ${{ github.event_name == 'push' && github.sha || inputs.tag_name || github.ref }}"
        for name in ("build-python-dist", "build-native-macos-arm64"):
            with self.subTest(job=name):
                steps = re.split(r"(?m)^      - ", jobs[name])[1:]
                self.assertTrue(steps[0].startswith("uses: actions/checkout@v6\n"))
                self.assertIn(checkout, steps[0])
                self.assertNotIn("github.ref_name", steps[0])
                self.assertTrue(steps[1].startswith("name: Verify checked-out commit matches pushed SHA\n"))
                self.assertIn("if: github.event_name == 'push'\n", steps[1])
                self.assertIn("EXPECTED_SHA: ${{ github.sha }}\n", steps[1])
                self.assertIn('run: test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"', steps[1])
        self.assertIn("RELEASE_REF: ${{ github.event_name == 'push' && github.ref_name || inputs.tag_name || github.ref_name }}", workflow)

    def test_exact_tag_sha_checkout_with_same_named_branch_and_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()

            def git(*args, **kwargs):
                return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True,
                                      check=True, timeout=10, **kwargs).stdout.strip()

            git("init", "--quiet")
            # Import two commits without invoking git commit or touching this checkout.
            stream = ""
            for mark, message in ((1, "tag commit"), (2, "branch commit")):
                stream += ("commit refs/heads/v1.0.0\n"
                           f"mark :{mark}\n"
                           "committer Regression Test <test@example.invalid> 1700000000 +0000\n"
                           f"data {len(message)}\n{message}\n\n")
            git("fast-import", "--quiet", input=stream)
            branch_sha = git("rev-parse", "refs/heads/v1.0.0")
            tag_sha = git("rev-parse", "refs/heads/v1.0.0^")
            git("update-ref", "refs/tags/v1.0.0", tag_sha)
            self.assertNotEqual(tag_sha, branch_sha)
            git("checkout", "--quiet", tag_sha)
            self.assertEqual(git("rev-parse", "HEAD"), tag_sha)
            self.assertNotEqual(git("rev-parse", "HEAD"), branch_sha)
            workflow = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
            guards = re.findall(r'(?m)^        run: (test "\$\(git rev-parse HEAD\)" = "\$EXPECTED_SHA")$', workflow)
            self.assertEqual(len(guards), 2)
            for guard in guards:
                for expected, returncode in ((tag_sha, 0), (branch_sha, 1)):
                    with self.subTest(expected=expected, guard=guard):
                        result = subprocess.run(["/bin/bash", "-c", guard], cwd=root,
                                                env=dict(os.environ, EXPECTED_SHA=expected),
                                                capture_output=True, text=True, timeout=10)
                        self.assertEqual(result.returncode, returncode, result.stderr)


class NativeSecurityRegressionTests(unittest.TestCase):
    def test_offline_requires_archive_checksum_and_matching_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / 'native.tar.gz')
            for checksum_text in (None, digest(PAYLOAD) + '  other.tar.gz\n'):
                with self.subTest(checksum_text=checksum_text):
                    if checksum_text:
                        (root / installer.CHECKSUMS_NAME).write_text(checksum_text)
                    with patch.object(installer, 'safe_extract_native_tarball') as extract:
                        with self.assertRaisesRegex(installer.InstallerError, 'requires --sha256'):
                            installer.install_native_binaries(archive_path=archive, bin_dir=root / 'bin')
                        extract.assert_not_called()
                    self.assertFalse((root / 'bin').exists())

    def test_offline_requires_manifest_even_with_valid_archive_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / 'native.tar.gz', manifest_style='')
            with self.assertRaisesRegex(installer.InstallerError, 'MANIFEST.json'):
                installer.install_native_binaries(archive_path=archive, archive_sha256=digest(archive.read_bytes()), bin_dir=root / 'bin')
            self.assertFalse((root / 'bin').exists())

    def test_offline_sibling_digest_success(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / 'native.tar.gz')
            (root / installer.CHECKSUMS_NAME).write_text(digest(archive.read_bytes()) + '  native.tar.gz\n')
            result = installer.install_native_binaries(archive_path=archive, bin_dir=root / 'bin')
            self.assertEqual(result['status'], 'installed')

    def test_pax_header_bytes_are_bounded_before_tar_parses_them(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = root / 'pax.tar.gz'
            with tarfile.open(archive, 'w:gz', format=tarfile.PAX_FORMAT) as stream:
                member = tarfile.TarInfo('file')
                member.pax_headers = {'comment': 'x' * 32768}
                stream.addfile(member, io.BytesIO())
            self.assertLess(archive.stat().st_size, 400)
            with self.assertRaisesRegex(installer.InstallerError, 'decompressed byte limit'):
                installer.safe_extract_native_tarball(archive, root / 'out', max_total_bytes=16384)
            self.assertFalse((root / 'out/file').exists())

    def test_managed_upgrade_is_one_atomic_entry_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / 'native.tar.gz')
            target = root / 'bin'
            args = dict(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target)
            installer.install_native_binaries(**args, release_tag='v1.0.0')
            old_link = os.readlink(target / '.jianying-mcp-current')
            original_replace = os.replace
            activations = []
            def observe(source, destination):
                if destination == target / '.jianying-mcp-current':
                    # Both old entrypoints still resolve to the same old complete set.
                    self.assertEqual(os.readlink(target / '.jianying-mcp-current'), old_link)
                    for name in BINARIES:
                        self.assertEqual((target / name).read_bytes(), PAYLOAD)
                        self.assertTrue((pathlib.Path(source).resolve() / name).is_file())
                    activations.append(destination)
                elif pathlib.Path(destination).name in BINARIES:
                    self.fail('Managed upgrade must not replace individual entrypoints')
                return original_replace(source, destination)
            with patch.object(installer.os, 'replace', side_effect=observe):
                result = installer.install_native_binaries(**args, release_tag='v2.0.0')
            self.assertEqual(result['status'], 'upgraded')
            self.assertEqual(len(activations), 1)
            self.assertNotEqual(os.readlink(target / '.jianying-mcp-current'), old_link)
            receipt = json.loads((target / '.jianying-mcp-current/.install-receipt.json').read_text())
            self.assertEqual(receipt['release_tag'], 'v2.0.0')
            self.assertEqual(receipt['files'], {n: digest(PAYLOAD) for n in BINARIES})
            self.assertTrue((target / old_link).is_dir())

    def test_failed_managed_switch_preserves_whole_old_set(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / 'native.tar.gz')
            target = root / 'bin'
            args = dict(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target)
            installer.install_native_binaries(**args, release_tag='v1.0.0')
            old_link = os.readlink(target / '.jianying-mcp-current')
            original_replace = os.replace
            def interrupt(source, destination):
                if destination == target / '.jianying-mcp-current':
                    raise KeyboardInterrupt('interrupt before atomic activation')
                return original_replace(source, destination)
            with patch.object(installer.os, 'replace', side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    installer.install_native_binaries(**args, release_tag='v2.0.0')
            self.assertEqual(os.readlink(target / '.jianying-mcp-current'), old_link)
            for name in BINARIES:
                self.assertEqual((target / name).read_bytes(), PAYLOAD)

    def test_changed_archive_digest_upgrades_both_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / 'bin'
            first = native_archive(root / 'first.tar.gz')
            installer.install_native_binaries(archive_path=first, sha256=digest(first.read_bytes()), bin_dir=target)
            updated = PAYLOAD + b'# new version\n'
            with patch.dict(globals(), PAYLOAD=updated):
                second = native_archive(root / 'second.tar.gz')
            result = installer.install_native_binaries(archive_path=second, sha256=digest(second.read_bytes()), bin_dir=target)
            self.assertEqual(result['status'], 'upgraded')
            for name in BINARIES:
                self.assertEqual((target / name).read_bytes(), updated)

    def test_tampered_installed_binary_is_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            archive = native_archive(root / 'native.tar.gz')
            args = dict(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=root / 'bin')
            installer.install_native_binaries(**args)
            (root / 'bin' / BINARIES[0]).write_bytes(b'tampered')
            result = installer.install_native_binaries(**args)
            self.assertEqual(result['status'], 'upgraded')
            for name in BINARIES:
                self.assertEqual((root / 'bin' / name).read_bytes(), PAYLOAD)

    def test_latest_release_resolves_before_comparing_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            payload = native_archive(root / 'native.tar.gz').read_bytes()
            urls = []
            current_tag = ['v1.0.0']
            def download(url, path, timeout_s, max_bytes):
                urls.append(url)
                if 'api.github.com' in url:
                    path.write_text(json.dumps({'tag_name': current_tag[0]}))
                elif url.endswith(installer.CHECKSUMS_NAME):
                    path.write_text(digest(payload) + '  ' + installer.NATIVE_TARBALL_NAME + '\n')
                else:
                    path.write_bytes(payload)
            with patch.object(installer, '_download', side_effect=download):
                args = dict(repo='acme/jianying-mcp', bin_dir=root / 'bin')
                installer.install_native_binaries(**args)
                urls.clear()
                same = installer.install_native_binaries(**args)
                self.assertEqual(same['status'], 'already_installed')
                self.assertEqual(len(urls), 2)  # metadata + checksums, no native payload
                current_tag[0] = 'v2.0.0'
                newer = installer.install_native_binaries(**args)
                self.assertEqual(newer['status'], 'upgraded')
                self.assertEqual(newer['release_tag'], 'v2.0.0')

    def test_latest_prerelease_fallback_selects_newest_published_release(self) -> None:
        import urllib.error
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            def download(url, path, timeout_s, max_bytes):
                if url.endswith('/latest'):
                    error = urllib.error.HTTPError(url, 404, 'No formal release', {}, None)
                    error.close()
                    raise error
                path.write_text(json.dumps([
                    {'tag_name': 'v1.0.0b1', 'published_at': '2026-01-01'},
                    {'tag_name': 'v1.0.0b3', 'published_at': '2026-01-03', 'draft': True},
                    {'tag_name': 'v1.0.0b2', 'published_at': '2026-01-02'},
                ]))
            with patch.object(installer, '_download', side_effect=download):
                self.assertEqual(installer._resolve_release_tag('acme/project', 'latest', root, 10), 'v1.0.0b2')

    def test_toml_unicode_separators_and_multiline_text_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp) / 'config.toml'
            for separator in ('\u2028', '\u2029', '\x85'):
                for delimiter in ('"', '"""', "'''"):
                    retained = 'description = ' + delimiter + 'before' + separator + '[mcp_servers.jianying]' + separator + 'after' + delimiter + '\n'
                    original = retained + '[mcp_servers.other]\ncommand = "keep"\n[projects."/path/to/project"]\ntrust_level = "trusted"\n[mcp_servers.jianying]\ncommand = "old"\n'
                    with self.subTest(separator=ascii(separator), delimiter=delimiter):
                        if sys.version_info >= (3, 11):
                            import tomllib
                            tomllib.loads(original)
                        target.write_text(original)
                        installer.setup_client_config('codex', apply=True, config_path=target, command='updated')
                        updated = target.read_text()
                        self.assertIn(retained, updated)
                        if sys.version_info >= (3, 11):
                            result = tomllib.loads(updated)
                            self.assertEqual(result['mcp_servers']['other']['command'], 'keep')
                            self.assertEqual(result['projects']['/path/to/project']['trust_level'], 'trusted')
                            self.assertEqual(result['mcp_servers']['jianying']['command'], 'updated')

    def test_invalid_toml_refuses_write_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp) / 'config.toml'
            original = '[other]\nx = [1,\n'
            target.write_text(original)
            with self.assertRaises(ValueError):
                installer.setup_client_config('codex', apply=True, config_path=target)
            self.assertEqual(target.read_text(), original)
            self.assertEqual(list(target.parent.glob('*.bak.*')), [])

    def test_invalid_merged_toml_refuses_write(self) -> None:
        if sys.version_info >= (3, 11):
            with tempfile.TemporaryDirectory() as temp:
                target = pathlib.Path(temp) / 'config.toml'
                target.write_text('[other]\nx = 1\n')
                with patch.object(installer.json, 'dumps', return_value='invalid bare value'):
                    with self.assertRaises(installer.InstallerError):
                        installer.setup_client_config('codex', apply=True, config_path=target)
                self.assertEqual(target.read_text(), '[other]\nx = 1\n')
                self.assertEqual(list(target.parent.glob('*.bak.*')), [])


class R2InstallerRegressionTests(unittest.TestCase):
    def test_legacy_interrupt_immediately_after_replace_restores_original_files(self) -> None:
        for interrupt_at in ("legacy-current", *BINARIES, "activation"):
            with self.subTest(interrupt_at=interrupt_at), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp).resolve()
                target = root / "bin"
                target.mkdir()
                originals = {name: ("old " + name).encode() for name in BINARIES}
                for name, content in originals.items():
                    (target / name).write_bytes(content)
                    (target / name).chmod(0o755)
                archive = native_archive(root / "native.tar.gz")
                replace = os.replace
                interrupted = False
                current_swaps = 0

                def interrupt_after_replace(source, destination):
                    nonlocal interrupted, current_swaps
                    destination = pathlib.Path(destination)
                    if destination == target / ".jianying-mcp-current":
                        current_swaps += 1
                        point = "legacy-current" if current_swaps == 1 else "activation"
                    else:
                        point = destination.name
                    replace(source, destination)
                    if point == interrupt_at and not interrupted:
                        interrupted = True
                        raise KeyboardInterrupt("immediately after replace")

                with patch.object(installer.os, "replace", side_effect=interrupt_after_replace):
                    with self.assertRaisesRegex(KeyboardInterrupt, "immediately after replace"):
                        installer.install_native_binaries(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target)
                self.assertTrue(interrupted)
                for name, content in originals.items():
                    self.assertFalse((target / name).is_symlink())
                    self.assertEqual((target / name).read_bytes(), content)
                    self.assertEqual((target / name).stat().st_mode & 0o777, 0o755)
                self.assertFalse(os.path.lexists(target / ".jianying-mcp-current"))
                self.assertEqual(list(target.glob(".jianying-current-*")), [])
                releases = target / ".jianying-mcp-releases"
                self.assertEqual(list(releases.glob(".migration-backup-*")), [])
                self.assertEqual(list(releases.glob("legacy-*")), [])

    def test_legacy_migration_has_complete_current_before_entrypoint_changes(self) -> None:
        for old_names in (BINARIES, BINARIES[:1]):
            with self.subTest(old_names=old_names), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp).resolve()
                target = root / "bin"
                target.mkdir()
                for name in old_names:
                    (target / name).write_bytes(("old " + name).encode())
                archive = native_archive(root / "native.tar.gz")
                replace = os.replace
                entries = []

                def observe(source, destination):
                    if pathlib.Path(destination).parent == target and pathlib.Path(destination).name in BINARIES:
                        self.assertEqual(pathlib.Path(source).parent.parent, target / ".jianying-mcp-releases")
                        for name in BINARIES:
                            expected = ("old " + name).encode() if name in old_names else PAYLOAD
                            self.assertEqual((target / ".jianying-mcp-current" / name).read_bytes(), expected)
                        entries.append(pathlib.Path(destination).name)
                    return replace(source, destination)

                with patch.object(installer.os, "replace", side_effect=observe):
                    installer.install_native_binaries(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target)
                self.assertEqual(entries, list(BINARIES))
                for name in BINARIES:
                    self.assertEqual((target / name).read_bytes(), PAYLOAD)
                self.assertEqual(len(list((target / ".jianying-mcp-releases").iterdir())), 1)

    def test_legacy_interrupt_removes_entries_that_did_not_previously_exist(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / "bin"
            target.mkdir()
            (target / BINARIES[0]).write_bytes(b"old main")
            archive = native_archive(root / "native.tar.gz")
            replace = os.replace

            def interrupt_after_helper(source, destination):
                replace(source, destination)
                if destination == target / BINARIES[1]:
                    raise KeyboardInterrupt("after creating previously absent helper")

            with patch.object(installer.os, "replace", side_effect=interrupt_after_helper):
                with self.assertRaises(KeyboardInterrupt):
                    installer.install_native_binaries(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target)
            self.assertEqual((target / BINARIES[0]).read_bytes(), b"old main")
            self.assertFalse((target / BINARIES[0]).is_symlink())
            self.assertFalse(os.path.lexists(target / BINARIES[1]))
            self.assertFalse(os.path.lexists(target / ".jianying-mcp-current"))

    def test_legacy_interrupt_restores_preexisting_current_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            target = root / "bin"
            releases = target / ".jianying-mcp-releases"
            releases.mkdir(parents=True)
            for name in BINARIES:
                (target / name).write_bytes(b"old ordinary binary")
            current = target / ".jianying-mcp-current"
            old_link = ".jianying-mcp-releases/prior-missing-release"
            current.symlink_to(old_link)
            archive = native_archive(root / "native.tar.gz")
            replace = os.replace
            swaps = 0

            def interrupt_after_activation(source, destination):
                nonlocal swaps
                replace(source, destination)
                if destination == current:
                    swaps += 1
                    if swaps == 2:
                        raise KeyboardInterrupt("after activation")

            with patch.object(installer.os, "replace", side_effect=interrupt_after_activation):
                with self.assertRaises(KeyboardInterrupt):
                    installer.install_native_binaries(archive_path=archive, sha256=digest(archive.read_bytes()), bin_dir=target)
            self.assertEqual(os.readlink(current), old_link)
            for name in BINARIES:
                self.assertFalse((target / name).is_symlink())
                self.assertEqual((target / name).read_bytes(), b"old ordinary binary")

    def _assert_non_jianying_toml_equal(self, original: str, merged: str) -> None:
        if sys.version_info >= (3, 11):
            import tomllib
            before = tomllib.loads(original)
            after = tomllib.loads(merged)
            for doc in (before, after):
                servers = doc.get("mcp_servers", {})
                servers.pop("jianying", None)
                if not servers:
                    doc.pop("mcp_servers", None)
            self.assertEqual(before, after)

    def test_r2_toml_four_quote_counterexample_preserves_project(self) -> None:
        original = ('[mcp_servers.jianying]\ncommand = """old"""" # """"\n'
                    '[projects."/safe"]\ntrust_level = "trusted"\n# """\n')
        entry = installer.build_client_config("codex", command="updated")["mcp_servers"]["jianying"]
        merged = installer._merge_toml(original, entry)
        self.assertIn('[projects."/safe"]', merged)
        self._assert_non_jianying_toml_equal(original, merged)

    def test_toml_three_to_five_quote_closings_and_escapes_preserve_structure(self) -> None:
        entry = installer.build_client_config("codex", command="updated")["mcp_servers"]["jianying"]
        for quote in ('"', "'"):
            for backslashes in range(5):
                for run_len in (3, 4, 5):
                    with self.subTest(quote=quote, backslashes=backslashes, run_len=run_len):
                        escaped = backslashes % 2 if quote == '"' else 0
                        value = quote * 3 + "old" + "\\" * backslashes + quote * (run_len + escaped)
                        original = ('[other.mcp_servers.jianying]\nkeep = [1, 2, 3]\n'
                                    '[mcp_servers.jianying]\ncommand = ' + value + ' # ' + quote * 4 + '\n'
                                    '[projects."/safe"]\ntrust_level = "trusted"\n# ' + quote * 3 + '\n')
                        merged = installer._merge_toml(original, entry)
                        self.assertIn('[projects."/safe"]', merged)
                        self._assert_non_jianying_toml_equal(original, merged)

    def test_toml_more_than_five_unescaped_closing_quotes_are_rejected(self) -> None:
        for quote in ('"', "'"):
            for run_len in (6, 7):
                with self.subTest(quote=quote, run_len=run_len):
                    text = "value = " + quote * 3 + "old" + quote * run_len + "\n"
                    with self.assertRaisesRegex(ValueError, "Invalid TOML multiline string closing delimiter"):
                        installer._toml_sections(text)

    def test_toml_structural_guard_handles_absent_empty_and_other_servers(self) -> None:
        entry = installer.build_client_config("codex", command="updated")["mcp_servers"]["jianying"]
        for original in ("", '[projects."/safe"]\ntrust_level = "trusted"\n',
                         "[mcp_servers]\n", '[mcp_servers.jianying]\ncommand = "old"\n',
                         '[mcp_servers.other]\ncommand = "keep"\n[mcp_servers.jianying]\ncommand = "old"\n'):
            with self.subTest(original=original):
                self._assert_non_jianying_toml_equal(original, installer._merge_toml(original, entry))

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires standard-library TOML parser")
    def test_toml_structure_loss_guard_refuses_write_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = pathlib.Path(temp) / "config.toml"
            original = ('[mcp_servers.jianying]\ncommand = "old"\n'
                        '[projects."/safe"]\ntrust_level = "trusted"\n')
            target.write_text(original)
            # Simulate a scanner regression that eats a valid unrelated table.
            with patch.object(installer, "_toml_sections", return_value=[(0, ("mcp_servers", "jianying"))]):
                with self.assertRaisesRegex(installer.InstallerError, "Non-Jianying TOML configuration changed"):
                    installer.setup_client_config("codex", apply=True, config_path=target)
            self.assertEqual(target.read_text(), original)
            self.assertEqual(list(target.parent.glob("*.bak.*")), [])

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires standard-library TOML parser")
    def test_toml_nan_values_survive_structure_comparison(self) -> None:
        import math
        import tomllib
        original = "values = [nan, +nan, -nan]\n"
        entry = installer.build_client_config("codex", command="updated")["mcp_servers"]["jianying"]
        values = tomllib.loads(installer._merge_toml(original, entry))["values"]
        self.assertTrue(all(math.isnan(value) for value in values))
        self.assertEqual([math.copysign(1, value) for value in values], [1, 1, -1])


class ShellInstallRegressionTests(unittest.TestCase):
    def _run(self, root, args, *, stubs=(), extra=None, fake_uname: tuple[str, str] | None = None):
        fake_bin = root / 'fake-bin'
        fake_bin.mkdir(exist_ok=True)
        for name in ('python3', 'bash', 'git', 'uname', 'cat', 'mktemp', 'mkdir', 'ln'):
            if name == 'uname' and fake_uname is not None:
                continue
            actual = __import__('shutil').which(name)
            if actual and not (fake_bin / name).exists():
                (fake_bin / name).symlink_to(actual)
        if fake_uname is not None:
            sysname, machine = fake_uname
            uname = fake_bin / 'uname'
            if uname.is_symlink():
                uname.unlink()
            uname.write_text('#!' + sys.executable + '\nimport sys\n'
                             + f'print({machine!r} if sys.argv[1:] == ["-m"] else {sysname!r})\n')
            uname.chmod(0o755)
        for name in stubs:
            stub = fake_bin / name
            stub.write_text('#!' + sys.executable + '\n' + '''import json, os, pathlib, subprocess, sys
root = pathlib.Path(os.environ['TEST_ROOT'])
args = sys.argv[1:]
with (root / 'calls').open('a') as log:
    log.write(json.dumps([pathlib.Path(sys.argv[0]).name, *args]) + '\\n')
name = pathlib.Path(sys.argv[0]).name
if name == 'uv' and args[:3] == ['tool', 'dir', '--bin']:
    print(root / 'tool-bin')
elif name == 'uv' and args[:1] == ['venv']:
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', args[-1]], check=True)
elif (name == 'uv' and args[:2] in (['tool', 'install'], ['pip', 'install'])) or name == 'pipx':
    if name == 'uv' and args[:2] == ['pip', 'install']:
        destination = pathlib.Path(args[args.index('--python') + 1]).parent
    else:
        destination = root / 'tool-bin'
    destination.mkdir(parents=True, exist_ok=True)
    executable = destination / 'jianying-mcp'
    executable.write_text('#!/bin/sh\\nprintf "option: %s\\\\n" "$@" >> "$TEST_ROOT/native-calls"\\necho "{}"\\n')
    executable.chmod(0o755)
else:
    sys.exit(9)
''')
            stub.chmod(0o755)
        env = dict(os.environ, HOME=str(root / 'home'), PATH=str(fake_bin), TEST_ROOT=str(root),
                   PIPX_BIN_DIR=str(root / 'tool-bin'), PYTHONDONTWRITEBYTECODE='1')
        if extra:
            env.update(extra)
        proc = subprocess.run(['/bin/bash', str(REPO_ROOT / 'scripts/install.sh'), *args],
                              cwd=root, env=env, text=True, capture_output=True, timeout=90)
        return proc

    def _calls(self, root):
        return [json.loads(line) for line in (root / 'calls').read_text().splitlines()]

    def test_shell_uv_tool_local_wheel_offline_force_reinstall(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            wheel = minimal_wheel(root)
            proc = self._run(root, ['--from-local', str(wheel), '--no-native'], stubs=('uv',))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            command = self._calls(root)[0]
            self.assertEqual(command[:3], ['uv', 'tool', 'install'])
            for required in ('--offline', '--force', '--reinstall', str(wheel)):
                self.assertIn(required, command)
            self.assertNotIn('--no-deps', command)

    def test_shell_pipx_local_wheel_forces_offline_reinstall(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            wheel = minimal_wheel(root)
            proc = self._run(root, ['--from-local', str(wheel), '--no-native'], stubs=('pipx',))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            command = self._calls(root)[0]
            self.assertEqual(command[:3], ['pipx', 'install', '--force'])
            self.assertIn('--pip-args=--no-deps --no-index', command)
            self.assertEqual(command[-1], str(wheel))

    def test_shell_uv_venv_created_once_then_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            wheel = minimal_wheel(root)
            args = ['--from-local', str(wheel), '--no-native', '--venv-dir', str(root / 'venv')]
            for _ in range(2):
                proc = self._run(root, args, stubs=('uv',))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            calls = self._calls(root)
            self.assertEqual(sum(call[:2] == ['uv', 'venv'] for call in calls), 1)
            installs = [call for call in calls if call[:3] == ['uv', 'pip', 'install']]
            self.assertEqual(len(installs), 2)
            for call in installs:
                for flag in ('--offline', '--no-deps', '--reinstall'):
                    self.assertIn(flag, call)

    def test_shell_conflicting_venv_directory_preserves_existing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            wheel = minimal_wheel(root)
            target = root / 'venv'
            target.mkdir()
            marker = target / 'important.txt'
            marker.write_text('keep')
            proc = self._run(root, ['--from-local', str(wheel), '--no-native', '--venv-dir', str(target)], stubs=('uv',))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('not a valid virtual environment', proc.stderr)
            self.assertEqual(marker.read_text(), 'keep')
            self.assertFalse((root / 'calls').exists())

    def test_shell_source_missing_backend_is_actionable_and_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            source = root / 'source'
            source.mkdir()
            (source / 'pyproject.toml').write_text('[build-system]\nrequires = ["setuptools>=77"]\nbuild-backend = "setuptools.build_meta"\n')
            proc = self._run(root, ['--from-local', str(source), '--no-native', '--venv-dir', str(root / 'venv')], stubs=('uv',))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('Offline source build needs local setuptools>=77', proc.stderr)
            self.assertFalse(any(call[:3] == ['uv', 'pip', 'install'] for call in self._calls(root)))

    def test_shell_native_install_receives_requested_release_tag(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            wheel = minimal_wheel(root)
            archive = root / 'native.tar.gz'
            archive.write_bytes(b'CLI fixture')
            args = ['--from-local', str(wheel), '--version', 'v0.4.0b1',
                    '--native-archive', str(archive), '--native-sha256', '0' * 64]
            proc = self._run(root, args, stubs=('uv',), fake_uname=('Darwin', 'arm64'))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            calls = (root / 'native-calls').read_text().splitlines()
            self.assertEqual(calls[:3], ['option: --install-native', 'option: --release-tag', 'option: v0.4.0b1'])
            self.assertIn('option: ' + str(archive), calls)
            script = (REPO_ROOT / 'scripts/install.sh').read_text()
            self.assertIn('version=$(cat "$temporary_source/release-tag")', script)
            linux_root = root / 'linux'
            linux_root.mkdir()
            proc = self._run(linux_root, args, stubs=('uv',), fake_uname=('Linux', 'x86_64'))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn('Native installation requires macOS Apple Silicon', proc.stdout + proc.stderr)
            self.assertFalse((linux_root / 'calls').exists())
            self.assertFalse((linux_root / 'native-calls').exists())

    def _downloader_code(self):
        script = (REPO_ROOT / 'scripts/install.sh').read_text()
        return script.split("<<'PYDOWNLOAD'\n", 1)[1].split('\nPYDOWNLOAD', 1)[0]

    def test_shell_downloader_rejects_unsafe_urls_and_redirects(self):
        import urllib.request
        with tempfile.TemporaryDirectory() as temp:
            namespace = {}
            code = self._downloader_code().split('if requested == "latest":', 1)[0]
            with patch.object(sys, 'argv', ['install', 'acme/project', 'latest', temp]):
                exec(compile(code, '<embedded downloader>', 'exec'), namespace)
            for url in ('http://github.com/a', 'https://github.com.evil.invalid/a',
                        'https://user@github.com/a', 'https://github.com:444/a',
                        'https://github.com/a@evil.invalid'):
                if url.endswith('/a@evil.invalid'):
                    namespace['validate'](url)  # @ in the path is not URL credentials.
                else:
                    with self.subTest(url=url), self.assertRaises(ValueError):
                        namespace['validate'](url)
            handler = namespace['Redirect']()
            with self.assertRaises(ValueError):
                handler.redirect_request(urllib.request.Request('https://github.com/a'), None, 302,
                                         'redirect', {}, 'http://github.com/plaintext')

    def test_shell_downloader_prerelease_fallback_and_verified_wheel(self):
        import urllib.error
        import urllib.request
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            payload = b'verified wheel fixture'
            name = 'jianying_mcp-0.3.0b1-py3-none-any.whl'
            urls = []
            class Response(io.BytesIO):
                def __init__(self, content, url):
                    super().__init__(content)
                    self.url = url
                def geturl(self):
                    return self.url
            def respond(request, timeout):
                url = request.full_url
                urls.append(url)
                if url.endswith('/latest'):
                    error = urllib.error.HTTPError(url, 404, 'no formal latest', {}, None)
                    error.close()
                    raise error
                if '/releases/?' in url:
                    content = json.dumps([{'tag_name': 'v0.3.0b1', 'draft': False, 'prerelease': True}]).encode()
                elif url.endswith('SHA256SUMS.txt'):
                    content = (digest(payload) + '  ' + name + '\n').encode()
                elif url.endswith(name):
                    content = payload
                else:
                    raise AssertionError(url)
                return Response(content, url)
            opener = Mock()
            opener.open.side_effect = respond
            with patch.object(sys, 'argv', ['install', 'acme/project', 'latest', str(root)]), patch.object(urllib.request, 'build_opener', return_value=opener):
                exec(compile(self._downloader_code(), '<embedded downloader>', 'exec'), {})
            self.assertEqual((root / name).read_bytes(), payload)
            self.assertEqual((root / 'release-tag').read_text(), 'v0.3.0b1')
            self.assertEqual(len(urls), 4)
            self.assertTrue(urls[-1].endswith('/releases/download/v0.3.0b1/' + name))

    def test_shell_downloader_digest_failure_does_not_leave_wheel(self):
        import urllib.request
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            class Response(io.BytesIO):
                def geturl(self):
                    return 'https://github.com/acme/project'
            opener = Mock()
            opener.open.side_effect = [Response(b'{"tag_name": "v1.0.0"}'),
                                       Response(('0' * 64 + '  jianying_mcp-1.0.0-py3-none-any.whl\n').encode()),
                                       Response(b'tampered')]
            with patch.object(sys, 'argv', ['install', 'acme/project', 'v1.0.0', str(root)]), patch.object(urllib.request, 'build_opener', return_value=opener), self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                exec(compile(self._downloader_code(), '<embedded downloader>', 'exec'), {})
            self.assertEqual(list(root.iterdir()), [])

    def test_shell_source_directory_passes_no_build_isolation_with_local_backend(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            source = root / 'source'
            source.mkdir()
            (source / 'pyproject.toml').write_text('[build-system]\nrequires = ["setuptools>=77"]\nbuild-backend = "setuptools.build_meta"\n')
            backend = root / 'backend'
            (backend / 'setuptools').mkdir(parents=True)
            (backend / 'setuptools/__init__.py').write_text('')
            (backend / 'setuptools/build_meta.py').write_text('')
            metadata = backend / 'setuptools-77.0.0.dist-info'
            metadata.mkdir()
            (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: setuptools\nVersion: 77.0.0\n')
            proc = self._run(root, ['--from-local', str(source), '--no-native'], stubs=('uv',), extra={'PYTHONPATH': str(backend)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            call = self._calls(root)[0]
            self.assertIn('--no-build-isolation', call)
            self.assertIn('--offline', call)
            self.assertEqual(call[:3], ['uv', 'tool', 'install'])
            self.assertNotEqual(call[-1], str(source))
            self.assertTrue(call[-1].endswith('/source'))
            self.assertFalse((source / 'build').exists())
            self.assertFalse((source / 'dist').exists())

    def test_shell_downloader_rejects_missing_duplicate_and_ambiguous_wheel_checksums(self):
        import urllib.request
        from unittest.mock import Mock
        valid = '1' * 64
        name = 'jianying_mcp-1.0.0-py3-none-any.whl'
        rows = ('', valid + '  unrelated.tar.gz\n',
                f'{valid}  {name}\n{valid}  {name}\n',
                f'{valid}  {name}\n{valid}  jianying_mcp-2.0.0-py3-none-any.whl\n',
                f'{valid}  ../{name}\n')
        for sums in rows:
            with self.subTest(sums=sums), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp).resolve()
                class Response(io.BytesIO):
                    def geturl(self):
                        return 'https://github.com/acme/project'
                opener = Mock()
                opener.open.side_effect = [Response(b'{"tag_name": "v1.0.0"}'), Response(sums.encode())]
                with patch.object(sys, 'argv', ['install', 'acme/project', 'v1.0.0', str(root)]), patch.object(urllib.request, 'build_opener', return_value=opener), self.assertRaises(ValueError):
                    exec(compile(self._downloader_code(), '<embedded downloader>', 'exec'), {})
                self.assertEqual(opener.open.call_count, 2)
                self.assertEqual(list(root.iterdir()), [])


    def test_shell_real_source_build_or_actionable_missing_backend(self):
        import importlib.util
        import shutil

        def clean_venv(path):
            try:
                if path.is_symlink():
                    path.unlink()
                else:
                    shutil.rmtree(path)
            except FileNotFoundError:
                pass

        ensurepip_error = re.compile(
            r"ensurepip is (?:not available|unavailable)|no module named ['\"]?ensurepip\b|Error: Command '\['[^']*',\s*'-m',\s*'ensurepip'(?:,\s*'[^']*')*\]'\s+returned non-zero exit status\s+\d+\.",
            re.IGNORECASE)
        self.assertIsNotNone(ensurepip_error.search(
            "Error: Command '['/tmp/tmp64dfr625/venv/bin/python3', '-m', 'ensurepip', '--upgrade', '--default-pip']' returned non-zero exit status 1."))
        for output in (
                "PermissionError: [Errno 13] Permission denied: \"/tmp/'-m', 'ensurepip'/venv\"",
                "Error: Command '['/tmp/-m, ensurepip/python3', '-m', 'other_module']' returned non-zero exit status 1.",
                "Error: Command '['/tmp/'-m', 'ensurepip'/python3', '-m', 'other_module']' returned non-zero exit status 1."):
            with self.subTest(output=output):
                self.assertIsNone(ensurepip_error.search(output))
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            source = root / 'project'
            package = source / 'src/jianying_mcp'
            package.mkdir(parents=True)
            (source / 'pyproject.toml').write_text(
                '[build-system]\nrequires = ["setuptools>=77"]\nbuild-backend = "setuptools.build_meta"\n'
                '[project]\nname = "jianying-mcp"\nversion = "7.0.0"\ndependencies = []\n'
                '[project.scripts]\njianying-mcp = "jianying_mcp:main"\n'
                '[tool.setuptools.packages.find]\nwhere = ["src"]\n')
            (package / '__init__.py').write_text('def main():\n    print(\'{"fixture_version": "7.0.0"}\')\n')
            backend = os.environ.get('JIANYING_MCP_TEST_BUILD_BACKEND', '')
            if not backend:
                spec = importlib.util.find_spec('setuptools')
                if spec is not None and spec.origin:
                    backend = str(pathlib.Path(spec.origin).resolve().parent.parent)
            venv = root / 'venv'
            with patch.object(shutil, 'rmtree', side_effect=PermissionError('cleanup denied')) as cleanup:
                with self.assertRaisesRegex(PermissionError, 'cleanup denied'):
                    clean_venv(venv)
                cleanup.assert_called_once_with(venv)
            with patch.object(shutil, 'rmtree', side_effect=FileNotFoundError) as cleanup:
                clean_venv(venv)
                cleanup.assert_called_once_with(venv)
            with patch.object(pathlib.Path, 'is_symlink', return_value=True), \
                    patch.object(pathlib.Path, 'unlink') as unlink, \
                    patch.object(shutil, 'rmtree') as cleanup:
                clean_venv(venv)
                unlink.assert_called_once_with()
                cleanup.assert_not_called()
                unlink.side_effect = PermissionError('unlink denied')
                with self.assertRaisesRegex(PermissionError, 'unlink denied'):
                    clean_venv(venv)
            env = dict(os.environ, HOME=str(root / 'home'), PYTHONPATH=backend,
                       PYTHONDONTWRITEBYTECODE='1', UV_CACHE_DIR=str(root / 'cache'),
                       UV_PYTHON_DOWNLOADS='never', UV_OFFLINE='1', PIP_NO_INDEX='1',
                       PIP_DISABLE_PIP_VERSION_CHECK='1')
            create = subprocess.run([sys.executable, '-B', '-m', 'venv', str(venv)], text=True, capture_output=True, timeout=60)
            missing_ensurepip = create.returncode != 0 and ensurepip_error.search(
                create.stdout + create.stderr) is not None
            if missing_ensurepip:
                clean_venv(venv)
                uv = shutil.which('uv')
                command = ([uv, 'venv', '--python', sys.executable, str(venv)] if uv else
                           [sys.executable, '-B', '-m', 'venv', '--without-pip', str(venv)])
                create = subprocess.run(command, env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(create.returncode, 0, create.stdout + create.stderr)
            probe = subprocess.run([str(venv / 'bin/python'), '-B', '-c',
                                    'import importlib.metadata, setuptools.build_meta; '
                                    'assert int(importlib.metadata.version("setuptools").split(".")[0]) >= 77'],
                                   env=env, text=True, capture_output=True, timeout=15)
            if missing_ensurepip and probe.returncode == 0 and not uv:
                pip = subprocess.run([str(venv / 'bin/python'), '-m', 'pip', '--version'],
                                     env=env, text=True, capture_output=True, timeout=15)
                if pip.returncode != 0:
                    self.skipTest('host python venv lacks ensurepip/pip and uv is unavailable')
            proc = subprocess.run(['/bin/bash', str(REPO_ROOT / 'scripts/install.sh'),
                                   '--from-local', str(source), '--no-native', '--venv-dir', str(venv)],
                                  cwd=root, env=env, text=True, capture_output=True, timeout=120)
            if probe.returncode == 0:
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn('"fixture_version": "7.0.0"', proc.stdout)
                check = subprocess.run([str(venv / 'bin/jianying-mcp'), '--health'],
                                       env=dict(env, PYTHONPATH=''), text=True, capture_output=True, timeout=15)
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertEqual(json.loads(check.stdout)['fixture_version'], '7.0.0')
            else:
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('Offline source build needs local setuptools>=77', proc.stderr)
                self.assertFalse((venv / 'bin/jianying-mcp').exists())
            self.assertFalse((source / 'build').exists())
            self.assertEqual(list(source.rglob('*.egg-info')), [])


if __name__ == "__main__":
    unittest.main()

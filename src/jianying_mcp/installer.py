# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Dependency-free native release installer and reversible MCP client setup."""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import gzip
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import urllib.error
import uuid
from typing import Any

from .config import get_config, health_check, resolve_package_root, resolve_user_bin_dir

NATIVE_TARBALL_NAME = "jianying-mcp-native-macos-arm64.tar.gz"
CHECKSUMS_NAME = "SHA256SUMS.txt"
ALLOWED_DOWNLOAD_HOSTS = ("github.com", "api.github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
_BINARIES = ("agent-desktop", "agent-desktop-macos-helper")
_MAX_BYTES = 128 * 1024 * 1024
_FALLBACK = "Build from source with: python3 native/build_native.py"
_SAFE_ENV = {"JIANYING_MCP_IDLE_SEC": "10.0", "JIANYING_MCP_ALLOW_PAID": "0"}


def _validate_repo(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", value) or ".." in value:
        raise ValueError("Invalid GitHub repository; use --repo <owner>/<repo> or JIANYING_MCP_REPO")
    if any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("Invalid GitHub repository")
    return value


def detect_github_repo(repo_root: pathlib.Path | None = None, explicit_repo: str | None = None) -> str:
    """Resolve a repository from an explicit value, environment, or Git origin."""
    if explicit_repo is not None:
        return _validate_repo(explicit_repo)
    env_repo = os.environ.get("JIANYING_MCP_REPO")
    if env_repo:
        return _validate_repo(env_repo)
    root = pathlib.Path(repo_root) if repo_root is not None else resolve_package_root()
    try:
        result = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                                capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        remote = result.stdout.strip()
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^?#]+)", remote)
        if match:
            repo = match.group(1)
            if repo.endswith(".git"):
                repo = repo[:-4]
            return _validate_repo(repo)
    raise ValueError("Cannot determine GitHub repository; pass --repo <owner>/<repo> or set JIANYING_MCP_REPO")


def _digest(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{64}", value):
        raise ValueError("Expected a 64-digit hexadecimal SHA-256 digest")
    return value.lower()


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse GNU/BSD-compatible SHA-256 sum output, rejecting ambiguous records."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([0-9A-Fa-f]{64}) [ *](.+)", line)
        if not match:
            raise ValueError("Invalid SHA256SUMS line")
        name = match.group(2)
        if name.startswith("./"):
            name = name[2:]
        _relative_path(name)
        value = _digest(match.group(1))
        if name in sums and sums[name] != value:
            raise ValueError(f"Conflicting SHA-256 entries for {name}")
        sums[name] = value
    return sums


def verify_sha256(file_path: pathlib.Path, expected_hex: str) -> str:
    """Stream a file into SHA-256 and fail before use if verification fails."""
    expected = _digest(expected_hex)
    hasher = hashlib.sha256()
    with pathlib.Path(file_path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    actual = hasher.hexdigest()
    if actual != expected:
        raise ValueError(f"SHA-256 mismatch for {pathlib.Path(file_path).name}")
    return actual


def _relative_path(name: str) -> pathlib.PurePosixPath:
    path = pathlib.PurePosixPath(name)
    if (not name or "\\" in name or ":" in name or "\x00" in name or
            path.is_absolute() or ".." in path.parts or path == pathlib.PurePosixPath(".")):
        raise ValueError(f"Unsafe archive/file path: {name!r}")
    return path


class InstallerError(ValueError):
    """An installation failed validation before activating new files."""


class _BoundedStream:
    """Limit gzip output before tarfile can allocate or parse extended headers."""

    def __init__(self, source, limit: int):
        self.source = source
        self.remaining = limit

    def read(self, size: int = -1) -> bytes:
        size = self.remaining + 1 if size < 0 else min(size, self.remaining + 1)
        data = self.source.read(size)
        self.remaining -= len(data)
        if self.remaining < 0:
            raise InstallerError("Native archive exceeds total decompressed byte limit")
        return data


def safe_extract_native_tarball(archive_path: pathlib.Path, dest_dir: pathlib.Path, *,
                                max_total_bytes: int = _MAX_BYTES,
                                require_manifest: bool = True) -> dict[str, Any]:
    """Bound all tar bytes, including PAX headers, and never follow archive links."""
    if pathlib.Path(archive_path).stat().st_size > _MAX_BYTES:
        raise InstallerError("Compressed native archive exceeds size limit")
    dest = pathlib.Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    files: dict[str, pathlib.Path] = {}
    seen: set[str] = set()
    try:
        with gzip.open(archive_path, "rb") as compressed:
            bounded = _BoundedStream(compressed, max_total_bytes)
            with tarfile.open(fileobj=bounded, mode="r|") as archive:
                for count, member in enumerate(archive, 1):
                    if count > 64:
                        raise InstallerError("Native archive exceeds the 64-member limit")
                    if member.name in {".", "./"} and member.isdir():
                        continue
                    relative = _relative_path(member.name)
                    if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                        raise InstallerError("Native archive contains a link or special file")
                    name = str(relative)
                    if name in seen:
                        raise InstallerError(f"Duplicate native archive member: {name}")
                    seen.add(name)
                    if not 0 <= member.size <= max_total_bytes:
                        raise InstallerError("Invalid or oversized archive member")
                    target = dest.joinpath(*relative.parts)
                    if not target.resolve().is_relative_to(dest) or target.resolve() == dest:
                        raise InstallerError("Archive member escapes destination")
                    if any(p.is_symlink() for p in (target, *target.parents) if p != dest.parent):
                        raise InstallerError("Archive destination contains a symbolic link")
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = archive.extractfile(member)
                    if source is None:
                        raise InstallerError(f"Cannot read archive member: {name}")
                    with source, target.open("xb") as output:
                        remaining = member.size
                        while remaining:
                            chunk = source.read(min(remaining, 1024 * 1024))
                            if not chunk:
                                raise InstallerError("Truncated native archive member")
                            output.write(chunk)
                            remaining -= len(chunk)
                    target.chmod(0o644)
                    files[name] = target
            # Include padding and trailing gzip data in the same strict budget.
            while bounded.read(1024 * 1024):
                pass
        for name in _BINARIES:
            if name not in files:
                raise InstallerError(f"Native archive missing required binary: {name}")
        manifest = None
        if "MANIFEST.json" not in files and require_manifest:
            raise InstallerError("Native archive missing required MANIFEST.json")
        if "MANIFEST.json" in files:
            manifest = json.loads(files["MANIFEST.json"].read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                raise InstallerError("MANIFEST.json must be an object")
            verified: set[str] = set()
            for key in ("files", "binaries", "sha256"):
                if key not in manifest:
                    continue
                records = manifest[key]
                if not isinstance(records, dict):
                    raise InstallerError("Invalid manifest hash records")
                for name, record in records.items():
                    if key != "sha256":
                        if not isinstance(record, dict) or "sha256" not in record:
                            raise InstallerError("Missing manifest SHA-256")
                        record = record["sha256"]
                    normalized = str(_relative_path(name))
                    if normalized not in files:
                        raise InstallerError(f"Manifest file missing: {name}")
                    verify_sha256(files[normalized], record)
                    verified.add(normalized)
            if not set(_BINARIES) <= verified:
                raise InstallerError("Manifest must record both native binary SHA-256 values")
    except (ValueError, tarfile.TarError, EOFError, UnicodeError) as exc:
        raise InstallerError(f"Invalid native archive: {exc}") from exc
    for name in _BINARIES:
        files[name].chmod(0o755)
    return {"ok": True, "binaries": {name: str(files[name]) for name in _BINARIES},
            "files": sorted(files), "manifest": manifest}


def _validate_download_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in ALLOWED_DOWNLOAD_HOSTS or
            parts.username is not None or parts.password is not None or parts.port not in (None, 443)):
        raise ValueError("Release download requires HTTPS on an allowed GitHub host")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url: str, path: pathlib.Path, timeout_s: float, max_bytes: int) -> None:
    _validate_download_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with opener.open(url, timeout=timeout_s) as response, path.open("xb") as output:
        _validate_download_url(response.geturl())
        count = 0
        while True:
            chunk = response.read(min(1024 * 1024, max_bytes - count + 1))
            if not chunk:
                break
            count += len(chunk)
            if count > max_bytes:
                raise ValueError("Release download exceeds size limit")
            output.write(chunk)


def _installed_receipt(target: pathlib.Path, skipped: bool) -> dict[str, Any]:
    cfg = dataclasses.replace(get_config(), agent_desktop=str(target / _BINARIES[0]),
                              agent_desktop_helper=str(target / _BINARIES[1]))
    health = health_check(cfg)
    health["paths"]["user_bin_dir"] = str(target)
    return {"ok": True, "status": "already_installed" if skipped else "installed",
            "skipped": skipped, "bin_dir": str(target),
            "binaries": {name: str(target / name) for name in _BINARIES}, "health": health}


def _resolve_release_tag(repo: str, requested: str, stage: pathlib.Path, timeout_s: float) -> str:
    """Resolve latest formal release, falling back to the newest published prerelease."""
    if requested != "latest":
        return requested
    metadata = stage / "release.json"
    try:
        _download(f"https://api.github.com/repos/{repo}/releases/latest", metadata, timeout_s, 1024 * 1024)
        release = json.loads(metadata.read_text(encoding="utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        # A failed request must not leave a partially written destination.
        metadata = stage / "releases.json"
        _download(f"https://api.github.com/repos/{repo}/releases?per_page=100", metadata, timeout_s, 4 * 1024 * 1024)
        releases = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(releases, list):
            raise InstallerError("Invalid GitHub releases response")
        candidates = [r for r in releases if isinstance(r, dict) and not r.get("draft")]
        release = max(candidates, key=lambda r: r.get("published_at") or "", default={})
    if not isinstance(release, dict) or release.get("draft"):
        raise InstallerError("No published GitHub release is available")
    tag = release.get("tag_name", "")
    if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", tag) or ".." in tag:
        raise InstallerError("Invalid resolved release tag")
    return tag


def _matching_install(target: pathlib.Path, tag: str, expected: str | None) -> bool:
    try:
        releases = target / ".jianying-mcp-releases"
        current = target / ".jianying-mcp-current"
        if releases.is_symlink() or not current.is_symlink():
            return False
        if current.resolve().parent != releases.resolve():
            return False
        if any(not (target / name).is_file() or not os.access(target / name, os.X_OK) for name in _BINARIES):
            return False
        receipt = json.loads((target / ".jianying-mcp-current" / ".install-receipt.json").read_text(encoding="utf-8"))
        if expected is not None and receipt["archive_sha256"] != expected:
            return False
        if tag != "latest" and receipt["release_tag"] != tag:
            return False
        _digest(receipt["archive_sha256"])
        for name in _BINARIES:
            if not (target / name).is_symlink() or os.readlink(target / name) != f".jianying-mcp-current/{name}":
                return False
            verify_sha256(target / name, receipt["files"][name])
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _activate_release(target: pathlib.Path, extracted: pathlib.Path, stage: pathlib.Path,
                      tag: str, expected: str) -> None:
    """Prepare a complete immutable set; managed updates replace only one symlink."""
    target.mkdir(parents=True, exist_ok=True)
    releases = target / ".jianying-mcp-releases"
    current = target / ".jianying-mcp-current"
    if releases.is_symlink() or (current.exists() and not current.is_symlink()):
        raise InstallerError("Unsafe native release layout")
    releases.mkdir(exist_ok=True)
    managed = all((target / n).is_symlink() and os.readlink(target / n) == f".jianying-mcp-current/{n}" for n in _BINARIES)
    if not managed and any((target / n).is_symlink() or ((target / n).exists() and not (target / n).is_file()) for n in _BINARIES):
        raise InstallerError("Unsafe existing install target")
    hashes = {n: hashlib.sha256((extracted / n).read_bytes()).hexdigest() for n in _BINARIES}
    (extracted / ".install-receipt.json").write_text(json.dumps(
        {"release_tag": tag, "archive_sha256": expected, "files": hashes}, indent=2) + "\n", encoding="utf-8")
    if sys.platform == "darwin":
        xattr = "/usr/bin/xattr"
        for name in _BINARIES:
            binary = extracted / name
            subprocess.run([xattr, "-d", "com.apple.quarantine", str(binary)], check=False, capture_output=True, timeout=10)
            probe = subprocess.run([xattr, str(binary)], check=False, capture_output=True, timeout=10)
            if probe.returncode != 0 or b"com.apple.quarantine" in probe.stdout.splitlines():
                raise InstallerError("Cannot clear or verify native binary quarantine")
    key = expected[:16] + "-" + uuid.uuid4().hex
    os.replace(extracted, releases / key)
    pending = target / (".jianying-current-" + uuid.uuid4().hex)
    pending.symlink_to(pathlib.Path(".jianying-mcp-releases") / key)
    # Keep rollback files and entrypoint links on the target filesystem.
    backup_dir = pathlib.Path(tempfile.mkdtemp(prefix=".migration-backup-", dir=releases))
    legacy_release = None
    previous_current = os.readlink(current) if current.is_symlink() else None
    created_legacy_current = False
    mutated: list[str] = []
    try:
        if not managed:
            # Migration from ordinary files is reversible on every Python exception.
            for name in _BINARIES:
                if (target / name).exists():
                    shutil.copy2(target / name, backup_dir / name)
            if any((backup_dir / name).exists() for name in _BINARIES) and not current.exists():
                legacy_release = pathlib.Path(tempfile.mkdtemp(prefix="legacy-", dir=releases))
                for name in _BINARIES:
                    saved = backup_dir / name
                    shutil.copy2(saved if saved.exists() else releases / key / name, legacy_release / name)
                legacy_link = backup_dir / ".legacy-current"
                legacy_link.symlink_to(pathlib.Path(".jianying-mcp-releases") / legacy_release.name)
                created_legacy_current = True
                os.replace(legacy_link, current)
            for name in _BINARIES:
                link = backup_dir / (".entry-" + name)
                link.symlink_to(f".jianying-mcp-current/{name}")
                # Register before replace: an asynchronous exception can follow it.
                mutated.append(name)
                os.replace(link, target / name)
        # The only activation operation for an already managed installation.
        os.replace(pending, current)
    except BaseException:
        for name in reversed(mutated):
            if (backup_dir / name).exists():
                os.replace(backup_dir / name, target / name)
            elif (target / name).is_symlink():
                (target / name).unlink()
        if not managed and (created_legacy_current or mutated):
            if previous_current is not None:
                restore = backup_dir / ".restore-current"
                restore.symlink_to(previous_current)
                os.replace(restore, current)
            elif current.is_symlink():
                current.unlink()
        raise
    finally:
        if pending.is_symlink():
            pending.unlink()
        shutil.rmtree(backup_dir)
        if legacy_release is not None:
            shutil.rmtree(legacy_release)


def install_native_binaries(*, repo=None, release_tag="latest", bin_dir=None,
                            archive_path=None, sha256=None, archive_sha256=None,
                            force=False, timeout_s=60.0) -> dict[str, Any]:
    """Verify mandatory archive/manifest hashes, then atomically activate a release."""
    target = pathlib.Path(bin_dir).expanduser().resolve() if bin_dir else resolve_user_bin_dir()
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise InstallerError("Download timeout must be a positive finite number")
    if archive_sha256 is not None:
        if sha256 is not None and _digest(sha256) != _digest(archive_sha256):
            raise InstallerError("Conflicting explicit archive SHA-256 values")
        sha256 = archive_sha256
    sha256 = _digest(sha256) if sha256 is not None else None
    if not isinstance(release_tag, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", release_tag) or ".." in release_tag:
        raise InstallerError("Invalid release tag")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".jianying-native-", dir=target.parent) as temporary:
        stage = pathlib.Path(temporary)
        tag = release_tag
        if archive_path is not None:
            archive = pathlib.Path(archive_path).expanduser().resolve()
            if not archive.is_file():
                raise InstallerError("Native archive does not exist")
            expected = sha256
            sums = archive.parent / CHECKSUMS_NAME
            if expected is None and sums.is_file():
                expected = parse_sha256sums(sums.read_text(encoding="utf-8")).get(archive.name)
            if expected is None:
                raise InstallerError("Local archive requires --sha256 or a matching SHA256SUMS.txt entry")
            expected = _digest(expected)
        else:
            owner_repo = detect_github_repo(explicit_repo=repo)
            try:
                tag = _resolve_release_tag(owner_repo, tag, stage, timeout_s)
                base = f"https://github.com/{owner_repo}/releases/download/{tag}"
                sums = stage / CHECKSUMS_NAME
                _download(f"{base}/{CHECKSUMS_NAME}", sums, timeout_s, 1024 * 1024)
                expected = parse_sha256sums(sums.read_text(encoding="utf-8")).get(NATIVE_TARBALL_NAME)
                if expected is None:
                    raise InstallerError("Release checksum list is missing the native archive")
                if sha256 is not None and sha256 != expected:
                    raise InstallerError("Explicit SHA-256 conflicts with release checksums")
                archive = stage / NATIVE_TARBALL_NAME
                if not force and _matching_install(target, tag, expected):
                    return _installed_receipt(target, True)
                _download(f"{base}/{NATIVE_TARBALL_NAME}", archive, timeout_s, _MAX_BYTES)
            except (OSError, ValueError) as exc:
                raise InstallerError(f"Native release download/verification failed: {exc}. {_FALLBACK}") from exc
        if not force and _matching_install(target, tag, expected):
            return _installed_receipt(target, True)
        try:
            verify_sha256(archive, expected)
        except ValueError as exc:
            suffix = f". {_FALLBACK}" if archive_path is None else ""
            raise InstallerError(str(exc) + suffix) from exc
        extracted = stage / "extracted"
        receipt = safe_extract_native_tarball(archive, extracted, require_manifest=True)
        upgrading = any((target / n).exists() for n in _BINARIES)
        _activate_release(target, extracted, stage, tag, expected)
        result = _installed_receipt(target, False)
        result.update(status="upgraded" if upgrading else "installed", manifest=receipt["manifest"],
                      release_tag=tag, archive_sha256=expected)
        return result


def _client_path(client: str) -> pathlib.Path:
    paths = {
        "claude": pathlib.Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        "cursor": pathlib.Path.home() / ".cursor" / "mcp.json",
        "antigravity": pathlib.Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
        "codex": pathlib.Path.home() / ".codex" / "config.toml",
    }
    if client not in paths:
        raise ValueError("Unsupported client; choose claude, cursor, antigravity, or codex")
    return paths[client]


def build_client_config(client: str, *, command: str | None = None) -> dict[str, Any]:
    """Build a client snippet using an installed CLI and safe default environment."""
    _client_path(client)
    local_command = pathlib.Path.home() / ".local" / "bin" / "jianying-mcp"
    cmd = command or shutil.which("jianying-mcp") or (str(local_command) if local_command.is_file() else "jianying-mcp")
    entry = {"command": cmd, "args": [], "env": dict(_SAFE_ENV)}
    return {"mcp_servers" if client == "codex" else "mcpServers": {"jianying": entry}}


def _toml_keys(text: str, position: int = 0) -> tuple[tuple[str, ...], int]:
    """Read a dotted TOML key while preserving quoted literal dots."""
    keys = []
    while True:
        token = re.match(r'\s*([A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|\'[^\']*\')\s*', text[position:])
        if not token:
            raise ValueError("Unsupported TOML key; configuration was not modified")
        part = token.group(1)
        if part.startswith('"'):
            try:
                key = json.loads(part)
            except ValueError as exc:
                raise ValueError("Unsupported TOML key") from exc
        else:
            key = part[1:-1] if part.startswith("'") else part
        keys.append(key)
        position += token.end()
        if text[position:position + 1] != ".":
            return tuple(keys), position
        position += 1


def _toml_lines(text: str) -> list[str]:
    # TOML permits LF and CRLF, not Unicode separators, as physical line endings.
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _validate_toml(text: str) -> None:
    if sys.version_info >= (3, 11):
        import tomllib
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise InstallerError("Invalid TOML; configuration was not modified") from exc


def _toml_sections(text: str) -> list[tuple[int, tuple[str, ...]]]:
    """Find table headers outside comments and TOML multiline string literals."""
    sections = []
    multiline = None
    current: tuple[str, ...] = ()
    depth = 0
    for index, line in enumerate(_toml_lines(text)):
        if multiline is None and depth == 0 and line.lstrip().startswith("["):
            # Quoted table keys are equivalent to unquoted keys for our tables.
            header = line.strip()
            array = header.startswith("[[")
            opening, closing = ("[[", "]]") if array else ("[", "]")
            keys, position = _toml_keys(header, len(opening))
            if not header.startswith(closing, position):
                raise ValueError("Unsupported TOML table header; configuration was not modified")
            rest = header[position + len(closing):].lstrip()
            if rest and not rest.startswith("#"):
                raise ValueError("Invalid TOML table header")
            if array and keys[:2] == ("mcp_servers", "jianying"):
                raise ValueError("Jianying configuration must be a TOML table, not an array")
            sections.append((index, keys))
            current = keys
        elif multiline is None and depth == 0 and line.strip() and not line.lstrip().startswith("#"):
            try:
                keys, position = _toml_keys(line)
            except ValueError:
                keys, position = (), 0
            combined = current + keys if line[position:position + 1] == "=" else ()
            if ((combined == ("mcp_servers",)) or
                    (combined[:2] == ("mcp_servers", "jianying") and
                     current not in {("mcp_servers", "jianying"), ("mcp_servers", "jianying", "env")})):
                raise ValueError("Inline or dotted Jianying TOML definitions cannot be safely merged")
        pos = 0
        quote = None
        while pos < len(line):
            if multiline is not None:
                quote_char = multiline[0]
                escaped = (line[pos] == quote_char and quote_char == '"' and
                           (len(line[:pos]) - len(line[:pos].rstrip("\\"))) % 2 == 1)
                if line[pos] == quote_char and not escaped:
                    end_pos = pos
                    while end_pos < len(line) and line[end_pos] == quote_char:
                        end_pos += 1
                    run_len = end_pos - pos
                    if run_len >= 3:
                        if run_len > 5:
                            raise ValueError("Invalid TOML multiline string closing delimiter")
                        multiline = None
                        pos = end_pos
                        continue
                # A backslash escapes only the immediately following quote.
                pos += 1
            elif quote:
                if quote == '"' and line[pos] == "\\":
                    pos += 2
                elif line[pos] == quote:
                    quote = None
                    pos += 1
                else:
                    pos += 1
            elif line[pos] == "#":
                break
            elif line.startswith('"""', pos) or line.startswith("'''", pos):
                multiline = line[pos:pos + 3]
                pos += 3
            elif line[pos] in "\"'":
                quote = line[pos]
                pos += 1
            else:
                if line[pos] in "[{":
                    depth += 1
                elif line[pos] in "]}":
                    depth -= 1
                pos += 1
    if multiline is not None or depth != 0:
        raise ValueError("Unclosed TOML value")
    return sections


def _toml_without_jianying(value: Any, path: tuple[str, ...] = ()) -> Any:
    """Copy parsed TOML, stripping only the top-level Jianying server entry."""
    if isinstance(value, dict):
        result = {key: _toml_without_jianying(item, path + (key,))
                  for key, item in value.items()
                  if not (path == ("mcp_servers",) and key == "jianying")}
        # Adding the first server may introduce an otherwise empty parent table.
        if not path and result.get("mcp_servers") == {}:
            result.pop("mcp_servers")
        return result
    if isinstance(value, list):
        return [_toml_without_jianying(item, path + ("[]",)) for item in value]
    # TOML nan values compare unequal to themselves; preserve their semantics.
    if isinstance(value, float) and math.isnan(value):
        return ("nan", math.copysign(1, value))
    return value


def _merge_toml(text: str, entry: dict[str, Any]) -> str:
    _validate_toml(text)
    sections = _toml_sections(text)
    lines = _toml_lines(text)
    remove: set[int] = set()
    targets = {("mcp_servers", "jianying"), ("mcp_servers", "jianying", "env")}
    for position, (start, keys) in enumerate(sections):
        if keys[:2] == ("mcp_servers", "jianying") and keys not in targets:
            raise ValueError("Unsupported nested Jianying TOML section")
        if keys in targets:
            end = sections[position + 1][0] if position + 1 < len(sections) else len(lines)
            remove.update(range(start, end))
    kept = "".join(line for i, line in enumerate(lines) if i not in remove)
    snippet = '[mcp_servers.jianying]\ncommand = ' + json.dumps(entry["command"], ensure_ascii=False) + '\nargs = []\n\n[mcp_servers.jianying.env]\n'
    snippet += "".join(f'{key} = {json.dumps(value)}\n' for key, value in entry["env"].items())
    merged = kept + ("\n" if kept.endswith("\n") else "\n\n" if kept else "") + snippet
    _validate_toml(merged)
    if sys.version_info >= (3, 11):
        import tomllib
        before_doc = tomllib.loads(text)
        after_doc = tomllib.loads(merged)
        if _toml_without_jianying(before_doc) != _toml_without_jianying(after_doc):
            raise InstallerError("Non-Jianying TOML configuration changed; configuration was not modified")
    return merged


def setup_client_config(client: str, *, apply: bool = False,
                        config_path: pathlib.Path | str | None = None,
                        command: str | None = None) -> dict[str, Any]:
    """Preview by default; on apply, back up and atomically update one client."""
    default_path = _client_path(client)
    path = pathlib.Path(config_path).expanduser() if config_path is not None else default_path
    if path.is_symlink():
        # Keep symlink anchors intact, updating the actual configuration file.
        path = path.resolve()
    exists = path.exists()
    text = ""
    if exists:
        with path.open(encoding="utf-8", newline="") as source:
            text = source.read()
    snippet = build_client_config(client, command=command)
    if client == "codex":
        merged: Any = _merge_toml(text, snippet["mcp_servers"]["jianying"])
        serialized = merged
    else:
        try:
            merged = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid existing JSON; configuration was not modified") from exc
        if not isinstance(merged, dict) or not isinstance(merged.get("mcpServers", {}), dict):
            raise ValueError("Client JSON and mcpServers must be objects")
        merged.setdefault("mcpServers", {})["jianying"] = snippet["mcpServers"]["jianying"]
        serialized = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    result = {"ok": True, "applied": False, "client": client, "config_path": str(path),
              "exists": exists, "snippet": snippet, "merged_preview": merged}
    if not apply:
        return result
    path.parent.mkdir(parents=True, exist_ok=True)
    if exists:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = pathlib.Path(f"{path}.bak.{stamp}")
        counter = 0
        while True:
            try:
                with backup.open("xb") as output:
                    output.write(path.read_bytes())
                shutil.copystat(path, backup)
                break
            except FileExistsError:
                counter += 1
                backup = pathlib.Path(f"{path}.bak.{stamp}.{counter}")
        result["backup_path"] = str(backup)
    with tempfile.TemporaryDirectory(prefix=".jianying-config-", dir=path.parent) as temporary:
        staged = pathlib.Path(temporary) / "config"
        staged.write_text(serialized, encoding="utf-8")
        staged.chmod(path.stat().st_mode & 0o777 if exists else 0o600)
        os.replace(staged, path)
    result["applied"] = True
    return result

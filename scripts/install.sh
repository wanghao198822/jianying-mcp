#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
set -euo pipefail

usage() {
  cat <<'HELP'
Install jianying-mcp without compiling / 免编译安装 jianying-mcp
Usage: bash scripts/install.sh [options]
  --repo <owner/name>         GitHub repository (or JIANYING_MCP_REPO)
  --version <tag|latest>      Release tag; latest falls back to the newest prerelease
  --from-local <path>         Install a local source directory or wheel
  --native-archive <tar.gz>   Install an offline native archive
  --native-sha256 <hex>      Expected SHA-256 for the native archive
  --venv-dir <dir>           Use an explicit isolated virtual environment
  --bin-dir <dir>            Native binary destination
  --no-native                Install only the Python package
  --dry-run                  Print the complete plan without changing files
  --help                     Show this help
HELP
}
fail() { printf 'Error / 错误: %s\n' "$*" >&2; exit 2; }
require_value() { [ "$#" -ge 2 ] && [ -n "$2" ] || fail "Missing value for $1"; }
repo="${JIANYING_MCP_REPO:-}"
version=latest
local_source=
native_archive=
native_sha256=
venv_dir=
bin_dir=
no_native=0
dry_run=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) require_value "$@"; repo=$2; shift 2 ;;
    --version) require_value "$@"; version=$2; shift 2 ;;
    --from-local) require_value "$@"; local_source=$2; shift 2 ;;
    --native-archive) require_value "$@"; native_archive=$2; shift 2 ;;
    --native-sha256) require_value "$@"; native_sha256=$2; shift 2 ;;
    --venv-dir) require_value "$@"; venv_dir=$2; shift 2 ;;
    --bin-dir) require_value "$@"; bin_dir=$2; shift 2 ;;
    --no-native) no_native=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) fail "Unknown option: $1" ;;
  esac
done
command -v python3 >/dev/null 2>&1 || fail 'Python 3.10+ is required / 需要 Python 3.10+'
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || fail 'Python 3.10+ is required'
export PYTHONDONTWRITEBYTECODE=1
export UV_PYTHON_DOWNLOADS=never PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INDEX=1 UV_OFFLINE=1
if [ -z "$repo" ] && command -v git >/dev/null 2>&1; then
  origin=$(git remote get-url origin 2>/dev/null || true)
  if [ -n "$origin" ]; then
    repo=$(python3 - "$origin" <<'PY'
import re
import sys
value = sys.argv[1]
match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?', value)
print(match.group(1) if match else '')
PY
)
  fi
fi
if [ -n "$repo" ]; then
  python3 - "$repo" <<'PY' || fail 'Invalid repository; use --repo <owner>/<repo>'
import re
import sys
value = sys.argv[1]
sys.exit(0 if re.fullmatch(r'[A-Za-z0-9._-]+/[A-Za-z0-9._-]+', value) and '..' not in value and all(part != '.' for part in value.split('/')) else 1)
PY
fi
[[ "$version" =~ ^[A-Za-z0-9._-]+$ ]] && [[ "$version" != *..* ]] || fail 'Invalid release tag'
if [ -z "$repo" ] && { [ -z "$local_source" ] || { [ "$no_native" -eq 0 ] && [ -z "$native_archive" ]; }; }; then
  fail 'Cannot detect GitHub repository; pass --repo <owner>/<repo> or set JIANYING_MCP_REPO'
fi
abspath() { python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).expanduser().resolve())' "$1"; }
if [ -n "$local_source" ]; then
  local_source=$(abspath "$local_source")
  [ -e "$local_source" ] || fail "Local package does not exist: $local_source"
  source_spec=$local_source
  [ -d "$local_source" ] || [[ "$local_source" = *.whl ]] || fail '--from-local requires a source directory or .whl'
else
  source_spec="verified GitHub Release wheel ($version)"
fi
if [ -n "$native_archive" ]; then
  native_archive=$(abspath "$native_archive")
  [ -f "$native_archive" ] || fail "Native archive does not exist: $native_archive"
fi
if [ -n "$native_sha256" ]; then
  [[ "$native_sha256" =~ ^[A-Fa-f0-9]{64}$ ]] || fail 'Native SHA-256 must contain exactly 64 hex digits'
fi
if [ -n "$bin_dir" ]; then bin_dir=$(abspath "$bin_dir"); fi
if [ -n "$venv_dir" ]; then
  venv_dir=$(abspath "$venv_dir")
  method=venv
elif command -v uv >/dev/null 2>&1; then
  method=uv-tool
elif command -v pipx >/dev/null 2>&1; then
  method=pipx
else
  method=venv
  venv_dir="$HOME/.local/share/jianying-mcp/venv"
fi
printf 'Installation plan / 安装计划\n  Python package: %s\n  Method: %s\n  Virtual environment: %s\n  Native binaries: %s\n  Native destination: %s\n  Repository: %s\n  Release: %s\n  Native archive: %s\n  Native SHA-256: %s\n  Final check: jianying-mcp --health\n' \
  "$source_spec" "$method" "${venv_dir:-managed tool environment}" "$((1 - no_native))" "${bin_dir:-user application data directory}" "${repo:-not needed (offline)}" "$version" "${native_archive:-GitHub Release download}" "${native_sha256:-required SHA256SUMS.txt entry}"
printf '  Verification: HTTPS + exact GitHub host/redirect allowlist -> SHA256SUMS.txt -> unique jianying_mcp-*.whl -> SHA-256 -> offline local install\n'
printf '  Install flags: force/reinstall; offline/no-index; source builds require local setuptools>=77 and --no-build-isolation\n'
if [ "$dry_run" -eq 1 ]; then
  printf 'Dry run only / 仅预览，未写入文件\n'
  exit 0
fi
if [ "$no_native" -eq 0 ]; then
  [ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ] || fail 'Native installation requires macOS Apple Silicon (Darwin arm64)'
fi
temporary_source=
cleanup() {
  if [ -n "$temporary_source" ]; then
    python3 -c 'import shutil, sys; shutil.rmtree(sys.argv[1], ignore_errors=True)' "$temporary_source"
  fi
}
trap 'exit_status=$?; cleanup; exit "$exit_status"' EXIT
if [ -n "$local_source" ] && [ -d "$local_source" ]; then
  temporary_source=$(mktemp -d "${TMPDIR:-/tmp}/jianying-install.XXXXXXXX")
  python3 - "$local_source" "$temporary_source/source" <<'PY'
import shutil
import sys

shutil.copytree(
    sys.argv[1], sys.argv[2],
    ignore=shutil.ignore_patterns(
        '.git', '.agents', '.codex', '.aws', '__pycache__', '*.pyc', '*.pyo',
        '*.egg-info', 'build', 'dist', 'bin',
    ),
)
PY
  source_spec="$temporary_source/source"
fi
# Online bytes are fetched here, never delegated to a package manager.
if [ -z "$local_source" ]; then
  temporary_source=$(mktemp -d "${TMPDIR:-/tmp}/jianying-install.XXXXXXXX")
  python3 - "$repo" "$version" "$temporary_source" <<'PYDOWNLOAD'
import hashlib
import json
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

repo, requested, temporary = sys.argv[1:]
root = pathlib.Path(temporary)
hosts = {"github.com", "api.github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
def validate(url):
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in hosts or parts.username is not None
            or parts.password is not None or parts.port not in (None, 443)):
        raise ValueError("Release download requires HTTPS on an allowed GitHub host")
class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)
opener = urllib.request.build_opener(Redirect())
def download(url, limit):
    validate(url)
    request = urllib.request.Request(url, headers={"User-Agent": "jianying-mcp-installer"})
    with opener.open(request, timeout=60) as response:
        validate(response.geturl())
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Release download exceeds size limit")
        return data
def metadata(endpoint):
    return json.loads(download("https://api.github.com/repos/" + repo + "/releases/" + endpoint, 4 * 1024 * 1024))
if requested == "latest":
    try:
        release = metadata("latest")
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        releases = metadata("?per_page=100")
        if not isinstance(releases, list):
            raise ValueError("Invalid GitHub releases list")
        candidates = [item for item in releases if isinstance(item, dict) and not item.get("draft")]
        release = max(candidates, key=lambda item: str(item.get("published_at") or ""), default=None)
else:
    release = metadata("tags/" + urllib.parse.quote(requested, safe=""))
if not isinstance(release, dict) or release.get("draft"):
    raise ValueError("No available GitHub Release; specify --version <tag>")
tag = release.get("tag_name", "")
if not re.fullmatch(r"[A-Za-z0-9._-]+", tag) or ".." in tag or (requested != "latest" and tag != requested):
    raise ValueError("Invalid or mismatched release tag")
base = "https://github.com/" + repo + "/releases/download/" + tag + "/"
sums_data = download(base + "SHA256SUMS.txt", 1024 * 1024)
sums = {}
for line in sums_data.decode("utf-8").splitlines():
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    match = re.fullmatch(r"([0-9A-Fa-f]{64}) [ *](.+)", line)
    if not match:
        raise ValueError("Invalid SHA256SUMS.txt record")
    name = match.group(2).removeprefix("./")
    if pathlib.PurePosixPath(name).name != name or name in {".", ".."} or any(c in name for c in "\\:\x00"):
        raise ValueError("Unsafe release filename")
    if name in sums:
        raise ValueError("Duplicate checksum record")
    sums[name] = match.group(1).lower()
wheels = [name for name in sums if re.fullmatch(r"jianying_mcp-[A-Za-z0-9_.+-]+\.whl", name)]
if len(wheels) != 1:
    raise ValueError("Release checksums must contain exactly one jianying_mcp wheel")
name = wheels[0]
data = download(base + name, 128 * 1024 * 1024)
if hashlib.sha256(data).hexdigest() != sums[name]:
    raise ValueError("Release wheel SHA-256 mismatch")
(root / name).write_bytes(data)
(root / "wheel-path").write_text(str(root / name), encoding="utf-8")
(root / "release-tag").write_text(tag, encoding="utf-8")
PYDOWNLOAD
  source_spec=$(cat "$temporary_source/wheel-path")
  version=$(cat "$temporary_source/release-tag")
fi
build_args=()
pip_args="--no-deps --no-index"
build_python=python3
if [ "$method" = venv ]; then
  if [ -x "$venv_dir/bin/python" ] && "$venv_dir/bin/python" -c 'import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)'; then
    : # Reuse the existing virtual environment without prompting or clearing it.
  elif [ -e "$venv_dir" ] || [ -L "$venv_dir" ]; then
    fail "Existing path is not a valid virtual environment; choose another --venv-dir: $venv_dir"
  elif command -v uv >/dev/null 2>&1; then
    uv venv --python python3 "$venv_dir"
  else
    python3 -m venv "$venv_dir"
  fi
  build_python="$venv_dir/bin/python"
fi
saved_pythonpath="${PYTHONPATH:-}"
if [ -n "$local_source" ] && [ -d "$local_source" ]; then
  # Only expose an already available local build backend. No build dependency downloads.
  backend_path=$("$build_python" -B - <<'PYBACKEND'
import importlib.metadata
import pathlib
import re
import sys
try:
    version = importlib.metadata.version("setuptools")
    if not re.match(r"^[0-9]+", version) or int(version.split(".")[0]) < 77:
        raise ValueError("setuptools>=77 is required")
    import setuptools.build_meta
    print(pathlib.Path(setuptools.__file__).resolve().parent.parent)
except (ImportError, ValueError, importlib.metadata.PackageNotFoundError) as error:
    print("Offline source build needs local setuptools>=77: use an existing --venv-dir containing the build backend, or install a local setuptools wheel into that environment first. " + str(error), file=sys.stderr)
    sys.exit(2)
PYBACKEND
) || fail 'Missing offline build dependency; no network download was attempted'
  export PYTHONPATH="$backend_path${saved_pythonpath:+:$saved_pythonpath}"
  build_args=(--no-build-isolation)
  pip_args="$pip_args --no-build-isolation"
fi
case "$method" in
  uv-tool)
    uv tool install --offline --force --reinstall ${build_args[@]+"${build_args[@]}"} "$source_spec"
    tool_bin=$(uv tool dir --bin)
    executable="$tool_bin/jianying-mcp"
    ;;
  pipx)
    pipx install --force --pip-args="$pip_args" "$source_spec"
    executable="${PIPX_BIN_DIR:-$HOME/.local/bin}/jianying-mcp"
    ;;
  venv)
    if command -v uv >/dev/null 2>&1; then
      uv pip install --python "$venv_dir/bin/python" --offline --no-deps --reinstall ${build_args[@]+"${build_args[@]}"} "$source_spec"
    else
      "$venv_dir/bin/python" -m pip install --no-deps --no-index --force-reinstall ${build_args[@]+"${build_args[@]}"} "$source_spec"
    fi
    executable="$venv_dir/bin/jianying-mcp"
    if [ "$venv_dir" = "$HOME/.local/share/jianying-mcp/venv" ]; then
      mkdir -p "$HOME/.local/bin"
      link="$HOME/.local/bin/jianying-mcp"
      if [ -e "$link" ] && [ ! -L "$link" ]; then fail "Refusing to replace existing regular file: $link"; fi
      ln -sfn "$executable" "$link"
    fi
    ;;
esac
export PYTHONPATH="$saved_pythonpath"
[ -x "$executable" ] || fail "Installed command was not found: $executable"
if [ "$no_native" -eq 0 ]; then
  native_args=(--install-native --release-tag "$version")
  if [ -n "$repo" ]; then native_args+=(--repo "$repo"); fi
  if [ -n "$bin_dir" ]; then native_args+=(--bin-dir "$bin_dir"); fi
  if [ -n "$native_archive" ]; then native_args+=(--archive "$native_archive"); fi
  if [ -n "$native_sha256" ]; then native_args+=(--sha256 "$native_sha256"); fi
  if ! "$executable" "${native_args[@]}"; then
    printf 'Native installation failed / 原生安装失败。Build fallback / 源码回退: python3 native/build_native.py\n' >&2
    exit 3
  fi
fi
if [ -n "$bin_dir" ]; then
  JIANYING_MCP_BIN_DIR="$bin_dir" "$executable" --health
else
  "$executable" --health
fi
printf '\nInstalled / 安装完成\nGrant Accessibility permission to your MCP host / 请为 MCP 宿主授予辅助功能权限。\nPreview client configuration / 预览客户端配置:\n  %s --setup-client <claude|cursor|antigravity|codex>\nAdd --apply to back up and save / 加 --apply 备份并写入。\n' "$executable"
if [ -n "$bin_dir" ]; then
  printf 'Custom native directory / 自定义原生目录: set JIANYING_MCP_BIN_DIR=%s in the MCP host environment.\n' "$bin_dir"
fi

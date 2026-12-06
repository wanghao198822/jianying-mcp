# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Runtime configuration auto-detection and offline health diagnostics for jianying-mcp."""

from __future__ import annotations

import dataclasses
import importlib.resources
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
from typing import Any


DEFAULT_APP_PATH = pathlib.Path("/Applications/VideoFusion-macOS.app")
DEFAULT_BUNDLE_ID = "com.lemon.lvpro"
DEFAULT_PROCESS_NAME = "VideoFusion-macOS"
DEFAULT_APP_NAME_ZH = "剪映专业版"
EXPECTED_NATIVE_PATCHES = (
    "agent-desktop-v1.3.1-lease-hook.patch",
    "agent-desktop-v1.3.1-stdio-bridge.patch",
    "agent-desktop-v1.3.1-guarded-cli.patch",
    "agent-desktop-v1.3.1-guarded-observe.patch",
    "agent-desktop-v1.3.1-guarded-press.patch",
    "agent-desktop-v1.3.1-guarded-page-scroll.patch",
    "agent-desktop-v1.3.1-guarded-discovery.patch",
    "agent-desktop-v1.3.1-guarded-profile.patch",
)


def resolve_package_root() -> pathlib.Path:
    """Resolve the repository root (source checkout) or installed package directory."""
    env_home = os.environ.get("JIANYING_MCP_HOME")
    if env_home:
        p = pathlib.Path(env_home).expanduser().resolve()
        if p.is_dir():
            return p
    here = pathlib.Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "jianying_mcp").is_dir():
            return parent
    return here.parent


def resolve_data_dir(package_root: pathlib.Path | None = None) -> pathlib.Path:
    """Locate packaged data files via source tree, JIANYING_MCP_HOME, or importlib.resources."""
    root = package_root or resolve_package_root()
    candidates: list[pathlib.Path] = [
        root / "src" / "jianying_mcp" / "data",
        root / "data",
        pathlib.Path(__file__).resolve().parent / "data",
    ]
    for cand in candidates:
        if (cand / "ax_selectors_11_8.json").is_file():
            return cand
    try:
        res = importlib.resources.files("jianying_mcp").joinpath("data")
        res_path = pathlib.Path(str(res))
        if res_path.is_dir():
            return res_path
    except Exception:
        pass
    return pathlib.Path(__file__).resolve().parent / "data"


def find_media_binary(name: str, env_key: str) -> str | None:
    """Locate ffmpeg/ffprobe via env override, Homebrew keg-only path, or PATH."""
    override = os.environ.get(env_key)
    if override:
        p = pathlib.Path(override).expanduser()
        if p.is_file():
            return str(p)
    candidates = [
        pathlib.Path("/opt/homebrew/opt/ffmpeg-full/bin") / name,
        pathlib.Path("/opt/homebrew/bin") / name,
        pathlib.Path("/usr/local/bin") / name,
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return shutil.which(name)


def resolve_user_bin_dir() -> pathlib.Path:
    """Return the per-user native backend directory without creating it."""
    override = os.environ.get("JIANYING_MCP_BIN_DIR")
    if override:
        return pathlib.Path(override).expanduser().resolve()
    base = (pathlib.Path.home() / "Library" / "Application Support" if sys.platform == "darwin"
            else pathlib.Path.home() / ".local" / "share")
    return (base / "jianying-mcp" / "bin" / "macos-arm64").resolve()


def find_agent_desktop(root: pathlib.Path) -> tuple[str | None, str | None]:
    """Locate bundled or overridden guarded agent-desktop binary and its macOS helper."""
    override = os.environ.get("JIANYING_MCP_AGENT_DESKTOP")
    candidates = [pathlib.Path(override).expanduser().resolve()] if override else []
    candidates.extend([root / "bin" / "macos-arm64" / "agent-desktop",
                       resolve_user_bin_dir() / "agent-desktop"])
    for ad_path in candidates:
        if ad_path.is_file():
            helper_path = ad_path.parent / "agent-desktop-macos-helper"
            return str(ad_path), (str(helper_path) if helper_path.is_file() else None)
    found = shutil.which("agent-desktop")
    if found:
        p = pathlib.Path(found).resolve()
        helper = p.parent / "agent-desktop-macos-helper"
        return str(p), (str(helper) if helper.is_file() else None)
    return None, None


def _parse_bool_env(key: str, default: bool = False) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_float_env(keys: tuple[str, ...], default: float) -> float:
    for k in keys:
        raw = os.environ.get(k)
        if raw is not None and raw.strip():
            return float(raw.strip())
    return default


@dataclasses.dataclass
class RuntimeConfig:
    package_root: pathlib.Path
    data_dir: pathlib.Path
    app_path: pathlib.Path
    bundle_id: str
    process_name: str
    app_name_zh: str
    user_data_dir: pathlib.Path
    drafts_dir: pathlib.Path
    config_dir: pathlib.Path
    shortcut_dir: pathlib.Path
    agent_desktop: str | None
    agent_desktop_helper: str | None
    ffmpeg: str | None
    ffprobe: str | None
    idle_seconds: float
    allow_paid: bool
    candidate_export_dirs: list[pathlib.Path]


def get_config() -> RuntimeConfig:
    """Build current RuntimeConfig from environment and standard macOS locations."""
    root = resolve_package_root()
    app_path = pathlib.Path(os.environ.get("JIANYING_MCP_APP", str(DEFAULT_APP_PATH))).expanduser()
    user_data_default = pathlib.Path.home() / "Movies" / "JianyingPro" / "User Data"
    user_data_dir = pathlib.Path(
        os.environ.get("JIANYING_MCP_USER_DATA", str(user_data_default))
    ).expanduser()
    config_dir = user_data_dir / "Config"
    ad_bin, helper_bin = find_agent_desktop(root)

    extra_export_env = os.environ.get("JIANYING_MCP_EXPORT_DIRS", "")
    export_dirs = [
        pathlib.Path(p).expanduser()
        for p in extra_export_env.split(os.pathsep)
        if p.strip()
    ]
    for d in (
        pathlib.Path.home() / "Movies",
        pathlib.Path.home() / "Downloads",
        pathlib.Path.home() / "Desktop",
    ):
        if d not in export_dirs:
            export_dirs.append(d)

    return RuntimeConfig(
        package_root=root,
        data_dir=resolve_data_dir(root),
        app_path=app_path,
        bundle_id=DEFAULT_BUNDLE_ID,
        process_name=DEFAULT_PROCESS_NAME,
        app_name_zh=DEFAULT_APP_NAME_ZH,
        user_data_dir=user_data_dir,
        drafts_dir=user_data_dir / "Projects" / "com.lveditor.draft",
        config_dir=config_dir,
        shortcut_dir=config_dir / "Shortcut",
        agent_desktop=ad_bin,
        agent_desktop_helper=helper_bin,
        ffmpeg=find_media_binary("ffmpeg", "JIANYING_MCP_FFMPEG"),
        ffprobe=find_media_binary("ffprobe", "JIANYING_MCP_FFPROBE"),
        idle_seconds=_parse_float_env(("JIANYING_MCP_IDLE_SEC", "JY_IDLE_QUIET_SEC"), 10.0),
        allow_paid=_parse_bool_env("JIANYING_MCP_ALLOW_PAID", default=False),
        candidate_export_dirs=export_dirs,
    )


def load_ax_selectors(cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Load desensitized Jianying 11.8+ AX selectors dictionary."""
    c = cfg or get_config()
    path = c.data_dir / "ax_selectors_11_8.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _read_app_plist(app_path: pathlib.Path) -> dict[str, Any]:
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return {}
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        return {
            "bundle_id": info.get("CFBundleIdentifier"),
            "short_version": info.get("CFBundleShortVersionString"),
            "bundle_version": info.get("CFBundleVersion"),
        }
    except Exception:
        return {}


def _list_running_jianying_procs() -> list[str]:
    try:
        proc = subprocess.run(["pgrep", "-fl", "VideoFusion"], capture_output=True, text=True, timeout=5)
        if proc.returncode not in (0, 1):
            return []
        return [
            ln.strip()
            for ln in proc.stdout.splitlines()
            if ln.strip() and "TrayHelper" not in ln
        ]
    except Exception:
        return []


def health_check(cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Perform safe offline diagnostics without touching live GUI windows."""
    c = cfg or get_config()
    app_installed = c.app_path.is_dir()
    plist_info = _read_app_plist(c.app_path) if app_installed else {}
    ad_ok = bool(c.agent_desktop and os.access(c.agent_desktop, os.X_OK))
    helper_ok = bool(c.agent_desktop_helper and os.access(c.agent_desktop_helper, os.X_OK))
    ffmpeg_ok = bool(c.ffmpeg and os.access(c.ffmpeg, os.X_OK))
    ffprobe_ok = bool(c.ffprobe and os.access(c.ffprobe, os.X_OK))

    data_files = {
        "keymap_custom1": (c.data_dir / "keymap_custom1.json").is_file(),
        "ax_selectors_11_8": (c.data_dir / "ax_selectors_11_8.json").is_file(),
        "semantic_catalog": (c.data_dir / "semantic_catalog.jsonl").is_file(),
    }
    source_checkout = (c.package_root / "pyproject.toml").is_file()
    native_dir = c.package_root / "native"
    native_dir_present = native_dir.is_dir()
    build_script_ok = (native_dir / "build_native.py").is_file() if native_dir_present else False
    missing_patches = (
        [name for name in EXPECTED_NATIVE_PATCHES if not (native_dir / name).is_file()]
        if native_dir_present
        else (list(EXPECTED_NATIVE_PATCHES) if source_checkout else [])
    )
    native_patches_ok = (build_script_ok and not missing_patches) if source_checkout else True

    draft_count = 0
    if c.drafts_dir.is_dir():
        draft_count = sum(
            1 for d in c.drafts_dir.iterdir() if d.is_dir() and not d.name.startswith(".")
        )

    running_procs = _list_running_jianying_procs()

    warnings: list[str] = []
    if not app_installed:
        warnings.append(f"Jianying Pro not found at {c.app_path}")
    if not ad_ok:
        warnings.append(
            "Guarded agent-desktop binary not built/found; install via "
            "'jianying-mcp --install-native' or build locally via "
            "'python3 native/build_native.py' or set JIANYING_MCP_AGENT_DESKTOP / PATH"
        )
    if not helper_ok:
        warnings.append(
            "agent-desktop-macos-helper binary not found alongside agent-desktop; "
            "install via 'jianying-mcp --install-native' or build locally via 'python3 native/build_native.py'"
        )
    if not ffmpeg_ok or not ffprobe_ok:
        warnings.append("ffmpeg or ffprobe not found; FCPXML auto-probing requires ffprobe")
    if not all(data_files.values()):
        warnings.append("One or more bundled data files missing")
    if source_checkout and not native_patches_ok:
        warnings.append(f"Native source build script or patches missing under {native_dir}")

    return {
        "ok": all(data_files.values()) and native_patches_ok,
        "ready_for_live_automation": app_installed and ad_ok and helper_ok and ffprobe_ok,
        "app": {
            "installed": app_installed,
            "path": str(c.app_path),
            "expected_bundle_id": c.bundle_id,
            **plist_info,
            "main_process_running": bool(running_procs),
            "running_process_count": len(running_procs),
        },
        "binaries": {
            "agent_desktop": c.agent_desktop,
            "agent_desktop_executable": ad_ok,
            "agent_desktop_helper": c.agent_desktop_helper,
            "agent_desktop_helper_executable": helper_ok,
            "ffmpeg": c.ffmpeg,
            "ffmpeg_executable": ffmpeg_ok,
            "ffprobe": c.ffprobe,
            "ffprobe_executable": ffprobe_ok,
        },
        "paths": {
            "package_root": str(c.package_root),
            "user_bin_dir": str(resolve_user_bin_dir()),
            "user_data_exists": c.user_data_dir.is_dir(),
            "drafts_dir_exists": c.drafts_dir.is_dir(),
            "draft_count": draft_count,
            "shortcut_dir_exists": c.shortcut_dir.is_dir(),
        },
        "safety": {
            "zero_image_capture": True,
            "idle_yield_seconds": c.idle_seconds,
            "allow_paid": c.allow_paid,
        },
        "data_files": data_files,
        "native_patches": {
            "source_checkout_present": source_checkout,
            "build_script": build_script_ok,
            "all_patches_present": (build_script_ok and not missing_patches) if native_dir_present else False,
            "expected_patch_count": len(EXPECTED_NATIVE_PATCHES),
            "missing_patches": missing_patches,
        },
        "warnings": warnings,
    }

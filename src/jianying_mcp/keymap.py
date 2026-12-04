# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Safe validation, status inspection, installation, and rollback for Jianying Custom1 keymap."""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import time
from typing import Any

from .config import RuntimeConfig, get_config

ALLOWED_OVERLAPS = {
    frozenset(("activeSpeedControl", "refreshCloudDraft")),
    frozenset(("roughCutHead", "selectRangeStart")),
    frozenset(("roughCutTail", "selectRangeEnd")),
}


def load_bundled_keymap(cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Load bundled Custom1 AI keymap profile from packaged src/jianying_mcp/data/keymap_custom1.json."""
    c = cfg or get_config()
    path = c.data_dir / "keymap_custom1.json"
    return json.loads(path.read_text(encoding="utf-8"))


def validate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Validate Custom1 shortcut sequence for non-conflicting bindings."""
    seq = profile.get("sequence", {})
    key_owners: dict[str, list[str]] = {}
    for cmd_id, keys in seq.items():
        if not isinstance(keys, list):
            raise ValueError(f"Invalid key list for {cmd_id}: {keys}")
        for k in keys:
            if k:
                key_owners.setdefault(k, []).append(cmd_id)

    collisions: dict[str, list[str]] = {}
    for k, owners in key_owners.items():
        if len(owners) > 1 and frozenset(owners) not in ALLOWED_OVERLAPS:
            collisions[k] = owners
    return {
        "total_commands": len(seq),
        "bound_commands": sum(1 for v in seq.values() if v and v != [""]),
        "collisions": collisions,
    }


def check_jianying_closed() -> list[str]:
    """Return running Jianying main editor processes (excluding optional TrayHelper)."""
    try:
        res = subprocess.run(["pgrep", "-fl", "VideoFusion"], capture_output=True, text=True, timeout=5)
    except Exception:
        return []
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    return [ln for ln in lines if "TrayHelper" not in ln]


def _read_keymap_index(keymap_settings_path: pathlib.Path) -> str | None:
    if not keymap_settings_path.is_file():
        return None
    for ln in keymap_settings_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if ln.startswith("currentKeymapIndex="):
            return ln.split("=", 1)[1].strip()
    return None


def get_keymap_status(cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Inspect bundled Custom1 profile and live Jianying Shortcut configuration without mutating files."""
    c = cfg or get_config()
    profile = load_bundled_keymap(c)
    summary = validate_profile(profile)
    main_procs = check_jianying_closed()

    custom1_path = c.shortcut_dir / "Custom1.json"
    combined_path = c.shortcut_dir / "combined.json"
    settings_path = c.config_dir / "keymapSettings"
    current_index = _read_keymap_index(settings_path)

    live_matches_bundled = False
    if custom1_path.is_file():
        try:
            live_custom1 = json.loads(custom1_path.read_text(encoding="utf-8"))
            live_matches_bundled = live_custom1.get("sequence") == profile.get("sequence")
        except Exception:
            live_matches_bundled = False

    backup_root = c.config_dir / "ShortcutBackups"
    backups = (
        sorted(p.name for p in backup_root.iterdir() if p.is_dir())
        if backup_root.is_dir()
        else []
    )

    return {
        "profile_name": profile.get("name", "Custom1"),
        "profile_meta": profile.get("profile_meta", {}),
        "validation": summary,
        "jianying_main_running": bool(main_procs),
        "live_paths": {
            "shortcut_dir_exists": c.shortcut_dir.is_dir(),
            "custom1_exists": custom1_path.is_file(),
            "combined_exists": combined_path.is_file(),
            "keymap_settings_exists": settings_path.is_file(),
        },
        "live_current_keymap_index": current_index,
        "custom1_active": current_index == "2",
        "live_matches_bundled": live_matches_bundled,
        "available_backups": backups,
        "backup_root": str(backup_root),
    }


def install_keymap(
    activate: bool = True,
    backup_dir: str | None = None,
    cfg: RuntimeConfig | None = None,
) -> dict[str, Any]:
    """Back up live Jianying shortcut files and install/activate bundled Custom1 profile."""
    c = cfg or get_config()
    main_procs = check_jianying_closed()
    if main_procs:
        raise RuntimeError(
            f"Refusing to modify live Jianying shortcut config while main app is running: {main_procs}"
        )

    profile = load_bundled_keymap(c)
    summary = validate_profile(profile)
    if summary["collisions"]:
        raise RuntimeError(f"Refusing to install keymap profile with collisions: {summary['collisions']}")

    c.shortcut_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = (
        pathlib.Path(backup_dir).expanduser().resolve()
        if backup_dir
        else (c.config_dir / "ShortcutBackups" / f"backup-{ts}")
    )
    bdir.mkdir(parents=True, exist_ok=True)

    backed_up: list[str] = []
    for src in (
        c.shortcut_dir / "Custom1.json",
        c.shortcut_dir / "combined.json",
        c.config_dir / "keymapSettings",
    ):
        if src.is_file():
            shutil.copy2(src, bdir / src.name)
            backed_up.append(src.name)

    payload = {"name": "Custom1", "sequence": profile["sequence"]}
    (c.shortcut_dir / "Custom1.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=4) + "\n",
        encoding="utf-8",
    )

    comb_path = c.shortcut_dir / "combined.json"
    if comb_path.is_file():
        comb = json.loads(comb_path.read_text(encoding="utf-8"))
    else:
        comb = {}
    comb["Custom1"] = payload
    comb_path.write_text(json.dumps(comb, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")

    settings_path = c.config_dir / "keymapSettings"
    activated = False
    if activate and settings_path.is_file():
        km = settings_path.read_text(encoding="utf-8")
        lines = km.splitlines()
        replaced = False
        new_lines: list[str] = []
        for ln in lines:
            if ln.startswith("currentKeymapIndex="):
                new_lines.append("currentKeymapIndex=2")
                replaced = True
            else:
                new_lines.append(ln)
        if not replaced:
            new_lines.append("currentKeymapIndex=2")
        settings_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        activated = True

    return {
        "ok": True,
        "backup_dir": str(bdir),
        "backed_up_files": backed_up,
        "activated": activated,
        **summary,
    }


def rollback_keymap(backup_dir: str, cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Restore Jianying Shortcut/ and keymapSettings from a prior backup directory."""
    c = cfg or get_config()
    main_procs = check_jianying_closed()
    if main_procs:
        raise RuntimeError(
            f"Refusing to roll back live Jianying shortcut config while main app is running: {main_procs}"
        )

    bdir = pathlib.Path(backup_dir).expanduser().resolve()
    if not bdir.is_dir():
        raise FileNotFoundError(f"Backup directory not found: {bdir}")

    c.shortcut_dir.mkdir(parents=True, exist_ok=True)
    restored: list[str] = []
    for fn in ("Custom1.json", "combined.json"):
        src = bdir / fn
        if src.is_file():
            shutil.copy2(src, c.shortcut_dir / fn)
            restored.append(fn)
    km_src = bdir / "keymapSettings"
    if km_src.is_file():
        c.config_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(km_src, c.config_dir / "keymapSettings")
        restored.append("keymapSettings")

    if not restored:
        raise RuntimeError(f"No keymap backup files found in {bdir}")

    return {
        "ok": True,
        "rolled_back_from": str(bdir),
        "restored_files": restored,
    }


def read_shortcuts_resource(cfg: RuntimeConfig | None = None) -> str:
    """Return formatted JSON payload for MCP jianying://keymap/shortcuts resource."""
    profile = load_bundled_keymap(cfg)
    return json.dumps(profile, ensure_ascii=False, indent=2)

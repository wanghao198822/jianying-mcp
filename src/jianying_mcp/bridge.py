# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Zero-image-capture macOS Accessibility (AX) bridge for Jianying Pro 11.8+."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from collections.abc import Iterator

import ctypes
import errno
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import time
import urllib.parse
from typing import Any, Callable

from .compiler import GLOBAL_COMMANDS, compile_keymap, compile_plan, export_legacy_cmd_keys, resolve_shortcut
from .catalog import find_card_by_name
from .config import RuntimeConfig, get_config, load_ax_selectors
from .idle_guard import GUARD, IdleYieldGuard, UserTouchYield, _ensure_cg, clipboard_guard, run_with_idle_resume

CMD_KEYS = export_legacy_cmd_keys()

CANVAS_RATIO_DESC_MAP: dict[str, str] = {
    "original": "rateOriginItem",
    "原始": "rateOriginItem",
    "custom": "rateCustomItem",
    "自定义": "rateCustomItem",
    "16:9": "rate169",
    "4:3": "rate43",
    "2.35:1": "rate235",
    "2:1": "rate21",
    "1.85:1": "rate185",
    "9:16": "rate916",
    "3:4": "rate34",
    "1.125:1": "rate1125",
    "1.125": "rate1125",
    "1:1": "ratesqure",
    "1:2": "rate12",
}

COLOR_ADJUST_SLIDER_INDEX: dict[str, int] = {
    "temp": 0,
    "temperature": 0,
    "色温": 0,
    "tint": 1,
    "色调": 1,
    "saturation": 2,
    "饱和度": 2,
    "vibrance": 3,
    "自然饱和度": 3,
    "brightness": 4,
    "亮度": 4,
    "contrast": 5,
    "对比度": 5,
    "highlight": 6,
    "高光": 6,
    "shadow": 7,
    "阴影": 7,
    "light_sense": 8,
    "光感": 8,
    "whites": 9,
    "白色": 9,
    "blacks": 10,
    "黑色": 10,
    "sharpen": 11,
    "锐化": 11,
    "clarity": 12,
    "清晰度": 12,
    "particles": 13,
    "颗粒": 13,
    "vignette": 14,
    "暗角": 14,
    "fade": 15,
    "褪色": 15,
}

_MAC_KEY_CODES: dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "g": 5, "z": 6, "c": 8, "v": 9, "b": 11,
    "q": 12, "w": 13, "n": 45, "p": 35, ",": 43, ".": 47,
    "return": 36, "enter": 36, "escape": 53, "esc": 53, "backspace": 51,
    "delete": 51, "home": 115, "end": 119, "left": 123, "right": 124,
    "down": 125, "up": 126,
}

EXPORT_SHARPNESS_OFFSETS: dict[str, int] = {
    "480p": 48,
    "720p": 93,
    "1080p": 138,
    "2k": 183,
    "4k": 228,
    "8k": 273,
    "原始": 318,
}
EXPORT_FPS_OFFSETS: dict[str, int] = {
    "24": 41,
    "25": 73,
    "29.97": 105,
    "30": 137,
    "50": 169,
    "59.94": 201,
    "60": 233,
    "120": 265,
}
EXPORT_FORMAT_OFFSETS: dict[str, int] = {
    "mov": 38,
    "mp4": 72,
    "mxf": 104,
}
EXPORT_AUDIO_FORMAT_OFFSETS: dict[str, int] = {
    "mp3": 41,
    "wav": 73,
    "aac": 105,
    "flac": 137,
}
EXPORT_BITRATE_OFFSETS: dict[str, int] = {
    "更低": 41,
    "推荐": 73,
    "更高": 105,
}


def walk_nodes(node: dict[str, Any]):
    yield {k: v for k, v in node.items() if k != "children"}
    for ch in node.get("children", []):
        yield from walk_nodes(ch)


def center_of(b: dict[str, Any]) -> tuple[int, int]:
    return int(round(b["x"] + b["width"] / 2.0)), int(round(b["y"] + b["height"] / 2.0))


def _read_ax_bool_state(node: dict[str, Any]) -> bool | None:
    """Read boolean toggle/checkbox state from an AX node dict, returning None if unreadable."""
    for key in ("checked", "selected", "value"):
        if key not in node:
            continue
        val = node[key]
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)) and val in (0, 1):
            return bool(val)
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("1", "true", "yes", "on", "checked", "selected"):
                return True
            if low in ("0", "false", "no", "off", "unchecked", "unselected"):
                return False
    states = node.get("states")
    if isinstance(states, (list, tuple, set)):
        lowered = {str(s).strip().lower() for s in states}
        if lowered & {"checked", "selected"}:
            return True
        if lowered & {"unchecked", "unselected"}:
            return False
    return None


def tc_to_frames(tc: str, fps: int = 30) -> int:
    parts = [int(x) for x in tc.strip().split(":")]
    if len(parts) != 4:
        raise ValueError(f"Expected HH:MM:SS:FF timecode, got: {tc}")
    h, m, s, f = parts
    return ((h * 3600 + m * 60 + s) * fps) + f


def _parse_valid_tc(raw_tc: Any, fps: int) -> str | None:
    if not isinstance(raw_tc, str) or not re.fullmatch(r"\d{2,}:\d{2}:\d{2}:\d{2}", raw_tc):
        return None
    try:
        _, minute, second, frame = (int(part) for part in raw_tc.split(":"))
        if not (0 <= minute < 60 and 0 <= second < 60 and 0 <= frame < fps):
            return None
        tc_to_frames(raw_tc, fps)
    except (ValueError, TypeError, OverflowError):
        return None
    return raw_tc


def frames_to_tc(frames: int, fps: int = 30) -> str:
    frames = max(0, frames)
    ff = frames % fps
    total_s = frames // fps
    ss = total_s % 60
    mm = (total_s // 60) % 60
    hh = total_s // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def parse_progress(nodes: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    cur_p = None
    tot_p = None
    for n in nodes:
        nm = n.get("name") or ""
        desc = n.get("description") or ""
        if nm == "currentProgress" and "|" in desc:
            cur_p = desc.split("|", 1)[1]
        elif nm == "totalProgress" and "|" in desc:
            tot_p = desc.split("|", 1)[1]
    return cur_p, tot_p


def compute_layout_anchors(
    bounds: dict[str, Any],
    nodes: list[dict[str, Any]],
    pane: str = "auto",
) -> dict[str, Any]:
    """Compute dynamic bounds-relative layout anchors and adapt to single-pane vs dual-pane timelines."""
    wx = float(bounds.get("x", 0.0))
    wy = float(bounds.get("y", 0.0))
    ww = max(800.0, float(bounds.get("width", 1440.0)))
    wh = max(500.0, float(bounds.get("height", 900.0)))

    roots = [
        n.get("bounds")
        for n in nodes
        if n.get("name") == "MainTimeLineRoot"
        and (n.get("bounds") or {}).get("width", 0) > 50
        and (n.get("bounds") or {}).get("height", 0) > 20
    ]
    roots.sort(key=lambda r: r["x"])

    if len(roots) >= 2:
        timeline_mode = "dual_pane"
        active_root = roots[0] if pane == "left" else roots[-1]
        active_pane = "left" if pane == "left" else "right"
    elif len(roots) == 1:
        timeline_mode = "single_pane"
        active_root = roots[0]
        active_pane = "single"
    else:
        timeline_mode = "unknown"
        active_root = None
        active_pane = "unknown"

    if active_root is not None:
        pane_min_x = float(active_root["x"]) - 15.0
        pane_max_x = float(active_root["x"]) + float(active_root["width"]) + 15.0
        min_root_y = min(float(r["y"]) for r in roots)
    else:
        pane_min_x = wx + 80.0
        pane_max_x = wx + ww - 10.0
        min_root_y = wy + wh * 0.60

    tree_nodes = [
        n
        for n in nodes
        if (n.get("name") or "").startswith(("VETreeMainCellItem:", "VETreeSubCellItem:"))
        and (n.get("bounds") or {}).get("width", 0) > 0
    ]
    if tree_nodes:
        panel_min_x = max(
            float(n["bounds"]["x"]) + float(n["bounds"]["width"]) for n in tree_nodes
        ) + 4.0
    else:
        panel_min_x = wx + max(95.0, ww * 0.048)

    panel_max_x = wx + ww * 0.42
    panel_min_y = wy + 60.0
    panel_max_y = min(wy + wh * 0.56, min_root_y - 42.0)

    inspector_min_x = wx + max(ww * 0.68, ww - 560.0)
    inspector_max_y = min(wy + wh * 0.58, min_root_y - 10.0)
    inspector_spinbox_min_x = wx + max(ww * 0.86, ww - 190.0)
    inspector_keyframe_min_x = wx + max(ww * 0.94, ww - 80.0)

    return {
        "window_bounds": {"x": wx, "y": wy, "width": ww, "height": wh},
        "timeline_mode": timeline_mode,
        "timeline_roots": roots,
        "timeline_top_y": min_root_y,
        "active_root": active_root,
        "active_pane": active_pane,
        "pane_min_x": pane_min_x,
        "pane_max_x": pane_max_x,
        "panel_min_x": panel_min_x,
        "panel_max_x": panel_max_x,
        "panel_min_y": panel_min_y,
        "panel_max_y": panel_max_y,
        "search_y_min": wy + 65.0,
        "search_y_max": wy + 155.0,
        "inspector_min_x": inspector_min_x,
        "inspector_max_y": inspector_max_y,
        "inspector_spinbox_min_x": inspector_spinbox_min_x,
        "inspector_keyframe_min_x": inspector_keyframe_min_x,
        "inspector_tab_y_min": wy + 20.0,
        "inspector_tab_y_max": wy + 115.0,
    }


def _spinbox_text_xy(bounds: dict[str, Any], right_buttons_px: float = 18.0) -> tuple[float, float]:
    w = max(12.0, float(bounds["width"]) - right_buttons_px)
    return float(bounds["x"]) + w / 2.0, float(bounds["y"]) + float(bounds["height"]) / 2.0


class JianyingBridge:
    """Zero-image-capture AX automation bridge for Jianying Pro."""

    def __init__(self, cfg: RuntimeConfig | None = None, guard: IdleYieldGuard | None = None) -> None:
        self.cfg = cfg or get_config()
        self.guard = guard or GUARD
        self.guard.quiet_seconds = self.cfg.idle_seconds
        self.selectors = load_ax_selectors(self.cfg)
        self.tab_expected_tree: dict[str, str] = self.selectors["top_tabs"]["expected_tree_main"]
        self.forbidden_credit_cats: set[str] = set(self.selectors["top_tabs"]["forbidden_credit_categories"])
        self.vip_markers: tuple[str, ...] = tuple(self.selectors["top_tabs"]["vip_text_markers"])
        self._last_selected_clip: tuple[str, int] | None = None
        self._verified_live_selection: dict[str, Any] | None = None
        self._cg_probe_ok: bool = True

    def _require_ad(self) -> str:
        if not self.cfg.agent_desktop:
            raise RuntimeError(
                "Guarded agent-desktop binary not found; build locally via 'python3 native/build_native.py' "
                "or set JIANYING_MCP_AGENT_DESKTOP / PATH (see jianying_health_check)"
            )
        return self.cfg.agent_desktop

    def _press_key_system_events(self, combo: str) -> None:
        parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
        if not parts:
            return
        key_tok = parts[-1]
        mods = []
        for m in parts[:-1]:
            if m in ("cmd", "command"):
                mods.append("command down")
            elif m == "shift":
                mods.append("shift down")
            elif m in ("alt", "opt", "option"):
                mods.append("option down")
            elif m in ("ctrl", "control"):
                mods.append("control down")
        self.raise_frontmost_window(self.cfg.app_name_zh)
        mod_clause = f" using {{{', '.join(mods)}}}" if mods else ""
        if key_tok in _MAC_KEY_CODES:
            self._osascript(
                f'tell application "System Events" to key code {_MAC_KEY_CODES[key_tok]}{mod_clause}',
                mutate=True,
                action_kind="keyboard",
            )
        else:
            safe_ch = key_tok.replace('"', '\\"')
            self._osascript(
                f'tell application "System Events" to keystroke "{safe_ch}"{mod_clause}',
                mutate=True,
                action_kind="keyboard",
            )

    def _run_ad(self, *args: str, check: bool = True, timeout: int = 20, _allow_retry: bool = True) -> dict[str, Any]:
        blocked_cmds = ("screen" + "shot", "screen" + "capture")
        if args and args[0] in blocked_cmds:
            raise RuntimeError("Image capture commands are strictly disabled in jianying-mcp")
        ad = self._require_ad()
        cmd_name = args[0] if args else ""
        is_gui = ("--headed" in args) or (
            cmd_name in ("click", "press", "set-value", "mouse-click", "hover")
        )
        if cmd_name in ("mouse-click", "hover", "click"):
            action_kind = "pointer"
        elif cmd_name in ("press", "set-value"):
            action_kind = "keyboard"
        else:
            action_kind = "non_input"
        if is_gui:
            self.guard.begin_ai_action(action_kind)
        proc = subprocess.run([ad, *args], capture_output=True, text=True, timeout=timeout)
        out = proc.stdout.strip()
        err_blob = f"{out}\n{proc.stderr}"
        if "Physical pointer" in err_blob or "pointer did not reach" in err_blob.lower():
            if is_gui:
                self.guard._snapshot_baselines(mark_commit=False)
            self.guard.active = False
            raise UserTouchYield("pointer_contention")
        if is_gui:
            if action_kind in ("pointer", "keyboard"):
                # Allow macOS WindowServer ~45ms to commit synthetic mouseUp/keyUp before snapshotting idle baseline.
                time.sleep(0.045)
            self.guard.end_ai_action(action_kind)
        if not out:
            if check and _allow_retry and (not is_gui) and args and args[0] == "press":
                self.dismiss_blocking_modals()
                self._press_key_system_events(args[-1])
                return {"ok": True, "fallback": "system_events"}
            if check:
                raise RuntimeError(f"agent-desktop empty output ({' '.join(args)}): {proc.stderr}")
            return {"ok": False, "stderr": proc.stderr}
        data = json.loads(out)
        err_obj = data.get("error") or {}
        err_code = str(err_obj.get("code", ""))
        err_msg = str(err_obj.get("message", ""))
        if "Physical pointer" in err_msg or ("pointer" in err_msg.lower() and is_gui):
            self.guard.active = False
            raise UserTouchYield(f"pointer_contention: {err_msg}")
        transient_codes = ("TIMEOUT", "APP_UNRESPONSIVE", "global_window_inventory_unstable")
        is_transient = (err_code in transient_codes) or any(t in err_msg for t in transient_codes)
        if check and not data.get("ok") and _allow_retry and is_transient and (not is_gui):
            self.dismiss_blocking_modals()
            self.guard.guarded_sleep(0.35)
            return self._run_ad(*args, check=check, timeout=timeout, _allow_retry=False)
        if check and not data.get("ok"):
            raise RuntimeError(f"agent-desktop error ({' '.join(args)}): {data}")
        return data

    def _osascript(self, script: str, timeout: int = 15, mutate: bool = True, action_kind: str = "auto") -> str:
        eff_kind = action_kind
        if eff_kind == "auto":
            low = script.lower()
            if "key code" in low or "keystroke" in low:
                eff_kind = "keyboard"
            elif "click at" in low or "mouse" in low:
                eff_kind = "pointer"
            else:
                eff_kind = "non_input"
        if mutate:
            self.guard.begin_ai_action(eff_kind)
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
        if mutate:
            if eff_kind in ("pointer", "keyboard"):
                # Allow macOS WindowServer ~45ms to commit synthetic key/mouse events before snapshotting idle baseline.
                time.sleep(0.045)
            self.guard.end_ai_action(eff_kind)
        if proc.returncode != 0:
            raise RuntimeError(f"osascript error: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def _open_jy_app(self) -> None:
        self.guard.begin_ai_action("non_input")
        try:
            subprocess.run(["open", "-a", str(self.cfg.app_path)], check=True)
        finally:
            self.guard.end_ai_action("non_input")

    def list_jy_windows(self) -> list[dict[str, Any]]:
        res = self._run_ad("list-windows", "--app", self.cfg.app_name_zh, check=False)
        if res.get("ok"):
            return res.get("data") or []
        code = (res.get("error") or {}).get("code", "")
        if code == "APP_NOT_FOUND":
            return []
        raise RuntimeError(f"agent-desktop error (list-windows): {res}")

    def mouse_click(self, x: float, y: float, count: int = 1) -> None:
        self._run_ad("mouse-click", "--headed", "--xy", f"{int(round(x))},{int(round(y))}", "--count", str(count))

    def hover(self, x: float, y: float) -> None:
        self._run_ad("hover", "--headed", "--xy", f"{int(round(x))},{int(round(y))}")

    def _press_key_repeat(self, wid: str, combo: str, count: int) -> None:
        for _ in range(count):
            self._run_ad("press", "--window-id", wid, "--headed", combo)
            self.guard.guarded_sleep(0.06)

    def _paste_and_commit(self, commit_return: bool = True, select_all: bool = True) -> None:
        sel_line = '  key code 0 using {command down}\n  delay 0.15\n' if select_all else ''
        ret_line = '  delay 0.15\n  key code 36\n' if commit_return else ''
        self._osascript(
            'tell application "System Events"\n'
            f'{sel_line}'
            '  key code 9 using {command down}\n'
            f'{ret_line}'
            'end tell',
            mutate=True,
            action_kind="keyboard",
        )

    def _type_unicode_hid(self, text: str, char_delay_s: float = 0.006) -> None:
        """Type into Powerbox XPC fields that ignore System Events paste."""
        self.guard.begin_ai_action("keyboard")
        try:
            cg, cf = _ensure_cg()
            cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
            cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
            cg.CGEventKeyboardSetUnicodeString.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)
            ]
            cg.CGEventKeyboardSetUnicodeString.restype = None
            cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            cg.CGEventPost.restype = None
            for char in text:
                # Keep a non-BMP character's UTF-16 surrogate pair in one event.
                encoded = char.encode("utf-16-le")
                length = len(encoded) // 2
                units = (ctypes.c_uint16 * length).from_buffer_copy(encoded)
                for is_down in (True, False):
                    event = cg.CGEventCreateKeyboardEvent(None, 0, is_down)
                    if not event:
                        raise RuntimeError("Unable to create CoreGraphics Unicode keyboard event")
                    try:
                        cg.CGEventKeyboardSetUnicodeString(event, length, units)
                        cg.CGEventPost(0, event)  # kCGHIDEventTap
                        self.guard.mark_committed("hid_unicode")
                    finally:
                        cf.CFRelease(event)
                if char_delay_s > 0:
                    time.sleep(char_delay_s)
        finally:
            self.guard.end_ai_action("keyboard")

    def raise_frontmost_window(self, window_name: str | None = None) -> None:
        target = (window_name or self.cfg.app_name_zh).replace('"', '\\"')
        proc_name = self.cfg.process_name
        script = f'''
tell application "System Events" to tell process "{proc_name}"
  set frontmost to true
  if exists window "{target}" then
    perform action "AXRaise" of window "{target}"
  end if
end tell
'''
        self._osascript(script, mutate=True, action_kind="non_input")

    def _query_ax_swift(self, mode: str = "dialogs", timeout: int = 12) -> list[dict[str, Any]]:
        swift_helper = f'''
import Cocoa
import ApplicationServices
import Foundation

let mode = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "dialogs"
let targetBundleId = "{self.cfg.bundle_id}"
let mainAppTitle = "{self.cfg.app_name_zh}"

func rectDict(_ el: AXUIElement) -> [String: Double] {{
    var posRef: CFTypeRef?
    var szRef: CFTypeRef?
    var pt = CGPoint.zero
    var sz = CGSize.zero
    if AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posRef) == .success, let pr = posRef {{
        AXValueGetValue(pr as! AXValue, .cgPoint, &pt)
    }}
    if AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &szRef) == .success, let sr = szRef {{
        AXValueGetValue(sr as! AXValue, .cgSize, &sz)
    }}
    return ["x": Double(pt.x), "y": Double(pt.y), "width": Double(sz.width), "height": Double(sz.height)]
}}

func strAttr(_ el: AXUIElement, _ attr: String) -> String {{
    var v: CFTypeRef?
    if AXUIElementCopyAttributeValue(el, attr as CFString, &v) != .success || v == nil {{
        return ""
    }}
    if let s = v as? String {{ return s }}
    if let n = v as? NSNumber {{ return n.stringValue }}
    return ""
}}

func walkEl(_ el: AXUIElement, _ depth: Int, _ maxDepth: Int, _ inMenu: Bool, _ out: inout [[String: Any]]) {{
    let role = strAttr(el, kAXRoleAttribute)
    let sub = strAttr(el, kAXSubroleAttribute)
    let title = strAttr(el, kAXTitleAttribute)
    let desc = strAttr(el, kAXDescriptionAttribute)
    let val = strAttr(el, kAXValueAttribute)
    let b = rectDict(el)
    let nowMenu = inMenu || (role == "AXMenu")
    if mode == "main_special" {{
        if nowMenu || desc.hasPrefix("rate") {{
            out.append(["role": role, "subrole": sub, "title": title, "desc": desc, "val": val, "bounds": b, "depth": depth])
        }}
    }} else {{
        out.append(["role": role, "subrole": sub, "title": title, "desc": desc, "val": val, "bounds": b, "depth": depth])
    }}
    if depth >= maxDepth || out.count > 500 {{ return }}
    var chRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &chRef) == .success, let ch = chRef as? [AXUIElement] {{
        for c in ch {{ walkEl(c, depth + 1, maxDepth, nowMenu, &out) }}
    }}
}}

var payload: [[String: Any]] = []
for app in NSRunningApplication.runningApplications(withBundleIdentifier: targetBundleId) {{
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    var winsRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &winsRef) == .success, let wins = winsRef as? [AXUIElement] {{
        for w in wins {{
            let wn = strAttr(w, kAXTitleAttribute)
            let sub = strAttr(w, kAXSubroleAttribute)
            let wb = rectDict(w)
            if mode == "main_special" {{
                if (wb["width"] ?? 0) >= 800 {{
                    var items: [[String: Any]] = []
                    walkEl(w, 0, 16, false, &items)
                    if !items.isEmpty {{
                        payload.append(["title": wn, "subrole": sub, "bounds": wb, "nodes": items])
                    }}
                }}
            }} else {{
                if (sub == "AXDialog" && (wb["width"] ?? 0) < 1500) || (wn != "" && wn != mainAppTitle) {{
                    var items: [[String: Any]] = []
                    walkEl(w, 0, 5, false, &items)
                    payload.append(["title": wn, "subrole": sub, "bounds": wb, "nodes": items])
                }}
            }}
        }}
    }}
}}
if let data = try? JSONSerialization.data(withJSONObject: payload, options: []), let s = String(data: data, encoding: .utf8) {{
    print(s)
}} else {{
    print("[]")
}}
'''
        proc = subprocess.run(["swift", "-", mode], input=swift_helper, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        return json.loads(proc.stdout.strip())

    def _find_open_panel_cgwindow(self) -> dict[str, Any] | None:
        self._cg_probe_ok = False
        swift_code = r'''
import CoreGraphics
import Foundation
if let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] {
    var openPanel: [String: Any]? = nil
    var openLayer = 0
    var openX = 0.0, openY = 0.0, openW = 0.0, openH = 0.0
    var sheets: [[String: Any]] = []
    for w in list {
        let owner = w[kCGWindowOwnerName as String] as? String ?? ""
        if owner != "剪映专业版" && owner != "VideoFusion-macOS" { continue }
        let name = w[kCGWindowName as String] as? String ?? ""
        let num = w[kCGWindowNumber as String] as? Int ?? 0
        let layer = w[kCGWindowLayer as String] as? Int ?? 0
        let pid = w[kCGWindowOwnerPID as String] as? Int ?? 0
        let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
        let x = (b["X"] as? NSNumber)?.doubleValue ?? 0.0
        let y = (b["Y"] as? NSNumber)?.doubleValue ?? 0.0
        let width = (b["Width"] as? NSNumber)?.doubleValue ?? 0.0
        let height = (b["Height"] as? NSNumber)?.doubleValue ?? 0.0
        if name == "打开" && width > 300 {
            openPanel = [
                "pid": pid,
                "cg_window_id": num,
                "layer": layer,
                "title": name,
                "bounds": ["x": x, "y": y, "width": width, "height": height],
            ]
            openLayer = layer
            openX = x; openY = y; openW = width; openH = height
        } else if name.isEmpty && width >= 360 && width <= 560 && height >= 200 && height <= 420 {
            sheets.append(["cg_window_id": num, "layer": layer, "x": x, "y": y, "width": width, "height": height])
        }
    }
    if var op = openPanel {
        for s in sheets {
            let sl = s["layer"] as? Int ?? -1
            let sx = s["x"] as? Double ?? 0.0
            let sy = s["y"] as? Double ?? 0.0
            if sl == openLayer && sx >= openX - 20 && sx <= openX + openW && sy >= openY && sy <= openY + openH {
                op["goto_sheet"] = s
                break
            }
        }
        if let data = try? JSONSerialization.data(withJSONObject: op),
           let str = String(data: data, encoding: .utf8) {
            print(str)
        }
    } else {
        print("NONE")
    }
} else {
    fputs("CGWindowListCopyWindowInfo failed\n", stderr)
    exit(1)
}
'''
        try:
            proc = subprocess.run(["swift", "-e", swift_code], capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        lines = (proc.stdout or "").strip().splitlines()
        if not lines:
            return None
        if lines[0] == "NONE":
            self._cg_probe_ok = True
            return None
        try:
            info = json.loads(lines[0])
        except (ValueError, TypeError):
            return None
        if not isinstance(info, dict) or not isinstance(info.get("bounds"), dict):
            return None
        width = info["bounds"].get("width")
        if not isinstance(width, (int, float)) or not (100 < width < math.inf):
            return None
        self._cg_probe_ok = True
        return {"id": None, **info}

    def _get_open_panel_window(self) -> dict[str, Any] | None:
        wins = self.list_jy_windows()
        opens = [
            w
            for w in wins
            if w.get("title") == "打开"
            and (w.get("bounds") or {}).get("width", 0) > 100
            and (w.get("bounds") or {}).get("height", 0) > 100
        ]
        cg = self._find_open_panel_cgwindow()
        if opens:
            out = dict(opens[0])
            if cg and cg.get("goto_sheet"):
                out["goto_sheet"] = cg["goto_sheet"]
            return out
        return cg

    def dismiss_open_panel(self) -> list[str]:
        closed: list[str] = []
        for _ in range(3):
            open_w = self._get_open_panel_window()
            if not open_w:
                break
            b = open_w["bounds"]
            self._osascript(f'tell application "{self.cfg.process_name}" to activate', mutate=True)
            self.guard.guarded_sleep(0.25)
            gs = open_w.get("goto_sheet")
            if gs:
                self.mouse_click(gs["x"] + 187.0, gs["y"] + 18.0)
                self.guard.guarded_sleep(0.2)
                self._osascript('tell application "System Events" to key code 53', mutate=True)
                self.guard.guarded_sleep(0.4)
            else:
                self.mouse_click(b["x"] + b["width"] / 2.0, b["y"] + 18.0)
                self.guard.guarded_sleep(0.2)
                self._osascript('tell application "System Events" to key code 53', mutate=True)
                self.guard.guarded_sleep(0.35)
            if self._get_open_panel_window():
                clicked_cancel = False
                if open_w.get("id"):
                    snap_p = self._run_ad(
                        "snapshot", "--window-id", open_w["id"], "--app", self.cfg.app_name_zh, "--include-bounds", check=False
                    )
                    if snap_p.get("ok"):
                        tree_p = (snap_p.get("data") or {}).get("tree") or {}
                        cbtns = [
                            n
                            for n in walk_nodes(tree_p)
                            if n.get("role") == "button"
                            and (((n.get("native_id") or {}).get("value") == "CancelButton") or (n.get("name") or "") == "取消")
                            and (n.get("bounds") or {}).get("width", 0) > 0
                        ]
                        if cbtns:
                            self.mouse_click(*center_of(cbtns[0]["bounds"]))
                            clicked_cancel = True
                if not clicked_cancel:
                    self.mouse_click(b["x"] + b["width"] - 147.0, b["y"] + b["height"] - 32.0)
                self.guard.guarded_sleep(0.5)
            closed.append(str(open_w.get("id") or open_w.get("cg_window_id") or "打开"))
        return closed

    def get_export_windows_ax(self) -> list[dict[str, Any]]:
        proc_name = self.cfg.process_name
        script = f'''
tell application "System Events"
  if not (exists process "{proc_name}") then return ""
  tell process "{proc_name}"
    set outList to {{}}
    repeat with w in every window
      set wName to ""
      try
        set wName to (name of w) as string
      end try
      if wName starts with "导出" then
        set wPos to {{0, 0}}
        set wSize to {{0, 0}}
        try
          set wPos to position of w
          set wSize to size of w
        end try
        set elDesc to ""
        repeat with el in every UI element of w
          set eCls to ""
          set eName to ""
          set eTitle to ""
          set eDesc2 to ""
          set eVal to ""
          set ePos to {{0, 0}}
          set eSize to {{0, 0}}
          try
            set eCls to (class of el) as string
          end try
          try
            set eName to (name of el) as string
          end try
          try
            set eTitle to (title of el) as string
          end try
          try
            set eDesc2 to (description of el) as string
          end try
          try
            set eVal to (value of el) as string
          end try
          try
            set ePos to position of el
            set eSize to size of el
          end try
          set elDesc to elDesc & eCls & "|" & eName & "|" & eTitle & "|" & eDesc2 & "|" & eVal & "|" & (item 1 of ePos) & "," & (item 2 of ePos) & "," & (item 1 of eSize) & "," & (item 2 of eSize) & ";;"
        end repeat
        set end of outList to wName & "::" & (item 1 of wPos) & "," & (item 2 of wPos) & "," & (item 1 of wSize) & "," & (item 2 of wSize) & "::" & elDesc
      end if
    end repeat
    set AppleScript's text item delimiters to "\\n"
    return outList as string
  end tell
end tell
'''
        raw = self._osascript(script, mutate=False)
        wins: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or "::" not in line:
                continue
            wname, wrect, els_raw = line.split("::", 2)
            wx, wy, ww, wh = [float(v) for v in wrect.split(",")]
            elements: list[dict[str, Any]] = []
            for tok in els_raw.split(";;"):
                if not tok.strip():
                    continue
                parts = tok.split("|")
                if len(parts) < 6:
                    continue
                ex, ey, ew, eh = [float(v) for v in parts[5].split(",")]
                elements.append(
                    {
                        "class": parts[0],
                        "name": parts[1],
                        "title": parts[2],
                        "description": parts[3],
                        "value": parts[4],
                        "bounds": {"x": ex, "y": ey, "width": ew, "height": eh},
                    }
                )
            wins.append(
                {
                    "name": wname,
                    "bounds": {"x": wx, "y": wy, "width": ww, "height": wh},
                    "elements": elements,
                }
            )
        return wins

    def get_blocking_modals_ax(self) -> list[dict[str, Any]]:
        proc_name = self.cfg.process_name
        app_zh = self.cfg.app_name_zh
        script = f'''
tell application "System Events"
  if not (exists process "{proc_name}") then return ""
  tell process "{proc_name}"
    set outList to {{}}
    set winCount to count of windows
    repeat with idx from 1 to winCount
      try
        set w to window idx
        set wName to ""
        set wSub to ""
        try
          set wName to (name of w) as string
        end try
        try
          set wSub to (subrole of w) as string
        end try
        if wName is not "{app_zh}" and wName is not "打开" and (wName does not start with "导出") then
          set wPos to {{0, 0}}
          set wSize to {{0, 0}}
          try
            set wPos to position of w
            set wSize to size of w
          end try
          set ww to (item 1 of wSize)
          set wh to (item 2 of wSize)
          if (wName is not "" and ww >= 200 and wh >= 120) or (wName is "" and wSub is "AXDialog" and ww >= 180 and wh >= 120) then
            set btnCount to 0
            set cancelCoord to ""
            repeat with el in every UI element of w
              set eCls to ""
              set eName to ""
              set eTitle to ""
              set eDesc to ""
              try
                set eCls to (class of el) as string
              end try
              try
                set eName to (name of el) as string
              end try
              try
                set eTitle to (title of el) as string
              end try
              try
                set eDesc to (description of el) as string
              end try
              if eCls is "button" or eName contains "Btn" or eTitle contains "Btn" then
                set btnCount to btnCount + 1
                set tok to eName & " " & eTitle & " " & eDesc
                if tok contains "cancel" or tok contains "close" or tok contains "取消" or tok contains "关闭" then
                  try
                    set ep to position of el
                    set es to size of el
                    set cancelCoord to (((round ((item 1 of ep) + (item 1 of es) / 2)) as integer) as string) & "," & (((round ((item 2 of ep) + (item 2 of es) / 2)) as integer) as string)
                  end try
                end if
              end if
            end repeat
            if wName is not "" or btnCount > 0 then
              set rectStr to (((round (item 1 of wPos)) as integer) as string) & "," & (((round (item 2 of wPos)) as integer) as string) & "," & (((round ww) as integer) as string) & "," & (((round wh) as integer) as string)
              set end of outList to (idx as string) & "::" & wName & "::" & rectStr & "::" & cancelCoord
            end if
          end if
        end if
      end try
    end repeat
    set AppleScript's text item delimiters to "\\n"
    return outList as string
  end tell
end tell
'''
        raw = self._osascript(script, mutate=False)
        modals: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or "::" not in line:
                continue
            parts = line.split("::")
            if len(parts) < 4:
                continue
            idx_s, wname, wrect, cancel_xy = parts[0], parts[1], parts[2], parts[3]
            wx, wy, ww, wh = [float(v) for v in wrect.split(",")]
            cancel_pt = [float(v) for v in cancel_xy.split(",")] if cancel_xy and "," in cancel_xy else None
            modals.append(
                {
                    "index": int(idx_s),
                    "name": wname or f"unnamed_axdialog_{int(ww)}x{int(wh)}",
                    "raw_name": wname,
                    "bounds": {"x": wx, "y": wy, "width": ww, "height": wh},
                    "cancel_xy": cancel_pt,
                }
            )
        seen_bounds = {
            (round(m["bounds"]["x"]), round(m["bounds"]["y"]), round(m["bounds"]["width"]), round(m["bounds"]["height"]))
            for m in modals
        }
        try:
            for d in self._query_ax_swift("dialogs"):
                wt = (d.get("title") or "").strip()
                db = d.get("bounds") or {}
                wx, wy, ww, wh = (
                    float(db.get("x", 0)),
                    float(db.get("y", 0)),
                    float(db.get("width", 0)),
                    float(db.get("height", 0)),
                )
                if wt in (app_zh, "打开") or wt.startswith("导出"):
                    continue
                if ww < 260 or wh < 120 or ww >= 1500:
                    continue
                has_btn = any(n.get("role") == "AXButton" for n in d.get("nodes", []))
                if not wt and not has_btn:
                    continue
                key = (round(wx), round(wy), round(ww), round(wh))
                if key not in seen_bounds:
                    seen_bounds.add(key)
                    modals.append(
                        {
                            "index": 0,
                            "name": wt or f"unnamed_axdialog_{int(ww)}x{int(wh)}",
                            "raw_name": wt,
                            "bounds": {"x": wx, "y": wy, "width": ww, "height": wh},
                            "cancel_xy": None,
                        }
                    )
        except Exception:
            pass
        return modals

    def dismiss_blocking_modals(self) -> list[str]:
        closed: list[str] = []
        for _ in range(3):
            modals = self.get_blocking_modals_ax()
            if not modals:
                break
            m = modals[0]
            wname = m["name"]
            raw_name = m.get("raw_name", "")
            b = m["bounds"]
            wx, wy, ww, wh = b["x"], b["y"], b["width"], b["height"]

            if raw_name:
                self.raise_frontmost_window(raw_name)
            elif m["index"] > 0:
                self._osascript(
                    f'tell application "System Events" to tell process "{self.cfg.process_name}" to perform action "AXRaise" of window {m["index"]}',
                    mutate=True,
                )
            else:
                self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(wx + ww / 2.0, wy + 18.0)
            self.guard.guarded_sleep(0.2)
            self._osascript('tell application "System Events" to key code 53', mutate=True)
            self.guard.guarded_sleep(0.45)
            if not any(x["bounds"] == b for x in self.get_blocking_modals_ax()):
                closed.append(f"{wname}@escape")
                continue

            if m.get("cancel_xy"):
                self.mouse_click(m["cancel_xy"][0], m["cancel_xy"][1])
                self.guard.guarded_sleep(0.45)
                if not any(x["bounds"] == b for x in self.get_blocking_modals_ax()):
                    closed.append(f"{wname}@cancel_btn")
                    continue

            self.mouse_click(wx + ww - 22.0, wy + 20.0)
            self.guard.guarded_sleep(0.45)
            if not any(x["bounds"] == b for x in self.get_blocking_modals_ax()):
                closed.append(f"{wname}@close_x")
                continue

            self.mouse_click(wx + ww - 132.0, wy + wh - 27.0)
            self.guard.guarded_sleep(0.45)
            closed.append(f"{wname}@cancel")
        return closed

    def dismiss_export_dialogs(self) -> list[str]:
        closed: list[str] = []
        closed.extend(self.dismiss_blocking_modals())
        for _ in range(3):
            wins = self.get_export_windows_ax()
            if not wins:
                break
            w = wins[0]
            self.raise_frontmost_window(w["name"])
            self.guard.guarded_sleep(0.2)
            btns = [
                el
                for el in w["elements"]
                if el["name"] in ("automationcloseBtn", "automationcancel") and el["bounds"]["width"] > 0
            ]
            if btns:
                cx, cy = center_of(btns[0]["bounds"])
                self.mouse_click(cx, cy)
                closed.append(f"{w['name']}@{btns[0]['name']}({cx},{cy})")
            else:
                self._osascript('tell application "System Events" to key code 53', mutate=True)
                closed.append(f"{w['name']}@escape")
            self.guard.guarded_sleep(0.6)
        return closed

    def get_main_window(self) -> tuple[str, dict[str, Any]]:
        wins = self.list_jy_windows()
        big = [w for w in wins if w.get("bounds", {}).get("width", 0) >= 1100]
        if not big:
            big = [
                w
                for w in wins
                if w.get("bounds", {}).get("width", 0) >= 800 and w.get("bounds", {}).get("height", 0) >= 480
            ]
        if not big:
            raise RuntimeError(f"Main Jianying window not found: {wins}")
        w = max(big, key=lambda item: item["bounds"]["width"] * item["bounds"]["height"])
        return w["id"], w["bounds"]

    def observe(self, wid: str) -> dict[str, Any]:
        last_err: Exception | None = None
        for attempt in range(4):
            res = self._run_ad("guarded-observe", "--window-id", wid, check=False)
            if res.get("ok"):
                return res
            err = res.get("error") or {}
            code = err.get("code", "")
            details = err.get("details") or {}
            if (
                code == "ACTION_NOT_SUPPORTED"
                or details.get("renderer_accessibility_activation_required")
                or (attempt >= 1 and code == "APP_UNRESPONSIVE")
            ):
                snap_res = self._run_ad("snapshot", "--window-id", wid, "--include-bounds", check=False)
                if snap_res.get("ok"):
                    return {"ok": True, "data": {"snapshot": snap_res["data"]}}
                self.guard.guarded_sleep(0.5)
                continue
            retryable = (err.get("disposition") or {}).get("retry") == "safe" or code == "STALE_REF"
            last_err = RuntimeError(f"agent-desktop error (guarded-observe --window-id {wid}): {res}")
            if not retryable or attempt == 3:
                break
            self._open_jy_app()
            self.guard.guarded_sleep(0.35)
            try:
                self.raise_frontmost_window(self.cfg.app_name_zh)
            except UserTouchYield:
                raise
            except Exception:
                pass
            self.guard.guarded_sleep(0.25)
        assert last_err is not None
        raise last_err

    @staticmethod
    def _is_editor_snapshot(nodes: list[dict[str, Any]]) -> bool:
        names = {n.get("name") or "" for n in nodes}
        return ("MainWindowTitleBarExportBtn" in names) or ("MainTimeLineRoot" in names)

    @staticmethod
    def _find_draft_card(nodes: list[dict[str, Any]], draft_name: str) -> dict[str, Any] | None:
        exact_tag = f"HomePageDraftTitle:{draft_name}"
        exact_hits = [
            n
            for n in nodes
            if ((n.get("name") or "") == exact_tag or (n.get("description") or "") == exact_tag)
            and (n.get("bounds") or {}).get("width", 0) >= 10
            and (n.get("bounds") or {}).get("height", 0) >= 10
        ]
        if exact_hits:
            return exact_hits[0]
        hits = []
        for n in nodes:
            b = n.get("bounds") or {}
            if b.get("width", 0) < 20 or b.get("height", 0) < 12:
                continue
            blob = " ".join(str(n.get(k) or "") for k in ("name", "description", "value"))
            if draft_name in blob and n.get("role") != "textfield":
                hits.append(n)
        return hits[0] if hits else None

    def _find_titleless_top_draft_row(
        self, nodes: list[dict[str, Any]], draft_name: str
    ) -> dict[str, Any] | None:
        draft_root = self.cfg.drafts_dir
        if not draft_root.is_dir():
            return None
        dirs = [d for d in draft_root.iterdir() if d.is_dir() and not d.name.startswith(".")]
        if not dirs:
            return None
        newest = max(dirs, key=lambda d: d.stat().st_mtime)
        if newest.name != draft_name:
            return None
        rows = [
            n
            for n in nodes
            if (n.get("name") or "") == "HomePageDraft"
            and 20 <= (n.get("bounds") or {}).get("height", 0) <= 80
        ]
        rows.sort(key=lambda n: (n.get("bounds") or {}).get("y", 99999))
        titles = [n for n in nodes if (n.get("name") or "").startswith("HomePageDraftTitle:")]
        for r in rows:
            rb = r["bounds"]
            has_title = any(
                rb["y"] - 2
                <= ((t.get("bounds") or {}).get("y", -1) + (t.get("bounds") or {}).get("height", 0) / 2.0)
                <= rb["y"] + rb["height"] + 2
                for t in titles
            )
            if not has_title:
                return r
        return None

    def _open_draft_from_home(
        self, wid: str, bounds: dict[str, Any], snap: dict[str, Any], draft_name: str
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        self._osascript('tell application "System Events" to key code 53', mutate=True)
        self.guard.guarded_sleep(0.35)
        snap = self.observe(wid)["data"]["snapshot"]
        nodes = list(walk_nodes(snap["tree"]))
        card = self._find_draft_card(nodes, draft_name)
        win_bottom = float(bounds.get("y", 0.0)) + float(bounds.get("height", 780.0))
        win_x0 = float(bounds.get("x", 0.0))
        win_w = float(bounds.get("width", 1168.0))

        def _card_needs_scroll(c: dict[str, Any] | None) -> bool:
            return (c is None) or (
                float(c["bounds"].get("y", 0.0)) + float(c["bounds"].get("height", 16.0)) > win_bottom - 10.0
            )

        if _card_needs_scroll(card):
            tfs = [
                n
                for n in nodes
                if n.get("role") == "textfield" and (n.get("bounds") or {}).get("width", 0) >= 80
            ]
            if not tfs:
                tfs = sorted(
                    [
                        n
                        for n in nodes
                        if n.get("role") == "textfield"
                        and (n.get("bounds") or {}).get("x", 0) >= win_x0 + win_w * 0.65
                        and (n.get("bounds") or {}).get("height", 0) >= 16
                        and float(bounds.get("y", 0.0)) <= (n.get("bounds") or {}).get("y", 0) <= win_bottom - 40.0
                    ],
                    key=lambda n: n["bounds"]["y"],
                )
            if tfs:
                tx, ty = center_of(tfs[0]["bounds"])
                self.raise_frontmost_window(self.cfg.app_name_zh)
                if float(tfs[0]["bounds"].get("width", 0.0)) < 40.0:
                    self.mouse_click(tx, ty)
                    self.guard.guarded_sleep(0.35)
                    nodes_tf = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
                    tfs_exp = [
                        n
                        for n in nodes_tf
                        if n.get("role") == "textfield" and (n.get("bounds") or {}).get("width", 0) >= 80
                    ]
                    if tfs_exp:
                        tx, ty = center_of(tfs_exp[0]["bounds"])
                with clipboard_guard(draft_name):
                    self.mouse_click(tx, ty)
                    self.guard.guarded_sleep(0.30)
                    self._paste_and_commit(commit_return=True)
                self.guard.guarded_sleep(0.95)
                snap = self.observe(wid)["data"]["snapshot"]
                nodes = list(walk_nodes(snap["tree"]))
                card = self._find_draft_card(nodes, draft_name) or card

        if _card_needs_scroll(card):
            for frac in (0.28, 0.45, 0.65, 0.85):
                sbs = sorted(
                    [
                        n
                        for n in nodes
                        if n.get("role") == "scrollbar"
                        and (n.get("bounds") or {}).get("height", 0) >= 120
                        and (n.get("bounds") or {}).get("x", 0) >= win_x0 + win_w * 0.65
                        and (n.get("bounds") or {}).get("y", 0) + (n.get("bounds") or {}).get("height", 0)
                        <= win_bottom + 8.0
                    ],
                    key=lambda n: n["bounds"]["height"],
                    reverse=True,
                )
                if not sbs:
                    break
                sb = sbs[0]["bounds"]
                self.raise_frontmost_window(self.cfg.app_name_zh)
                self.mouse_click(sb["x"] + sb["width"] / 2.0, min(win_bottom - 8.0, sb["y"] + sb["height"] * frac))
                self.guard.guarded_sleep(0.55)
                snap = self.observe(wid)["data"]["snapshot"]
                nodes = list(walk_nodes(snap["tree"]))
                found_now = self._find_draft_card(nodes, draft_name)
                if found_now:
                    card = found_now
                    if not _card_needs_scroll(card):
                        break
        if not card:
            card = self._find_titleless_top_draft_row(nodes, draft_name)
        if not card:
            raise RuntimeError(f"Draft '{draft_name}' not found on Jianying Home Screen")

        cx, cy = center_of(card["bounds"])
        if (card.get("name") or "") == "HomePageDraft":
            rows = [card]
        else:
            rows = [
                n
                for n in nodes
                if (n.get("name") or "") == "HomePageDraft"
                and (n.get("bounds") or {}).get("height", 0) <= 80
                and (n.get("bounds") or {}).get("y", 0)
                <= cy
                <= (n.get("bounds") or {}).get("y", 0) + (n.get("bounds") or {}).get("height", 0)
            ]
        if rows:
            rb = rows[0]["bounds"]
            row_cy = int(round(min(rb["y"] + rb["height"] / 2.0, win_bottom - 8.0)))
            candidates = [
                (rb["x"] + 30.0, row_cy, 1),
                (rb["x"] + 30.0, row_cy, 2),
                (rb["x"] + min(300.0, rb["width"] * 0.5), row_cy, 2),
            ]
        else:
            clamped_cy = int(round(min(float(cy), win_bottom - 8.0)))
            candidates = [(cx, clamped_cy, 1), (cx, clamped_cy, 2)]

        for px, py, cnt in candidates:
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(px, py, count=cnt)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                self.guard.guarded_sleep(0.6)
                try:
                    wid2, bounds2 = self.get_main_window()
                    snap2 = self.observe(wid2)["data"]["snapshot"]
                    if self._is_editor_snapshot(list(walk_nodes(snap2["tree"]))):
                        return wid2, bounds2, snap2
                except UserTouchYield:
                    raise
                except Exception:
                    pass
        raise RuntimeError(f"Timed out opening draft '{draft_name}' into Jianying editor")

    @staticmethod
    def _check_editor_snapshot(bounds: dict[str, Any], snap: dict[str, Any]) -> None:
        nodes = list(walk_nodes(snap["tree"]))
        title = snap["tree"].get("name") or ""
        if bounds.get("width", 0) < 800 or bounds.get("height", 0) <= 0:
            raise RuntimeError("Unexpected Jianying editor bounds")
        if title == "打开" or title.startswith("导出") or any(
            n.get("role") in ("dialog", "sheet", "AXDialog", "AXSheet")
            or n.get("modal") is True or "modal" in (n.get("states") or []) for n in nodes
        ):
            raise RuntimeError("Blocking modal or sheet in Jianying editor")
        if not JianyingBridge._is_editor_snapshot(nodes):
            raise RuntimeError("Jianying is not in a timeline editor (Home screen)")

    def _check_editor_windows(self) -> None:
        for win in self.list_jy_windows():
            title = win.get("title") or ""
            if title == "打开" or title.startswith("导出") or win.get("role") in ("dialog", "sheet", "AXDialog", "AXSheet"):
                raise RuntimeError("Blocking dialog window in Jianying editor")

    @contextmanager
    def _reuse_ready(self, state: tuple[str, dict[str, Any], dict[str, Any], list[str]]) -> Iterator[None]:
        """Cache identity, bounds and clean-modal proof, never the safety decision."""
        previous = getattr(self, "_ready_cache", None)
        wid, bounds, snap, dismissed = state
        self._check_editor_snapshot(bounds, snap)
        self._ready_cache = {"window_id": wid, "bounds": dict(bounds), "state": state,
                             "modal_clean": True}
        try:
            yield
        finally:
            # A navigation invalidation must not resurrect an earlier editor cache.
            self._ready_cache = previous if getattr(self, "_ready_cache", None) is not None else None

    def _ready_state(self, **kwargs: Any) -> tuple[str, dict[str, Any], dict[str, Any], list[str]]:
        cached = getattr(self, "_ready_cache", None)
        if cached is None:
            return self.ensure_ready(**kwargs)
        wid, bounds = self.get_main_window()
        if wid != cached["window_id"] or bounds != cached["bounds"] or not cached["modal_clean"]:
            self._ready_cache = None
            raise RuntimeError("Jianying editor window identity or bounds changed")
        snap = self.observe(wid)["data"]["snapshot"]
        try:
            self._check_editor_snapshot(bounds, snap)
            self._check_editor_windows()
            if self.get_blocking_modals_ax():
                raise RuntimeError("Blocking modal in Jianying editor")
        except Exception:
            self._ready_cache = None
            raise
        return wid, bounds, snap, cached["state"][3]

    def _try_shortcut(self, wid: str, command: str) -> bool:
        """Record trigger failure so a fallback cannot be reported as a shortcut."""
        chord = resolve_shortcut(command, self.cfg)["chord"]
        self._shortcut_route = {"requested_mode": "shortcut", "actual_mode": "shortcut",
                                "fallback_reason": None, "exception_summary": None}
        try:
            result = self._run_ad("press", "--window-id", wid, "--headed", chord)
            if result.get("ok", True):
                return True
            reason = f"Shortcut {command} returned ok=False"
        except UserTouchYield:
            raise
        except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
            self._shortcut_route["exception_summary"] = reason
        self._shortcut_route.update(actual_mode="error", fallback_reason=reason)
        if getattr(self, "_strict_shortcuts", False):
            raise RuntimeError(reason)
        return False

    def _fallback_route(self, actual_mode: str, reason: str) -> None:
        route = getattr(self, "_shortcut_route", None) or {
            "requested_mode": "shortcut", "exception_summary": None,
        }
        reason = route.get("fallback_reason") or reason
        if getattr(self, "_strict_shortcuts", False):
            route.update(actual_mode="error", fallback_reason=reason)
            self._shortcut_route = route
            raise RuntimeError(f"Strict shortcuts: {reason}")
        route.update(actual_mode=actual_mode, fallback_reason=reason)
        self._shortcut_route = route

    def _route_result(self, result: dict[str, Any]) -> dict[str, Any]:
        return {**result, **(getattr(self, "_shortcut_route", None) or {})}

    def ensure_ready(self, draft_name: str | None = None, fast: bool = True) -> tuple[str, dict[str, Any], dict[str, Any], list[str]]:
        self.guard.check_or_yield()
        wins = self.list_jy_windows()
        if not wins:
            self._open_jy_app()
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                self.guard.guarded_sleep(0.5)
                wins = self.list_jy_windows()
                if any((w.get("bounds") or {}).get("width", 0) >= 800 for w in wins):
                    break

        dismissed: list[str] = []
        cleaned = False

        def cleanup():
            nonlocal cleaned
            if not cleaned:
                dismissed.extend(self.dismiss_open_panel())
                dismissed.extend(self.dismiss_export_dialogs())
                dismissed.extend(self.dismiss_blocking_modals())
                cleaned = True

        if not fast:
            cleanup()
            wins = self.list_jy_windows()
        if not wins or not wins[0].get("is_focused"):
            self.raise_frontmost_window(self.cfg.app_name_zh)

        def read_editor():
            wid, bounds = self.get_main_window()
            if not wid or bounds.get("width", 0) < 800:
                raise RuntimeError("Unexpected Jianying main window bounds")
            snap = self.observe(wid)["data"]["snapshot"]
            title = snap["tree"].get("name") or ""
            if title == "打开" or title.startswith("导出") or any(
                n.get("role") in ("dialog", "sheet") for n in walk_nodes(snap["tree"])
            ):
                raise RuntimeError("Unexpected Jianying dialog")
            self._check_editor_windows()
            if self.get_blocking_modals_ax():
                raise RuntimeError("Blocking modal in Jianying editor")
            return wid, bounds, snap

        try:
            wid, bounds, snap = read_editor()
        except UserTouchYield:
            raise
        except (RuntimeError, KeyError, TypeError, ValueError, OSError):
            if fast:
                self._ready_cache = None
                raise
            cleanup()
            wid, bounds, snap = read_editor()
        nodes = list(walk_nodes(snap["tree"]))
        if not self._is_editor_snapshot(nodes):
            if not draft_name:
                raise RuntimeError(
                    "Jianying is currently on the Home screen; call jianying_open_draft(draft_name=...) or jianying_import_fcpxml(...) first."
                )
            wid, bounds, snap = self._open_draft_from_home(wid, bounds, snap, draft_name)
        self._check_editor_snapshot(bounds, snap)
        return wid, bounds, snap, dismissed

    def extract_status(
        self,
        wid: str,
        bounds: dict[str, Any],
        snap: dict[str, Any],
        pane: str = "auto",
    ) -> dict[str, Any]:
        nodes = list(walk_nodes(snap["tree"]))
        cur_p, tot_p = parse_progress(nodes)
        anchors = compute_layout_anchors(bounds, nodes, pane=pane)
        pane_min_x = anchors["pane_min_x"]
        pane_max_x = anchors["pane_max_x"]

        rulers = [
            n
            for n in nodes
            if n.get("name") == "TimeLineRulerAdsorb"
            and pane_min_x <= (n.get("bounds") or {}).get("x", -1) <= pane_max_x
        ]
        if not rulers:
            rulers = [n for n in nodes if n.get("name") == "TimeLineRulerAdsorb"]
        playhead_x = rulers[0]["bounds"]["x"] if rulers else None

        tracks: dict[str, list[dict[str, Any]]] = {}
        for n in nodes:
            nm = n.get("name") or ""
            b = n.get("bounds") or {}
            if not nm.startswith("MTLS"):
                continue
            cx = b.get("x", 0) + b.get("width", 0) / 2.0
            if anchors["timeline_mode"] == "dual_pane" and not (pane_min_x <= cx <= pane_max_x):
                continue
            prefix = nm.split(":", 1)[0]
            tracks.setdefault(prefix, []).append({"name": nm, "bounds": b,
                "ref_id": n.get("ref_id"), "selected": self._clip_is_selected(n),
                "ax_selected": _read_ax_bool_state({k: n[k] for k in ("selected", "states") if k in n})})

        for k in tracks:
            tracks[k].sort(key=lambda item: (item["bounds"].get("x", 0), item["bounds"].get("y", 0)))

        inspector = [
            {"role": n.get("role", ""), "name": n.get("name", ""), "val": n.get("value", ""), "bounds": n.get("bounds")}
            for n in nodes
            if (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
            and (n.get("bounds") or {}).get("y", 0) <= anchors["inspector_max_y"]
            and str(n.get("name") or "").startswith(("video_", "audio_", "text_", "automation", "multiple_selection_properties"))
            and n.get("role") != "heading"
        ]

        return {
            "window_id": wid,
            "bounds": bounds,
            "timeline_mode": anchors["timeline_mode"],
            "timeline_root_count": len(anchors["timeline_roots"]),
            "active_pane": anchors["active_pane"],
            "active_root": anchors["active_root"],
            "timeline_roots": anchors["timeline_roots"],
            "current_progress": cur_p,
            "total_progress": tot_p,
            "playhead_x": playhead_x,
            "track_counts": {k: len(v) for k, v in sorted(tracks.items())},
            "tracks": tracks,
            "inspector_count": len(inspector),
            "inspector_sample": inspector[:25],
        }

    def get_timeline_status(self, pane: str = "auto") -> dict[str, Any]:
        wid, bounds, snap, dismissed = self._ready_state()
        out = self.extract_status(wid, bounds, snap, pane=pane)
        out["dismissed_modals"] = dismissed
        return out

    def focus_timeline(
        self, wid: str, snap: dict[str, Any], bounds: dict[str, Any], pane: str = "auto"
    ) -> None:
        self._verified_live_selection = None
        nodes = list(walk_nodes(snap["tree"]))
        anchors = compute_layout_anchors(bounds, nodes, pane=pane)
        roots = anchors["timeline_roots"]
        active_root = anchors["active_root"]

        if len(roots) >= 2 and active_root is not None:
            rx = float(active_root["x"])
            ry = float(active_root["y"])
            rw = float(active_root["width"])
            tab_hits = [
                n
                for n in nodes
                if rx <= (n.get("bounds") or {}).get("x", -1) <= rx + min(260.0, rw * 0.5)
                and ry - 45.0 <= (n.get("bounds") or {}).get("y", -1) <= ry - 4.0
                and (n.get("bounds") or {}).get("width", 0) >= 20
                and ("时间线" in ((n.get("name") or "") + (n.get("value") or "")) or "Timeline" in ((n.get("name") or "") + (n.get("value") or "")))
            ]
            if tab_hits:
                tx, ty = center_of(tab_hits[0]["bounds"])
            else:
                tx = int(round(rx + 33.0))
                ty = int(round(ry - 23.0))
        elif active_root is not None:
            tx = int(round(float(active_root["x"]) + min(60.0, float(active_root["width"]) * 0.15)))
            ty = int(round(float(active_root["y"]) + 18.0))
        else:
            wb = anchors["window_bounds"]
            tx = int(round(wb["x"] + wb["width"] * 0.55))
            ty = int(round(wb["y"] + wb["height"] * 0.62))

        self.raise_frontmost_window(self.cfg.app_name_zh)
        self.mouse_click(tx, ty)
        self.guard.guarded_sleep(0.25)

    def return_to_home(self, timeout_sec: float = 25.0) -> dict[str, Any]:
        self._verified_live_selection = None
        self._ready_cache = None
        self._shortcut_route = {"requested_mode": "shortcut", "actual_mode": "already_home",
                                "fallback_reason": None, "exception_summary": None}
        self._last_selected_clip = None
        self._last_selected_clip_name = None
        self._last_selected_selector = None
        self.dismiss_open_panel()
        self.dismiss_export_dialogs()
        self.dismiss_blocking_modals()
        wid, bounds = self.get_main_window()
        obs = self.observe(wid)
        snap = obs["data"]["snapshot"]
        nodes = list(walk_nodes(snap["tree"]))
        if not self._is_editor_snapshot(nodes):
            return self._route_result({"on_home": True, "window_id": wid, "bounds": bounds})

        if self._try_shortcut(wid, "returnDraftPage"):
            for _ in range(3):
                self.guard.guarded_sleep(0.12)
                wid_h, bounds_h = self.get_main_window()
                snap_h = self.observe(wid_h)["data"]["snapshot"]
                nds_h = list(walk_nodes(snap_h["tree"]))
                if not self._is_editor_snapshot(nds_h) and len(nds_h) > 10:
                    return self._route_result({"on_home": True, "window_id": wid_h, "bounds": bounds_h})

        self._fallback_route("fallback_menu", "Return-home shortcut did not reach Home screen")
        self.raise_frontmost_window(self.cfg.app_name_zh)
        self._osascript(
            f'''
tell application "System Events" to tell process "{self.cfg.process_name}"
  click menu item "返回首页" of menu 1 of menu bar item "{self.cfg.app_name_zh}" of menu bar 1
end tell
''',
            mutate=True,
        )
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            self.guard.guarded_sleep(0.7)
            try:
                wid_h, bounds_h = self.get_main_window()
                obs_h = self.observe(wid_h)
                snap_h = obs_h["data"]["snapshot"]
                nds_h = list(walk_nodes(snap_h["tree"]))
                if not self._is_editor_snapshot(nds_h) and len(nds_h) > 10:
                    return self._route_result({"on_home": True, "window_id": wid_h, "bounds": bounds_h})
            except UserTouchYield:
                raise
            except Exception:
                pass
        raise RuntimeError("Timed out returning to Jianying Home Screen")

    def _return_to_home_with_snap(self, timeout_sec: float = 10.0) -> tuple[str, dict[str, Any], dict[str, Any]]:
        self.return_to_home(timeout_sec=timeout_sec)
        wid_h, bounds_h = self.get_main_window()
        snap_h = self.observe(wid_h)["data"]["snapshot"]
        return wid_h, bounds_h, snap_h

    def open_draft(self, draft_name: str, pane: str = "auto") -> dict[str, Any]:
        self._verified_live_selection = None
        if not draft_name or not draft_name.strip():
            raise ValueError("draft_name is required")
        wid_h, bounds_h, snap_h = self._return_to_home_with_snap()
        wid_e, bounds_e, snap_e = self._open_draft_from_home(wid_h, bounds_h, snap_h, draft_name.strip())
        dismissed = self.dismiss_blocking_modals()
        st = self.extract_status(wid_e, bounds_e, snap_e, pane=pane)
        return {
            "draft_name": draft_name.strip(),
            "window_id": wid_e,
            "dismissed": dismissed,
            "timeline_mode": st["timeline_mode"],
            "timeline_root_count": st["timeline_root_count"],
            "track_counts": st["track_counts"],
            "total_progress": st["total_progress"],
        }

    def switch_tab(self, tab: str) -> dict[str, Any]:
        target = tab if tab.startswith("root_") else f"root_{tab}"
        clean_name = target.replace("root_", "", 1)
        if not self.cfg.allow_paid and clean_name in self.forbidden_credit_cats:
            raise ValueError(f"Refusing paid/credit tab while allow_paid=False: {target}")

        wid, bounds, snap, _ = self._ready_state()
        expected = self.tab_expected_tree.get(target)
        tree_main: list[dict[str, Any]] = []
        tree_sub: list[dict[str, Any]] = []

        for attempt in range(3):
            if attempt > 0:
                snap = self.observe(wid)["data"]["snapshot"]
            nodes = list(walk_nodes(snap["tree"]))
            hits = [n for n in nodes if n.get("name") == target and (n.get("bounds") or {}).get("width", 0) > 0]
            if not hits:
                raise RuntimeError(f"Tab {target} not found in AX tree")
            cx, cy = center_of(hits[0]["bounds"])
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(cx, cy)
            self.guard.guarded_sleep(0.85)
            obs = self.observe(wid)
            after_nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
            tree_main = [
                {"name": n["name"].split(":", 1)[1].strip(), "raw": n["name"], "bounds": n.get("bounds")}
                for n in after_nodes
                if (n.get("name") or "").startswith("VETreeMainCellItem:")
            ]
            tree_sub = [
                {"name": n["name"].split(":", 1)[1].strip(), "raw": n["name"], "bounds": n.get("bounds")}
                for n in after_nodes
                if (n.get("name") or "").startswith("VETreeSubCellItem:")
            ]
            if not expected or expected in {x["name"] for x in tree_main}:
                break
        if expected and expected not in {x["name"] for x in tree_main}:
            raise RuntimeError(f"Failed to switch to tab {target}: saw tree_main={[x['name'] for x in tree_main]}")
        return {"tab": target, "tree_main": tree_main, "tree_sub": tree_sub}

    def select_tree(self, category: str) -> dict[str, Any]:
        clean = category.strip()
        if not self.cfg.allow_paid and clean in self.forbidden_credit_cats:
            raise ValueError(f"Refusing paid/credit category while allow_paid=False: {clean}")
        wid, bounds, snap, _ = self._ready_state()
        nodes = list(walk_nodes(snap["tree"]))
        anchors = compute_layout_anchors(bounds, nodes)
        hits = [
            n
            for n in nodes
            if (n.get("name") or "").startswith(("VETreeMainCellItem:", "VETreeSubCellItem:"))
            and (n.get("name") or "").split(":", 1)[1].strip() == clean
        ]
        if not hits:
            raise RuntimeError(f"Tree category '{clean}' not found in current AX tree")
        cx, cy = center_of(hits[0]["bounds"])
        self.raise_frontmost_window(self.cfg.app_name_zh)
        self.mouse_click(cx, cy)
        self.guard.guarded_sleep(0.85)
        obs = self.observe(wid)
        after_nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
        after_anchors = compute_layout_anchors(bounds, after_nodes)
        cards = [
            {"name": n["name"].split(":", 1)[1], "bounds": n.get("bounds")}
            for n in after_nodes
            if (n.get("name") or "").startswith("EffectItemView:")
            and (n.get("bounds") or {}).get("x", 0) >= after_anchors["panel_min_x"]
            and after_anchors["panel_min_y"] <= (n.get("bounds") or {}).get("y", 0)
            and (n.get("bounds") or {}).get("y", 0) + (n.get("bounds") or {}).get("height", 0)
            <= after_anchors["panel_max_y"]
        ]
        return {"category": clean, "visible_cards": cards}

    def select_sub_tree(self, parent: str, child: str) -> dict[str, Any]:
        clean_parent = parent.strip()
        clean_child = child.strip()
        if not self.cfg.allow_paid and (
            clean_parent in self.forbidden_credit_cats or clean_child in self.forbidden_credit_cats
        ):
            raise ValueError(f"Refusing paid/credit category while allow_paid=False: {clean_parent}/{clean_child}")
        wid, _, snap, _ = self._ready_state()
        nodes = list(walk_nodes(snap["tree"]))
        has_child = any(
            (n.get("name") or "").startswith("VETreeSubCellItem:")
            and n["name"].split(":", 1)[1].strip() == clean_child
            for n in nodes
        )
        if not has_child:
            self.select_tree(clean_parent)
        return self.select_tree(clean_child)

    def _find_search_textfield(
        self, nodes: list[dict[str, Any]], anchors: dict[str, Any]
    ) -> dict[str, Any] | None:
        tfs = [
            n
            for n in nodes
            if n.get("role") == "textfield"
            and anchors["panel_min_x"] <= (n.get("bounds") or {}).get("x", 99999) <= anchors["panel_max_x"]
            and anchors["search_y_min"] <= (n.get("bounds") or {}).get("y", 0) <= anchors["search_y_max"]
            and (n.get("bounds") or {}).get("width", 0) > 80
        ]
        return tfs[0] if tfs else None

    def _search_in_panel(
        self, nodes: list[dict[str, Any]], anchors: dict[str, Any], query: str
    ) -> bool:
        tf = self._find_search_textfield(nodes, anchors)
        if not tf:
            return False
        cx, cy = center_of(tf["bounds"])
        self.raise_frontmost_window(self.cfg.app_name_zh)
        with clipboard_guard(query):
            self.mouse_click(cx, cy)
            self.guard.guarded_sleep(0.2)
            self._paste_and_commit(commit_return=True)
        self.guard.guarded_sleep(1.1)
        return True

    def _find_candidate_cards(
        self, nodes: list[dict[str, Any]], anchors: dict[str, Any], match_name: str
    ) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for n in nodes:
            nm = n.get("name") or ""
            b = n.get("bounds") or {}
            x, y, w, h = b.get("x", 0), b.get("y", 0), b.get("width", 0), b.get("height", 0)
            if not (
                anchors["panel_min_x"] <= x <= anchors["panel_max_x"]
                and anchors["panel_min_y"] <= y
                and y + h <= anchors["panel_max_y"]
                and w >= 60
            ):
                continue
            if nm == f"EffectItemView:{match_name}":
                hits.append(b)
        if hits or not match_name:
            return hits
        for n in nodes:
            nm = n.get("name") or ""
            b = n.get("bounds") or {}
            x, y, w, h = b.get("x", 0), b.get("y", 0), b.get("width", 0), b.get("height", 0)
            if not (
                anchors["panel_min_x"] <= x <= anchors["panel_max_x"]
                and anchors["panel_min_y"] <= y
                and y + h <= anchors["panel_max_y"]
                and w >= 60
            ):
                continue
            if nm.startswith("EffectItemView:") and match_name in nm:
                hits.append(b)
        return hits

    def _card_has_vip_marker(self, nodes: list[dict[str, Any]], card: dict[str, Any]) -> list[str]:
        cx1 = float(card["x"]) - 6.0
        cy1 = float(card["y"]) - 6.0
        cx2 = float(card["x"]) + float(card["width"]) + 6.0
        cy2 = float(card["y"]) + float(card["height"]) + 28.0
        hits: list[str] = []
        for n in nodes:
            nb = n.get("bounds") or {}
            nx = float(nb.get("x", -1))
            ny = float(nb.get("y", -1))
            if cx1 <= nx <= cx2 and cy1 <= ny <= cy2:
                blob = " ".join(str(n.get(k) or "") for k in ("name", "description", "value")).lower()
                for marker in self.vip_markers:
                    if marker in blob:
                        hits.append(f"{marker}:{n.get('name') or n.get('value')}")
        return hits

    def _click_card_plus(
        self,
        wid: str,
        bounds: dict[str, Any],
        card: dict[str, Any],
        pane: str = "auto",
        is_wide: bool = False,
    ) -> tuple[dict[str, Any], tuple[float, float] | None, bool]:
        before_status = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
        cx, cy = center_of(card)
        self.raise_frontmost_window(self.cfg.app_name_zh)
        self.mouse_click(cx, cy)
        self.guard.guarded_sleep(0.8)
        w, h = card["width"], card["height"]
        if is_wide or w > 140:
            plus_targets = [(card["x"] + w - 14, card["y"] + h - 14), (card["x"] + w - 16, card["y"] + h / 2.0)]
        else:
            plus_targets = [(card["x"] + w - 10, card["y"] + h - 8),
                            (card["x"] + w - 14, card["y"] + h - 12)]
        after_status = before_status
        clicked_plus = None
        resumed_after_commit = False
        for px, py in plus_targets:
            self.hover(cx, cy)
            self.guard.guarded_sleep(0.35)
            self.mouse_click(px, py)
            self.guard.mark_committed("apply_panel_card:click_plus")
            clicked_plus = (round(px, 1), round(py, 1))
            try:
                self.guard.guarded_sleep(0.9)
                obs2 = self.observe(wid)
            except UserTouchYield as exc:
                self.guard.record_yield("apply_panel_card:post_commit_observe", str(exc))
                self.guard.wait_for_silence("apply_panel_card:post_commit_observe")
                obs2 = self.observe(wid)
                resumed_after_commit = True
            after_status = self.extract_status(wid, bounds, obs2["data"]["snapshot"], pane=pane)
            if (after_status["track_counts"] != before_status["track_counts"]
                    or after_status.get("total_progress") != before_status.get("total_progress")
                    or resumed_after_commit):
                break
        return after_status, clicked_plus, resumed_after_commit

    def apply_panel_card(
        self,
        tab: str,
        card_name: str,
        category: str | None = None,
        subcategory: str | None = None,
        search_query: str | None = None,
        pane: str = "auto",
    ) -> dict[str, Any]:
        """Switch to panel tab, search/locate card, enforce allow_paid safety, and add to timeline."""
        self._verified_live_selection = None
        if not card_name or not card_name.strip():
            raise ValueError("card_name is required")
        target_name = card_name.strip()

        if not self.cfg.allow_paid:
            cat_card = find_card_by_name(target_name, self.cfg)
            if cat_card and cat_card.get("entitlement") not in ("free", "free_verified", None, ""):
                raise ValueError(
                    f"Refusing non-free catalog card '{target_name}' (entitlement={cat_card.get('entitlement')}) while allow_paid=False"
                )

        def _prepare() -> tuple[dict[str, Any], str, dict[str, Any], dict[str, Any], bool, dict[str, Any]]:
            tab_info = self.switch_tab(tab)
            if category and subcategory:
                self.select_sub_tree(category, subcategory)
            elif category:
                self.select_tree(category)

            wid, bounds, snap, _ = self._ready_state()
            before_status = self.extract_status(wid, bounds, snap, pane=pane)
            nodes = list(walk_nodes(snap["tree"]))
            anchors = compute_layout_anchors(bounds, nodes, pane=pane)

            eff_query = target_name if search_query is None else search_query
            did_search = False
            if eff_query:
                did_search = self._search_in_panel(nodes, anchors, eff_query)
                if did_search:
                    obs = self.observe(wid)
                    nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
                    anchors = compute_layout_anchors(bounds, nodes, pane=pane)

            matches = self._find_candidate_cards(nodes, anchors, target_name)
            if not matches and did_search and search_query is None:
                matches = self._find_candidate_cards(nodes, anchors, "")
            if not matches:
                raise RuntimeError(
                    f"No safe panel card matched '{target_name}' under tab '{tab_info['tab']}' (did_search={did_search})"
                )

            card = matches[0]
            if not self.cfg.allow_paid:
                vip_hits = self._card_has_vip_marker(nodes, card)
                if vip_hits:
                    raise ValueError(
                        f"Refusing VIP/paid panel card '{target_name}' while allow_paid=False: {vip_hits}"
                    )
            return tab_info, wid, bounds, before_status, did_search, card

        tab_info, wid, bounds, before_status, did_search, card = run_with_idle_resume(
            "apply_panel_card:prepare",
            _prepare,
            guard=self.guard,
            idempotent=True,
        )
        self.guard.reset_commit_state()

        after_status, clicked_plus, resumed_after_commit = self._click_card_plus(
            wid, bounds, card, pane=pane, is_wide=card.get("width", 0) > 140
        )
        return {
            "tab": tab_info["tab"],
            "card_name": target_name,
            "category": category,
            "subcategory": subcategory,
            "did_search": did_search,
            "card_bounds": card,
            "clicked_plus": clicked_plus,
            "resumed_after_commit": resumed_after_commit,
            "timeline_mode": after_status["timeline_mode"],
            "before_counts": before_status["track_counts"],
            "after_counts": after_status["track_counts"],
            "after_progress": after_status["current_progress"],
        }

    def seek_tc(
        self,
        target_tc: str,
        fps: int = 30,
        keep_selection: bool = False,
        pane: str = "auto",
    ) -> dict[str, Any]:
        target_f = tc_to_frames(target_tc, fps=fps)
        wid, bounds, snap, _ = self._ready_state()
        before_status = self.extract_status(wid, bounds, snap, pane=pane)

        if not keep_selection:
            self.focus_timeline(wid, snap, bounds, pane=pane)
            self._run_ad("press", "--window-id", wid, "--headed", "escape")
            self.guard.guarded_sleep(0.15)
        else:
            self.raise_frontmost_window(self.cfg.app_name_zh)

        if target_f == 0:
            self._run_ad("press", "--window-id", wid, "--headed", "home")
            self.guard.guarded_sleep(0.3)

        steps_log: list[str] = []
        for _ in range(6):
            obs = self.observe(wid)
            st = self.extract_status(wid, bounds, obs["data"]["snapshot"], pane=pane)
            cur_tc = st["current_progress"] or "00:00:00:00"
            cur_f = tc_to_frames(cur_tc, fps=fps)
            diff = target_f - cur_f
            if diff == 0:
                break
            if not keep_selection and target_f < abs(diff) and cur_f > target_f * 2:
                self._run_ad("press", "--window-id", wid, "--headed", "home")
                self.guard.guarded_sleep(0.25)
                steps_log.append("home")
                continue
            big_steps = abs(diff) // 10
            small_steps = abs(diff) % 10
            big_key = "shift+right" if diff > 0 else "shift+left"
            small_key = "right" if diff > 0 else "left"
            if big_steps:
                self._press_key_repeat(wid, big_key, big_steps)
            if small_steps:
                self._press_key_repeat(wid, small_key, small_steps)
            self.guard.guarded_sleep(0.25)
            steps_log.append(f"{big_key}*{big_steps},{small_key}*{small_steps}")

        obs_end = self.observe(wid)
        end_st = self.extract_status(wid, bounds, obs_end["data"]["snapshot"], pane=pane)
        if end_st["playhead_x"] is None:
            fit_sc = resolve_shortcut("quicklyAdjustZoomFit", self.cfg)
            self._verified_live_selection = None
            self._run_ad("press", "--window-id", wid, "--headed", fit_sc["chord"])
            self.guard.guarded_sleep(0.25)
            obs_end = self.observe(wid)
            end_st = self.extract_status(wid, bounds, obs_end["data"]["snapshot"], pane=pane)
        end_tc = end_st["current_progress"] or "00:00:00:00"
        end_diff = target_f - tc_to_frames(end_tc, fps=fps)
        return {
            "target_tc": target_tc,
            "target_frames": target_f,
            "before_progress": before_status["current_progress"],
            "after_progress": end_tc,
            "frame_error": end_diff,
            "exact": abs(end_diff) <= 1,
            "steps": steps_log,
            "after_playhead_x": end_st["playhead_x"],
            "timeline_mode": end_st["timeline_mode"],
        }

    @staticmethod
    def _clip_is_selected(node: dict[str, Any]) -> bool:
        return _read_ax_bool_state({k: node[k] for k in ("selected", "states") if k in node}) is True

    @staticmethod
    def _selector_items(status: dict[str, Any], selector: dict[str, Any]) -> list[dict[str, Any]]:
        items = status.get("tracks", {}).get(selector.get("track_prefix", "MTLSVideoP"), [])
        name = selector.get("clip_name")
        if name is None:
            return items
        exact = [it for it in items if name in (it["name"], it["name"].split(":", 1)[-1])]
        return exact or [it for it in items if name in it["name"]]

    @staticmethod
    def _is_stateless_mtls_mode(status: dict[str, Any]) -> bool:
        clips = [it for items in status.get("tracks", {}).values() for it in items]
        return bool(clips) and all("ax_selected" in it and it["ax_selected"] is None for it in clips)

    @staticmethod
    def _inspector_matches_track(status: dict[str, Any], track_prefix: str) -> bool:
        names = [str(x.get("name") or "") for x in status.get("inspector_sample", [])]
        if "multiple_selection_properties" in names:
            return False
        if track_prefix.startswith("MTLSAudio"):
            return any(nm.startswith(("audio_", "video_audio")) for nm in names)
        if track_prefix.startswith(("MTLSText", "MTLSSubtitle")):
            return any(nm.startswith("text_") for nm in names)
        return any(nm.startswith("video_") for nm in names)

    def _selection_matches(self, status: dict[str, Any], selector: dict[str, Any] | None = None) -> bool:
        """Require explicit AX selection or a matching click-verified stateless selection."""
        if self._is_stateless_mtls_mode(status):
            live = self._verified_live_selection
            if not isinstance(live, dict):
                return False
            for key in ("window_id", "active_pane"):
                if live.get(key) is not None and status.get(key) is not None and live[key] != status[key]:
                    return False
            prefix = live.get("track_prefix")
            track_index = live.get("track_index")
            clip_name = live.get("clip_name")
            live_bounds = live.get("bounds")
            if (not isinstance(prefix, str) or not prefix
                    or not isinstance(track_index, int) or isinstance(track_index, bool)
                    or not isinstance(clip_name, str) or not clip_name
                    or not isinstance(live_bounds, dict)):
                return False
            if not self._inspector_matches_track(status, prefix):
                return False
            track_items = status.get("tracks", {}).get(prefix, [])
            if not 0 <= track_index < len(track_items):
                return False
            matched_obj = track_items[track_index]
            if matched_obj.get("name") != clip_name:
                return False
            current_bounds = matched_obj.get("bounds") or {}
            try:
                for key in ("x", "y", "width", "height"):
                    cached, current = float(live_bounds[key]), float(current_bounds[key])
                    if not (math.isfinite(cached) and math.isfinite(current)
                            and abs(cached - current) <= 2.0):
                        return False
            except (KeyError, TypeError, ValueError, OverflowError):
                return False
            if selector is None:
                return True
            if prefix != selector.get("track_prefix", "MTLSVideoP"):
                return False
            pool = self._selector_items(status, selector)
            index = selector.get("index")
            if index is None:
                return any(it is matched_obj for it in pool)
            return (isinstance(index, int) and not isinstance(index, bool)
                    and 0 <= index < len(pool) and pool[index] is matched_obj)
        if selector is None:
            return any(self._clip_is_selected(it)
                       for items in status.get("tracks", {}).values() for it in items)
        pool = self._selector_items(status, selector)
        index = selector.get("index", 0)
        if index is None:
            return any(self._clip_is_selected(it) for it in pool)
        return 0 <= index < len(pool) and self._clip_is_selected(pool[index])

    def _verify_stateless_cut_bounds(self, status: dict[str, Any], selector: dict[str, Any] | None) -> None:
        """Require a current verified target and a playhead within its exact bounds."""
        if status.get("playhead_x") is None:
            raise RuntimeError("Cannot verify cut position: playhead_x missing in stateless mode")
        if not self._selection_matches(status, selector):
            raise RuntimeError("Cut requires verified target clip selection")
        if selector is not None and selector.get("index") is not None:
            target = self._selector_items(status, selector)[selector["index"]]
        else:
            live = self._verified_live_selection
            target = status["tracks"][live["track_prefix"]][live["track_index"]]
        b = target["bounds"]
        if not float(b["x"]) <= float(status["playhead_x"]) <= float(b["x"]) + float(b["width"]):
            raise RuntimeError("Cut playhead lies outside the target clip")

    def _verify_cut_context(self, selector: dict[str, Any] | None, timecode: str | None,
                            fps: int, pane: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Converge selection and playhead together; each recovery can invalidate the other."""
        expected_tc = timecode
        for _ in range(5):
            wid, bounds, snap, _ = self._ready_state()
            status = self.extract_status(wid, bounds, snap, pane=pane)
            if not self._selection_matches(status, selector):
                if selector is None:
                    raise RuntimeError("Cut requires verified target clip selection")
                if expected_tc is None:
                    expected_tc = _parse_valid_tc(status.get("current_progress"), fps)
                    if expected_tc is None:
                        raise RuntimeError("Cannot preserve playhead: current_progress is unreadable")
                selected = self.select_clip(prefix=selector["track_prefix"],
                    index=selector.get("index") if selector.get("index") is not None else 0,
                    clip_name=selector.get("clip_name"), pane=pane)
                if not selected.get("selected_verified"):
                    raise RuntimeError("Target clip selection could not be verified before cut")
                continue
            if expected_tc is not None and _parse_valid_tc(status.get("current_progress"), fps) != expected_tc:
                result = self.seek_tc(expected_tc, fps=fps, keep_selection=True, pane=pane)
                if result.get("exact") is False:
                    raise RuntimeError(f"Cut seek did not reach {expected_tc}")
                continue
            if self._is_stateless_mtls_mode(status):
                self._verify_stateless_cut_bounds(status, selector)
            return wid, bounds, status
        raise RuntimeError("Clip selection and playhead could not be verified together before cut")

    def select_clip(self, prefix: str = "MTLSVideoP", index: int = 0, clip_name: str | None = None, pane: str = "auto") -> dict[str, Any]:
        compile_plan([{"op": "select_clip", "prefix": prefix, "index": index,
            **({"clip_name": clip_name} if clip_name is not None else {}), "pane": pane}], self.cfg)
        selector = {"track_prefix": prefix, "clip_name": clip_name, "index": index}
        wid, bounds, snap, _ = self._ready_state()
        st = self.extract_status(wid, bounds, snap, pane=pane)
        nodes = list(walk_nodes(snap["tree"]))
        anchors = compute_layout_anchors(bounds, nodes, pane=pane)
        active_root = anchors["active_root"]
        tl_top = float(active_root["y"]) if active_root else float(anchors["timeline_top_y"])
        tl_sbs = sorted(
            [
                n
                for n in nodes
                if n.get("role") == "scrollbar"
                and (n.get("bounds") or {}).get("y", 0) >= tl_top
                and (n.get("bounds") or {}).get("height", 0) >= 100
                and anchors["pane_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= anchors["pane_max_x"]
            ],
            key=lambda n: float(n["bounds"].get("height", 0.0)),
            reverse=True,
        )
        vp_top = float(tl_sbs[0]["bounds"]["y"]) if tl_sbs else tl_top + 36.0
        vp_bot = (
            (vp_top + float(tl_sbs[0]["bounds"]["height"]))
            if tl_sbs
            else float(bounds.get("y", 0.0)) + float(bounds.get("height", 900.0)) - 20.0
        )

        items = st["tracks"].get(prefix, [])
        visible_items = [
            it
            for it in items
            if float(it["bounds"].get("y", 0.0)) + float(it["bounds"].get("height", 0.0)) > vp_top + 4.0
            and float(it["bounds"].get("y", 0.0)) < vp_bot - 4.0
        ]
        if clip_name is not None:
            exact = [it for it in items if clip_name in (it["name"], it["name"].split(":", 1)[-1])]
            pool = exact or [it for it in items if clip_name in it["name"]]
            if not pool:
                raise RuntimeError(f"Clip {clip_name!r} not found on {prefix}; visible clips: {[it['name'] for it in visible_items]}")
        else:
            pool = items
        if index < 0 or index >= len(pool):
            raise RuntimeError(f"Track {prefix}[{index}] out of range (len={len(pool)})")
        target = pool[index]
        b = target["bounds"]
        if tl_sbs and float(b.get("y", 0.0)) + float(b.get("height", 0.0)) <= vp_top + 4.0:
            sb = tl_sbs[0]["bounds"]
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(float(sb["x"]) + float(sb["width"]) / 2.0, vp_top + 10.0)
            self.guard.guarded_sleep(0.35)
            snap = self.observe(wid)["data"]["snapshot"]
            st = self.extract_status(wid, bounds, snap, pane=pane)
            items = st["tracks"].get(prefix, [])
            refreshed = self._selector_items(st, selector)
            if index >= len(refreshed):
                raise RuntimeError("Target clip disappeared while scrolling")
            target = refreshed[index]
            b = target["bounds"]

        if active_root:
            min_x = float(active_root["x"]) + 20.0
            max_x = float(active_root["x"]) + float(active_root["width"]) - 20.0
        else:
            min_x = float(bounds["x"]) + 100.0
            max_x = float(bounds["x"]) + float(bounds["width"]) - 20.0
        vis_x0 = max(min_x, float(b["x"]))
        vis_x1 = min(max_x, float(b["x"]) + float(b["width"]))
        if vis_x1 <= vis_x0:
            raise RuntimeError("Target clip is offscreen horizontally; cannot verify selection without scrolling and re-measurement")
        cx = int(round((vis_x0 + vis_x1) / 2.0))
        vis_y0 = max(vp_top + 4.0, float(b["y"]))
        vis_y1 = min(vp_bot - 4.0, float(b["y"]) + float(b["height"]))
        if vis_y1 <= vis_y0:
            raise RuntimeError("Target clip is offscreen vertically; selection cannot be verified")
        cy = int(round((vis_y0 + vis_y1) / 2.0))

        self.raise_frontmost_window(self.cfg.app_name_zh)
        stateless = self._is_stateless_mtls_mode(st)
        self._verified_live_selection = None
        if stateless or any(
            (x.get("name") or "") == "multiple_selection_properties"
            for x in st.get("inspector_sample", [])
        ):
            self._run_ad("press", "--window-id", wid, "--headed", "escape")
            self.guard.guarded_sleep(0.12 if stateless else 0.15)
        self.mouse_click(cx, cy)
        self.guard.guarded_sleep(0.35)
        obs2 = self.observe(wid)
        st2 = self.extract_status(wid, bounds, obs2["data"]["snapshot"], pane=pane)
        if self._is_stateless_mtls_mode(st2):
            pool2 = self._selector_items(st2, selector)
            verified = (0 <= index < len(pool2) and pool2[index]["name"] == target["name"]
                        and self._inspector_matches_track(st2, prefix))
            if verified:
                matched_obj = pool2[index]
                track_index = next(i for i, it in enumerate(st2["tracks"][prefix]) if it is matched_obj)
                self._verified_live_selection = {"window_id": wid, "active_pane": st2.get("active_pane"),
                    "track_prefix": prefix, "clip_name": target["name"], "track_index": track_index,
                    "bounds": dict(matched_obj.get("bounds") or {})}
                verified = self._selection_matches(st2, selector)
                if not verified:
                    self._verified_live_selection = None
        else:
            verified = self._selection_matches(st2, selector)
        if verified:
            self._last_selected_clip = (prefix, index)
            self._last_selected_clip_name = target["name"]
            self._last_selected_selector = dict(selector)
        else:
            self._last_selected_clip = None
            self._last_selected_clip_name = None
            self._last_selected_selector = None
        return {
            "selected": target["name"],
            "matched_clip_name": target["name"],
            "selected_verified": verified,
            "clicked": [cx, cy],
            "timeline_mode": st2["timeline_mode"],
            "current_progress": st2["current_progress"],
            "inspector_sample": [x["name"] for x in st2["inspector_sample"][:10]],
        }

    def run_shortcut(self, command: str, keep_selection: bool = True, pane: str = "auto", verify_track_delta: str | bool | None = None) -> dict[str, Any]:
        compile_plan([{"op": "shortcut", "command": command, "keep_selection": keep_selection,
            "pane": pane, **({"verify_track_delta": verify_track_delta} if verify_track_delta is not None and verify_track_delta is not True else {})}], self.cfg)
        shortcut = resolve_shortcut(command, self.cfg)
        command_id = shortcut["command_id"]
        app_command = command_id in {"newProject", "returnDraftPage"}
        if app_command:
            self._verified_live_selection = None
            self._ready_cache = None
            self._last_selected_selector = None
            self._last_selected_clip = None
            wid, bounds = self.get_main_window()
            snap = self.observe(wid)["data"]["snapshot"]
            if self.get_blocking_modals_ax() or any(n.get("role") in ("dialog", "sheet") for n in walk_nodes(snap["tree"])):
                raise RuntimeError("Blocking modal before app shortcut")
        else:
            wid, bounds, snap, _ = self._ready_state(fast=True)
        before = (self.extract_status(wid, bounds, snap, pane=pane) if not app_command else
                  {"track_counts": {}})
        if command_id in ("cutoff", "batchCut"):
            context = getattr(self, "_compiled_cut_context", None)
            if context:
                selector, target_tc, fps = context
                wid, bounds, before = self._verify_cut_context(selector, target_tc, fps, pane)
            else:
                selector = ({"track_prefix": verify_track_delta, "clip_name": None, "index": None}
                            if isinstance(verify_track_delta, str) else None)
                if not self._selection_matches(before, selector):
                    raise RuntimeError("Cut requires verified target clip selection")
                if self._is_stateless_mtls_mode(before):
                    self._verify_stateless_cut_bounds(before, selector)
            # Timeline focusing would deselect the verified target.
            keep_selection = True
        if not keep_selection and not app_command:
            self.focus_timeline(wid, snap, bounds, pane=pane)
        if command_id in ("nextCutPoint", "prevCutPoint") and not keep_selection:
            self._run_ad("press", "--window-id", wid, "--headed", "escape")
        try:
            response = self._run_ad("press", "--window-id", wid, "--headed", shortcut["chord"])
        finally:
            if command_id in {
                "cutoff", "batchCut", "cut", "del", "cutLeft", "cutRight", "paste", "undo", "redo",
                "divideSpeedSegment", "subtitleSplit", "subtitleNewLine", "toggleVideoAudio", "freeze",
                "segmentCombination", "segmentRemoveCombination", "segmentMakeGroup", "segmentRemoveGroup",
                "segmentTrimGap", "trimClip", "replaceFragment", "cutClipBySceneEditDetection",
                "precompileCombination", "segmentCombinationBack", "newMultiCameraSegment", "breakUpTextTemplate",
                "quicklyAdjustZoomFit", "zoomIn", "zoomOut",
            }:
                self._verified_live_selection = None
        if response.get("ok", True) is False:
            raise RuntimeError(f"Shortcut {command_id} returned ok=False")
        self.guard.guarded_sleep(0.25)
        after = (self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
                 if not app_command else {"track_counts": {}})
        before_counts, after_counts = before["track_counts"], after["track_counts"]
        track = None
        if verify_track_delta or command_id in ("cutoff", "batchCut"):
            total_delta = sum(after_counts.values()) - sum(before_counts.values())
            if command_id == "batchCut":
                increased = total_delta > 0 or any(v > before_counts.get(k, 0) for k, v in after_counts.items())
            else:
                track = verify_track_delta if isinstance(verify_track_delta, str) else None
                if track is None:
                    selected_tracks = [k for k, items in before.get("tracks", {}).items()
                                       if any(self._clip_is_selected(it) for it in items)]
                    if len(selected_tracks) == 1:
                        track = selected_tracks[0]
                    else:
                        selector = getattr(self, "_last_selected_selector", None)
                        selected = getattr(self, "_last_selected_clip", None)
                        track = ((selector or {}).get("track_prefix") or
                                 (selected[0] if selected else None) or "MTLSVideoP")
                increased = after_counts.get(track, 0) > before_counts.get(track, 0)
            if not increased:
                raise RuntimeError("Timeline cut command did not split any clip (clip count unchanged)")
        return {
            **shortcut, "cmd": command, "key": shortcut["chord"],
            "requested_mode": "shortcut", "actual_mode": "shortcut",
            "fallback_reason": None, "exception_summary": None,
            "keep_selection": keep_selection,
            "timeline_mode": after.get("timeline_mode"),
            "before_progress": before.get("current_progress"),
            "after_progress": after.get("current_progress"),
            "before_playhead_x": before.get("playhead_x"),
            "after_playhead_x": after.get("playhead_x"),
            "before_counts": before_counts, "after_counts": after_counts,
            "verified_track_prefix": track,
        }

    def timeline_cmd(self, cmd: str, keep_selection: bool | None = None, pane: str = "auto") -> dict[str, Any]:
        command_id = resolve_shortcut(cmd, self.cfg)["command_id"]
        if keep_selection is None:
            keep_selection = command_id not in GLOBAL_COMMANDS
        result = self.run_shortcut(cmd, keep_selection=keep_selection, pane=pane)
        if command_id in ("cutoff", "batchCut") and sum(result["after_counts"].values()) <= sum(result["before_counts"].values()):
            raise RuntimeError("Timeline cut command did not split any clip (clip count unchanged)")
        return result

    def cut_clip(self, timecode: str | None = None, clip_name: str | None = None, index: int = 0, track_prefix: str = "MTLSVideoP", batch: bool = False, fps: int = 30, pane: str = "auto") -> dict[str, Any]:
        compile_plan([{"op": "cut", "index": index, "track_prefix": track_prefix,
            "batch": batch, "fps": fps, "pane": pane,
            **({"timecode": timecode} if timecode is not None else {}),
            **({"clip_name": clip_name} if clip_name is not None else {})}], self.cfg)
        selector = {"track_prefix": track_prefix, "clip_name": clip_name, "index": index}
        state = self._ready_state(fast=True)
        pre_status = self.extract_status(state[0], state[1], state[2], pane=pane) if timecode is None else {}
        target_tc = timecode if timecode is not None else _parse_valid_tc(pre_status.get("current_progress"), fps)
        if timecode is None and target_tc is None:
            raise RuntimeError("Cannot preserve playhead: current_progress is unreadable")
        with self._reuse_ready(state):
            init_st = pre_status if pre_status else self.extract_status(state[0], state[1], state[2], pane=pane)
            if self._is_stateless_mtls_mode(init_st) and init_st.get("playhead_x") is None:
                fit_sc = resolve_shortcut("quicklyAdjustZoomFit", self.cfg)
                self._verified_live_selection = None
                self._run_ad("press", "--window-id", state[0], "--headed", fit_sc["chord"])
                self.guard.guarded_sleep(0.25)
                state = (state[0], state[1], self.observe(state[0])["data"]["snapshot"], state[3])
                self._ready_cache["state"] = state
            selected = self.select_clip(prefix=track_prefix, index=index, clip_name=clip_name, pane=pane)
            if not selected.get("selected_verified"):
                raise RuntimeError("Target clip selection could not be verified before cut")
            wid, bounds, status = self._verify_cut_context(selector, target_tc, fps, pane)
            before_counts = status["track_counts"]
            shortcut = resolve_shortcut("batchCut" if batch else "cutoff", self.cfg)
            try:
                response = self._run_ad("press", "--window-id", wid, "--headed", shortcut["chord"])
            finally:
                self._verified_live_selection = None
            if response.get("ok", True) is False:
                raise RuntimeError("Cut shortcut returned ok=False")
            self.guard.guarded_sleep(0.25)
            after_counts = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)["track_counts"]
            success = (sum(after_counts.values()) > sum(before_counts.values()) if batch else
                       after_counts.get(track_prefix, 0) >= before_counts.get(track_prefix, 0) + 1)
            if not success:
                raise RuntimeError("Timeline cut command did not split any clip (clip count unchanged)")
            return {"selected": selected.get("matched_clip_name") or selected["selected"],
                    "selector": selector, "selected_verified": True, "key": shortcut["chord"],
                    "before_counts": before_counts, "after_counts": after_counts}

    def execute_compiled_plan(self, ops: list[dict[str, Any]], pane: str = "auto", strict_shortcuts: bool = False) -> dict[str, Any]:
        from .fcpxml_builder import build_fcpxml

        if pane not in ("auto", "left", "right") or not isinstance(pane, str):
            raise ValueError("pane must be auto, left, or right")
        if type(strict_shortcuts) is not bool:
            raise ValueError("strict_shortcuts must be a boolean")
        # Validate the entire source plan before readiness, files, or any GUI action.
        plan = compile_plan(ops, self.cfg, verify_media=True)
        reports: list[dict[str, Any]] = []
        previous_strict = getattr(self, "_strict_shortcuts", False)
        self._strict_shortcuts = strict_shortcuts
        selector = None
        seek_target = None
        seek_fps = 30
        try:
            with ExitStack() as ready_scopes:
                for step in plan["steps"]:
                    op, args = step["op"], dict(step["args"])
                    step_pane = args.pop("pane", pane)
                    post = step["post_check"]
                    self._shortcut_route = None
                    result: dict[str, Any] = {}
                    try:
                        if step["readiness"] == "editor":
                            state = self._ready_state(fast=True)
                            if getattr(self, "_ready_cache", None) is None:
                                ready_scopes.enter_context(self._reuse_ready(state))
                        elif step["readiness"] == "app":
                            self._verified_live_selection = None
                            self._ready_cache = None
                        if op == "select_clip":
                            selector = {"track_prefix": args.get("prefix", "MTLSVideoP"),
                                        "clip_name": args.get("clip_name"), "index": args.get("index", 0)}
                            if post.get("preserve_playhead"):
                                target_fps = post.get("fps", seek_fps)
                                if seek_target is None:
                                    raw_tc = self.extract_status(state[0], state[1], state[2], pane=step_pane).get("current_progress")
                                    valid_tc = _parse_valid_tc(raw_tc, target_fps)
                                else:
                                    valid_tc = _parse_valid_tc(seek_target, target_fps)
                                if valid_tc is None:
                                    raise RuntimeError("Cannot preserve playhead: current_progress is unreadable")
                                seek_target, seek_fps = valid_tc, target_fps
                            result = self.select_clip(**args, pane=step_pane)
                            if not result.get("selected_verified"):
                                raise RuntimeError("Compiled target clip selection could not be verified")
                        elif op == "seek":
                            if "timecode" in args:
                                args["target_tc"] = args.pop("timecode")
                            args["keep_selection"] = step["keep_selection"]
                            result = self.seek_tc(**args, pane=step_pane)
                            if result.get("exact") is False:
                                raise RuntimeError("Compiled seek did not reach requested timecode")
                            seek_target, seek_fps = args["target_tc"], args.get("fps", 30)
                        elif op in ("cut", "batch_cut", "next_cut", "prev_cut", "shortcut"):
                            command = args.get("command", step.get("custom1_command_id"))
                            command_id = resolve_shortcut(command, self.cfg)["command_id"]
                            if command_id in ("cutoff", "batchCut"):
                                if op in ("cut", "batch_cut") and any(
                                        name in args for name in ("clip_name", "index", "track_prefix")):
                                    selector = {"track_prefix": args.get("track_prefix", "MTLSVideoP"),
                                                "clip_name": args.get("clip_name"),
                                                "index": (args.get("index") if ("index" in args or "clip_name" in args) else None)}
                                target = args.get("timecode", seek_target)
                                if target is not None and _parse_valid_tc(target, args.get("fps", seek_fps)) is None:
                                    raise RuntimeError("Cannot cut: target timecode is invalid at requested fps")
                                self._verify_cut_context(selector, target, args.get("fps", seek_fps), step_pane)
                            self._compiled_cut_context = ((selector, args.get("timecode", seek_target), args.get("fps", seek_fps))
                                if command_id in ("cutoff", "batchCut") else None)
                            try:
                                result = self.run_shortcut(command, keep_selection=step["keep_selection"],
                                    pane=step_pane, verify_track_delta=(
                                        args.get("verify_track_delta") or (selector["track_prefix"] if selector else True)
                                        if "min_count_delta" in post or "any_track_delta" in post else None))
                            finally:
                                self._compiled_cut_context = None
                            if op in ("next_cut", "prev_cut") or (op == "shortcut" and command_id in {
                                "nextCutPoint", "prevCutPoint", "locateFirstFrame", "locateLastFrame",
                                "nextFrame", "prevFrame", "largeNextFrame", "largePreFrame",
                                "nextTimeMark", "prevTimeMark", "togglePlay", "speedPlayForward",
                                "speedPlayBackward", "speedPlayPause", "preview",
                            }):
                                seek_target = _parse_valid_tc(result.get("after_progress"), seek_fps)
                        elif op == "import_media":
                            result = self.import_media(**args, pane=step_pane)
                        elif op == "speed":
                            result = self.set_speed(**args, pane=step_pane)
                        elif op == "export":
                            result = self.export_blind(**args)
                        elif op == "return_home":
                            result = self.return_to_home(**args)
                        elif op == "build_fcpxml":
                            result = build_fcpxml(**args, cfg=self.cfg)
                        elif op == "import_fcpxml":
                            result = self.import_fcpxml(**args)
                        else:
                            method = {"transform": self.set_transform, "color": self.set_color_adjust,
                                      "audio": self.set_audio_inspector, "animation": self.set_clip_animation,
                                      "panel_card": self.apply_panel_card, "import_srt": self.import_srt,
                                      "style_subtitles": self.style_subtitles}[op]
                            result = method(**args, pane=step_pane)
                        if step["readiness"] == "app":
                            self._ready_cache = None
                            selector, seek_target = None, None
                            self._last_selected_selector = None
                            self._last_selected_clip = None
                        if isinstance(result, dict) and result.get("ok") is False:
                            raise RuntimeError(f"Compiled {op} failed: {result.get('reason', result.get('error', 'unknown'))}")
                        if post.get("selection_required") and op not in ("cut", "batch_cut"):
                            self._verify_cut_context(selector, seek_target if op == "seek" or post.get("preserve_playhead") else None, seek_fps, step_pane)
                        if "min_count_delta" in post or "any_track_delta" in post:
                            before, after = result.get("before_counts", {}), result.get("after_counts", {})
                            if "min_count_delta" in post:
                                track = post.get("track_prefix") or result.get("verified_track_prefix") or (selector["track_prefix"] if selector else None)
                                verified = track is not None and after.get(track, 0) - before.get(track, 0) >= post["min_count_delta"]
                            else:
                                verified = any(v - before.get(k, 0) >= post["any_track_delta"] for k, v in after.items())
                                verified = verified or sum(after.values()) > sum(before.values())
                            if not verified:
                                raise RuntimeError("Compiled cut post-check failed: clip count unchanged")
                        if post.get("export_verified") and not result.get("ok"):
                            raise RuntimeError("Compiled export has no verified artifact")
                        route = (getattr(self, "_shortcut_route", None) or {}) if step["mode"] == "shortcut" else {}
                        actual = route.get("actual_mode", result.get("actual_mode", step["mode"]))
                        reports.append({"index": step["index"], "op": op, "args": step["args"],
                            "mode": actual, "requested_mode": step["mode"], "actual_mode": actual,
                            "fallback_reason": route.get("fallback_reason", result.get("fallback_reason")),
                            "exception_summary": route.get("exception_summary", result.get("exception_summary")),
                            "display_key": step["display_key"], "ok": True, "post_check": post, "result": result})
                    except Exception as exc:
                        route = (getattr(self, "_shortcut_route", None) or {}) if step["mode"] == "shortcut" else {}
                        reports.append({"index": step["index"], "op": op, "args": step["args"],
                            "mode": route.get("actual_mode", "error"), "requested_mode": step["mode"],
                            "actual_mode": route.get("actual_mode", "error"),
                            "fallback_reason": route.get("fallback_reason"),
                            "exception_summary": route.get("exception_summary") or f"{type(exc).__name__}: {exc}",
                            "display_key": step["display_key"], "ok": False, "result": result, "error": str(exc)})
                        exc.partial_result = {"ok": False, "summary": plan["summary"], "steps": reports,
                                              "error": f"{type(exc).__name__}: {exc}"}
                        raise
        finally:
            self._strict_shortcuts = previous_strict
        return {"ok": True, "summary": plan["summary"], "steps": reports}

    def _find_focused_panel_node(
        self,
        tree: dict[str, Any],
        roles: tuple[str, ...] = ("textfield",),
        names: tuple[str, ...] | None = None,
        focused_only: bool = False,
    ) -> dict[str, Any] | None:
        cands = []
        for n in walk_nodes(tree):
            if n.get("role") not in roles or not n.get("ref_id"):
                continue
            if "disabled" in (n.get("states") or []):
                continue
            if names is not None and (n.get("name") or "") not in names:
                continue
            if focused_only and "focused" not in (n.get("states") or []):
                continue
            cands.append(n)
        return cands[0] if cands else None

    def _find_goto_textfield(self, tree: dict[str, Any]) -> dict[str, Any] | None:
        nodes = list(walk_nodes(tree))
        for n in nodes:
            if n.get("ref_id") and ((n.get("native_id") or {}).get("value") == "PathTextField"):
                return n

        def _walk_sheets(node: dict[str, Any], in_goto: bool = False) -> list[dict[str, Any]]:
            here_goto = in_goto or (
                node.get("role") == "sheet"
                or (node.get("native_id") or {}).get("value") == "GoToWindow"
            )
            found: list[dict[str, Any]] = []
            if here_goto and node.get("role") in ("textfield", "combobox") and node.get("ref_id"):
                found.append({k: v for k, v in node.items() if k != "children"})
            for ch in node.get("children", []):
                found.extend(_walk_sheets(ch, here_goto))
            return found

        sheet_tfs = _walk_sheets(tree)
        if sheet_tfs:
            return sheet_tfs[0]

        for n in nodes:
            if (
                n.get("role") in ("textfield", "combobox")
                and n.get("ref_id")
                and "focused" in (n.get("states") or [])
                and ((n.get("native_id") or {}).get("value") != "Search")
                and (n.get("bounds") or {}).get("y", 9999) < 340
            ):
                return n
        return None

    def _wait_goto_dismissed(self, retry_fn: Callable[[], None], *, mode_label: str) -> None:
        for attempt_ret in range(8):
            self.guard.guarded_sleep(0.12)
            cg_chk = self._find_open_panel_cgwindow()
            if getattr(self, "_cg_probe_ok", True) and not (cg_chk and cg_chk.get("goto_sheet")):
                break
            if attempt_ret == 2:
                retry_fn()
        else:
            raise RuntimeError(f"macOS NSOpenPanel GoTo sheet did not dismiss or probe failed ({mode_label})")

    def _drive_open_panel_with_path(self, file_path: pathlib.Path, trigger_fn: Callable[[], Any]) -> dict[str, Any]:
        resolved = file_path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"File not found: {resolved}")

        trigger_fn()
        open_win = None
        for i in range(40):
            wins = self.list_jy_windows()
            cands = [
                w
                for w in wins
                if w.get("title") == "打开"
                and (w.get("bounds") or {}).get("width", 0) > 100
                and (w.get("bounds") or {}).get("height", 0) > 100
            ]
            if cands:
                open_win = cands[0]
                break
            if i >= 0:
                cg = self._find_open_panel_cgwindow()
                if cg:
                    open_win = cg
                    break
            self.guard.guarded_sleep(0.12)
        if not open_win:
            raise RuntimeError("macOS NSOpenPanel ('打开') did not appear")

        b = open_win["bounds"]

        def _refresh_open_win() -> None:
            nonlocal open_win, b
            cur = self._get_open_panel_window()
            if cur:
                if cur.get("id") and not open_win.get("id"):
                    open_win = cur
                elif cur.get("goto_sheet"):
                    open_win = {**open_win, "goto_sheet": cur["goto_sheet"]}
                if (cur.get("bounds") or {}).get("width", 0) > 100:
                    b = cur["bounds"]

        def _snap_open_panel() -> dict[str, Any]:
            _refresh_open_win()
            if open_win and open_win.get("id"):
                r = self._run_ad(
                    "snapshot", "--window-id", open_win["id"], "--app", self.cfg.app_name_zh, "--include-bounds", check=False
                )
                if r.get("ok"):
                    return r
            return {"ok": False}

        cg_now = self._find_open_panel_cgwindow()
        gs = (cg_now or {}).get("goto_sheet") or open_win.get("goto_sheet")
        snap_pre = _snap_open_panel() if open_win.get("id") else {}
        tf = self._find_goto_textfield((snap_pre.get("data") or {}).get("tree") or {}) if snap_pre.get("ok") else None
        goto_already_open = bool(tf or gs)

        if not goto_already_open:
            # Activating the main app after GoTo opens steals XPC sheet focus.
            self._osascript(f'tell application "{self.cfg.process_name}" to activate', mutate=True)
            self.guard.guarded_sleep(0.12)
            for click_pt in (
                (b["x"] + b["width"] / 2.0, b["y"] + 18.0),
                (b["x"] + b["width"] * 0.6, b["y"] + b["height"] * 0.45),
            ):
                self.mouse_click(*click_pt)
                self.guard.guarded_sleep(0.2)
                self._osascript(
                    'tell application "System Events" to key code 5 using {command down, shift down}',
                    mutate=True,
                )
                for _ in range(6):
                    self.guard.guarded_sleep(0.12)
                    _refresh_open_win()
                    cg_now = self._find_open_panel_cgwindow()
                    gs = (cg_now or {}).get("goto_sheet") or open_win.get("goto_sheet")
                    if open_win.get("id"):
                        snap_go = _snap_open_panel()
                        if snap_go.get("ok"):
                            tf = self._find_goto_textfield((snap_go.get("data") or {}).get("tree") or {})
                    if tf or gs:
                        break
                if tf or gs:
                    break
            if tf or gs:
                self.guard.guarded_sleep(0.35)  # Let the newly opened sheet finish animating.

        if not tf:
            _refresh_open_win()
            if open_win.get("id"):
                snap_go2 = _snap_open_panel()
                if snap_go2.get("ok"):
                    tf = self._find_goto_textfield((snap_go2.get("data") or {}).get("tree") or {})

        set_method = "ax_set_value"
        if tf and tf.get("ref_id"):
            if tf.get("bounds"):
                self.mouse_click(*center_of(tf["bounds"]))
                self.guard.guarded_sleep(0.15)
            sv = self._run_ad("set-value", tf["ref_id"], str(resolved), check=False)
            if sv.get("ok"):
                self.guard.guarded_sleep(0.2)
                self._osascript(f'tell application "{self.cfg.process_name}" to activate', mutate=True)
                if tf.get("bounds"):
                    self.mouse_click(*center_of(tf["bounds"]))
                    self.guard.guarded_sleep(0.15)
                elif gs:
                    self.mouse_click(gs["x"] + 187.0, gs["y"] + 18.0)
                    self.guard.guarded_sleep(0.15)
                self._osascript('tell application "System Events" to key code 36', mutate=True)

                def _retry_ax_return() -> None:
                    if tf.get("bounds"):
                        self.mouse_click(*center_of(tf["bounds"]))
                    elif gs:
                        self.mouse_click(gs["x"] + 187.0, gs["y"] + 18.0)
                    self.guard.guarded_sleep(0.15)
                    self._osascript('tell application "System Events" to key code 36', mutate=True)

                self._wait_goto_dismissed(_retry_ax_return, mode_label=set_method)
            else:
                tf = None

        def _enter_path_with_hid() -> None:
            nonlocal gs, set_method
            set_method = "hid_unicode_fallback"
            if not gs:
                self._osascript(f'tell application "{self.cfg.process_name}" to activate', mutate=True)
                self.guard.guarded_sleep(0.2)
                self.mouse_click(b["x"] + b["width"] / 2.0, b["y"] + 18.0)
                self._osascript(
                    'tell application "System Events" to key code 5 using {command down, shift down}',
                    mutate=True,
                )
                for _ in range(6):
                    self.guard.guarded_sleep(0.12)
                    cur = self._get_open_panel_window()
                    gs = (cur or {}).get("goto_sheet")
                    if gs:
                        break
                if not gs:
                    raise RuntimeError("macOS NSOpenPanel GoTo sheet could not be opened; refusing to confirm the wrong folder")
                self.guard.guarded_sleep(0.45)  # Preserve XPC focus while the sheet animates.
            # XPC Powerbox ignores Cmd+A/Cmd+V. Select the whole line by mouse,
            # clear it explicitly, then post Unicode directly to the HID tap.
            self.mouse_click(gs["x"] + min(210.0, gs["width"] * 0.45), gs["y"] + 22.0, count=3)
            self.guard.guarded_sleep(0.15)
            self._osascript('tell application "System Events" to key code 51', mutate=True)
            self.guard.guarded_sleep(0.15)
            self._type_unicode_hid(str(resolved))
            self.guard.guarded_sleep(0.7)  # Let GoTo autocomplete settle before Return.
            self._osascript('tell application "System Events" to key code 36', mutate=True)

            def _retry_hid_return() -> None:
                self._osascript('tell application "System Events" to key code 36', mutate=True)

            self._wait_goto_dismissed(_retry_hid_return, mode_label=set_method)

        if not (tf and tf.get("ref_id")):
            _enter_path_with_hid()
        # Powerbox needs time to highlight the target and enable its Open button.
        self.guard.guarded_sleep(0.40)

        clicked_confirm = None

        def _confirm_open_panel_once() -> None:
            nonlocal clicked_confirm
            if open_win.get("id"):
                for _ in range(3):
                    snap_btn = _snap_open_panel()
                    if snap_btn.get("ok"):
                        tree2 = (snap_btn.get("data") or {}).get("tree") or {}
                        btn = self._find_focused_panel_node(tree2, ("button",), names=("导入", "打开"))
                        if not btn:
                            ok_cands = [
                                n
                                for n in walk_nodes(tree2)
                                if n.get("role") == "button"
                                and n.get("ref_id")
                                and ((n.get("native_id") or {}).get("value") == "OKButton")
                                and "disabled" not in (n.get("states") or [])
                            ]
                            btn = ok_cands[0] if ok_cands else None
                        if btn and btn.get("ref_id"):
                            self._run_ad("click", btn["ref_id"], check=False)
                            clicked_confirm = f"ax_click:{btn.get('name')}"
                            self.guard.guarded_sleep(0.65)
                            break
                    self.guard.guarded_sleep(0.3)

            cur_open = self._get_open_panel_window()
            if cur_open:
                cb = cur_open.get("bounds") or b
                if cb.get("width", 0) > 100 and cb.get("height", 0) > 100:
                    self.mouse_click(cb["x"] + cb["width"] - 60.0, cb["y"] + cb["height"] - 32.0)
                    clicked_confirm = clicked_confirm or "relative_ok_click"
                    self.guard.guarded_sleep(0.65)

            if self._get_open_panel_window():
                self._osascript('tell application "System Events" to key code 36', mutate=True)
                clicked_confirm = clicked_confirm or "key_return"
                self.guard.guarded_sleep(0.8)
            for _ in range(8):
                self.guard.guarded_sleep(0.3)
                cur_open = self._get_open_panel_window()
                if cur_open is None and getattr(self, "_cg_probe_ok", True):
                    return

        _confirm_open_panel_once()
        if self._get_open_panel_window():
            # Re-enter the exact path once if Powerbox ignored the first confirm.
            gs = None
            _enter_path_with_hid()
            self.guard.guarded_sleep(0.40)
            _confirm_open_panel_once()
        if self._get_open_panel_window():
            self.dismiss_open_panel()
            raise RuntimeError(
                f"macOS NSOpenPanel did not accept file selection for '{resolved.name}' (panel remained open after confirm)"
            )
        if not getattr(self, "_cg_probe_ok", True):
            raise RuntimeError("macOS NSOpenPanel confirmation probe failed")
        return {
            "imported_file": str(resolved),
            "filename": resolved.name,
            "goto_already_open": goto_already_open,
            "used_cgwindow_fallback": bool(open_win and not open_win.get("id")),
            "path_method": set_method,
            "confirm_method": clicked_confirm or "unknown",
        }

    def import_media(
        self, abs_path: str, add_to_timeline: bool = False, pane: str = "auto"
    ) -> dict[str, Any]:
        if add_to_timeline:
            self._verified_live_selection = None
        path = pathlib.Path(abs_path).expanduser().resolve()
        wid, bounds, snap, _ = self._ready_state(fast=True)
        st_before = self.extract_status(wid, bounds, snap, pane=pane)
        anchors = compute_layout_anchors(bounds, list(walk_nodes(snap["tree"])), pane=pane)

        encoded = urllib.parse.quote(path.name)

        def _find_media_card(nodes: list[dict[str, Any]], a: dict[str, Any]) -> dict[str, Any] | None:
            hits = [
                n
                for n in nodes
                if encoded in (n.get("name") or "")
                and (n.get("name") or "").startswith("material.library.item.")
                and (n.get("bounds") or {}).get("width", 0) >= 80
                and (n.get("bounds") or {}).get("x", 0) >= a["panel_min_x"]
            ]
            return hits[0] if hits else None

        found_card = _find_media_card(list(walk_nodes(snap["tree"])), anchors)
        if found_card:
            self._shortcut_route = {"requested_mode": "shortcut", "actual_mode": "already_in_library",
                                    "fallback_reason": None, "exception_summary": None}
            info: dict[str, Any] = {"imported_file": str(path), "filename": path.name, "already_in_library": True}
        else:
            import_btns = [
                n
                for n in walk_nodes(snap["tree"])
                if (n.get("name") or "") == "barImportViewBtn_"
                and (n.get("bounds") or {}).get("width", 0) >= 20
                and (n.get("bounds") or {}).get("x", 0) >= anchors["panel_min_x"] - 10
            ]

            def _trigger_media_open() -> None:
                self._try_shortcut(wid, "importMedia")
                self.guard.guarded_sleep(0.12)
                if not self._get_open_panel_window():
                    self._fallback_route("fallback_applescript", "Import shortcut did not open file panel")
                    self._osascript('tell application "System Events" to key code 34 using {command down}', mutate=True)
                    self.guard.guarded_sleep(0.12)
                if not self._get_open_panel_window() and import_btns:
                    self._fallback_route("fallback_ax", "Import triggers did not open file panel")
                    self.mouse_click(*center_of(import_btns[0]["bounds"]))

            info = self._drive_open_panel_with_path(path, _trigger_media_open)
            info["already_in_library"] = False
            deadline = time.monotonic() + 12.0
            switched = False
            while time.monotonic() < deadline:
                obs = self.observe(wid)
                obs_nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
                found_card = _find_media_card(obs_nodes, compute_layout_anchors(bounds, obs_nodes, pane=pane))
                if found_card:
                    break
                if not switched:
                    with self._reuse_ready((wid, bounds, snap, [])):
                        self.switch_tab("素材")
                    switched = True
                self.guard.guarded_sleep(0.12)

        if not found_card:
            raise RuntimeError(f"Imported media '{path.name}' not visible in root_素材 AX tree")

        result: dict[str, Any] = {
            **info,
            "media_card_bounds": found_card["bounds"],
            "added_to_timeline": False,
        }
        if add_to_timeline:
            self.guard.reset_commit_state()
            st_after, clicked_plus, resumed_after_commit = self._click_card_plus(
                wid, bounds, found_card["bounds"], pane=pane
            )
            if not (st_after["track_counts"] != st_before["track_counts"]
                    or st_after["total_progress"] != st_before["total_progress"]
                    or resumed_after_commit):
                raise RuntimeError("Media card click '+' did not change timeline track counts or duration")
            result["added_to_timeline"] = True
            result["clicked_plus"] = clicked_plus
            result["resumed_after_commit"] = resumed_after_commit
            result["before_counts"] = st_before["track_counts"]
            result["after_counts"] = st_after["track_counts"]
            result["total_progress"] = st_after["total_progress"]
        return self._route_result(result)

    def import_srt(self, abs_path: str, add_to_timeline: bool = False, pane: str = "auto") -> dict[str, Any]:
        if add_to_timeline:
            self._verified_live_selection = None
        state = self._ready_state(fast=True)
        with self._reuse_ready(state):
            return self._import_srt_ready(abs_path, add_to_timeline=add_to_timeline, pane=pane)

    def _import_srt_ready(
        self, abs_path: str, add_to_timeline: bool = False, pane: str = "auto"
    ) -> dict[str, Any]:
        path = pathlib.Path(abs_path).expanduser().resolve()

        def _find_srt_card(nodes: list[dict[str, Any]], a: dict[str, Any]) -> dict[str, Any] | None:
            hits = [
                n
                for n in nodes
                if (n.get("name") or "") in (f"EffectItemView:{path.name}", f"EffectItemView:{path.stem}")
                and a["panel_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= a["panel_max_x"]
                and a["panel_min_y"] <= (n.get("bounds") or {}).get("y", 0) <= a["panel_max_y"]
            ]
            return hits[0] if hits else None

        self.switch_tab("文本")
        self.select_tree("新建文本")
        wid, bounds, snap, _ = self._ready_state()
        st_before = self.extract_status(wid, bounds, snap, pane=pane)
        nodes0 = list(walk_nodes(snap["tree"]))
        found_card = _find_srt_card(nodes0, compute_layout_anchors(bounds, nodes0, pane=pane))

        if found_card:
            info: dict[str, Any] = {"imported_file": str(path), "filename": path.name, "already_in_library": True}
        else:
            tab_info = self.switch_tab("字幕")
            tree_names = {x["name"] for x in tab_info.get("tree_main", [])}
            if "新建字幕" in tree_names:
                self.select_tree("新建字幕")
            wid_sub, bounds_sub, snap_sub, _ = self._ready_state()
            sub_nodes = list(walk_nodes(snap_sub["tree"]))
            sub_anchors = compute_layout_anchors(bounds_sub, sub_nodes, pane=pane)
            def _collect_local_sub_btns(nodes_list: list[dict[str, Any]], anc: dict[str, Any]) -> list[dict[str, Any]]:
                hits = [
                    n
                    for n in nodes_list
                    if anc["panel_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= anc["panel_max_x"]
                    and anc["panel_min_y"] - 20 <= (n.get("bounds") or {}).get("y", 0) <= anc["panel_max_y"]
                    and (n.get("bounds") or {}).get("width", 0) >= 30
                    and (
                        (n.get("name") or "") == "automationlocalSubtitleButton"
                        or "localSubtitle" in (n.get("name") or "")
                        or "导入本地字幕" in ((n.get("name") or "") + (n.get("description") or "") + (n.get("value") or ""))
                        or "开始导入" in ((n.get("name") or "") + (n.get("description") or "") + (n.get("value") or ""))
                    )
                ]
                if not hits:
                    hits = [
                        n
                        for n in nodes_list
                        if n.get("role") == "button"
                        and (n.get("name") or "") == "automationbtn"
                        and anc["panel_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= anc["panel_max_x"]
                        and anc["panel_min_y"] - 20 <= (n.get("bounds") or {}).get("y", 0) <= anc["panel_max_y"]
                        and (n.get("bounds") or {}).get("width", 0) >= 30
                    ]
                    # On wide windows cards sit side-by-side (pick rightmost); on narrow windows cards wrap vertically (pick lower).
                    hits.sort(
                        key=lambda n: (
                            -round(float((n.get("bounds") or {}).get("y", 0)) / 40.0),
                            -float((n.get("bounds") or {}).get("x", 0)),
                        )
                    )
                else:
                    hits.sort(
                        key=lambda n: (
                            0 if (n.get("name") or "") == "automationlocalSubtitleButton" else 1,
                            0 if n.get("role") == "button" else 1,
                        )
                    )
                return hits

            btn_hits = _collect_local_sub_btns(sub_nodes, sub_anchors)
            for _ in range(3):
                if btn_hits:
                    break
                self.guard.guarded_sleep(0.5)
                wid_sub, bounds_sub, snap_sub, _ = self._ready_state()
                sub_nodes = list(walk_nodes(snap_sub["tree"]))
                if any((n.get("name") or "") == "VETreeMainCellItem:新建字幕" for n in sub_nodes):
                    self.select_tree("新建字幕")
                    wid_sub, bounds_sub, snap_sub, _ = self._ready_state()
                    sub_nodes = list(walk_nodes(snap_sub["tree"]))
                sub_anchors = compute_layout_anchors(bounds_sub, sub_nodes, pane=pane)
                btn_hits = _collect_local_sub_btns(sub_nodes, sub_anchors)
            if not btn_hits:
                raise RuntimeError("Local subtitle import button not found under root_字幕")
            bx, by = center_of(btn_hits[0]["bounds"])

            def _trigger_srt_open() -> None:
                self.raise_frontmost_window(self.cfg.app_name_zh)
                self.mouse_click(bx, by)
                self.guard.guarded_sleep(0.6)
                if self._get_open_panel_window():
                    return
                obs_srt = self.observe(wid_sub)
                nodes_srt = list(walk_nodes(obs_srt["data"]["snapshot"]["tree"]))
                a_srt = compute_layout_anchors(bounds_sub, nodes_srt, pane=pane)
                start_hits = [
                    n
                    for n in nodes_srt
                    if a_srt["panel_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= a_srt["panel_max_x"]
                    and a_srt["panel_min_y"] <= (n.get("bounds") or {}).get("y", 0) <= a_srt["panel_max_y"]
                    and (n.get("bounds") or {}).get("width", 0) >= 30
                    and (
                        "开始导入" in ((n.get("name") or "") + (n.get("description") or "") + (n.get("value") or ""))
                        or ((n.get("role") == "button") and "导入" in ((n.get("name") or "") + (n.get("description") or "") + (n.get("value") or "")))
                    )
                ]
                if start_hits:
                    start_hits.sort(
                        key=lambda n: (
                            0 if "开始导入" in ((n.get("name") or "") + (n.get("value") or "")) else 1,
                            0 if n.get("role") == "button" else 1,
                        )
                    )
                    sx, sy = center_of(start_hits[0]["bounds"])
                    self.mouse_click(sx, sy)

            info = self._drive_open_panel_with_path(path, _trigger_srt_open)
            info["already_in_library"] = False

            auto_added_to_timeline = False
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                obs = self.observe(wid)
                st_check = self.extract_status(wid, bounds, obs["data"]["snapshot"], pane=pane)
                if st_check["track_counts"].get("MTLSTextP", 0) > st_before["track_counts"].get("MTLSTextP", 0):
                    auto_added_to_timeline = True
                    break
                cur_nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
                found_card = _find_srt_card(cur_nodes, compute_layout_anchors(bounds, cur_nodes, pane=pane))
                if found_card:
                    break
                self.guard.guarded_sleep(0.5)

            if not found_card and not auto_added_to_timeline:
                self.switch_tab("文本")
                self.select_tree("新建文本")
                wid, bounds, _, _ = self._ready_state()
                deadline2 = time.monotonic() + 8.0
                while time.monotonic() < deadline2:
                    obs = self.observe(wid)
                    st_check = self.extract_status(wid, bounds, obs["data"]["snapshot"], pane=pane)
                    if st_check["track_counts"].get("MTLSTextP", 0) > st_before["track_counts"].get("MTLSTextP", 0):
                        auto_added_to_timeline = True
                        break
                    cur_nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
                    found_card = _find_srt_card(cur_nodes, compute_layout_anchors(bounds, cur_nodes, pane=pane))
                    if found_card:
                        break
                    self.guard.guarded_sleep(0.5)

            if auto_added_to_timeline and not found_card:
                st_after = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
                return {
                    **info,
                    "srt_card_name": None,
                    "srt_card_bounds": None,
                    "added_to_timeline": True,
                    "auto_added_directly": True,
                    "clicked_plus": None,
                    "before_counts": st_before["track_counts"],
                    "after_counts": st_after["track_counts"],
                }

        if not found_card:
            raise RuntimeError(f"Imported SRT '{path.name}' not visible under 文本/新建文本 -> 本地字幕 AX tree")

        result: dict[str, Any] = {
            **info,
            "srt_card_name": found_card["name"],
            "srt_card_bounds": found_card["bounds"],
            "added_to_timeline": False,
        }
        if add_to_timeline:
            self.guard.reset_commit_state()
            st_after, clicked_plus, resumed_after_commit = self._click_card_plus(
                wid, bounds, found_card["bounds"], pane=pane
            )
            result["added_to_timeline"] = True
            result["clicked_plus"] = clicked_plus
            result["resumed_after_commit"] = resumed_after_commit
            result["before_counts"] = st_before["track_counts"]
            result["after_counts"] = st_after["track_counts"]
        return result

    def edit_subtitle(self, index: int, text: str, pane: str = "auto") -> dict[str, Any]:
        sel = self.select_clip("MTLSTextP", index=index, pane=pane)
        wid, bounds, _, _ = self._ready_state()
        obs = self.observe(wid)
        nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
        anchors = compute_layout_anchors(bounds, nodes, pane=pane)
        tfs = [
            n
            for n in nodes
            if n.get("role") == "textfield"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
            and (n.get("bounds") or {}).get("y", 0) <= anchors["inspector_max_y"]
        ]
        if not tfs:
            raise RuntimeError("No right-inspector textfield found after selecting MTLSTextP")
        tfs.sort(key=lambda n: 0 if n.get("name") == "automationtextArea" else 1)
        tf = tfs[0]
        cx, cy = center_of(tf["bounds"])
        self.raise_frontmost_window(self.cfg.app_name_zh)
        with clipboard_guard(text):
            self.mouse_click(cx, cy)
            self.guard.guarded_sleep(0.2)
            self._paste_and_commit(commit_return=False)
        self.guard.guarded_sleep(0.35)
        obs2 = self.observe(wid)
        nodes2 = list(walk_nodes(obs2["data"]["snapshot"]["tree"]))
        anchors2 = compute_layout_anchors(bounds, nodes2, pane=pane)
        tfs2 = [
            n
            for n in nodes2
            if n.get("role") == "textfield"
            and (n.get("bounds") or {}).get("x", 0) >= anchors2["inspector_min_x"]
            and (n.get("bounds") or {}).get("y", 0) <= anchors2["inspector_max_y"]
        ]
        tfs2.sort(key=lambda n: 0 if n.get("name") == "automationtextArea" else 1)
        new_val = tfs2[0].get("value") if tfs2 else None
        return {
            "index": index,
            "selected_clip": sel["selected"],
            "target_text": text,
            "observed_value": new_val,
            "matched": new_val == text,
        }

    _INSPECTOR_TAB_EXPECTED_MARKERS: dict[str, tuple[str, ...]] = {
        "video_animation": ("automation_VESettingPanelSubTabControl:in", "VESettingPanelSubTabControl:入场"),
        "video_screen": ("automation_VESettingPanelSubTabControl:keying", "automationtransformGroup"),
        "video_adjust": (
            "automation_VESettingPanelSubTabControl:hsl",
            "automationcolorCorrectSettingPanelSettingGroup",
            "automationpanelSettingGroup1",
        ),
        "text_text": ("TextEditSettingPanelFont",),
    }

    def _select_inspector_tab(
        self,
        wid: str,
        bounds: dict[str, Any],
        tab_names: tuple[str, ...],
        subtab_name: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        anchors: dict[str, Any] = {}
        chosen_tab = ""
        verified = False
        wx = float(bounds.get("x", 0.0))
        ww = max(800.0, float(bounds.get("width", 1440.0)))

        for attempt in range(3):
            obs = self.observe(wid)
            nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
            anchors = compute_layout_anchors(bounds, nodes)
            min_tab_x = max(wx + ww * 0.55, float(anchors["inspector_min_x"]) - 35.0)
            chosen_tab = ""
            chosen_bounds: dict[str, Any] | None = None
            for tn in tab_names:
                hits = [
                    n
                    for n in nodes
                    if (n.get("name") or "") == tn
                    and (n.get("bounds") or {}).get("x", 0) >= min_tab_x
                    and anchors["inspector_tab_y_min"] <= (n.get("bounds") or {}).get("y", 0) <= anchors["inspector_tab_y_max"]
                    and (n.get("bounds") or {}).get("width", 0) > 0
                ]
                if hits:
                    chosen_tab = tn
                    chosen_bounds = hits[0]["bounds"]
                    break
            if not chosen_tab or chosen_bounds is None:
                if attempt == 0:
                    raise RuntimeError(f"Inspector tab {tab_names} not found; ensure a clip is selected on timeline")
                break

            vis_x0 = max(float(chosen_bounds["x"]) + 6.0, wx + ww * 0.65)
            vis_x1 = min(float(chosen_bounds["x"]) + float(chosen_bounds["width"]) - 6.0, wx + ww - 28.0)
            if vis_x1 > vis_x0:
                tx = int(round((vis_x0 + vis_x1) / 2.0))
                ty = int(round(float(chosen_bounds["y"]) + float(chosen_bounds["height"]) / 2.0))
            else:
                tx, ty = center_of(chosen_bounds)

            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(tx, ty)
            self.guard.guarded_sleep(0.45)

            obs = self.observe(wid)
            nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
            anchors = compute_layout_anchors(bounds, nodes)
            markers = self._INSPECTOR_TAB_EXPECTED_MARKERS.get(chosen_tab, ())
            insp_names = {
                str(n.get("name") or "")
                for n in nodes
                if (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"] - 20.0
            }
            if markers:
                if any(m in insp_names for m in markers):
                    verified = True
                    break
            elif subtab_name and subtab_name != "基础":
                if f"VESettingPanelSubTabControl:{subtab_name}" in insp_names:
                    verified = True
                    break
            else:
                verified = True
                break

        if not chosen_tab or not verified:
            raise RuntimeError(
                f"Inspector tab {tab_names} failed verification after clicking (expected controls did not activate)"
            )

        if subtab_name:
            sub_hits = [
                n
                for n in nodes
                if (n.get("name") or "") == f"VESettingPanelSubTabControl:{subtab_name}"
                and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"] - 20.0
                and (n.get("bounds") or {}).get("width", 0) > 10
            ]
            if sub_hits:
                sx, sy = center_of(sub_hits[0]["bounds"])
                self.mouse_click(sx, sy)
                self.guard.guarded_sleep(0.4)
                obs = self.observe(wid)
                nodes = list(walk_nodes(obs["data"]["snapshot"]["tree"]))
                anchors = compute_layout_anchors(bounds, nodes)
        return chosen_tab, nodes, anchors

    def set_clip_animation(
        self,
        category: str = "入场",
        card_name: str = "",
        duration_s: float | None = None,
        pane: str = "auto",
    ) -> dict[str, Any]:
        """Apply an inspector animation, checking entitlement before the card click."""
        cat = category.strip()
        target_name = card_name.strip()
        if cat not in ("入场", "出场", "组合"):
            raise ValueError("category must be 入场, 出场, or 组合")
        if not target_name:
            raise ValueError("card_name is required")
        if duration_s is not None:
            duration_s = float(duration_s)
            if not math.isfinite(duration_s) or duration_s <= 0:
                raise ValueError("duration_s must be a positive finite number")
        if not self.cfg.allow_paid:
            catalog_card = find_card_by_name(target_name, self.cfg)
            if catalog_card and catalog_card.get("entitlement") not in ("free", "free_verified", None, ""):
                raise ValueError(
                    f"Refusing non-free catalog card '{target_name}' (entitlement={catalog_card.get('entitlement')}) while allow_paid=False"
                )

        def _overlaps(a: dict[str, Any], b: dict[str, Any]) -> bool:
            return (
                a.get("x", 0) < b["x"] + b["width"]
                and a.get("x", 0) + a.get("width", 0) > b["x"]
                and a.get("y", 0) < b["y"] + b["height"]
                and a.get("y", 0) + a.get("height", 0) > b["y"]
            )

        def _prepare():
            wid, bounds, snap, _ = self._ready_state()
            st0 = self.extract_status(wid, bounds, snap, pane=pane)
            if not any(str(n.get("name") or "").startswith("video_") for n in st0.get("inspector_sample", [])):
                self.select_clip("MTLSVideoP", 0, pane=pane)
            chosen_tab, nodes, anchors = self._select_inspector_tab(
                wid, bounds, ("video_animation",), subtab_name=cat
            )
            if not any(
                n.get("name") == f"VESettingPanelSubTabControl:{cat}"
                and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"] - 30
                for n in nodes
            ):
                raise RuntimeError(f"Animation subtab '{cat}' not found under video_animation")

            def _find_card(items):
                for name in (f"OnlineResourceInfoView:{target_name}", f"OnlineResourceInfoViewTitle:{target_name}"):
                    for n in items:
                        b = n.get("bounds") or {}
                        if (
                            n.get("name") == name
                            and b.get("x", 0) >= anchors["inspector_min_x"] - 30
                            and b.get("y", 0) < anchors["timeline_top_y"]
                            and b.get("width", 0) > 0 and b.get("height", 0) > 0
                        ):
                            return n
                return None

            card = _find_card(nodes)
            scrollbars = [
                n for n in nodes if n.get("role") == "scrollbar"
                and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
                and (n.get("bounds") or {}).get("y", 0) < anchors["timeline_top_y"] - 20
                and (n.get("bounds") or {}).get("height", 0) > 100
            ]
            visible = card is not None
            if card and scrollbars:
                sb, cb = scrollbars[0]["bounds"], card["bounds"]
                visible = cb["y"] >= sb["y"] + 10 and cb["y"] + cb["height"] <= sb["y"] + sb["height"] - 10
            if scrollbars and not visible:
                card, nodes = self._scroll_inspector_node_into_view(wid, bounds, _find_card, pane=pane)
            if not card:
                raise RuntimeError(f"Animation card '{target_name}' not found under video_animation/{cat}")
            card_bounds = card["bounds"]
            if not self.cfg.allow_paid:
                vip_hits = self._card_has_vip_marker(nodes, card_bounds)
                for n in nodes:
                    if n is card or (
                        str(n.get("name") or "").startswith("OnlineResourceInfoViewTitle:")
                        and _overlaps(n.get("bounds") or {}, card_bounds)
                    ):
                        blob = " ".join(str(n.get(k) or "") for k in ("name", "description", "value")).lower()
                        vip_hits.extend(m for m in self.vip_markers if m.lower() in blob)
                if vip_hits:
                    raise ValueError(f"Refusing VIP/paid animation card '{target_name}' while allow_paid=False: {vip_hits}")
            downloading = any(
                n.get("name") == "OnlineResourceInfoViewDownloadBtn"
                and _overlaps(n.get("bounds") or {}, card_bounds) for n in nodes
            )
            return wid, bounds, chosen_tab, nodes, anchors, card_bounds, downloading

        wid, bounds, chosen_tab, before_nodes, anchors, card_bounds, downloading = run_with_idle_resume(
            "set_clip_animation:prepare", _prepare, guard=self.guard, idempotent=True
        )
        self.guard.reset_commit_state()
        self.raise_frontmost_window(self.cfg.app_name_zh)
        self.mouse_click(*center_of(card_bounds))
        self.guard.mark_committed("set_clip_animation:click_card")
        self.guard.guarded_sleep(0.8)
        obs_after = self.observe(wid)
        nodes_after = list(walk_nodes(obs_after["data"]["snapshot"]["tree"]))
        for attempt in range(4 if downloading else 1):
            modals = self.get_blocking_modals_ax()
            modal_blob = json.dumps(modals, ensure_ascii=False).lower()
            if modals and (not self.cfg.allow_paid or any(m.lower() in modal_blob for m in self.vip_markers)):
                self.dismiss_blocking_modals()
                raise ValueError(f"Animation '{target_name}' opened a blocked or paid dialog")
            pending = any(
                n.get("name") == "OnlineResourceInfoViewDownloadBtn"
                and _overlaps(n.get("bounds") or {}, card_bounds) for n in nodes_after
            )
            if not downloading or not pending:
                break
            if attempt == 3:
                raise RuntimeError(f"Animation card '{target_name}' download did not complete")
            self.guard.guarded_sleep(0.8)
            obs_after = self.observe(wid)
            nodes_after = list(walk_nodes(obs_after["data"]["snapshot"]["tree"]))

        spin_names = ("automationrightSpinBox",) if cat == "出场" else ("automationleftSpinBox",)
        if cat == "组合":
            spin_names = ("automationleftSpinBox", "automationrightSpinBox")
        spin = next((
            n for name in spin_names for n in nodes_after
            if n.get("name") == name
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"] - 20
            and (n.get("bounds") or {}).get("y", 0) < anchors["timeline_top_y"]
            and (n.get("bounds") or {}).get("width", 0) > 0
        ), None)
        # Only a change on this exact card is activation evidence; unrelated AX churn is not.
        def _card_state(items):
            return [
                {k: n.get(k) for k in ("name", "value", "selected", "description")}
                for n in items
                if n.get("name") in (f"OnlineResourceInfoView:{target_name}", f"OnlineResourceInfoViewTitle:{target_name}")
                and _overlaps(n.get("bounds") or {}, card_bounds)
            ]
        activated = bool(_card_state(nodes_after)) and _card_state(nodes_after) != _card_state(before_nodes)
        if target_name != "无" and not spin and not activated:
            raise RuntimeError(f"Animation card '{target_name}' activation could not be verified via AX")
        duration = None
        if duration_s is not None:
            if not spin:
                raise RuntimeError(f"Animation duration spinbox not found for '{target_name}'")
            duration = self._write_spinbox_xy(*_spinbox_text_xy(spin["bounds"]), duration_s)
        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)
        after_status = self.extract_status(wid, bounds, obs_after["data"]["snapshot"], pane=pane)
        return {
            "ok": True, "tab": chosen_tab, "category": cat, "card_name": target_name,
            "card_bounds": card_bounds, "spinbox_name": spin.get("name") if spin else None,
            "spinbox_detected": spin is not None, "duration": duration,
            "after_counts": after_status["track_counts"],
        }

    def _blur_inspector_keep_selection(
        self, wid: str, bounds: dict[str, Any], tab_name: str
    ) -> None:
        self._osascript('tell application "System Events" to key code 36', mutate=True)
        self.guard.guarded_sleep(0.15)
        nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
        anchors = compute_layout_anchors(bounds, nodes)
        tabs = [
            n
            for n in nodes
            if (n.get("name") or "") == tab_name
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
            and anchors["inspector_tab_y_min"] <= (n.get("bounds") or {}).get("y", 0) <= anchors["inspector_tab_y_max"]
            and (n.get("bounds") or {}).get("width", 0) > 0
        ]
        if tabs:
            self.mouse_click(*center_of(tabs[0]["bounds"]))
            self.guard.guarded_sleep(0.2)

    def _read_spinbox_xy(self, x: float, y: float) -> str:
        self.raise_frontmost_window(self.cfg.app_name_zh)
        with clipboard_guard("__JY_SPIN_EMPTY__"):
            # Triple-click selects the entire spinbox field (including leading '-') without risking
            # global Cmd+A timeline selection when a spinbox is disabled or unfocused.
            self.mouse_click(x, y, count=3)
            self.guard.guarded_sleep(0.22)
            self._osascript(
                'tell application "System Events"\n'
                '  key code 8 using {command down}\n'
                '  delay 0.1\n'
                'end tell',
                mutate=True,
            )
            return subprocess.check_output(["pbpaste"], text=True)

    @staticmethod
    def _spinbox_values_match(expected: str, actual: str) -> bool:
        if not actual or actual == "__JY_SPIN_EMPTY__":
            return False
        norm_e = expected.strip().rstrip("%°xs")
        norm_a = actual.strip().rstrip("%°xs")
        if norm_e == norm_a:
            return True
        try:
            return abs(float(norm_e) - float(norm_a)) <= 0.05
        except ValueError:
            return False

    def _write_spinbox_xy(self, x: float, y: float, value: str | int | float) -> dict[str, str]:
        before = self._read_spinbox_xy(x, y)
        if before == "__JY_SPIN_EMPTY__":
            raise RuntimeError(
                f"Spinbox at ({x:.0f}, {y:.0f}) could not be focused/copied (__JY_SPIN_EMPTY__); aborting paste to avoid timeline edits"
            )
        txt = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        after = before
        for _ in range(2):
            self.raise_frontmost_window(self.cfg.app_name_zh)
            with clipboard_guard(txt):
                # Triple-click selects the spinbox contents directly; skip global Cmd+A to avoid selecting timeline clips.
                self.mouse_click(x, y, count=3)
                self.guard.guarded_sleep(0.2)
                self._paste_and_commit(commit_return=True, select_all=False)
            self.guard.guarded_sleep(0.28)
            after = self._read_spinbox_xy(x, y)
            if self._spinbox_values_match(txt, after):
                return {"before": before, "written": txt, "after": after}
        raise RuntimeError(
            f"Spinbox write verification failed at ({x:.0f}, {y:.0f}): wrote {txt!r}, read back {after!r}"
        )

    def set_transform(
        self,
        scale: float | None = None,
        pos_x: float | None = None,
        pos_y: float | None = None,
        rotate: float | None = None,
        keyframe: bool = False,
        keyframe_mode: str = "individual",
        pane: str = "auto",
    ) -> dict[str, Any]:
        wid, bounds, snap, _ = self._ready_state()
        st0 = self.extract_status(wid, bounds, snap, pane=pane)
        if not any((x.get("name") or "").startswith("video_") for x in st0["inspector_sample"]):
            self.select_clip("MTLSVideoP", 0, pane=pane)
        chosen_tab, nodes, anchors = self._select_inspector_tab(wid, bounds, ("video_screen",), subtab_name="基础")

        grp_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationtransformGroup"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]
        if not grp_hits:
            raise RuntimeError("automationtransformGroup not found under video_screen/基础")
        gb = grp_hits[0]["bounds"]
        gy_lo, gy_hi = gb["y"] - 5.0, gb["y"] + gb["height"] + 5.0
        spin_right_min_x = gb["x"] + gb["width"] * 0.55
        kf_min_x = gb["x"] + gb["width"] - 60.0

        scale_boxes = [
            n
            for n in nodes
            if n.get("role") == "statictext"
            and (n.get("name") or "") == ""
            and 60 <= (n.get("bounds") or {}).get("width", 0) <= 84
            and 16 <= (n.get("bounds") or {}).get("height", 0) <= 28
            and gy_lo <= (n.get("bounds") or {}).get("y", 0) <= gy_lo + 85
            and (n.get("bounds") or {}).get("x", 0) >= spin_right_min_x
        ]
        pos_x_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationpositionValue"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]
        pos_y_arrow = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationsecondUpButton"
            and gy_lo <= (n.get("bounds") or {}).get("y", 0) <= gy_hi
        ]
        rot_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationrotateSpinBox"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]

        updates: dict[str, Any] = {}
        if scale is not None:
            if not scale_boxes:
                raise RuntimeError("Scale spinbox not found inside automationtransformGroup")
            sx, sy = _spinbox_text_xy(scale_boxes[0]["bounds"])
            updates["scale"] = self._write_spinbox_xy(sx, sy, scale)
        if pos_x is not None:
            if not pos_x_hits:
                raise RuntimeError("automationpositionValue (pos_x) not found")
            px, py = center_of(pos_x_hits[0]["bounds"])
            updates["pos_x"] = self._write_spinbox_xy(px, py, pos_x)
        if pos_y is not None:
            if not pos_x_hits or not pos_y_arrow:
                raise RuntimeError("pos_y spinbox anchor (automationsecondUpButton) not found")
            py_x = float(pos_y_arrow[0]["bounds"]["x"]) - 36.0
            py_y = center_of(pos_x_hits[0]["bounds"])[1]
            updates["pos_y"] = self._write_spinbox_xy(py_x, py_y, pos_y)
        if rotate is not None:
            if not rot_hits:
                raise RuntimeError("automationrotateSpinBox not found")
            rx, ry = _spinbox_text_xy(rot_hits[0]["bounds"])
            updates["rotate"] = self._write_spinbox_xy(rx, ry, rotate)

        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)

        kf_actions: list[str] = []
        if keyframe:
            if keyframe_mode == "shortcut":
                self._run_ad("press", "--window-id", wid, "--headed", "shift+alt+k")
                self.guard.guarded_sleep(0.35)
                kf_actions.append("shortcut:shift+alt+k")
            elif keyframe_mode == "group":
                kf_grp = [
                    n
                    for n in nodes
                    if (n.get("name") or "") == "automationkeyFrameBtn"
                    and (n.get("bounds") or {}).get("x", 0) >= kf_min_x
                    and gy_lo <= (n.get("bounds") or {}).get("y", 0) <= gy_lo + 30
                ]
                if not kf_grp:
                    raise RuntimeError("Group automationkeyFrameBtn not found")
                gx, gy = center_of(kf_grp[0]["bounds"])
                self.mouse_click(gx, gy)
                self.guard.guarded_sleep(0.3)
                kf_actions.append(f"group:({gx},{gy})")
            else:
                want_scale = (scale is not None) or (pos_x is None and pos_y is None and rotate is None)
                want_pos = (pos_x is not None or pos_y is not None) or (scale is None and rotate is None)
                want_rot = (rotate is not None) or (scale is None and pos_x is None and pos_y is None)
                if want_scale and scale_boxes:
                    sy0 = scale_boxes[0]["bounds"]["y"]
                    btns = [
                        n
                        for n in nodes
                        if (n.get("name") or "") == "automationkeyFrame"
                        and (n.get("bounds") or {}).get("x", 0) >= kf_min_x
                        and abs((n.get("bounds") or {}).get("y", 0) - sy0) <= 10
                    ]
                    if btns:
                        kx, ky = center_of(btns[0]["bounds"])
                        self.mouse_click(kx, ky)
                        self.guard.guarded_sleep(0.25)
                        kf_actions.append(f"scale_kf:({kx},{ky})")
                if want_pos and pos_x_hits:
                    py0 = pos_x_hits[0]["bounds"]["y"]
                    btns = [
                        n
                        for n in nodes
                        if (n.get("name") or "") == "automation"
                        and (n.get("bounds") or {}).get("x", 0) >= kf_min_x
                        and abs((n.get("bounds") or {}).get("y", 0) - py0) <= 10
                    ]
                    if btns:
                        kx, ky = center_of(btns[0]["bounds"])
                        self.mouse_click(kx, ky)
                        self.guard.guarded_sleep(0.25)
                        kf_actions.append(f"pos_kf:({kx},{ky})")
                if want_rot and rot_hits:
                    btns = [
                        n
                        for n in nodes
                        if (n.get("name") or "") == "automationrotateKeyFrameFlag"
                        and (n.get("bounds") or {}).get("x", 0) >= kf_min_x
                    ]
                    if btns:
                        kx, ky = center_of(btns[0]["bounds"])
                        self.mouse_click(kx, ky)
                        self.guard.guarded_sleep(0.25)
                        kf_actions.append(f"rot_kf:({kx},{ky})")

        obs_end = self.observe(wid)
        st_end = self.extract_status(wid, bounds, obs_end["data"]["snapshot"], pane=pane)
        return {
            "tab": chosen_tab,
            "current_progress": st_end["current_progress"],
            "updates": updates,
            "keyframe": keyframe,
            "keyframe_mode": keyframe_mode,
            "keyframe_actions": kf_actions,
        }

    def read_transform(self, pane: str = "auto") -> dict[str, Any]:
        wid, bounds, _, _ = self._ready_state()
        chosen_tab, nodes, anchors = self._select_inspector_tab(wid, bounds, ("video_screen",), subtab_name="基础")
        grp_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationtransformGroup"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]
        if not grp_hits:
            raise RuntimeError("automationtransformGroup not found")
        gb = grp_hits[0]["bounds"]
        gy_lo = gb["y"] - 5.0
        spin_right_min_x = gb["x"] + gb["width"] * 0.55

        scale_boxes = [
            n
            for n in nodes
            if n.get("role") == "statictext"
            and (n.get("name") or "") == ""
            and 60 <= (n.get("bounds") or {}).get("width", 0) <= 84
            and gy_lo <= (n.get("bounds") or {}).get("y", 0) <= gy_lo + 85
            and (n.get("bounds") or {}).get("x", 0) >= spin_right_min_x
        ]
        pos_x_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationpositionValue"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]
        pos_y_arrow = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationsecondUpButton"
            and gy_lo <= (n.get("bounds") or {}).get("y", 0) <= gb["y"] + gb["height"] + 5.0
        ]
        rot_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationrotateSpinBox"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]

        out: dict[str, Any] = {
            "current_progress": self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)[
                "current_progress"
            ],
        }
        if scale_boxes:
            out["scale"] = self._read_spinbox_xy(*_spinbox_text_xy(scale_boxes[0]["bounds"]))
        if pos_x_hits:
            out["pos_x"] = self._read_spinbox_xy(*center_of(pos_x_hits[0]["bounds"]))
        if pos_x_hits and pos_y_arrow:
            out["pos_y"] = self._read_spinbox_xy(
                float(pos_y_arrow[0]["bounds"]["x"]) - 36.0, center_of(pos_x_hits[0]["bounds"])[1]
            )
        if rot_hits:
            out["rotate"] = self._read_spinbox_xy(*_spinbox_text_xy(rot_hits[0]["bounds"]))
        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)
        return out

    def set_speed(self, speed: float, tone_change: bool | None = None, pane: str = "auto") -> dict[str, Any]:
        compile_plan([{"op": "speed", "speed": speed, "tone_change": tone_change, "pane": pane}], self.cfg)
        wid, bounds, snap, _ = self._ready_state()
        st_before = self.extract_status(wid, bounds, snap, pane=pane)
        if not any((x.get("name") or "").startswith(("video_", "audio_")) for x in st_before["inspector_sample"]):
            self.select_clip("MTLSVideoP", 0, pane=pane)
        activated = self._try_shortcut(wid, "activeSpeedControl")
        nodes = []
        anchors = {}
        chosen_tab = "video_speed"
        if activated:
            self.guard.guarded_sleep(0.12)
            nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
            anchors = compute_layout_anchors(bounds, nodes, pane=pane)
            chosen_tab = "audio_speed" if any(n.get("name") == "audio_speed" for n in nodes) else "video_speed"
        if not any(n.get("name") == "videoSpeedSpinBox" for n in nodes):
            self._fallback_route("fallback_ax", "Speed shortcut did not open speed inspector")
            chosen_tab, nodes, anchors = self._select_inspector_tab(
                wid, bounds, ("video_speed", "audio_speed"), subtab_name="常规变速"
            )

        sp_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "videoSpeedSpinBox"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]
        if not sp_hits:
            raise RuntimeError("videoSpeedSpinBox not found under speed inspector")

        want_tc: bool | None = None
        tc_hits: list[dict[str, Any]] = []
        before_tc: bool | None = None
        if tone_change is not None:
            want_tc = bool(tone_change)
            tc_hits = [
                n
                for n in nodes
                if (n.get("name") or "") == "automationtoneChangeCheckBox"
                and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
            ]
            if not tc_hits:
                raise RuntimeError("automationtoneChangeCheckBox not found under speed inspector")
            before_tc = _read_ax_bool_state(tc_hits[0])
            if before_tc is None:
                raise NotImplementedError(
                    "tone_change checkbox state is unreadable via Jianying AX tree; "
                    "refusing blind toggle (omit tone_change or pass None)"
                )

        sx, sy = _spinbox_text_xy(sp_hits[0]["bounds"])
        speed_res = self._write_spinbox_xy(sx, sy, speed)

        tone_res: dict[str, Any] | None = None
        if want_tc is not None and before_tc is not None:
            clicked_tc = False
            after_tc = before_tc
            if before_tc != want_tc:
                self.mouse_click(*center_of(tc_hits[0]["bounds"]))
                self.guard.guarded_sleep(0.25)
                clicked_tc = True
                obs_tc = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
                tc_after_hits = [
                    n
                    for n in obs_tc
                    if (n.get("name") or "") == "automationtoneChangeCheckBox"
                    and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
                ]
                after_tc = _read_ax_bool_state(tc_after_hits[0]) if tc_after_hits else None
                if after_tc != want_tc:
                    raise RuntimeError(
                        f"tone_change verification failed after click: requested={want_tc}, observed={after_tc}"
                    )
            tone_res = {
                "requested": want_tc,
                "before": before_tc,
                "after": after_tc,
                "clicked": clicked_tc,
            }

        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)
        st_after = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
        return self._route_result({
            "tab": chosen_tab,
            "speed": speed_res,
            "tone_change": tone_res,
            "before_total_progress": st_before["total_progress"],
            "after_total_progress": st_after["total_progress"],
            "after_counts": st_after["track_counts"],
        })

    def set_audio_inspector(
        self,
        volume_db: float | None = None,
        fade_in_s: float | None = None,
        fade_out_s: float | None = None,
        mute: bool = False,
        pane: str = "auto",
    ) -> dict[str, Any]:
        compile_plan([{"op": "audio", "volume_db": volume_db, "fade_in_s": fade_in_s,
            "fade_out_s": fade_out_s, "mute": mute, "pane": pane}], self.cfg)
        wid, bounds, snap, _ = self._ready_state()
        st0 = self.extract_status(wid, bounds, snap, pane=pane)
        if not any((x.get("name") or "").startswith(("video_", "audio_")) for x in st0["inspector_sample"]):
            prefix = "MTLSAudioP" if st0["tracks"].get("MTLSAudioP") else "MTLSVideoP"
            self.select_clip(prefix, 0, pane=pane)
        chosen_tab, nodes, anchors = self._select_inspector_tab(
            wid, bounds, ("video_audio", "audio_base"), subtab_name="基础"
        )

        grp_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "automationbasicGroup"
            and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
        ]
        if not grp_hits:
            raise RuntimeError("automationbasicGroup not found in audio inspector")
        gb = grp_hits[0]["bounds"]
        gy_lo, gy_hi = gb["y"], gb["y"] + gb["height"] + 5.0
        spin_right_min_x = gb["x"] + gb["width"] * 0.55

        val_boxes = [
            n
            for n in nodes
            if n.get("role") == "statictext"
            and (n.get("name") or "") == ""
            and 60 <= (n.get("bounds") or {}).get("width", 0) <= 84
            and 16 <= (n.get("bounds") or {}).get("height", 0) <= 28
            and gy_lo <= (n.get("bounds") or {}).get("y", 0) <= gy_hi
            and (n.get("bounds") or {}).get("x", 0) >= spin_right_min_x
        ]
        val_boxes.sort(key=lambda n: n["bounds"]["y"])
        if len(val_boxes) < 3:
            raise RuntimeError(
                f"Expected 3 audio basic spinboxes (volume/fade_in/fade_out), found {len(val_boxes)}"
            )

        effective_vol = -60.0 if (mute and volume_db is None) else volume_db
        updates: dict[str, Any] = {}
        if effective_vol is not None:
            updates["volume_db"] = self._write_spinbox_xy(*_spinbox_text_xy(val_boxes[0]["bounds"]), effective_vol)
        if fade_in_s is not None:
            updates["fade_in_s"] = self._write_spinbox_xy(*_spinbox_text_xy(val_boxes[1]["bounds"]), fade_in_s)
        if fade_out_s is not None:
            updates["fade_out_s"] = self._write_spinbox_xy(*_spinbox_text_xy(val_boxes[2]["bounds"]), fade_out_s)

        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)
        return {"tab": chosen_tab, "mute": mute, "updates": updates}

    def _scroll_inspector_node_into_view(
        self,
        wid: str,
        bounds: dict[str, Any],
        finder: Callable[[list[dict[str, Any]]], dict[str, Any] | None],
        pane: str = "auto",
        max_steps: int = 7,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Binary-search click on inspector scrollbar until finder(nodes) is inside visible viewport bounds."""
        lo, hi = 0.06, 0.94
        nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
        for step in range(max_steps + 1):
            anchors = compute_layout_anchors(bounds, nodes, pane=pane)
            sbs = [
                n
                for n in nodes
                if n.get("role") == "scrollbar"
                and (n.get("bounds") or {}).get("x", 0) >= anchors["inspector_min_x"]
                and (n.get("bounds") or {}).get("y", 0) < anchors["timeline_top_y"] - 20.0
                and (n.get("bounds") or {}).get("height", 0) > 100
            ]
            target = finder(nodes)
            if not sbs:
                if target:
                    return target, nodes
                raise RuntimeError("Target inspector element not found and no inspector scrollbar exists")
            sb = sbs[0]["bounds"]
            vp_top = float(sb["y"]) + 10.0
            vp_bot = float(sb["y"]) + float(sb["height"]) - 10.0
            if target:
                tb = target["bounds"]
                ty0, ty1 = float(tb["y"]), float(tb["y"]) + float(tb["height"])
                if ty0 >= vp_top and ty1 <= vp_bot:
                    return target, nodes
                if step >= max_steps:
                    raise RuntimeError(
                        f"Inspector element stayed outside viewport [{vp_top:.0f},{vp_bot:.0f}] at y={ty0:.0f}..{ty1:.0f}"
                    )
                frac = (lo + hi) / 2.0
                if ty1 > vp_bot:
                    lo = max(lo, frac if step > 0 else 0.35)
                    click_frac = (lo + hi) / 2.0 if step > 0 else 0.55
                else:
                    hi = min(hi, frac if step > 0 else 0.55)
                    click_frac = (lo + hi) / 2.0
            else:
                if step >= max_steps:
                    raise RuntimeError("Target inspector element never appeared while scrolling")
                click_frac = 0.55 if step == 0 else min(0.92, 0.55 + 0.12 * step)
            self.mouse_click(float(sb["x"]) + float(sb["width"]) / 2.0, float(sb["y"]) + float(sb["height"]) * click_frac)
            self.guard.guarded_sleep(0.32)
            nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
        raise RuntimeError("Unreachable scroll loop exit")

    def set_visual_properties(
        self,
        canvas_ratio: str | None = None,
        opacity: float | None = None,
        mirror: bool | None = None,
        blend_mode: str | None = None,
        pane: str = "auto",
    ) -> dict[str, Any]:
        """Set project canvas ratio, clip opacity, blend mode, or horizontal mirror toggle."""
        wid, bounds, snap, _ = self._ready_state()
        nodes = list(walk_nodes(snap["tree"]))
        anchors = compute_layout_anchors(bounds, nodes, pane=pane)
        actions: dict[str, Any] = {}

        if canvas_ratio is not None:
            key = canvas_ratio.strip().lower()
            target_desc = CANVAS_RATIO_DESC_MAP.get(key) or CANVAS_RATIO_DESC_MAP.get(canvas_ratio.strip())
            if not target_desc:
                raise ValueError(
                    f"Unsupported canvas_ratio '{canvas_ratio}', expected one of {sorted(CANVAS_RATIO_DESC_MAP)}"
                )
            pca = [
                n
                for n in nodes
                if (n.get("name") or "") == "playerCanvasAdjust" and (n.get("bounds") or {}).get("width", 0) > 0
            ]
            if not pca:
                raise RuntimeError("playerCanvasAdjust button not found in AX tree")
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(*center_of(pca[0]["bounds"]))
            self.guard.guarded_sleep(0.45)
            item_bounds = None
            for _ in range(3):
                special = self._query_ax_swift("main_special")
                for win in special:
                    for nd in win.get("nodes", []):
                        if nd.get("desc") == target_desc and (nd.get("bounds") or {}).get("width", 0) > 10:
                            item_bounds = nd["bounds"]
                            break
                    if item_bounds:
                        break
                if item_bounds:
                    break
                self.guard.guarded_sleep(0.25)
            if not item_bounds:
                self._press_key_system_events("escape")
                raise RuntimeError(f"Canvas ratio item '{target_desc}' not found in playerCanvasAdjust menu")
            self.mouse_click(*center_of(item_bounds))
            self.guard.guarded_sleep(0.45)
            actions["canvas_ratio"] = {"requested": canvas_ratio, "desc": target_desc, "clicked_bounds": item_bounds}

        if opacity is not None or blend_mode is not None or mirror is not None:
            st_cur = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
            if not any((x.get("name") or "").startswith("video_") for x in st_cur["inspector_sample"]):
                self.select_clip("MTLSVideoP", 0, pane=pane)

        if mirror is not None:
            want_mirror = bool(mirror)
            nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
            anchors = compute_layout_anchors(bounds, nodes, pane=pane)
            mir_hits = [
                n
                for n in nodes
                if (n.get("name") or "") == "mirror"
                and anchors["pane_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= anchors["pane_max_x"]
                and (anchors["timeline_top_y"] - 65.0)
                <= (n.get("bounds") or {}).get("y", 0)
                <= anchors["timeline_top_y"] + 15.0
                and (n.get("bounds") or {}).get("width", 0) >= 16
            ]
            if not mir_hits:
                raise RuntimeError("Timeline toolbar 'mirror' button not found above active timeline")
            before_mir = _read_ax_bool_state(mir_hits[0])
            if before_mir is None:
                raise NotImplementedError(
                    "mirror button state is unreadable via Jianying AX tree; "
                    "refusing blind toggle (omit mirror or pass None)"
                )
            clicked_mir = False
            after_mir = before_mir
            if before_mir != want_mirror:
                self.raise_frontmost_window(self.cfg.app_name_zh)
                self.mouse_click(*center_of(mir_hits[0]["bounds"]))
                self.guard.guarded_sleep(0.35)
                self._press_key_system_events("right")
                self.guard.guarded_sleep(0.15)
                self._press_key_system_events("left")
                self.guard.guarded_sleep(0.2)
                clicked_mir = True
                obs_mir = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
                mir_after_hits = [
                    n
                    for n in obs_mir
                    if (n.get("name") or "") == "mirror"
                    and anchors["pane_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= anchors["pane_max_x"]
                    and (anchors["timeline_top_y"] - 65.0)
                    <= (n.get("bounds") or {}).get("y", 0)
                    <= anchors["timeline_top_y"] + 15.0
                    and (n.get("bounds") or {}).get("width", 0) >= 16
                ]
                after_mir = _read_ax_bool_state(mir_after_hits[0]) if mir_after_hits else None
                if after_mir != want_mirror:
                    raise RuntimeError(
                        f"mirror verification failed after click: requested={want_mirror}, observed={after_mir}"
                    )
            actions["mirror"] = {
                "requested": want_mirror,
                "before": before_mir,
                "after": after_mir,
                "clicked": clicked_mir,
                "bounds": mir_hits[0]["bounds"],
            }

        if opacity is not None or blend_mode is not None:
            chosen_tab, nodes, anchors = self._select_inspector_tab(wid, bounds, ("video_screen",), subtab_name="基础")
            insp_x = anchors["inspector_min_x"]
            spin_x = anchors["inspector_spinbox_min_x"]
            tgrp = [
                n
                for n in nodes
                if (n.get("name") or "") == "automationtransformGroup"
                and (n.get("bounds") or {}).get("x", 0) >= insp_x
            ]
            t_bottom = (
                (tgrp[0]["bounds"]["y"] + tgrp[0]["bounds"]["height"])
                if tgrp
                else (anchors["inspector_tab_y_max"] + 250.0)
            )

            blend_hdrs = sorted(
                [
                    n
                    for n in nodes
                    if (n.get("name") or "") == "automation"
                    and (n.get("bounds") or {}).get("x", 0) >= insp_x
                    and (n.get("bounds") or {}).get("width", 0) >= 280
                    and (n.get("bounds") or {}).get("y", 0) >= t_bottom - 5.0
                ],
                key=lambda n: n["bounds"]["y"],
            )
            if not blend_hdrs:
                raise RuntimeError("Blend/Opacity group header not found below automationtransformGroup")
            hb = blend_hdrs[0]["bounds"]
            mix_hits = [
                n
                for n in nodes
                if (n.get("name") or "") == "automationmixModelCombobox"
                and (n.get("bounds") or {}).get("x", 0) >= insp_x
            ]
            if not mix_hits and hb["height"] <= 30:
                self.mouse_click(hb["x"] + 40.0, hb["y"] + 11.0)
                self.guard.guarded_sleep(0.45)
                nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
                mix_hits = [
                    n
                    for n in nodes
                    if (n.get("name") or "") == "automationmixModelCombobox"
                    and (n.get("bounds") or {}).get("x", 0) >= insp_x
                ]
            if blend_mode is not None:
                if not mix_hits:
                    raise RuntimeError("automationmixModelCombobox not found after expanding blend group")
                self.mouse_click(*center_of(mix_hits[0]["bounds"]))
                self.guard.guarded_sleep(0.45)
                want_mode = blend_mode.strip()
                item_bounds = None
                all_modes: list[str] = []
                for dlg in self._query_ax_swift("dialogs"):
                    db = dlg.get("bounds", {})
                    if db.get("width", 0) >= 250 and db.get("height", 0) >= 250:
                        for nd in dlg.get("nodes", []):
                            val = (nd.get("val") or nd.get("title") or "").strip()
                            if val:
                                all_modes.append(val)
                            if val == want_mode:
                                item_bounds = nd.get("bounds")
                                break
                    if item_bounds:
                        break
                if not item_bounds:
                    self._press_key_system_events("escape")
                    raise RuntimeError(f"Blend mode '{blend_mode}' not found in popup (available={all_modes})")
                self.mouse_click(*center_of(item_bounds))
                self.guard.guarded_sleep(0.35)
                actions["blend_mode"] = {"requested": want_mode, "clicked_bounds": item_bounds}
                nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))
                mix_hits = [
                    n
                    for n in nodes
                    if (n.get("name") or "") == "automationmixModelCombobox"
                    and (n.get("bounds") or {}).get("x", 0) >= insp_x
                ]

            if opacity is not None:
                mix_y = mix_hits[0]["bounds"]["y"] if mix_hits else (hb["y"] + 30.0)
                op_boxes = sorted(
                    [
                        n
                        for n in nodes
                        if n.get("role") == "statictext"
                        and (n.get("name") or "") == ""
                        and 60 <= (n.get("bounds") or {}).get("width", 0) <= 84
                        and 16 <= (n.get("bounds") or {}).get("height", 0) <= 28
                        and (n.get("bounds") or {}).get("x", 0) >= spin_x
                        and mix_y + 18.0 <= (n.get("bounds") or {}).get("y", 0) <= mix_y + 80.0
                    ],
                    key=lambda n: n["bounds"]["y"],
                )
                if not op_boxes:
                    raise RuntimeError("Opacity spinbox not found inside expanded blend group")
                op_xy = _spinbox_text_xy(op_boxes[0]["bounds"])
                target_txt = str(int(opacity)) if isinstance(opacity, float) and opacity.is_integer() else str(opacity)
                before_op = self._read_spinbox_xy(*op_xy)
                if before_op == target_txt and target_txt != "100":
                    self._write_spinbox_xy(*op_xy, 100)
                actions["opacity"] = self._write_spinbox_xy(*op_xy, target_txt)
                self._blur_inspector_keep_selection(wid, bounds, chosen_tab)

        return {"ok": True, "actions": actions}

    def reverse_clip(self, timeout_sec: float = 30.0, pane: str = "auto") -> dict[str, Any]:
        """Trigger clip reverse ('reverse' toolbar button) and wait for completion dialog to close."""
        wid, bounds, snap, _ = self._ready_state()
        st_before = self.extract_status(wid, bounds, snap, pane=pane)
        if not any((x.get("name") or "").startswith("video_") for x in st_before["inspector_sample"]):
            self.select_clip("MTLSVideoP", 0, pane=pane)
            snap = self.observe(wid)["data"]["snapshot"]
        nodes = list(walk_nodes(snap["tree"]))
        anchors = compute_layout_anchors(bounds, nodes, pane=pane)
        rev_hits = [
            n
            for n in nodes
            if (n.get("name") or "") == "reverse"
            and anchors["pane_min_x"] <= (n.get("bounds") or {}).get("x", 0) <= anchors["pane_max_x"]
            and (anchors["timeline_top_y"] - 65.0)
            <= (n.get("bounds") or {}).get("y", 0)
            <= anchors["timeline_top_y"] + 15.0
            and (n.get("bounds") or {}).get("width", 0) >= 16
        ]
        if not rev_hits:
            raise RuntimeError("Timeline toolbar 'reverse' button not found")
        self.raise_frontmost_window(self.cfg.app_name_zh)
        self.mouse_click(*center_of(rev_hits[0]["bounds"]))
        saw_progress = False
        deadline = time.monotonic() + timeout_sec
        self.guard.guarded_sleep(0.4)
        while time.monotonic() < deadline:
            dlgs = [
                d
                for d in self._query_ax_swift("dialogs")
                if d.get("bounds", {}).get("width", 0) >= 300 and d.get("bounds", {}).get("height", 0) >= 90
            ]
            if dlgs:
                saw_progress = True
                self.guard.guarded_sleep(0.35)
                continue
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for reverse_clip progress dialog after {timeout_sec}s")
        self.guard.guarded_sleep(0.45)
        st_after = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
        return {
            "ok": True,
            "saw_progress_dialog": saw_progress,
            "before_counts": st_before["track_counts"],
            "after_counts": st_after["track_counts"],
            "after_clips": [c["name"] for c in st_after["tracks"].get("MTLSVideoP", [])],
        }

    def compound_clip(
        self, dissolve: bool = False, select_all: bool = False, pane: str = "auto"
    ) -> dict[str, Any]:
        """Create (Alt+G) or dissolve (Alt+Shift+G) a compound clip on timeline."""
        wid, bounds, snap, _ = self._ready_state()
        before = self.extract_status(wid, bounds, snap, pane=pane)
        if dissolve:
            vclips = before["tracks"].get("MTLSVideoP", [])
            comp_idx = next((i for i, c in enumerate(vclips) if "复合片段" in c["name"]), 0)
            if vclips:
                self.select_clip("MTLSVideoP", comp_idx, pane=pane)
            res = self.timeline_cmd("dissolve-compound", keep_selection=True, pane=pane)
        else:
            if select_all:
                self.timeline_cmd("select-all", keep_selection=False, pane=pane)
            res = self.timeline_cmd("compound", keep_selection=True, pane=pane)
        after = self.extract_status(wid, bounds, self.observe(wid)["data"]["snapshot"], pane=pane)
        return {
            "ok": True,
            "dissolve": dissolve,
            "before_counts": before["track_counts"],
            "after_counts": after["track_counts"],
            "before_clips": [c["name"] for c in before["tracks"].get("MTLSVideoP", [])],
            "after_clips": [c["name"] for c in after["tracks"].get("MTLSVideoP", [])],
            "cmd_result": res,
        }

    def copy_paste_attributes(
        self,
        mode: str = "copy_and_paste",
        src_index: int = 0,
        dst_index: int = 1,
        pane: str = "auto",
    ) -> dict[str, Any]:
        """Copy attributes (Cmd+Shift+C) from src clip and/or paste (Cmd+Shift+V + confirm) onto dst clip."""
        if mode not in ("copy", "paste", "copy_and_paste"):
            raise ValueError(f"Unsupported mode '{mode}', expected copy/paste/copy_and_paste")
        out: dict[str, Any] = {"ok": True, "mode": mode, "src_index": src_index, "dst_index": dst_index}
        if mode in ("copy", "copy_and_paste"):
            sel_src = self.select_clip("MTLSVideoP", src_index, pane=pane)
            out["copied_from"] = sel_src["selected"]
            out["copy_cmd"] = self.timeline_cmd("copy-attr", keep_selection=True, pane=pane)
        if mode in ("paste", "copy_and_paste"):
            sel_dst = self.select_clip("MTLSVideoP", dst_index, pane=pane)
            out["pasted_to"] = sel_dst["selected"]
            self._ready_state()
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self._press_key_system_events(CMD_KEYS["paste-attr"])
            setup_btn = None
            checked_boxes = 0
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                self.guard.guarded_sleep(0.35)
                for dlg in self._query_ax_swift("dialogs"):
                    db = dlg.get("bounds", {})
                    if db.get("width", 0) >= 450 and db.get("height", 0) >= 250:
                        btns = [
                            n
                            for n in dlg.get("nodes", [])
                            if (n.get("title") or n.get("desc")) == "automationsetupBtn"
                        ]
                        if btns:
                            setup_btn = btns[0]["bounds"]
                            checked_boxes = sum(
                                1
                                for n in dlg.get("nodes", [])
                                if n.get("role") == "AXCheckBox" and str(n.get("val")) == "1"
                            )
                            break
                if setup_btn:
                    break
            if not setup_btn:
                raise RuntimeError("Paste Attributes AXDialog (automationsetupBtn) did not appear after Cmd+Shift+V")
            self.mouse_click(*center_of(setup_btn))
            self.guard.guarded_sleep(0.55)
            out["dialog_confirmed"] = True
            out["checked_boxes"] = checked_boxes
        return out

    def set_color_adjust(self, params: dict[str, float], pane: str = "auto") -> dict[str, Any]:
        """Adjust Basic Color sliders under video_adjust -> 基础 by auto-enabling 基础调节 and scrolling each spinbox cleanly into view."""
        if not params:
            raise ValueError("params dict cannot be empty")
        for raw_k in params:
            if raw_k.strip().lower() not in COLOR_ADJUST_SLIDER_INDEX:
                raise ValueError(
                    f"Unknown color adjust key '{raw_k}', supported: {sorted(COLOR_ADJUST_SLIDER_INDEX)}"
                )
        wid, bounds, snap, _ = self._ready_state()
        st0 = self.extract_status(wid, bounds, snap, pane=pane)
        if not any((x.get("name") or "").startswith("video_") for x in st0["inspector_sample"]):
            selector = getattr(self, "_last_selected_selector", None)
            if selector:
                self.select_clip(prefix=selector["track_prefix"], index=selector["index"],
                                 clip_name=selector.get("clip_name"), pane=pane)
            else:
                self.select_clip("MTLSVideoP", 0, pane=pane)
        chosen_tab, nodes, _ = self._select_inspector_tab(wid, bounds, ("video_adjust",), subtab_name="基础")

        def _find_group(cur_nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
            anc = compute_layout_anchors(bounds, cur_nodes, pane=pane)
            grps = [
                n
                for n in cur_nodes
                if (n.get("name") or "") == "automationpanelSettingGroup1"
                and (n.get("bounds") or {}).get("x", 0) >= anc["inspector_min_x"]
            ]
            return grps[0] if grps else None

        def _find_slider_spinbox(cur_nodes: list[dict[str, Any]], idx: int) -> dict[str, Any] | None:
            anc = compute_layout_anchors(bounds, cur_nodes, pane=pane)
            grp = _find_group(cur_nodes)
            if not grp:
                return None
            gb = grp["bounds"]
            spin_x = max(anc["inspector_spinbox_min_x"], gb["x"] + gb["width"] * 0.55)
            boxes = sorted(
                [
                    n
                    for n in cur_nodes
                    if n.get("role") == "statictext"
                    and (n.get("name") or "") == ""
                    and 60 <= (n.get("bounds") or {}).get("width", 0) <= 84
                    and 16 <= (n.get("bounds") or {}).get("height", 0) <= 28
                    and (n.get("bounds") or {}).get("x", 0) >= spin_x
                    and gb["y"] - 5.0 <= (n.get("bounds") or {}).get("y", 0) <= gb["y"] + gb["height"] + 5.0
                ],
                key=lambda n: n["bounds"]["y"],
            )
            return boxes[idx] if 0 <= idx < len(boxes) else None

        grp_node = _find_group(nodes)
        if grp_node and float(grp_node["bounds"].get("height", 0.0)) <= 36.0:
            gh, nodes = self._scroll_inspector_node_into_view(wid, bounds, _find_group, pane=pane)
            gb = gh["bounds"]
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(float(gb["x"]) + 38.0, float(gb["y"]) + 11.0)
            self.guard.guarded_sleep(0.28)
            nodes = list(walk_nodes(self.observe(wid)["data"]["snapshot"]["tree"]))

        auto_enabled = False
        first_idx = COLOR_ADJUST_SLIDER_INDEX[next(iter(params)).strip().lower()]
        probe_box, _ = self._scroll_inspector_node_into_view(
            wid, bounds, lambda ns, i=first_idx: _find_slider_spinbox(ns, i), pane=pane
        )
        if self._read_spinbox_xy(*_spinbox_text_xy(probe_box["bounds"])) == "__JY_SPIN_EMPTY__":
            selector = getattr(self, "_last_selected_selector", None)
            if selector:
                self.select_clip(prefix=selector["track_prefix"], index=selector["index"],
                                 clip_name=selector.get("clip_name"), pane=pane)
            else:
                target_clip = self._last_selected_clip or ("MTLSVideoP", 0)
                self.select_clip(*target_clip, pane=pane)
            chosen_tab, _, _ = self._select_inspector_tab(wid, bounds, ("video_adjust",), subtab_name="基础")

            def _find_group_header(ns: list[dict[str, Any]]) -> dict[str, Any] | None:
                g = _find_group(ns)
                if not g:
                    return None
                gb = g["bounds"]
                return {"bounds": {"x": gb["x"], "y": gb["y"], "width": gb["width"], "height": 22.0}}

            gh, _ = self._scroll_inspector_node_into_view(wid, bounds, _find_group_header, pane=pane)
            gb = gh["bounds"]
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.mouse_click(float(gb["x"]) + 9.0, float(gb["y"]) + 11.0)
            self.guard.guarded_sleep(0.35)
            verify_box, _ = self._scroll_inspector_node_into_view(
                wid, bounds, lambda ns, i=first_idx: _find_slider_spinbox(ns, i), pane=pane
            )
            if self._read_spinbox_xy(*_spinbox_text_xy(verify_box["bounds"])) == "__JY_SPIN_EMPTY__":
                gh2, _ = self._scroll_inspector_node_into_view(wid, bounds, _find_group_header, pane=pane)
                gb2 = gh2["bounds"]
                self.raise_frontmost_window(self.cfg.app_name_zh)
                self.mouse_click(float(gb2["x"]) + 9.0, float(gb2["y"]) + 11.0)
                self.guard.guarded_sleep(0.35)
            auto_enabled = True

        updates: dict[str, Any] = {}
        for raw_k, val in params.items():
            key = raw_k.strip().lower()
            idx = COLOR_ADJUST_SLIDER_INDEX[key]
            clean_val = int(round(float(val)))
            box, _ = self._scroll_inspector_node_into_view(
                wid, bounds, lambda ns, i=idx: _find_slider_spinbox(ns, i), pane=pane
            )
            updates[raw_k] = {"slider_index": idx, **self._write_spinbox_xy(*_spinbox_text_xy(box["bounds"]), clean_val)}

        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)
        return {"ok": True, "tab": chosen_tab, "auto_enabled": auto_enabled, "updates": updates}

    def style_subtitles(
        self,
        font_size: float | None = None,
        pos_x: float | None = None,
        pos_y: float | None = None,
        apply_all: bool = True,
        pane: str = "auto",
    ) -> dict[str, Any]:
        """Style all subtitle clips under text_text -> 基础 (font_size, pos_x, pos_y).

        Note: Jianying enables '应用到全部' by default when importing SRT subtitles.
        Calling with apply_all=False raises NotImplementedError instead of silently mutating all clips.
        """
        if not apply_all:
            raise NotImplementedError(
                "apply_all=False (toggling off Jianying's '应用到全部' checkbox to style a single subtitle) "
                "is not implemented in this experimental release; pass apply_all=True."
            )
        wid, bounds, snap, _ = self._ready_state()
        st0 = self.extract_status(wid, bounds, snap, pane=pane)
        if not any((x.get("name") or "").startswith("text_") for x in st0["inspector_sample"]):
            self.select_clip("MTLSTextP", 0, pane=pane)
        chosen_tab, _, _ = self._select_inspector_tab(wid, bounds, ("text_text",), subtab_name="基础")
        updates: dict[str, Any] = {}

        if font_size is not None:
            def _find_font_box(ns: list[dict[str, Any]]) -> dict[str, Any] | None:
                anc = compute_layout_anchors(bounds, ns, pane=pane)
                fonts = [
                    n
                    for n in ns
                    if (n.get("name") or "") == "TextEditSettingPanelFont"
                    and (n.get("bounds") or {}).get("x", 0) >= anc["inspector_min_x"]
                ]
                if not fonts:
                    return None
                fy = fonts[0]["bounds"]["y"]
                boxes = sorted(
                    [
                        n
                        for n in ns
                        if n.get("role") == "statictext"
                        and (n.get("name") or "") == ""
                        and 60 <= (n.get("bounds") or {}).get("width", 0) <= 84
                        and 16 <= (n.get("bounds") or {}).get("height", 0) <= 28
                        and (n.get("bounds") or {}).get("x", 0) >= anc["inspector_spinbox_min_x"]
                        and fy + 20.0 <= (n.get("bounds") or {}).get("y", 0) <= fy + 85.0
                    ],
                    key=lambda n: n["bounds"]["y"],
                )
                return boxes[0] if boxes else None

            fbox, _ = self._scroll_inspector_node_into_view(wid, bounds, _find_font_box, pane=pane)
            updates["font_size"] = self._write_spinbox_xy(*_spinbox_text_xy(fbox["bounds"]), font_size)

        if pos_x is not None or pos_y is not None:
            px_node, nodes = self._scroll_inspector_node_into_view(
                wid,
                bounds,
                lambda ns: next(
                    (
                        n
                        for n in ns
                        if (n.get("name") or "") == "automationpositionValue"
                        and (n.get("bounds") or {}).get("x", 0)
                        >= compute_layout_anchors(bounds, ns, pane=pane)["inspector_min_x"]
                    ),
                    None,
                ),
                pane=pane,
            )
            anc = compute_layout_anchors(bounds, nodes, pane=pane)
            if pos_x is not None:
                updates["pos_x"] = self._write_spinbox_xy(*center_of(px_node["bounds"]), pos_x)
            if pos_y is not None:
                py_y = float(px_node["bounds"]["y"]) + float(px_node["bounds"]["height"]) / 2.0
                arr = [
                    n
                    for n in nodes
                    if (n.get("name") or "") == "automationsecondUpButton"
                    and (n.get("bounds") or {}).get("x", 0) >= anc["inspector_min_x"]
                    and abs((n.get("bounds") or {}).get("y", 0) - float(px_node["bounds"]["y"])) <= 12.0
                ]
                if not arr:
                    raise RuntimeError("Subtitle automationsecondUpButton anchor not found for pos_y")
                updates["pos_y"] = self._write_spinbox_xy(float(arr[0]["bounds"]["x"]) - 36.0, py_y, pos_y)

        self._blur_inspector_keep_selection(wid, bounds, chosen_tab)
        return {"ok": True, "tab": chosen_tab, "apply_all_requested": apply_all, "updates": updates}

    def _get_ax_dialogs(self) -> list[dict[str, Any]]:
        raw = self._osascript(
            f'''
tell application "System Events" to tell process "{self.cfg.process_name}"
  set outList to {{}}
  repeat with w in every window
    set wn to ""
    set ws to ""
    try
      set wn to (name of w) as string
    end try
    try
      set ws to (subrole of w) as string
    end try
    if ws is "AXDialog" or wn starts with "导出" then
      set p to position of w
      set s to size of w
      set end of outList to wn & "|" & ws & "|" & (item 1 of p) & "," & (item 2 of p) & "," & (item 1 of s) & "," & (item 2 of s)
    end if
  end repeat
  set AppleScript's text item delimiters to "\\n"
  return outList as string
end tell
''',
            mutate=False,
        )
        out: list[dict[str, Any]] = []
        for ln in raw.splitlines():
            if not ln.strip():
                continue
            parts = ln.split("|")
            if len(parts) < 3:
                continue
            px, py, pw, ph = [float(v) for v in parts[2].split(",")]
            out.append({"name": parts[0], "subrole": parts[1], "bounds": {"x": px, "y": py, "width": pw, "height": ph}})
        return out

    def _find_dropdown_popups(self) -> list[dict[str, Any]]:
        return [
            d
            for d in self._get_ax_dialogs()
            if not d["name"].startswith("导出")
            and 200.0 <= d["bounds"]["width"] <= 350.0
            and d["bounds"]["height"] >= 120.0
        ]

    def _open_export_dropdown_popup(
        self,
        elements: list[dict[str, Any]],
        desc: str,
        export_bounds: dict[str, Any],
        export_title: str | None = None,
        *,
        settle_sec: float = 0.42,
        raise_missing: bool = False,
    ) -> tuple[float, float, list[dict[str, Any]]] | None:
        """Click an ExportDialog dropdown and return `(cx, cy, popups)` with focus-recovery retry."""
        hits = [el for el in elements if el.get("description") == desc and el["bounds"]["width"] > 20]
        if not hits:
            if raise_missing:
                raise RuntimeError(f"ExportDialog dropdown '{desc}' not found")
            return None
        cx, cy = center_of(hits[0]["bounds"])
        win_title = export_title or self.cfg.app_name_zh
        self.raise_frontmost_window(win_title)
        self.mouse_click(cx, cy)
        self.guard.guarded_sleep(settle_sec)
        pops = self._find_dropdown_popups()
        if not pops:
            # Click dialog header safe zone to dismiss stray focus/popups, re-raise Export dialog, and retry.
            self.mouse_click(export_bounds["x"] + 80.0, export_bounds["y"] + 20.0)
            self.guard.guarded_sleep(0.25)
            self.raise_frontmost_window(win_title)
            self.mouse_click(cx, cy)
            self.guard.guarded_sleep(max(settle_sec, 0.45))
            pops = self._find_dropdown_popups()
        return cx, cy, pops

    def _probe_export_input_enabled(
        self,
        elements: list[dict[str, Any]],
        desc: str,
        export_bounds: dict[str, Any],
        export_title: str | None = None,
    ) -> bool:
        opened = self._open_export_dropdown_popup(
            elements, desc, export_bounds, export_title=export_title, settle_sec=0.38, raise_missing=False
        )
        if not opened:
            return False
        _, _, pops = opened
        if pops:
            self.mouse_click(export_bounds["x"] + 80.0, export_bounds["y"] + 20.0)
            self.guard.guarded_sleep(0.25)
            return True
        return False

    def _select_export_dropdown(
        self,
        elements: list[dict[str, Any]],
        desc: str,
        offset_y: int,
        export_bounds: dict[str, Any],
        export_title: str | None = None,
    ) -> dict[str, Any]:
        opened = self._open_export_dropdown_popup(
            elements, desc, export_bounds, export_title=export_title, settle_sec=0.42, raise_missing=True
        )
        assert opened is not None
        _, _, pops = opened
        if not pops:
            raise RuntimeError(f"Dropdown popup for '{desc}' did not open (section disabled?)")
        pb = pops[0]["bounds"]
        tx = pb["x"] + pb["width"] / 2.0
        ty = pb["y"] + float(offset_y)
        self.hover(tx, ty)
        self.guard.guarded_sleep(0.18)
        self.mouse_click(tx, ty)
        self.guard.guarded_sleep(0.35)
        still_open = self._find_dropdown_popups()
        if still_open:
            self.mouse_click(export_bounds["x"] + 80.0, export_bounds["y"] + 20.0)
            self.guard.guarded_sleep(0.25)
        return {"desc": desc, "popup_bounds": pb, "clicked": [round(tx, 1), round(ty, 1)], "closed": not still_open}

    def _ensure_export_section_enabled(
        self,
        elements: list[dict[str, Any]],
        group_el: dict[str, Any] | None,
        probe_desc: str,
        want_on: bool,
        export_bounds: dict[str, Any],
        export_title: str,
        label: str,
    ) -> bool:
        """Ensure an ExportDialog collapsible section matches `want_on` via verified probe-toggle-reprobe."""
        cur_on = self._probe_export_input_enabled(
            elements, probe_desc, export_bounds, export_title=export_title
        )
        if not group_el or cur_on == want_on:
            return cur_on
        gb = group_el["bounds"]
        for _ in range(2):
            self.raise_frontmost_window(export_title)
            self.mouse_click(gb["x"] + 10.0, gb["y"] + 12.0)
            self.guard.guarded_sleep(0.38)
            cur_on = self._probe_export_input_enabled(
                elements, probe_desc, export_bounds, export_title=export_title
            )
            if cur_on == want_on:
                return cur_on
        raise RuntimeError(f"Export dialog '{label}' section failed to reach enabled={want_on}")

    def _configure_export_dialog(
        self,
        export_win: dict[str, Any],
        sharpness: str | None = None,
        fps: float | str | None = None,
        fmt: str | None = None,
        bitrate: str | None = None,
        audio_only: bool = False,
        audio_fmt: str | None = None,
    ) -> dict[str, Any]:
        els = export_win["elements"]
        eb = export_win["bounds"]
        export_title = str(export_win.get("name") or "") or self.cfg.app_name_zh
        self.raise_frontmost_window(export_title)
        self.guard.guarded_sleep(0.2)
        actions: dict[str, Any] = {}

        vgrp = [el for el in els if el.get("description") == "automationvideoPanelSettingsGroup"]
        agrp = [el for el in els if el.get("description") == "automationaudioPanelSettingsGroup"]

        want_video = not audio_only
        want_audio = audio_only
        video_on = self._ensure_export_section_enabled(
            els, vgrp[0] if vgrp else None, "ExportSharpnessInput", want_video, eb, export_title, "video"
        )
        audio_on = self._ensure_export_section_enabled(
            els, agrp[0] if agrp else None, "AudioFormatInput", want_audio, eb, export_title, "audio"
        )
        actions["applied_toggles"] = {"video_on": video_on, "audio_on": audio_on}

        if audio_only:
            eff_audio_fmt = audio_fmt if audio_fmt is not None else fmt
            if eff_audio_fmt is not None:
                key = eff_audio_fmt.strip().lower().lstrip(".")
                if key not in EXPORT_AUDIO_FORMAT_OFFSETS:
                    raise ValueError(
                        f"Unsupported audio format '{eff_audio_fmt}', expected one of {sorted(EXPORT_AUDIO_FORMAT_OFFSETS)}"
                    )
                actions["audio_fmt"] = self._select_export_dropdown(
                    els, "AudioFormatInput", EXPORT_AUDIO_FORMAT_OFFSETS[key], eb, export_title=export_title
                )
            return actions

        if sharpness is not None:
            key = sharpness.strip().lower()
            if key not in EXPORT_SHARPNESS_OFFSETS:
                raise ValueError(
                    f"Unsupported sharpness '{sharpness}', expected one of {sorted(EXPORT_SHARPNESS_OFFSETS)}"
                )
            actions["sharpness"] = self._select_export_dropdown(
                els, "ExportSharpnessInput", EXPORT_SHARPNESS_OFFSETS[key], eb, export_title=export_title
            )
        if fmt is not None:
            key = fmt.strip().lower().lstrip(".")
            if key not in EXPORT_FORMAT_OFFSETS:
                raise ValueError(f"Unsupported video format '{fmt}', expected one of {sorted(EXPORT_FORMAT_OFFSETS)}")
            actions["fmt"] = self._select_export_dropdown(
                els, "ExportFormatInput", EXPORT_FORMAT_OFFSETS[key], eb, export_title=export_title
            )
        if fps is not None:
            fkey = str(fps).strip().lower().replace("fps", "").strip()
            if fkey.endswith(".0"):
                fkey = fkey[:-2]
            if fkey not in EXPORT_FPS_OFFSETS:
                raise ValueError(f"Unsupported fps '{fps}', expected one of {sorted(EXPORT_FPS_OFFSETS)}")
            actions["fps"] = self._select_export_dropdown(
                els, "FrameRateInput", EXPORT_FPS_OFFSETS[fkey], eb, export_title=export_title
            )
        if bitrate is not None:
            bkey = bitrate.strip()
            if bkey not in EXPORT_BITRATE_OFFSETS:
                raise ValueError(
                    f"Unsupported bitrate '{bitrate}', expected one of {sorted(EXPORT_BITRATE_OFFSETS)}"
                )
            actions["bitrate"] = self._select_export_dropdown(
                els, "ExportbitRateInput", EXPORT_BITRATE_OFFSETS[bkey], eb, export_title=export_title
            )
        return actions

    def _click_open_export_dialog(
        self, bx: float, by: float, *, max_clicks: int = 1
    ) -> list[dict[str, Any]]:
        """Raise the editor window, click TitleBarExportBtn, and poll briefly for ExportDialog."""
        for attempt in range(max_clicks):
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.guard.guarded_sleep(0.15 if attempt == 0 else 0.4)
            self.mouse_click(bx, by)
            for delay in (1.0, 0.65, 0.65):
                self.guard.guarded_sleep(delay)
                wins = self.get_export_windows_ax()
                if wins and wins[0].get("elements"):
                    return wins
                if wins and delay >= 0.65:
                    # Dialog shell appeared; keep polling briefly for its elements unless none exist.
                    continue
        return self.get_export_windows_ax()

    def restore_export_defaults(self) -> dict[str, Any]:
        wid, _, snap, _ = self._ready_state()
        nodes = list(walk_nodes(snap["tree"]))
        btn = [
            n
            for n in nodes
            if n.get("name") == "MainWindowTitleBarExportBtn" and (n.get("bounds") or {}).get("width", 0) > 0
        ]
        if not btn:
            raise RuntimeError("MainWindowTitleBarExportBtn not found in AX")
        bx, by = center_of(btn[0]["bounds"])
        export_wins = self._click_open_export_dialog(bx, by, max_clicks=2)
        if not export_wins or not export_wins[0].get("elements"):
            raise RuntimeError("ExportDialog did not open for restore_export_defaults")
        cfg = self._configure_export_dialog(export_wins[0], sharpness="1080P", fps=30, fmt="MP4", audio_only=False)
        dismissed = self.dismiss_export_dialogs()
        return {"restored": True, "config": cfg, "dismissed": dismissed}

    def _scan_vip_markers(self, elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for el in elements:
            blob = f"{el.get('name', '')} {el.get('title', '')} {el.get('description', '')} {el.get('value', '')}".lower()
            if any(m in blob for m in self.vip_markers):
                hits.append(el)
        return hits

    def _abort_or_fail_export(
        self,
        reason: str,
        pre_export_elements: list[dict[str, Any]],
        vip_hits: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.dismiss_export_dialogs()
        if not self.cfg.allow_paid:
            return {
                "ok": False,
                "aborted_vip_interlock": True,
                "reason": reason,
                "vip_hits": vip_hits or [],
                "pre_export_elements": pre_export_elements,
            }
        raise RuntimeError(f"Export aborted safely ({reason})")

    @staticmethod
    def _move_export_artifact(src: pathlib.Path, dst: pathlib.Path, *, overwrite: bool) -> None:
        """Move exported artifact to `dst`, atomically refusing to overwrite existing targets when `overwrite=False`."""
        src_res = src.resolve()
        dst_res = dst.resolve()
        if src_res == dst_res:
            return
        dst_res.parent.mkdir(parents=True, exist_ok=True)
        if overwrite:
            shutil.move(str(src), str(dst_res))
            return
        if dst_res.exists():
            raise RuntimeError(f"Export destination already exists (overwrite=False): {dst_res}")
        try:
            os.link(str(src_res), str(dst_res))
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                raise RuntimeError(f"Export destination already exists (overwrite=False): {dst_res}") from exc
            if exc.errno != errno.EXDEV:
                raise
            try:
                fd = os.open(str(dst_res), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError as exc2:
                raise RuntimeError(f"Export destination already exists (overwrite=False): {dst_res}") from exc2
            try:
                with open(src_res, "rb") as rf, os.fdopen(fd, "wb") as wf:
                    shutil.copyfileobj(rf, wf)
            except Exception:
                dst_res.unlink(missing_ok=True)
                raise
        src_res.unlink()

    def _inspect_post_export_dialogs(self) -> list[dict[str, Any]]:
        """Inspect non-main, non-ExportDialog AXDialog sheets (e.g. overwrite prompts or post-submit VIP alerts)."""
        proc_name = self.cfg.process_name
        app_zh = self.cfg.app_name_zh
        script = f'''
tell application "System Events"
  if not (exists process "{proc_name}") then return ""
  tell process "{proc_name}"
    set outList to {{}}
    repeat with w in every window
      try
        set wName to ""
        set wSub to ""
        try
          set wName to (name of w) as string
        end try
        try
          set wSub to (subrole of w) as string
        end try
        if wName is not "{app_zh}" and wName is not "打开" and (wName does not start with "导出") and wSub is "AXDialog" then
          set wSize to {{0, 0}}
          try
            set wSize to size of w
          end try
          set ww to (item 1 of wSize)
          set wh to (item 2 of wSize)
          if ww >= 140 and wh >= 100 then
            set txtList to {{}}
            set confirmCoord to ""
            set cancelCoord to ""
            repeat with el in every UI element of w
              set eCls to ""
              set eName to ""
              set eTitle to ""
              set eDesc to ""
              set eVal to ""
              try
                set eCls to (class of el) as string
              end try
              try
                set eName to (name of el) as string
              end try
              try
                set eTitle to (title of el) as string
              end try
              try
                set eDesc to (description of el) as string
              end try
              try
                set eVal to (value of el) as string
              end try
              set tok to eName & " " & eTitle & " " & eDesc & " " & eVal
              if tok is not "   " then set end of txtList to tok
              if eCls is "button" or eName contains "Btn" or eTitle contains "Btn" then
                try
                  set ep to position of el
                  set es to size of el
                  set cxStr to ((round ((item 1 of ep) + (item 1 of es) / 2)) as integer) as string
                  set cyStr to ((round ((item 2 of ep) + (item 2 of es) / 2)) as integer) as string
                  set cxy to cxStr & "," & cyStr
                  if tok contains "confirm" or tok contains "确定" or tok contains "确认" or tok contains "覆盖" then
                    set confirmCoord to cxy
                  else if tok contains "cancel" or tok contains "close" or tok contains "取消" or tok contains "关闭" then
                    set cancelCoord to cxy
                  end if
                end try
              end if
            end repeat
            set AppleScript's text item delimiters to " | "
            set txtBlob to txtList as string
            set AppleScript's text item delimiters to ""
            set end of outList to wName & "::" & txtBlob & "::" & confirmCoord & "::" & cancelCoord
          end if
        end if
      end try
    end repeat
    set AppleScript's text item delimiters to "\\n"
    return outList as string
  end tell
end tell
'''
        raw = self._osascript(script, mutate=False)
        dialogs: list[dict[str, Any]] = []
        for ln in raw.splitlines():
            ln = ln.strip()
            if not ln or "::" not in ln:
                continue
            parts = ln.split("::")
            if len(parts) < 4:
                continue
            wname, txt_blob, conf_s, canc_s = parts[0], parts[1], parts[2], parts[3]
            conf_xy = [float(v) for v in conf_s.split(",")] if conf_s and "," in conf_s else None
            canc_xy = [float(v) for v in canc_s.split(",")] if canc_s and "," in canc_s else None
            dialogs.append(
                {"name": wname, "text": txt_blob, "confirm_xy": conf_xy, "cancel_xy": canc_xy}
            )
        return dialogs

    def export_blind(
        self,
        title: str,
        dest_dir: str | pathlib.Path,
        timeout_sec: int = 60,
        sharpness: str | None = None,
        fps: float | str | None = None,
        fmt: str | None = None,
        bitrate: str | None = None,
        audio_only: bool = False,
        audio_fmt: str | None = None,
        overwrite: bool = False,
        hold_completion_sec: float = 0.0,
    ) -> dict[str, Any]:
        compile_plan([{"op": "export", "title": title, "dest_dir": str(dest_dir),
            "timeout_sec": timeout_sec, "sharpness": sharpness, "fps": fps, "fmt": fmt,
            "bitrate": bitrate, "audio_only": audio_only, "audio_fmt": audio_fmt,
            "overwrite": overwrite, "hold_completion_sec": hold_completion_sec}], self.cfg)
        hold_s = max(0.0, float(hold_completion_sec))
        if not math.isfinite(hold_s):
            raise ValueError("hold_completion_sec must be finite")
        dest = pathlib.Path(dest_dir).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        wid, _, snap, _ = self._ready_state()
        nodes = list(walk_nodes(snap["tree"]))
        btn = [
            n
            for n in nodes
            if n.get("name") == "MainWindowTitleBarExportBtn" and (n.get("bounds") or {}).get("width", 0) > 0
        ]
        start_ts = time.time()
        existing_sub_dirs: set[pathlib.Path] = {
            (d / title).resolve()
            for d in self.cfg.candidate_export_dirs
            if (d / title).exists()
        }

        export_wins = []
        if self._try_shortcut(wid, "exportVideo"):
            for _ in range(4):
                export_wins = self.get_export_windows_ax()
                if export_wins and export_wins[0].get("elements"):
                    break
                self.guard.guarded_sleep(0.12)
        if not export_wins or not export_wins[0].get("elements"):
            self._fallback_route("fallback_ax", "Export shortcut did not open readable export dialog")
            if not btn:
                raise RuntimeError("MainWindowTitleBarExportBtn not found in AX")
            bx, by = center_of(btn[0]["bounds"])
            export_wins = self._click_open_export_dialog(bx, by, max_clicks=1)
        if not export_wins or not export_wins[0].get("elements"):
            return self._route_result(self._abort_or_fail_export(
                "export_dialog_unreadable_while_allow_paid_false"
                if not self.cfg.allow_paid
                else "export_dialog_unreadable",
                [],
            ))

        pre_export_elements = export_wins[0]["elements"]
        eb = export_wins[0]["bounds"]
        self.raise_frontmost_window(export_wins[0]["name"])
        self.guard.guarded_sleep(0.25)

        if not self.cfg.allow_paid:
            vip_hits = self._scan_vip_markers(pre_export_elements)
            if vip_hits:
                return self._route_result(self._abort_or_fail_export("vip_marker_detected_in_export_dialog", pre_export_elements, vip_hits))

        extra_dirs: list[pathlib.Path] = []
        observed_non_mp4 = False
        for el in pre_export_elements:
            val = (el.get("value") or "").strip()
            if val.startswith("/") and ("." in pathlib.Path(val).name or "/" in val):
                p_val = pathlib.Path(val)
                if p_val.is_dir() and p_val not in extra_dirs:
                    extra_dirs.append(p_val)
                if p_val.parent not in extra_dirs:
                    extra_dirs.append(p_val.parent)
                for base_cand in (p_val, p_val.parent):
                    if (base_cand / title).exists():
                        existing_sub_dirs.add((base_cand / title).resolve())
                if p_val.suffix.lower() in (".mov", ".mxf"):
                    observed_non_mp4 = True

        effective_fmt = fmt
        if (not audio_only) and (effective_fmt is None) and observed_non_mp4:
            effective_fmt = "mp4"

        if audio_only:
            pref_ext = audio_fmt or fmt
            if pref_ext:
                clean_ext = f".{pref_ext.strip().lower().lstrip('.')}"
                candidate_exts: tuple[str, ...] = (clean_ext, ".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg")
            else:
                candidate_exts = (".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg")
        elif effective_fmt:
            candidate_exts = (f".{effective_fmt.strip().lower().lstrip('.')}", ".mp4")
        else:
            candidate_exts = (".mp4",)

        dest_res = dest.resolve()
        search_dirs = extra_dirs + [d for d in self.cfg.candidate_export_dirs if d not in extra_dirs]
        if not overwrite:
            for ext in (*candidate_exts, ".srt"):
                cand_dest = (dest_res / f"{title}{ext}").resolve()
                if cand_dest.exists():
                    raise RuntimeError(f"Export destination already exists (overwrite=False): {cand_dest}")

        # Stage under a fresh non-colliding stem if Jianying's sticky staging folder already holds `title`
        # (protects prior files in external export dirs and prevents the "文件已存在" confirmation modal).
        staging_dirs = [
            d for d in search_dirs if d.resolve() != dest_res and (d / title).resolve() != dest_res
        ]

        def _stem_collides(stem: str) -> bool:
            return any(
                (d / stem).exists() or any((d / f"{stem}{ext}").exists() for ext in (*candidate_exts, ".srt"))
                for d in staging_dirs
            )

        export_stem = title
        if _stem_collides(export_stem):
            seq = 0
            while True:
                suffix = f"_mcp_{os.getpid()}_{int(start_ts) % 10000}" + (f"_{seq}" if seq else "")
                cand_stem = f"{title}{suffix}"
                if not _stem_collides(cand_stem):
                    export_stem = cand_stem
                    break
                seq += 1

        needs_preset_config = (
            any(x is not None for x in (sharpness, fps, effective_fmt, bitrate, audio_fmt)) or audio_only
        )
        preset_actions: dict[str, Any] | None = None
        if needs_preset_config:
            preset_actions = self._configure_export_dialog(
                export_wins[0],
                sharpness=sharpness,
                fps=fps,
                fmt=effective_fmt,
                bitrate=bitrate,
                audio_only=audio_only,
                audio_fmt=audio_fmt,
            )
            export_wins_post = self.get_export_windows_ax()
            if not export_wins_post or not export_wins_post[0].get("elements"):
                return self._route_result(self._abort_or_fail_export(
                    "export_dialog_unreadable_after_preset_config",
                    pre_export_elements,
                ))
            pre_export_elements = export_wins_post[0]["elements"]
            eb = export_wins_post[0]["bounds"]
            if not self.cfg.allow_paid:
                vip_hits_post = self._scan_vip_markers(pre_export_elements)
                if vip_hits_post:
                    return self._route_result(self._abort_or_fail_export(
                        "vip_marker_detected_after_preset_config",
                        pre_export_elements,
                        vip_hits_post,
                    ))

        ok_btns = [
            el
            for el in pre_export_elements
            if el.get("name") == "ExportOkBtn" and (el.get("bounds") or {}).get("width", 0) > 20
        ]
        if not ok_btns:
            return self._route_result(self._abort_or_fail_export("export_ok_btn_missing_in_ax", pre_export_elements))

        name_inputs = [
            el
            for el in pre_export_elements
            if (el.get("description") == "ExportFileNameInput" or "text field" in str(el.get("class", "")).lower())
            and (el.get("bounds") or {}).get("width", 0) > 80
        ]
        if name_inputs:
            tx, ty = center_of(name_inputs[0]["bounds"])
        elif eb:
            tx, ty = eb["x"] + eb["width"] * 0.84, eb["y"] + 101.0
        else:
            return self._route_result(self._abort_or_fail_export("export_name_input_missing_in_ax", pre_export_elements))

        pre_existing_files: dict[pathlib.Path, tuple[int, int]] = {}
        for d in search_dirs:
            for nm in [f"{export_stem}{ext}" for ext in candidate_exts] + [f"{export_stem}.srt"]:
                for p in (d / nm, d / export_stem / nm):
                    if p.exists():
                        st_p = p.stat()
                        pre_existing_files[p.resolve()] = (st_p.st_mtime_ns, st_p.st_size)

        def _is_fresh_export_file(p: pathlib.Path) -> bool:
            if not p.exists():
                return False
            st_p = p.stat()
            prev = pre_existing_files.get(p.resolve())
            if prev is not None and (st_p.st_mtime_ns, st_p.st_size) == prev:
                return False
            return st_p.st_mtime >= start_ts - 1.0

        def _handle_post_submit_modals() -> dict[str, Any] | None:
            for dlg in self._inspect_post_export_dialogs():
                blob = dlg["text"].lower()
                if not self.cfg.allow_paid and any(m in blob for m in self.vip_markers):
                    if dlg.get("cancel_xy"):
                        self.mouse_click(*dlg["cancel_xy"])
                        self.guard.guarded_sleep(0.3)
                    return self._abort_or_fail_export(
                        "vip_marker_detected_after_export_submit",
                        pre_export_elements,
                        [{"name": dlg.get("name", ""), "text": dlg["text"]}],
                    )
                if any(k in blob for k in ("文件已存在", "是否覆盖", "already exists", "overwrite")):
                    if overwrite and dlg.get("confirm_xy"):
                        self.mouse_click(*dlg["confirm_xy"])
                        self.guard.guarded_sleep(0.4)
                    else:
                        if dlg.get("cancel_xy"):
                            self.mouse_click(*dlg["cancel_xy"])
                            self.guard.guarded_sleep(0.3)
                        self.dismiss_export_dialogs()
                        raise RuntimeError(
                            f"Export aborted: target file already exists for '{export_stem}' (overwrite=False)"
                        )
            return None

        with clipboard_guard(export_stem):
            self.mouse_click(tx, ty)
            self.guard.guarded_sleep(0.25)
            self._paste_and_commit(commit_return=False)

        ex, ey = center_of(ok_btns[0]["bounds"])
        self.mouse_click(ex, ey)

        ffprobe = self.cfg.ffprobe
        deadline = time.time() + timeout_sec
        found_path: pathlib.Path | None = None
        found_sub_dir: pathlib.Path | None = None
        last_size = -1
        stable_ticks = 0
        poll_tick = 0
        while time.time() < deadline:
            if poll_tick >= 1 and poll_tick % 2 == 1:
                abort_res = _handle_post_submit_modals()
                if abort_res is not None:
                    return self._route_result(abort_res)
            cand = None
            cand_dir = None
            for d in search_dirs:
                if not d.is_dir():
                    continue
                for ext in candidate_exts:
                    target_name = f"{export_stem}{ext}"
                    for p, sub_d in ((d / target_name, None), (d / export_stem / target_name, d / export_stem)):
                        if _is_fresh_export_file(p):
                            cand = p
                            cand_dir = sub_d
                            break
                    if cand:
                        break
                if cand:
                    break
            if cand and cand.exists():
                sz = cand.stat().st_size
                if sz > 0 and sz == last_size:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        ready_ok = True
                        if ffprobe:
                            probe = subprocess.run(
                                [ffprobe, "-v", "error", "-show_format", str(cand)],
                                capture_output=True,
                                text=True,
                            )
                            ready_ok = probe.returncode == 0
                        if ready_ok:
                            abort_res = _handle_post_submit_modals()
                            if abort_res is not None:
                                return self._route_result(abort_res)
                            found_path = cand
                            found_sub_dir = cand_dir
                            break
                else:
                    stable_ticks = 0
                last_size = sz
            poll_tick += 1
            time.sleep(1.0)

        if not found_path:
            raise RuntimeError(f"Timed out waiting for exported {title}{candidate_exts[0]} after {timeout_sec}s")

        if hold_s > 0:
            self.guard.guarded_sleep(hold_s)
        closed_modals = run_with_idle_resume(
            "export_close_modal", self.dismiss_export_dialogs, guard=self.guard, idempotent=True
        )
        wid2, _, obs2_data, _ = run_with_idle_resume(
            "export_post_ready", self._ready_state, guard=self.guard, idempotent=True
        )

        restore_info: dict[str, Any] | None = None
        if any(x is not None for x in (sharpness, fps, fmt, bitrate, audio_fmt)) or audio_only:
            restore_info = run_with_idle_resume(
                "export_restore_defaults",
                self.restore_export_defaults,
                guard=self.guard,
                idempotent=True,
            )

        found_res = found_path.resolve()
        final_dest = (dest / f"{title}{found_path.suffix}").resolve()
        if found_res != final_dest:
            self._move_export_artifact(found_path, final_dest, overwrite=overwrite)

        exported_srt_dest = None
        if found_sub_dir and found_sub_dir.is_dir():
            srt_cand = found_sub_dir / f"{export_stem}.srt"
            if _is_fresh_export_file(srt_cand):
                srt_dest = (dest / f"{title}.srt").resolve()
                self._move_export_artifact(srt_cand, srt_dest, overwrite=overwrite)
                exported_srt_dest = str(srt_dest)
            sub_res = found_sub_dir.resolve()
            final_parent_res = final_dest.parent.resolve()
            safe_to_rmdir = (
                sub_res not in existing_sub_dirs
                and sub_res != dest_res
                and sub_res not in dest_res.parents
                and sub_res != final_parent_res
                and sub_res not in final_parent_res.parents
            )
            if safe_to_rmdir and found_sub_dir.is_dir() and not any(found_sub_dir.iterdir()):
                found_sub_dir.rmdir()
        else:
            flat_srt = found_path.parent / f"{export_stem}.srt"
            if _is_fresh_export_file(flat_srt):
                srt_dest = (dest / f"{title}.srt").resolve()
                self._move_export_artifact(flat_srt, srt_dest, overwrite=overwrite)
                exported_srt_dest = str(srt_dest)

        return self._route_result({
            "ok": True,
            "aborted_vip_interlock": False,
            "exported_path": str(final_dest),
            "export_path": str(final_dest),
            "exported_srt_path": exported_srt_dest,
            "size_bytes": final_dest.stat().st_size,
            "closed_modals": closed_modals,
            "preset_actions": preset_actions,
            "defaults_restored": restore_info,
            "post_window_id": wid2,
            "post_ref_count": obs2_data.get("ref_count"),
            "pre_export_element_count": len(pre_export_elements),
            "hold_completion_sec": hold_s,
        })

    def import_fcpxml(self, abs_path: str, timeout_sec: float = 25.0) -> dict[str, Any]:
        self._verified_live_selection = None
        path = pathlib.Path(abs_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"FCPXML not found: {path}")

        self._last_selected_selector = None
        self._last_selected_clip = None
        draft_root = self.cfg.drafts_dir
        before_dirs = (
            {d.name for d in draft_root.iterdir() if d.is_dir() and not d.name.startswith(".")}
            if draft_root.is_dir()
            else set()
        )

        wid_h, _, snap_h = self._return_to_home_with_snap()
        home_nodes = list(walk_nodes(snap_h["tree"]))
        rbin = [
            n
            for n in home_nodes
            if (n.get("name") or "") == "automationrecycleBinBtn" and (n.get("bounds") or {}).get("width", 0) > 0
        ]
        if not rbin:
            raise RuntimeError("automationrecycleBinBtn anchor not found on Jianying Home Screen")
        rb = rbin[0]["bounds"]
        more_x = rb["x"] + rb["width"] + 18.0
        more_y = rb["y"] + rb["height"] / 2.0

        def _trigger_fcpxml_open() -> None:
            self.raise_frontmost_window(self.cfg.app_name_zh)
            self.hover(more_x, more_y)
            self.guard.guarded_sleep(0.2)
            self.mouse_click(more_x, more_y)
            self.guard.guarded_sleep(0.55)
            obs_m = self.observe(wid_h)
            m_nodes = list(walk_nodes(obs_m["data"]["snapshot"]["tree"]))
            imp_items = [
                n
                for n in m_nodes
                if n.get("role") == "menuitem"
                and ("PR" in (n.get("name") or "") or "FCP" in (n.get("name") or ""))
                and (n.get("bounds") or {}).get("width", 0) > 0
            ]
            if not imp_items:
                raise RuntimeError("Home '...' menu item '导入PR或FCP工程' not found in AX tree")
            self.mouse_click(*center_of(imp_items[0]["bounds"]))

        open_info = self._drive_open_panel_with_path(path, _trigger_fcpxml_open)

        wid_e = None
        bounds_e: dict[str, Any] = {}
        snap_e: dict[str, Any] = {}
        deadline = time.monotonic() + timeout_sec
        fallback_after = time.monotonic() + min(12.0, timeout_sec * 0.5)
        while time.monotonic() < deadline:
            self.guard.guarded_sleep(0.8)
            try:
                wc, bc = self.get_main_window()
                obs_c = self.observe(wc)
                sc = obs_c["data"]["snapshot"]
                nds_c = list(walk_nodes(sc["tree"]))
                if self._is_editor_snapshot(nds_c):
                    wid_e, bounds_e, snap_e = wc, bc, sc
                    break
                if time.monotonic() >= fallback_after:
                    cur_dirs = (
                        {d.name for d in draft_root.iterdir() if d.is_dir() and not d.name.startswith(".")}
                        if draft_root.is_dir()
                        else set()
                    )
                    cand_new = sorted(cur_dirs - before_dirs)
                    if cand_new:
                        target_draft = path.stem if path.stem in cand_new else cand_new[0]
                        if self._find_draft_card(nds_c, target_draft):
                            wid_e, bounds_e, snap_e = self._open_draft_from_home(wc, bc, sc, target_draft)
                            break
            except UserTouchYield:
                raise
            except Exception:
                pass
        if not wid_e:
            raise RuntimeError(f"Timed out waiting for imported FCPXML draft to open in editor: {path}")

        dismissed = self.dismiss_blocking_modals()
        after_dirs = (
            {d.name for d in draft_root.iterdir() if d.is_dir() and not d.name.startswith(".")}
            if draft_root.is_dir()
            else set()
        )
        new_names = sorted(after_dirs - before_dirs)
        primary_name = (
            new_names[0]
            if len(new_names) == 1
            else (path.stem if path.stem in new_names else (new_names[0] if new_names else None))
        )
        primary_dir = str(draft_root / primary_name) if primary_name else None

        st = self.extract_status(wid_e, bounds_e, snap_e, pane="auto")
        return {
            **open_info,
            "window_id": wid_e,
            "dismissed_modals": dismissed,
            "new_draft_names": new_names,
            "primary_draft_name": primary_name,
            "primary_draft_dir": primary_dir,
            "before_draft_count": len(before_dirs),
            "after_draft_count": len(after_dirs),
            "timeline_mode": st["timeline_mode"],
            "timeline_root_count": st["timeline_root_count"],
            "track_counts": st["track_counts"],
            "total_progress": st["total_progress"],
        }

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MCP server registration wiring all Jianying tools and resources."""

from __future__ import annotations

import json
import time
from typing import Any

from . import __version__
from .bridge import CANVAS_RATIO_DESC_MAP, COLOR_ADJUST_SLIDER_INDEX, JianyingBridge
from .catalog import read_catalog_resource, search_catalog
from .config import RuntimeConfig, get_config, health_check
from .compiler import PLAN_STEP_SCHEMA, compile_keymap, compile_plan, export_legacy_cmd_keys
from .fcpxml_builder import FCPXML_BUILD_INPUT_SCHEMA, build_fcpxml
from .idle_guard import run_with_idle_resume
from .keymap import get_keymap_status, install_keymap, read_shortcuts_resource, rollback_keymap
from .protocol import McpStdioServer
from .report import ReportSessionLedger, generate_dual_report, get_report_schema


def create_server(cfg: RuntimeConfig | None = None) -> McpStdioServer:
    """Create and configure the jianying-mcp stdio server with all tools and resources."""
    c = cfg or get_config()
    keymap = compile_keymap(c)
    keyboard_ids = set(keymap["keyboard_commands"])
    keyboard_commands = sorted(keyboard_ids | set(export_legacy_cmd_keys(c)) | {
        alias for alias, command_id in keymap["aliases"].items()
        if command_id in keyboard_ids
    })
    bridge = JianyingBridge(cfg=c)
    ledger = ReportSessionLedger()
    srv = McpStdioServer(server_name="jianying-mcp", version=__version__)

    def _add_traced_tool(name: str, description: str, input_schema: dict[str, Any], handler: Any) -> None:
        def _wrapped(args: dict[str, Any]) -> Any:
            t0 = time.perf_counter()
            try:
                out = handler(args)
            except Exception as exc:
                partial_result = None
                pending, seen = [exc], set()
                while pending:
                    current = pending.pop()
                    if current is None or id(current) in seen:
                        continue
                    seen.add(id(current))
                    partial_result = getattr(current, "partial_result", None)
                    if partial_result is not None:
                        break
                    pending.extend([current.__context__, current.__cause__])
                ledger.record_operation(
                    name,
                    args,
                    result=partial_result,
                    status="error",
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error=str(exc),
                )
                raise
            is_aborted_or_failed = isinstance(out, dict) and out.get("ok") is False
            if is_aborted_or_failed:
                op_status = "aborted" if out.get("aborted_vip_interlock") else "error"
                op_err = str(
                    out.get("error")
                    or out.get("reason")
                    or ("VIP/付费内容自动拦截中止" if out.get("aborted_vip_interlock") else "工具返回 ok=False")
                )
            else:
                op_status = "ok"
                op_err = None
            ledger.record_operation(
                name,
                args,
                result=out,
                status=op_status,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error=op_err,
            )
            return out

        srv.add_tool(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=_wrapped,
        )

    def _gui(step: str, fn, *, idempotent: bool = False):
        return run_with_idle_resume(step, fn, guard=bridge.guard, idempotent=idempotent)

    # 1. Diagnostics & Lifecycle
    _add_traced_tool(
        name="jianying_health_check",
        description="Check Jianying Pro installation, bundled agent-desktop binary, ffmpeg/ffprobe, data catalogs, and IdleYieldGuard settings without touching GUI windows.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda args: health_check(c),
    )

    _add_traced_tool(
        name="jianying_get_timeline_status",
        description="Inspect the open Jianying editor timeline (automatically detects single-pane vs dual-pane layout), current/total timecodes, playhead position, track counts, and inspector sample.",
        input_schema={
            "type": "object",
            "properties": {
                "pane": {
                    "type": "string",
                    "enum": ["auto", "right", "left"],
                    "default": "auto",
                    "description": "Target timeline pane ('auto' uses single pane or rightmost pane in dual-pane drafts).",
                }
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:get_timeline_status",
            lambda: bridge.get_timeline_status(pane=args.get("pane", "auto")),
            idempotent=True,
        ),
    )

    _add_traced_tool(
        name="jianying_open_draft",
        description="Return cleanly to the Jianying Home Screen and open a named local draft into the editor.",
        input_schema={
            "type": "object",
            "required": ["draft_name"],
            "properties": {
                "draft_name": {"type": "string", "description": "Exact draft name shown on Jianying Home Screen."},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:open_draft",
            lambda: bridge.open_draft(args["draft_name"], pane=args.get("pane", "auto")),
            idempotent=True,
        ),
    )

    _add_traced_tool(
        name="jianying_return_home",
        description="Return cleanly from the Jianying editor to the Home Screen via the macOS menu bar.",
        input_schema={
            "type": "object",
            "properties": {"timeout_sec": {"type": "number", "default": 25.0}},
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:return_home",
            lambda: bridge.return_to_home(timeout_sec=float(args.get("timeout_sec", 25.0))),
            idempotent=True,
        ),
    )

    # 2. FCPXML & Ingestion
    _add_traced_tool(
        name="jianying_build_fcpxml",
        description="Generate a frame-exact FCPXML 1.11 timeline XML file from clip source-timerange slices (offline, probes source media via ffprobe unless overrides are supplied).",
        input_schema=FCPXML_BUILD_INPUT_SCHEMA,
        handler=lambda args: build_fcpxml(
            output_path=args["output_path"],
            clips=args.get("clips"),
            source_path=args.get("source_path"),
            project_name=args.get("project_name", "jianying_project"),
            event_name=args.get("event_name", "Jianying MCP Event"),
            fps=args.get("fps"),
            width=args.get("width"),
            height=args.get("height"),
            media_overrides=args.get("media_overrides"),
            cfg=c,
        ),
    )

    _add_traced_tool(
        name="jianying_import_fcpxml",
        description="Headlessly import an FCPXML 1.11 file via Jianying Home '...' -> '导入PR或FCP工程' and capture the newly created draft identity.",
        input_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Absolute path to .fcpxml file."},
                "timeout_sec": {"type": "number", "default": 25.0},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:import_fcpxml",
            lambda: bridge.import_fcpxml(args["path"], timeout_sec=float(args.get("timeout_sec", 25.0))),
        ),
    )

    _add_traced_tool(
        name="jianying_import_media",
        description="Import a local video, audio, or image file into the Jianying media library and optionally add it to the timeline.",
        input_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Absolute path to local media file."},
                "add_to_timeline": {"type": "boolean", "default": False},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:import_media",
            lambda: bridge.import_media(
                args["path"],
                add_to_timeline=args.get("add_to_timeline", False),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_import_srt",
        description="Import a UTF-8 .srt subtitle file into the active Jianying draft and optionally add it to the timeline.",
        input_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Absolute path to .srt file."},
                "add_to_timeline": {"type": "boolean", "default": False},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:import_srt",
            lambda: bridge.import_srt(
                args["path"],
                add_to_timeline=args.get("add_to_timeline", False),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_edit_subtitle",
        description="Select a subtitle clip on MTLSTextP by index and replace its text via automationtextArea.",
        input_schema={
            "type": "object",
            "required": ["index", "text"],
            "properties": {
                "index": {"type": "integer", "minimum": 0},
                "text": {"type": "string"},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:edit_subtitle",
            lambda: bridge.edit_subtitle(
                int(args["index"]), args["text"], pane=args.get("pane", "auto")
            ),
        ),
    )

    # 3. Timeline & Inspector
    _add_traced_tool(
        name="jianying_seek",
        description="Move the Jianying playhead to an exact HH:MM:SS:FF timecode verified against AX progress nodes.",
        input_schema={
            "type": "object",
            "required": ["timecode"],
            "properties": {
                "timecode": {"type": "string", "description": "Target timecode in HH:MM:SS:FF format."},
                "fps": {"type": "integer", "default": 30},
                "keep_selection": {"type": "boolean", "default": False},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:seek",
            lambda: bridge.seek_tc(
                args["timecode"],
                fps=int(args.get("fps", 30)),
                keep_selection=args.get("keep_selection", False),
                pane=args.get("pane", "auto"),
            ),
            idempotent=True,
        ),
    )

    _add_traced_tool(
        name="jianying_select_clip",
        description="Select a timeline clip by AX track prefix (e.g. MTLSVideoP, MTLSAudioP, MTLSTextP) and zero-based index.",
        input_schema={
            "type": "object",
            "required": ["prefix"],
            "properties": {
                "prefix": {"type": "string", "description": "Track prefix such as MTLSVideoP, MTLSAudioP, MTLSTextP."},
                "clip_name": {"type": "string", "description": "Exact filename or visible clip name substring."},
                "index": {"type": "integer", "default": 0, "minimum": 0},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:select_clip",
            lambda: bridge.select_clip(
                args["prefix"], index=int(args.get("index", 0)),
                clip_name=args.get("clip_name"), pane=args.get("pane", "auto")
            ),
            idempotent=True,
        ),
    )

    _add_traced_tool(
        name="jianying_timeline_command",
        description="Execute a verified Jianying timeline shortcut command (cut, batch-cut, trim-left, trim-right, detach-audio, freeze, main-magnet, auto-snap, undo, redo, etc.).",
        input_schema={
            "type": "object",
            "required": ["cmd"],
            "properties": {
                "cmd": {"type": "string", "enum": keyboard_commands},
                "keep_selection": {"type": "boolean", "description": "Omit to automatically preserve selection for editing commands."},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            f"mcp:timeline_cmd:{args['cmd']}",
            lambda: bridge.timeline_cmd(
                args["cmd"],
                keep_selection=args.get("keep_selection"),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_shortcut",
        description="Execute any keyboard Custom1 command ID or short alias, preserving clip selection by default and optionally verifying a track count increase.",
        input_schema={
            "type": "object",
            "required": ["command"],
            "properties": {
                "command": {"type": "string", "enum": keyboard_commands},
                "keep_selection": {"type": "boolean", "default": True},
                "verify_track_delta": {"type": "string", "description": "Track prefix whose clip count must increase."},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            f"mcp:shortcut:{args['command']}",
            lambda: bridge.run_shortcut(
                args["command"],
                keep_selection=args.get("keep_selection", True),
                verify_track_delta=args.get("verify_track_delta"),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_cut_clip",
        description="Select a clip by filename or index, optionally seek while retaining selection, then split it and verify the clip count increased.",
        input_schema={
            "type": "object",
            "properties": {
                "clip_name": {"type": "string"},
                "index": {"type": "integer", "minimum": 0, "default": 0},
                "track_prefix": {"type": "string", "default": "MTLSVideoP"},
                "timecode": {"type": "string"},
                "batch": {"type": "boolean", "default": False},
                "fps": {"type": "integer", "minimum": 1, "default": 30},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:cut_clip",
            lambda: bridge.cut_clip(
                clip_name=args.get("clip_name"),
                index=int(args.get("index", 0)),
                track_prefix=args.get("track_prefix", "MTLSVideoP"),
                timecode=args.get("timecode"),
                batch=args.get("batch", False),
                fps=int(args.get("fps", 30)),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    plan_schema = {
        "type": "object",
        "required": ["ops"],
        "properties": {
            "ops": {
                "type": "array",
                "items": PLAN_STEP_SCHEMA,
            },
        },
        "additionalProperties": False,
    }
    _add_traced_tool(
        name="jianying_compile_plan",
        description="Read-only offline compiler: lower high-level operations into a deterministic Custom1 shortcut-first plan and report shortcut usage statistics without touching the GUI.",
        input_schema=plan_schema,
        handler=lambda args: compile_plan(args["ops"], c),
    )
    def _run_compiled_plan(args: dict[str, Any]) -> dict[str, Any]:
        # Validate the whole plan before even entering the GUI/idle wrapper.
        plan = compile_plan(args["ops"], c)
        pane = args.get("pane", "auto")
        if not isinstance(pane, str) or pane not in {"auto", "right", "left"}:
            raise ValueError("pane must be auto, right, or left")
        options = {}
        if "strict_shortcuts" in args:
            if type(args["strict_shortcuts"]) is not bool:
                raise ValueError("strict_shortcuts must be a boolean")
            options["strict_shortcuts"] = args["strict_shortcuts"]
        execute = lambda: bridge.execute_compiled_plan(args["ops"], pane=pane, **options)
        if all(step["readiness"] == "offline" for step in plan["steps"]):
            return execute()
        return _gui("mcp:run_compiled_plan", execute)

    _add_traced_tool(
        name="jianying_run_compiled_plan",
        description="Validate and execute an ordered shortcut-first action plan with per-step readiness and postcondition verification.",
        input_schema={
            **plan_schema,
            "properties": {
                **plan_schema["properties"],
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
                "strict_shortcuts": {"type": "boolean", "default": False},
            },
        },
        handler=_run_compiled_plan,
    )

    _add_traced_tool(
        name="jianying_set_transform",
        description="Set Video Inspector Transform properties (scale %, pos_x, pos_y, rotate deg) and optionally add a keyframe at the current playhead.",
        input_schema={
            "type": "object",
            "properties": {
                "scale": {"type": "number"},
                "pos_x": {"type": "number"},
                "pos_y": {"type": "number"},
                "rotate": {"type": "number"},
                "keyframe": {"type": "boolean", "default": False},
                "keyframe_mode": {"type": "string", "enum": ["individual", "group", "shortcut"], "default": "individual"},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:set_transform",
            lambda: bridge.set_transform(
                scale=args.get("scale"),
                pos_x=args.get("pos_x"),
                pos_y=args.get("pos_y"),
                rotate=args.get("rotate"),
                keyframe=args.get("keyframe", False),
                keyframe_mode=args.get("keyframe_mode", "individual"),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_read_transform",
        description="Read current Scale, Position X/Y, and Rotate values from the Video Inspector at the current playhead.",
        input_schema={
            "type": "object",
            "properties": {"pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"}},
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:read_transform",
            lambda: bridge.read_transform(pane=args.get("pane", "auto")),
            idempotent=True,
        ),
    )

    _add_traced_tool(
        name="jianying_set_speed",
        description="Set uniform playback speed on the selected clip via the Speed Inspector.",
        input_schema={
            "type": "object",
            "required": ["speed"],
            "properties": {
                "speed": {"type": "number", "exclusiveMinimum": 0},
                "tone_change": {"type": "boolean"},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:set_speed",
            lambda: bridge.set_speed(
                float(args["speed"]),
                tone_change=args.get("tone_change"),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_set_clip_animation",
        description="Set a free In/Out/Combo clip animation (入场 / 出场 / 组合) under video_animation, enforcing allow_paid safety and optionally setting duration (seconds).",
        input_schema={
            "type": "object",
            "required": ["card_name"],
            "properties": {
                "category": {"type": "string", "enum": ["入场", "出场", "组合"], "default": "入场"},
                "card_name": {"type": "string", "minLength": 1},
                "duration_s": {"type": "number", "exclusiveMinimum": 0},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:set_clip_animation",
            lambda: bridge.set_clip_animation(
                category=args.get("category", "入场"), card_name=args["card_name"],
                duration_s=args.get("duration_s"), pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_set_audio_inspector",
        description="Adjust Volume (dB), Fade In (s), Fade Out (s), or Mute on the selected video/audio clip.",
        input_schema={
            "type": "object",
            "properties": {
                "volume_db": {"type": "number"},
                "fade_in_s": {"type": "number", "minimum": 0},
                "fade_out_s": {"type": "number", "minimum": 0},
                "mute": {"type": "boolean", "default": False},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:set_audio_inspector",
            lambda: bridge.set_audio_inspector(
                volume_db=args.get("volume_db"),
                fade_in_s=args.get("fade_in_s"),
                fade_out_s=args.get("fade_out_s"),
                mute=args.get("mute", False),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_set_visual_properties",
        description="Set project canvas ratio (e.g. '16:9', '9:16', '1:1', '4:3', '3:4'), clip opacity (0-100), blend mode (e.g. '正常', '滤色'), or horizontal mirror toggle.",
        input_schema={
            "type": "object",
            "properties": {
                "canvas_ratio": {"type": "string", "enum": sorted(CANVAS_RATIO_DESC_MAP.keys())},
                "opacity": {"type": "number", "minimum": 0, "maximum": 100},
                "mirror": {"type": "boolean"},
                "blend_mode": {"type": "string"},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:set_visual_properties",
            lambda: bridge.set_visual_properties(
                canvas_ratio=args.get("canvas_ratio"),
                opacity=args.get("opacity"),
                mirror=args.get("mirror"),
                blend_mode=args.get("blend_mode"),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_reverse_clip",
        description="Reverse the selected video clip via timeline toolbar 'reverse' and wait for completion.",
        input_schema={
            "type": "object",
            "properties": {
                "timeout_sec": {"type": "number", "default": 30.0},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:reverse_clip",
            lambda: bridge.reverse_clip(
                timeout_sec=float(args.get("timeout_sec", 30.0)),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_compound_clip",
        description="Create (Alt+G) or dissolve (Alt+Shift+G) a compound clip on the active timeline.",
        input_schema={
            "type": "object",
            "properties": {
                "dissolve": {"type": "boolean", "default": False},
                "select_all": {"type": "boolean", "default": False},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:compound_clip",
            lambda: bridge.compound_clip(
                dissolve=args.get("dissolve", False),
                select_all=args.get("select_all", False),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_copy_paste_attributes",
        description="Copy attributes (Cmd+Shift+C) from src_index clip and/or paste attributes (Cmd+Shift+V + confirm) onto dst_index clip.",
        input_schema={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["copy", "paste", "copy_and_paste"], "default": "copy_and_paste"},
                "src_index": {"type": "integer", "default": 0, "minimum": 0},
                "dst_index": {"type": "integer", "default": 1, "minimum": 0},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:copy_paste_attributes",
            lambda: bridge.copy_paste_attributes(
                mode=args.get("mode", "copy_and_paste"),
                src_index=int(args.get("src_index", 0)),
                dst_index=int(args.get("dst_index", 1)),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    def _color_adjust_handler(args: dict[str, Any]) -> dict[str, Any]:
        merged: dict[str, float] = {}
        if isinstance(args.get("params"), dict):
            for k, v in args["params"].items():
                if v is not None:
                    merged[str(k)] = float(v)
        for key in COLOR_ADJUST_SLIDER_INDEX:
            if key in args and args[key] is not None:
                merged[key] = float(args[key])
        if not merged:
            raise ValueError("Provide 'params' dict or at least one color adjustment key (e.g. saturation, brightness)")
        return _gui(
            "mcp:set_color_adjust",
            lambda: bridge.set_color_adjust(merged, pane=args.get("pane", "auto")),
        )

    color_top_props = {k: {"type": "number"} for k in COLOR_ADJUST_SLIDER_INDEX if k.isascii()}
    color_param_props = {k: {"type": "number"} for k in COLOR_ADJUST_SLIDER_INDEX}

    _add_traced_tool(
        name="jianying_set_color_adjust",
        description="Adjust Basic Color sliders under video_adjust -> 基础 (temp, temperature, tint, saturation, vibrance, brightness, contrast, highlight, shadow, light_sense, whites, blacks, sharpen, clarity, particles, vignette, fade).",
        input_schema={
            "type": "object",
            "properties": {
                "params": {
                    "type": "object",
                    "description": "Mapping of color slider name to numeric value (e.g. {'saturation': -100, 'contrast': 10}).",
                    "properties": color_param_props,
                    "additionalProperties": False,
                },
                **color_top_props,
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=_color_adjust_handler,
    )

    _add_traced_tool(
        name="jianying_style_subtitles",
        description="Style subtitle clip(s) under text_text -> 基础 (font_size, pos_x, pos_y, apply_all).",
        input_schema={
            "type": "object",
            "properties": {
                "font_size": {"type": "number", "exclusiveMinimum": 0},
                "pos_x": {"type": "number"},
                "pos_y": {"type": "number"},
                "apply_all": {"type": "boolean", "default": True},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:style_subtitles",
            lambda: bridge.style_subtitles(
                font_size=args.get("font_size"),
                pos_x=args.get("pos_x"),
                pos_y=args.get("pos_y"),
                apply_all=args.get("apply_all", True),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_apply_panel_card",
        description="Switch left panel tab (e.g. 特效, 转场, 滤镜, 贴纸, 音频, 文本, 调节), optionally search by exact card name, enforce allow_paid safety, and add to the timeline.",
        input_schema={
            "type": "object",
            "required": ["tab", "card_name"],
            "properties": {
                "tab": {"type": "string", "description": "Panel tab name such as 特效, 转场, 滤镜, 贴纸, 音频, 文本, 调节."},
                "card_name": {"type": "string", "description": "Exact card name to match and add."},
                "category": {"type": "string", "description": "Optional left-tree main category."},
                "subcategory": {"type": "string", "description": "Optional left-tree subcategory."},
                "search_query": {"type": "string", "description": "Optional override search query (defaults to card_name when search box is available; pass empty string to skip search)."},
                "pane": {"type": "string", "enum": ["auto", "right", "left"], "default": "auto"},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:apply_panel_card",
            lambda: bridge.apply_panel_card(
                tab=args["tab"],
                card_name=args["card_name"],
                category=args.get("category"),
                subcategory=args.get("subcategory"),
                search_query=args.get("search_query"),
                pane=args.get("pane", "auto"),
            ),
        ),
    )

    # 4. Blind Export
    _add_traced_tool(
        name="jianying_export",
        description="Headlessly export the active timeline with VIP/credit interlock, optional resolution/fps/format/bitrate/audio-only presets, and automatic export-default restoration.",
        input_schema={
            "type": "object",
            "required": ["title", "dest_dir"],
            "properties": {
                "title": {"type": "string", "description": "Export filename stem (without extension)."},
                "dest_dir": {"type": "string", "description": "Destination directory for exported media (and .srt if subtitles present)."},
                "timeout_sec": {"type": "integer", "default": 60},
                "sharpness": {"type": "string", "enum": ["480p", "720p", "1080p", "2k", "4k", "8k", "原始"]},
                "fps": {"type": ["number", "string"]},
                "fmt": {"type": "string", "description": "Video format (mp4/mov/mxf) or audio format (mp3/wav/aac/flac) when audio_only=true."},
                "audio_fmt": {"type": "string", "description": "Explicit audio format (mp3/wav/aac/flac) when audio_only=true."},
                "bitrate": {"type": "string", "enum": ["更低", "推荐", "更高"]},
                "audio_only": {"type": "boolean", "default": False},
                "hold_completion_sec": {"type": "number", "minimum": 0, "default": 0.0, "description": "Optional seconds to keep the export completion dialog visible before closing."},
            },
            "additionalProperties": False,
        },
        handler=lambda args: _gui(
            "mcp:export",
            lambda: bridge.export_blind(
                title=args["title"],
                dest_dir=args["dest_dir"],
                timeout_sec=int(args.get("timeout_sec", 60)),
                sharpness=args.get("sharpness"),
                fps=args.get("fps"),
                fmt=args.get("fmt"),
                bitrate=args.get("bitrate"),
                audio_only=args.get("audio_only", False),
                audio_fmt=args.get("audio_fmt"),
                hold_completion_sec=float(args.get("hold_completion_sec", 0.0)),
            ),
        ),
    )

    _add_traced_tool(
        name="jianying_restore_export_defaults",
        description="Open Jianying ExportDialog and restore default 1080p, 30fps, mp4, video ON / audio-only OFF settings.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda args: _gui(
            "mcp:restore_export_defaults",
            bridge.restore_export_defaults,
            idempotent=True,
        ),
    )

    # 5. Catalog & Keymap
    _add_traced_tool(
        name="jianying_search_catalog",
        description="Search the bundled 8-dimensional semantic catalog of verified Jianying effects and transitions (offline, zero GUI, zero video files).",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": ["video_effect", "transition", "body_effect", "text_template", "filter"]},
                "category": {"type": "string"},
                "entitlement": {"type": "string", "enum": ["free", "VIP", "SVIP", "credits", "unknown"]},
                "safe_subtitles_only": {"type": "boolean", "default": False},
                "hazard_free_only": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
        handler=lambda args: search_catalog(
            query=args.get("query", ""),
            kind=args.get("kind"),
            category=args.get("category"),
            entitlement=args.get("entitlement"),
            safe_subtitles_only=args.get("safe_subtitles_only", False),
            hazard_free_only=args.get("hazard_free_only", False),
            limit=int(args.get("limit", 20)),
            cfg=c,
        ),
    )

    _add_traced_tool(
        name="jianying_keymap_status",
        description="Validate bundled Custom1 123-action keymap profile and inspect live Jianying Shortcut/ config without modifying files.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda args: get_keymap_status(c),
    )

    _add_traced_tool(
        name="jianying_keymap_install",
        description="Back up live Jianying Shortcut/ config and install/activate bundled Custom1 AI keymap (refuses while Jianying main app is running).",
        input_schema={
            "type": "object",
            "properties": {
                "activate": {"type": "boolean", "default": True},
                "backup_dir": {"type": "string", "description": "Optional custom backup directory path."},
            },
            "additionalProperties": False,
        },
        handler=lambda args: install_keymap(
            activate=args.get("activate", True),
            backup_dir=args.get("backup_dir"),
            cfg=c,
        ),
    )

    _add_traced_tool(
        name="jianying_keymap_rollback",
        description="Restore Jianying Shortcut/ and keymapSettings from a prior backup directory (refuses while Jianying main app is running).",
        input_schema={
            "type": "object",
            "required": ["backup_dir"],
            "properties": {"backup_dir": {"type": "string"}},
            "additionalProperties": False,
        },
        handler=lambda args: rollback_keymap(backup_dir=args["backup_dir"], cfg=c),
    )

    # 6. Dual-Format Execution Reports
    _add_traced_tool(
        name="jianying_start_report_session",
        description="Reset and initialize the session ledger for dual execution reporting (project title, theme, target aspect ratio, duration, and credit baseline).",
        input_schema={
            "type": "object",
            "properties": {
                "project_title": {"type": "string", "default": "剪映自动化剪辑任务"},
                "theme": {"type": "string", "default": ""},
                "aspect_ratio": {"type": "string", "default": ""},
                "target_duration_s": {"type": "number", "minimum": 0},
                "credits_before": {"type": "number"},
                "credits_budget_pool": {"type": "number"},
                "notes": {"type": "string", "default": ""},
            },
            "additionalProperties": False,
        },
        handler=lambda args: ledger.reset(
            project_title=args.get("project_title", "剪映自动化剪辑任务"),
            theme=args.get("theme", ""),
            aspect_ratio=args.get("aspect_ratio", ""),
            target_duration_s=args.get("target_duration_s"),
            credits_before=args.get("credits_before"),
            credits_budget_pool=args.get("credits_budget_pool"),
            notes=args.get("notes", ""),
        ),
    )

    _add_traced_tool(
        name="jianying_record_media_selection",
        description="Record a selected source clip, intro/outro card, or BGM track with timerange and rationale into the active report ledger (zero GUI/AI re-recognition).",
        input_schema={
            "type": "object",
            "required": ["source_path"],
            "properties": {
                "source_path": {"type": "string"},
                "source_start_s": {"type": "number", "default": 0.0, "minimum": 0},
                "source_end_s": {"type": "number", "minimum": 0},
                "timeline_start_s": {"type": "number", "minimum": 0},
                "timeline_end_s": {"type": "number", "minimum": 0},
                "reason": {"type": "string", "default": ""},
                "role": {"type": "string", "default": "正片镜头"},
                "clip_name": {"type": "string", "default": ""},
            },
            "additionalProperties": False,
        },
        handler=lambda args: ledger.record_media_selection(
            source_path=args["source_path"],
            source_start_s=float(args.get("source_start_s", 0.0)),
            source_end_s=args.get("source_end_s"),
            timeline_start_s=args.get("timeline_start_s"),
            timeline_end_s=args.get("timeline_end_s"),
            reason=args.get("reason", ""),
            role=args.get("role", "正片镜头"),
            clip_name=args.get("clip_name", ""),
        ),
    )

    _add_traced_tool(
        name="jianying_get_session_trace",
        description="Read the live execution trace (recorded clips, tools executed, transitions/effects/subtitles, and IdleYieldGuard yield count) without modifying state.",
        input_schema={
            "type": "object",
            "properties": {"anonymize_paths": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
        handler=lambda args: ledger.build_report_data(
            yield_events=list(bridge.guard.yield_events),
            anonymize_paths=args.get("anonymize_paths", False),
        ),
    )

    _add_traced_tool(
        name="jianying_generate_report",
        description="Write dual reports (human-readable Chinese HTML + Markdown and machine-readable JSON). When open_human_report=true, opens ONLY the human report via macOS 'open'.",
        input_schema={
            "type": "object",
            "required": ["output_dir"],
            "properties": {
                "output_dir": {"type": "string"},
                "stem": {"type": "string", "default": "jianying_edit"},
                "open_human_report": {"type": "boolean", "default": False},
                "anonymize_paths": {"type": "boolean", "default": False},
                "extra_advice": {"type": "array", "items": {"type": "string"}},
                "overrides": {
                    "type": "object",
                    "properties": {
                        "project_title": {"type": "string"},
                        "theme": {"type": "string"},
                        "duration_s": {"type": "number", "minimum": 0},
                        "aspect_ratio": {"type": "string"},
                        "resolution": {"type": "string"},
                        "export_format": {"type": "string"},
                        "export_path": {"type": "string"},
                        "credits_before": {"type": "number", "minimum": 0},
                        "credits_after": {"type": "number", "minimum": 0},
                        "credits_spent": {"type": "number", "minimum": 0},
                        "notes": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
        handler=lambda args: generate_dual_report(
            ledger,
            output_dir=args["output_dir"],
            stem=args.get("stem", "jianying_edit"),
            yield_events=list(bridge.guard.yield_events),
            extra_advice=args.get("extra_advice"),
            overrides=args.get("overrides"),
            open_human_report=args.get("open_human_report", False),
            anonymize_paths=args.get("anonymize_paths", False),
        ),
    )

    # MCP Resources
    srv.add_resource(
        uri="jianying://catalog/effects",
        name="Jianying Verified Video Effects Catalog",
        description="Pre-verified zero-credit video effect semantic cards (8D schema JSON).",
        mime_type="application/json",
        reader=lambda: read_catalog_resource("video_effect", c),
    )
    srv.add_resource(
        uri="jianying://catalog/transitions",
        name="Jianying Verified Transitions Catalog",
        description="Pre-verified zero-credit transition semantic cards (8D schema JSON).",
        mime_type="application/json",
        reader=lambda: read_catalog_resource("transition", c),
    )
    srv.add_resource(
        uri="jianying://keymap/shortcuts",
        name="Jianying Custom1 AI Keymap",
        description="Non-conflicting 123-action Custom1 shortcut profile inheriting FCPX bindings + 30 unlocked AI actions.",
        mime_type="application/json",
        reader=lambda: read_shortcuts_resource(c),
    )
    srv.add_resource(
        uri="jianying://report/schema",
        name="Jianying Dual Execution Report Schema",
        description="5-section Chinese human-readable report structure and companion machine JSON keys.",
        mime_type="application/json",
        reader=lambda: json.dumps(get_report_schema(), ensure_ascii=False, indent=2),
    )

    return srv

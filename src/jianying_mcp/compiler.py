# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline Custom1 shortcut compiler and deterministic, shortcut-first action IR."""

from __future__ import annotations

from copy import deepcopy
import math
import pathlib
import re
from typing import Any

from . import fcpxml_builder
from .config import RuntimeConfig
from .keymap import ALLOWED_OVERLAPS, load_bundled_keymap
from .fcpxml_builder import FCPXML_BUILD_INPUT_SCHEMA
from .protocol import ProtocolError, validate_json_schema

# Keep the original public alias vocabulary (including cut = split, not Qt cut).
LEGACY_ALIASES = {
    "home": "locateFirstFrame", "end": "locateLastFrame",
    "next-cut": "nextCutPoint", "prev-cut": "prevCutPoint",
    "cut": "cutoff", "batch-cut": "batchCut", "trim-left": "cutLeft",
    "trim-right": "cutRight", "detach-audio": "toggleVideoAudio",
    "freeze": "freeze", "toggle-visible": "toggleSegmentVisibe",
    "select-all": "selectAll", "delete": "del", "undo": "undo", "redo": "redo",
    "zoom-fit": "quicklyAdjustZoomFit", "vol-down": "voiceDown", "vol-up": "voiceUp",
    "main-magnet": "mainTrackAdsorb", "auto-snap": "adsorb",
    "step-10f": "largeNextFrame", "back-10f": "largePreFrame",
    "step-1f": "nextFrame", "back-1f": "prevFrame", "save": "save",
    "compound": "segmentCombination", "dissolve-compound": "segmentRemoveCombination",
    "copy-attr": "copySegAttribute", "paste-attr": "pasteSegAttribute",
}
CUSTOM_ALIASES = {
    "import": "importMedia", "export": "exportVideo", "speed": "activeSpeedControl",
    "return-home": "returnDraftPage", "scene-cut": "cutClipBySceneEditDetection",
    "split-vocals": "separationHumanAudio", "split-bgm": "separationBgAudio",
    "crop": "crop", "trim-clip": "trimClip", "replace-fragment": "replaceFragment",
    "export-clips": "exportClips", "recognize": "recognize", "fullscreen": "toggleFullscreen",
    "keyframe": "addBasicKeyframe", "frame-grab": "storeSingelFrame",
    "clipboard-cut": "cut",
}

_LABELS_ZH = {
    "activeSpeedControl": "打开变速", "addAIPendingSegment": "添加待剪片段",
    "addBasicKeyframe": "添加关键帧", "addKeyframe": "鼠标添加关键帧",
    "adsorb": "自动吸附", "agentToggleInput": "智能助手输入", "autoWrap": "鼠标自动换行",
    "backwardSelect": "向后选择", "batchCut": "批量分割", "cancelRangeSelect": "取消范围选择",
    "closeDialog": "关闭对话框", "closeWindow": "关闭窗口", "copy": "复制",
    "copySegAttribute": "复制属性", "customMattingSwitchAiEraser": "切换智能橡皮擦",
    "cut": "剪切", "cutLeft": "修剪左侧", "cutRight": "修剪右侧", "cutoff": "分割片段",
    "del": "删除", "disableAlignment": "临时关闭对齐", "divideSpeedSegment": "分割变速段",
    "expandKeyframePanel": "展开关键帧面板", "exportVideo": "导出视频",
    "fastAdjustSpinBox": "快速调整数值", "forwardSelect": "向前选择",
    "hidePlayerRuler": "隐藏播放器标尺", "hideReferenceLine": "隐藏参考线",
    "importMedia": "导入素材", "largeNextFrame": "前进十帧", "largePreFrame": "后退十帧",
    "linkage": "联动", "locateFirstFrame": "跳到开头", "locateLastFrame": "跳到结尾",
    "mainTrackAdsorb": "主轨磁吸", "mark": "添加标记", "markBeat": "添加节拍",
    "markWithAnotherColor": "添加异色标记", "newProject": "新建草稿", "nextCutPoint": "下个切点",
    "nextFrame": "前进一帧", "nextTimeMark": "下个标记", "paste": "粘贴",
    "pasteSegAttribute": "粘贴属性", "playerZoomFit": "播放器适应画面",
    "playerZoomIn": "放大播放器", "playerZoomOut": "缩小播放器",
    "prerenderSelectArea": "预渲染选区", "prevCutPoint": "上个切点", "prevFrame": "后退一帧",
    "prevTimeMark": "上个标记", "preview": "预览", "quicklyAdjustZoomFit": "时间线适应窗口",
    "quit": "退出", "redo": "重做", "refreshCloudDraft": "刷新云草稿",
    "returnDraftPage": "返回草稿首页", "roughCutHead": "设置粗剪入点", "roughCutTail": "设置粗剪出点",
    "scrollTrackH": "横向滚动轨道", "scrollTrackScale": "缩放轨道", "scrollTrackV": "纵向滚动轨道",
    "segmentCombination": "新建复合片段", "segmentMakeGroup": "片段编组",
    "segmentRemoveCombination": "解除复合片段", "segmentRemoveGroup": "解除编组",
    "segmentTrimGap": "消除片段间隙", "selectAll": "全选", "selectRangeBySegment": "按片段选择范围",
    "selectRangeEnd": "设置范围出点", "selectRangeStart": "设置范围入点", "showFullscreen": "全屏预览",
    "smartExtend": "智能延长", "speedPlayBackward": "倒放预览", "speedPlayForward": "快放预览",
    "speedPlayPause": "暂停预览", "storeSingelFrame": "导出单帧", "subtitleNewLine": "字幕换行",
    "subtitleSplit": "拆分字幕", "switchTab": "切换标签", "switchToCut": "切换分割工具",
    "switchToSelect": "切换选择工具", "toggleFullscreen": "切换全屏", "togglePlay": "播放或暂停",
    "toggleSegmentVisibe": "切换片段可见", "toggleVideoAudio": "分离音频",
    "tracksHeightDown": "降低轨道高度", "tracksHeightUp": "增加轨道高度", "undo": "撤销",
    "videoRecord": "录制视频", "voiceDown": "降低音量", "voiceUp": "提高音量",
    "zoomIn": "放大时间线", "zoomOut": "缩小时间线", "exportClips": "导出选中片段",
    "recognize": "识别字幕", "scriptAiCut": "文稿智能剪辑", "smartRoughCut": "智能粗剪",
    "cutClipBySceneEditDetection": "场景分割", "freeze": "定格", "crop": "裁剪画面",
    "trimClip": "修剪片段", "replaceFragment": "替换片段", "separationHumanAudio": "分离人声",
    "separationBgAudio": "分离背景音乐", "separationBgNone": "取消音频分离",
    "videoAndAudioAlignment": "音画对齐", "audioRecord": "录制音频",
    "precompileCombination": "预合成复合片段", "segmentCombinationBack": "返回复合片段上层",
    "newMultiCameraSegment": "新建多机位片段", "breakUpTextTemplate": "拆解文字模板",
    "linkMedia": "重新链接素材", "openFileLocation": "打开素材位置", "clearBeat": "清除节拍",
    "aiSound": "智能音效", "aiGenerateToVideo": "智能生成视频", "switchLivePhoto": "切换实况照片",
    "keyframePanelIn": "关键帧入点", "keyframePanelOut": "关键帧出点",
    "keyframePanelMove": "移动关键帧", "keyframePanelLine": "关键帧线性插值",
    "keyframeEditValue": "编辑关键帧数值", "save": "保存草稿",
}

_MODIFIERS = {"Ctrl": "cmd", "Alt": "alt", "Shift": "shift", "Meta": "ctrl"}
_MODIFIER_ORDER = ("cmd", "alt", "shift", "ctrl")
_KEYS = {
    "Plus": "=", "+": "=", "=": "=", "-": "-", "Return": "return",
    "Escape": "escape", "Backspace": "backspace", "Del": "delete", "Space": "space",
    "Up": "up", "Down": "down", "Left": "left", "Right": "right", "Home": "home",
    "End": "end", "Tab": "tab", "[": "[", "]": "]", "`": "`", ",": ",", ".": ".",
    ";": ";", "，": ",", "。": ".", "；": ";", "·": "`", "【": "[", "】": "]",
}
_KEYCAPS = {
    "cmd": "⌘", "alt": "⌥", "shift": "⇧", "ctrl": "⌃", "return": "↩",
    "escape": "⎋", "backspace": "⌫", "delete": "⌦", "space": "空格", "up": "↑",
    "down": "↓", "left": "←", "right": "→", "home": "↖", "end": "↘", "tab": "⇥",
}


def _parse_chord(raw: str) -> str | None:
    """Reject pointer/hold gestures and unknown tokens rather than guess an executable key."""
    if not isinstance(raw, str) or not raw or any(t in raw for t in ("Wheel", "MouseButton", "_hold")):
        return None
    remaining = raw
    modifiers: set[str] = set()
    while "+" in remaining:
        token, tail = remaining.split("+", 1)
        if token not in _MODIFIERS:
            break
        modifier = _MODIFIERS[token]
        if modifier in modifiers:
            return None
        modifiers.add(modifier)
        remaining = tail
    key = _KEYS.get(remaining)
    if key is None and len(remaining) == 1 and remaining.isascii() and remaining.isalnum():
        key = remaining.lower()
    if key is None:
        return None
    return "+".join([m for m in _MODIFIER_ORDER if m in modifiers] + [key])


def _display(chord: str | None) -> str:
    return "" if chord is None else "".join(_KEYCAPS.get(t, t.upper()) for t in chord.split("+"))


def compile_keymap(cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Compile the bundled profile; report known context overlaps separately from collisions.

    ``commands`` contains every profile command, including unbound/pointer gestures.
    Only ``keyboard_commands`` can be resolved for execution. Modifier-only gestures
    are deliberately non-keyboard too: agent-desktop press requires an actual key.
    """
    profile = load_bundled_keymap(cfg)
    sequence = profile.get("sequence")
    if not isinstance(sequence, dict):
        raise ValueError("Custom1 sequence must be an object")
    aliases = {**LEGACY_ALIASES, **CUSTOM_ALIASES}
    preferred = {command_id: alias for alias, command_id in reversed(list(aliases.items()))}
    commands: dict[str, Any] = {}
    owners: dict[str, list[str]] = {}
    for command_id, raw_keys in sequence.items():
        if not isinstance(raw_keys, list) or any(not isinstance(k, str) for k in raw_keys):
            raise ValueError(f"Invalid key list for {command_id}")
        chords = list(dict.fromkeys(c for raw in raw_keys if (c := _parse_chord(raw)) is not None))
        # Reject the entire command if a pointer/hold gesture is mixed with keys.
        # Chinese punctuation alternates normalize above; raw keys never execute.
        has_gesture = any(any(t in raw for t in ("Wheel", "MouseButton", "_hold")) for raw in raw_keys)
        chord = chords[0] if chords and not has_gesture else None
        record = {
            "command_id": command_id, "alias": preferred.get(command_id, command_id),
            "raw_keys": list(raw_keys), "chord": chord, "display_key": _display(chord),
            "label_zh": _LABELS_ZH.get(command_id, "执行操作"), "is_keyboard": chord is not None,
        }
        commands[command_id] = record
        for parsed in chords:
            owners.setdefault(parsed, []).append(command_id)
    collisions = {
        chord: ids for chord, ids in owners.items()
        if len(ids) > 1 and frozenset(ids) not in ALLOWED_OVERLAPS
    }
    return {
        "profile_name": profile.get("name", "Custom1"),
        "commands": commands,
        "keyboard_commands": {k: v for k, v in commands.items() if v["is_keyboard"]},
        "non_keyboard_commands": {k: v for k, v in commands.items() if not v["is_keyboard"]},
        "aliases": aliases,
        "total_commands": len(sequence),
        "bound_commands": sum(bool(keys and any(keys)) for keys in sequence.values()),
        "collisions": collisions,
        "context_overlaps": {chord: ids for chord, ids in owners.items()
                             if len(ids) > 1 and frozenset(ids) in ALLOWED_OVERLAPS},
    }


def resolve_shortcut(command: str, cfg: RuntimeConfig | None = None) -> dict[str, Any]:
    """Resolve a command/alias; reject unknown commands and all pointer/hold gestures.

    The historic ``cut`` alias means split (``cutoff``); Qt's clipboard cut has
    the unambiguous ``clipboard-cut`` alias. ``save`` is a legacy ⌘S action absent
    from Custom1's sequence, retained without inventing a Custom1 command ID.
    """
    if not isinstance(command, str):
        raise ValueError("Shortcut command must be a string")
    compiled = compile_keymap(cfg)
    command_id = compiled["aliases"].get(command, command)
    if command_id == "save" and command_id not in compiled["commands"]:
        return {"command_id": "save", "alias": "save", "raw_keys": ["Ctrl+S"],
                "chord": "cmd+s", "display_key": "⌘S", "label_zh": "保存草稿", "is_keyboard": True}
    record = compiled["commands"].get(command_id)
    if record is None:
        raise ValueError(f"Unknown Custom1 shortcut command: {command}")
    if not record["is_keyboard"]:
        raise RuntimeError(f"Custom1 command is not a keyboard shortcut: {command_id}")
    result = deepcopy(record)
    result["alias"] = command if command in compiled["aliases"] else record["alias"]
    return result


def export_legacy_cmd_keys(cfg: RuntimeConfig | None = None) -> dict[str, str]:
    """Return exactly the 29 original CMD_KEYS aliases, compiled from Custom1."""
    return {alias: resolve_shortcut(alias, cfg)["chord"] for alias in LEGACY_ALIASES}


_AX_OPS = {
    "select_clip", "seek", "transform", "color", "audio", "animation", "panel_card",
    "import_srt", "style_subtitles",
}
_SHORTCUT_OPS = {
    "import_media": "importMedia", "cut": "cutoff", "batch_cut": "batchCut",
    "speed": "activeSpeedControl", "export": "exportVideo", "return_home": "returnDraftPage",
    "next_cut": "nextCutPoint", "prev_cut": "prevCutPoint",
}
# Only global/navigation actions may acquire timeline focus by default.
GLOBAL_COMMANDS = {
    "locateFirstFrame", "locateLastFrame", "nextCutPoint", "prevCutPoint", "nextFrame",
    "prevFrame", "largeNextFrame", "largePreFrame", "nextTimeMark", "prevTimeMark",
    "quicklyAdjustZoomFit", "playerZoomFit", "playerZoomIn", "playerZoomOut", "zoomIn", "zoomOut",
    "mainTrackAdsorb", "adsorb", "linkage", "selectAll", "undo", "redo", "save",
    "importMedia", "exportVideo", "returnDraftPage", "newProject", "quit", "closeWindow",
    "closeDialog", "refreshCloudDraft", "toggleFullscreen", "showFullscreen", "togglePlay",
    "speedPlayForward", "speedPlayBackward", "speedPlayPause", "preview", "switchTab",
    "switchToCut", "switchToSelect", "tracksHeightDown", "tracksHeightUp", "hidePlayerRuler",
    "hideReferenceLine", "agentToggleInput", "videoRecord", "audioRecord",
}


_PLAN_ARGUMENTS = {
    "import_media": {"abs_path", "add_to_timeline"},
    "import_srt": {"abs_path", "add_to_timeline"},
    "import_fcpxml": {"abs_path", "timeout_sec"},
    "build_fcpxml": {"output_path", "clips", "source_path", "project_name", "event_name",
                     "fps", "width", "height", "media_overrides"},
    "select_clip": {"prefix", "index", "clip_name"},
    "seek": {"timecode", "target_tc", "fps", "keep_selection"},
    "cut": {"timecode", "clip_name", "index", "track_prefix", "batch", "fps"},
    "batch_cut": {"timecode", "clip_name", "index", "track_prefix", "fps"},
    "speed": {"speed", "tone_change"},
    "transform": {"scale", "pos_x", "pos_y", "rotate", "keyframe", "keyframe_mode"},
    "color": {"params"},
    "audio": {"volume_db", "fade_in_s", "fade_out_s", "mute"},
    "animation": {"category", "card_name", "duration_s"},
    "panel_card": {"tab", "card_name", "category", "subcategory", "search_query"},
    "style_subtitles": {"font_size", "pos_x", "pos_y", "apply_all"},
    "export": {"title", "dest_dir", "timeout_sec", "sharpness", "fps", "fmt", "bitrate",
               "audio_only", "audio_fmt", "overwrite", "hold_completion_sec"},
    "return_home": {"timeout_sec"},
    "shortcut": {"command", "keep_selection", "verify_track_delta"},
    "next_cut": set(), "prev_cut": set(),
}


# Shared by the offline compiler and MCP schema. Per-op whitelists below remain
# authoritative for the protocol validator, whose schema subset has no oneOf.
_BOOL_ARGS = {"keep_selection", "batch", "add_to_timeline", "tone_change", "keyframe",
              "mute", "apply_all", "audio_only", "overwrite"}
_NUMBER_ARGS = {"speed", "scale", "pos_x", "pos_y", "rotate", "volume_db", "fade_in_s",
                "fade_out_s", "duration_s", "font_size", "timeout_sec", "hold_completion_sec"}
_STRING_ARGS = {"abs_path", "output_path", "source_path", "project_name", "event_name", "prefix",
                "clip_name", "track_prefix", "timecode", "target_tc", "title", "dest_dir",
                "command", "verify_track_delta", "category", "card_name", "tab", "subcategory",
                "search_query", "keyframe_mode", "sharpness", "fmt", "bitrate", "audio_fmt"}
_REQUIRED_ARGS = {
    "import_media": ("abs_path",), "import_srt": ("abs_path",),
    "import_fcpxml": ("abs_path",), "build_fcpxml": ("output_path",),
    "speed": ("speed",), "color": ("params",), "animation": ("card_name",),
    "panel_card": ("tab", "card_name"), "export": ("title", "dest_dir"),
    "shortcut": ("command",),
}

def _argument_schema(name: str) -> dict[str, Any]:
    if name in _BOOL_ARGS:
        return {"type": ["boolean", "null"] if name == "tone_change" else "boolean"}
    if name in _NUMBER_ARGS:
        schema = {"type": ["number", "null"] if name not in {"speed", "timeout_sec", "hold_completion_sec"} else "number"}
        if name in {"speed", "duration_s", "font_size", "timeout_sec"}:
            schema["exclusiveMinimum"] = 0
        elif name in {"fade_in_s", "fade_out_s", "hold_completion_sec"}:
            schema["minimum"] = 0
        return schema
    if name in {"index", "width", "height"}:
        return {"type": "integer", "minimum": 0 if name == "index" else 1}
    if name == "fps":
        return {"type": ["number", "string", "null"]}
    if name in {"clips", "media_overrides"}:
        schema = deepcopy(FCPXML_BUILD_INPUT_SCHEMA["properties"][name])
        if name == "media_overrides":
            schema["additionalProperties"]["required"] = ["path", "duration_s"]
            schema["additionalProperties"]["properties"]["path"]["minLength"] = 1
        return schema
    if name == "params":
        return {"type": "object", "additionalProperties": {"type": "number"}}
    if name == "pane":
        return {"type": "string", "enum": ["auto", "left", "right"]}
    if name in {"sharpness", "fmt", "bitrate", "audio_fmt", "search_query", "subcategory"}:
        return {"type": ["string", "null"]}
    return {"type": "string", "minLength": 1}

def _operation_schema(op: str, names: set[str]) -> dict[str, Any]:
    names = names | {"pane"}
    required = ["op", *_REQUIRED_ARGS.get(op, ())]
    if op in {"import_media", "import_srt", "import_fcpxml"}:
        names |= {"path"}
        required.remove("abs_path")
    if op == "select_clip":
        names |= {"track_prefix"}
    result = {"type": "object", "required": required,
              "properties": {"op": {"enum": [op]}, **{name: _argument_schema(name) for name in names}},
              "additionalProperties": False}
    if op in {"import_media", "import_srt", "import_fcpxml"}:
        result["anyOf"] = [{"required": ["abs_path"]}, {"required": ["path"]}]
    if op == "panel_card":
        result["properties"]["category"] = {"type": ["string", "null"]}
    if op == "animation":
        result["properties"]["category"] = {"type": "string", "enum": ["入场", "出场", "组合"]}
    if op == "transform":
        result["properties"]["keyframe_mode"] = {"type": "string", "enum": ["individual", "group", "shortcut"]}
    if op in {"seek", "cut", "batch_cut"}:
        result["properties"]["fps"] = {"type": "integer", "minimum": 1}
    if op == "seek":
        result["anyOf"] = [{"required": ["timecode"]}, {"required": ["target_tc"]}]
    return result


PLAN_STEP_SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["op"],
    "properties": {
        "op": {"type": "string", "enum": sorted(_PLAN_ARGUMENTS)},
        **{name: _argument_schema(name) for name in set().union(*_PLAN_ARGUMENTS.values()) | {"pane", "path"}},
        "category": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
    "oneOf": [_operation_schema(op, names) for op, names in _PLAN_ARGUMENTS.items()],
}


def _validate_arguments(op: str, args: dict[str, Any], cfg: RuntimeConfig | None = None, *,
                        verify_media: bool = False) -> None:
    """Validate all arguments before execution; never coerce strings to booleans."""
    schema = {"type": "object", "required": list(_REQUIRED_ARGS.get(op, ())),
              "properties": {name: _argument_schema(name) for name in _PLAN_ARGUMENTS[op] | {"pane"}},
              "additionalProperties": False}
    if op == "panel_card":
        schema["properties"]["category"] = {"type": ["string", "null"]}
    try:
        validate_json_schema(args, schema)
    except ProtocolError as exc:
        raise ValueError(f"{op}: {exc.message}") from exc
    for name in _STRING_ARGS & args.keys():
        if args[name] is not None and name != "search_query" and not args[name].strip():
            raise ValueError(f"{op} {name} must be a nonempty string")
    for name in ("timeout_sec", "speed", "duration_s", "font_size"):
        if args.get(name) is not None and args[name] <= 0:
            raise ValueError(f"{op} {name} must be positive")
    for name in ("fade_in_s", "fade_out_s", "hold_completion_sec"):
        if args.get(name) is not None and args[name] < 0:
            raise ValueError(f"{op} {name} must be nonnegative")
    if "keyframe_mode" in args and args["keyframe_mode"] not in {"individual", "group", "shortcut"}:
        raise ValueError("keyframe_mode must be individual, group, or shortcut")
    if op == "animation" and args.get("category", "入场") not in {"入场", "出场", "组合"}:
        raise ValueError("animation category must be 入场, 出场, or 组合")
    if op == "style_subtitles" and args.get("apply_all", True) is False:
        raise ValueError("style_subtitles apply_all=False is not supported")
    if op == "color":
        from .bridge import COLOR_ADJUST_SLIDER_INDEX
        if not args["params"]:
            raise ValueError("color params cannot be empty")
        if any(not isinstance(key, str) or key.strip().lower() not in COLOR_ADJUST_SLIDER_INDEX for key in args["params"]):
            raise ValueError("color params contains unsupported parameter")
    if op == "export":
        from .bridge import (EXPORT_SHARPNESS_OFFSETS, EXPORT_FORMAT_OFFSETS,
                             EXPORT_AUDIO_FORMAT_OFFSETS, EXPORT_FPS_OFFSETS, EXPORT_BITRATE_OFFSETS)
        choices = {"sharpness": EXPORT_SHARPNESS_OFFSETS, "bitrate": EXPORT_BITRATE_OFFSETS,
                   "fmt": EXPORT_AUDIO_FORMAT_OFFSETS if args.get("audio_only", False) else EXPORT_FORMAT_OFFSETS,
                   "audio_fmt": EXPORT_AUDIO_FORMAT_OFFSETS}
        for name, allowed in choices.items():
            if args.get(name) is not None:
                key = args[name].strip()
                if name != "bitrate":
                    key = key.lower().lstrip(".")
                if key not in allowed:
                    raise ValueError(f"Unsupported export {name}: {args[name]}")
        if args.get("fps") is not None:
            key = str(args["fps"]).strip()
            if key.endswith(".0"):
                key = key[:-2]
            if key not in EXPORT_FPS_OFFSETS:
                raise ValueError(f"Unsupported export fps: {args['fps']}")
    if op in {"seek", "cut", "batch_cut"} and "fps" in args and args["fps"] is None:
        raise ValueError(f"{op} fps must be an integer")
    if args.get("fps") is not None:
        fps = args["fps"]
        if op == "export" and isinstance(fps, str):
            try:
                fps = float(fps)
            except ValueError as exc:
                raise ValueError("export fps must be positive and finite") from exc
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0:
            raise ValueError(f"{op} fps must be positive and finite")
        if op in {"seek", "cut", "batch_cut", "build_fcpxml"} and type(fps) is not int:
            raise ValueError(f"{op} fps must be an integer")
    if op == "build_fcpxml":
        if not args.get("clips") and not args.get("source_path"):
            raise ValueError("build_fcpxml requires clips or source_path")
        overrides = args.get("media_overrides") or {}
        clips = args.get("clips") or [{"source_path": args["source_path"], "start_s": 0.0}]
        metadata_cache: dict[str, dict[str, Any]] = {}
        resolved_clips: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for clip in clips:
            raw_src = clip.get("source_path") or clip.get("media_path") or args.get("source_path")
            if not raw_src or not raw_src.strip():
                raise ValueError("build_fcpxml clip requires source_path or media_path")
            p = pathlib.Path(raw_src).expanduser()
            key = str(p)
            res_key = str(p.resolve()) if p.exists() else key
            if res_key in metadata_cache:
                metadata = metadata_cache[res_key]
            elif key in overrides:
                metadata = overrides[key]
            elif res_key in overrides:
                metadata = overrides[res_key]
            elif clip.get("source_duration_s") is not None and args.get("width") and args.get("height"):
                has_audio_val = clip.get("has_audio", True)
                if not isinstance(has_audio_val, bool):
                    raise ValueError(f"Clip has_audio must be a boolean (got {has_audio_val!r})")
                metadata = {
                    "path": res_key,
                    "width": int(args["width"]),
                    "height": int(args["height"]),
                    "fps": int(args.get("fps") or 30),
                    "duration_s": float(clip["source_duration_s"]),
                    "has_video": True,
                    "has_audio": has_audio_val,
                    "audio_channels": int(clip.get("audio_channels", 2)),
                    "audio_rate": int(clip.get("audio_rate", 48000)),
                }
            else:
                try:
                    metadata = fcpxml_builder.probe_media(p, ffprobe_bin=(cfg.ffprobe if cfg else None))
                except FileNotFoundError:
                    if verify_media:
                        raise
                    metadata = {"fps": args.get("fps") or 30}
                    if clip.get("source_duration_s") is not None:
                        metadata["duration_s"] = clip["source_duration_s"]
            metadata_cache[res_key] = metadata
            for item in (clip, metadata):
                if "has_audio" in item and not isinstance(item["has_audio"], bool):
                    raise ValueError("build_fcpxml has_audio must be a boolean")
            resolved_clips.append((clip, metadata))
        primary_meta = resolved_clips[0][1]
        tl_fps = int(args.get("fps") or primary_meta.get("fps") or 30)
        for clip, metadata in resolved_clips:
            start = clip.get("start_s", clip.get("source_start_s", 0))
            known_duration = metadata.get("duration_s", clip.get("source_duration_s"))
            duration = clip.get("duration_s")
            if duration is None and "end_s" in clip:
                duration = clip["end_s"] - start
            if duration is None and known_duration is not None:
                duration = known_duration - start
            if duration is not None and duration <= 0:
                raise ValueError("build_fcpxml clip duration must be positive (end_s must exceed start_s)")
            if known_duration is not None and duration is not None and (
                    round(start * tl_fps) + max(1, round(duration * tl_fps)) > max(1, round(known_duration * tl_fps)) + 1):
                raise ValueError("build_fcpxml clip slice exceeds known source duration")
    for name in ("timecode", "target_tc"):
        if name in args:
            if not re.fullmatch(r"\d{2,}:\d{2}:\d{2}:\d{2}", args[name]):
                raise ValueError(f"{op} {name} must use HH:MM:SS:FF")
            _, minute, second, frame = map(int, args[name].split(":"))
            if minute >= 60 or second >= 60 or frame >= args.get("fps", 30):
                raise ValueError(f"{op} {name} is outside timecode range")


def compile_plan(ops: list[dict[str, Any]], cfg: RuntimeConfig | None = None, *,
                 verify_media: bool = False) -> dict[str, Any]:
    """Lower high-level operations to compact IR, without any GUI or filesystem writes.

    Each step declares its readiness requirement. Shortcut
    steps may include AX argument writes (speed) or dialog driving (import/export)
    after their primary keyboard trigger. Post-checks describe required evidence;
    execution must fail if that evidence is absent.
    """
    if not isinstance(ops, list):
        raise ValueError("Plan ops must be a list")
    steps: list[dict[str, Any]] = []

    def append(op: str, args: dict[str, Any], *, shortcut: str | None = None,
               keep_selection: bool = False, post_check: dict[str, Any] | None = None,
               why: str = "使用可访问性控件写入参数") -> None:
        step: dict[str, Any] = {
            "index": len(steps), "op": op,
            "mode": "shortcut" if shortcut else ("fcpxml" if op in ("build_fcpxml", "import_fcpxml") else "ax_control"),
            "display_key": "", "keep_selection": keep_selection,
            "args": deepcopy(args), "post_check": post_check or {}, "why": why,
            "readiness": "offline" if op == "build_fcpxml" else ("app" if op in {"import_fcpxml", "return_home"} else "editor"),
        }
        if shortcut:
            resolved = resolve_shortcut(shortcut, cfg)
            step.update(custom1_command_id=resolved["command_id"], chord=resolved["chord"],
                        display_key=resolved["display_key"])
            if resolved["command_id"] in {"newProject", "returnDraftPage"}:
                step["readiness"] = "app"
        steps.append(step)

    for operation in ops:
        if not isinstance(operation, dict) or not isinstance(operation.get("op"), str):
            raise ValueError("Each plan step must be an object with a string op")
        op = operation["op"]
        args = deepcopy({k: v for k, v in operation.items() if k != "op"})
        if op not in _AX_OPS | _SHORTCUT_OPS.keys() | {"shortcut", "build_fcpxml", "import_fcpxml"}:
            raise ValueError(f"Unsupported plan operation: {op}")
        if op in {"import_media", "import_srt", "import_fcpxml"} and "path" in args:
            if "abs_path" in args:
                raise ValueError(f"{op} cannot combine path and abs_path")
            args["abs_path"] = args.pop("path")
        if op == "seek" and "timecode" in args and "target_tc" in args:
            raise ValueError("seek cannot combine timecode and target_tc")
        if op == "select_clip" and "track_prefix" in args:
            if "prefix" in args:
                raise ValueError("select_clip cannot combine prefix and track_prefix")
            args["prefix"] = args.pop("track_prefix")
        unknown = set(args) - (_PLAN_ARGUMENTS[op] | {"pane"})
        if unknown:
            raise ValueError(f"Unsupported {op} arguments: {', '.join(sorted(unknown))}")
        if "pane" in args and args["pane"] not in ("auto", "left", "right"):
            raise ValueError(f"{op} pane must be auto, left, or right")
        _validate_arguments(op, args, cfg=cfg, verify_media=verify_media)
        if op == "seek" and not any(isinstance(args.get(k), str) and args[k] for k in ("timecode", "target_tc")):
            raise ValueError("seek requires timecode")
        if op in {"cut", "batch_cut"}:
            track = args.get("track_prefix", "MTLSVideoP")
            name = args.get("clip_name")
            index = args.get("index") if ("index" in args or "clip_name" in args) else None
            step_pane = {"pane": args["pane"]} if "pane" in args else {}
            if name is not None or "index" in args:
                selection_args = {"prefix": track, "index": args.get("index", 0), **step_pane}
                if name is not None:
                    selection_args["clip_name"] = name
                selection_guard = {"selection_required": True, "track_prefix": track, "index": args.get("index", 0)}
                if name is not None:
                    selection_guard["clip_name"] = name
                if args.get("timecode") is None:
                    selection_guard.update(preserve_playhead=True, fps=args.get("fps", 30))
                append("select_clip", selection_args,
                       keep_selection=True, post_check=selection_guard,
                       why="先按素材名选择目标，防止误切其他片段")
            if args.get("timecode") is not None:
                seek_args = {"timecode": args["timecode"], "fps": args.get("fps", 30), "keep_selection": True, **step_pane}
                guard: dict[str, Any] = {"selection_required": True, "track_prefix": track, "index": index}
                if name is not None:
                    guard["clip_name"] = name
                append("seek", seek_args, keep_selection=True, post_check=guard,
                       why="定位切点并保留、核验片段选择")
            batch = op == "batch_cut" or args.get("batch", False)
            append("batch_cut" if batch else op, args, shortcut="batchCut" if batch else "cutoff", keep_selection=True,
                   post_check={**({"any_track_delta": 1} if batch else {"track_prefix": track, "min_count_delta": 1}),
                               "selection_required": True, "track_prefix": track, "index": index,
                               **({"clip_name": name} if name is not None else {})},
                   why="快捷键批量分割，并核验轨道片段数增加" if batch else "快捷键分割已选片段，并核验目标轨道片段数增加")
        elif op == "shortcut":
            resolved = resolve_shortcut(args["command"], cfg)
            command_id = resolved["command_id"]
            keep = args.get("keep_selection", command_id not in GLOBAL_COMMANDS)
            if not isinstance(keep, bool):
                raise ValueError("keep_selection must be a boolean")
            post: dict[str, Any] = {}
            if command_id == "cutoff":
                post = {"min_count_delta": 1, **(
                    {"track_prefix": args["verify_track_delta"]} if args.get("verify_track_delta")
                    else {"infer_track_prefix": True})}
            elif command_id == "batchCut":
                post = {"any_track_delta": 1}
            elif args.get("verify_track_delta"):
                post = {"track_prefix": args["verify_track_delta"], "min_count_delta": 1}
            append(op, args, shortcut=args["command"], keep_selection=keep, post_check=post,
                   why="直接使用已编译的 Custom1 键位")
        elif op in _SHORTCUT_OPS:
            post = {"export_verified": True} if op == "export" else {}
            append(op, args, shortcut=_SHORTCUT_OPS[op], keep_selection=op == "speed", post_check=post,
                   why={"speed": "快捷键打开变速面板后写入速度", "export": "快捷键打开导出并核验产物",
                        "import_media": "快捷键打开导入面板后输入路径", "return_home": "快捷键返回草稿首页"}.get(op, "优先使用 Custom1 快捷键"))
        else:
            keep = bool(args.get("keep_selection", op in {"select_clip", "seek", "transform", "color", "audio", "animation"}))
            append(op, args, keep_selection=keep,
                   why="构建或导入 FCPXML" if op in {"build_fcpxml", "import_fcpxml"} else "使用可访问性控件执行参数操作")
    shortcut_steps = [step for step in steps if step["mode"] == "shortcut"]
    return {
        "entry_ready": {"mode": "ensure_ready", "fast": True},
        "readiness": list(dict.fromkeys(step["readiness"] for step in steps)),
        "steps": steps,
        "summary": {
            "total_steps": len(steps), "shortcut_steps": len(shortcut_steps),
            "ax_control_steps": sum(step["mode"] == "ax_control" for step in steps),
            "shortcut_ratio": round(len(shortcut_steps) / len(steps), 4) if steps else 0.0,
            "used_custom1_commands": list(dict.fromkeys(step["custom1_command_id"] for step in shortcut_steps)),
            "compiled_keys": list(dict.fromkeys(step["chord"] for step in shortcut_steps)),
        },
    }

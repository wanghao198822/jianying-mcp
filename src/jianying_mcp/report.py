# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Dual-format (human-readable Chinese HTML/Markdown + machine JSON) execution report engine."""

from __future__ import annotations

import copy
import datetime
import html
import json
import math
import os
import pathlib
import platform
import re
import socket
import subprocess
import time
import urllib.parse
import uuid
from typing import Any

from . import __version__
from .catalog import load_catalog

_IDENTITY_KEYS = {
    "user",
    "username",
    "owner",
    "author",
    "login",
    "logname",
    "home_user",
    "host",
    "hostname",
    "machine",
    "device",
    "device_name",
}

_ALLOWED_OVERRIDE_KEYS = {
    "project_title",
    "theme",
    "duration_s",
    "aspect_ratio",
    "resolution",
    "export_format",
    "export_path",
    "credits_before",
    "credits_after",
    "credits_spent",
    "notes",
}
_NUMERIC_OVERRIDE_KEYS = {"duration_s", "credits_before", "credits_after", "credits_spent"}

_TOOL_NAME_ZH: dict[str, str] = {
    "jianying_health_check": "运行环境与依赖离线体检",
    "jianying_get_timeline_status": "读取当前时间线布局与轨道状态",
    "jianying_open_draft": "打开指定本地草稿",
    "jianying_return_home": "安全返回剪映首页",
    "jianying_build_fcpxml": "生成精准帧级粗剪工程文件",
    "jianying_import_fcpxml": "导入标准工程文件创建草稿",
    "jianying_import_media": "导入外部音视频或图片素材",
    "jianying_import_srt": "导入字幕文件并入轨",
    "jianying_edit_subtitle": "修改单条字幕文本内容",
    "jianying_style_subtitles": "统一调整字幕字号与版面位置",
    "jianying_seek": "定位时间线播放头",
    "jianying_select_clip": "选中指定轨道目标片段",
    "jianying_timeline_command": "执行时间线快捷键命令",
    "jianying_shortcut": "执行自定义快捷键动作",
    "jianying_cut_clip": "精确分割目标片段并验收",
    "jianying_compile_plan": "离线编译快捷键操作方案",
    "jianying_run_compiled_plan": "执行编译方案并逐步验收",
    "jianying_set_transform": "设置画面缩放、位移与关键帧",
    "jianying_read_transform": "读取当前片段变换参数",
    "jianying_set_speed": "调节片段播放倍速",
    "jianying_set_audio_inspector": "调节音量、淡入淡出或静音",
    "jianying_set_visual_properties": "设置画幅比例、不透明度、混合模式或镜像",
    "jianying_reverse_clip": "执行片段画面倒放",
    "jianying_compound_clip": "新建或拆解复合片段",
    "jianying_copy_paste_attributes": "复制并批量粘贴片段属性",
    "jianying_set_color_adjust": "调整基础色彩与光影参数",
    "jianying_apply_panel_card": "套用左面板特效、转场或包装卡片",
    "jianying_set_clip_animation": "设置片段动画",
    "jianying_export": "执行硬件导出并复核结果",
    "jianying_restore_export_defaults": "恢复默认导出预设",
    "jianying_search_catalog": "检索内置免费效果语义卡库",
    "jianying_keymap_status": "检查快捷键映射方案状态",
    "jianying_keymap_install": "备份并启用防冲突快捷键方案",
    "jianying_keymap_rollback": "回滚历史快捷键配置",
    "jianying_start_report_session": "初始化本轮剪辑报告会话",
    "jianying_record_media_selection": "登记入选素材片段信息",
    "jianying_get_session_trace": "查询当前会话操作流水",
    "jianying_generate_report": "生成一式两份剪辑执行报告",
}

_PARAM_ZH: dict[str, str] = {
    "temp": "色温",
    "temperature": "色温",
    "tint": "色调",
    "saturation": "饱和度",
    "vibrance": "自然饱和度",
    "brightness": "亮度",
    "contrast": "对比度",
    "highlight": "高光",
    "shadow": "阴影",
    "light_sense": "光感",
    "whites": "白色色阶",
    "blacks": "黑色色阶",
    "sharpen": "锐化",
    "clarity": "清晰度",
    "particles": "颗粒",
    "vignette": "暗角",
    "fade": "褪色",
}

_VISUAL_KEY_ZH: dict[str, str] = {
    "canvas_ratio": "画幅比例",
    "opacity": "不透明度",
    "blend_mode": "混合模式",
    "mirror": "水平镜像",
}

_TRANSFORM_KEY_ZH: dict[str, str] = {
    "scale": "缩放比例",
    "pos_x": "水平位置",
    "pos_y": "垂直位置",
    "rotate": "旋转角度",
    "keyframe": "添加关键帧",
    "keyframe_mode": "关键帧模式",
}

_AUDIO_KEY_ZH: dict[str, str] = {
    "volume_db": "音量增益",
    "fade_in_s": "淡入时长",
    "fade_out_s": "淡出时长",
    "mute": "静音状态",
}

_KEYFRAME_MODE_ZH: dict[str, str] = {
    "individual": "单项关键帧",
    "group": "整组关键帧",
    "shortcut": "快捷键关键帧",
}

_SAFETY_ZH: dict[str, str] = {
    "safe": "安全（不遮挡字幕区）",
    "moderate": "轻度波动（建议避开长字幕重叠）",
    "blocks_subtitles": "注意（转场瞬间会遮挡底部字幕区）",
}

_TIMELINE_CMD_ZH: dict[str, str] = {
    "home": "回到时间线开头",
    "end": "跳到时间线末尾",
    "next-cut": "下一剪辑点",
    "prev-cut": "上一剪辑点",
    "cut": "分割片段",
    "split": "分割片段",
    "batch-cut": "全局分割（全轨切分）",
    "trim-left": "向左侧裁剪",
    "trim-right": "向右侧裁剪",
    "detach-audio": "分离音频",
    "freeze": "定格画面",
    "toggle-visible": "切换轨道显隐",
    "select-all": "全选时间线片段",
    "delete": "删除选中片段",
    "undo": "撤销上一步",
    "redo": "重做操作",
    "zoom-fit": "时间线适配全览",
    "vol-down": "降低音量",
    "vol-up": "提高音量",
    "main-magnet": "切换主轨磁吸",
    "auto-snap": "切换自动吸附",
    "step-10f": "快进 10 帧",
    "back-10f": "后退 10 帧",
    "step-1f": "前进 1 帧",
    "back-1f": "后退 1 帧",
    "save": "保存草稿",
    "compound": "新建复合片段",
    "dissolve-compound": "解除复合片段",
    "copy-attr": "复制片段属性",
    "paste-attr": "粘贴片段属性",
}

# Pre-compiled path/URI delimiter boundaries.
_DELIM_CLASS = r"\"\'\n\r\t<>()（）【】\[\],，。；：|"
_EXT_STOP_RE = re.compile(
    r"^(.*?\.(?:mp4|mov|mxf|mkv|avi|wmv|flv|webm|m4v|wav|mp3|aac|flac|m4a|ogg|srt|vtt|fcpxml|xml|json|jsonl|html|htm|md|txt|png|jpg|jpeg|webp|gif|app|py|patch|zip|toml))(?:\s+.*)?$",
    re.IGNORECASE,
)


def get_report_schema() -> dict[str, Any]:
    """Return schema definition for the dual execution report."""
    return {
        "schema_version": "1.0",
        "server_version": __version__,
        "human_sections": [
            "一、成片概览",
            "二、素材选用清单",
            "三、操作执行流水",
            "四、效果与包装明细",
            "五、异常、避坑与人工建议",
        ],
        "deliverables": {
            "human_html": "面向用户阅读的中文排版网页报告（默认弹出对象）",
            "human_markdown": "面向用户留档的中文纯白话清单报告",
            "machine_json": "面向 AI 二次微调的结构化流水与参数清单（永不主动弹窗）",
        },
        "machine_top_level_keys": [
            "schema_version",
            "session",
            "overview",
            "media_selections",
            "operations",
            "effects_and_packaging",
            "anomalies_and_advice",
            "timeline_state",
        ],
    }


def _basename_or_none(rest: str, sep: str = "/") -> str | None:
    cleaned = rest.strip(sep + " \t")
    if not cleaned:
        return None
    parts = [p for p in re.split(r"[/\\]+", cleaned) if p]
    return parts[-1] if parts else None


def _scrub_single_path_or_uri(raw: str, *, full_string: bool = False) -> str:
    s = raw.strip()
    if not s:
        return raw

    # Trim accidental sentence tail after file extension when matching inside inline prose
    if not full_string:
        ext_m = _EXT_STOP_RE.match(s)
        if ext_m:
            s = ext_m.group(1)

    low = s.lower()

    # 1. file:// URI
    if low.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        unquoted_path = urllib.parse.unquote(parsed.path or "")
        if not unquoted_path and s.startswith("file:///"):
            unquoted_path = s[7:]
        anonymized_inner = _scrub_single_path_or_uri(unquoted_path, full_string=True)
        return f"file://{anonymized_inner}"

    # 2. smb://host/share[/subpath]
    if low.startswith("smb://"):
        parsed = urllib.parse.urlparse(s)
        path_parts = [p for p in urllib.parse.unquote(parsed.path or "").split("/") if p]
        if len(path_parts) <= 1:
            return "[NETWORK_SHARE]"
        return f"[NETWORK_SHARE]/{path_parts[-1]}"

    # 3. UNC \\server\share\... or //server/share/...
    if s.startswith("\\\\") or s.startswith("//"):
        stripped = s.lstrip("\\/")
        parts = [p for p in re.split(r"[/\\]+", stripped) if p]
        if len(parts) <= 2:
            return "[NETWORK_SHARE]"
        return f"[NETWORK_SHARE]/{parts[-1]}"

    # 4. macOS /Users/<user>[/...] or Linux /home/<user>[/...]
    m_home = re.match(r"^/(?:Users|home)/([^/]+)(?:/(.*))?$", s)
    if m_home:
        tail = _basename_or_none(m_home.group(2) or "")
        return f"[LOCAL_WORKSPACE]/{tail}" if tail else "[LOCAL_WORKSPACE]"

    # 5. macOS /Volumes/<vol>[/...]
    m_vol = re.match(r"^/Volumes/([^/]+)(?:/(.*))?$", s)
    if m_vol:
        tail = _basename_or_none(m_vol.group(2) or "")
        return f"[EXTERNAL_MEDIA]/{tail}" if tail else "[EXTERNAL_MEDIA]"

    # 6. Windows drive paths C:\... or D:/...
    m_win = re.match(r"^[A-Za-z]:[/\\](.*)$", s)
    if m_win:
        rest = m_win.group(1)
        parts = [p for p in re.split(r"[/\\]+", rest) if p]
        if not parts:
            return "[LOCAL_PATH]"
        # Do not preserve username right under C:\Users\<user> or Linux/root folder names alone
        if len(parts) == 2 and parts[0].lower() == "users":
            return "[LOCAL_PATH]"
        return f"[LOCAL_PATH]/{parts[-1]}"

    return raw


_FULL_PATH_START_RE = re.compile(
    r"^\s*(?:file:///|file://[^/\s]+/|smb://|\\\\[^\\/\s]+\\[^\\/\s]+|//[^/\s]+/[^/\s]+|/(?:Users|home|Volumes)/[^/]+|[A-Za-z]:[/\\])"
)


def _anonymize_str(text: str) -> str:
    if not text:
        return text
    stripped = text.strip()
    if (
        "\n" not in stripped
        and "\r" not in stripped
        and not any(ch in stripped for ch in (",", "，", "。", "；", "|", "<", ">", "\"", "'"))
        and _FULL_PATH_START_RE.match(stripped)
    ):
        scrubbed = _scrub_single_path_or_uri(stripped, full_string=True)
        if scrubbed != stripped:
            return scrubbed

    # Embedded path/URI scanning supporting multi-segment and space-containing user/volume paths cleanly.
    # Single-segment /Users/<user> or /Volumes/<vol> allows CJK/mixed space tokens while stopping at prose phrases.
    _prose_stop = (
        r"(?:请|已|将|被|把|让|给"
        r"|(?:从|到|向|对|于|在|为|由|并|且|与|和|及|或)(?=[\u4e00-\u9fff\s/])"
        r"|的(?:\s|[\u4e00-\u9fff]|$)"
        r"|了(?:\s|[，。；]|$)"
        r"|(?:未|不|无|需|可|会)(?=[\u4e00-\u9fff])"
        r"|(?:中|内|上|下)(?=[\u4e00-\u9fff\s，。；、]|$)"
        r"|确认|检查|核对|查看|审阅|验证|测试|完成|结束|挂载|卸载|导出|导入|生成|创建|新建"
        r"|打开|关闭|读取|写入|保存|删除|移除|清理|发现|包含|存在|显示|出现|提示|报错|失败|成功"
        r"|中断|恢复|中止|继续|运行|执行|调用|启动|停止|进行|使用|用于|属于|位于|作为|对应|相关"
        r"|即可|之后|之前|以内|以外|下方|上方|里面|目录|路径|文件)"
    )
    _root_tok = r"[^\s/\n\r\t\"'<>()（）【】\[\],，。；：|]+"
    _root_seg = rf"{_root_tok}(?: +(?!(?:{_prose_stop})){_root_tok})*"
    inline_re = re.compile(
        r"(?:"
        r"file:///[^\n\r\t\"'<>()（）【】\[\],，。；：|]+"
        r"|file://[^\s/\"'<>]+/[^\n\r\t\"'<>()（）【】\[\],，。；：|]+"
        r"|smb://[^\s\n\r\t\"'<>()（）【】\[\],，。；：|]+(?:/[^\n\r\t\"'<>()（）【】\[\],，。；：|]+)?"
        r"|\\\\[^\\/\s]+\\[^\\/\s\"'<>|]+(?:\\[^\n\r\t\"'<>()（）【】\[\],，。；：|]+)*"
        r"|//[^/\s]+/[^/\s\"'<>|]+(?:/[^\n\r\t\"'<>()（）【】\[\],，。；：|]+)*"
        rf"|/(?:Users|home)/{_root_seg}(?:/[^\n\r\t\"'<>()（）【】\[\],，。；：|]*)?"
        rf"|/Volumes/{_root_seg}(?:/[^\n\r\t\"'<>()（）【】\[\],，。；：|]*)?"
        r"|\b[A-Za-z]:[/\\][^\n\r\t\"'<>()（）【】\[\],，。；：|]*"
        r")"
    )

    def _repl(match: re.Match[str]) -> str:
        raw_tok = match.group(0)
        trimmed = raw_tok.rstrip(" ")
        trail = raw_tok[len(trimmed) :]
        # Preserve trailing whitespace / sentence suffix if stopped early by extension heuristic
        ext_m = _EXT_STOP_RE.match(trimmed)
        if ext_m and len(ext_m.group(1)) < len(trimmed):
            path_part = ext_m.group(1)
            suffix_part = trimmed[len(path_part) :]
            return _scrub_single_path_or_uri(path_part, full_string=False) + suffix_part + trail
        return _scrub_single_path_or_uri(trimmed, full_string=False) + trail

    out = inline_re.sub(_repl, text)

    # Scrub user@host style tokens only (never bare short usernames in prose!)
    out = re.sub(
        r"\b[A-Za-z0-9._-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b|\b[A-Za-z0-9._-]+@[A-Za-z0-9._-]+\.local\b",
        "[LOCAL_ACCOUNT]",
        out,
    )

    # Scrub actual hostnames only when >= 4 chars (plus base name without .local if >= 4)
    host_candidates: set[str] = set()
    for raw_host in (socket.gethostname(), platform.node()):
        if raw_host and len(raw_host) >= 4:
            host_candidates.add(raw_host)
            base_host = raw_host.split(".")[0]
            if len(base_host) >= 4:
                host_candidates.add(base_host)
    for token in sorted(host_candidates, key=len, reverse=True):
        out = re.sub(
            rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])",
            "[LOCAL_HOST]",
            out,
        )
    return out


def anonymize_value(value: Any) -> Any:
    """Recursively scrub local user paths, external drive roots, share URIs, dict keys, and host names."""
    if isinstance(value, str):
        return _anonymize_str(value)
    if isinstance(value, dict):
        res: dict[Any, Any] = {}
        for k, v in value.items():
            clean_k = _anonymize_str(k) if isinstance(k, str) else anonymize_value(k)
            target_k = clean_k
            if target_k in res and isinstance(target_k, str):
                suffix = 2
                while f"{clean_k}#{suffix}" in res:
                    suffix += 1
                target_k = f"{clean_k}#{suffix}"
            if isinstance(k, str) and k.strip().lower() in _IDENTITY_KEYS and isinstance(v, str) and v.strip():
                res[target_k] = "[LOCAL_IDENTITY]"
            else:
                res[target_k] = anonymize_value(v)
        return res
    if isinstance(value, list):
        return [anonymize_value(v) for v in value]
    if isinstance(value, tuple):
        return [anonymize_value(v) for v in value]
    return copy.deepcopy(value)


def _format_sec(val: Any) -> str:
    if val is None or val == "":
        return "待补充"
    try:
        return f"{float(val):.2f} 秒"
    except Exception:
        return str(val)


def _format_range(start_s: Any, end_s: Any) -> str:
    if start_s is None and end_s is None:
        return "整段自动排布"
    s = f"{float(start_s):.2f}" if start_s is not None else "0.00"
    e = f"{float(end_s):.2f}" if end_s is not None else "末尾"
    return f"{s}s - {e}s"


def _is_paid_block_error(err: str) -> bool:
    low = err.lower()
    keywords = ("vip", "svip", "paid", "allow_paid", "积分", "会员", "充值", "购买", "credit")
    return any(k in low for k in keywords)


def _format_zh_bool(v: Any) -> str:
    return "开启" if bool(v) else "关闭"


_ENTITLEMENT_ZH: dict[str, str] = {
    "free": "零积分免费",
    "free_verified": "零积分免费",
    "unknown": "未知／未核实",
    "VIP": "会员专享（VIP）",
    "SVIP": "超级会员专享（SVIP）",
    "credits": "积分付费",
}


def _format_packaging_view(eff_pkg: dict[str, Any]) -> dict[str, Any]:
    """Build unified plain-Chinese presentation strings shared by Markdown and HTML renderers."""
    transitions_zh: list[str] = []
    for t in eff_pkg.get("transitions") or []:
        safety = _SAFETY_ZH.get(str(t.get("subtitle_safety")), str(t.get("subtitle_safety")))
        ent_raw = str(t.get("entitlement") or "unknown")
        ent_zh = _ENTITLEMENT_ZH.get(ent_raw, ent_raw)
        transitions_zh.append(
            f"「{t['name']}」｜位置：{t.get('placement', '镜头衔接处')}｜资质：{ent_zh}｜字幕安全：{safety}"
        )

    effects_zh: list[str] = []
    for ef in eff_pkg.get("effects") or []:
        ent_raw = str(ef.get("entitlement") or "unknown")
        ent_zh = _ENTITLEMENT_ZH.get(ent_raw, ent_raw)
        effects_zh.append(
            f"{ef.get('tab', '特效')}：「{ef['name']}」（{ent_zh}，位置：{ef.get('placement', '当前点')}）"
        )

    colors_zh: list[str] = []
    for idx, c in enumerate(eff_pkg.get("color_adjustments") or [], start=1):
        p_desc = "、".join(f"{_PARAM_ZH.get(str(k), str(k))} {v}" for k, v in (c.get("params") or {}).items())
        if p_desc:
            colors_zh.append(f"基础调色第 {idx} 次：{p_desc}")

    visuals_zh: list[str] = []
    for idx, v in enumerate(eff_pkg.get("visual_properties") or [], start=1):
        parts: list[str] = []
        for k, val in v.items():
            label = _VISUAL_KEY_ZH.get(str(k), str(k))
            if k == "mirror":
                parts.append(f"{label} {_format_zh_bool(val)}")
            elif k == "opacity":
                parts.append(f"{label} {val}%")
            else:
                parts.append(f"{label} {val}")
        if parts:
            visuals_zh.append(f"画幅与显示属性第 {idx} 次：" + "、".join(parts))

    transforms_zh: list[str] = []
    for idx, tr in enumerate(eff_pkg.get("transforms") or [], start=1):
        parts = []
        for k, val in tr.items():
            label = _TRANSFORM_KEY_ZH.get(str(k), str(k))
            if k == "scale":
                parts.append(f"{label} {val}%")
            elif k == "rotate":
                parts.append(f"{label} {val} 度")
            elif k == "keyframe":
                parts.append(f"{label} {_format_zh_bool(val)}")
            elif k == "keyframe_mode":
                parts.append(f"{label} {_KEYFRAME_MODE_ZH.get(str(val), str(val))}")
            else:
                parts.append(f"{label} {val}")
        if parts:
            transforms_zh.append(f"缩放构图第 {idx} 次：" + "、".join(parts))

    sub = eff_pkg.get("subtitles") or {}
    sub_count = int(sub.get("count", 0))
    sub_font = sub.get("font_size") or "默认"
    sub_scope = "全轨统一生效" if sub.get("apply_all", True) else "单条处理"
    pos_parts: list[str] = []
    if sub.get("pos_x") is not None:
        pos_parts.append(f"水平偏移 {sub['pos_x']}")
    if sub.get("pos_y") is not None:
        pos_parts.append(f"垂直偏移 {sub['pos_y']}")
    pos_txt = f"；位置：{'、'.join(pos_parts)}" if pos_parts else ""
    subtitle_summary_zh = f"共 {sub_count} 条；字号：{sub_font}{pos_txt}；样式范围：{sub_scope}。"

    intro_zh = [f"{x['role']}「{x['item']}」" for x in (eff_pkg.get("intro_outro") or [])]

    audio_zh: list[str] = []
    for a in eff_pkg.get("audio_and_bgm") or []:
        t_zh = str(a.get("type", "音频"))
        name_zh = str(a.get("name", ""))
        detail = a.get("detail")
        if isinstance(detail, dict) and detail:
            d_parts: list[str] = []
            for k, val in detail.items():
                lbl = _AUDIO_KEY_ZH.get(str(k), str(k))
                if k == "mute":
                    d_parts.append(f"{lbl} {_format_zh_bool(val)}")
                elif k == "volume_db":
                    d_parts.append(f"{lbl} {val} dB")
                elif k in ("fade_in_s", "fade_out_s"):
                    d_parts.append(f"{lbl} {val} 秒")
                else:
                    d_parts.append(f"{lbl} {val}")
            audio_zh.append(f"{t_zh}「{name_zh}」（{'、'.join(d_parts)}）")
        elif isinstance(detail, str) and detail.strip():
            audio_zh.append(f"{t_zh}「{name_zh}」（{detail.strip()}）")
        else:
            audio_zh.append(f"{t_zh}「{name_zh}」")

    return {
        "transitions_zh": transitions_zh,
        "effects_zh": effects_zh,
        "colors_zh": colors_zh,
        "visuals_zh": visuals_zh,
        "transforms_zh": transforms_zh,
        "combined_visual_effects_zh": effects_zh + colors_zh + visuals_zh + transforms_zh,
        "subtitle_summary_zh": subtitle_summary_zh,
        "intro_outro_zh": intro_zh,
        "audio_and_bgm_zh": audio_zh,
    }


class ReportSessionLedger:
    """Thread-unsafe sequential trace accumulator for one MCP editing session."""

    def __init__(self) -> None:
        self._catalog_by_name: dict[str, dict[str, Any]] | None = None
        self.reset()

    def reset(
        self,
        *,
        project_title: str = "剪映自动化剪辑任务",
        theme: str = "",
        aspect_ratio: str = "",
        target_duration_s: float | None = None,
        credits_before: float | int | None = None,
        credits_budget_pool: float | int | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        self.session_id = uuid.uuid4().hex[:12]
        self.started_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.started_mono = time.monotonic()
        self.project_title = project_title
        self.theme = theme
        self.aspect_ratio = aspect_ratio
        self.resolution = ""
        self.export_format = ""
        self.export_path = ""
        self.exported_duration_s: float | None = target_duration_s
        self.target_duration_s = target_duration_s
        self.credits_before = credits_before
        self.credits_after = credits_before
        self.credits_spent = 0
        self.credits_budget_pool = credits_budget_pool
        self.session_notes = notes
        self.media_selections: list[dict[str, Any]] = []
        self.operations: list[dict[str, Any]] = []
        self.transitions: list[dict[str, Any]] = []
        self.effects: list[dict[str, Any]] = []
        self.color_adjustments: list[dict[str, Any]] = []
        self.visual_properties: list[dict[str, Any]] = []
        self.transforms: list[dict[str, Any]] = []
        self.subtitles: dict[str, Any] = {
            "imported_files": [],
            "count": 0,
            "edited_lines": [],
            "font_size": None,
            "pos_x": None,
            "pos_y": None,
            "apply_all": True,
        }
        self.intro_outro: list[dict[str, Any]] = []
        self.audio_and_bgm: list[dict[str, Any]] = []
        self.skipped_paid_items: list[dict[str, Any]] = []
        self.manual_suggestions: list[str] = []
        self.last_timeline_status: dict[str, Any] = {}
        return self.session_meta()

    def session_meta(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "started_at": self.started_at,
            "project_title": self.project_title,
            "theme": self.theme,
            "operation_count": len(self.operations),
            "media_count": len(self.media_selections),
        }

    def _lookup_card(self, card_name: str, kind_hint: str | None = None) -> dict[str, Any] | None:
        if self._catalog_by_name is None:
            cards: dict[str, dict[str, Any]] = {}
            try:
                for card in load_catalog():
                    name = str(
                        card.get("exact_search_name")
                        or card.get("search_name")
                        or card.get("name")
                        or ""
                    ).strip()
                    kind = str(card.get("kind") or "")
                    if name:
                        cards[f"{kind}:{name}"] = card
                        cards.setdefault(name, card)
            except Exception:
                cards = {}
            self._catalog_by_name = cards
        target = card_name.strip()
        if kind_hint:
            exact = self._catalog_by_name.get(f"{kind_hint}:{target}")
            if exact is not None:
                return exact
        return self._catalog_by_name.get(target)

    def record_media_selection(
        self,
        *,
        source_path: str,
        source_start_s: float = 0.0,
        source_end_s: float | None = None,
        timeline_start_s: float | None = None,
        timeline_end_s: float | None = None,
        reason: str = "",
        role: str = "正片镜头",
        clip_name: str = "",
    ) -> dict[str, Any]:
        p = pathlib.Path(source_path)
        entry = {
            "index": len(self.media_selections) + 1,
            "filename": clip_name or p.name or source_path,
            "source_path": str(source_path),
            "role": role,
            "source_start_s": float(source_start_s),
            "source_end_s": float(source_end_s) if source_end_s is not None else None,
            "timeline_start_s": float(timeline_start_s) if timeline_start_s is not None else None,
            "timeline_end_s": float(timeline_end_s) if timeline_end_s is not None else None,
            "reason": reason or "依据已有素材特性选用",
        }
        self.media_selections.append(entry)
        if role in ("片头", "片尾", "包装"):
            self.intro_outro.append({"role": role, "item": entry["filename"], "detail": entry["reason"]})
        elif role in ("背景音乐", "配乐", "音效"):
            self.audio_and_bgm.append({"type": role, "name": entry["filename"], "detail": entry["reason"]})
        return entry

    def _summarize_operation(self, tool_name: str, args: dict[str, Any], result: Any, error: str | None) -> str:
        base = _TOOL_NAME_ZH.get(tool_name, tool_name)
        res = result if isinstance(result, dict) else {}
        if res.get("aborted_vip_interlock"):
            return f"{base}（VIP/付费拦截中止）"
        if error or res.get("ok") is False:
            return f"{base}（执行异常）"
        if tool_name == "jianying_build_fcpxml":
            clips = res.get("clips") or args.get("clips") or ([args["source_path"]] if args.get("source_path") else [])
            return f"{base}：共拼接 {len(clips)} 段素材"
        if tool_name == "jianying_set_visual_properties":
            parts = []
            if args.get("canvas_ratio"):
                parts.append(f"画幅 {args['canvas_ratio']}")
            if args.get("opacity") is not None:
                parts.append(f"不透明度 {args['opacity']}%")
            if args.get("blend_mode"):
                parts.append(f"混合 {args['blend_mode']}")
            if args.get("mirror") is not None:
                parts.append(f"水平镜像 {_format_zh_bool(args['mirror'])}")
            return f"{base}（{'、'.join(parts) or '参数更新'}）"
        if tool_name == "jianying_set_color_adjust":
            p = dict(args.get("params") or {})
            for k in _PARAM_ZH:
                if k in args and args[k] is not None and k not in p:
                    p[k] = args[k]
            items = [f"{_PARAM_ZH.get(k, k)}={v}" for k, v in p.items()]
            return f"{base}（{', '.join(items)}）"
        if tool_name == "jianying_apply_panel_card":
            return f"{base}：{args.get('tab', '')} -「{args.get('card_name', '')}」"
        if tool_name == "jianying_style_subtitles":
            parts = []
            if args.get("font_size") is not None:
                parts.append(f"字号 {args['font_size']}")
            if args.get("pos_x") is not None or args.get("pos_y") is not None:
                parts.append(f"位置 ({args.get('pos_x', '-')}, {args.get('pos_y', '-')})")
            return f"{base}（{'，'.join(parts) or '全轨样式'}）"
        if tool_name == "jianying_export":
            if args.get("audio_only"):
                return f"{base}：纯音频 {args.get('audio_fmt') or args.get('fmt') or 'wav'}"
            return f"{base}：{args.get('sharpness') or '1080p'} / {args.get('fmt') or 'mp4'}"
        if tool_name == "jianying_timeline_command":
            raw_cmd = str(args.get("cmd", "")).strip()
            cmd_zh = _TIMELINE_CMD_ZH.get(raw_cmd, "未映射时间线指令")
            return f"{base}：{cmd_zh}"
        if tool_name == "jianying_import_srt":
            return f"{base}：{pathlib.Path(str(args.get('path', ''))).name}"
        if tool_name == "jianying_import_media":
            return f"{base}：{pathlib.Path(str(args.get('path', ''))).name}"
        return base

    def _record_compiled_steps(self, args: dict[str, Any], result: dict[str, Any]) -> None:
        """Consume only returned steps, including those completed before an abort."""
        tools = {
            "build_fcpxml": "jianying_build_fcpxml", "import_fcpxml": "jianying_import_fcpxml",
            "import_media": "jianying_import_media", "import_srt": "jianying_import_srt",
            "select_clip": "jianying_select_clip", "seek": "jianying_seek",
            "cut": "jianying_cut_clip", "batch_cut": "jianying_cut_clip",
            "shortcut": "jianying_shortcut", "next_cut": "jianying_shortcut",
            "prev_cut": "jianying_shortcut", "speed": "jianying_set_speed",
            "transform": "jianying_set_transform", "color": "jianying_set_color_adjust",
            "audio": "jianying_set_audio_inspector", "animation": "jianying_set_clip_animation",
            "panel_card": "jianying_apply_panel_card", "style_subtitles": "jianying_style_subtitles",
            "export": "jianying_export", "return_home": "jianying_return_home",
        }
        steps = result.get("steps")
        if not isinstance(steps, list):
            return
        original_ops = args.get("ops") or []
        for step in steps:
            if not isinstance(step, dict) or step.get("op") not in tools:
                continue
            op = step["op"]
            step_args = step.get("args")
            # Older traces may omit args; only reuse an original step when its
            # index and operation agree (lowered cut plans insert extra steps).
            index = step.get("index")
            if not isinstance(step_args, dict):
                source = (original_ops[index] if isinstance(original_ops, list)
                          and type(index) is int and 0 <= index < len(original_ops) else {})
                step_args = {k: v for k, v in source.items() if k != "op"} if isinstance(source, dict) and source.get("op") == op else {}
            step_args = copy.deepcopy(step_args)
            if op in ("import_media", "import_srt", "import_fcpxml") and "abs_path" in step_args:
                step_args["path"] = step_args.pop("abs_path")
            if op == "select_clip" and "prefix" in step_args:
                step_args["track_prefix"] = step_args.pop("prefix")
            if op == "seek" and "target_tc" in step_args:
                step_args["timecode"] = step_args.pop("target_tc")
            if op == "batch_cut":
                step_args["batch"] = True
            if op in ("next_cut", "prev_cut"):
                step_args["command"] = "next-cut" if op == "next_cut" else "prev-cut"
            step_result = step.get("result")
            failed = step.get("ok") is False
            self.record_operation(
                tools[op], step_args, step_result,
                status=step.get("status") or ("error" if failed else "ok"),
                duration_ms=step.get("duration_ms", 0.0),
                error=step.get("error") or ("编译步骤未成功完成" if failed else None),
            )
            # Keep exact parameters and execution evidence in the trace, even
            # for speed/cut steps that have no separate packaging collection.
            self.operations[-1].update(
                compiled_step_index=index, args=step_args, result=copy.deepcopy(step_result),
                **{k: copy.deepcopy(step[k]) for k in
                   ("requested_mode", "actual_mode", "fallback_reason", "exception_summary", "display_key")
                   if k in step},
            )

    def record_operation(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: Any = None,
        *,
        status: str = "ok",
        duration_ms: float = 0.0,
        error: str | None = None,
    ) -> None:
        if tool_name in ("jianying_start_report_session",):
            return

        res = result if isinstance(result, dict) else {}
        paid_abort = bool(res.get("aborted_vip_interlock")) or bool(error and _is_paid_block_error(error))
        effective_status = status
        effective_error = error
        if paid_abort:
            effective_status = "aborted"
            effective_error = error or str(res.get("reason") or "VIP/付费内容自动拦截中止")
        elif res.get("ok") is False or status != "ok" or error:
            effective_status = "error" if status == "ok" else status
            effective_error = error or str(res.get("error") or res.get("reason") or "操作未成功完成")

        seq = len(self.operations) + 1
        entry = {
            "seq": seq,
            "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
            "tool": tool_name,
            "summary_zh": self._summarize_operation(tool_name, args, result, effective_error),
            "status": effective_status,
            "duration_ms": round(float(duration_ms), 1),
            "error": effective_error,
        }
        self.operations.append(entry)

        if tool_name == "jianying_run_compiled_plan":
            # An outer failure must not discard successful earlier edits or
            # exports. The executor supplies its partial trace on failure too.
            self._record_compiled_steps(args, res)

        if effective_status != "ok":
            if paid_abort:
                self.skipped_paid_items.append({
                    "tool": tool_name,
                    "target": str(args.get("card_name") or args.get("title") or tool_name),
                    "reason": effective_error or "付费门禁拦截",
                })
            return

        if tool_name == "jianying_get_timeline_status":
            self.last_timeline_status = res
        elif tool_name == "jianying_build_fcpxml" and not self.media_selections:
            fps = float(res.get("fps") or args.get("fps") or 30)
            norm_clips = res.get("clips")
            if isinstance(norm_clips, list) and norm_clips:
                for idx, clip in enumerate(norm_clips, start=1):
                    src = str(clip.get("source_path") or args.get("source_path") or "")
                    s0 = float(clip.get("start_s", 0.0))
                    dur = float(clip.get("duration_s", 0.0))
                    t0 = float(clip.get("offset_s", 0.0))
                    self.media_selections.append({
                        "index": idx,
                        "filename": clip.get("name") or pathlib.Path(src).name or f"clip_{idx}",
                        "source_path": src,
                        "role": "正片镜头",
                        "source_start_s": round(s0, 3),
                        "source_end_s": round(s0 + max(0.0, dur), 3),
                        "timeline_start_s": round(t0, 3),
                        "timeline_end_s": round(t0 + max(0.0, dur), 3),
                        "reason": "由工程拼接清单自动登记",
                    })
            else:
                raw_clips = args.get("clips") or ([{"source_path": args["source_path"]}] if args.get("source_path") else [])
                cursor = 0.0
                for idx, clip in enumerate(raw_clips, start=1):
                    src = str(clip.get("source_path") or args.get("source_path") or "")
                    s0 = float(clip.get("start_s", 0.0))
                    dur_val: float | None = None
                    if clip.get("duration_s") is not None:
                        dur_val = max(0.0, float(clip["duration_s"]))
                    elif clip.get("end_s") is not None:
                        dur_val = max(0.0, float(clip["end_s"]) - s0)
                    t0 = float(clip["offset_s"]) if clip.get("offset_s") is not None else cursor
                    s1 = round(s0 + dur_val, 3) if dur_val is not None else None
                    t1 = round(t0 + dur_val, 3) if dur_val is not None else None
                    self.media_selections.append({
                        "index": idx,
                        "filename": clip.get("name") or pathlib.Path(src).name or f"clip_{idx}",
                        "source_path": src,
                        "role": "正片镜头",
                        "source_start_s": round(s0, 3),
                        "source_end_s": s1,
                        "timeline_start_s": round(t0, 3),
                        "timeline_end_s": t1,
                        "reason": "由工程拼接清单自动登记",
                    })
                    if dur_val is not None:
                        cursor = t0 + dur_val
            if res.get("total_duration_s") is not None:
                self.exported_duration_s = round(float(res["total_duration_s"]), 3)
            elif res.get("total_frames") and fps > 0:
                self.exported_duration_s = round(float(res["total_frames"]) / fps, 3)
        elif tool_name == "jianying_set_visual_properties":
            if args.get("canvas_ratio"):
                self.aspect_ratio = str(args["canvas_ratio"])
            vis = {k: args[k] for k in ("canvas_ratio", "opacity", "blend_mode", "mirror") if args.get(k) is not None}
            if vis:
                self.visual_properties.append(vis)
        elif tool_name == "jianying_set_color_adjust":
            p = dict(args.get("params") or {})
            for k in _PARAM_ZH:
                if k in args and args[k] is not None and k not in p:
                    p[k] = args[k]
            if p:
                self.color_adjustments.append({"params": p, "auto_enabled": res.get("auto_enabled", False)})
        elif tool_name == "jianying_set_transform":
            tr = {k: args[k] for k in ("scale", "pos_x", "pos_y", "rotate", "keyframe", "keyframe_mode") if k in args and args[k] is not None}
            if tr:
                self.transforms.append(tr)
        elif tool_name == "jianying_import_srt":
            srt_path = pathlib.Path(str(args.get("path", "")))
            self.subtitles["imported_files"].append(srt_path.name)
            try:
                if srt_path.is_file():
                    blocks = [b for b in srt_path.read_text(encoding="utf-8", errors="ignore").strip().split("\n\n") if b.strip()]
                    self.subtitles["count"] = max(int(self.subtitles["count"]), len(blocks))
            except Exception:
                pass
        elif tool_name == "jianying_edit_subtitle":
            self.subtitles["edited_lines"].append({"index": args.get("index"), "text": args.get("text")})
        elif tool_name == "jianying_style_subtitles":
            if args.get("font_size") is not None:
                self.subtitles["font_size"] = args.get("font_size")
            if args.get("pos_x") is not None:
                self.subtitles["pos_x"] = args.get("pos_x")
            if args.get("pos_y") is not None:
                self.subtitles["pos_y"] = args.get("pos_y")
            self.subtitles["apply_all"] = bool(args.get("apply_all", True))
        elif tool_name == "jianying_apply_panel_card":
            tab = str(args.get("tab") or "")
            card_name = str(args.get("card_name") or "")
            card = self._lookup_card(
                card_name,
                "transition" if tab == "转场" else ("video_effect" if tab == "特效" else None),
            )
            sub_safety = None
            ent = "unknown"
            hazard = "未核实（未收录于内置词典）"
            card_id = None
            if card:
                card_id = card.get("card_id")
                ent = str(card.get("entitlement") or "unknown")
                safety_obj = card.get("frame_and_subtitle_safety") or card.get("subtitle_safety") or {}
                if isinstance(safety_obj, dict):
                    sub_safety = safety_obj.get("lower_third_intrusion") or safety_obj.get("level")
                hz = card.get("verified_hazards") or card.get("hazards") or []
                hazard = "；".join(str(x) for x in hz) if hz else "已核实无已知暗雷"
            item = {
                "tab": tab,
                "name": card_name,
                "card_id": card_id,
                "category": args.get("category") or (card.get("category") if card else ""),
                "entitlement": ent,
                "subtitle_safety": sub_safety or "未知／未建档",
                "hazard": hazard,
                "placement": res.get("placement") or "时间线当前点",
            }
            if tab == "转场":
                self.transitions.append(item)
            elif tab == "音频":
                self.audio_and_bgm.append({"type": "剪映音乐/音效", "name": card_name, "entitlement": ent})
            else:
                self.effects.append(item)
        elif tool_name == "jianying_set_audio_inspector":
            self.audio_and_bgm.append({
                "type": "音频参数调节",
                "name": "主音轨/选中片段",
                "detail": {k: args[k] for k in ("volume_db", "fade_in_s", "fade_out_s", "mute") if k in args and args[k] is not None},
            })
        elif tool_name == "jianying_export":
            exp_path = res.get("exported_path") or res.get("export_path")
            if exp_path:
                self.export_path = str(exp_path)
            if args.get("sharpness"):
                self.resolution = str(args["sharpness"])
            if args.get("fmt"):
                self.export_format = str(args["fmt"]).upper()
            elif args.get("audio_only"):
                self.export_format = str(args.get("audio_fmt") or "WAV").upper()
            elif not self.export_format:
                self.export_format = "MP4"

    @staticmethod
    def _validate_overrides(overrides: dict[str, Any] | None) -> dict[str, Any]:
        if overrides is None:
            return {}
        if not isinstance(overrides, dict):
            raise ValueError("Report overrides must be an object")
        clean: dict[str, Any] = {}
        for k, v in overrides.items():
            if k not in _ALLOWED_OVERRIDE_KEYS:
                raise ValueError(f"Unsupported report override key '{k}'; allowed={sorted(_ALLOWED_OVERRIDE_KEYS)}")
            if k in _NUMERIC_OVERRIDE_KEYS and v is not None:
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) < 0:
                    raise ValueError(f"Report override '{k}' must be a finite non-negative number (got {v!r})")
                clean[k] = int(v) if isinstance(v, int) else float(v)
            elif v is not None:
                if not isinstance(v, str):
                    raise ValueError(f"Report override '{k}' must be a string (got {type(v).__name__})")
                clean[k] = v
        return clean

    def build_report_data(
        self,
        *,
        yield_events: list[dict[str, Any]] | None = None,
        extra_advice: list[str] | None = None,
        overrides: dict[str, Any] | None = None,
        anonymize_paths: bool = False,
    ) -> dict[str, Any]:
        ov = self._validate_overrides(overrides)
        elapsed_s = round(max(0.0, time.monotonic() - self.started_mono), 1)
        yields = list(yield_events or [])
        failed_ops = [op for op in self.operations if op["status"] != "ok"]
        skipped_paid = copy.deepcopy(self.skipped_paid_items)

        advice: list[str] = list(self.manual_suggestions)
        if extra_advice:
            advice.extend(str(x) for x in extra_advice if str(x).strip())

        blocks = [t["name"] for t in self.transitions if t.get("subtitle_safety") == "blocks_subtitles"]
        if blocks:
            advice.append(
                f"所选转场「{'、'.join(blocks)}」在切换瞬间会遮挡画面底部字幕区，如遇台词重叠建议微调转场位置或错开字幕时间。"
            )
        if not self.subtitles.get("apply_all", True):
            advice.append("如需单独微调某一条字幕样式，请在剪映右侧字幕面板确认“应用到全部”开关状态。")
        if yields:
            aborted_yields = [
                y
                for y in yields
                if isinstance(y, dict) and (y.get("aborted_after_commit") or y.get("outcome") == "aborted_after_commit")
            ]
            resumed_yields = [
                y
                for y in yields
                if isinstance(y, dict)
                and not y.get("aborted_after_commit")
                and y.get("outcome") != "aborted_after_commit"
                and y.get("resumed") is not False
            ]
            commit_abort_ops = [
                op
                for op in failed_ops
                if "UserTouchYieldAfterCommit" in str(op.get("error") or "")
                or "refusing automatic replay" in str(op.get("error") or "")
            ]
            if aborted_yields or commit_abort_ops:
                n_abort = max(len(aborted_yields), len(commit_abort_ops)) if aborted_yields else len(commit_abort_ops)
                n_resumed = (
                    len(resumed_yields)
                    if aborted_yields
                    else sum(1 for y in resumed_yields if y.get("resumed") is True)
                )
                total_yields = max(len(yields), n_resumed + n_abort)
                if n_resumed > 0:
                    advice.append(
                        f"执行期间共检测到 {total_yields} 次键鼠物理介入：其中 {n_resumed} 次在静默后恢复，"
                        f"另有 {n_abort} 次因发生于不可逆操作提交后，系统已立即停手中止（未自动恢复或盲重放），请人工检查时间线。"
                    )
                else:
                    advice.append(
                        f"执行期间检测到 {total_yields} 次键鼠物理介入，因不可逆操作已提交，系统已立即停手中止（未执行静默自动恢复或盲目重放），请人工复核时间线状态。"
                    )
            else:
                advice.append(
                    f"执行期间共检测到 {len(yields)} 次键鼠物理操作，均处于可恢复阶段并已自动停手让路、静默后恢复，建议回放成片确认衔接细节。"
                )
        if skipped_paid:
            advice.append(
                f"本次共有 {len(skipped_paid)} 项操作因触发 VIP/积分或导出门禁检查被安全拦截中止，请人工确认是否更换为免费卡片或调整导出设置。"
            )
        if failed_ops:
            advice.append(
                f"流程中存在 {len(failed_ops)} 步异常或未完成操作，请先排查失败步骤（见上方操作流水与失败记录）后再决定是否重新导出。"
            )
        has_ops = bool(self.operations)
        has_export_op = any(
            op["tool"] == "jianying_export" and op["status"] == "ok" for op in self.operations
        ) and bool(self.export_path)
        if not advice and not failed_ops and not skipped_paid:
            if not has_ops:
                advice.append("当前会话尚未执行任何剪辑或导出操作，请先导入素材并执行编辑流程后再复核成片。")
            elif not has_export_op:
                advice.append("当前已记录的准备与编辑步骤均已完成，但本会话尚未执行或未记录成功的成片导出操作，请在确认时间线后完成导出并核对文件。")
            else:
                advice.append("全部步骤（含成片导出与结果核对）均已自动完成，未发现阻塞性异常；可按需播放成片检查视听节奏。")

        title = str(ov.get("project_title") or self.project_title)
        theme = str(ov.get("theme") or self.theme or title)
        duration_s = ov.get("duration_s") if ov.get("duration_s") is not None else self.exported_duration_s
        aspect = str(ov.get("aspect_ratio") or self.aspect_ratio or "16:9 横屏")
        resolution = str(ov.get("resolution") or self.resolution or "1080p")
        export_format = str(ov.get("export_format") or self.export_format or "MP4")
        export_path = str(ov.get("export_path") or self.export_path or "待导出/未记录路径")
        credits_before = ov.get("credits_before", self.credits_before)
        credits_after = ov.get("credits_after", self.credits_after)
        credits_spent = ov.get("credits_spent", self.credits_spent)

        data: dict[str, Any] = {
            "schema_version": "1.0",
            "server_version": __version__,
            "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "session": {
                "session_id": self.session_id,
                "started_at": self.started_at,
                "elapsed_seconds": elapsed_s,
                "notes": ov.get("notes", self.session_notes),
            },
            "overview": {
                "project_title": title,
                "theme": theme,
                "duration_s": duration_s,
                "aspect_ratio": aspect,
                "resolution": resolution,
                "export_format": export_format,
                "export_path": export_path,
                "total_elapsed_s": elapsed_s,
                "credits_before": credits_before,
                "credits_after": credits_after,
                "credits_spent": credits_spent,
                "credits_budget_pool": self.credits_budget_pool,
            },
            "media_selections": copy.deepcopy(self.media_selections),
            "operations": copy.deepcopy(self.operations),
            "effects_and_packaging": {
                "transitions": copy.deepcopy(self.transitions),
                "effects": copy.deepcopy(self.effects),
                "color_adjustments": copy.deepcopy(self.color_adjustments),
                "visual_properties": copy.deepcopy(self.visual_properties),
                "transforms": copy.deepcopy(self.transforms),
                "subtitles": copy.deepcopy(self.subtitles),
                "intro_outro": copy.deepcopy(self.intro_outro),
                "audio_and_bgm": copy.deepcopy(self.audio_and_bgm),
            },
            "anomalies_and_advice": {
                "idle_yield_count": len(yields),
                "idle_yield_events": yields,
                "skipped_paid_items": skipped_paid,
                "failed_operations": failed_ops,
                "manual_review_suggestions": advice,
            },
            "timeline_state": copy.deepcopy(self.last_timeline_status),
        }
        if anonymize_paths:
            data = anonymize_value(data)
        return data


def render_human_markdown(report: dict[str, Any]) -> str:
    """Render pure plain-language Simplified Chinese Markdown report without code/JSON blocks."""
    ov = report["overview"]
    pkg = _format_packaging_view(report["effects_and_packaging"])
    credits_str = (
        f"本次新增消耗 {ov['credits_spent']} 积分"
        if ov.get("credits_before") is None
        else f"消耗 {ov['credits_spent']} 积分（余 {ov['credits_after']}，原 {ov['credits_before']}）"
    )
    lines: list[str] = [
        f"# 剪映 MCP 剪辑执行报告：{ov['project_title']}",
        "",
        f"- 服务端版本：实验测试版（v{report['server_version']}） ｜ 生成时间：{report['generated_at']}",
        "",
        "## 一、成片概览",
        "",
        "| 项目 | 结果 |",
        "|---|---|",
        f"| 片名 / 主题 | {ov['project_title']}（{ov['theme']}） |",
        f"| 成片时长 | {_format_sec(ov['duration_s'])} |",
        f"| 画幅与清晰度 | {ov['aspect_ratio']} · {ov['resolution']} |",
        f"| 导出格式 | {ov['export_format']} |",
        f"| 成片保存位置 | {ov['export_path']} |",
        f"| 全流程总耗时 | {ov['total_elapsed_s']} 秒 |",
        f"| 剪映积分变动 | {credits_str} |",
        "",
        "## 二、素材选用清单",
        "",
    ]

    media = report.get("media_selections") or []
    if not media:
        lines.append("本次未单独登记外部素材片段选区。")
    else:
        lines.extend([
            "| 序号 | 素材名 / 角色 | 原片取用起止 | 成片出场时间 | 选用理由 |",
            "|---:|---|---|---|---|",
        ])
        for m in media:
            lines.append(
                f"| {m['index']} | {m['filename']}（{m.get('role', '正片')}） | "
                f"{_format_range(m.get('source_start_s'), m.get('source_end_s'))} | "
                f"{_format_range(m.get('timeline_start_s'), m.get('timeline_end_s'))} | "
                f"{m.get('reason', '')} |"
            )

    lines.extend(["", "## 三、操作执行流水", ""])
    ops = report.get("operations") or []
    if not ops:
        lines.append("暂无可执行动作流水记录。")
    else:
        lines.extend([
            "| 序号 | 时间 | 动作说明 | 状态 | 耗时 |",
            "|---:|---|---|---|---:|",
        ])
        for op in ops:
            st_zh = "成功" if op["status"] == "ok" else ("拦截中止" if op["status"] == "aborted" else "异常（已记录）")
            lines.append(
                f"| {op['seq']} | {op['timestamp']} | {op['summary_zh']} | {st_zh} | {op['duration_ms']} 毫秒 |"
            )

    lines.extend(["", "## 四、效果与包装明细", ""])
    lines.append(f"- **转场清单（共 {len(pkg['transitions_zh'])} 处）**：")
    if not pkg["transitions_zh"]:
        lines.append("  - 未添加转场效果。")
    else:
        for item in pkg["transitions_zh"]:
            lines.append(f"  - {item}")

    lines.append(
        f"- **特效、调色、显示与变换（特效/贴纸 {len(pkg['effects_zh'])} 项、调色 {len(pkg['colors_zh'])} 次、显示 {len(pkg['visuals_zh'])} 次、变换 {len(pkg['transforms_zh'])} 次）**："
    )
    if not pkg["combined_visual_effects_zh"]:
        lines.append("  - 维持素材原画风格。")
    else:
        for item in pkg["combined_visual_effects_zh"]:
            lines.append(f"  - {item}")

    lines.append(f"- **字幕明细**：{pkg['subtitle_summary_zh']}")
    if pkg["intro_outro_zh"]:
        lines.append("- **片头、片尾与包装**：" + "；".join(pkg["intro_outro_zh"]))
    else:
        lines.append("- **片头、片尾与包装**：未单独登记独立包装件。")
    if pkg["audio_and_bgm_zh"]:
        lines.append("- **背景音乐与音频处理**：" + "；".join(pkg["audio_and_bgm_zh"]))
    else:
        lines.append("- **背景音乐与音频处理**：保留原片同期声。")

    lines.extend(["", "## 五、异常、避坑与人工建议", ""])
    anom = report["anomalies_and_advice"]
    lines.append(f"- **键鼠碰撞自动让路**：本次触发 {anom['idle_yield_count']} 次。")
    skipped = anom.get("skipped_paid_items") or []
    lines.append(f"- **付费/VIP 拦截**：共自动避开 {len(skipped)} 项付费内容。")
    failed = anom.get("failed_operations") or []
    if failed:
        lines.append("- **失败操作记录**：" + "；".join(f"第{f['seq']}步 {f['summary_zh']}" for f in failed))
    else:
        lines.append("- **失败操作记录**：全程无报错失败操作。")
    lines.append("- **人工复核建议**：")
    for item in anom.get("manual_review_suggestions") or []:
        lines.append(f"  - {item}")

    lines.append("")
    return "\n".join(lines)


def render_human_html(report: dict[str, Any]) -> str:
    """Render clean Simplified Chinese HTML report suitable for instant desktop preview."""
    ov = report["overview"]
    e = html.escape
    media = report.get("media_selections") or []
    ops = report.get("operations") or []
    pkg = _format_packaging_view(report["effects_and_packaging"])
    anom = report["anomalies_and_advice"]

    credits_str = (
        f"本次新增消耗 {ov['credits_spent']} 积分"
        if ov.get("credits_before") is None
        else f"消耗 {ov['credits_spent']} 积分（余 {ov['credits_after']}，原 {ov['credits_before']}）"
    )

    media_rows = "".join(
        f"<tr><td>{e(str(m['index']))}</td><td>{e(str(m['filename']))}（{e(str(m.get('role', '正片')))}）</td>"
        f"<td>{e(_format_range(m.get('source_start_s'), m.get('source_end_s')))}</td>"
        f"<td>{e(_format_range(m.get('timeline_start_s'), m.get('timeline_end_s')))}</td>"
        f"<td>{e(str(m.get('reason', '')))}</td></tr>"
        for m in media
    ) or '<tr><td colspan="5">本次未单独登记外部素材片段选区。</td></tr>'

    op_rows = "".join(
        f"<tr><td>{e(str(op['seq']))}</td><td>{e(str(op['timestamp']))}</td>"
        f"<td>{e(str(op['summary_zh']))}</td>"
        f"<td>{e('成功' if op['status'] == 'ok' else ('拦截中止' if op['status'] == 'aborted' else '异常'))}</td>"
        f"<td>{e(str(op['duration_ms']))} 毫秒</td></tr>"
        for op in ops
    ) or '<tr><td colspan="5">暂无动作流水。</td></tr>'

    trans_items = "".join(f"<li>{e(item)}</li>" for item in pkg["transitions_zh"]) or "<li>未添加转场效果。</li>"
    extra_items = "".join(f"<li>{e(item)}</li>" for item in pkg["combined_visual_effects_zh"]) or "<li>维持素材原画风格。</li>"
    intro_items = "".join(f"<li>{e(item)}</li>" for item in pkg["intro_outro_zh"]) or "<li>未单独登记独立包装件。</li>"
    audio_items = "".join(f"<li>{e(item)}</li>" for item in pkg["audio_and_bgm_zh"]) or "<li>保留原片同期声。</li>"
    advice_items = "".join(f"<li>{e(str(s))}</li>" for s in (anom.get("manual_review_suggestions") or []))
    failed_ops = anom.get("failed_operations") or []
    failed_line = (
        "；".join(f"第{f['seq']}步 {f['summary_zh']}" for f in failed_ops)
        if failed_ops
        else "全程无报错失败操作。"
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>剪映 MCP 剪辑执行报告 - {e(str(ov['project_title']))}</title>
<style>
  :root {{ --bg:#f7f8fa; --card:#ffffff; --text:#18212f; --muted:#5c667a; --line:#e4e8f0; --accent:#1858d6; --ok:#127c47; }}
  body {{ margin:0; padding:32px 20px; background:var(--bg); color:var(--text); font-family:"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif; line-height:1.6; }}
  .wrap {{ max-width:960px; margin:0 auto; }}
  .hero {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:24px 28px; margin-bottom:20px; }}
  h1 {{ margin:0 0 8px 0; font-size:24px; }}
  .meta {{ color:var(--muted); font-size:14px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-top:16px; }}
  .kpi {{ background:#f3f6fc; border-radius:10px; padding:12px 14px; }}
  .kpi b {{ display:block; font-size:16px; color:var(--accent); margin-top:2px; word-break:break-all; }}
  section {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:20px 26px; margin-bottom:16px; }}
  h2 {{ margin:0 0 12px 0; font-size:18px; border-left:4px solid var(--accent); padding-left:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:14px; }}
  th, td {{ border-bottom:1px solid var(--line); padding:8px 10px; text-align:left; vertical-align:top; }}
  th {{ background:#f5f7fb; color:var(--muted); font-weight:600; }}
  ul {{ margin:6px 0 0 20px; padding:0; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <h1>剪映 MCP 剪辑执行报告：{e(str(ov['project_title']))}</h1>
    <div class="meta">实验测试版（v{e(str(report['server_version']))}） ｜ 生成时间：{e(str(report['generated_at']))} ｜ 本报告为中文人工审阅版，配套机读清单已在同目录保存。</div>
    <div class="grid">
      <div class="kpi">成片时长<b>{e(_format_sec(ov['duration_s']))}</b></div>
      <div class="kpi">画幅与格式<b>{e(str(ov['aspect_ratio']))} · {e(str(ov['resolution']))} · {e(str(ov['export_format']))}</b></div>
      <div class="kpi">流程耗时<b>{e(str(ov['total_elapsed_s']))} 秒</b></div>
      <div class="kpi">积分变动<b>{e(credits_str)}</b></div>
    </div>
  </div>
  <section>
    <h2>一、成片概览</h2>
    <p><strong>主题方向：</strong>{e(str(ov['theme']))}<br /><strong>成片位置：</strong>{e(str(ov['export_path']))}</p>
  </section>
  <section>
    <h2>二、素材选用清单</h2>
    <table>
      <thead><tr><th>序号</th><th>素材名与角色</th><th>原片取用起止</th><th>成片时段</th><th>选用理由</th></tr></thead>
      <tbody>{media_rows}</tbody>
    </table>
  </section>
  <section>
    <h2>三、操作执行流水</h2>
    <table>
      <thead><tr><th>序号</th><th>时间</th><th>动作说明</th><th>状态</th><th>耗时</th></tr></thead>
      <tbody>{op_rows}</tbody>
    </table>
  </section>
  <section>
    <h2>四、效果与包装明细</h2>
    <p><strong>转场清单（共 {len(pkg['transitions_zh'])} 处）：</strong></p><ul>{trans_items}</ul>
    <p><strong>特效、调色、显示与变换：</strong></p><ul>{extra_items}</ul>
    <p><strong>字幕明细：</strong>{e(pkg['subtitle_summary_zh'])}</p>
    <p><strong>片头、片尾与包装：</strong></p><ul>{intro_items}</ul>
    <p><strong>背景音乐与音频处理：</strong></p><ul>{audio_items}</ul>
  </section>
  <section>
    <h2>五、异常、避坑与人工建议</h2>
    <p>键鼠自动让路：{e(str(anom['idle_yield_count']))} 次 ｜ 拦截付费项：{len(anom.get('skipped_paid_items') or [])} 项 ｜ 失败操作：{len(failed_ops)} 次</p>
    <p><strong>失败操作记录：</strong>{e(failed_line)}</p>
    <ul>{advice_items}</ul>
  </section>
</div>
</body>
</html>
"""


def generate_dual_report(
    ledger: ReportSessionLedger,
    *,
    output_dir: str | pathlib.Path,
    stem: str = "jianying_edit",
    yield_events: list[dict[str, Any]] | None = None,
    extra_advice: list[str] | None = None,
    overrides: dict[str, Any] | None = None,
    open_human_report: bool = False,
    anonymize_paths: bool = False,
) -> dict[str, Any]:
    """Write human-readable (HTML + Markdown) and machine-readable JSON reports cleanly.

    When open_human_report=True, ONLY the human-readable HTML report is opened via /usr/bin/open.
    """
    out_dir = pathlib.Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", stem).strip("_") or "jianying_edit"

    data = ledger.build_report_data(
        yield_events=yield_events,
        extra_advice=extra_advice,
        overrides=overrides,
        anonymize_paths=anonymize_paths,
    )

    human_md = render_human_markdown(data)
    human_html = render_human_html(data)
    if anonymize_paths:
        human_md = anonymize_value(human_md)
        human_html = anonymize_value(human_html)

    html_path = out_dir / f"{safe_stem}_report.html"
    md_path = out_dir / f"{safe_stem}_report.md"
    json_path = out_dir / f"{safe_stem}_report.json"

    html_path.write_text(human_html, encoding="utf-8")
    md_path.write_text(human_md, encoding="utf-8")
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    opened_files: list[str] = []
    open_error: str | None = None
    if open_human_report:
        opener = pathlib.Path("/usr/bin/open")
        if opener.exists():
            proc = subprocess.run([str(opener), str(html_path)], check=False, capture_output=True, text=True)
            if proc.returncode == 0:
                opened_files.append(str(html_path))
            else:
                open_error = (proc.stderr or proc.stdout or f"/usr/bin/open exited with {proc.returncode}").strip()
        else:
            open_error = "/usr/bin/open not found"

    return {
        "ok": True,
        "human_html_path": str(html_path),
        "human_markdown_path": str(md_path),
        "machine_json_path": str(json_path),
        "opened_human_report": bool(opened_files),
        "opened_files": opened_files,
        "open_error": open_error,
        "opened_machine_json": False,
        "anonymized": anonymize_paths,
        "section_count": 5,
        "operation_count": len(data["operations"]),
        "media_count": len(data["media_selections"]),
    }

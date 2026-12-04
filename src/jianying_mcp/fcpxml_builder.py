# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Deterministic FCPXML 1.11 timeline builder for Jianying Pro."""

from __future__ import annotations

import fractions
import json
import pathlib
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from .config import RuntimeConfig, get_config
from .protocol import ProtocolError, validate_json_schema

FCPXML_BUILD_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["output_path"],
    "properties": {
        "output_path": {"type": "string", "minLength": 1, "description": "Destination .fcpxml file path."},
        "source_path": {"type": "string", "description": "Default source media path if omitted on individual clips."},
        "project_name": {"type": "string", "default": "jianying_project"},
        "event_name": {"type": "string", "default": "Jianying MCP Event"},
        "fps": {"type": "integer", "minimum": 1},
        "width": {"type": "integer", "minimum": 1},
        "height": {"type": "integer", "minimum": 1},
        "clips": {
            "type": "array",
            "description": "Ordered timeline clip slices.",
            "items": {
                "type": "object",
                "properties": {
                    "source_path": {"type": "string"},
                    "media_path": {"type": "string"},
                    "start_s": {"type": "number", "minimum": 0},
                    "source_start_s": {"type": "number", "minimum": 0},
                    "duration_s": {"type": "number", "exclusiveMinimum": 0},
                    "end_s": {"type": "number", "exclusiveMinimum": 0},
                    "offset_s": {"type": "number", "minimum": 0},
                    "name": {"type": "string"},
                    "source_duration_s": {"type": "number", "exclusiveMinimum": 0},
                    "has_audio": {"type": "boolean"},
                    "audio_channels": {"type": "integer", "minimum": 0},
                    "audio_rate": {"type": "integer", "exclusiveMinimum": 0},
                },
                "additionalProperties": False,
            },
        },
        "media_overrides": {
            "type": "object",
            "description": "Optional pre-probed media metadata map.",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "width": {"type": "integer", "minimum": 1},
                    "height": {"type": "integer", "minimum": 1},
                    "fps": {"type": "integer", "minimum": 1},
                    "duration_s": {"type": "number", "exclusiveMinimum": 0},
                    "has_video": {"type": "boolean"},
                    "has_audio": {"type": "boolean"},
                    "audio_channels": {"type": "integer", "minimum": 0},
                    "audio_rate": {"type": "integer", "exclusiveMinimum": 0},
                },
                "additionalProperties": False,
            },
        },
    },
    "additionalProperties": False,
}


def probe_media(video_path: pathlib.Path, ffprobe_bin: str | None = None) -> dict[str, Any]:
    """Probe width, height, fps, duration, and audio specs of a local media file via ffprobe."""
    ffprobe = ffprobe_bin or get_config().ffprobe
    if not ffprobe:
        raise FileNotFoundError("ffprobe binary not found; install ffmpeg/ffprobe or set JIANYING_MCP_FFPROBE")
    resolved = video_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Media file not found: {resolved}")

    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(resolved),
    ]
    data = json.loads(subprocess.check_output(cmd, text=True))
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v_stream and not a_stream:
        raise ValueError(f"No video or audio stream found in {resolved}")

    if v_stream:
        fps_frac = fractions.Fraction(v_stream.get("r_frame_rate", "30/1")).limit_denominator(120)
        fps = max(1, round(float(fps_frac)))
        width = int(v_stream["width"])
        height = int(v_stream["height"])
        dur = float(v_stream.get("duration") or data.get("format", {}).get("duration") or 0.0)
    else:
        fps = 30
        width = 1920
        height = 1080
        dur = float(a_stream.get("duration") or data.get("format", {}).get("duration") or 0.0)

    return {
        "path": str(resolved),
        "width": width,
        "height": height,
        "fps": fps,
        "duration_s": dur,
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
        "audio_channels": int(a_stream.get("channels", 2)) if a_stream else 0,
        "audio_rate": int(a_stream.get("sample_rate", 48000)) if a_stream else 48000,
    }


def sec_to_rational(seconds: float, fps: int) -> str:
    """Convert seconds to exact FCPXML frame-aligned rational time string."""
    frames = round(float(seconds) * fps)
    return "0s" if frames == 0 else f"{frames}/{fps}s"


def build_fcpxml(
    output_path: str | pathlib.Path,
    clips: list[dict[str, Any]] | None = None,
    source_path: str | pathlib.Path | None = None,
    project_name: str = "jianying_project",
    event_name: str = "Jianying MCP Event",
    fps: int | None = None,
    width: int | None = None,
    height: int | None = None,
    media_overrides: dict[str, dict[str, Any]] | None = None,
    cfg: RuntimeConfig | None = None,
) -> dict[str, Any]:
    """Generate a verified FCPXML 1.11 file from one or more source-timerange clip slices.

    Each clip dict supports:
      - source_path (or media_path; falls back to top-level source_path)
      - start_s / source_start_s (default 0.0)
      - duration_s (or end_s - start_s; defaults to remaining source duration)
      - offset_s (optional timeline placement; auto-concatenated when omitted)
      - name (optional clip label)
    """
    c = cfg or get_config()
    validation_payload: dict[str, Any] = {
        "output_path": str(output_path),
        "project_name": project_name,
        "event_name": event_name,
    }
    if source_path is not None:
        validation_payload["source_path"] = str(source_path)
    if clips is not None:
        validation_payload["clips"] = clips
    if fps is not None:
        validation_payload["fps"] = fps
    if width is not None:
        validation_payload["width"] = width
    if height is not None:
        validation_payload["height"] = height
    if media_overrides is not None:
        validation_payload["media_overrides"] = media_overrides
    try:
        validate_json_schema(validation_payload, FCPXML_BUILD_INPUT_SCHEMA, path="$")
    except ProtocolError as exc:
        raise ValueError(exc.message) from exc

    overrides = media_overrides or {}

    clip_specs = list(clips or [])
    if not clip_specs:
        if not source_path:
            raise ValueError("Provide either 'clips' or 'source_path'")
        clip_specs = [{"source_path": str(source_path), "start_s": 0.0}]

    probed_cache: dict[str, dict[str, Any]] = {}

    def _get_media_info(raw_src: str | pathlib.Path, clip_item: dict[str, Any]) -> dict[str, Any]:
        p = pathlib.Path(raw_src).expanduser()
        key = str(p)
        res_key = str(p.resolve()) if p.exists() else key
        if res_key in probed_cache:
            return probed_cache[res_key]
        if key in overrides:
            info = dict(overrides[key])
        elif res_key in overrides:
            info = dict(overrides[res_key])
        elif clip_item.get("source_duration_s") is not None and width and height:
            has_audio_val = clip_item.get("has_audio", True)
            if not isinstance(has_audio_val, bool):
                raise ValueError(f"Clip has_audio must be a boolean (got {has_audio_val!r})")
            info = {
                "path": res_key,
                "width": int(width),
                "height": int(height),
                "fps": int(fps or 30),
                "duration_s": float(clip_item["source_duration_s"]),
                "has_video": True,
                "has_audio": has_audio_val,
                "audio_channels": int(clip_item.get("audio_channels", 2)),
                "audio_rate": int(clip_item.get("audio_rate", 48000)),
            }
        else:
            info = probe_media(p, ffprobe_bin=c.ffprobe)
        probed_cache[res_key] = info
        return info

    resolved_clips: list[dict[str, Any]] = []
    asset_order: list[str] = []
    asset_infos: dict[str, dict[str, Any]] = {}

    for idx, item in enumerate(clip_specs):
        raw_src = item.get("source_path") or item.get("media_path") or source_path
        if not raw_src:
            raise ValueError(f"Clip at index {idx} is missing source_path")
        info = _get_media_info(raw_src, item)
        src_key = info["path"]
        if src_key not in asset_infos:
            asset_infos[src_key] = info
            asset_order.append(src_key)
        resolved_clips.append({"spec": item, "info": info, "src_key": src_key, "index": idx})

    primary_info = asset_infos[asset_order[0]]
    tl_fps = int(fps or primary_info.get("fps") or 30)
    tl_width = int(width or primary_info.get("width") or 1920)
    tl_height = int(height or primary_info.get("height") or 1080)

    fcpxml = ET.Element("fcpxml", {"version": "1.11"})
    resources = ET.SubElement(fcpxml, "resources")
    ET.SubElement(
        resources,
        "format",
        {
            "id": "r1",
            "frameDuration": f"1/{tl_fps}s",
            "width": str(tl_width),
            "height": str(tl_height),
        },
    )

    asset_id_map: dict[str, str] = {}
    for asset_idx, src_key in enumerate(asset_order, start=2):
        aid = f"r{asset_idx}"
        asset_id_map[src_key] = aid
        info = asset_infos[src_key]
        a_fps = int(info.get("fps") or tl_fps)
        src_frames = max(1, round(float(info["duration_s"]) * a_fps))
        src_path_obj = pathlib.Path(src_key)
        attrs: dict[str, str] = {
            "id": aid,
            "name": src_path_obj.name,
            "format": "r1",
            "start": "0s",
            "duration": f"{src_frames}/{a_fps}s",
            "hasVideo": "1" if info.get("has_video", True) else "0",
        }
        if info.get("has_audio", True):
            attrs.update(
                {
                    "hasAudio": "1",
                    "audioSources": "1",
                    "audioChannels": str(info.get("audio_channels", 2)),
                    "audioRate": str(info.get("audio_rate", 48000)),
                }
            )
        asset_el = ET.SubElement(resources, "asset", attrs)
        file_uri = "file://" + urllib.parse.quote(str(src_path_obj))
        ET.SubElement(asset_el, "media-rep", {"kind": "original-media", "src": file_uri})

    lib = ET.SubElement(fcpxml, "library")
    evt = ET.SubElement(lib, "event", {"name": event_name})
    proj = ET.SubElement(evt, "project", {"name": project_name})
    seq = ET.SubElement(
        proj,
        "sequence",
        {
            "format": "r1",
            "duration": "0s",
            "tcStart": "0s",
            "tcFormat": "NDF",
            "audioLayout": "stereo",
            "audioRate": "48k",
        },
    )
    spine = ET.SubElement(seq, "spine")

    cursor_frames = 0
    max_end_frames = 0
    built_clips: list[dict[str, Any]] = []

    for entry in resolved_clips:
        spec = entry["spec"]
        info = entry["info"]
        idx = entry["index"]
        aid = asset_id_map[entry["src_key"]]

        start_s = float(spec.get("start_s", spec.get("source_start_s", 0.0)))
        if start_s < 0:
            raise ValueError(f"Clip {idx} start_s must be >= 0 (got {start_s})")

        if spec.get("duration_s") is not None:
            dur_s = float(spec["duration_s"])
        elif spec.get("end_s") is not None:
            dur_s = float(spec["end_s"]) - start_s
        else:
            dur_s = float(info["duration_s"]) - start_s

        if dur_s <= 0:
            raise ValueError(f"Clip {idx} duration_s must be > 0 (got {dur_s})")

        start_frames = round(start_s * tl_fps)
        dur_frames = max(1, round(dur_s * tl_fps))
        src_total_frames = max(1, round(float(info["duration_s"]) * tl_fps))
        if start_frames + dur_frames > src_total_frames + 1:
            raise ValueError(
                f"Clip {idx} slice [{start_s:.3f}s + {dur_s:.3f}s] exceeds source duration {info['duration_s']:.3f}s"
            )

        if spec.get("offset_s") is not None:
            offset_val = float(spec["offset_s"])
            if offset_val < 0:
                raise ValueError(f"Clip {idx} offset_s must be >= 0 (got {offset_val})")
            offset_frames = round(offset_val * tl_fps)
        else:
            offset_frames = cursor_frames

        clip_name = str(spec.get("name") or f"Clip-{idx + 1:02d}")
        ET.SubElement(
            spine,
            "asset-clip",
            {
                "name": clip_name,
                "ref": aid,
                "offset": sec_to_rational(offset_frames / tl_fps, tl_fps),
                "start": sec_to_rational(start_frames / tl_fps, tl_fps),
                "duration": f"{dur_frames}/{tl_fps}s",
            },
        )
        end_frames = offset_frames + dur_frames
        cursor_frames = max(cursor_frames, end_frames)
        max_end_frames = max(max_end_frames, end_frames)

        built_clips.append(
            {
                "name": clip_name,
                "asset_id": aid,
                "source_path": entry["src_key"],
                "offset_s": round(offset_frames / tl_fps, 4),
                "start_s": round(start_frames / tl_fps, 4),
                "duration_s": round(dur_frames / tl_fps, 4),
            }
        )

    seq.set("duration", f"{max_end_frames}/{tl_fps}s")

    out_p = pathlib.Path(output_path).expanduser()
    if out_p.is_dir() or str(output_path).endswith(("/", "\\")):
        out_p = out_p / f"{project_name}.fcpxml"
    out_p.parent.mkdir(parents=True, exist_ok=True)

    ET.indent(fcpxml, space="  ")
    xml_bytes = ET.tostring(fcpxml, encoding="utf-8")
    out_p.write_bytes(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + xml_bytes + b"\n")

    return {
        "ok": True,
        "fcpxml_path": str(out_p.resolve()),
        "project_name": project_name,
        "event_name": event_name,
        "fps": tl_fps,
        "width": tl_width,
        "height": tl_height,
        "total_frames": max_end_frames,
        "total_duration_s": round(max_end_frames / tl_fps, 4),
        "clip_count": len(built_clips),
        "assets": [{"id": asset_id_map[k], "path": k} for k in asset_order],
        "clips": built_clips,
    }

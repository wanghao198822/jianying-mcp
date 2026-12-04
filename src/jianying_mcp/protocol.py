# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Standard library MCP JSON-RPC 2.0 over stdio transport (2024-11-05 & 2025-06-18)."""

from __future__ import annotations

import json
import math
import sys
import traceback
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable

from . import __version__

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
_EOF = object()


class ProtocolError(Exception):
    """JSON-RPC protocol error with numeric code."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class ToolDef:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]


@dataclass
class ResourceDef:
    uri: str
    name: str
    description: str
    mime_type: str
    reader: Callable[[], str]


def _matches_json_type(value: Any, json_type: str) -> bool:
    if json_type == "object":
        return isinstance(value, dict)
    if json_type == "array":
        return isinstance(value, list)
    if json_type == "string":
        return isinstance(value, str)
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if json_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if json_type == "null":
        return value is None
    return True


def _enum_equal(value: Any, option: Any) -> bool:
    if isinstance(value, bool) != isinstance(option, bool):
        return False
    return value == option


def validate_json_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Strictly validate a JSON value against the server tool JSON Schema subset."""
    if not isinstance(schema, dict):
        return

    if "type" in schema:
        expected = schema["type"]
        allowed = [expected] if isinstance(expected, str) else list(expected)
        if not any(_matches_json_type(instance, t) for t in allowed):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': expected type {expected}, got {type(instance).__name__}",
            )

    if "enum" in schema:
        opts = schema["enum"]
        if not any(_enum_equal(instance, opt) for opt in opts):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': value {instance!r} not in allowed enum {opts!r}",
            )

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        num = float(instance)
        if "minimum" in schema and num < float(schema["minimum"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': {instance} < minimum {schema['minimum']}",
            )
        if "exclusiveMinimum" in schema and num <= float(schema["exclusiveMinimum"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': {instance} <= exclusiveMinimum {schema['exclusiveMinimum']}",
            )
        if "maximum" in schema and num > float(schema["maximum"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': {instance} > maximum {schema['maximum']}",
            )
        if "exclusiveMaximum" in schema and num >= float(schema["exclusiveMaximum"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': {instance} >= exclusiveMaximum {schema['exclusiveMaximum']}",
            )

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < int(schema["minLength"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': length < minLength {schema['minLength']}",
            )
        if "maxLength" in schema and len(instance) > int(schema["maxLength"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': length > maxLength {schema['maxLength']}",
            )

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < int(schema["minItems"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': len < minItems {schema['minItems']}",
            )
        if "maxItems" in schema and len(instance) > int(schema["maxItems"]):
            raise ProtocolError(
                -32602,
                f"Invalid tool parameter at '{path}': len > maxItems {schema['maxItems']}",
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                validate_json_schema(item, item_schema, path=f"{path}[{idx}]")

    if isinstance(instance, dict):
        props = schema.get("properties") or {}
        for req_key in schema.get("required") or []:
            if req_key not in instance:
                raise ProtocolError(
                    -32602,
                    f"Missing required tool parameter '{path}.{req_key}'",
                )
        addl = schema.get("additionalProperties", True)
        for k, v in instance.items():
            if not isinstance(k, str):
                raise ProtocolError(-32602, f"Object keys under '{path}' must be strings")
            if k in props:
                validate_json_schema(v, props[k], path=f"{path}.{k}")
            elif addl is False:
                raise ProtocolError(
                    -32602,
                    f"Unexpected tool parameter '{path}.{k}'",
                )
            elif isinstance(addl, dict):
                validate_json_schema(v, addl, path=f"{path}.{k}")


def _read_message(stream: BinaryIO) -> tuple[Any, str]:
    """Read one JSON-RPC message (supports newline-delimited JSON and Content-Length framing)."""
    while True:
        line_bytes = stream.readline()
        if not line_bytes:
            return _EOF, "ndjson"
        stripped = line_bytes.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if lower.startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError as exc:
                raise ProtocolError(-32700, f"Invalid Content-Length header: {exc}") from exc
            if content_length < 0:
                raise ProtocolError(-32700, "Invalid negative Content-Length header")
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(content_length)
            if len(body) < content_length:
                return _EOF, "content-length"
            try:
                return json.loads(body.decode("utf-8")), "content-length"
            except Exception as exc:
                raise ProtocolError(-32700, f"Invalid JSON payload: {exc}") from exc
        try:
            return json.loads(stripped.decode("utf-8")), "ndjson"
        except Exception as exc:
            raise ProtocolError(-32700, f"Invalid JSON line: {exc}") from exc


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    """Serialize one JSON-RPC message using matching stdio framing."""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


class McpStdioServer:
    """Zero-dependency MCP stdio JSON-RPC 2.0 server."""

    def __init__(self, server_name: str = "jianying-mcp", version: str = __version__) -> None:
        self.server_name = server_name
        self.version = version
        self.tools: dict[str, ToolDef] = {}
        self.resources: dict[str, ResourceDef] = {}
        self.negotiated_version = DEFAULT_PROTOCOL_VERSION

    def add_tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any],
    ) -> None:
        self.tools[name] = ToolDef(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=handler,
        )

    def add_resource(
        self,
        uri: str,
        name: str,
        description: str,
        mime_type: str,
        reader: Callable[[], str],
    ) -> None:
        self.resources[uri] = ResourceDef(
            uri=uri,
            name=name,
            description=description,
            mime_type=mime_type,
            reader=reader,
        )

    def handle_request(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            raise ProtocolError(-32600, "Invalid JSON-RPC 2.0 request")

        req_id = req.get("id")
        method = req.get("method")
        raw_params = req.get("params")
        is_notification = "id" not in req

        if not isinstance(method, str):
            if is_notification:
                return None
            return self._err_resp(req_id, -32600, "Missing method")

        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            if is_notification:
                return None
            return self._err_resp(req_id, -32602, "JSON-RPC params must be an object")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                req_ver = params.get("protocolVersion")
                if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOL_VERSIONS:
                    self.negotiated_version = req_ver
                else:
                    self.negotiated_version = "2024-11-05" if req_ver == "2024-11-05" else DEFAULT_PROTOCOL_VERSION
                result: Any = {
                    "protocolVersion": self.negotiated_version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": self.server_name,
                        "version": self.version,
                    },
                    "instructions": (
                        "Experimental Beta (v0.3.0b1) — Unofficial zero-image-capture Jianying Pro MCP server "
                        "(macOS Apple Silicon, MPL-2.0). Call jianying_health_check or jianying_search_catalog offline; "
                        "GUI actions enforce allow_paid safety and yield automatically on human keyboard/mouse input."
                    ),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "inputSchema": t.input_schema,
                        }
                        for t in self.tools.values()
                    ]
                }
            elif method == "tools/call":
                name = params.get("name")
                raw_args = params.get("arguments")
                if not isinstance(name, str) or name not in self.tools:
                    raise ProtocolError(-32602, f"Unknown tool: {name}")
                if raw_args is None:
                    arguments: dict[str, Any] = {}
                elif isinstance(raw_args, dict):
                    arguments = raw_args
                else:
                    raise ProtocolError(-32602, "Tool arguments must be an object")
                tool = self.tools[name]
                validate_json_schema(arguments, tool.input_schema, path="$")
                try:
                    out = tool.handler(arguments)
                    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, indent=2)
                    is_err = bool(isinstance(out, dict) and out.get("ok") is False)
                    result = {
                        "content": [{"type": "text", "text": text}],
                        "isError": is_err,
                    }
                except Exception as exc:
                    err_payload = {
                        "ok": False,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(err_payload, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": True,
                    }
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": r.uri,
                            "name": r.name,
                            "description": r.description,
                            "mimeType": r.mime_type,
                        }
                        for r in self.resources.values()
                    ]
                }
            elif method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or uri not in self.resources:
                    raise ProtocolError(-32602, f"Unknown resource URI: {uri}")
                res = self.resources[uri]
                result = {
                    "contents": [
                        {
                            "uri": res.uri,
                            "mimeType": res.mime_type,
                            "text": res.reader(),
                        }
                    ]
                }
            else:
                raise ProtocolError(-32601, f"Method not found: {method}")
        except ProtocolError as exc:
            if is_notification:
                return None
            return self._err_resp(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            if is_notification:
                return None
            return self._err_resp(req_id, -32603, f"Internal error: {exc}")

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err_resp(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def serve(self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
        in_stream = stdin or sys.stdin.buffer
        out_stream = stdout or sys.stdout.buffer
        while True:
            framing = "ndjson"
            try:
                req, framing = _read_message(in_stream)
                if req is _EOF:
                    return 0
                resp = self.handle_request(req)
                if resp is not None:
                    _write_message(out_stream, resp, framing)
            except ProtocolError as exc:
                _write_message(out_stream, self._err_resp(None, exc.code, exc.message, exc.data), framing)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                _write_message(out_stream, self._err_resp(None, -32603, str(exc)), framing)

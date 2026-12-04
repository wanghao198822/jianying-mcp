# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CLI entrypoint for jianying-mcp stdio server and offline health check."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .config import health_check
from .server import create_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jianying-mcp",
        description="Zero-image-capture, encryption-proof MCP server for Jianying Pro (macOS).",
    )
    parser.add_argument("--version", action="version", version=f"jianying-mcp {__version__}")
    parser.add_argument(
        "--health",
        action="store_true",
        help="Run safe offline runtime diagnostics and print JSON without starting stdio loop.",
    )
    args = parser.parse_args(argv)

    if args.health:
        print(json.dumps(health_check(), ensure_ascii=False, indent=2))
        return 0

    srv = create_server()
    return srv.serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

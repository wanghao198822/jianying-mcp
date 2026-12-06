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
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--health",
        action="store_true",
        help="Run safe offline runtime diagnostics and print JSON without starting stdio loop.",
    )
    actions.add_argument("--install-native", action="store_true", help="Install verified native release binaries.")
    parser.add_argument("--release-tag", default="latest")
    parser.add_argument("--repo")
    parser.add_argument("--bin-dir")
    parser.add_argument("--archive")
    parser.add_argument("--sha256")
    parser.add_argument("--force", action="store_true")
    actions.add_argument("--setup-client", choices=["claude", "cursor", "antigravity", "codex"])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--config-path")
    parser.add_argument("--command")
    args = parser.parse_args(argv)

    if args.install_native or args.setup_client:
        from .installer import install_native_binaries, setup_client_config

        try:
            if args.install_native:
                result = install_native_binaries(
                    repo=args.repo, release_tag=args.release_tag, bin_dir=args.bin_dir,
                    archive_path=args.archive, sha256=args.sha256, force=args.force,
                )
            else:
                result = setup_client_config(args.setup_client, apply=args.apply,
                                             config_path=args.config_path, command=args.command)
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.health:
        print(json.dumps(health_check(), ensure_ascii=False, indent=2))
        return 0

    srv = create_server()
    return srv.serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())

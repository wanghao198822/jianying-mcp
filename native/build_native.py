#!/usr/bin/env python3
"""Prepare and build the guarded Apple Silicon agent-desktop backend from upstream b0b7277."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

NATIVE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = NATIVE_DIR.parent
UPSTREAM_URL = "https://github.com/vercel-labs/agent-desktop.git"
REVISION = "b0b7277bea09b770ef9d1fb45aad667bc432cd57"
PATCH_NAMES = (
    "lease-hook",
    "stdio-bridge",
    "guarded-cli",
    "guarded-observe",
    "guarded-press",
    "guarded-page-scroll",
    "guarded-discovery",
    "guarded-profile",
)
PATCHES = tuple(NATIVE_DIR / f"agent-desktop-v1.3.1-{name}.patch" for name in PATCH_NAMES)


def _run(cmd: list[str], *, cwd: pathlib.Path | None = None, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"{pathlib.Path(cmd[0]).name} {' '.join(cmd[1:3])} failed (rc={proc.returncode}):\n"
            f"{proc.stdout}{proc.stderr}".strip()
        )
    return proc.stdout.strip()


def prepare_checkout(source: str, destination: pathlib.Path) -> dict[str, object]:
    missing = [str(p.name) for p in PATCHES if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing native patches in {NATIVE_DIR}: {missing}")

    if pathlib.Path(source).exists():
        _run(["git", "cat-file", "-e", f"{REVISION}^{{commit}}"], cwd=pathlib.Path(source))
        _run(["git", "clone", "--quiet", "--no-local", "--no-checkout", "--", str(source), str(destination)])
    else:
        _run(["git", "clone", "--quiet", "--no-checkout", "--", source, str(destination)])

    _run(["git", "checkout", "--quiet", "--detach", REVISION], cwd=destination)
    if _run(["git", "rev-parse", "HEAD"], cwd=destination) != REVISION:
        raise RuntimeError(f"Checked out commit does not match pinned revision {REVISION}")

    for patch in PATCHES:
        _run(["git", "apply", "--check", "--index", str(patch)], cwd=destination)
        _run(["git", "apply", "--index", str(patch)], cwd=destination)

    _run(["git", "diff", "--cached", "--check"], cwd=destination)
    stat = _run(["git", "diff", "--cached", "--shortstat"], cwd=destination)
    return {
        "upstream_revision": REVISION,
        "applied_patches": [p.name for p in PATCHES],
        "patch_summary": stat,
    }


def build_binaries(destination: pathlib.Path, out_dir: pathlib.Path, cargo: str) -> dict[str, object]:
    target = destination / "target"
    cargo_home = destination / "cargo-home"
    cargo_home.mkdir(parents=True, exist_ok=True)
    remap_flags = (
        f"--remap-path-prefix={destination.resolve()}=/src/agent-desktop "
        f"--remap-path-prefix={cargo_home.resolve()}=/cargo "
        f"--remap-path-prefix={pathlib.Path.home().resolve()}=/home"
    )
    existing_rustflags = os.environ.get("RUSTFLAGS", "").strip()
    rustflags = f"{existing_rustflags} {remap_flags}".strip()
    env = {
        **os.environ,
        "CARGO_HOME": str(cargo_home),
        "CARGO_TARGET_DIR": str(target),
        "CARGO_INCREMENTAL": "0",
        "RUSTFLAGS": rustflags,
    }

    for package, binary in (
        ("agent-desktop", "agent-desktop"),
        ("agent-desktop-macos", "agent-desktop-macos-helper"),
    ):
        _run(
            [cargo, "build", "--locked", "--release", "-p", package, "--bin", binary],
            cwd=destination,
            env=env,
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    installed: dict[str, str] = {}
    for binary in ("agent-desktop", "agent-desktop-macos-helper"):
        built = target / "release" / binary
        if not built.is_file():
            raise FileNotFoundError(f"Expected compiled binary missing: {built}")
        dst = out_dir / binary
        shutil.copy2(built, dst)
        dst.chmod(0o755)
        installed[binary] = str(dst)

    return {"native_compiled": True, "installed": installed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        default=UPSTREAM_URL,
        help=f"Local git clone or remote URL of agent-desktop (default: {UPSTREAM_URL})",
    )
    parser.add_argument(
        "--work-dir",
        type=pathlib.Path,
        default=None,
        help="Optional fresh directory for patched source checkout (defaults to a temporary directory).",
    )
    parser.add_argument(
        "--out-dir",
        type=pathlib.Path,
        default=REPO_ROOT / "bin" / "macos-arm64",
        help="Output directory for compiled binaries (default: bin/macos-arm64).",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Clone and apply the 8 guarded AX patches without running Cargo.",
    )
    args = parser.parse_args(argv)

    cargo = None if args.prepare_only else shutil.which("cargo")
    if not args.prepare_only and (sys.platform != "darwin" or not cargo):
        raise SystemExit("Native build requires macOS and an installed Rust/Cargo toolchain (or pass --prepare-only).")

    if args.work_dir is not None:
        dest = args.work_dir.expanduser().resolve()
        if dest.exists():
            raise SystemExit(f"--work-dir already exists: {dest}")
        info = prepare_checkout(args.source, dest)
        build_info = build_binaries(dest, args.out_dir.expanduser().resolve(), cargo) if cargo else {"native_compiled": False}
        print(json.dumps({**info, **build_info, "checkout": str(dest)}, ensure_ascii=False, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="agent-desktop-build-") as tmp:
        dest = pathlib.Path(tmp) / "src"
        info = prepare_checkout(args.source, dest)
        build_info = build_binaries(dest, args.out_dir.expanduser().resolve(), cargo) if cargo else {"native_compiled": False}
        print(json.dumps({**info, **build_info}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Contributing & Open-Source Classification / 开源等级说明与贡献指南

## 1. Release Maturity Tier / 当前项目成熟度等级：实验室测试版 (`Experimental Beta`)

- **Current Version**: `v0.3.0b1` (`Development Status :: 4 - Beta`)
- **Meaning for Users & Adopters / 分级定位说明**：
  1. **Experimental / Lab Preview (`v0.3.0b1`)**：Core MCP stdio protocol, `FCPXML 1.11` assembly, single/dual-pane macOS Accessibility control, semantic free-card catalog, and dual execution reporting work end-to-end on tested macOS setups, while selector compatibility may require updates as desktop editor versions evolve.
  2. **Documented Scope & Honest Limitations / 明确已测与未覆盖边界**：
     - Supported platform: Apple Silicon macOS (`arm64`) only;
     - Subtitle styling currently applies track-wide (`apply_all=True`); passing `apply_all=False` explicitly raises `NotImplementedError`;
     - Explicit boolean toggles (`set_speed(tone_change=...)` and `set_visual_properties(mirror=...)`) verify Accessibility toggle state and fail closed with `NotImplementedError` if Jianying's AX node does not expose readable checked state;
     - Native Rust backend (`agent-desktop`) is shipped solely as reproducible Apache-2.0 source patches (`native/*.patch`) alongside `native/LICENSE-APACHE-2.0` and must be compiled locally (`python3 native/build_native.py`) or supplied via `JIANYING_MCP_AGENT_DESKTOP` / `PATH`.

## 2. Open-Source License Tier & Copyleft Obligations / 开源许可类别与核心义务

This repository adopts a **dual-boundary structure** combining commercial flexibility with file-level weak copyleft (**MPL-2.0**) and upstream permissive compatibility (**Apache-2.0**):

| Directory / Layer | License | Core Rights & Obligations |
|---|---|---|
| `src/jianying_mcp/` (including `src/jianying_mcp/data/`), `tests/`, `docs/`, `README*.md`, `DISCLAIMER.md`, `CONTRIBUTING.md` | **MPL-2.0** (File-Level Weak Copyleft) | **Commercial & internal private use allowed**. Purely internal/private use and modifications not distributed externally do not require source release. **When distributing Covered Software externally — whether modified or unmodified, in Source Code Form (§3.1) or Executable Form (§3.2) — Covered Software files MUST remain available under MPL-2.0**; existing copyright, `LICENSE`, `NOTICE`, and Exhibit A headers **MUST be preserved**. Separate new files in a Larger Work may remain under compatible licenses (§3.3). |
| `native/agent-desktop-v1.3.1-*.patch`, `native/build_native.py`, `native/LICENSE-APACHE-2.0` | **Apache-2.0** (Upstream Permissive) | Extends upstream `vercel-labs/agent-desktop` (`v1.3.1`, `b0b7277`) under its original Apache-2.0 license with full `native/LICENSE-APACHE-2.0` copy and `NOTICE` attribution preserved. |

## 3. Privacy, Security & Code Hygiene Requirements for Contributors / 贡献前隐私与卫生红线

Every Pull Request or fork distribution **must** obey strict clean-room hygiene:

1. **Zero Personal or Private Data**: Never commit home paths (`/Users/...`), usernames, device/host names, private draft names, account balances, client footage, or non-public media references, nor leave `__pycache__`/`.pyc` bytecode caches inside the tree or distribution archives.
2. **Zero Proprietary Assets or Binaries**: Never commit compiled Mach-O binaries inside `bin/` (`.gitignore` excludes `bin/`) or proprietary editor bundles/templates/music.
3. **Zero Unsanctioned Screen Capture in Server Code**: Keep `src/jianying_mcp/` free of silent screen-capture APIs; all GUI inspection relies exclusively on macOS Accessibility (`AXUIElement`).
4. **Required Pre-Commit Verification**:
   ```bash
   PYTHONPATH=src python3 -B -W error tests/test_protocol_and_hygiene.py -v
   ```
   All tests—including protocol compliance, dual-report checks, license header verification, and desensitization scans—must pass with **0 failures**.

![jianying-mcp](assets/cover-hero.png)

# jianying-mcp

**Unofficial** zero-vision MCP server driving Jianying Pro 11.8+ on Apple Silicon macOS via pure structured code automation — no Computer Use, no screen-image recognition.

**English** · [简体中文](README.zh-CN.md) · [Example Report](docs/example_report.zh-CN.md) · [Disclaimer](DISCLAIMER.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · `v0.3.0b1 (Experimental Beta)` · `MPL-2.0 / Apache-2.0`

> **Experimental Beta for Apple Silicon macOS.** Independent third-party project; not affiliated with ByteDance / Jianying Pro / CapCut.
> Zero draft decryption, zero VIP/paywall bypass (`allow_paid=False`), zero screen capture.
> Users assume compliance responsibility under applicable laws and software terms; see [DISCLAIMER.md](DISCLAIMER.md).

## Demo

[![Live Demo Animated Preview (Click for full 94.6s video with audio)](assets/demo-preview.webp)](assets/demo.mp4)

[▶ Watch Full 94.6s 1080p Live Demo (All 9 Steps with Audio)](assets/demo.mp4)

The auto-playing preview above excerpts key real-time (`1×`) interactions; click the preview or link above for the full **94.6s · 1920×1080 · 30fps · ~13.2 MB** video with audio (a sanitized 3D split-stage demo using synthetic media). Left-side MCP JSON-RPC calls trigger a dispatch beam that immediately drives the full, uncropped Jianying Pro window on the right, with the bottom timeline continuously visible. Steps 1–8 include ~1.8× zoom callouts; Step 9 shows the full export dialog, completion state, and verification receipts.
The full live **9-step execution run completed in 288.4s**. Its execution report records **0 credits spent**; no independent before/after account-balance comparison was recorded. The edited demo duration and live execution time are separate measurements. Screen recording is demonstration only, not vision input.

## Key Features

- **Zero-Vision Accessibility & Dynamic Window Anchoring** — structured `AXUIElement` control with automatic single-pane (`timeline_roots == 1`) and dual-pane (`timeline_roots == 2`) adaptation.
- **Standard `FCPXML 1.11` + `UTF-8 SRT` Lossless Assembly** — frame-accurate source slices (`source_timerange`) without touching encrypted `draft_content.json`.
- **`Custom1` Keymap & 20-Op Plan Compiler** — **123 action IDs = 115 keyboard + 8 non-keyboard/mouse-wheel**; **122 bound, 0 unintended conflicts, 3 context-isolated reuses**. **45 short aliases = 29 legacy + 16 custom**; **20 compiled `op` types**. Non-keyboard actions cannot be executed as keyboard shortcuts.
- **Verified Free Semantic Catalog & Credit/VIP Interlock** — `src/jianying_mcp/data/semantic_catalog.jsonl` contains **40 zero-credit cards = 20 video effects + 20 transitions**, with motion, subtitle-safety, color, and audio evidence. `JIANYING_MCP_ALLOW_PAID=0` blocks paid categories and detected VIP/credit export prompts.
- **Dual Execution Reports (`v0.3.0b1`)** — human-readable **5-section Chinese HTML + Markdown**, plus machine-readable **JSON**. `open_human_report=true` opens only the human HTML.

## Quick Start

### Prerequisites

- **Apple Silicon macOS (`arm64`)** and **Jianying Pro `11.8+`** at `/Applications/VideoFusion-macOS.app` (bundle ID `com.lemon.lvpro`).
- **Python `3.10+`**, standard library only: **zero external runtime `pip` dependencies**.
- **`ffmpeg` and `ffprobe`**, available through Homebrew or the environment overrides below.
- **macOS Accessibility permission** for the terminal / IDE / MCP host. First-time imports may also require folder access.

### Zero-Compile Install (Recommended)

Replace `<owner>/jianying-mcp` with the actual GitHub repository. This installs an isolated Python package and the precompiled ARM64 backend from Releases, without Rust/Cargo:

```bash
curl -fsSL 'https://raw.githubusercontent.com/<owner>/jianying-mcp/main/scripts/install.sh' | bash -s -- --repo '<owner>/jianying-mcp'
```

The installer selects `uv tool install`, then `pipx install`, then `~/.local/share/jianying-mcp/venv` (linked into `~/.local/bin/jianying-mcp`). Ensure the selected tool directory is on `PATH`; use `--venv-dir` for an explicit environment. The script resolves the latest formal Release, falling back to the newest published prerelease when no formal release exists; `--version <tag>` pins the Python wheel and native assets to the same tag. The wheel is fetched through an HTTPS GitHub host/redirect allowlist, checked against `SHA256SUMS.txt`, and installed from a local file with networking disabled. Re-running forces Python package reinstallation; an existing valid venv is reused, and a conflicting directory is rejected without clearing it.

For an existing Python installation, install the native backend separately:

```bash
jianying-mcp --install-native --repo '<owner>/jianying-mcp'
jianying-mcp --health
```

Without `--repo`, repository detection uses `JIANYING_MCP_REPO`, then a local Git `origin`; no repository owner is built in. The default native destination is `~/Library/Application Support/jianying-mcp/bin/macos-arm64/`. Online and offline archives require an explicit SHA-256 or a matching `SHA256SUMS.txt` entry, plus `MANIFEST.json` hashes for both binaries. Decompression limits include extended tar headers. Complete native releases live under `.jianying-mcp-releases/`; one `.jianying-mcp-current` symlink atomically switches the managed pair. The receipt records the release tag, archive digest and binary hashes; only a matching intact installation is skipped, and failed verification preserves working binaries. Missing release assets or network errors provide the source-build fallback below.

Install a prepared wheel and native archive entirely offline (local wheels use no dependency resolution):

```bash
bash scripts/install.sh --from-local /path/to/jianying_mcp.whl --native-archive /path/to/jianying-mcp-native-macos-arm64.tar.gz --native-sha256 <sha256> --venv-dir ~/.local/share/jianying-mcp/venv
```

For a local source directory, use `--from-local /path/to/jianying-mcp`; prepare `setuptools>=77.0` in the selected build Python environment first (the specified venv, or `python3` for tool installs). The script checks that backend and builds a temporary copy with `--no-build-isolation`, without downloads; missing build dependencies cause an actionable error. `--dry-run` only reads local state and prints the verification/install plan.

Release publication requires a pushed `v` tag; manual workflow runs only build artifacts. Supported tags include `v1.0.0`, `v0.3.0b1`, `v1.0.0.dev1` and `v1.0.0-alpha.1`; alpha/beta/rc/dev tags publish as prereleases, and unsupported tag syntax is rejected.

### Configure Your MCP Client

These commands **preview only and never write by default**. Choose a client and add `--apply` to create a timestamped backup and atomically merge the configuration, preserving other servers and sections:

```bash
jianying-mcp --setup-client claude
jianying-mcp --setup-client cursor
jianying-mcp --setup-client antigravity
jianying-mcp --setup-client codex
jianying-mcp --setup-client claude --apply
```

Default paths: Claude `~/Library/Application Support/Claude/claude_desktop_config.json`, Cursor `~/.cursor/mcp.json`, Antigravity `~/.gemini/antigravity/mcp_config.json`, and Codex `~/.codex/config.toml`. The helper uses the installed `jianying-mcp` command without a manual `PYTHONPATH`, with `JIANYING_MCP_IDLE_SEC=10.0` and `JIANYING_MCP_ALLOW_PAID=0`. Override the executable with `--command` or choose another file with `--config-path`.

### Build from Source (Developers and Offline Custom Paths)

The repository contains no compiled binaries. Developers need Rust/Cargo, `git`, and the Python build backend declared in `pyproject.toml` (`setuptools>=77.0`). Native builds use `--remap-path-prefix` and write to `bin/macos-arm64/`:

```bash
cd /path/to/jianying-mcp
python3 -m pip install --no-build-isolation --no-deps -e .
python3 native/build_native.py
jianying-mcp --health
```

Source builds may fetch upstream sources; offline builds require those sources and compiler dependencies to be prepared in advance. An existing guarded binary can be selected through `JIANYING_MCP_AGENT_DESKTOP` / `PATH`, with `agent-desktop-macos-helper` alongside it. Run `jianying-mcp` to start the stdio server.

### Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `JIANYING_MCP_IDLE_SEC` | `10.0` | Continuous keyboard/mouse silence before input; `0` permits unattended testing. |
| `JIANYING_MCP_ALLOW_PAID` | `0` | Blocks paid AI-credit categories and detected VIP/credit export prompts. |
| `JIANYING_MCP_AGENT_DESKTOP` | Auto-detected | Overrides repository `bin/macos-arm64/`, user native directory, and `PATH`; helper must be alongside it. |
| `JIANYING_MCP_BIN_DIR` | Native directory under macOS user Application Support | Override native install and lookup directory; also set this in the MCP host after using custom `--bin-dir`. |
| `JIANYING_MCP_REPO` | Git `origin` when available | Release repository; overridden by `--repo <owner>/jianying-mcp`. |
| `JIANYING_MCP_FFMPEG` / `JIANYING_MCP_FFPROBE` | Auto-detected | Override the media-tool binary paths. |
| `JIANYING_MCP_APP` | `/Applications/VideoFusion-macOS.app` | Override the Jianying Pro app bundle path. |

## Architecture & Safety Guardrails

Jianying Pro's encrypted draft format (`6.x`–`11.8+`) makes direct `draft_content.json` editing unsuitable for this workflow. This server leaves encrypted drafts untouched: it assembles standard timelines, drives native controls, and records verified results.

![3-Layer Encryption-Proof Architecture](assets/architecture-overview.png)

1. **Assembly:** `fcpxml_builder.py` generates `FCPXML 1.11` with source-slice precision; FCPXML and UTF-8 SRT enter through native file dialogs.
2. **Desktop control:** guarded `agent-desktop` and `System Events` use `AXUIElement`, shortcuts, and current window bounds. Single-pane (`timeline_roots == 1`) and dual-pane (`timeline_roots == 2`, right timeline) layouts adapt automatically, without screen capture.
3. **Planning and evidence:** the `Custom1` compiler validates ordered actions; the semantic catalog guides free-card selection; execution traces feed dual reports.

### IdleYieldGuard

The default quiet period is **`10.0s`**. The implementation in `idle_guard.py` and `bridge.py`:

- Polls **CoreGraphics HID idle state and cursor drift (`>4px`)** at **`<=40ms`** during `guarded_sleep`; `wait_for_silence` polls at **`100ms`** until continuous silence permits recovery.
- Classifies guarded interactive/GUI AX calls (`--headed` or `click` / `press` / `set-value` / `mouse-click` / `hover`) and mutating AppleScript (`mutate=True`) as **`pointer` / `keyboard` / `non_input`**. App launches are guarded as **`non_input`**. It checks non-overlapping input channels before/after these calls, with native pointer-contention checks during moves, and preserves the user's clipboard.
- **Does not trigger the cross-channel pre/post guard on read-only AX queries or `mutate=False` AppleScript.** Same-channel physical events arriving strictly mid-syscall cannot interrupt an in-flight synchronous OS syscall.
- Automatically resumes idempotent or pre-commit steps after silence. A non-idempotent step interrupted **after commit** raises **`UserTouchYieldAfterCommit`** instead of replaying side effects.

The credit/VIP interlock defaults to `allow_paid=False`; it is a defensive gate, not a replacement for checking account entitlements and software terms.

### Dual Execution Reports

Selections, tool traces, effects, transitions, color/subtitle changes, yields, and warnings produce a five-section Chinese **HTML + Markdown** report and a companion **JSON** contract for follow-up edits. `open_human_report=true` opens only the human HTML; it does not open the JSON.

![Dual Execution Report Diagram](assets/report-preview-card.png)

See the [example report](docs/example_report.zh-CN.md) for the human report layout; `jianying://report/schema` provides the companion JSON contract.

## MCP Tools & Resources

**38 tools**, grouped by workflow. The four shortcut/compiler tools below include their complete public parameter/default contracts.

### Diagnostics & Project Lifecycle
- `jianying_health_check`: Verify `VideoFusion-macOS.app`, `User Data` directory, `agent-desktop`, `ffmpeg`/`ffprobe`, and catalog/keymap availability (offline, safe).
- `jianying_get_timeline_status`: Inspect current draft window state, `single_pane` vs `dual_pane` mode, playhead timecode (`HH:MM:SS:FF`), track clip counts, and inspector state.
- `jianying_open_draft`: Return to Home Screen and open a named draft into the editor.
- `jianying_return_home`: Return cleanly from the editor to the Jianying Home Screen.

### FCPXML & Media / Subtitle Ingestion
- `jianying_build_fcpxml`: Generate a verified `FCPXML 1.11` timeline XML file from clip slices (`start_s`, `duration_s`, `offset_s`) using `ffprobe` metadata.
- `jianying_import_fcpxml`: Import an `.fcpxml` file via Home `… → 导入PR或FCP工程` and `NSOpenPanel`.
- `jianying_import_media`: Import local video/audio/image media into the project library (and optionally add to timeline).
- `jianying_import_srt`: Import a UTF-8 `.srt` subtitle file (auto-handles both library-card and direct-to-timeline modes).
- `jianying_edit_subtitle`: Select a subtitle clip on `MTLSTextP` and update its text via `automationtextArea`.
- `jianying_style_subtitles`: Style all subtitle clips under `text_text -> 基础` (`apply_all=true`; `apply_all=false` is not implemented yet and raises `NotImplementedError`).

### Shortcut-First Editing & Offline Plan Compiler
- `jianying_shortcut`: Required `command` (a supported keyboard action ID or short alias); optional `keep_selection` (boolean, default `true`), `verify_track_delta` (track-prefix string whose clip count must increase), `pane` (`auto` / `right` / `left`, default `auto`).
- `jianying_cut_clip`: No required fields. Optional `clip_name` (string), `index` (integer ≥0, default `0`), `track_prefix` (string, default `MTLSVideoP`), `timecode` (string), `batch` (boolean, default `false`), `fps` (integer ≥1, default `30`), `pane` (`auto` / `right` / `left`, default `auto`). Selects a clip, optionally seeks while preserving selection, splits it, and verifies a clip-count increase.
- `jianying_compile_plan`: Required `ops` (array of operation objects). A read-only, offline compiler for **20 high-level editing operation types**, with Custom1 key validation and deterministic execution steps; it does not touch the editor.
- `jianying_run_compiled_plan`: Required `ops` (the same operation-array format); optional `pane` (`auto` / `right` / `left`, default `auto`) and `strict_shortcuts` (boolean, default `false`). Validates the whole plan before executing its ordered steps and postcondition checks; live editing requires the native backend and permissions.

The 20 `op` values are `import_media`, `import_srt`, `import_fcpxml`, `build_fcpxml`, `select_clip`, `seek`, `cut`, `batch_cut`, `speed`, `transform`, `color`, `audio`, `animation`, `panel_card`, `style_subtitles`, `export`, `return_home`, `shortcut`, `next_cut`, and `prev_cut`. Each object uses `op` plus the fields for that operation (for example, `{"op": "cut", "timecode": "00:00:01:15", "fps": 30}`).

### Timeline, Inspector & Effects
- `jianying_seek`: Frame-accurate playhead navigation (`HH:MM:SS:FF`) verified against AX timecodes.
- `jianying_select_clip`: Select a clip by track prefix (`MTLSVideoP`, `MTLSAudioP`, `MTLSTextP`, etc.) and index in either single-pane or dual-pane timelines.
- `jianying_timeline_command`: Execute verified timeline shortcuts (`cut`, `batch-cut`, `trim-left`, `trim-right`, `detach-audio`, `freeze`, `compound`, `dissolve-compound`, `copy-attr`, `paste-attr`, `main-magnet`, `auto-snap`, `undo`, `redo`, etc.).
- `jianying_set_transform` / `jianying_read_transform`: Read and set `scale`, `pos_x`, `pos_y`, `rotate`, and optional keyframes (`individual`, `group`, or `shortcut`).
- `jianying_set_visual_properties`: Set project `canvas_ratio` (`16:9`, `9:16`, `1:1`, `4:3`, `3:4`, etc.), clip `opacity` (0–100), `blend_mode` (`正常`, `滤色`, etc.), and horizontal `mirror` (fails closed with `NotImplementedError` if AX toggle state cannot be read).
- `jianying_set_color_adjust`: Adjust Basic Color sliders (`temp`, `tint`, `saturation`, `vibrance`, `brightness`, `contrast`, `highlight`, `shadow`, `light_sense`, `whites`, `blacks`, `sharpen`, `clarity`, `particles`, `vignette`, `fade`) under `video_adjust -> 基础`.
- `jianying_reverse_clip`: Reverse the selected video clip and wait cleanly for the progress dialog to finish.
- `jianying_compound_clip`: Create (`Alt+G`) or dissolve (`Alt+Shift+G`) compound clips.
- `jianying_copy_paste_attributes`: Copy (`Cmd+Shift+C`) and/or paste (`Cmd+Shift+V`) clip attributes between timeline clips.
- `jianying_set_speed`: Set uniform playback speed and optional `tone_change` (fails closed with `NotImplementedError` if AX checkbox state cannot be read).
- `jianying_set_audio_inspector`: Adjust `volume_db`, `fade_in_s`, `fade_out_s`, and `mute`.
- `jianying_apply_panel_card`: Switch left panel tab (`特效`, `转场`, `滤镜`, `贴纸`, `音频`, etc.), optionally search by exact card name, enforce `allow_paid=False`, and add to timeline.
- `jianying_set_clip_animation`: Apply a free In/Out/Combo animation (`入场` / `出场` / `组合`) under `video_animation`, enforcing `allow_paid=False` and optional duration.

### Export
- `jianying_export`: Structured export with VIP/credit interlock, optional resolution (`480p`–`8k`/`原始`), `fps`, `fmt` (`mp4`/`mov`/`mxf`), `bitrate` (`更低`/`推荐`/`更高`), or `audio_only` (`mp3`/`wav`/`aac`/`flac`), auto-restoring defaults afterward.
- `jianying_restore_export_defaults`: Reset export dialog back to `1080p`, `30fps`, `mp4`, video ON / audio-only OFF.

### Semantic Catalog & Keymap
- `jianying_search_catalog`: Query 40 pre-verified zero-credit cards (20 video effects + 20 transitions) by keyword, kind, category, entitlement, or hazard-free filter.
- `jianying_keymap_status`: Inspect live Jianying `Shortcut/` config and validate the bundled `Custom1` profile (zero GUI, zero mutation).
- `jianying_keymap_install`: Back up live shortcut config and install/activate `Custom1` (refuses to run while Jianying editor is open).
- `jianying_keymap_rollback`: Restore shortcut config from a previous backup directory (refuses to run while Jianying editor is open).

### Dual Execution Reports (`v0.3.0b1`)
- `jianying_start_report_session`: Initialize session title, theme, target duration, and budget baseline for trace recording.
- `jianying_record_media_selection`: Register chosen source segments, timeranges, and selection rationale into the report ledger.
- `jianying_get_session_trace`: Query accumulated execution steps, applied effects, and yield events without touching GUI.
- `jianying_generate_report`: Export dual human-readable Chinese HTML + Markdown alongside machine-readable JSON (see [example report](docs/example_report.zh-CN.md)); `open_human_report=true` pops open **only** the human HTML view.

### Resources

| URI | Contents |
|---|---|
| `jianying://catalog/effects` | 20 verified zero-credit video-effect semantic cards (JSON). |
| `jianying://catalog/transitions` | 20 verified zero-credit transition semantic cards (JSON). |
| `jianying://keymap/shortcuts` | Bundled `Custom1` 123-action profile (JSON). |
| `jianying://report/schema` | Five-section Chinese human-report schema and companion JSON contract. |

## Testing

Run the **244 offline unit tests** from the repository root, with warnings treated as errors:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -W error -m unittest discover -s tests -q
```

These tests validate offline behavior. The recorded live 9-step run is separate evidence; neither establishes that every tool or all 123 actions have been individually exercised on the editor.

## License & Legal Boundaries

The Python MCP server, bundled data, report engine, tests, and documentation use **MPL-2.0**. Commercial and private/internal use are permitted. External distribution of Covered Software, modified or unmodified, requires the covered source to remain available under MPL-2.0 with notices preserved: Source Code Form **§3.1**, Executable Form **§3.2**, and separate files in a Larger Work **§3.3**. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

The `native/` patches derive from **`vercel-labs/agent-desktop` `v1.3.1`** and retain upstream **Apache-2.0**; see [native/LICENSE-APACHE-2.0](native/LICENSE-APACHE-2.0). The repository does not redistribute Jianying Pro or its proprietary assets, decrypt drafts, or bypass VIP/credit restrictions. Desktop automation remains subject to applicable laws and third-party software terms. Read [DISCLAIMER.md](DISCLAIMER.md) and [CONTRIBUTING.md](CONTRIBUTING.md) before use or contribution.

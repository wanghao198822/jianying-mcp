![jianying-mcp](assets/cover-hero.png)

# jianying-mcp

面向 Apple Silicon macOS，以纯结构化代码自动驱动剪映专业版 11.8+ 的**非官方**零视觉 MCP 服务端——不用 Computer Use，不做截图识别。

[English](README.md) · **简体中文** · [报告示例](docs/example_report.zh-CN.md) · [免责声明](DISCLAIMER.md) · [贡献指南](CONTRIBUTING.md) · [更新日志](CHANGELOG.md) · `v0.3.0b1 (Experimental Beta)` · `MPL-2.0 / Apache-2.0`

> **Apple Silicon macOS 实验测试版。** 独立第三方项目，与字节跳动 / 剪映专业版 / CapCut 无关联。
> 不解密草稿，不绕过会员或付费墙（`allow_paid=False`），不抓取屏幕。
> 使用者自行承担适用法律及软件条款下的合规责任，详见 [DISCLAIMER.md](DISCLAIMER.md)。

## 实机演示

[![实机演示动态预览（点击播放 94.6 秒有声全片）](assets/demo-preview.webp)](assets/demo.mp4)

[▶ 点击播放 94.6 秒 1080p 有声完整演示（含全部 9 步操作）](assets/demo.mp4)

上方动图按 1× 原速节选核心联动片段；点击动图或上方链接可播放 **94.6 秒 · 1920×1080 · 30fps · 约 13.2 MB** 有声全片（合成素材制作的脱敏 3D 双舞台演示）。左侧 MCP JSON-RPC 调用触发指令光束，立即驱动右侧完整、未裁切的剪映窗口，底部时间线持续可见。第 1–8 步配有约 1.8 倍放大特写；第 9 步展示完整导出弹窗、完成状态与校验回执。
完整实机 **9 步执行耗时 288.4 秒**，执行报告记录 **0 积分消耗**；未记录账户余额前后的独立对照。剪辑后的演示时长与完整执行耗时分别统计。录屏仅用于演示，不是自动化的视觉输入。

## 核心特性

- **零视觉无障碍与动态窗口锚定**：通过结构化 `AXUIElement` 操作，自动适配单栏（`timeline_roots == 1`）与双栏（`timeline_roots == 2`）时间线。
- **标准 `FCPXML 1.11` + `UTF-8 SRT` 无损装配**：按帧处理源内裁切范围（`source_timerange`），不触碰加密的 `draft_content.json`。
- **`Custom1` 键位与 20 类计划编译器**：**123 个动作 ID = 115 项键盘 + 8 项非键盘/鼠标滚轮动作**；**122 项已绑定、0 非预期冲突、3 项语境隔离复用**。**45 个简写别名 = 29 个历史兼容 + 16 个自定义**；支持 **20 类编译 `op`**。非键盘动作不能作为键盘快捷键执行。
- **实测免费语义库与积分/VIP 门禁**：`src/jianying_mcp/data/semantic_catalog.jsonl` 收录 **40 张零积分卡 = 20 张视频特效 + 20 张转场**，包含运动、字幕区、色偏与音频证据。`JIANYING_MCP_ALLOW_PAID=0` 拦截付费分类及检出的 VIP/积分导出提示。
- **一式两份执行报告（`v0.3.0b1`）**：面向人的 **5 段式中文 HTML + Markdown**，以及机器可读 **JSON**；`open_human_report=true` 只打开人读版 HTML。

## 快速开始

### 运行前提

- **Apple Silicon macOS（`arm64`）**与**剪映专业版 `11.8+`**：默认路径 `/Applications/VideoFusion-macOS.app`，Bundle ID `com.lemon.lvpro`。
- **Python `3.10+`**：运行时仅使用标准库，**零外部 `pip` 依赖**。
- **`ffmpeg` 与 `ffprobe`**：通过 Homebrew 提供，或使用下表环境变量指定。
- **macOS 辅助功能权限**：为运行服务的终端 / IDE / MCP 客户端授权。首次导入时还可能请求文件夹访问权限。

### 免编译一键安装（推荐）

将 `<owner>/jianying-mcp` 替换为实际 GitHub 仓库。此命令安装隔离的 Python 包并下载 Release 中的 ARM64 原生后端，无需 Rust/Cargo：

```bash
curl -fsSL 'https://raw.githubusercontent.com/<owner>/jianying-mcp/main/scripts/install.sh' | bash -s -- --repo '<owner>/jianying-mcp'
```

安装方式依次选择 `uv tool install`、`pipx install` 或 `~/.local/share/jianying-mcp/venv`（链接至 `~/.local/bin/jianying-mcp`）。确保相应工具目录在 `PATH` 中；可用 `--venv-dir` 自定义虚拟环境。脚本优先解析最新正式 Release，没有正式版时回退至最新已发布预发布版；指定 `--version <tag>` 可让 Python wheel 与原生包使用同一标签。wheel 经 HTTPS GitHub 精确主机与重定向白名单下载、`SHA256SUMS.txt` 校验后，作为本地文件交给工具断网安装。重复运行会强制重装 Python 包；合法 venv 直接复用，冲突目录明确拒绝且不会清空。

已安装 Python 包时，可单独安装原生后端：

```bash
jianying-mcp --install-native --repo '<owner>/jianying-mcp'
jianying-mcp --health
```

不提供 `--repo` 时，依次使用 `JIANYING_MCP_REPO` 或本地 Git `origin`，没有默认仓库账号。默认原生路径为 `~/Library/Application Support/jianying-mcp/bin/macos-arm64/`。线上及离线归档均必须有显式 SHA-256 或同目录 `SHA256SUMS.txt` 对应条目，并逐个通过 `MANIFEST.json` 中两个二进制的摘要校验。解压预算包含 tar 扩展头。完整原生版本存入 `.jianying-mcp-releases/`，通过一个 `.jianying-mcp-current` symlink 原子切换受管套系；安装回执保存标签、归档及二进制摘要，仅目标一致且文件完整时跳过。任一校验失败保留现有可用二进制。尚未发布原生包或网络不可用时会明确报错，可使用下方源码路线。

完全离线安装已有 wheel 与原生包（本地包不解析依赖）：

```bash
bash scripts/install.sh --from-local /path/to/jianying_mcp.whl --native-archive /path/to/jianying-mcp-native-macos-arm64.tar.gz --native-sha256 <sha256> --venv-dir ~/.local/share/jianying-mcp/venv
```

本地源码目录使用 `--from-local /path/to/jianying-mcp`，须先在所选构建 Python 环境中准备 `setuptools>=77.0`（指定 venv，或工具安装时的 `python3`）。脚本预检后在临时副本中用 `--no-build-isolation` 离线构建，缺依赖时明确提示，不自动下载。`--dry-run` 仅只读本地状态并打印校验链及安装计划。

Release 仅由推送 `v` 标签发布，手动运行工作流只构建产物。支持 `v1.0.0`、`v0.3.0b1`、`v1.0.0.dev1`、`v1.0.0-alpha.1` 等标签；alpha/beta/rc/dev 均标记预发布，不支持的标签语法会被拒绝。

### 配置 MCP 客户端

以下命令**默认只预览，不写文件**；选用所需客户端，加 `--apply` 才会先生成带时间戳备份，再原子合并，保留其他服务与配置节：

```bash
jianying-mcp --setup-client claude
jianying-mcp --setup-client cursor
jianying-mcp --setup-client antigravity
jianying-mcp --setup-client codex
jianying-mcp --setup-client claude --apply
```

默认配置路径为 Claude 的 `~/Library/Application Support/Claude/claude_desktop_config.json`、Cursor 的 `~/.cursor/mcp.json`、Antigravity 的 `~/.gemini/antigravity/mcp_config.json` 与 Codex 的 `~/.codex/config.toml`。助手使用安装后的 `jianying-mcp` 命令，无需手写 `PYTHONPATH`，并保持 `JIANYING_MCP_IDLE_SEC=10.0`、`JIANYING_MCP_ALLOW_PAID=0`。可用 `--command` 指定 CLI 绝对路径，或 `--config-path` 指定另一配置文件。

### 从源码编译（开发者与离线自定义路径）

仓库本身不含二进制。开发者需 Rust/Cargo、`git` 及 `pyproject.toml` 声明的 Python 构建后端（`setuptools>=77.0`）；原生构建使用 `--remap-path-prefix`，输出到 `bin/macos-arm64/`：

```bash
cd /path/to/jianying-mcp
python3 -m pip install --no-build-isolation --no-deps -e .
python3 native/build_native.py
jianying-mcp --health
```

源码构建可能需要获取上游源码；离线环境须预先准备上游源码与编译依赖。已有守卫版二进制可通过 `JIANYING_MCP_AGENT_DESKTOP` / `PATH` 接入，同目录必须有 `agent-desktop-macos-helper`。启动 stdio 服务用 `jianying-mcp`。

### 环境变量

| 变量 | 默认值 | 用途 |
|---|---|---|
| `JIANYING_MCP_IDLE_SEC` | `10.0` | 操作前连续键鼠静默秒数；`0` 可用于无人值守测试。 |
| `JIANYING_MCP_ALLOW_PAID` | `0` | 拦截付费 AI 积分分类与检出的 VIP/积分导出提示。 |
| `JIANYING_MCP_AGENT_DESKTOP` | 自动探测 | 优先于仓库 `bin/macos-arm64/`、用户安装目录和 `PATH`；helper 必须在同目录。 |
| `JIANYING_MCP_BIN_DIR` | macOS 用户 Application Support 下的原生目录 | 自定义原生安装与查找目录；自定义 `--bin-dir` 后须让 MCP 宿主也使用此变量。 |
| `JIANYING_MCP_REPO` | Git `origin`（可用时） | Release 下载仓库；可用 `--repo <owner>/jianying-mcp` 覆盖。 |
| `JIANYING_MCP_FFMPEG` / `JIANYING_MCP_FFPROBE` | 自动探测 | 自定义音视频工具路径。 |
| `JIANYING_MCP_APP` | `/Applications/VideoFusion-macOS.app` | 自定义剪映应用路径。 |

## 架构原理与安全守卫

剪映专业版的加密草稿格式（`6.x`–`11.8+`）使直接编辑 `draft_content.json` 不适合本工作流。本服务端不触碰加密草稿，通过标准工程装配、原生控件操作与执行回执完成链路。

![三层抗加密直控架构](assets/architecture-overview.png)

1. **工程装配**：`fcpxml_builder.py` 按源内裁切范围生成 `FCPXML 1.11`，通过原生文件面板导入工程与 UTF-8 SRT 字幕。
2. **桌面控制**：守卫版 `agent-desktop` 与 `System Events` 使用 `AXUIElement`、快捷键及当前窗口边界；自动适配单栏（`timeline_roots == 1`）与双栏（`timeline_roots == 2`，右侧时间线），全程不抓屏。
3. **计划与证据**：`Custom1` 编译器校验有序操作，语义卡库辅助选择免费卡，执行轨迹生成双报告。

### IdleYieldGuard

默认连续静默时间为 **`10.0s`**。`idle_guard.py` 与 `bridge.py` 中的实际行为：

- 在 `guarded_sleep` 中，以 **`<=40ms`** 间隔轮询 **CoreGraphics HID 空闲状态与光标位移（`>4px`）**；`wait_for_silence` 以 **`100ms`** 间隔等待连续静默恢复。
- 将受保护的交互式/界面 AX 调用（`--headed` 或 `click` / `press` / `set-value` / `mouse-click` / `hover`）及修改类 AppleScript（`mutate=True`）归为 **`pointer` / `keyboard` / `non_input`**；启动应用按 **`non_input`** 保护。仅在这些调用前后检查非重叠输入通道，并结合移动过程中的原生指针竞争检查；保留并还原用户剪贴板。
- **只读 AX 查询与 `mutate=False` AppleScript 不触发上述跨通道前后守卫。** 严格发生于同步系统调用体中途的同通道物理输入，无法中断已经在途的同步 OS 调用。
- 未提交或幂等步骤可在静默后自动恢复；非幂等步骤若在**提交后**遭到介入，会抛出 **`UserTouchYieldAfterCommit`**，停止自动重放，避免重复副作用。

积分/VIP 门禁默认 `allow_paid=False`，属于防误操作机制；使用者仍需核对账户权益与软件条款。

### 一式两份执行报告

素材选段、工具轨迹、特效转场、调色字幕、让路事件与警告，汇成五段式中文 **HTML + Markdown** 人读报告，以及供后续精确修改的 **JSON**。`open_human_report=true` 仅打开人读 HTML，不打开 JSON。

![一式两份执行报告示意图](assets/report-preview-card.png)

人读版式见[报告示例](docs/example_report.zh-CN.md)；配套 JSON 契约通过 `jianying://report/schema` 提供。

## MCP 工具与资源清单

按工作流程分组列出全部 **38 项工具**。快捷键与计划工具下方保留完整公开参数及默认值。

### 状态与工程

- `jianying_health_check`：离线检查应用、用户数据目录、原生后端、`ffmpeg`/`ffprobe`、语义库与键位。
- `jianying_get_timeline_status`：读取单双栏布局、播放头时间码、轨道片段数与检查器状态。
- `jianying_open_draft`：返回首页并打开指定草稿。
- `jianying_return_home`：从编辑器返回剪映首页。

### 工程、媒体与字幕

- `jianying_build_fcpxml`：按片段的 `start_s`、`duration_s`、`offset_s` 与 `ffprobe` 元数据生成 `FCPXML 1.11`。
- `jianying_import_fcpxml`：通过首页工程导入入口及 `NSOpenPanel` 导入 FCPXML。
- `jianying_import_media`：导入本地视频、音频或图片，可选添加至时间线。
- `jianying_import_srt`：导入 UTF-8 SRT，处理素材库卡片与直接入轨两种模式。
- `jianying_edit_subtitle`：选中 `MTLSTextP` 字幕并通过 `automationtextArea` 修改文字。
- `jianying_style_subtitles`：在 `text_text -> 基础` 设置字幕样式；仅支持 `apply_all=true`，`apply_all=false` 明确抛出 `NotImplementedError`。

### 快捷键与离线计划编译

| 工具 | 必填 | 可选参数与默认值 |
|---|---|---|
| `jianying_shortcut` | `command`：受支持的键盘动作 ID 或简写别名 | `keep_selection=true`（布尔）；`verify_track_delta`（须增加片段数的轨道前缀字符串）；`pane="auto"`（`auto` / `right` / `left`）。 |
| `jianying_cut_clip` | 无 | `clip_name`（字符串）；`index=0`（非负整数）；`track_prefix="MTLSVideoP"`（字符串）；`timecode`（字符串）；`batch=false`（布尔）；`fps=30`（正整数）；`pane="auto"`（`auto` / `right` / `left`）。 |
| `jianying_compile_plan` | `ops`：操作对象数组 | 无；离线只读编译与 Custom1 校验，不操作编辑器。 |
| `jianying_run_compiled_plan` | `ops`：同格式操作对象数组 | `pane="auto"`（`auto` / `right` / `left`）；`strict_shortcuts=false`（布尔）。先完整校验，再有序执行及检查结果。 |

`jianying_cut_clip` 选中片段，可在保留选择的同时定位时间码，再分割并核对轨道片段数增加。真机执行需要原生后端与相应权限。

全部 **20 类 `op`**：`import_media`、`import_srt`、`import_fcpxml`、`build_fcpxml`、`select_clip`、`seek`、`cut`、`batch_cut`、`speed`、`transform`、`color`、`audio`、`animation`、`panel_card`、`style_subtitles`、`export`、`return_home`、`shortcut`、`next_cut`、`prev_cut`。每项以 `op` 加对应操作字段表示，例如 `{"op": "cut", "timecode": "00:00:01:15", "fps": 30}`。

### 时间线、检查器与面板

- `jianying_seek`：按 `HH:MM:SS:FF` 精确定位，以 AX 时间码校验。
- `jianying_select_clip`：按轨道前缀（如 `MTLSVideoP` / `MTLSAudioP` / `MTLSTextP`）及索引选择单双栏时间线中的片段。
- `jianying_timeline_command`：执行已映射的分割、修剪、分离音频、复合片段、属性复制粘贴、磁吸、撤销与重做等快捷键。
- `jianying_set_transform` / `jianying_read_transform`：写入或读取 `scale`、`pos_x`、`pos_y`、`rotate`，支持可选关键帧（`individual` / `group` / `shortcut`）。
- `jianying_set_visual_properties`：设置画布比例、透明度、混合模式与水平镜像；`mirror` 当前 AX 状态不可读时抛出 `NotImplementedError`，不盲切。
- `jianying_set_color_adjust`：调整基础调色参数，包括色温、色调、饱和度、亮度、对比度、高光、阴影、锐化与暗角等。
- `jianying_reverse_clip`：倒放选中片段并等待进度弹窗结束。
- `jianying_compound_clip`：新建或解除复合片段。
- `jianying_copy_paste_attributes`：在片段之间复制及粘贴属性。
- `jianying_set_speed`：设置匀速及可选 `tone_change`；AX 复选框状态不可读时抛出 `NotImplementedError`，不盲切。
- `jianying_set_audio_inspector`：设置 `volume_db`、`fade_in_s`、`fade_out_s` 与 `mute`。
- `jianying_apply_panel_card`：切换特效、转场、滤镜、贴纸、音频等面板，可按完整卡名搜索，执行 `allow_paid=False` 门禁并添加到时间线。
- `jianying_set_clip_animation`：应用入场 / 出场 / 组合动画及可选时长，默认 `allow_paid=False`。

### 导出

- `jianying_export`：带 VIP/积分门禁的结构化导出；支持分辨率、帧率、格式、码率或仅音频，完成后自动恢复默认设置。
- `jianying_restore_export_defaults`：恢复 `1080p`、`30fps`、`mp4`、开启视频与关闭仅音频。

### 语义库与键位

- `jianying_search_catalog`：按关键词、类别、权益与风险筛选 40 张零积分语义卡。
- `jianying_keymap_status`：只读检查当前快捷键配置与内置 `Custom1`。
- `jianying_keymap_install`：备份、安装并激活 `Custom1`；编辑器打开时拒绝执行。
- `jianying_keymap_rollback`：从备份还原键位；编辑器打开时拒绝执行。

### 执行报告

- `jianying_start_report_session`：初始化标题、主题、目标时长与预算基线。
- `jianying_record_media_selection`：记录源片段、时间范围及选段理由。
- `jianying_get_session_trace`：只读查询操作、特效与让路记录。
- `jianying_generate_report`：生成中文 HTML、Markdown 与 JSON；`open_human_report=true` 仅打开人读 HTML。

### 资源

| URI | 内容 |
|---|---|
| `jianying://catalog/effects` | 20 张已验证零积分视频特效语义卡（JSON）。 |
| `jianying://catalog/transitions` | 20 张已验证零积分转场语义卡（JSON）。 |
| `jianying://keymap/shortcuts` | 内置 `Custom1` 123 动作键位（JSON）。 |
| `jianying://report/schema` | 五段式中文人读报告及配套 JSON 契约。 |

## 离线测试

在仓库根目录运行 **244 项离线单元测试**，将警告视为错误：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -W error -m unittest discover -s tests -q
```

离线测试与既有实机 9 步执行分别作为证据，不据此宣称全部工具或全部 123 个动作均已逐项真机验收。

## 开源许可与合规边界

Python MCP 服务端、内置数据、报告引擎、测试与文档采用 **MPL-2.0**，允许商用与内部私用。对外分发受保护软件时，无论是否修改，受保护源码须保持可按 MPL-2.0 获取并保留版权及署名：源码分发见 **§3.1**，可执行件分发见 **§3.2**，更大作品中的独立文件见 **§3.3**。详见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

`native/` 补丁衍生自 **`vercel-labs/agent-desktop` `v1.3.1`**，保留上游 **Apache-2.0**，完整正文见 [native/LICENSE-APACHE-2.0](native/LICENSE-APACHE-2.0)。本仓库不分发剪映或其专有素材，不解密草稿、不绕过会员与积分限制。桌面自动化仍受适用法律及第三方软件条款约束。使用或贡献前请阅读 [DISCLAIMER.md](DISCLAIMER.md) 与 [CONTRIBUTING.md](CONTRIBUTING.md)。

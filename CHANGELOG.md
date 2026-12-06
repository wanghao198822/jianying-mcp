# Changelog / 更新日志

Notable changes follow the Keep a Changelog format. 本文件按 Keep a Changelog 格式记录主要变更。

## [Unreleased]

### Added / 新增

- GitHub Actions CI: Python 3.10–3.13 offline tests, package archive and isolated wheel-install checks, and a macOS smoke job. 新增多版本离线测试、分发包与隔离安装检查、macOS 冒烟测试。
- Bilingual Issue Forms and PR checklist. 新增中英双语问题、功能建议表单及 PR 检查单。
- This changelog, navigation links in both READMEs, its `MANIFEST.in` inclusion, and standard-library infrastructure tests. 新增更新日志、双语 README 导航引用、源码包收录及纯标准库基建校验。

## [0.3.0b1] - 2026-12-04

### Added / 新增

- 38 MCP tools and 4 resources, with 123 `Custom1` action IDs and 20 compiled `op` types. 提供 38 项工具、4 项资源、123 个键位动作 ID 及 20 类编译操作；非键盘动作不能作为键盘快捷键执行。
- 40 zero-credit semantic cards: 20 video effects and 20 transitions, with VIP/credit interlocks. 收录 40 张零积分语义卡，包含 20 张视频特效和 20 张转场，并设置会员及积分门禁。
- `FCPXML 1.11` + `UTF-8 SRT` assembly without draft decryption. 支持标准工程与字幕装配，不解密草稿。
- Dual execution reports: Chinese HTML + Markdown for people, and JSON for machines. 提供人读版与机器版执行报告。
- `IdleYieldGuard` yields to user input, resumes safe steps after silence, and stops automatic replay after an interrupted non-idempotent commit. 介入时让路、静默后恢复安全步骤，非幂等步骤提交后遭介入则停止自动重放。
- Combined `MPL-2.0 AND Apache-2.0` licensing: MPL-2.0 for the Python server, data and documentation; Apache-2.0 for upstream-derived native patches. 双许可分别适用 Python 服务端、数据和文档，以及上游衍生原生补丁。
- `assets/demo-preview.webp` shows real-time (`1×`) excerpts and links to the full live demo. 动态预览按原速节选实机演示并链接完整视频；演示不代表逐项验收全部工具或动作。

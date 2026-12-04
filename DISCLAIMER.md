# Legal Disclaimer & Risk Boundaries / 法律风险声明与合规边界

> **Experimental Beta (`v0.3.0b1`) · Unofficial Independent Project**

## 1. Non-Affiliation & Trademark Notice / 非官方独立声明与商标隔离

- `jianying-mcp` is an **independent, unofficial, community-built experimental integration tool**.
- This project is **NOT affiliated with, endorsed by, sponsored by, or authorized by** ByteDance Ltd., Jianying Pro (剪映专业版 / `VideoFusion-macOS`), CapCut, or any of their subsidiaries.
- "Jianying Pro", "剪映", "CapCut", and `VideoFusion` are trademarks of their respective owners, used strictly for descriptive compatibility identification.
- **Rights Holder Cooperation / 权利人协作**：If any rights holder raises trademark or reasonable removal requests regarding naming, branding, or documentation references, maintainers will promptly cooperate to rename, amend, or remove disputed items.

## 2. Technical Compliance Boundaries / 技术合规底线（不破解、不绕墙、不搬运）

By design, this repository enforces strict technical guardrails:

1. **No Reverse Engineering or Draft Decryption / 不反编译、不破解加密草稿**：This project does **not** reverse-engineer proprietary binaries, decrypt encrypted `draft_content.json` files, or distribute unpublished private keys/protocols. All rough-cut imports use industry-standard `FCPXML 1.11` and `UTF-8 SRT`, and live UI control uses documented macOS Accessibility (`AXUIElement`) APIs.
2. **No Paywall or Credit Circumvention / 不绕过付费墙与会员积分机制**：Paid/VIP/AI-credit features are never bypassed or unlocked. With the default setting `JIANYING_MCP_ALLOW_PAID=0`, the server actively blocks paid credit panels and aborts export dialogs whenever VIP/payment/credit prompts appear.
3. **No Proprietary Assets or Binaries Redistributed / 不分发任何官方程序、内置素材或预编译二进制**：This repository contains zero Jianying executables, templates, fonts, stock music, sound effects, icons, or prebuilt binaries. Users must install their own licensed copy of Jianying Pro from official channels.

## 3. Software Terms of Service & User Responsibility / 第三方软件协议与使用责任

- **Not Legal Advice / 非正式法律意见**：Nothing in this repository constitutes formal legal counsel.
- **End-User Terms Compliance / 遵守目标软件用户协议**：Desktop video editors typically regulate automated or high-frequency client usage under their end-user license agreements (EULA) and Terms of Service (ToS). Automated desktop control carries inherent account restriction or ToS risk.
- **Recommended Use Scope / 推荐使用边界**：Recommended for lawful personal productivity, creative editing workflows, accessibility automation research, and local testing; this descriptive section adds **no** extra restrictions beyond the governing `MPL-2.0` and `Apache-2.0` licenses (which expressly permit commercial use). **Strictly prohibited** for abusive bulk account farming, spam publishing, unauthorized scraping, or commercial platform manipulation. Users assume full responsibility for verifying compliance with local laws and third-party ToS before running automation against any desktop client.

## 4. Experimental Status & Warranty Disclaimer / 实验室测试版免责声明（MPL-2.0 第 6–7 条）

- This release (`0.3.0b1`) is an **Experimental Beta / 实验室早期测试版** limited to **Apple Silicon macOS (`arm64`)**. UI changes in future desktop versions may break Accessibility selectors.
- Known unsupported experimental scope is explicitly disclosed (for example, single-subtitle toggling `apply_all=False` is not implemented and raises `NotImplementedError`; `set_speed(tone_change=...)` and `set_visual_properties(mirror=...)` raise `NotImplementedError` if Jianying's AX control does not expose readable checked/toggle state; non-idempotent post-commit `IdleYieldGuard` interruptions raise `UserTouchYieldAfterCommit` instead of blindly replaying edits; and same-channel physical events arriving mid-flight inside synchronous OS calls cannot interrupt until the syscall returns).
- **To the extent permitted by applicable law**, and subject to the statutory exceptions explicitly preserved in **`LICENSE` (Mozilla Public License Version 2.0, Sections 6–7)**, Covered Software is provided on an **"AS IS" BASIS, WITHOUT WARRANTY OF ANY KIND**, and contributors shall not be liable for direct, indirect, incidental, lost-data, account-action, or consequential damages arising from use or inability to use this software (see `LICENSE` Sections 6–7 as the controlling text / 在适用法律允许的范围内，完整免责范围与法定例外条款均以仓内 `LICENSE` 第 6–7 条正文为准).

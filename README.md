# daily-news

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)

网络安全日报/周报的自动化仓库。报告归档在 `ctf-training/`，由自动化生成；请勿手工修改生成结果。

## 当前状态（2026-12-28）

旧版直推 `main` 的周报 workflow 与旧脚本已移除；新管线已经接上：

- `briefing.yml` 每 15 分钟心跳，按配置判断到期（周报周六 06:00，Asia/Shanghai；可配日报/提前运行）。
- 内容由隔离沙箱里的 Claude Code 通过 WebSearch/WebFetch/Bash 研究并输出分栏 JSON；程序逐栏目校验，最多打回一次；Markdown 确定性渲染。
- 通过校验后由受信发布步骤直接提交 `main`（仅报告/JSON/审计路径），推送飞书；失败会记录到 `automation-state` 并跳过后续自动重试，可用手动 `force` 重跑。
- 2026-12-28 已手动真实运行验证闭环两次；最新一次 `52340332429` 使用散文版报告：4 漏洞 / 3 论文 / 2 事件、4903 units、1.85M tokens，提交 `edca3b39`，飞书分 2 片发送，状态清零。首次真实运行 `52320758824` 的 3805 units 表单式报告已被替换；`report-weekly-2026-12-26` 指向首次发布 `f9876141`（重发为修改而非新增，tag workflow 只对新增报告打 tag；已有标签不覆盖、未随重发移动）。
- 原始 agent 事件流保留 90 天 artifact；提交内保存脱敏审计、最终 JSON 与失败原因。

**长篇解读（实验，默认关闭）**：`experimental.deep_dive=true` 时，周报在主报告通过校验后，用**剩余 5M 预算**再跑一次独立代理，每周最多 0–1 段、每段 1000–3000 units；AI 维护 `content/deep-dive-plan.json`（初始种子 `cairn`、`artex`、`REA`、`artexPOT`），计划随报告提交。主报告优先；预算不足、计划/正文校验失败或代理失败只会跳过长篇解读并在 JSON/审计里记录原因，不阻塞主报告。该功能默认关闭，开启后先 `dry_run` 干跑再观察效果。

**写作风格**：报告面向专业研究者，最终呈现为连贯散文，不显示"是什么：/贡献：/为什么重要："等字段标签。漏洞条目必须先交代组件背景（`context`：是什么、谁在用、典型暴露面；有公开依据时再写推出/版本沿革与维护状态，查不到就不写；不常见组件 2–5 句，常见组件或平台一句带过，平台内部组件仍要 1–2 句），再讲漏洞、影响与行动；论文与事件条目同样按研究简报/情报简报的行文组织。提示词恢复了旧版"主编 + 情报分析师"的编辑原则：不追求覆盖面、信息密度优先、宁短勿长、不凑数。
默认配置见 [`config/update.toml`](config/update.toml)。运行、手动触发、失败处理、安全边界与审计说明见 [`docs/operations.md`](docs/operations.md)。

## 基于本仓库创建自己的项目

本仓库是公开的，但**Actions secrets、发布 PAT、飞书 webhook、`automation-state` 状态分支和已有报告都属于当前维护者**，不应该也不会被其他人共用。其他人要运行自己的 news 项目，请使用 GitHub 的 **Use this template**（本仓库已设为 template）或 fork，然后配置自己的 Actions secrets 与 `config/update.toml`。完整步骤（权限、secrets、分支保护、首次干跑/真实运行、自定义模型/飞书、费用与安全边界）见 [`docs/fork-setup.md`](docs/fork-setup.md)。基于本仓库的衍生项目/分发必须保留 `LICENSE` 与 MITNC-1.1 的 flow-down 条款，不能改成 MIT 或闭源。

## 目录

- `ctf-training/周报/`、`ctf-training/日报/`：报告与 JSON 归档（`json/`）
- `audit/`：每期脱敏审计（工具调用摘要、运行记录）
- `content/deep-dive-plan.json`：长篇解读的连载计划（种子、活跃主题、候选、历史）
- `briefing/`：配置/调度、schema/校验/渲染、长篇解读、提示词、沙箱/relay、发布与 CLI
- `briefing/sandbox/Dockerfile`、`package.json`/`package-lock.json`：agent/relay 镜像与固定 Claude Code 版本
- `config/update.toml`：报告类型、星期/时间、提前运行、token 上限与长篇解读开关
- `.github/workflows/`：CI、心跳生成/发布、快照/报告 tag
- `docs/operations.md`：运行手册
- `tests/`：测试（不依赖 Docker/网络的单测；端到端在 Actions 干跑）

## 手动运行

在 Actions 的 **Briefing automation** → Run workflow 中按需选择：

- `dry_run=true`：生成/校验/出产物，不提交 `main`、不发飞书；
- `force=true`：忽略已有报告/失败标记，重新生成（真实运行会发布）；
- `publish_date=YYYY-MM-DD`：指定目标发布日（周报必须是配置的星期几）。

正式手动入口在 `main`（工作流需先在默认分支存在）；真实运行只能从 `main` 触发，分支只允许 `dry_run`（运行时 PR #4 的临时 smoke 已移除）。`dry_run` 与真实运行都会检查所需 secrets 是否存在（只判断存在性，不读取值）。失败标记、finalize 兜底与飞书失败边界见 [`docs/operations.md`](docs/operations.md)。

## 本地开发

需要 Python 3.12（CI）；3.11 也可在本地跑测试。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
```

贡献与审查规则见 [`AGENTS.md`](AGENTS.md)。

## License

本仓库采用 **MIT + No Capture License (MITNC-1.1)**（SPDX：`LicenseRef-MITNC-1.1`；source-available，**不是 OSI 开源**，GitHub 会显示为 Other）。完整条款见 [`LICENSE`](LICENSE)，上游模板：[the-shop/mitnc v1.1](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)。

- **NC = No Capture，不是 NonCommercial**：非 Excluded Party 可以商用、修改、再发布；只有落入 LICENSE Section 2 的 AI 实验室/受限服务等 Excluded Party 被禁止使用、抓取、训练、评测等。具体判定与 safe harbor 以 LICENSE 为准。
- 分发/衍生/再发布必须保留版权声明、完整 LICENSE、SPDX 标识与 Section 2（flow-down），并不得向 Excluded Party 转授权；不能改成 MIT/闭源。
- 本仓库自动化运行时依赖 `@anthropic-ai/claude-code` CLI（模型默认经 relay 走 DeepSeek）；MITNC 限制的是 Excluded Party 对 Work 的使用/抓取，不改变非 Excluded 用户自选工具的权利。若你的主体属于 Excluded Party，请不要使用本仓库。
- 2026-12-29 从 MIT 切换为 MITNC-1.1；此前已发布的副本仍适用其当时的 MIT 条款。如你想要的是冻结的 MITNC-1.0（No Claude 版）或 MIT 非商用条款，请说明后再调整。

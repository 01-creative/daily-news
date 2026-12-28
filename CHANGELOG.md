# Changelog

## Unreleased

### Added

- **2026-12-28** — 内容管线核心：`briefing/` 下的配置/调度、周报/日报 JSON Schema、逐栏目校验（来源可追溯、时间窗、去重与跟进、空栏目、HTML/危险链接、数量/长度）、确定性渲染，以及 `briefing/prompts/` 的周报/日报提示词；新增 `config/update.toml` 与对应测试。为什么：把"可校验、可打回、可复盘"从提示词约束变成程序约束，并为部分发布提供逐栏目结果。
- **2026-12-28** — `requirements.txt` 固定运行时依赖（jsonschema/requests/tzdata）；`requirements-dev.txt` 复用运行时依赖。为什么：本地与 CI 依赖一致、时区数据可复现。

### Changed

- **2026-12-28** — 建立治理基线：默认分支迁移为 `main`，增加 CI、快照 tag 工作流、PR 模板、Dependabot 与仓库规则；移除旧的直推 `main` 周报 workflow，等待新管线切换。为什么：旧的自动化没有校验且给代理 shell/密钥权限，需要先把变更入口和资产生命周期管住。
- **2026-12-28** — 移除旧版 `scripts/daily-briefing/` 脚本、旧提示词及旧字数测试，内容生成改由新核心模块与新提示词承担；`pytest` 通过 `pyproject.toml` 的 `pythonpath=["."]` 导入 `briefing`。为什么：避免两套计数/提示词口径并存。

# Changelog

## Unreleased

### Changed

- **2026-12-28** — 建立治理基线：默认分支迁移为 `main`，增加 CI、快照 tag 工作流、PR 模板、Dependabot 与仓库规则；移除旧的直推 `main` 周报 workflow，等待新管线切换。为什么：旧的自动化没有校验且给代理 shell/密钥权限，需要先把变更入口和资产生命周期管住。

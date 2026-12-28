# daily-news

网络安全日报/周报的自动化仓库。报告归档在 `ctf-training/`，由自动化生成；请勿手工修改生成结果。

## 当前状态（2026-12-28）

旧版直推 `main` 的周报 workflow 与旧脚本已移除；新的**内容管线核心**已落地：
配置/调度、周报与日报的逐栏目 JSON Schema、来源/时间窗/去重/安全校验、确定性 Markdown 渲染，以及周报/日报提示词模板。

沙箱运行时、调度/发布 workflow 与长篇解读仍在迁移；迁移完成前，新的周报/日报暂不自动生成。
当前默认配置为周报、周六 06:00（Asia/Shanghai），见 [`config/update.toml`](config/update.toml)。

## 目录

- `ctf-training/周报/`、`ctf-training/日报/`：历史报告
- `briefing/`：内容管线核心模块与 `prompts/` 提示词模板
- `config/update.toml`：报告类型、星期/时间、提前运行、token 上限与长篇解读开关
- `.github/workflows/`：CI 与快照 tag（生成/发布 workflow 待迁移）
- `tests/`：测试

## 本地开发

需要 Python 3.12（CI）；3.11 也可在本地跑测试。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
```

贡献与审查规则见 [`AGENTS.md`](AGENTS.md)。

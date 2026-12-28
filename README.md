# daily-news

网络安全日报/周报的自动化仓库。报告归档在 `ctf-training/`，由自动化生成；请勿手工修改生成结果。

## 当前状态（2026-12-28）

旧版定时周报工作流已停用并移除，正在迁移到新的生成/校验/发布流程。
迁移完成前，仓库中的报告是历史归档，新的周报/日报暂不自动生成。

## 目录

- `ctf-training/周报/`、`ctf-training/日报/`：历史报告
- `scripts/daily-briefing/`：旧版脚本（待迁移后删除）
- `.github/workflows/`：CI、快照 tag 与（迁移完成前的）旧周报工作流
- `tests/`：测试

## 本地开发

需要 Python 3.12（当前也兼容 3.11 跑测试）。

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
```

贡献与审查规则见 [`AGENTS.md`](AGENTS.md)。

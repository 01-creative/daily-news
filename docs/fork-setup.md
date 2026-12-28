# 基于本仓库创建自己的 news 项目

本仓库 `01-creative/daily-news` 是**公开**仓库，但当前只有维护者 `01-creative` 是 collaborator；Actions secrets、发布 PAT、飞书 webhook、`automation-state` 分支、已有报告和 audit 都属于维护者。其他人可以查看、fork 或基于 template 创建**自己的独立仓库**；不能也不需要共用维护者的 secrets。本仓库已开启 **Template repository**（Use this template）。

> 本指南面向想复制这套自动化的人。若只在本仓库维护，请看 [`README.md`](../README.md) 与 [`operations.md`](operations.md)。

## 0. 先选方式

- **Use this template（推荐）**：GitHub 仓库页 → **Use this template** → **Create a new repository**。得到独立仓库和当前文件快照，不带本仓库的 forks/stars/PR；按下方清理样例数据、配置 secrets。适合从零开始。
- **Fork**：得到独立 fork，保留提交历史、分支和 tag（包括 `automation-state`、历史报告 tag）。适合想保留历史/提 PR 的人；需要自行删除或重置旧状态与旧 tag。
- **都不需要原仓库写权限**：原仓库的 scheduled workflow、secrets、PAT、飞书群不会随 fork/template 复制给新仓库。

## 1. 清理模板/ fork 里的旧数据

模板/ fork 可能带着维护者的报告、audit、长篇解读计划和历史 tag。正式启用前建议：

1. 删除 `ctf-training/周报/*`、`ctf-training/日报/*`、`audit/*` 里的旧报告（如想保留格式样例，保留一份即可；这些会出现在你的新仓库里，默认是公开的）。
2. 重置 `content/deep-dive-plan.json`：保留 `seeds` 与空 `topics`/`candidates`/`history`（如果继续维护者的专题计划则保留，但注意它会作为你项目的连载历史）。种子在 `briefing/deep_dive.py` 的 `SEEDS` 里也有校验，改种子需要同时改代码。
3. Fork 的话，删除 `automation-state` 分支（或至少清空 `state.json` 的 `failed_reports`），并删除旧的 `report-*` tag，避免新项目继承旧失败状态/旧报告标签。Template 通常只带默认分支，但仍请检查 Branches/Tags。
4. 检查 `ctf-training` 的栏目结构是否保留；如要改栏目/报告路径，需要同步改 `briefing/schemas.py`、`validate.py`、`render.py`、`prompts/`、`tests/` 与发布 allowlist，不能只改配置。

## 2. 配置 GitHub Actions 与权限

1. 新仓库 **Settings → Actions → General**：启用 Actions；如为 fork，还需在 **Actions** 页启用 workflows（fork 的定时 workflow 默认关闭，需要手动启用）。
2. **Workflow permissions** 保持默认/只读即可：工作流显式申请 `contents: read`，tag workflow 单独申请 `contents: write`；发布用 PAT，不依赖默认 `GITHUB_TOKEN` 写 main。
3. **Actions secrets**（Settings → Secrets and variables → Actions；不要写进 issue/PR/日志）：
   - `ANTHROPIC_AUTH_TOKEN`：你的模型 API key。默认上游是 DeepSeek 的 Anthropic 兼容端点 `https://api.deepseek.com/anthropic`，模型名默认 `deepseek-v4-flash`；relay 持有真实 key，sandbox 只拿 dummy key。换其他 Anthropic 兼容服务/模型时，需要改 `briefing/relay.py` 的 `DEFAULT_UPSTREAM_BASE_URL`（或注入 `RELAY_UPSTREAM_BASE_URL`）及 `briefing/claude.py`/`sandbox.py` 的模型配置，并重新验证工具调用；这不是一个现成的 secret 开关。
   - `BRIEFING_PUSH_TOKEN`：细粒度 PAT，只授权给你的新仓库，权限 **Contents: Read and write**（用于 publish job checkout/直接提交报告与 `automation-state`、finalize 失败标记；plan 只读其存在性）。所有者/管理员账号生成；若你保护了 main，确保该账号有绕过/管理员权限，否则报告直推会被保护规则拒绝。
   - `FEISHU_WEBHOOK`：飞书自定义机器人 webhook。真实运行必需；`dry_run=true` 只需要 `ANTHROPIC_AUTH_TOKEN`（plan/生成阶段不需要 push token 和 webhook）。
4. 分支保护（建议与当前仓库一致）：保护 `main`；要求状态检查 `ci`、不要求审批数（0）、线性历史；允许管理员/受信 PAT 直接推送报告（或配置等价 bypass），否则自动发布无法提交。开发修改仍走分支 + PR + 独立审查；只有报告由发布程序直推 main。
5. 标签：`tag.yml` 会给每次 main 推送打 `snapshot-*` tag；报告 Markdown 为**新增**时打 `report-weekly-*` / `report-daily-*`。已有 tag 不覆盖；用 `force` 覆盖旧报告不会移动已有 report tag（详见 `operations.md`）。

## 3. 配置你的项目

编辑 `config/update.toml`：

```toml
[update]
report_type = "weekly"       # weekly 或 daily
weekday = "saturday"         # 周报用
time = "06:00"               # 本地发布时间
run_ahead_hours = 0          # 0–4
timezone = "Asia/Shanghai"
enabled = true

[experimental]
deep_dive = false            # 实验性长篇解读，默认关闭；仅 weekly 可开

[limits]
max_tokens = 5000000         # 每期 token 熔断线（当前默认 5M）
```

- 当前默认：周报、周六 06:00、5M 熔断、长篇解读关闭。5M 是熔断线不是目标；实际成本按你的上游 API 计费，2026-12-28 的实测主报告约 1.68M–2.80M tokens（最新真实发布 1.85M）。可以按预算调低。
- 心跳每 15 分钟一次，到期判断在代码里；改配置提交到你的 main 后下一轮生效，不需要改 cron。GitHub cron 可能延迟，不能保证秒级准点。
- 长篇解读默认关闭；开启前先用 `dry_run` 验证，并确认 `content/deep-dive-plan.json` 是你自己的计划。
- 报告内容风格、栏目、组件背景要求在各 `briefing/prompts/*.md`；修改提示词/栏目/校验后必须跑 `pytest` 并重新 `dry_run`。

## 4. 第一次运行（顺序很重要）

1. 在 Actions → **Briefing automation** → **Run workflow**：`dry_run=true, force=true, publish_date=最近一个周六`（日报用最近日期）。这会运行 plan → generate → 校验/渲染并上传 `briefing-output`/`briefing-raw`，**不会**提交 main、不会发飞书、不会写失败状态。
2. 检查 artifacts：`report.md` 是否无字段标签、漏洞是否先交代组件、内容/长度/来源是否满意；不满意就改提示词/配置再干跑。
3. 配置好全部 3 个 secrets 后，真实运行：`dry_run=false, force=true, publish_date=同一个周六`。真实运行只能从 `main` 触发；首次会创建 `automation-state` 分支（若尚不存在）。
4. 检查结果：Actions 里 plan/generate/publish 是否成功；`main` 是否出现报告/JSON/audit 提交；飞书是否收到（长报告会分片）；`automation-state` 的 `failed_reports` 是否为空；必要时看 `briefing-publish` artifact 的 `publish-receipt.json`。
5. 如果失败：看 run 日志与 `automation-state` 的失败原因；真实失败会写 `failed_reports`，自动心跳会跳过该期，人工用 `force=true` 重跑；`dry_run` 不写状态。

## 5. 以后如何维护

- **开发**：`feat/*` 分支 → PR → CI 全绿 → 独立审查（`APPROVED-BY-REVIEWER <sha> PASS`）→ 合并；报告直推是唯一例外。保护规则和审查流程可按你的团队调整，但建议保留 CI + 审查。
- **改报告栏目/渲染/提示词**：同步更新 `briefing/schemas.py`、`validate.py`、`render.py`、`prompts/`、`tests/`，并跑完整 `pytest -q` 和 `ruff check .`。
- **轮换凭据**：先在 Actions 更新 secret，再撤销旧 key/webhook/PAT；泄露时先撤销，再查 audit/artifacts/提交历史，不要把密钥写进 issue/PR。
- **安全**：secrets 只放 Actions；真实模型 key 只在 relay，agent 只拿 dummy；PAT 只授权本仓库；报告、JSON、audit、raw artifacts 和 `automation-state` 都可能被有仓库权限的人看到；不要把私密内容写进报告/提示词/测试。
- **许可**：本仓库采用 MIT License（见 [`LICENSE`](../LICENSE)）；保留版权与许可声明即可商用/修改/再发布，无担保。

## 6. 常见问题

- **我只想要日报**：`report_type="daily"`；`weekday` 可省略；日报的规则（EDUSRC/CNVD 标签、`unknown` 例外、`extended`、三栏）在 `prompts/daily.md`。
- **我没有飞书**：真实运行需要 webhook；当前流程没有其他通知渠道，需要自行改 `briefing/feishu.py`/publish。
- **能直接用维护者的 key 吗？** 不能；fork/template 不会复制 secrets，也不应索取或共用。请使用自己的 API key、PAT 和飞书机器人。
- **这个仓库只有维护者能用吗？** 仓库公开，任何人都能看/fork/template；但只有维护者（以及被邀请的 collaborator）能直接向本仓库推送/触发使用维护者 secrets 的运行。其他人应创建自己的仓库，按本指南配置。
- **能改模型/供应商吗？** 默认 DeepSeek Anthropic 兼容接口；换供应商需要改代码并验证，不能只换 secret。

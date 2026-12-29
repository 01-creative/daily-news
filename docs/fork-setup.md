# 基于本仓库创建自己的 news 项目

本仓库 `01-creative/daily-news` 是**公开**仓库，但当前只有维护者 `01-creative` 是 collaborator；Actions secrets、发布 PAT、飞书 webhook、`automation-state` 分支、已有报告和 audit 都属于维护者。其他人可以查看、fork 或基于 template 创建**自己的独立仓库**；不能也不需要共用维护者的 secrets。本仓库已开启 **Template repository**（Use this template）。

**公开可见性注意**：公开仓库里的报告、JSON、audit、`automation-state`、Actions 日志以及 `briefing-output`/`briefing-raw` artifacts 对已登录的 GitHub 用户可见/可下载（`briefing-raw` 含原始 prompt 与 agent 事件流，保留 90 天）。**公开仓库的 fork 不能改为私有**；需要私有项目时，请用 **Use this template** 创建新仓库时选 **Private**，或从私有模板开始。不要把不想公开的内容写进报告、提示词、测试或仓库文件。

**许可证注意**：本仓库采用 **MIT + No Capture License (MITNC-1.1)**（source-available，非 OSI 开源；GitHub 显示 Other）。基于它创建的项目、fork、模板仓库和分发物必须保留 `LICENSE`、版权声明与 Section 2（flow-down），不能改成 MIT 或闭源。非 Excluded Party 可以商用；落入 Section 2 的 AI 实验室/受限服务等不能使用/抓取 Work。详情见 [`LICENSE`](../LICENSE) 与 [the-shop/mitnc](https://github.com/the-shop/mitnc)。

> 本指南面向想复制这套自动化的人。若只在本仓库维护，请看 [`README.md`](../README.md) 与 [`operations.md`](operations.md)。

## 0. 先选方式

- **Use this template（推荐）**：GitHub 仓库页 → **Use this template** → **Create a new repository**，创建时可选择 Public/Private。得到独立仓库和当前文件快照，不带本仓库的 forks/stars/PR；按下方清理样例数据、配置 secrets。适合从零开始。
- **Fork**：得到独立 fork，默认保留提交历史、分支和 tag（包括 `automation-state`、历史报告 tag）；GitHub fork 时也提供 **Copy the default branch only** 选项，选了就只复制默认分支（旧分支/tag 不随 fork 保留）。适合想保留历史/提 PR 的人；需要自行删除或重置旧状态与旧 tag。公开仓库的 fork 始终是公开的。
- **都不需要原仓库写权限**：原仓库的 scheduled workflow、secrets、PAT、飞书群不会随 fork/template 复制给新仓库。

## 1. 清理模板/ fork 里的旧数据

模板/ fork 可能带着维护者的报告、audit、长篇解读计划和历史 tag。正式启用前建议：

1. 删除 `ctf-training/周报/*`、`ctf-training/日报/*`、`audit/*` 里的旧报告（如想保留格式样例，保留一份即可；这些会出现在你的新仓库里，不能视为私密）。**注意：删除文件/标签不会改写已有 Git 历史**；template 的初始提交、fork 的旧历史里仍可能保留旧报告/audit。若旧数据敏感，请用 Private template 且不要 fork 公开仓库，或新建空仓库后复制需要的文件。
2. 重置 `content/deep-dive-plan.json`：**直接删除该文件**即可回退到初始种子计划（代码在缺失时生成）；如保留文件，必须保持 `schema_version: 1`、`seeds`、`updated_at` 与空 `topics`/`candidates`/`history` 等合法字段，否则长篇解读会校验失败并跳过。种子在 `briefing/deep_dive.py` 的 `SEEDS` 里也有校验，改种子需要同时改代码。
3. Fork 的话，删除 `automation-state` 分支（或至少清空 `state.json` 的 `failed_reports`），并删除旧的 `report-*` tag，避免新项目继承旧失败状态/旧报告标签。Template 只复制默认分支时不会带旧分支/tag；请以实际克隆结果检查 Branches/Tags。
4. 检查 `ctf-training` 的栏目结构是否保留；如要改栏目/报告路径，需要同步改 `briefing/schemas.py`、`validate.py`、`render.py`、`prompts/`、`tests/` 与发布 allowlist，不能只改配置。

## 2. 配置 GitHub Actions 与权限

1. 新仓库 **Settings → Actions → General**：启用 Actions；如为 fork，还需在 **Actions** 页启用 workflows（fork 的定时 workflow 默认关闭，需要手动启用）。
2. **Workflow permissions** 保持默认/只读即可：工作流显式申请 `contents: read`，tag workflow 单独申请 `contents: write`；发布用 PAT，不依赖默认 `GITHUB_TOKEN` 写 main。
3. **Actions secrets**（Settings → Secrets and variables → Actions；不要写进 issue/PR/日志）：
   - `ANTHROPIC_AUTH_TOKEN`：你的模型 API key。默认上游是 DeepSeek 的 Anthropic 兼容端点 `https://api.deepseek.com/anthropic`，模型名默认 `deepseek-v4-flash`；relay 持有真实 key，sandbox 只拿 dummy key。换其他 Anthropic 兼容服务/模型时，必须改代码并重新验证工具调用，不是现成 secret 开关：上游地址在 **`briefing/sandbox.py` 的 `DEFAULT_UPSTREAM`**（`Sandbox(upstream_base_url=...)` 会把它写入 relay 的 `RELAY_UPSTREAM_BASE_URL`；generate job 目前没有注入该 env，改 `briefing/relay.py` 的默认值不会生效）；模型名由 `briefing/pipeline.py` 的 `BRIEFING_MODEL` 环境变量决定（默认 `deepseek-v4-flash`）。可以在 workflow 的 generate job env 里设置 `BRIEFING_MODEL`，或改 pipeline 默认值；`sandbox.DEFAULT_MODEL` 单独改会被 pipeline 覆盖。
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

> **先关闭自动心跳**：workflow 每 15 分钟运行一次；如果 `enabled=true` 且三个 secrets 已配好、旧报告又已删除，下一轮心跳可能在你手动 dry-run 之前自动选中最新的已到期期次并真实发布。建议首次启用时先把 `config/update.toml` 的 `enabled` 设为 `false`（`dry_run` 与 `force=true` 的手动运行仍可执行），按下面顺序做完再改回 `true`；或者接受让心跳做第一次补齐发布，但此时**不要**再手动跑真实发布，避免重复提交/重复飞书。

1. 设置 `enabled=false`，先只配 `ANTHROPIC_AUTH_TOKEN`（dry-run 不需要 push token/webhook）。在 Actions → **Briefing automation** → **Run workflow**：`dry_run=true, force=true, publish_date=最近一个周六`（日报用最近日期）。这会运行 plan → generate → 校验/渲染并上传 `briefing-output`/`briefing-raw`，**不会**提交 main、不会发飞书、不会写失败状态。
2. 检查 artifacts：`report.md` 是否无字段标签、漏洞是否先交代组件、内容/长度/来源是否满意；不满意就改提示词/配置再干跑。
3. 配置好全部 3 个 secrets 后，手动真实运行：`dry_run=false, force=true, publish_date=同一个周六`（真实运行只能从 `main` 触发；`force=true` 在 `enabled=false` 时仍可执行）。**目标日期必须已到期/已过**，未来日期只能 `dry_run`。
4. 检查结果：Actions 里 plan/generate/publish 是否成功；`main` 是否出现报告/JSON/audit 提交；飞书是否收到（长报告会分片）；必要时看 `briefing-publish` artifact 的 `publish-receipt.json`。`automation-state` 只在**写入或清除失败记录**时创建/使用：首次干净成功通常没有该分支（不存在即视为 `failed_reports` 为空）；若存在，检查 `failed_reports` 是否为空。
5. 以上验证通过后，把 `enabled` 改回 `true` 并提交；之后由每 15 分钟心跳按配置执行。
6. 如果失败：看 run 日志与（若存在）`automation-state` 的失败原因；**生成/发布阶段**失败通常会写 `failed_reports`，自动心跳跳过该期，人工用 `force=true` 重跑；`dry_run` 不写状态。注意 plan/preflight 失败、以及报告已提交后的飞书发送失败**不会**写 `failed_reports`（见 `operations.md` 第 4 节），需按日志/回执处理。

## 5. 以后如何维护

- **开发**：`feat/*` 分支 → PR → CI 全绿 → 独立审查（`APPROVED-BY-REVIEWER <sha> PASS`）→ 合并；报告直推是唯一例外。保护规则和审查流程可按你的团队调整，但建议保留 CI + 审查。
- **改报告栏目/渲染/提示词**：同步更新 `briefing/schemas.py`、`validate.py`、`render.py`、`prompts/`、`tests/`，并跑完整 `pytest -q` 和 `ruff check .`。
- **轮换凭据**：先在 Actions 更新 secret，再撤销旧 key/webhook/PAT；泄露时先撤销，再查 audit/artifacts/提交历史，不要把密钥写进 issue/PR。
- **安全**：secrets 只放 Actions；真实模型 key 只在 relay，agent 只拿 dummy；PAT 只授权本仓库。**公开仓库下**，报告、JSON、audit、`automation-state`、Actions 日志与 `briefing-output`/`briefing-raw` artifacts 对已登录的 GitHub 用户可见/可下载（raw 含原始 prompt/事件，保留 90 天）；**公开 fork 不能改为私有**，需要私密项目请用 Private template。不要把私密内容写进报告/提示词/测试。
- **许可**：本仓库采用 **MIT + No Capture License (MITNC-1.1)**（`LicenseRef-MITNC-1.1`；source-available，非 OSI 开源；GitHub 显示 Other，无担保）。**NC 是 No Capture，不是 NonCommercial**：非 Excluded Party 可以商用、修改、再发布；Section 2 定义的 Excluded Party（满足特定行为的 AI 实验室及其受限服务等）不得使用、抓取、训练、评测 Work。基于本仓库创建的项目/fork/template/分发物**必须保留** `LICENSE`、版权声明、SPDX 标识与 Section 2（flow-down），不能改成 MIT/闭源，也不能向 Excluded Party 转授权；公开 fork 不可改私有，私有 template 仍受该许可约束。完整判定/safe harbor 以 [`LICENSE`](../LICENSE) 和 [上游](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE) 为准。

## 6. 常见问题

- **我只想要日报**：`report_type="daily"`；`weekday` 可省略；日报的规则（EDUSRC/CNVD 标签、`unknown` 例外、`extended`、三栏）在 `prompts/daily.md`。
- **我没有飞书**：真实运行需要 webhook；当前流程没有其他通知渠道，需要自行改 `briefing/feishu.py`/publish。
- **能直接用维护者的 key 吗？** 不能；fork/template 不会复制 secrets，也不应索取或共用。请使用自己的 API key、PAT 和飞书机器人。
- **这个仓库只有维护者能用吗？** 仓库公开，任何人都能看/fork/template；但只有维护者（以及被邀请的 collaborator）能直接向本仓库推送/触发使用维护者 secrets 的运行。其他人应创建自己的仓库，按本指南配置。
- **能改模型/供应商吗？** 默认 DeepSeek Anthropic 兼容接口；换供应商需要改代码并验证，不能只换 secret。
- **能商用吗？** 对非 Excluded Party：可以，MITNC 的 NC 是 No Capture，不是 NonCommercial；但必须保留许可证与 flow-down。商业使用前请自行确认你的主体不落入 Section 2，并咨询法务；来源许可不是法律意见。
- **能改成 MIT 或闭源吗？** 不能。衍生/分发物必须保留 MITNC-1.1 与 Section 2；私有 template 也不能移除许可证条件。若需其他授权，联系版权持有者。

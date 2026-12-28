# 运行与运维手册

本文档对应 2026-12-28 的运行时/发布版本（`briefing.yml`）。配置以 `config/update.toml` 和代码为准。

## 1. 一条龙流程

`briefing.yml` 每 15 分钟跑一次心跳（GitHub Actions `schedule`），每次分三段：

1. **plan**：读取 `config/update.toml`，算出最近一期（或手动指定的 `publish_date`），判断应不应当生成；读取 `automation-state` 分支里的失败记录；输出 `action=generate|skip`。
2. **generate**：在隔离的 Docker 沙箱里运行 Claude Code，只给 `WebSearch`/`WebFetch`/`Bash` 三个工具。模型输出分栏 JSON；程序做校验，必要时打回一次；把最终 Markdown、归档 JSON、脱敏审计写到产物目录。**这个 job 拿不到发布 PAT / 飞书 webhook。**
3. **publish**：在到点后等待（提前模式），用发布 PAT 把产物提交到 `main`，再推飞书；失败时记录到 `automation-state`。**这个 job 不拿模型 key。**

生成失败时，publish job 仍会运行（`if: always()`）并写入失败标记，下一轮心跳不会重复烧 token。报告直推 `main` 不是 PR；开发维护仍走分支 + PR。

## 2. 配置（`config/update.toml`）

```toml
[update]
report_type = "weekly"       # weekly=周报，daily=日报
weekday = "saturday"         # 周报用；monday..sunday 或 周一..周日/周天
time = "06:00"               # 本地发布时间
run_ahead_hours = 0          # 0=到点开始；1..4=提前 X 小时开始，到点再推送
timezone = "Asia/Shanghai"
enabled = true

[experimental]
deep_dive = false            # 长篇解读；当前版本设为 true 会在生成阶段明确报未启用

[limits]
max_tokens = 3000000         # 每期 token 熔断线（输入+输出+工具内容）
```

- 三节及样例中的键目前是必填的；`daily` 模式下 `weekday` 可以省略，其他键仍必填。拼错/未知键会报配置错误。
- `weekday` 对周报必填；`time` 为 24 小时制；`run_ahead_hours` 为 0–4 的整数（受 Actions job 时长约束）；`timezone` 支持 IANA 时区。
- **时间语义**：`publish_at` 是本地计划发布时间；`run_ahead_hours` 是实际经过的小时数；内容窗口是实际 168h（周报）/24h（日报），`window_end = start_at = publish_at - ahead`。DST 时区下，ahead 与窗口按 UTC 瞬时计算；spring-forward 跳过发布时刻会明确报错（不静默挪 1h），fall-back 重复时刻取第一次出现。
- **心跳只负责触发**，到期判断全部由配置计算；改配置提交到 `main` 后下一轮心跳生效，无需改 cron。
- `enabled = false` 时自动运行跳过；手动 `workflow_dispatch` 的 `force`/`dry_run` 仍可显式执行。

### 报告与标签

- 周报：`ctf-training/周报/YYYY-MM-DD.md`、`ctf-training/周报/json/YYYY-MM-DD.json`、`audit/weekly/YYYY-MM-DD/{run.json,tool-calls.jsonl}`
- 日报：`ctf-training/日报/YYYY-MM-DD.md`（及 `json/`）、`audit/daily/YYYY-MM-DD/`
- 快照 tag：每次 `main` 推送（含 PR 合并）由 `tag.yml` 创建 `snapshot-YYYY.MM.DD-<run_number>`（日期按 Asia/Shanghai）。
- 报告 tag：报告直推提交新增报告 Markdown 时创建 `report-weekly-YYYY-MM-DD` / `report-daily-YYYY-MM-DD`。已有标签不覆盖。

## 3. 手动触发与干跑

在 Actions 页面选择 **Briefing automation** → Run workflow，或调用 workflow_dispatch API：

- `dry_run=true`：完整生成/校验/渲染并上传产物，**不提交 main、不推飞书、不写失败状态**。可配合已有报告；会重新生成。
- `force=true`：真实运行时忽略已有报告/失败标记，重新生成并发布。
- `publish_date=YYYY-MM-DD`：指定目标发布日（周报必须落在配置的星期几）；不填则按最近一期。
- 真实（非 dry-run）目标日尚未到 `start_at` 会报错；未来日期测试请用 `dry_run=true`。

示例：

```text
dry_run=true, force=true, publish_date=2026-12-26
```

用于在不改动 `main`、不发飞书的情况下重放一期并检查模型/校验/产物。

## 4. 校验、打回与失败处理

- 模型只输出一个 JSON；程序逐栏目校验（schema、时间窗、来源可追溯、去重/跟进、空栏目、URL/HTML 安全、数量、字数等）。任何主栏目失败会在同一次生成里打回**一次**；仍失败则按失败策略 B：
  - 只要至少一个主栏目有效：发布有效栏目；失败栏目在 Markdown 里显示 `（本期未通过校验，暂缺）`，JSON 里 `status=failed` 并带 `errors`；
  - 全部主栏目失败：不发布，生成 job 失败并记录失败标记。
- 正文总长硬上限 5000 units（渲染后的 Markdown，含栏目名/字段标签/页脚）；sources URL 必须能在本次工具日志里追溯；漏洞条目必须写 `preconditions`；`disputed` 必须有 `status_note`；日报 `first_published="unknown"` 仅在不复用近三天 URL/编号且不是 follow-up 时允许。
- 打回重写：每期只做一次；提示词要求只修错误、不改变已通过栏目的事实。
- 失败记录：`automation-state` 分支 `state.json` 的 `failed_reports[report_id]`，30 天清理；成功后清除。失败标记存在时，自动心跳跳过该期，直到下一期；人工重跑用 `force=true`。
- 生成失败：publish job 写入 `stage=generate` 失败记录；日报/周报不会重试。
- 发布前校验/提交失败：publish job 记录 `stage=publish` 失败记录；同样需 `force=true` 重跑。
- **飞书推送失败（已重试 3 次）**：报告已经提交到 `main`（归档成功），不会自动重试飞书；publish job 会失败，需人工重发。这是当前版本的已知边界。
- **失败位置查看**：Actions run 日志 + `briefing-raw` artifact（90 天，原始事件流/输入）；注意生成失败且检测到密钥形态时会先清理 raw/out 再失败。

## 5. 安全边界

- 真实模型 key 只存在于 relay 容器（`ANTHROPIC_AUTH_TOKEN` 通过 0600 临时 env 文件传入，启动后删除）；agent 容器只有当次随机 dummy token 与 relay 的 Docker DNS 名。
- agent 容器：非 root、read-only rootfs、`--cap-drop ALL`、`no-new-privileges`、pids/memory/cpu 限制、无 host 写挂载，只读挂载单个 prompt 文件；`/tmp`、`/work`、`$HOME` 为 tmpfs。
- 生成 job 只拿模型 key；publish job 只拿 `BRIEFING_PUSH_TOKEN` + `FEISHU_WEBHOOK`；plan job 用 `github.token` 只读状态并读取文件。
- 发布只接受固定四个产物路径（report.md/report.json/audit 两文件）；路径白名单、禁止符号链接、禁止提交未知文件；提交前扫描 `BRIEFING_PUSH_TOKEN`、飞书 webhook 与常见密钥形态。生成产物与 raw 也会扫描 API key。
- 报告直推 `main` 由 PAT 以管理员身份完成（分支保护：0 个必需正式 approval + 必需 `ci` 检查；管理员可绕过）。开发 PR 仍遵循：CI 绿 + 独立 AI 审查评论 `APPROVED-BY-REVIEWER <sha> PASS` 后由 owner 合并；不新增第二个 GitHub 账号。
- 残余风险（有意记录）：容器可联网，因此 agent 可访问公开互联网；不解析 DNS 的私网域名（如 `127.0.0.1.nip.io`）不在 URL 语法校验内；HTML 实体混淆/正文里的 URL 不做解码或 evidence 校验；提示注入无法完全消除，但 agent 无仓库写权限与密钥。需要时在 runner 网络层再加 egress 限制。

## 6. 日志与审计

- 提交到仓库：`audit/<type>/<date>/run.json`（模型/镜像/提示词哈希、每次尝试、校验摘要、长度、token 用量、失败栏目、workflow run）、`tool-calls.jsonl`（每次工具调用的脱敏输入摘要、结果状态/长度/SHA-256；不含完整结果）；最终 `report.json`。
- Actions artifacts（90 天）：`briefing-output`（脱敏产物）、`briefing-raw`（原始 stream-json、prompt、stderr）、`briefing-publish`（发布回执：commit SHA、飞书条数、等待时间）。
- token 用量来自 relay 的 API usage 统计；relay 达到 `max_tokens` 后拒绝新请求（429），当前 in-flight 响应可能略微越线；生成 job 在审计中记录实际用量。

## 7. Secrets 与轮换

仓库 Actions secrets（不要在 issue/PR/日志里写值）：

- `ANTHROPIC_AUTH_TOKEN`：模型 key；只注入 generate job 与 relay 容器。
- `FEISHU_WEBHOOK`：飞书自定义机器人 webhook；只注入 publish job。
- `BRIEFING_PUSH_TOKEN`：owner 账号的 fine-grained PAT（需要 contents write；管理员绕过分支保护）；只注入 publish job/checkout。

轮换：先在 GitHub 设置新 secret，再撤销旧凭据；如果怀疑泄露，先撤销，再检查 `audit`/artifact/提交历史并记录（不写原文）。

## 8. 本地验证

本地单测不依赖 Docker 或网络：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
```

端到端验证在 GitHub Actions：在分支或 `main` 上跑 `workflow_dispatch` 的 `dry_run=true`（建议 `publish_date` 选近期、`force=true`），检查 `briefing-output`/`briefing-raw` 与 run 日志；确认后再真实运行。CI 不跑 Docker/真实模型。

## 9. 当前限制

- **长篇解读（`experimental.deep_dive`）**：本版本只解析开关；设为 `true` 时生成阶段会明确失败，不会静默跳过或额外调用模型。运行时的 plan/agent/render/审计接入在后续 PR 完成前请保持 `false`。
- 预印本/论文边界、`extended` 触发条件、同事件跨栏目重复等由提示词约束，未全部程序化强制。
- `sources` URL 在渲染时按原文输出；提示词要求裸 URL。
- 飞书 20KB 请求体限制已由分片处理（按完整 JSON 字节数切片并带续接标记）；某片最终失败后不会发送后续片。

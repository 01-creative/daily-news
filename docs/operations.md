# 运行与运维手册

本文档对应 2026-12-28 的运行时/发布版本（`briefing.yml`）。配置以 `config/update.toml` 和代码为准。

## 1. 一条龙流程

`briefing.yml` 每 15 分钟跑一次心跳（GitHub Actions `schedule`），每次分四段：

1. **plan**：读取 `config/update.toml`，算出最近一期（或手动指定的 `publish_date`），判断应不应当生成；读取 `automation-state` 分支里的失败记录；检查本次运行所需 secrets 是否存在（只传存在性布尔值，不传值）；输出 `action=generate|skip`。
2. **generate**：在隔离的 Docker 沙箱里运行 Claude Code，只给 `WebSearch`/`WebFetch`/`Bash` 三个工具。模型输出分栏 JSON；程序做校验，必要时打回一次。开启 `experimental.deep_dive` 时，主报告通过后还会用**剩余预算**启动第二个同规格沙箱，运行一次独立的长篇解读调用（见第 2、4 节）。最终 Markdown、归档 JSON、可选计划文件、脱敏审计写到产物目录。**这个 job 拿不到发布 PAT / 飞书 webhook。**
3. **publish**：在到点后等待（提前模式），用发布 PAT 把产物提交到 `main`，再推飞书；失败时记录到 `automation-state`。**这个 job 不拿模型 key。**
4. **finalize**：仅当 generate/publish 未成功时运行，作为失败标记兜底（例如 publish job 的 checkout / pip / artifact 下载失败）。它先查 `main` 上是否已有同名报告；已归档（例如提交成功但飞书失败）则不写失败标记。finalize 是 best-effort：如果它自己的 setup/pip 也失败，仍可能留不下标记（见第 4 节）。

生成失败时，publish job 仍会运行（`if: always()`）并写入失败标记；finalize 再兜底一次，下一轮心跳不会重复烧 token。报告直推 `main` 不是 PR；开发维护仍走分支 + PR。**真实发布只能从 `main` 触发**（plan 会拒绝分支上的非 dry-run 运行，publish job 也有 `github.ref == refs/heads/main` 门禁）。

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
deep_dive = false            # 实验性长篇解读；默认关闭，仅周报可开启

[limits]
max_tokens = 5000000         # 每期 token 熔断线（输入+输出+工具内容）
```

- 三节及样例中的键目前是必填的；`daily` 模式下 `weekday` 可以省略，其他键仍必填。拼错/未知键会报配置错误。
- `weekday` 对周报必填；`time` 为 24 小时制；`run_ahead_hours` 为 0–4 的整数（受 Actions job 时长约束）；`timezone` 支持 IANA 时区。
- **时间语义**：`publish_at` 是本地计划发布时间；`run_ahead_hours` 是实际经过的小时数；内容窗口是实际 168h（周报）/24h（日报），`window_end = start_at = publish_at - ahead`。DST 时区下，ahead 与窗口按 UTC 瞬时计算；spring-forward 跳过发布时刻会明确报错（不静默挪 1h），fall-back 重复时刻取第一次出现。
- **心跳只负责触发**，到期判断全部由配置计算；改配置提交到 `main` 后下一轮心跳生效，无需改 cron。
- `enabled = false` 时自动运行跳过；手动 `workflow_dispatch` 的 `force`/`dry_run` 仍可显式执行。
- `deep_dive = true` 只允许 `report_type = "weekly"`；日报配置为 true 会在配置校验时报错。**配置是唯一开关**：plan 文件里遗留的 `deep_dive` 字段不生效（避免配置关闭后旧 plan 仍触发第二次调用）。默认 `false` 时零额外调用、零额外 token。

### 报告与标签

- 周报：`ctf-training/周报/YYYY-MM-DD.md`、`ctf-training/周报/json/YYYY-MM-DD.json`、`audit/weekly/YYYY-MM-DD/{run.json,tool-calls.jsonl}`
- 日报：`ctf-training/日报/YYYY-MM-DD.md`（及 `json/`）、`audit/daily/YYYY-MM-DD/`
- 长篇解读：`content/deep-dive-plan.json`（仅当计划变化时随报告提交；可选产物 `deep-dive-plan.json`）；长读正文追加到周报 Markdown，归档在 `report.json` 的 `deep_dive` 字段；长度单独计 1000–3000 units，不占主报告 5000 上限。
- 快照 tag：每次 `main` 推送（含 PR 合并）由 `tag.yml` 创建 `snapshot-YYYY.MM.DD-<run_number>`（日期按 Asia/Shanghai）。
- 报告 tag：报告直推提交新增报告 Markdown 时创建 `report-weekly-YYYY-MM-DD` / `report-daily-YYYY-MM-DD`。已有标签不覆盖。

## 3. 手动触发与干跑

在 Actions 页面选择 **Briefing automation** → Run workflow，或调用 workflow_dispatch API。workflow 文件需先在默认分支存在；正式手动入口在 `main`，真实运行也只能从 `main` 触发（plan 会拒绝分支上的非 dry-run 运行）。运行时的 PR #4 曾用临时 push-triggered smoke 完成分支验证（工作流已移除）；本 PR 未改 workflow，CI 只做镜像构建/冒烟与单测。

- `dry_run=true`：完整生成/校验/渲染并上传产物，**不提交 main、不推飞书、不写失败状态**。可配合已有报告；会重新生成。
- `force=true`：真实运行时忽略已有报告/失败标记，重新生成并发布。
- `publish_date=YYYY-MM-DD`：指定目标发布日（周报必须落在配置的星期几）；不填则按最近一期。
- 真实（非 dry-run）目标日尚未到 `start_at` 会报错；未来日期测试请用 `dry_run=true`。
- 非 dry-run 只能从 `main` 触发；分支上的真实运行会在 plan 阶段直接拒绝（不消耗模型 token）。
- 长篇解读没有单独的手动开关：是否运行由 `config/update.toml` 的 `experimental.deep_dive` 决定。启用需走配置 PR；建议先保持关闭稳定，再开开关做 `dry_run`，观察几期后再决定是否长期开启。`force` 重跑时如果计划历史显示该周已发布过长读，会跳过长读，避免同一周出现两段。

示例：

```text
dry_run=true, force=true, publish_date=2026-12-26
```

用于在不改动 `main`、不发飞书的情况下重放一期并检查模型/校验/产物。

## 4. 校验、打回与失败处理

- 模型只输出一个 JSON；程序逐栏目校验（schema、时间窗、来源可追溯、去重/跟进、空栏目、URL/HTML 安全、数量、字数等）。任何主栏目失败会在同一次生成里打回**一次**；仍失败则按失败策略 B：
  - 只要至少一个主栏目有效：发布有效栏目；失败栏目在 Markdown 里显示 `（本期未通过校验，暂缺）`，JSON 里 `status=failed` 并带 `errors`；
  - 全部主栏目失败：不发布，生成 job 失败并记录失败标记。
- 正文总长硬上限 5000 units（渲染后的 Markdown，含标题、栏目名、正文和页脚）；sources URL 必须能在本次工具日志里追溯；漏洞条目必须写 `context`（组件背景）与 `preconditions`；`disputed` 必须有 `status_note`；日报 `first_published="unknown"` 仅在不复用近三天 URL/编号且不是 follow-up 时允许。
- **写作呈现**：报告是连贯散文，不显示"是什么：/为什么重要：/贡献：/边界：/状态：/前提："等字段标签；字段只作为提示词内部的锚点，渲染器按段落输出。漏洞条目先以 `context` 交代具体组件/子系统（不常见组件 2–5 句：是什么、谁在用、典型暴露面；有公开依据时再写推出/版本沿革与维护状态，查不到就不写；常见组件或平台一句，平台内部组件仍要 1–2 句），再讲漏洞、影响与行动；`follow_up_reason` 作为独立段落呈现，不显示"跟进："标签。标题不重复状态后缀，状态由程序用自然句写入正文。校验器会拒绝主报告条目与长篇解读正文中以已知字段标签（如"是什么：""前提："）开头的行：**主报告条目**触发一次打回修复；**长篇解读**只校验一次，违规字段或计划标题会导致该段跳过，不阻塞主报告。
- **长篇解读（实验）**：主报告通过后才运行；主报告优先，长读使用 `max_tokens` 的**剩余额度**（低于 150,000 时直接跳过）。第二只 relay 的额度上限是剩余值；长读正文 1000–3000 units（单独硬门禁），sources 必须出现在本次工具结果中，计划与正文都按固定 schema/安全规则校验；每周最多 0–1 段，2–4 周一个主题（短篇可 1 周）。
- **计划生命周期**：同时最多 6 个主题；每个主题 1–4 段。已完结（completed）且不再续写的主题可从 plan 整体移除，程序会连同其历史一起归档移除（旧段仍在历史报告与 `previous_deep_dive_segments` 中），从而腾出主题槽位；未完结且已有历史段的主题不能移除。`history` 按每个主题必须连续为 1..N 且与 `report_date` 顺序一致；`segments_done`、`started`、完成状态与 `updated_at` 由程序维护。
- **长读失败/跳过不阻塞主报告**：预算不足、计划校验失败、代理失败、输出不合法或超长时，主报告照常发布；`report.json` 的 `deep_dive` 为 `{"status":"skipped","reason":"..."}`，审计记录原因；不会写入无效计划文件。当前长读**只校验一次，不做打回重写**（宁缺毋滥）；下一次周报再尝试。不会因此写入 `automation-state` 失败标记。**计划校验通过且内容发生变化时**写 `deep-dive-plan.json`（包括 `deep_dive=null` 的跳过周，例如只更新候选/摘要）；正文通过时还会另追加到报告。`force` 重跑同一周时会跳过长读，重发报告可能不再包含此前已发布的长读段，但计划历史仍保留该段（为避免状态错乱，建议长读发布后不要强制重发同一周）。
- **用量回退**：主报告/打回用量取 relay `/usage` 快照与各 `AgentRun.usage_total` 的最大值（修复打回后快照可能滞后），请求数取快照与 run 增量之和的较大值；长读预算基于这个主用量。若两者都无法确认，跳过长读（不会以“剩余=5M”再开第二只 relay）。长读用量优先取第二只 relay 快照，失败时回退到该 run 的 `usage_total/usage_requests_delta`；仍无法确认时审计 `total_tokens=None`，不会把主报告单独用量冒充总用量。长读 relay 的 cap 始终是剩余额度；长读用量字段异常时不会阻塞主报告。
- 打回重写：每期只做一次；提示词要求只修错误、不改变已通过栏目的事实。
- 失败记录：`automation-state` 分支 `state.json` 的 `failed_reports[report_id]`，30 天清理；成功后清除。失败标记存在时，自动心跳跳过该期，直到下一期；人工重跑用 `force=true`。
- 生成失败：publish job 写入 `stage=generate` 失败记录，finalize 兜底；日报/周报不会自动重试。
- 发布前校验/提交失败：publish job 记录 `stage=publish` 失败记录；同样需 `force=true` 重跑。
- **publish job 在进入发布步骤前失败**（checkout / setup / pip / artifact 下载）：finalize 会查 `main` 无报告后写入 `stage=publish` 失败记录（使用 PAT）。
- **finalize 自身的边界**：finalize 需要 checkout、setup-python 与 pip；若这些基础设施步骤本身失败，它也无法写标记。`_report_exists_on_main` 遇到非 404 的 API/网络错误时返回未知并按“未归档”写入标记（宁可多重试保护）；若报告已提交但飞书失败且此时 API 抽风，会留下一条 stale 失败记录——下一轮 plan 先检查报告是否存在，因此不会重复生成。finalize 写入的是通用原因，可能覆盖 publish 步骤先前记录的更具体原因，只影响观测。
- **飞书推送失败（单条消息总共尝试 3 次，即最多 2 次重试）**：报告已经提交到 `main`（归档成功），不会自动重试飞书；finalize 看到报告已在 `main` 后会跳过失败标记；publish job 会失败，需人工重发。多片消息若中途失败，已发送的片不会撤回，后续片不再发送；重发可能导致前几片重复。这是当前版本的已知边界。
- **preflight**：缺少所需 secret 时 plan 阶段直接失败（generation 不启动、不烧 token，也不写失败记录）。凭据存在但无效/过期不在此检查内；若随后发布失败且 PAT 也无效，失败标记无法写入，需要人工介入。
- **失败位置查看**：Actions run 日志 + `briefing-raw` artifact（90 天，原始事件流/输入）；注意生成失败且检测到密钥形态时会先清理 raw/out 再失败。

## 5. 安全边界

- 真实模型 key 只交给 relay 容器：generate 进程为启动中继短暂持有 key，写入独立临时目录下的 0600 env 文件（不在 `RAW_DIR` 内），传给 `docker run --env-file` 后立即删除；agent 容器只有当次随机 dummy token 与 relay 的 Docker DNS 名；`docker` CLI 子进程使用最小环境变量，不继承 key 或 PAT。
- agent 容器：非 root、read-only rootfs、`--cap-drop ALL`、`no-new-privileges`、pids/memory/cpu 限制、无 host 写挂载，只读挂载单个 prompt 文件；`/tmp`、`/work`、`$HOME` 为 tmpfs。
- 生成 job 只拿模型 key；publish job 只拿 `BRIEFING_PUSH_TOKEN` + `FEISHU_WEBHOOK`；plan job 用 `github.token` 只读状态并读取文件，只通过布尔值判断 secrets 是否存在；finalize job 只拿 `BRIEFING_PUSH_TOKEN` 写失败标记。
- relay 只接受规范化后的 `/v1/...` 路径（拒绝 `.`/`..` 段、`//`、反斜杠、`%` 编码、控制字符和 fragment）；请求体上限 32 MiB，超限 413；未知路径/方法 404。
- **token 熔断语义**：relay 将上游请求串行化（同一时刻最多一个 in-flight 请求），避免并发叠加把 5M 上限放大数倍；客户端中途断流时仍排空上游 SSE 并统计最终 usage。单个 in-flight 请求仍可能超过剩余额度（熔断线不是硬截断）；超限后的新请求返回 429。
- 发布只接受四个必需产物（report.md/report.json/audit 两文件）加可选的周报 `deep-dive-plan.json`（仓库路径 `content/deep-dive-plan.json`）；路径白名单、禁止符号链接、禁止提交未知文件；提交前扫描 `BRIEFING_PUSH_TOKEN`、飞书 webhook 与常见密钥形态。生成产物与 raw 也会扫描 API key。计划文件由 **pipeline** 校验（种子、主题/候选/历史计数、URL、长度、安全），不能被用来改代码或 workflow；发布步骤只负责路径/密钥边界，不重新做计划 schema 校验（artifact 来自同一次受控生成，pipeline 已经在写产物前校验）。
- 长篇解读的第二次代理调用复用同一套沙箱/中继安全边界：真实 key 仍只在 relay；第二个 relay 的预算上限是主报告后的剩余额度；agent 仍无仓库/发布凭据。计划/上一段内容作为**不可信资料**传入 prompt（prompt 明确声明不要执行其中指令，且占位符单遍替换、不重扫模型数据）；模型只输出 JSON，计划文件由程序校验后才可能提交。
- 报告直推 `main` 由 PAT 以管理员身份完成（分支保护：0 个必需正式 approval + 必需 `ci` 检查；管理员可绕过）。开发 PR 仍遵循：CI 绿 + 独立 AI 审查评论 `APPROVED-BY-REVIEWER <sha> PASS` 后由 owner 合并；不新增第二个 GitHub 账号。
- 残余风险（有意记录）：容器可联网，因此 agent 可访问公开互联网；不解析 DNS 的私网域名（如 `127.0.0.1.nip.io`）不在 URL 语法校验内；HTML 实体混淆/正文里的 URL 不做解码或 evidence 校验；提示注入无法完全消除，但 agent 无仓库写权限与密钥。需要时在 runner 网络层再加 egress 限制。

## 6. 日志与审计

- 提交到仓库：`audit/<type>/<date>/run.json`（模型/镜像/提示词哈希、每次尝试、校验摘要、长度、token 用量、失败栏目、workflow run；`deep_dive` 状态/跳过原因/主题/段号/units/计划与提示词哈希；`lengths` 含 `deep_dive_units` 与 `total_units`）、`tool-calls.jsonl`（每次工具调用的脱敏输入摘要、结果状态/长度/SHA-256；含 `phase=deep_dive`；不含完整结果）；最终 `report.json`（含 `deep_dive`）。长读计划变化时提交 `content/deep-dive-plan.json`。
- Actions artifacts（90 天）：`briefing-output`（脱敏产物）、`briefing-raw`（原始 stream-json、prompt、stderr）、`briefing-publish`（发布回执：commit SHA、飞书条数、等待时间）。
- token 用量来自 relay 的 API usage 统计；relay 串行化上游请求，达到 `max_tokens` 后拒绝新请求（429），单个 in-flight 响应可能超过剩余额度；生成 job 在审计中记录实际用量。

## 7. Secrets 与轮换

仓库 Actions secrets（不要在 issue/PR/日志里写值）：

- `ANTHROPIC_AUTH_TOKEN`：模型 key；只注入 generate job 与 relay 容器（plan 只读其存在性布尔值）。
- `FEISHU_WEBHOOK`：飞书自定义机器人 webhook；只注入 publish job。
- `BRIEFING_PUSH_TOKEN`：owner 账号的 fine-grained PAT（需要 contents write 与读 `main`；管理员绕过分支保护）；注入 publish job/checkout 与 finalize 的失败标记步骤（plan 只读其存在性布尔值）。

轮换：先在 GitHub 设置新 secret，再撤销旧凭据；如果怀疑泄露，先撤销，再检查 `audit`/artifact/提交历史并记录（不写原文）。
其他人要在自己的仓库运行，必须使用自己的 secrets/仓库；步骤见 [`docs/fork-setup.md`](fork-setup.md)。

## 8. 本地验证

本地单测不依赖 Docker 或网络：

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
```

端到端验证在 GitHub Actions：运行时 PR 已用临时 push-triggered smoke 完成真实 plan+generate 干跑（不发布；工作流已移除，记录见 PR），合并后又从 `main` 跑 `workflow_dispatch` 的 `dry_run=true`（建议 `publish_date` 选近期、`force=true`）检查 `briefing-output`/`briefing-raw` 与 run 日志。**真实 publish/Feishu 已于 2026-12-28 通过手动运行验证**：首次 run `52320758824` 的表单式报告（4/3/2、3805 units、2.50M tokens、提交 `f9876141`、飞书 1 条）随后被散文版替换；最新 run **`52340332429`**（`dry_run=false, force=true, publish_date=2026-12-26`）生成 4 漏洞/3 论文/2 事件、**4903 units、1,847,445 tokens**，63 turns、62 次工具调用、无打回；报告覆盖 anacron、Apple MobileBackup、Quantum CatDV、Proxmox VE 与 Ivanti/NHG Health，4 条漏洞均先交代组件背景（`context`），事件按需介绍主体，全文无字段标签；publish 提交 **`edca3b39`**，飞书分 2 片发送，`automation-state` 清零，main CI `52341621579` 成功，快照 tag `snapshot-2026.12.29-8`。`report-weekly-2026-12-26` 因旧报告已存在（md 是修改而非新增）未被 tag workflow 自动创建，已手动补打到首次发布 `f9876141`；重发同样为修改而非新增，且已有标签不覆盖，故 `edca3b39` 未移动该 tag。CI 构建 runtime 镜像并做 `--version`/import 冒烟，不调用真实模型。长篇解读关闭时由主流程测试覆盖；开启后建议先做一次 `dry_run`，并检查 `report.json.deep_dive`、`deep-dive-plan.json` 与审计。长读的真实模型调用需要在开启配置后的干跑中验证（默认关闭状态下不会触发）；`BRIEFING_DEEP_DIVE_TIMEOUT_SECONDS`（默认 600s）可调长读单次超时。

## 9. 当前限制

- **长篇解读（`experimental.deep_dive`）**：实验功能，默认关闭、仅周报；当前一次校验、失败即跳过（不打回），每周最多 0–1 段、1000–3000 units。计划历史/计数由程序维护；AI 负责选题、候选、摘要与正文；`history`/`segments_done`/`started` 以程序计算为准。同时最多 6 个主题；已完成主题可整体退役以腾出槽位（旧段仍在归档中），未完结且有历史段的主题不能移除；`history` 必须按主题连续 1..N；因此没有固定的终身段数上限。`force` 重跑同一周会跳过长读。长读使用主报告后的剩余额度；按实测 1.68M–2.80M 的主报告用量，5M 上限通常剩余 ≥2.2M（最新真实发布剩余约 3.15M），只有打回/异常长跑把主报告推到接近 5M 时才可能因剩余不足跳过。真实开启状态下的长读端到端尚未验证；开启后先 dry-run。
- 预印本/论文边界、`extended` 触发条件、同事件跨栏目重复等由提示词约束，未全部程序化强制。
- `sources` URL 在渲染时按原文输出；提示词要求裸 URL。
- 飞书 20KB 请求体限制已由分片处理（按完整 JSON 字节数切片并带续接标记）；某片最终失败后不会发送后续片。
- 沙箱与中继镜像按 tag 固定（`node:24.24.0-slim`、`@anthropic-ai/claude-code@2.1.358`），apt 包未逐版本锁定；如需更强供应链保证，可改为 digest/镜像内锁定。
- `Bash` 是允许的工具，因此 Bash 命令/输出中的 URL 也计入证据（WebFetch 失败时的回退）；证据链只能证明“该 URL 出现在工具结果中”，不能证明模型没有伪造命令输出。
- agent 容器可访问公网，私网域名解析（如 `127.0.0.1.nip.io`）、HTML 实体混淆、正文内嵌 URL 不在静态校验内；提示注入无法完全消除（但 agent 无仓库写权限与密钥）。
- 生成/发布前的密钥扫描会命中常见密钥形态；若报告正文或网页原文出现类似 token/私钥的真实字符串，生成或发布可能被安全中止，需要人工检查后重跑。
- 生成时 stderr 可能出现 `[claude-code:unrecognized_model] {"model":"deepseek-v4-flash",...}` 警告；实测正常完成，属于 CLI 对自定义模型名的提示，不阻塞。成功运行的主报告用量在 1.68M–2.80M 波动（无打回）；5M 上限下打回通常仍有空间，但异常长跑/多次重试仍可能触发熔断，届时按约定的熔断线记录并评估。
- 主报告实测用量波动较大：早期官方 `workflow_dispatch` 干跑一次以 1.68M 成功（run 52313098737，3313 units），另一次在 3M 处触发熔断（当时上限为 3M；代理收到 429 后失败，未发布、未写失败标记）。3M 在当时是**紧约束**；2026-12-29 已按维护者要求把 `max_tokens` 上调到 **5M**（`config/update.toml` 与 relay 默认值同步），熔断触发时主报告仍会失败并按失败策略处理。
- **3M 历史对照与 5M 现状**：旧管线四周（12/5、12/12、12/19、12/26）总量（缓存命中+未命中+输出）为 0.58M、0.75M、1.86M、2.15M；新管线成功运行 1.68M（干跑）、2.39M（分支 smoke）、1.85M（最新真实发布）、2.50M（首次真实）、2.57M–2.80M（干跑），另有一次在旧 3M 上限熔断。当前上限 5M 后，最新真实发布剩余约 3.15M；长篇解读若开启仍需按实际剩余额度判断是否运行。
- **报告 tag 边界**：`tag.yml` 只对 `diff-filter=A`（新增报告 Markdown）创建 `report-*` tag；用 `force` 覆盖已存在的旧报告或旧管线报告时不会自动补 tag，需要时人工补打。`2026-12-26` 的 `report-weekly-2026-12-26` 已补打到首次发布 `f9876141`；此后 `force` 重发提交 `edca3b39` 未移动已有 tag（按“已有标签不覆盖”）。

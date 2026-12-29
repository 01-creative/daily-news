# Changelog

## Unreleased

### Added

- **2026-12-28** — 内容管线核心：`briefing/` 下的配置/调度、周报/日报 JSON Schema、逐栏目校验（来源可追溯、时间窗、去重与跟进、空栏目、HTML/危险链接、数量/长度）、确定性渲染，以及 `briefing/prompts/` 的周报/日报提示词；新增 `config/update.toml` 与对应测试。为什么：把"可校验、可打回、可复盘"从提示词约束变成程序约束，并为部分发布提供逐栏目结果。
- **2026-12-28** — `requirements.txt` 固定运行时依赖（jsonschema/requests/tzdata）；`requirements-dev.txt` 复用运行时依赖。为什么：本地与 CI 依赖一致、时区数据可复现。
- **2026-12-28** — 沙箱运行时与发布：Docker 隔离的 Claude Code 运行（仅 WebSearch/WebFetch/Bash、无仓库/密钥挂载）、本地 relay（key 隔离 + 3M token 熔断/usage）、逐栏目校验 + 一次打回 + 5000 units 硬门禁、确定性渲染与脱敏审计；`state.py`/`feishu.py`/`secret_scan.py`/`publish.py` 实现失败状态、飞书分片推送、密钥扫描、受控路径提交与发布回执；`briefing.yml` 用 15 分钟心跳 + plan/generate/publish 三 job 完成自动发布。为什么：把上一阶段的核心模块变成可运行、可熔断、可审计的自动化。
- **2026-12-28** — 运行文档 `docs/operations.md`、README 更新；`briefing/sandbox/Dockerfile`、`.dockerignore`、`package.json`/`package-lock.json`（固定 `@anthropic-ai/claude-code@2.1.358`）；`PyYAML` 仅作为开发依赖用于 workflow 策略测试。

### Changed

- **2026-12-28** — 建立治理基线：默认分支迁移为 `main`，增加 CI、快照 tag 工作流、PR 模板、Dependabot 与仓库规则；移除旧的直推 `main` 周报 workflow，等待新管线切换。为什么：旧的自动化没有校验且给代理 shell/密钥权限，需要先把变更入口和资产生命周期管住。
- **2026-12-28** — 移除旧版 `scripts/daily-briefing/` 脚本、旧提示词及旧字数测试，内容生成改由新核心模块与新提示词承担；`pytest` 通过 `pyproject.toml` 的 `pythonpath=["."]` 导入 `briefing`。为什么：避免两套计数/提示词口径并存。
- **2026-12-28** — `tag.yml` 在快照 tag 之外，为报告直推提交新增 `report-weekly-YYYY-MM-DD` / `report-daily-YYYY-MM-DD` 标签；`briefing.yml` 固定所有 Actions SHA、artifact 保留 90 天、生成与发布 job 的 secrets 分离。为什么：发布可追溯、密钥不进入 agent 运行环境。
- **2026-12-28** — CI 增加 runtime 镜像构建与只读冒烟（`docker build` + 镜像内 Claude Code 版本/模块导入），使 Dockerfile/固定版本问题在 PR 阶段暴露；不调用模型、不接触 secrets。
- **2026-12-28** — 按独立审查加固：中继只转发规范化 `/v1/...` 路径、请求体 32 MiB 上限、上游串行化与客户端中断后继续排空 SSE 计数；发布前先校验产物、缺失配置/超时/意外 git 错误也写失败标记；pipeline 修复日报可选字段（summary/extended）被初稿脏值覆盖的问题；workflow 增加 secrets 存在性 preflight、publish-setup 失败的 finalize 兜底与真实运行仅 main；解析器不再按 U+2028/U+2029 拆行；真实 key 临时文件移出 raw artifact 目录。
- **2026-12-28** — 实验性长篇解读接入：`experimental.deep_dive=true`（仅周报）时，在主报告通过后用剩余 token 预算启动第二次独立代理，每周最多 0–1 段、每段 1000–3000 units（独立门禁）；新增 `briefing/deep_dive.py`、`prompts/deep_dive.md`、种子计划 `content/deep-dive-plan.json`（cairn/artex/REA/artexPOT）；程序校验并维护 `history/segments_done/status`，AI 负责选题、候选与正文；长读计划变化时作为可选产物 `deep-dive-plan.json` 随报告提交到 `content/deep-dive-plan.json`。失败/预算不足/校验不通过只跳过长读并在 JSON/审计记录原因，不阻塞主报告。为什么：在默认关闭、宁缺毋滥的前提下，把可连载的深度内容接入现有安全边界与审计。
- **2026-12-28** — `render_deep_dive` 在周报正文后、页脚前追加长篇解读；发布 allowlist 扩展为“四个必需产物 + 可选周报计划文件”；日报配置开启 `deep_dive` 直接报配置错误。默认配置保持 `false`。
- **2026-12-28** — 按独立审查收紧长篇解读：配置是唯一开关（陈旧 plan 标记不再触发/阻塞）；主报告与打回用量以快照和 run 记录取最新，无法确认时跳过长读，长读用量失败也回退或标未知；计划历史按主题必须连续 1..N、目标段数不小于已发布段数，已完成主题可整体退役以腾出 6 个主题槽位；prompt 占位符单遍替换并把计划/历史声明为不可信资料；日报渲染忽略 deep_dive；发布只信任 pipeline 的计划校验（文档明确边界）。
- **2026-12-28** — 首次手动真实闭环验证（run `52320758824`，`dry_run=false`）：生成 4 漏洞/3 论文/2 事件、3805 units、2,497,832 tokens，无打回；提交 `f9876141` 到 `main`，飞书发送 1 条，`automation-state` 清零；`report-weekly-2026-12-26` 因 12-26 旧报告 md 是修改非新增而未自动打 tag，已手动补打。3M 对照旧四周（0.58M–2.15M）与新三次成功（1.68M–2.50M）：对主报告够用但余量约 0.5M，暂不调整上限。
- **2026-12-28** — 按读者反馈重做报告呈现与提示词：渲染器不再输出"是什么：/为什么重要：/贡献：/边界：/状态：/前提/不受影响：/发生了什么：/跟进："等字段标签，而是标题+连贯段落（标题、状态与前提、跟进都自然成句/独立段）；新增必填 `context` 组件背景字段，漏洞条目先交代具体组件/子系统是什么、谁在用、典型暴露面；有公开依据时再写推出/版本沿革与维护状态，查不到就不写，不编造（不常见组件 2–5 句，常见组件或平台一句，平台内部组件 1–2 句）；事件主体若是小众项目/产品也需先介绍。提示词恢复旧版"资深主编+情报分析师"的编辑立场、信息密度/不凑数/宁短勿长原则和研究流程，并明确面向专业研究者的行文要求、禁止表单化、KEV/厂商公告覆盖检查与 5000 units 联合取舍；校验器新增对主报告条目与长篇解读正文的字段标签前缀拒绝。同步更新 schema/校验/提示词/渲染/测试/文档。原因：真实 2026-12-26 报告被读者指出像填表、且不了解漏洞组件而无法建立阅读兴趣。
- **2026-12-28** — 散文版报告真实闭环重发（run `52340332429`，`dry_run=false, force=true, publish_date=2026-12-26`）：4 漏洞（Debian anacron、Apple MobileBackup、Quantum CatDV、Proxmox VE）/3 论文/2 事件（Ivanti、NHG Health），4903 units，1,847,445 tokens，63 turns、62 工具调用、无打回；提交 `edca3b39` 覆盖 2026-12-26，飞书分 2 片发送，状态清零，main CI `52341621579` 成功，快照 `snapshot-2026.12.29-8`。报告已无字段标签；4 条漏洞均以组件背景（`context`）开篇，事件按需交代主体（本期 Ivanti/NHG Health 非小众主体，未单列背景段）；`report-weekly-2026-12-26` 仍指向首次发布 `f9876141`（重发为修改而非新增，tag workflow 只对新增报告打 tag；已有标签不覆盖、未随重发移动）。3M 用量：最新真实运行 1.85M，干跑/真实成功区间 1.68M–2.80M，另有一次 3M 熔断；上限保持 3M。
- **2026-12-29** — 按维护者要求将每期 token 熔断从 3M 上调到 **5M**：`config/update.toml` 与 `briefing/relay.py` 的默认值同步改为 5,000,000（历史 3M 运行/熔断仅保留为记录；实测成功区间 1.68M–2.80M，5M 后余量更充足）。同时补充**外部复用指南**：开启 Template repository、新增 `LICENSE`（MIT）与 `docs/fork-setup.md`，说明公开可见但仅维护者可写的现状、Use this template/fork 步骤、3 个 Actions secrets（模型 key、发布 PAT、飞书 webhook）、分支保护/首次 dry-run/真实运行/清理旧数据/费用与安全边界；README 增加入口。为什么：让其他人能基于本仓库创建独立的 news 项目，而不是共用维护者的 secrets/仓库。
- **2026-12-29** — 许可证从 MIT 切换为 **MIT + No Capture License (MITNC-1.1)**（`LicenseRef-MITNC-1.1`，source-available、非 OSI 开源，Copyright 2026 01-creative；上游 [the-shop/mitnc v1.1](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)）。README 增加许可证说明与 badge；`docs/fork-setup.md` 明确：NC 是 No Capture 不是 NonCommercial，非 Excluded Party 可商用，衍生/分发必须保留 LICENSE/版权/SPDX/Section 2、不能改 MIT/闭源；`package.json` 标为 `SEE LICENSE IN LICENSE`。此前以 MIT 发布的副本仍适用其当时条款；如需要冻结的 MITNC-1.0（No Claude）或非商用条款再调整。

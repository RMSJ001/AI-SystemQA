# 3B AI System · 更新日志

版本号遵循语义化版本 `MAJOR.MINOR.PATCH`。**从 1.2.0 起纳入正式版本管理**；
此前 v0.1 ~ v1.1 是开发期迭代标记（见 `.workbuddy/memory/2026-11-06.md`），
没有独立发布包、版本号也未写进代码，故不逐条追溯。

单一真源是根目录 `version.json`；`build.json` 由 `tools/build_release.ps1`
在打包时注入。代码中不再允许出现第二份版本字面量。

---

## [1.2.0 增量 · 账本功能规范化（单文档）] - 2026-11-10 16:30（非正式发版）

> 仍是 `1.2.0` 目录内的代码层增量同步，未递增版本号。
> 改了 `.py`，VM 侧升级后**必须重启控制台**。本节取代第 11/12/13 节关于
> 「大报告 / 双写 / 每人档案」的描述。

### 变更
- 账本功能主目录统一为 `D:\Obsdian Vault\WechatBot-KB\Rule`，由包根
  `view_emotion.path` 一行配置；手动 bat、触发词刷新、能力包实时写入共用它。
- 只维护**一份** `情绪值账本.md`：frontmatter（`name: 情绪报告`）+
  `## 1. 每人汇总（按累计值降序）` 两列表（用户 / 累计负面情绪值），
  全量原子重写，每笔有效账后由 `ledger_doc.py` 实时更新。
- 删除：每人档案（档位分账 + 30 条流水）、`_情绪值账本.md` TABLE 标记块、
  `野生系统-User.md` 快照注入、5 节大报告 `情绪值报告.md`、包根双写。
  `野生系统-User.md` 回归「写 User 习惯」用途，代码不再碰它。
- 新增 `bots/<bot_id>/emotion_ledger/ledger_doc.py` 作为**唯一渲染器**；
  `handler.py::_sync_vault()` 改为只调它；`view_emotion.py` 改为薄封装；
  `report_refresh.py` 保留触发词手动刷新（幂等重写同一份文档）。
- `查看情绪值.bat` 改为打开主目录里的 `情绪值账本.md`；内部用 `VAULT_DIR`
  展开路径，规避 cmd 把 `%3B_VAULT_PATH%` 误解析成 `%3` 参数。
- 平台核心（`app/bot/runtime.py`、`capabilities.py`）依旧零改动。

### 同步范围
`bots/.../emotion_ledger/{handler.py,ledger_doc.py,report_refresh.py,
report_triggers.yaml}`、`view_emotion.py`、`view_emotion.path`、`查看情绪值.bat`、
`tests/{test_emotion_ledger.py,test_emotion_report.py}`、`CHANGELOG.md`、
`升级说明.md` 第 14 节；`upgrade-files.json` 全量重算并重新打包。

---

## [1.2.0 增量 · 触发词自动刷新情绪值报告] - 2026-11-10（非正式发版）

> 仍是 `1.2.0` 目录内的代码层增量同步，未递增版本号。
> 改了 `.py`，VM 侧升级后**必须重启控制台**才会加载新的能力包模块。

### 变更
- 群里发 `/status`、`报数` 等触发词，机器人真实回复后自动刷新 `情绪值报告.md`，
  不再需要手动双击 `查看情绪值.bat`；报告仍同时写 Obsidian 仓库根与包根。
- 新增能力包模块 `bots/<bot_id>/emotion_ledger/report_refresh.py` 与
  `report_triggers.yaml`：挂在已有的 `bot.replied` 事件上，**平台核心零改动**；
  删掉这两个文件即完全停用。命中触发词后后台起一次 `view_emotion.py`，
  不弹窗、不开记事本，失败只记日志，不影响回复与记账。
- `handler.py` 在「记账 → vault 投影」之后才调用刷新，保证报告包含本轮数据；
  控制台「生成回复预览」(`send=False`) 不会触发。
- 新增包根 `view_emotion.path`（一行 Obsidian 仓库根路径）作为**单一真源**：
  手动 bat 与自动刷新都读它，避免两处路径分叉；`查看情绪值.bat` 改为
  用 `for /f` 读该文件，文件缺失时才回退到内置默认路径。
- `report_triggers.yaml` 可热改：`triggers` / `debounce_seconds`（默认 3 秒防抖） /
  `refresh_after_entry`（默认 false，改 true 则每笔新账也刷新）/ `enabled` /
  `vault_override` / `report_override`，下一轮事件生效，不用重启。
- 新增 `tests/test_emotion_report.py`（含用 `3B_E2E_RUNTIME=1` 开启的
  真实子进程端到端验证）。

### 同步范围
`bots/.../emotion_ledger/{handler.py,report_refresh.py,report_triggers.yaml}`、
`查看情绪值.bat`、`view_emotion.path`、`tests/test_emotion_report.py`、
`CHANGELOG.md`、`升级说明.md` 第 13 节；`upgrade-files.json` 全量重算并重新打包。
发布包 `MANIFEST.sha256` 只重算 `CHANGELOG.md` 一条
（`bots/` 与查看器类文件属受保护/附加文件，本来就不收录）。

---

## [1.2.0 增量 · 试算显示回复结果] - 2026-11-09（非正式发版）

> 与上一次一样，是已分发目录内的**代码层增量同步**，版本号仍为 `1.2.0`，
> 未重新完整打包。VM 侧改的是 `.py`，必须**重启控制台**才会生效（vault 的 md 才是热重载）。

### 变更
- 「Chat Bot Rule › 群消息列表 › 回复判定试算」顶部新增**回复结果**卡片：
  直接给出「将回复 / 将忽略」，以及这条消息最终发出去的内容。
- 命中 Rule 的 `## 固定回复` 时显示回复原文（字节级一致，不调模型、不检索记忆）；
  未命中则标注「由模型生成」，可按需点「生成回复预览」跑一次完整链路
  （只预览，不发送到微信、不触发能力包；会写入临时 / 短期记忆）。
- 固定回复在真实链路里**绕过门禁与概率**：即使判定链结论是「忽略」，卡片也标为
  「将回复」并给出黄色提示，避免试算结论与真机表现不一致。
- 后端 `POST /api/chat/groups/decide` 新增 `reply_preview` / `reply_rules`；
  只读该群「回复规则」的 `## 固定回复`（触发规则仅管门禁），整块 / 逐行 /
  去掉「昵称：」前缀 / 剥离 @ 后都参与匹配，同一篇 Rule 只读一次盘。

### 同步范围
`app/console/app.py`、`tests/test_multi_rule.py`、`CHANGELOG.md`；
发布包 `MANIFEST.sha256` 重算受影响条目；升级包 payload 同步并重新打包。

---

## [1.2.0 增量 · 多选 Rule] - 2026-11-09（非正式发版）

> 与上一次一样，目录名与 `version.json` 仍为 `1.2.0`，这是已分发目录内的
> **代码层增量同步**，未重新完整打包、未递增版本号。VM 侧需重启控制台加载新 `.py`。

### 变更
- 用户列表 / 群消息列表的「回复规则」、群消息列表的「触发规则」均可勾选多篇。
- 真源为 `rules` / `rule_triggers` 列表；单数字段 `rule` / `rule_trigger` 保留第一篇
  作兼容镜像，v1.2 旧配置（只有单值字符串）读取时自动派生，**无需迁移数据**。
- 多篇回复规则按选择顺序注入 system prompt，需同时满足、冲突以靠后一篇为准；
  `## 固定回复` 跨多篇合并，先出现的规则优先命中。
- 多篇触发规则的 keywords 合并成一个去重词表，任一命中即开门；日志显示全部文档名；
  试算 API 新增 `rule_triggers` 与 `rule_docs` 逐篇明细。
- 控制台弹窗两处 Rule 改为勾选卡片（全选 / 清空），列表用「、」连接展示多篇。

### 两个 Rule 下拉不是重复项
`rule` 决定「说什么」（进模型 prompt），`rule_trigger` 决定「要不要开口」
（门禁只读该文档的 keywords / `## 触发词` 段）。两者保留，仅把标签改清晰：
「回复规则（可多选）」/「触发规则（门禁判定 · 可多选）」。

### 同步范围
`app/bot/{user_profiles,group_profiles,router,prompt_builder,runtime}.py`、
`app/console/app.py`、`tests/test_multi_rule.py`、`CHANGELOG.md`；
发布包 `MANIFEST.sha256` 重算受影响的 7 条；升级包 payload 的
`app/bot/runtime.py` 一并同步并重新打包，避免旧升级包把多选功能静默回退。

---

## [1.2.0 补丁同步] - 2026-11-08 · build 20261108-173844（非正式发版）

> 本次是**已分发目录内的增量同步**：目录名与 `version.json` 仍为 `1.2.0`，
> 仅 `build.json` 构建号更新，便于在 VM 上用 `/api/version` 一眼区分新旧包。
> 正式对外发版请按 `DEPLOY.md` 7.2 递增版本号并重新完整打包。

### 变更
- `app/bot/runtime.py`：回复 / 忽略事件追加 `｜判定：<原因>`；群表内会话被
  适配器上报成私聊时发 `warn` 事件，让「设了 50% 却每次都回」可直接定位。
- 新增包根 `diagnose_reply.py`（源码树为 `tools/diagnose_reply.py`）：只读自检，
  一次输出磁盘生效配置、会话类型判定、两种分支判定、20 条掷点分布、
  100% 通道对照、以及本机 `:8080` 的版本与配置路径。
- `config/chat_groups.yaml`：`accept_all: true`，源码树与发布包两份对齐。
- `vault/WechatBot-KB/Rule/野生系统-Rule.md`：补 `keywords` 触发词
  （vault 属数据层，不在 `MANIFEST.sha256` 校验范围内）。
- `tools/build_release.ps1`：后续发版自动带上 `diagnose_reply.py` 并纳入校验清单。
- `version.json` 的 `replaced_on_upgrade` 补入 `diagnose_reply.py` 与
  `requirements.txt`，使同版本 `upgrade` 也能刷新全部代码层文件。
- `DEPLOY.md` / `README-deploy.md`：第 9 节新增回复率自检入口与排障指引。

### 修复
- `MANIFEST.sha256` 改用 **UTF-8（无 BOM）** 写入，`3bctl.ps1` 同步按 UTF-8 读取：
  原先 `-Encoding ASCII` 把 `runtime/wechat/` 下 4 个非 ASCII 文件名写成 `?`，
  导致 `verify` 恒报 4 个 MISSING。本次按文件哈希还原真实文件名。

### 校验
- `MANIFEST.sha256` 更新受影响条目并新增 `diagnose_reply.py`，`3bctl verify` 通过。
- `config/settings.yaml` 保持发布包专用的相对路径版本，未被源码树配置覆盖。

---

## [1.2.0] - 2026-11-08 · Portable（离线可移植版）

### 新增
- **离线发布包**：`tools/build_release.ps1` 一键产出自包含 Windows x64 目录，
  内嵌两套 Python 运行时（控制台 3.13 / 适配器 3.12），目标机器无需安装
  WorkBuddy、无需安装 Python、无需 `pip install`。
- **路径可移植层** `app/paths.py`：配置里的相对路径一律相对**包根**解析
  （不再依赖启动时的 cwd）；绝对路径原样使用，因此开发机旧配置无需改动。
  支持 `3B_ROOT` / `3B_*` 环境变量覆盖。
- **版本体系**：`version.json`（版本真源）、`app/version.py`、
  `/api/version`、`/api/version/compatibility`、`/health` 带版本与构建号、
  `build.json`（打包期注入）、`MANIFEST.sha256`（代码 + 运行时哈希清单）。
- **运维 CLI** `3bctl.ps1`：`install / start / stop / restart / status /
  version / verify / backup / upgrade / rollback`，配 `start.bat` / `stop.bat` / `install.bat`。
- **升级与回滚**：升级只替换代码层（app/adapter/runtime/脚本），
  `.env`、`config/`、`data/`、`vault/` 列为 `protected_paths` 永不覆盖；
  升级前自动全量备份，`rollback` 可一键回退代码层，`-WithData` 连数据一起回退。
- **可移植配置**：发布包 `config/settings.yaml` 用相对路径
  `runtime/wechat`、`vault/WechatBot-KB`；同时生成 `settings.default.yaml` 作为出厂基线。
- `requirements.lock.txt` 锁定控制台侧全部依赖版本。
- `.gitignore`、`DEPLOY.md`（部署与版本管理手册）。

### 变更
- `app/bot/runtime.py`：适配器 workdir / python / script 统一走路径解析；
  回连地址从 `settings.yaml` 的 `app.host:app.port` 计算（含 `3B_HOST/3B_PORT`），
  不再写死 `http://127.0.0.1:8080`。
- `app/memory/*`、`app/core/db.py`、`app/models/usage.py`：
  数据/记忆路径改为包根相对解析，避免换目录后数据分裂。
- `app/console/app.py`：迁移默认路径与前端占位改为包内相对路径；
  Obsidian 端点占位与 `settings.yaml` 对齐为 `27122`。
- `app/main.py`：`3B_HOST` / `3B_PORT` 可覆盖监听地址，便于并行验证与换端口部署。
- 发布包内剔除旧平台 `bot.py` / `start.bat` 等入口，避免误启动第二个机器人。

### 修复
- `tests/test_obsidian_memory.py:449`：更新 @ 判定写死 100% 之后遗留的旧断言
  （`accept_all` 下 @ 仍会检测、会剥离前缀、会 bypass 概率），全量 9 个测试恢复全绿。

### 已知边界（不是本次解决范围）
- 目标机器仍需：已登录的微信桌面客户端、Obsidian + Local REST API 插件、外网 LLM 接口。
- `wechatauto` 是 UI 自动化，**锁屏 / RDP 断开导致会话不可用**时收发会停；
  离线包不改这一行为，需保证目标会话常亮不锁（见 `DEPLOY.md` 第 8 节）。
- Obsidian 服务不可用时控制台与模型仍工作，长期记忆读写会 fail-closed 降级。

---

## [1.1.0 及更早] - 开发期

重构骨架、Memory System（Obsidian 唯一真源）、Chat Bot Rule 三张路由表、
群聊判定链、消息合并、Token 用量、@ 判定写死 100%、保持唤醒线程等。
无发布包，无版本号文件，配置使用开发机绝对路径。

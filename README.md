# 3B AI 系统（重构骨架）

把原来 `127.0.0.1:5000` 的 WeChatBot 单体（配置 UI + 机器人耦合）重构为**模块化、可插拔、配置驱动**的轻量框架。

## 四大块 + 共享底座

```
总控台 Console ── 唯一对外 Web 入口：状态 / 配置 / 记忆 / Obsidian 状态
   │
Chat Bot Rule ── 一级菜单，含 4 个二级页：
   │   ├─ 机器人列表  机器人名字（微信昵称）-> 应用程序 / Soul / 默认习惯 User（config/chat_robots.yaml）
   │   ├─ 用户列表    (所属机器人, 昵称) -> Soul / User / Rule / 备注 的绑定表（下拉候选来自 vault）
   │   ├─ 群消息列表  (所属机器人, 群名称) -> 同上绑定 + 按群回复概率策略（照搬 127.0.0.1:5000）
   │   └─ Rule 管理   回复规则知识库 MD 文档库（vault 根级 Rule/，新增/编辑/改名/删除）
   │
Memory System ── 一级菜单，含 4 个二级页：
   │   ├─ Soul        Soul 人格设定 MD 文档库（3B-Memory/Soul，新增/编辑/改名/删除）
   │   ├─ Users       Users 机器人习惯 MD 文档库（3B-Memory/Users，同上）
   │   ├─ 核心记忆    Permanent memory/<bot_id>/ 下的笔记（可按机器人筛选）
   │   └─ 临时记忆    Temporary memory/<bot_id>/ 下的流水（可按机器人筛选）
   │
设置 ────────── 一级菜单，含 2 个二级页：Chat 模型配置、Obsidian 链接状态
   │
共享底座 Core ── 配置中心 / 日志 / 事件总线 / 数据访问 / 插件机制
```

## Chat Bot Rule：机器人列表、用户列表与回复规则

vault 根目录下两处数据：

```
WechatBot-KB/
├── Rule/                      回复规则知识库（vault 根级，走 MCP，人工维护）
│   └── <名称>.md              一篇 MD = 一份规则，正文里写回复限定条件
└── 3B-Memory/
    ├── Soul/<名称>.md         人格设定（共享，frontmatter bots 决定可见机器人）
    ├── Users/<名称>.md        机器人习惯（共享，同上）
    ├── Permanent memory/      核心记忆（顶层索引 _index.md）
    │   └── <bot_id>/          每个机器人一层目录
    │       ├── _robot.md       身份卡：中文昵称 / 应用程序 / 目录 id
    │       ├── _index.md       该机器人自己的 MOC
    │       └── <会话>__<Soul>/ 一条记忆一篇 .md
    └── Temporary memory/      临时记忆流水
        └── <bot_id>/          每个机器人一层目录
            └── <会话>__<Soul>_log.md
```

> 目录层级按需求确认：**机器人目录在 `Permanent memory/` 与 `Temporary memory/` 下面**，
> 不是把「机器人」提到 `3B-Memory/` 下与两个记忆目录平级。目录名用稳定的 ASCII `bot_id`，
> 中文昵称记在 `_robot.md`，微信改名不会让记忆失联。不带 `<bot_id>` 的顶层路径是迁移前
> 的 legacy 布局：读时双查（新优先、legacy 兜底），写只写新路径。

- **机器人列表**：一行 = 一个机器人实例，字段为「机器人名字 / 应用程序 / Soul / 默认习惯 User」。
  **机器人名字**填它在消息平台里显示的昵称（例如微信昵称 `我的助手`，群消息被 @ 时用它匹配），
  与用户列表里的「昵称」（人类用户）不是一回事；**应用程序**当前只做微信
  （`APPS = {"wechat": "微信"}`，下拉由 `/api/chat/robots` 下发，以后加平台只改后端常量）；
  **Soul** 是默认人格，**默认习惯 User** 是该机器人自己的行为约定（不是对端用户画像），
  两个下拉候选实时来自 `3B-Memory/Soul/` 与 `3B-Memory/Users/`；用户 / 群列表行上的 `user`
  是「面对这个会话时的习惯覆盖」，优先级高于机器人默认值。表存 `config/chat_robots.yaml`，
  支持新增 / 编辑 / 删除，名字唯一、按内部 id 定位（改名不丢配置、不改记忆目录名）。
  `id` 同时是 `Permanent memory/<id>/` 与 `Temporary memory/<id>/` 的目录名。
  登记的机器人会**自动并入** Soul / Users / Rule 的「机器人筛选」下拉与编辑弹窗的绑定标签
  （`/api/memory/robots`、`/api/memory/docs` 的 `robots` 字段，按 id 去重），无需再手写 id。

  > 两套绑定的方向不同：这里选的 Soul 是「机器人默认用哪个人格」；文档 frontmatter 的 `bots`
  > 是「这篇文档对哪些机器人可见」。两者当前都只做配置，尚未注入 ChatEngine 的 prompt。
- **Rule 管理**：与 Soul / Users 共用 `EntityDocs` 一套 CRUD（中文文件名、单行 flow frontmatter、
  fail-closed 仓库身份校验、改名=先写新再删旧）。正文写「该说什么 / 不该说什么 / 语气与格式」等约束。
  frontmatter 的 `bots` 可把规则限定给指定机器人，留空 = 全局通用。
- **用户列表**：一行 = 一个昵称对应的 `Soul / User / Rule` 引用 + **所属机器人** + 备注。三个设定字段
  都是**下拉框**，候选实时由 `/api/chat/users` 从三个真源目录的 MD 文件名拉取（不编造、不留自由输入）；
  留空 = 未指定；若引用的文档后来被删，编辑时会显示「（失效引用）」并保留原值，不会悄悄丢失。
  **所属机器人**存稳定 `bot_id`，留空 = 全局通用（兼容旧数据）；唯一键改成 `(robot, 昵称)`，
  因此同一个昵称可以给两个微信各配一行。绑定表存 `config/chat_users.yaml`，按内部 id 定位（改名不丢绑定）。
- **群消息列表**：与用户列表同构，只把「昵称」换成「群名称」，同样带「所属机器人」；额外携带**按群**
  的回复策略字段，存 `config/chat_groups.yaml`。两张表共用 `RouteTable` 底座（原子写 / 组合唯一 / 按 id 定位）。
- 运行时取用入口：`RobotProfiles.resolve(name)` / `RobotProfiles.by_id(id)` /
  `UserProfiles.resolve(nickname, robot)` / `GroupProfiles.resolve(group_name, robot)` +
  `EntityDocs.for_bot(kind, bot)` / `EntityDocs.get(kind, name)`。
  Soul / User / Rule 正文由 `app/bot/prompt_builder.py` 注入回复 prompt（见「Start Bot」一节），
  Rule 里另可写 `## 固定回复` 走确定性直返。

> 设计判断：三张表都是路由配置（不是给人读的知识笔记），放本地 YAML 更轻、Obsidian 未启动时也能维护；
> 设定内容本身仍以 Obsidian 为唯一真源。

### 群消息列表 · 照搬「群聊回复概率」（触发条件改用 Rule 规则）

移植自 `127.0.0.1:5000`（`wechatbot-new-offline`）`bot.py` 约 1685~1755 行的判定链：

```
① 基本触发：接收所有群消息 OR 被@ OR 命中该群选的 Rule 规则
              —— 三者都不满足直接忽略，概率根本不参与
② 规则优先：命中规则 且 开启「命中 Rule 规则时忽略概率」→ 必定回复（跳过概率）
③ 概率判定：否则 random.randint(1,100) <= 回复概率 → 回复；0=总不回复、100=总是回复
④ 回复时把 @ 前缀从正文里去掉，正文改写成 [群聊消息-来自群X-发送者Y]:... 再交给后续处理器
```

**与旧平台的结构差异**：旧平台的触发词是配置里手填的全局 `GROUP_KEYWORD_LIST`；
这里改成**每个群从 `Rule/` 里选一篇 MD 文档**作为触发条件，触发词来自该文档：

- frontmatter 单行 flow 字段 `keywords: [你好, 报价]`（`triggers` / `trigger_keywords` 亦可）优先；
- 其次读正文的 `## 触发词` / `## Trigger` / `## Keywords` 段落；
- 都没配 → 触发词为空，这条规则不触发（fail-closed，不会误回复）；
- 「Chat Bot Rule › Rule 管理」的编辑弹窗里有「触发词（仅 Rule）」输入框，写入 frontmatter
  `keywords`；列表卡片也会显示每篇 Rule 的触发词。

> 页面上有**两个 Rule 下拉**：基本绑定区的 `Rule` 决定「回复时按什么规则说话」，
> 策略区的「触发 Rule 规则」决定「什么时候回复」，两者可选同一篇，也可不同。

新平台实现在 `app/bot/group_reply.py` 的 `decide_reply()`（纯函数，可注入 rng 便于测试），
策略字段按群存 `config/chat_groups.yaml`：

| 字段 | 默认 | 对应旧平台配置 |
|---|---|---|
| `reply_probability` (0-100) | `100` | `GROUP_CHAT_RESPONSE_PROBABILITY` |
| `rule_ignore_probability` | `True` | `GROUP_KEYWORD_REPLY_IGNORE_PROBABILITY` |
| `accept_all` | `False` | `ACCEPT_ALL_GROUP_CHAT_MESSAGES` |
| `at_reply` | `False` | `ENABLE_GROUP_AT_REPLY` |
| `rule_reply` | `True` | `ENABLE_GROUP_KEYWORD_REPLY` |
| `rule_trigger` | `""` | `GROUP_KEYWORD_LIST`（改为引用 Rule 文档，触发词在文档里维护） |

兼容：读到旧版 `keyword_ignore_probability` / `keyword_reply` / `keywords` 仍能加载，
旧的手填关键词列表会被忽略（改由 Rule 文档提供）。

**看旧平台时发现的三个边界问题，移植时已修**：

1. 旧平台是**全局单值**，所有群共用一个概率；这里改成**按群配置**（每行一份），未登记群走默认值。
2. 旧平台 `config_editor.py` 只校验 `isdigit()`、**不夹逼 0..100**：填 `999` 会恒回复；
   空串静默变 `0`、非数字静默变 `100` 都很反直觉。这里显式夹逼 `0..100`，并对非空非法值报错。
3. 旧平台默认关键词是占位符 `['1']`；这里默认不选规则，且 Rule 没配触发词就不触发。

`decide_reply()` 本身不读 vault；调用方（`POST /api/chat/groups/decide` 或未来的消息适配器）
先用 `EntityDocs.get("rule", name)` 读文档、`parse_rule_triggers()` 解析触发词，再传进去。
页面「Chat Bot Rule › 群消息列表」提供**回复判定试算**，可把触发来源、命中的触发词、
是否绕过概率、掷骰值、处理后正文逐项展开验证。

### 私聊 · 全应答 + 概率挡位

私聊没有「触发词」这类网关，登记了就是随时可回，所以打扰程度用一个**概率挡位**控制，
存在机器人列表的 `dm_reply_probability`（0-100，默认 `100` = 全应答）：

```
私聊：命中 `## 固定回复` → 直接回（不掷点）
      否则 random.randint(1,100) <= dm_reply_probability → 回复；未命中只留档不回
```

挡位固定为 **0 / 10 / 30 / 50 / 70 / 100**（`PROBABILITY_TIERS`，由 `GET /api/chat/robots`
下发，前端不写死数字），群聊概率用同一套挡位、按群单独配。旧配置里的 45 / 80 这类
非挡位值仍能加载，编辑弹窗会额外补一项「自定义」避免被悄悄改掉。

未回复的私聊消息照常以 `[#ignored]` 写入临时记忆，只是不喂给总结模型。

### 会话类型判定（私聊 / 群聊）

群聊与私聊的判定链完全不同，前提是先把「这是不是群」判对。优先级：

1. 适配器上报 `chat.is_group`（读会话 wxid，群会话以 `@chatroom` 结尾，改名/备注都不影响）；
2. 适配器上报 `chat.type`（`group` / `chatroom` / `private` …）；
3. 两者都缺（老适配器）→ 名字命中「群消息列表」就按群处理，否则私聊。

第 3 条是兜底：早期适配器只上报会话名，导致群消息被当成私聊走「登记即回」，
绕过 `accept_all` / 被@ / 触发词 / 概率全套策略。现在即使适配器没升级，
只要群在表里登记过就不会再误判；兜底生效时事件流会提示一次
「未上报会话类型，按群消息列表识别为群聊」。

**当前版本只做配置维护与试算，尚未接入真实群消息接收**。

## Memory System：Obsidian 唯一真源

沿用 `127.0.0.1:5000` 旧平台的记忆逻辑，只把存储介质从 JSON 换成 Obsidian 笔记。
vault 的 `3B-Memory/` 下按用途分四个子目录：

```
3B-Memory/
├── Soul/                  Soul 人格设定（走 MCP，人工维护）
│   └── <名称>.md          一篇 MD = 一个 Soul
├── Users/                 Users 机器人习惯设定（走 MCP，人工维护）
│   └── <名称>.md          一篇 MD = 一个 User
├── Permanent memory/      核心记忆（走 MCP，程序自动生成，唯一真源）
│   ├── _index.md          全库总索引（汇总所有机器人）
│   └── <bot_id>/          机器人目录在这一层
│       ├── _robot.md       身份卡：中文昵称 / 应用程序 / 目录 id
│       ├── _index.md       该机器人自己的 MOC
│       └── <用户>__<人格>/ <时间>-i<重要度>-<id>.md（一条记忆一篇笔记）
└── Temporary memory/      临时记忆（本地文件直写，不走 MCP）
    ├── <用户>__<人格>_log.md   legacy 布局（迁移前，只读不写）
    └── <bot_id>/
        └── <用户>__<人格>_log.md
```

**按机器人隔离（v0.9）**：`CoreMemory` / `TempMemory` / `MemoryManager` / `ChatEngine` 全链路
新增可选关键字 `bot`（机器人列表里的 `id`）。传了就读写该机器人自己的目录；不传仍是迁移前的
legacy 布局，旧调用与旧测试行为完全不变。读路径「新优先、legacy 兜底」双查，写只写新路径。
`MemoryManager.ensure_bot(bot, name, app)` 幂等建好两套目录 + `_robot.md`；
`core.list_bots()` / `core.rebuild_index(bot)` / `core.count(bot=...)` / `temp.bot_dirs()`
供总控台按机器人筛选。**删除机器人不自动删目录**，只标记孤立目录，防止误删记忆。
现有核心记忆已从 legacy 迁到对应机器人目录（`id=<机器人ID>`）下。

**历史目录命名兼容**：`slug()` 会给会话目录追加 6 位哈希（如 `3B_2012f5_dc9a53__test_1to2_191302_5cdd66`），
而早期迁移下来的目录名不带哈希（如 `3B_2012f5__test_1to2_191302`）。读路径会同时匹配「原名」与「去哈希名」，
所以老笔记不会因为命名变化而失联；写仍然只写新命名。注意用户 ID 本身可能以 6 位十六进制结尾
（`3B_2012f5`），因此两种写法都接受，不能只做去哈希匹配。

总控台记忆接口支持 `session_id` + `persona` + `bot` 三个维度：
`GET /api/memory`、`GET /api/memory/temp`、`POST /api/memory/summarize`、`POST /api/memory/clear`
都是同一套参数，`persona` 缺省为 `default`。

| 层 | 存储 | 说明 |
|---|---|---|
| **Soul / Users / Rule** | `WechatBot-KB/3B-Memory/{Soul,Users}/<名称>.md`、`WechatBot-KB/Rule/<名称>.md` | 人工编辑维护的设定 / 规则文档，一篇 MD 一个条目；三类共用一套 CRUD，写入走 MCP + 仓库身份校验 |
| **核心记忆** | `WechatBot-KB/3B-Memory/Permanent memory/<bot_id>/<slug>/<时间>-i<重要度>-<id>.md` | 一条记忆一篇笔记，frontmatter 存 `user/persona/bot/created/importance/source`，正文为摘要；写入走 MCP + 仓库身份校验 |
| **临时记忆** | `WechatBot-KB/3B-Memory/Temporary memory/<bot_id>/<slug>_log.md` | 逐行 append 的对话流水，用 `.md` 便于在 Obsidian 中查看；**本地文件直写 vault 磁盘目录、不走 MCP**（高频写，避免每轮对话一次握手），总结后清空 |
| **会话上下文** | 内存 + `data/memory.db` | 多轮对话短期窗口 |

`temp_in_vault: false` 或 vault 路径不可用时，临时记忆自动回退到 `data/memory_temp/`。
目录迁移的历史备份在项目 `data/backup/3B-Memory-<时间戳>/`。

**保留的旧平台逻辑**：30 行触发总结、60 秒定时轮询、`/总结` 命令、LLM 总结 + 1~5 打分、
50 条上限按 `0.6×重要度 − 0.4×存在小时数` 淘汰、`## 记忆片段 [时间] / **重要度** / **摘要**` 注入格式。

**唯一改动点**：注入 prompt 由「全量拼接 50 条」改为 **top-k 相关性检索**（两阶段：文件名元数据粗排 → 读少量正文算词面相关），
解决 vault 变大后 token 爆炸与无关记忆干扰。MOC 索引 `3B-Memory/Permanent memory/_index.md` 提供双链导航。

### 总控台二级菜单

- **总控台 › 系统概览**：状态卡片（系统状态 / 当前模型 / 模型数量 / 记忆条数 / 已启适配器 / 今日 Token）+
  **Token 消耗**面板（汇总 / 供应商明细 / 7·14·30 天折线图）+ 最近对话事件流水，
  数据来自 `GET /api/overview`（含 `tokens` 字段）。
- **总控台 › 机器人运行状态**：Start Bot / Stop Bot / 刷新状态、状态徽标（含心跳）、机器人下拉、
  监听会话、收发统计、运行事件；运行中每 5 秒自动轮询 `GET /api/bot/runtime`，切走页面即停轮询。
  下方「消息合并等待」可直接调静默窗口 / 封顶 / 每批上限，**保存后 5 秒内热同步到运行中的适配器**。
- **Chat Bot Rule › 机器人列表**：新增 / 编辑 / 删除「机器人名字 / 应用程序 / Soul / 默认习惯 User」条目，
  应用程序当前只有微信，Soul / User 下拉来自 vault；表格里显示 `id`（= 记忆目录名）。
- **Chat Bot Rule › 用户列表**：新增 / 编辑 / 删除「所属机器人 / 昵称 / Soul / User / Rule / 备注」条目，
  三个设定下拉候选来自 vault；页面底部显示三个真源目录及当前可选数量。
- **Chat Bot Rule › 群消息列表**：新增 / 编辑 / 删除「所属机器人 / 群名称 / Soul / User / Rule / 备注」条目，
  额外配置回复概率、**触发 Rule 规则下拉**（候选来自 `Rule/`）、规则命中忽略概率、
  接收所有 / 被@ 等开关；页面含判定链说明、真源目录和「回复判定试算」（试算带所属机器人）。
- **Chat Bot Rule › Rule 管理**：文档管理页，列出 `Rule/` 里的 MD（名称、描述、绑定机器人、
  **触发词**、更新时间、正文预览），支持「+ 新增 / 编辑 / 删除 / 按机器人筛选」；
  弹窗里编辑 Markdown 规则正文，并可用「触发词（仅 Rule）」配置该规则被哪些词触发。
- **Soul / Users**：文档管理页。列出真源目录里的 MD 文件（名称、描述、绑定机器人、更新时间、正文预览），
  顶部可按机器人筛选，支持「+ 新增 / 编辑 / 删除」；弹窗里编辑 Markdown 正文，修改名称即重命名 vault 文件。
  页面底部仍保留从核心记忆 frontmatter 聚合出的只读维度表（不编造设定）。
- **核心记忆**：系统状态、**机器人筛选下拉**、按会话查看笔记、立即总结、从旧平台导入（可指定导入到哪个机器人）。
- **临时记忆**：**机器人筛选下拉**、流水目录/写入方式/触发规则、各会话流水规模（带机器人标签）、逐行内容预览、清空、立即总结。

### Token 用量统计

- **记录点**：`app/models/client.py` 的 `ModelClient.chat()` —— 对话、记忆总结、模拟判定里的模型调用
  都走这里，所以一次记录覆盖所有真实调用。`mock` 是离线回声，不消耗 token，**不计入**统计。
- **口径**：优先用接口返回的 `usage`（`prompt_tokens` / `completion_tokens`）；供应商没返回时按字数估算
  （CJK 约 1 字 = 1 token、其它约 4 字符 = 1 token），这种调用会计入 `estimated`，页面上标「估」。
- **存储**：`data/token_usage.json`，按天 + 按供应商两级累计，只保留最近 90 天；
  写入用「临时文件 + 原子替换」，进程被杀也不会留下半截 JSON；坏文件自动回退为空并重建。
- **接口**：`GET /api/usage/tokens?days=7`；`GET /api/overview` 的 `tokens` 字段同源（概览页一次请求拿全）。
- **展示**：概览页第 6 张卡片「Token 消耗（今日）」显示今日总量 + 入/出/次数；
  下方「Token 消耗」面板给 今日 / 近 N 天 / 累计 三行汇总、按供应商的明细表（调用 / 输入 / 输出 / 合计）、
  以及「按天消耗趋势」**折线图**（内联 SVG，输入 / 输出两条线 + 面积淡填）。
- **折线图**：右上角 7 / 14 / 30 天切换（走 `?days=N`，选择记在 localStorage，刷新后保持）；
  鼠标悬停显示当日日期、合计、调用次数、入/出明细；X 轴标签按天数自动抽稀（最多 9 个，末尾必留）；
  窗口内没有任何真实调用时显示空态提示，不画一条贴底的假线。
- **边界**：不含 embedding 等非 chat 调用；估算只是兜底，接真实供应商时基本都是接口真值。

### Soul / Users / Rule 文档与多机器人

三类文档共用 `EntityDocs`（`KINDS = soul / users / rule`）。差异只在真源目录：
`soul`/`users` 在 `3B-Memory/` 下，`rule` 是 **vault 根级 `Rule/`**（`scope: vault`）。

一篇设定文档 = 一个 `<名称>.md`（中文文件名可用），frontmatter 采用单行 flow 风格：

```yaml
{type: soul|user|rule, name: 温柔助手, bots: [bot-a, bot-b], description: 耐心细致,
 created: ..., updated: ..., tags: [3b-memory, soul|users|rule]}
```

- `bots` 为空 / 缺省 = **全局通用**，所有机器人可见；填写后仅列出的机器人可用。
  不同机器人因此可对应不同的 Soul / Users 组合，一份设定也能复用给多个机器人（无需复制文件）。
- 机器人候选 = **机器人列表的登记项** ∪ `settings.yaml` 的 `bot.robots` 预设 ∪
  所有文档 `bots` 里出现过的 id（按 id 去重；登记项排在前面、`source` 标为「机器人列表」）。
  编辑弹窗里点击快捷标签即可追加；也可以直接输入未登记的新 id。
- 运行时取用入口：`EntityDocs.for_bot(kind, bot)` 返回该机器人可见的文档正文列表；
  API `GET /api/memory/docs?kind=soul|users|rule&bot=<id>` 等价筛选，`EntityDocs.names(kind)` 供下拉候选。
  **当前版本只做文档的维护与筛选，尚未把这些设定注入 ChatEngine 的 prompt**。
- 编辑时保留用户手工在 Obsidian 里添加的自定义 frontmatter 字段；改名执行「先写新文件、成功后再删旧文件」。
- 名称禁止 `/ \ : * ? " < > |` 等路径字符，重名会被拒绝；删除是真源删除，无本地副本。

### 接入与安全

- **密钥不写明文**：运行时按 `环境变量 > ${ENV} 占位符 > 插件 data.json` 解析，绝不写回 `settings.yaml`、不进日志。
  总控台提交明文密钥会被直接拒绝。项目根 `.env` 由 `config.py` 零依赖自动加载。
- **MCP 路径**：`endpoint` 必须带 `/mcp/`。两个 vault 的插件端口**已错开**：
  `WechatBot-KB = 27122`（本系统目标）、`CICI-IMA = 27123`。
- **仓库身份校验（fail-closed）**：写操作前用目标 vault 的 Key 握手，并比对 `vault_list("")` 根目录与本地磁盘目录；
  不一致则拒绝写入，避免把记忆写进错误的知识库。
- 读回走 `vault_read` 返回的 JSON（含插件已解析的 `frontmatter`），frontmatter 用**单行 flow 风格**，
  规避 Local REST API 插件把 `tags:\n- x` 换行破坏成 `/n- x` 的问题。

## Start Bot：机器人运行时

总控台「总控台 › 机器人运行状态」里的 **Start Bot / Stop Bot** 是整条「收到消息 → 回复 → 写记忆」链路的开关。

**两个进程，职责单向**

```
控制台 :8080 (Python 3.13, FastAPI)   ←业务全部在这里
        ▲ 心跳 5s / 投递消息              │ GET 配置、POST 回复
        │                                ▼
adapter 进程 (Python 3.12, wxbot.py)   ←只做收消息 / 发消息
```

微信收发复用旧平台 `wxbot.py`（SQLite 轮询收 + UIA/OCR 发），它依赖 **cp312 编译扩展**
（wechatauto / numpy / cv2 / pywin32 / comtypes），无法在 3.13 里 import，
所以适配器必须用旧平台自带的 `python.exe` 跑。桥接只有四个接口：

| 接口 | 方向 | 作用 |
|---|---|---|
| `POST /api/bot/config` | adapter → 控制台 | 上报微信昵称，**未登记则 409 拒绝**，登记则下发监听名单 |
| `POST /api/bot/inbound` | adapter → 控制台 | 投递一条消息，返回 `reply`（`null` = 不回复） |
| `POST /api/bot/heartbeat` | adapter → 控制台 | 5 秒心跳，超过 15 秒判失联 |
| `POST /api/bot/simulate` | 页面 / 测试 | 不接微信，用假消息跑完整链路 |

所有 adapter→控制台 的请求都要带 Start Bot 时生成的随机 `X-Bot-Token`（本地回环也校验，
防止别的进程伪造入站消息）。

**启动前置校验（fail-closed）**

1. `wx.nickname`（如 `我的助手`）必须能在机器人列表里精确命中，否则**不注册任何监听、不发任何消息**，
   页面提示去「机器人列表」登记。
2. 命中项的 `app` 必须是 `wechat`。
3. 若控制台指定了机器人而登录昵称不一致，直接报错；页面会**自动切到实际登录昵称**，再点一次即可。
4. 单实例：适配器复用旧平台的 `.bot_instance.lock`，和旧平台同时跑会因抢锁退出，
   避免「每条消息回两遍」。

**消息处理链**（`app/bot/runtime.py`）

```
消息 → 路由（用户/群列表，行级 > 机器人默认）
     → 固定回复（Rule `## 固定回复` 命中 → 直返，不调模型/不检索记忆/绕过概率）
     → 判定（私聊按机器人 dm_reply_probability 掷点；群聊 接收所有/被@/命中 Rule 触发词 → 概率掷点）
     → 组装 prompt（Soul → User → 核心记忆 top-k → Rule → 优先级元指令）
     → 模型 → 回复文本交回 adapter 发送
     → 全量写临时记忆（[#replied] / [#ignored] / [#self]）
     → 30 行或 /总结 → 只把 [#replied] 喂给 LLM → 核心记忆
```

`Rule` 在 prompt 中放最后，并附一条显式元指令「与 Soul/User 冲突时以 Rule 为准」，
否则 Soul 写得越强势越容易把 Rule 压掉。Rule 文档里 `## 触发词` 是网关元数据、
`## 回复规则` 才是进 prompt 的正文。

**固定回复（确定性，命中即直返）**

自然语言规则要靠模型自觉执行，模型是概率行为。要求一字不差时（验证码、报价、固定话术），
在 Rule 文档里加一段 `## 固定回复`（实现见 `app/bot/fixed_reply.py`）：

```markdown
## 回复规则
用户问价格时，先报基础版再报进阶版。

## 固定回复
1 => 2
你好|hi|在吗 => 你好呀，有什么可以帮你？
- 价格 -> 基础版 99 元/月
```

- 触发与回复用 `=>` / `->` / `→` 分隔；一行多个触发词用 `|` 或 `、` 分隔；
- 与用户消息**全等**比较（去首尾空格、压缩连续空白、忽略大小写），不是包含匹配；
- 命中后直接返回，**不调模型、不检索记忆、不烧 token**，但照常写临时记忆与短期上下文；
- 群聊里命中固定回复会**绕过回复概率**（配了却不回比不回更让人困惑）；
- 该段只给解析器看，**不会进 prompt**；没有 `## 固定回复` 段落时解析结果为空，
  普通 Rule（只有一段话、没有 `## 回复规则` 标题）仍整篇兜底注入，行为不变。
- 自检：`POST /api/bot/preview` 会返回 `fixed_reply` 与 `fixed_note`，页面/脚本可先看命中结果。


**全量留档但不烧 token**：所有消息都写进临时记忆（本地磁盘，0 token），
但触发阈值只按 `[#replied]` 行数算，总结时 `[#ignored]` 只汇成一行「另有 N 条未回复」。
纯噪声（全是被忽略的消息）会清空流水、不生成核心记忆；文件超过 2000 行自动只留最近 1000 行。

**配置**（`settings.yaml › bot.adapter`）

```yaml
adapter:
  enabled: true
  workdir: E:/Tools/wechatbot-new-offline/wechatbot-new-offline-2.2.8.5
  python: ''                    # 留空 = <workdir>/python.exe
  script: adapter/wx_adapter.py
```

**消息批次（合并但不压平）**

同一会话的消息按 7 秒静默窗口合并成一批——连发「在吗」「帮我」「看个东西」只该回一次。
合并时**保留每条的结构**，入站 payload 长这样：

```json
{"chat": {"name": "3B", "is_group": true},
 "message": {"content": "张三：太慢了\n李四：1",
             "messages": [{"sender": "张三", "text": "太慢了"},
                          {"sender": "李四", "text": "1"}],
             "sender": "张三、李四"}}
```

- `messages` 是权威来源，`content` 只是可读版（群聊带「发言人：」前缀，私聊不带前缀）
- **固定回复逐条全等匹配**（群聊 content 带前缀，整块比永远不会等于规则里的 `1`）
- **群聊门禁逐条判**：被 @ / 触发词任一条命中即算通过
- **回复概率整批只掷一次**，不是每条一次（否则一批 5 条的实际回复率被放大 5 倍）
- 临时记忆按条写，每行带自己的发言人
- 两道上限：`max_wait` 12 秒（从批次第一条起算，群一直说话也强制处理，
  旧平台的纯 debounce 会被连续发言无限延后）、`max_items` 12 条

**可调与热生效**：三个参数（静默窗口 / 封顶 / 每批上限）存在 `config/settings.yaml` 的
`bot.batch`，可在控制台「总控台 › 机器人运行状态 › 消息合并等待」里直接改并保存：

```yaml
bot:
  batch:
    silence: 7.0       # 秒；静默窗口，每条新消息重置计时（0.5~60）
    max_wait: 12.0     # 秒；一批从第一条起算的硬上限（1~120，且不短于 silence）
    max_items: 12      # 条；一批最多合并多少条（1~50）
```

保存走 `POST /api/bot/batch`（只重写 `bot.batch` 这一段，其它注释与段落原样保留），
`GET /api/bot/batch` 读当前值。适配器**每 5 秒随心跳拉一次参数并热应用**
（`Buffer.apply()`），所以**改完不用重启机器人**；适配器启动时也会从
`POST /api/bot/config` 拿一次。已在等待中的那一批仍按旧窗口到期，避免把半句话拆成两批。
非法值：非数字直接报错（不静默变默认），超界夹逼到边界，`max_wait < silence` 时抬到 `silence`。

**当前边界**：`/总结` 命令、消息合并（静默窗口 + 双上限，可调、热生效）已实现；
提醒、朋友圈、防撤回、主动消息、表情包这些旧平台周边功能**尚未迁移**，
需要在 adapter 侧继续补齐（它们不依赖业务判定，加在 `wx_adapter.py` 即可）。

## 目录结构

```
app/
  main.py            # 入口：装配 FastAPI、启动 60 秒记忆轮询
  core/
    config.py        #   配置中心 + ${ENV} 解析 + 零依赖 .env 加载 + 区块持久化
    logging.py       #   统一日志
    eventbus.py      #   事件总线
    plugin.py        #   插件注册机制
    db.py            #   SQLite 访问
  console/app.py     # 总控台：FastAPI 路由 + 单文件轻前端 dashboard
  bot/
    engine.py        #   对话编排（top-k 注入、/总结 命令）
    runtime.py       #   Start/Stop Bot 运行时：进程管理 / 心跳 / 入站处理 / 试跑
    router.py        #   绑定解析 + 回复判定（行级 > 机器人默认；私聊/群聊分开）
    prompt_builder.py#   Soul → User → 核心记忆 → Rule 组装 + 优先级元指令
    fixed_reply.py   #   Rule `## 固定回复` 解析/匹配（命中直返，不调模型）
    robot_profiles.py#   机器人列表 CRUD（名字/应用程序/Soul/默认习惯 User，id = 记忆目录名）
    user_profiles.py #   RouteTable 通用底座 + 用户列表 CRUD（组合唯一键 robot+昵称）
    group_profiles.py#   群消息列表 CRUD（组合唯一键 robot+群名称 + 回复策略字段）
    group_reply.py   #   照搬旧平台的群聊回复概率判定链（decide_reply 纯函数）
    adapters/        #   消息平台适配器(base/web/wechat占位)
adapter/wx_adapter.py# 微信 I/O 进程（旧平台 3.12 运行；只收消息/发消息，含 --dry-run 自检）
  memory/
    obsidian_mcp.py  #   MCP 客户端 + 密钥解析 + 仓库身份校验 + 五目录路径
    core_memory.py   #   核心记忆笔记化 / 按机器人分层 / top-k / 淘汰 / 双级 MOC
    entity_docs.py   #   Soul / Users / Rule 设定 MD 文档 CRUD + 机器人 bots 绑定
    temp_memory.py   #   临时记忆流水（按机器人分层，文件名可逆编码）
    summarizer.py    #   LLM 总结 + 1~5 打分（旧平台 prompt 原样保留）
    manager.py       #   生命周期编排 + 旧平台数据迁移 + Soul/Users 维度聚合
    retriever.py     #   检索入口（预留 embedding 扩展点）
    store.py         #   短期上下文 / SQLite 兼容层
  models/
    registry.py      #   模型注册表 + 运行时切换
    client.py        #   LLM 客户端(OpenAI兼容 + mock兜底)，调用后记 token 用量
    usage.py         #   Token 用量累计（按天/按供应商，落盘 data/token_usage.json）
config/settings.yaml    # 全局配置
config/chat_robots.yaml.example # 机器人列表登记表模板（真实表含个人昵称/ID，不入公开仓库）
config/chat_users.yaml.example  # 用户列表绑定表模板（同上）
config/chat_groups.yaml.example # 群消息列表绑定表模板（同上）
tests/test_smoke.py  # 主链路冒烟测试（无需密钥）
tests/test_obsidian_memory.py  # 记忆层端到端 25 项测试（假 MCP，无需 Obsidian）
tests/test_fixed_reply.py  # Rule 固定回复：解析 / 匹配 / 短路（无需模型）
tests/test_routing.py  # 会话类型兜底 / 私聊概率挡位 / 群聊门禁回归（临时建表）
tests/test_batch_config.py  # 消息合并参数：夹逼 / 写回幂等 / 热同步（临时副本）
tests/test_token_usage.py   # Token 用量：估算 / 累计 / 剪枝 / 缺 usage 回退（临时文件）
tests/test_batch.py  # 批次：合并保留发言人 / 逐条固定回复 / 整批一次掷点
tests/test_console_ui.py  # 控制台前端静态检查：重名函数 / 重复 id / 视图 loader
```

## 运行

```bash
pip install -r requirements.txt
python tests/test_smoke.py              # 主链路（mock 模型，无需密钥）
python tests/test_obsidian_memory.py    # 记忆层端到端 25 项（假 MCP）
python tests/test_fixed_reply.py        # Rule 固定回复 7 组断言（无需模型）
python tests/test_routing.py            # 会话类型 / 私聊概率挡位 / 群聊门禁 8 组断言
python tests/test_batch.py              # 批次合并 / 逐条判定 / 整批一次掷点 8 组断言
python tests/test_console_ui.py         # 前端静态检查 9 项（重名函数会让页面静默变空）
python -m app.main                      # 启动总控台，访问 http://127.0.0.1:8080
```

接入真实模型：复制 `.env.example` 为 `.env` 填入 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY`，
或在 `config/settings.yaml` 的 `models.providers` 里加本地 3B 模型（ollama/vLLM 的 OpenAI 兼容地址）。

> Obsidian 的 API Key **无需填**：程序自动从
> `E:/Obsdian Vault/WechatBot-KB/.obsidian/plugins/obsidian-local-rest-api/data.json` 读取。

## 常用操作

- 总控台「总控台 › 系统概览」：看状态卡片与最近对话事件；「总控台 › 机器人运行状态」里 Start / Stop 机器人并看心跳、监听会话与统计。
- 总控台「Chat Bot Rule › 机器人列表」：新增 / 编辑 / 删除机器人（微信昵称 + 应用程序 + Soul + 默认习惯 User），
  登记后它会自动出现在 Soul / Users / Rule 的机器人筛选里；`id` 即记忆目录名。
- 总控台「Chat Bot Rule › 用户列表」：新增 / 编辑 / 删除用户条目，选所属机器人 + 三个设定下拉。
- 总控台「Chat Bot Rule › 群消息列表」：新增 / 编辑 / 删除群条目，配置该群回复概率与触发策略，并用「模拟判定」验证判定链。
- 总控台「Chat Bot Rule › Rule 管理」：新增 / 编辑 / 改名 / 删除 `Rule/` 里的回复规则 MD 文档。
- 总控台「Memory System › 核心记忆」：查看核心记忆笔记、立即总结、从旧平台 `CoreMemory/*.json` 导入。
- 总控台「Memory System › 临时记忆」：查看流水目录与逐行内容、清空流水、立即总结。
- 总控台「Memory System › Soul / Users」：新增 / 编辑 / 改名 / 删除设定 MD 文档，按机器人筛选绑定关系。
- 发 `/总结`（或 `/ms`）可手动触发总结。**对话调试页已移除**：`ChatEngine` 仍由
  `POST /api/chat` 暴露给消息适配器 / 内部调用（无前端页面入口），`/总结` 也可在该接口里发送。
- 总控台「设置 › Obsidian 链接状态」：查看真实 MCP 握手、工具数、仓库身份校验、密钥来源、Soul / Users / Rule / 核心 / 临时五个目录。

## 如何扩展（保持轻量）

- **加消息平台**：在 `app/bot/adapters/` 继承 `Adapter`，实现 `send/receive`。
- **接微信**：实现 `wechat.py` 桥接旧 `wechatbot-new-offline`，引擎/记忆/模型无需改动。
- **换语义检索**：在 `core_memory.retrieve()` 接 embedding / 向量缓存，vault 仍是唯一真源。
- **加模型供应商**：`settings.yaml` 的 `models.providers` 追加，或用总控台「+ 新增模型」。
- ⚠️ 沙箱里 uvicorn `--reload` 不可靠，改 `app/` 下文件后建议手动重启进程再强刷浏览器。

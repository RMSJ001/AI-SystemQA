# 3B AI System · 离线部署与版本管理手册（v1.2.0）

> 本文件随发布包一起分发（包内名为 `README-deploy.md`）。

---

## 1. 这个包解决什么

以前跑这套系统需要三样**项目外部**的东西：WorkBuddy 自带的 Python 3.13
（控制台）、`E:\Tools\wechatbot-new-offline-2.2.8.5` 自带的 Python 3.12
（微信适配器）、以及写死在 `settings.yaml` 里的绝对路径。换台机器就跑不起来。

发布包把前两样**整套内嵌**，第三样改成**相对包根解析**：

| 依赖 | 开发机（原来） | 离线包（现在） |
|---|---|---|
| 控制台解释器 | `D:\WorkBuddy\...\python.exe` | `runtime\console\python.exe` |
| 适配器解释器 + `wxbot.py` + wechatauto | `E:\Tools\wechatbot-new-offline-...\` | `runtime\wechat\` |
| 配置路径 | `E:/Tools/...`、`E:/Obsdian Vault/...` | `runtime/wechat`、`vault/WechatBot-KB` |
| 启动方式 | 手敲 `python -m app.main` | 双击 `start.bat` |
| 依赖安装 | `pip install -r requirements.txt` | 不需要，已内嵌 |

于是：**把整个文件夹拷到 VM / 任意 Windows x64 电脑 / 任意盘符，就能跑**，
不需要 WorkBuddy、不需要装 Python、不需要联网装依赖。

---

## 2. 包结构

```
3B-AI-System-1.2.0-win-x64/
├── 3bctl.ps1            # 统一运维 CLI（版本/启停/校验/备份/升级/回滚）
├── start.bat            # 启动（双击）
├── stop.bat             # 停止
├── install.bat          # 首次安装自检
├── version.json         # ★ 版本单一真源
├── build.json           # 打包期注入：构建号 / 时间 / 运行时版本 / 含密钥标记
├── MANIFEST.sha256      # 代码层 + 运行时层全量 SHA256 校验清单
├── CHANGELOG.md
├── README-deploy.md     # 本文件
├── .env                 # 密钥（默认含明文，注意保密）
├── app\                 # 控制台代码（Python 3.13 运行）
├── adapter\             # 微信适配器（Python 3.12 运行）
├── runtime\
│   ├── console\         # 内嵌 Python 3.13 + fastapi/uvicorn/httpx/PyYAML
│   └── wechat\          # 内嵌 Python 3.12 + wxbot.py + wechatauto/cp312 扩展
├── config\
│   ├── settings.yaml           # 生效配置（可移植相对路径）
│   ├── settings.default.yaml   # 本版本出厂基线，供比对/重置
│   ├── chat_robots.yaml        # 机器人列表（含 id，与 vault 记忆目录绑定）
│   ├── chat_users.yaml
│   ├── chat_groups.yaml
│   └── .env.example
├── data\                # memory.db / token_usage.json / 记忆备份
├── vault\WechatBot-KB\  # Obsidian 知识库副本（含 Soul/Users/Rule/记忆）
├── logs\                # 控制台日志 + console.pid
├── backups\             # 手动备份 + 升级前自动备份 + last-upgrade.json
└── tests\               # 自检脚本（可选运行）
```

**代码层**（upgrade 会替换）：`app`、`adapter`、`runtime`、根级脚本、
`version.json`、`build.json`、`CHANGELOG.md`、`MANIFEST.sha256`。
**数据层**（永不覆盖，见 `version.json` 的 `protected_paths`）：
`.env`、`config`、`data`、`vault`、`backups`、`logs`。

---

## 3. 快速开始

1. **整目录拷贝**到目标机器，例如 `D:\3B\`（路径不要带特殊权限限制；
   中文/空格目录名可以，但脚本已尽量规避编码问题）。
2. 双击 **`install.bat`** —— 校验运行时完整性、生成 `.env`、跑一遍清单校验。
3. 按第 4 节补齐前置条件，编辑 `.env` 填入 LLM 密钥。
4. 双击 **`start.bat`** → 看到 `health OK | version=1.2.0 build=...` 即成功。
5. 浏览器打开 `http://127.0.0.1:8080` → 总控台点 **Start Bot**；
   或直接用 `3bctl.ps1 -Action start -WithBot` 一步到位。

常用命令（在包根打开 PowerShell）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action status
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action version
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action verify
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action stop
```

也可以在浏览器里查：`/health`、`/api/version`、`/api/version/compatibility?current=1.1.0`。

---

## 4. 目标机器前置条件（包本身无法内嵌的部分）

| 条件 | 说明 |
|---|---|
| Windows x64 | 内嵌的是 `cp313-win_amd64` / `cp312-win_amd64` 二进制，不能跑在 Linux/macOS/ARM |
| 微信桌面客户端 | 已登录且窗口可交互；`wechatauto` 走 UIA/OCR，最小化到托盘或锁屏会失效 |
| Obsidian + Local REST API 插件 | 用 Obsidian 打开包内 `vault\WechatBot-KB`，插件开启 HTTP 端口 `27122`；首次会在 `.obsidian\plugins\obsidian-local-rest-api\data.json` 生成 API Key，程序自动读取，无需写进配置 |
| 外网 LLM 接口 | 默认 `https://token-plan.maas.qianwenaiapi.com/...`，密钥在 `.env` 的 `DEEPSEEK_API_KEY`；`.env` 缺失时控制台仍能起，但模型会缺鉴权头 |
| 会话常亮不锁 | 见第 9 节。这是 UI 自动化的硬约束，与是否离线包无关 |

**Obsidian 不可用时不会导致崩溃**：控制台与模型照常工作，长期记忆的读写
会 fail-closed 降级（临时记忆回退写 `data/memory_temp/`），控制台「Obsidian 链接状态」会显示异常。

---

## 5. 路径解析规则与环境变量

`app/paths.py` 统一规则：

- 配置里写**相对路径** → 相对**包根**解析（不是当前工作目录）；
- 写**绝对路径** → 原样使用（兼容开发机旧配置）；
- 任何路径都可用环境变量临时覆盖，不改 yaml 就能换挂载点。

| 环境变量 | 作用 | 默认值 |
|---|---|---|
| `3B_ROOT` | 包根目录 | 由 `app/paths.py` 位置自动推断 |
| `3B_HOST` / `3B_PORT` | 覆盖监听地址/端口（同时影响 adapter 回连） | `settings.yaml` 的 `app.host/port` |
| `3B_ENDPOINT` | 覆盖 adapter 回连地址 | `http://127.0.0.1:8080` |
| `3B_ADAPTER_WORKDIR` | 适配器工作目录 | `runtime/wechat` |
| `3B_ADAPTER_PYTHON` | 适配器解释器 | `<workdir>\python.exe` |
| `3B_VAULT_PATH` | Obsidian vault 目录 | `vault/WechatBot-KB` |
| `3B_OBSIDIAN_ENDPOINT` | MCP 端点 | `settings.yaml` 的 `obsidian.endpoint` |
| `3B_TEMP_DIR` / `3B_USAGE_PATH` | 临时记忆 / Token 用量文件 | `data/` 下 |

例：换端口部署，不用改配置：

```powershell
$env:3B_PORT = "8081"
.\start.bat
```

`start.bat` 已自动设置 `3B_ROOT` 为包目录，正常情况下无需手动设。

---

## 6. 配置与密钥

- **`.env`**：默认打包时带明文密钥（自用部署开箱即用）。
  ⚠️ 这种包**不要对外分发 / 不要传网盘 / 不要进 git**。
  打不含密钥的干净包：开发机上执行 `tools\build_release.ps1 -NoSecrets -Force`
  （`-NoSecrets` 会同时移除 vault 插件的 `data.json` API Key）。
- **`config/settings.yaml`**：控制台里改模型 / Obsidian / 消息合并参数会写回这个文件。
  `settings.default.yaml` 是本版本出厂基线，用于比对「我改过哪些」，升级时会被刷新但不会覆盖你的 `settings.yaml`。
- **机器人 id**：`config/chat_robots.yaml` 里的 `id` 同时是 vault 中
  `Permanent memory/<id>/`、`Temporary memory/<id>/` 的目录名。
  三张路由表与 vault 必须一起搬迁，否则记忆会「看起来丢了」。

---

## 7. 版本管理

### 7.1 版本号规则

`MAJOR.MINOR.PATCH`，例如 `1.2.0`：

- **MAJOR**：数据格式 / 配置结构不兼容（同时递增 `data_schema` 或 `config_schema`）；
- **MINOR**：新增功能、新增可替换组件；
- **PATCH**：修 bug、不改接口。

配套字段都在 `version.json`：

| 字段 | 含义 |
|---|---|
| `version` | 版本号，全系统唯一真源 |
| `config_schema` / `data_schema` | 配置结构 / 数据结构版本，用于升级兼容判断 |
| `min_upgrade_from` | 允许原地升级的最低旧版本，低于它必须全新安装 |
| `protected_paths` | 升级时**绝不覆盖**的路径 |
| `replaced_on_upgrade` | 升级时**整体替换**的路径 |

`build.json` 由打包脚本注入：`build`（时间戳构建号）、`built_at`、`built_on`、
`console_python` / `adapter_python`、`includes_secrets` 等。
**同一版本号可以有不同的 build**（重新打包），排障时以 build 号为准。

### 7.2 发一个新版本（开发机）

```powershell
# 1. 改 version.json（version / config_schema / min_upgrade_from / summary）
# 2. 在 CHANGELOG.md 顶部补这一段
# 3. 打包
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\build_release.ps1 -Force

# 对外分发用（不含密钥）：
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\build_release.ps1 -Force -NoSecrets
```

产物：`dist\3B-AI-System-<version>-win-x64\`。
可选开关：`-NoVault`、`-NoData`、`-Zip`、`-OutRoot <dir>`，
以及 `-ConsolePython` / `-WechatRuntime` / `-Vault` 指定源目录。

打包脚本会自动：改配置为相对路径并校验无绝对路径残留 → 内嵌两套运行时 →
复制 vault → 注入 `build.json` → 生成 `MANIFEST.sha256`（只哈希代码层+运行时层）。

### 7.3 升级（在目标机器，保留数据）

把新版本目录拷到目标机器任意位置（**不要**直接覆盖正在运行的包），然后：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action upgrade `
  -NewPackage "D:\incoming\3B-AI-System-1.3.0-win-x64"
```

流程：校验新包 `version.json` / `MANIFEST.sha256` → 检查 `min_upgrade_from`
→ 停服务 → **全量备份**（代码层 + 数据层）到 `backups\pre-upgrade-<oldver>-<时间戳>\`
→ 只替换 `replaced_on_upgrade` 列出的路径 → 刷新 `settings.default.yaml`
→ 写 `backups\last-upgrade.json` 回滚点 → 提示重启。

`.env`、`config/settings.yaml`、三张路由表、`data/`、`vault/` 原样保留。
若新版新增了配置项，对照新的 `settings.default.yaml` 手动补进自己的 `settings.yaml`
（脚本**不会**自动合并，避免覆盖你的定制）。

### 7.4 回滚

```powershell
# 只回退代码层（推荐：数据继续用新的）
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action rollback

# 连配置/数据一起回到升级前
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action rollback -WithData
```

### 7.5 完整性校验 / 多机一致性

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action verify
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action status
```

`verify` 逐文件比对 `MANIFEST.sha256`，能发现「文件被改坏 / 少拷了文件 /
运行时被安全软件删了」。`status` 输出版本号、build 号、包根、实际运行的
Python 版本与回连解释器路径、机器人状态、清单校验结果。

**多台机器对齐版本**：每台跑一次 `status`，比对 `version` + `build` + `manifest`
三项即可，完全一致才说明跑的是同一个包。
`GET /api/version` 提供同样的信息（含 `paths.root`），可写进巡检脚本。

### 7.6 手动备份

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\3bctl.ps1 -Action backup -BackupName before-change
```

备份到 `backups\<name>\`，含 `code\`（可回滚）与 `data-layer\`（`.env`/config/data/vault）。

### 7.7 关于代码版本管理（git）

项目当前**没有 git 仓库**。已提供 `.gitignore`（忽略 `.env`、`dist/`、
`__pycache__`、`logs/`、`console*.log`、运行时数据）。
建议纳入 git，但这一步需要你确认后自行执行（我没有擅自 `git init`）：

```powershell
git init
git add .
git commit -m "chore: baseline 1.2.0 portable"
git tag v1.2.0
```

发版时让 `version.json` 的版本号与 git tag 保持一致，
`CHANGELOG.md` 按 tag 分段，就能把「代码版本」和「发布包版本」对上。

---

## 8. 数据安全

- **必须一起搬迁/备份**：`.env`、`config/*.yaml`（尤其机器人 id）、
  `data/memory.db`、`data/token_usage.json`、`vault/WechatBot-KB/`。
- `vault/.obsidian/plugins/obsidian-local-rest-api/data.json` 含 API Key，
  随 vault 一起备份；`-NoSecrets` 包不含它。
- 升级前自动备份；重大改动前建议再手工 `backup` 一次。
- 回滚默认**不动数据层**，防止把升级后产生的新消息/记忆一起丢掉。

---

## 9. 已知边界与排障

| 现象 | 原因 / 处理 |
|---|---|
| 断开 RDP 或锁屏后不再回消息 | `wechatauto` 依赖可交互桌面。保证目标会话常亮不锁（关屏不锁、`tscon` 断开法、或 autologon + 计划任务常驻 console 会话）。离线包**不改变**这一约束 |
| `start.bat` 提示 `health NOT ready` | 看 `logs\console.err.log`；常见是 8080 被占用（用 `3B_PORT` 换端口）或 `.env`/settings 编码被改成带 BOM |
| 提示 `runtime incomplete` | 拷贝时漏了文件（多半是安全软件删了 .pyd/.dll）。重新完整拷贝，或 `verify` 定位具体文件 |
| 记忆写入被拒绝 / `502 Bad Gateway` | Obsidian 没开或插件端口不对（应为 `27122`）。控制台仍可用，只是记忆降级 |
| `Start Bot` 报「未登记的微信昵称」 | 登录的微信号昵称必须与 `config/chat_robots.yaml` 的 `name` 完全一致 |
| 模型不回复 | 检查 `.env` 的 `DEEPSEEK_API_KEY`、外网连通性；`models.active` 可临时切 `mock` 做离线自检 |
| 升级提示版本过低 | 旧版本低于新包的 `min_upgrade_from`，请全新安装后手动迁移 `config/` 与 `vault/` |
| 设了 50% 回复率却每次都回 | 先看「机器人运行状态 › 事件」里的 `｜判定：<原因>`：`私聊（…）· 回复概率 100%` 表示适配器没认出群 wxid，群聊策略被整体绕过；`被 @ 提及` / `命中 Rule 规则` 属于设计上的 100% 通道。控制台主聊天框与私聊窗口本来就不走群聊策略。用下方回复率自检一次性定位 |

自检（包内已带 `tests/`）：

```powershell
cd D:\3B\3B-AI-System-1.2.0-win-x64
.\runtime\console\python.exe tests\test_smoke.py
.\runtime\console\python.exe tests\test_group_reply.py
```

回复率自检（包根 `diagnose_reply.py`，只读：不改配置、不调模型、不发消息）：

```powershell
.\runtime\console\python.exe diagnose_reply.py
```

输出分 6 步：① 磁盘上的 `accept_all` / `reply_probability` ② 会话类型判定
（`is_group=False` 会判成私聊） ③ 同一条闲聊在 group / private 两种分支的结果
④ `accept_all=true` 时 20 条普通群消息的掷点分布 ⑤ @ / Rule 等 100% 通道对照
⑥ 本机 `:8080` 的版本、构建号、控制台实际读取的 `config` 路径。
**多机配置分叉看第 ① 和 ⑥ 步**；把完整输出发回开发机即可定位。

---

## 10. 与开发机的关系

代码层的可移植化**对开发机零影响**：`resolve()` 遇到绝对路径原样返回，
开发机 `config/settings.yaml` 里仍是 `E:/Tools/...` 与 `E:/Obsdian Vault/...`，
现有控制台与机器人无需重启、无需改配置。发布包用的是另一份改成相对路径的配置。

也就是说：**同一套代码，两种部署形态**——开发机继续用外部运行时，
VM/其它电脑用内嵌运行时。版本管理只对发布包生效。

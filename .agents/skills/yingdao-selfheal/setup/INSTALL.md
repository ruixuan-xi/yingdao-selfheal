# yingdao-selfheal 安装与部署

本目录是完整的单个自愈 skill 包：`SKILL.md` 是 Agent 规则入口，`scripts/` 是发现/派发/取证/通知/守护代码（修复由 DSH Agent 按 `SKILL.md` 调用 `xbot-cli` 完成），
`setup/` 是环境说明与 DSH 插件补丁，`templates/` 是客户填写用的配置模板，`checks/` 是只读检查工具。

所有账号、密码、API Key、Webhook、Token 都不写进代码、模板或分发包；它们只放在本机运行目录的 `.env`。
模板里只有空值和说明，客户按自己的环境填写。

> 本机已验证基线：Windows + Python 3.11、ShadowBot 6.4.14、xbot-cli 0.13.0（旧 0.12.15 为验证基线）；
> DSH Desktop 侧补丁针对 `dsh-api-gateway@23.0.3` 与 `dsh-plugin-feishu-im@1.16.1`。
> 升级了任一组件的电脑都要先核对新版源码/上游是否已修，再决定是否套补丁。

## 1. 包结构

```text
RPA/
├─ .agents/skills/yingdao-selfheal/   # 可直接压缩分发的完整自愈 skill
│  ├─ SKILL.md
│  ├─ scripts/                         # 自愈代码（含 ui.html；不含本机 .env/state/logs）
│  ├─ setup/
│  │  ├─ INSTALL.md                    # 本文件
│  │  ├─ WORKOS.md                     # 可选的 WorkOS Agent 派发后端配置
│  │  ├─ requirements.txt
│  │  └─ patches/
│  │     ├─ dsh-api-gateway/
│  │     └─ feishu-plugin/
│  ├─ templates/.env.example
│  └─ checks/check_dsh_env.py
```

`yingdao-selfheal` 是独立的自愈 skill。旁边的 `xbot-cli`、`xbot-activity-dev`、`xbot-activity-fix`
三个目录是 `xbot-cli` 0.13.0 自己安装的配套 skill（0.13.0 起原 `xbot-cli-doc` 改名为 `xbot-cli`，
官方只安装说明/YAML，不再附带旧版模板和辅助脚本），保留在 `.agents/skills/` 原位置便于升级更新；
它们不属于本自愈 skill 的分发包。

运行数据不放在 skill 目录。Windows 默认在 **`%LOCALAPPDATA%\yingdao-selfheal\`**：
`.env`、`state\`、`logs\`、`reports\`、`memory\`、`skip_apps.txt` 都在那里生成。
可用环境变量 `YINGDAO_SELFHEAL_HOME` 改到客户自己的数据目录。

## 2. 必需软件

| 组件 | 说明 |
|---|---|
| Windows 10/11 | 影刀客户端及 Chrome 桥接目前只支持 Windows |
| Python 3.11 | `python --version` 确认 |
| Python 依赖 | `python -m pip install -r .agents\skills\yingdao-selfheal\setup\requirements.txt` |
| 影刀客户端 + Studio | 本机修复账号已登录，Chrome 桥接正常 |
| `xbot-cli` | 当前 0.13.0（旧 0.12.15 为验证基线）；`xbot-cli info --json` 可正常返回；确认在 PATH 或设置 `XBOT_CLI` |
| DSH Desktop（仅完整自动闭环需要） | 若只把失败入队由人工/其他 Agent 处理，可设 `AUTO_DISPATCH=0`，无需 DSH |

## 3. 安装步骤

### 3.1 放置 skill

整个 `.agents\skills\yingdao-selfheal` 就是可分发目录，没有额外的 bundle 目录或目录链接：

- 本机保持工作区里的 `.agents\skills\yingdao-selfheal` 为真实目录即可。
- 给同事时直接压缩该文件夹，对方解压到自己的 `RPA\.agents\skills\yingdao-selfheal`。
- 不要只复制 `SKILL.md`：`scripts/`、`setup/patches/`、`templates/`、`checks/` 都要一起保留。
- 若使用 Git，建议把整个 `.agents/skills/yingdao-selfheal` 纳入版本库；运行数据不在其中。

### 3.2 生成自己的配置

```powershell
python .agents\skills\yingdao-selfheal\scripts\install.py
```

它只会：

1. 在运行目录创建 `state\`、`logs\`、`reports\`；
2. 若无 `.env`，从 `templates\.env.example` 复制生成；**不会覆盖已有 `.env`**；
3. 若无 `skip_apps.txt`，生成空的跳过名单模板；
4. 可选生成巡检 bat。

然后编辑 **`%LOCALAPPDATA%\yingdao-selfheal\.env`**（或你 `YINGDAO_SELFHEAL_HOME` 指定目录下的 `.env`）。
模板已按「先选派发方式，再填对应段落」排好，打开后先看最上面的 **【第一步：选择派发方式】**：
等号右边只填 `local_feishu` 或 `workos`，然后只填所选方式对应的段落，另一种方式整段不用管。

**公共配置（两种方式都填）**：

- `YINGDAO_ACCESS_KEY_ID` / `YINGDAO_ACCESS_KEY_SECRET`：到 **RPA 控制台 → 高级设置 → API Key 管理** 创建/查看的 API Key（ID / Secret）。
- `MONITOR_ACCOUNTS`：**云桌面跑调度报错的账号**，不是本机登录账号。
- `REPAIR_ACCOUNT`：本机登录、负责改应用/发布的修复账号。
- 自动派发默认开启（一般不用配 `AUTO_DISPATCH`；要临时只入队不派发，可在 `.env` 加 `AUTO_DISPATCH=0`）。必填自己的 `DSH_API_KEY` 和 `RPA_WORKSPACE_PATH`（自己的 RPA 工作区绝对路径）；`DSH_WORKSPACE_ID` 不要手填，下一步脚本会按路径自动生成并写回。
- `SCREEN_UNLOCK_YINGDAO_APP_UUID`：锁屏自动解锁用的影刀应用「屏幕解锁」UUID（每个同事填自己账号下已发布的那个应用，不要抄别人的）。只有确认有报错并真正派发一次修复前才检查屏幕：正常亮屏且未锁屏走毫秒级的快速探测（前台进程 + 显示器电源状态），直接放行、不启动 PowerShell；只有探测到锁屏/灭屏/无法确定时才调用 `.agents/skills/yingdao-selfheal/scripts/Ensure-ScreenReady.ps1` 解锁并复检。留空时若锁屏则明确报错、不自动解锁（未锁屏仍可正常修复）。
- `FEISHU_LEDGER_URL`：报错台账的飞书在线表格 URL（公共必填，粘贴带 `?sheet=` 的完整地址即可）。脚本会按 URL 里的 `sheet_id` 定位子表，**子表不必叫「报错记录」**；授权默认 `rpa-selfheal` / `user`，无需配置。其余 `FEISHU_LEDGER_*` 只是可选覆盖（例如 URL 没带 `?sheet=` 时才需要填 `FEISHU_LEDGER_SHEET_NAME`）。它优先于旧版 `state/error_sheet.json`。

**方式 A：本地飞书插件**（`DISPATCH_BACKEND=local_feishu`，默认）：

- 本地 DSH 的飞书插件「影刀修复助手」必须启用且在线；`FEISHU_USER_DISPATCH=1`。
- `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET`：本地方式的最终飞书群通知（可选；开签名校验才填 SECRET）。
- `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_CHAT_ID`：本地方式「等人工授权」交互卡片（可选）。卡片只发到 `FEISHU_CHAT_ID` 这个与机器人的固定私聊，回调也只接受来自该私聊的点击；对话对象唯一确定，不需要另配操作人 `open_id` 白名单。
- 不需要填 `WORKOS_*`，方式 B 的 WorkOS 连接器/飞书渠道也不用配。

**方式 B：WorkOS-DSH桥接**（把 `DISPATCH_BACKEND` 改成 `workos`）：

- 填方式 B 段：`WORKOS_CHAT_ID`、`WORKOS_BRIDGE_TOKEN`（可选 `WORKOS_DONE_GRACE_SECONDS`，默认 20 秒，不用配）。
- 公网 `rpa-bridge` 段对方式 B 必填：`BRIDGE_PUBLIC_URL`、`BRIDGE_TOKEN`、`TUNNEL_ENABLED=1`、`TUNNEL_SSH_HOST` 等。
- 还必须在 WorkOS 导入连接器、配置 Agent 和飞书渠道，按 [`WORKOS.md`](WORKOS.md) 做。
- 不需要填方式 A 的 `FEISHU_WEBHOOK_*`、`FEISHU_APP_*` 等本地通知/授权卡参数（`FEISHU_USER_DISPATCH` 也不用改）。

> `.env` 含真实凭据：不要提交、不要打包、不要发到群里。模板只有空值和占位说明。
> `templates\.env.example` 可以交给客户作为配置文档；真实填写只在他的运行目录进行。

> 跳过名单在运行目录的 `skip_apps.txt`。推荐每行写成 `应用名 | robotUuid`：只按应用 ID 精确匹配，名称仅用于查看；旧版只写应用名的写法仍兼容，但企业内出现同名应用时会同时跳过同名应用并给出警告。改完即时生效，无需重启 `watch`。

### 3.3 初始化/同步 RPA 工作区（必做）

新建或换电脑时，先在 `.env` 填好 `RPA_WORKSPACE_PATH`（也可以命令行传 `--path`），然后运行：

```powershell
python .agents\skills\yingdao-selfheal\scripts\workspace_setup.py --path "D:\你的\RPA目录"
```

脚本会：目录不存在就创建；把规范化后的绝对路径写入 `RPA_WORKSPACE_PATH`；按这个路径在 DSH 找到/创建工作区并自动回写 `DSH_WORKSPACE_ID`；本地飞书模式下把 DSH 飞书插件的会话位置 `sessionCwd` 同步为该目录（原 `state.json` 自动备份）。WorkOS 模式不依赖本地飞书插件：没装/未配置插件时会跳过 `sessionCwd` 同步，仍会创建并回写 DSH 工作区。

之后运行时会做硬校验：本地飞书派发前校验插件 `sessionCwd`，WorkOS/网关直派前校验 `DSH_WORKSPACE_ID` 对应的路径；不一致会直接报错停止，不会把会话建到默认目录或别的工作区。`local_feishu` 的飞书会话和 `workos` 的自愈/闲聊共用这一个路径。

`Ensure-ScreenReady.ps1`、`Test-LockState.ps1`、`Check-LockState.cmd` 只随 skill 的 `scripts/` 分发（运行目录已删除项目根目录的重复副本，避免版本漂移）。快速探测由 `screen_ready.quick_screen_status()` 用 Python Win32 API 完成，不依赖 PowerShell；判不准时自动退回完整的 `Ensure-ScreenReady.ps1`。锁屏时由 `Ensure-ScreenReady.ps1` 通过 `xbot-cli task run` 调用 `SCREEN_UNLOCK_YINGDAO_APP_UUID` 对应的影刀应用完成解锁；脚本本身不保存密码，也不再硬编码应用 UUID。没有“等报错后再解锁”的兜底逻辑。

### 3.4 配置自检

```powershell
python .agents\skills\yingdao-selfheal\checks\check_dsh_env.py
python .agents\skills\yingdao-selfheal\scripts\check_env.py
```

- `check_dsh_env.py` 只读，检查 Python、xbot-cli、影刀目录、运行目录 `.env`、DSH profile、两个插件和补丁状态；不打印密钥。
- `check_env.py` 是自愈自己的环境自检（会按实现发测试通知，先确认 Webhook 目标再运行）。
- 自检未通过时不要直接开启常驻守护；先补齐标 `[FAIL]` 的项目。

### 3.5 启动

先可手工观察：

```powershell
python .agents\skills\yingdao-selfheal\scripts\watch.py --status
python .agents\skills\yingdao-selfheal\scripts\watch.py
```

确认无误后可用 `scripts\启动守护.bat` 或 `scripts\keepalive.py` 常驻。
守护只依赖用户运行目录存放状态，升级或替换 skill 代码不会丢本机配置/队列。
`keepalive.py` 按 `DISPATCH_BACKEND` 决定常驻哪些进程：

- **方式 A（`local_feishu`）**：只常驻 `watch` + `authorize`。不需要公网服务器、反向隧道、`BRIDGE_PUBLIC_URL`、`BRIDGE_TOKEN`，也不会启动 bridge；轮询开放平台和发飞书消息都是本机主动出站，没有需要回调的公网地址。
- **方式 B（`workos`）**：另外启动本地 bridge + 反向 SSH 隧道，供 WorkOS Agent 通过公网 HTTPS 调本地 DSH；这时才需要 `BRIDGE_PUBLIC_URL`、`BRIDGE_TOKEN`、`TUNNEL_*` 和 `WORKOS_*`。

切换派发后端改 `.env` 的 `DISPATCH_BACKEND` 后重启守护即可；在途任务仍按原后端完成，新错误才按新后端派发。WorkOS 模式的本地插件无需手动开关，详见 [`WORKOS.md`](WORKOS.md)。

当前只有一条自动修复链路：`watch.py` 轮询入队 → 派发给 DSH Agent → Agent 按 `SKILL.md` 修复、验收并发布。
旧 `selfheal.py` 脚本修复引擎和 bridge 旧写接口已经删除。`monitor.py` 仍保留每日巡检入口：它不再自己调用旧引擎修改/发布，而是把发现的昨日失败写入同一条 Agent 队列并发送巡检摘要，由常驻 `watch.py` 派发 DSH Agent 修复（最终结果以 Agent 的通报为准）。
`REPAIR_MODE` 已不再读取：要暂停自动派发用 `AUTO_DISPATCH=0`，要完全只读演练用 `watch.py --dry`。
状态文件（`repair_status.json`、`workos_jobs.json`、`error_ledger.json`、outbox）现在都有跨进程锁，`watch`、`authorize`、`bridge`、`notify` 同时写不会互相覆盖。
派发卡死会自动回收：本地飞书消息发出后 180 秒内没看到新会话会释放 busy（稍后出现的新会话会先被认领）；确认会话后超过 `LOCAL_DISPATCH_STALE_SECONDS`（默认 7200 秒）仍未收到 Agent 的 `watch.py --done` 会标 failed 释放。WorkOS `starting` 状态超过 300 秒仍没有 `task_id` 也会标 failed 释放。

## 4. DSH Desktop 与插件补丁

完整自动闭环需要 DSH Desktop + 下列插件已安装并**匹配版本/补丁**。补丁不放进 `SKILL.md`，
只有升级/重装或故障时才读取 `setup/patches/`。

### 4.1 `dsh-api-gateway@23.0.3`（网关 API 通道必需）

`dsh-api-gateway` 上游 23.0.3 与当前 DSH 0.3.0-rc.1 的多处不兼容，本机有已验证 13 处补丁
（5 个 `.patch` 文件：core + fix10/11/12/13）以及会话改名路由脚本（在 fix13 之前应用）：

- 说明与重打命令：`.agents/skills/yingdao-selfheal/setup/patches/dsh-api-gateway/README.md`
- 详细逐项记录：`.agents/skills/yingdao-selfheal/setup/patches/dsh-api-gateway/references/patch-record.md`
- 文件名、版本、哈希和顺序必须按说明核对；`host.js` 改动后必须**重启 DSH Desktop**。
- 网关/DSH 升级后先确认上游是否已修，勿在未知版本上硬套 patch；记录的基准哈希只对指定版本有效。

### 4.2 `dsh-plugin-feishu-im@1.16.1`（默认飞书派发需要）

- 目录与说明：`.agents/skills/yingdao-selfheal/setup/patches/feishu-plugin/README.md`
- `feishu_notify_race_patch.py`：修复本地“实时进度卡”与最终回复同时 PATCH 的竞态；
  **它是基于本机已有进度卡补丁的增量修复**，全新上游原版若没有相应锚点，脚本会安全退出 2，不能硬套。
- `feishu_scope_patch.py`：审批/提问卡片只对 RPA 工作区发飞书，是可选隔离策略。
- 写入插件文件后都要重启 DSH Desktop；`node .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\tests\test_feishu_notify_race.mjs`
  可用 mock HTTP 做回归，不请求真实飞书。
- 若仅用 `FEISHU_USER_DISPATCH=0` 的网关直派、且不需要飞书入站/审批卡，可以按需简化这部分。

### 4.3 部署顺序建议

1. 先装/登录影刀客户端与 `xbot-cli`（用 `xbot-cli info --json` 看客户端版本和 `provider`）。
2. 装匹配版本的 DSH Desktop；确认 `%USERPROFILE%\.dsh\profiles\desktop` 存在。
3. 安装并配置 DSH 插件，按 `setup/patches/` 核对/重打补丁，重启 DSH Desktop。
4. 配置运行目录 `.env`（含必填的 `RPA_WORKSPACE_PATH`）。
5. 运行 `scripts/workspace_setup.py` 初始化/同步 RPA 工作区、`DSH_WORKSPACE_ID` 和飞书插件会话目录。
6. 跑 `checks/check_dsh_env.py` 与 `scripts/check_env.py`。
7. 先用 `watch.py --dry` 做完全只读演练；需要只入队不派发时设 `AUTO_DISPATCH=0`，确认后再开启自动派发（Agent 会按 `SKILL.md` 验收并发布）。

## 5. 运行数据与升级

- 默认运行目录：`%LOCALAPPDATA%\yingdao-selfheal`；可用 `YINGDAO_SELFHEAL_HOME` 覆盖。
- 修复过程的临时文件统一在 `<运行目录>\state\job_tmp\<job_uuid>\`：下载的工作副本、截图、日志，以及 `cloud_inputs.json`、`info.json`、`versions.json`、`evidence_fetch.json`、`app_detail.json` 等所有临时 JSON / `.err` / `.out` 都只写这里，**不要写项目根目录**；任务到 done/failed/skipped 时脚本会自动清理整个目录。
- `.env`、`state\`（队列、证据截图、台账、轮次状态）、`logs\`、`reports\`、`skip_apps.txt` 均不进入分发包。
- 升级 skill：替换 `.agents\skills\yingdao-selfheal` 代码/文档即可；不要删除/覆盖运行目录。
  若升级脚本新增 `.env` 配置项，只把新增项从新模板合并到已有 `.env`，既不泄露旧值也不丢旧配置。
- 复制/交接给同事时只交 `.agents\skills\yingdao-selfheal` 源码目录；不要把
  `%LOCALAPPDATA%\yingdao-selfheal` 或 `_archive/` 发出去。`references` 与 `setup` 虽然随包携带，
  只有需要时才读取，不会自动进入模型上下文。
- 需要回滚代码时，本机历史备份在 `_archive/`；正式分发前建议把 skill 目录纳入 Git 或版本库。

## 6. 常见问题

| 现象 | 处理 |
|---|---|
| `check_dsh_env.py` 提示 `.env` 不存在 | 运行 `scripts/install.py` 生成；不要把别人的真实 `.env` 复制过来 |
| 缺 `RPA_WORKSPACE_PATH` / `DSH_WORKSPACE_ID` | 在 `.env` 填 `RPA_WORKSPACE_PATH`（RPA 目录绝对路径），运行 `scripts/workspace_setup.py` 自动创建/查找工作区并回写 `DSH_WORKSPACE_ID`；不要手填 ID |
| 飞书插件会话目录 / DSH 工作区与 `RPA_WORKSPACE_PATH` 不一致 | 运行 `scripts/workspace_setup.py` 同步；运行时会拒绝派发，不会偷偷建到默认目录 |
| 缺 `DSH_API_KEY` | 在 DSH 网关创建自己的用户 Key 并填入 `.env`；或 `AUTO_DISPATCH=0` 仅入队 |
| DSH 网关 404/401/health 500 | 核对 DSH 与 `dsh-api-gateway` 版本，按 `setup/patches/dsh-api-gateway/README.md` 查补丁并重启 |
| 飞书进度卡停在“正在处理” | 重启 DSH Desktop 载入已打的 `notify.js` 补丁；用回归测试确认；历史卡片可让 Agent 重新 PATCH 同一消息 |
| 飞书审批/提问从非 RPA 工作区发出 | 检查 `feishu_scope_patch.py --check`，重新应用后重启 DSH |
| `xbot-cli` 找不到 | 安装后在 PATH 中确认 `xbot-cli --version`，或设置环境变量 `XBOT_CLI` 指向可执行文件 |
| 发布成功但调度仍跑旧版 | 控制台任务钉了版本号；确认 `SCHEDULE_FOLLOW_ONLINE=1` 或手动切换调度版本 |
| 想通过 WorkOS 云端 Agent 派发/对话 | 看 [`WORKOS.md`](WORKOS.md)：本地 OpenAPI、WorkOS 自定义连接器、Agent 工作规范与飞书渠道配置 |
| 需要日志/队列排障 | 查看运行目录的 `logs\`、`state\repair_queue.jsonl`、`state\repair_status.json`；这些都属于本机敏感数据 |

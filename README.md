# 影刀 RPA 自愈（yingdao-selfheal）

让影刀控制台里**调度失败的任务自动被修复**：本地守护发现报错 → 交给 DSH Agent 排查 → 用 `xbot-cli` 修复 → 用原报错入参重跑验收 → 发布上线 → 发飞书通报。

Agent 会严格按照 [`SKILL.md`](.agents/skills/yingdao-selfheal/SKILL.md) 的规则执行：只改最小范围、只基于云端线上版本、证据不足就停手、不拿默认值当验收。

> 当前只有一条自动修复链路：`watch.py` → 本地 DSH Agent。旧的 `selfheal.py` 脚本自愈引擎、`monitor.py` 自动修复和 bridge 旧写接口已删除；`monitor.py` 现在只负责把昨日遗漏的失败补入同一 Agent 队列。

---

## ⚠️ 最重要：运行电脑的电源设置

监控守护要一直跑着，**电脑不能进入睡眠/休眠**。请在运行这台电脑上设置：

1. 打开 **Windows 设置 → 系统 → 电源和电池 → 屏幕和睡眠**
2. 接通电源时（笔记本同时检查“使用电池时”）都改成：

| 项目 | 设置为 |
|---|---|
| 关闭我的屏幕 | **从不** |
| 在以下时间后使设备进入睡眠状态 | **从不** |
| 在此时间后休眠（如果有） | **从不** |
| 关闭盖子时（笔记本） | **不采取任何操作** |

> 屏幕关闭或电脑睡眠/休眠会让守护或 DSH Agent 停止工作，轻则停止监控，重则修复到一半中断。请务必按上面设置。

另外还要保证：

- 电脑接着电源，**不要关机、注销、重启**（重启后要重新启动 DSH Desktop 和守护，见下文）。
- **DSH Desktop 要一直开着**，飞书插件「影刀修复助手」保持登录、在线。
- **`启动守护.bat` 打开的黑窗口不要关**，最小化即可；关了就不会自动修复。
- 保持联网；影刀客户端保持登录修复账号，Chrome 桥保持可用。
- 如果希望**锁屏/灭屏时也能继续处理**，在 `.env` 配 `SCREEN_UNLOCK_YINGDAO_APP_UUID`（影刀里已发布的“屏幕解锁”应用 UUID）。不配且屏幕锁住时，守护会明确报告 `screen_not_ready`，不会在锁屏状态硬跑。
- `.env` 里有真实凭据，**不要发给别人、不要截图、不要上传到 Git**。

---

## 它是怎么工作的

```text
watch.py 每 60 秒轮询影刀开放平台
        │  发现调度失败（按 MONITOR_ACCOUNTS 过滤）
        ▼
写入 repair_queue.jsonl（同一 jobUuid 只登记一次）
        │  等电脑空闲后，派发给一个独立的 DSH Agent 会话
        ▼
Agent 按 SKILL.md：核对线上版本 → 取证 → 定位 → 最小修改 → 原入参验收 → 发布
        │
        ▼
飞书通报最终结果（成功时包含“已完成并发版 vXX，YYYY-MM-DD HH:MM:SS 上线。”）
```

- 同一时间只处理一条失败，避免多个 Agent 抢 Studio。
- 登录失效、验证码、权限、依赖、业务逻辑、数据问题等**不会乱改**，会停手并通报给人工处理。
- 本地飞书是默认方式，全部在本机出站；可选的 WorkOS 方式需要服务器、隧道和 WorkOS 配置。

---

## 运行环境

只支持 Windows 10/11。

| 组件 | 要求 |
|---|---|
| Python | **3.11+** |
| 影刀客户端 + Studio | 已登录**修复账号**，Chrome 桥接正常 |
| `xbot-cli` | 0.13.0；`xbot-cli info --json` 能正常返回 |
| DSH Desktop | 完整自动闭环必需；网关 API 也要开启 |
| `dsh-api-gateway` | 记录的基线是 23.0.3，需要按补丁说明完整打补丁 |
| `dsh-plugin-feishu-im` | 本地飞书方式需要（记录基线 1.16.1）；按补丁说明处理 |

> 升级 DSH 或插件后，旧补丁可能被覆盖。**升级后先跑自检**，按 `setup/patches/` 的说明处理，不要直接硬套未知版本。

---

## 第一次使用（跟着做）

以下命令都在 **RPA 工作区根目录**（即本 README 所在目录）打开 PowerShell 执行。

### 1. 获取代码

这个仓库本身就是 RPA 工作区源码。可以直接用：

```powershell
git clone https://github.com/ruixuan-xi/yingdao-selfheal.git RPA
cd RPA
```

已经下载或拿到目录的，进入对应目录即可。

### 2. 安装 Python 依赖

```powershell
python -m pip install -r .agents\skills\yingdao-selfheal\setup\requirements.txt
```

### 3. 安装并登录必需软件

1. 安装并登录**影刀客户端**（修复账号），确认 Chrome 桥正常。
2. 安装 `xbot-cli`，确认 `xbot-cli --version` 能显示版本。
3. 安装并启动 **DSH Desktop**。
4. 按需要配置 DSH 插件和补丁：
   - 网关：`.agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\README.md`
   - 飞书插件：`.agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\README.md`

### 4. 生成本机配置

```powershell
python .agents\skills\yingdao-selfheal\scripts\install.py
```

它会创建本机运行目录 `%LOCALAPPDATA%\yingdao-selfheal\`，里面生成 `.env`、状态和日志目录（**不会覆盖已有 `.env`**）。然后编辑：

**`%LOCALAPPDATA%\yingdao-selfheal\.env`**

公共必填项：

| 配置 | 填什么 |
|---|---|
| `DISPATCH_BACKEND` | 默认 `local_feishu`；要用 WorkOS 才改成 `workos` |
| `YINGDAO_ACCESS_KEY_ID` / `YINGDAO_ACCESS_KEY_SECRET` | 影刀 RPA 控制台 → 高级设置 → API Key 管理里的 ID / Secret |
| `MONITOR_ACCOUNTS` | 云桌面**跑调度、会报错**的账号（不是本机修复账号） |
| `REPAIR_ACCOUNT` | 本机登录、负责改应用和发布的修复账号 |
| `DSH_API_KEY` | 本地 DSH 网关里创建的用户 API Key |
| `RPA_WORKSPACE_PATH` | 本 RPA 工作区目录的绝对路径，例如 `D:\Work\RPA` |

- **不要手填 `DSH_WORKSPACE_ID`**，下一步脚本会按路径自动生成并写回。
- 本地飞书方式（默认）：还需要保证本地 DSH 飞书插件「影刀修复助手」启用、在线；群 Webhook、授权卡片应用机器人是可选项，按模板填写。
- 可选：`SCREEN_UNLOCK_YINGDAO_APP_UUID`（锁屏自动解锁）、`skip_apps.txt`（每个应用名一行，命中的应用不会入队、不会写台账）。
- 可选：`AUTO_DISPATCH=0` 只入队不派发（临时暂停自动修复用）。

WorkOS 方式的完整配置（需要公网服务器 / SSH 隧道 / OpenAPI 连接器 / Agent）见 [`setup/WORKOS.md`](.agents/skills/yingdao-selfheal/setup/WORKOS.md)。

### 5. 初始化 DSH 工作区

```powershell
python .agents\skills\yingdao-selfheal\scripts\workspace_setup.py --path "D:\你的\RPA目录"
```

它会把路径写回 `.env`、在 DSH 创建/找到工作区并回写 `DSH_WORKSPACE_ID`，本地飞书模式下还会同步飞书插件的 `sessionCwd`。

### 6. 跑自检

```powershell
python .agents\skills\yingdao-selfheal\checks\check_dsh_env.py
python .agents\skills\yingdao-selfheal\scripts\check_env.py
```

- `check_dsh_env.py` 只读检查环境、配置、插件和补丁状态。
- `check_env.py` 会检查并可能发送一条飞书测试消息。
- **先让所有 FAIL 项通过**，再启动守护。

### 7. 只读演练一下

```powershell
python .agents\skills\yingdao-selfheal\scripts\watch.py --dry --once
```

`--dry --once` 是完全只读：不轮询新错误、不写状态、不派发、不改队列，只看看当前积压多少条。

### 8. 启动自动自愈

在资源管理器里双击：

**`.agents\skills\yingdao-selfheal\scripts\启动守护.bat`**

或者：

```powershell
python .agents\skills\yingdao-selfheal\scripts\keepalive.py
```

启动后黑窗口留着别关。看到「即时修复守护已启动」就表示在运行；第一次有失败时会自动派给 DSH Agent，修复结果会发飞书。

### 9. 常用查看命令（可选）

```powershell
# 看队列状态和后端
python .agents\skills\yingdao-selfheal\scripts\watch.py --status

# 看当前积压（只读）
python .agents\skills\yingdao-selfheal\scripts\watch.py --dry --once
```

运行日志在 `%LOCALAPPDATA%\yingdao-selfheal\logs\`，状态、台账、证据在 `%LOCALAPPDATA%\yingdao-selfheal\state\`。

---

## 日常怎么用

启动守护后，正常情况**不用每天操作**：守护每 60 秒自动巡检一次，发现失败、空闲时派 Agent 修复并发布，最后发飞书。

- **暂时不想它自动修，但又想先发现错误**：`.env` 加 `AUTO_DISPATCH=0`，保存后重启守护；回填 `1` 再重启恢复。
- **某些应用不想被修**：把应用名逐行写进 `%LOCALAPPDATA%\yingdao-selfheal\skip_apps.txt`。
- **想每天固定时间补跑遗漏**（可选）：

  ```powershell
  python .agents\skills\yingdao-selfheal\scripts\install.py --with-daily --time 08:00
  ```

  它注册的每日巡检只是把昨日失败**补入 Agent 队列**并发摘要；真正修复仍要 `watch`/守护在运行。
- **换了 `.env` 配置、升级代码、重启电脑后**：先重启 DSH Desktop（如果它也停了），再双击 `启动守护.bat`。
- **临时停止自动修复**：关闭守护黑窗口（或 Ctrl+C）；只最小化不算停止。

---

## 文件说明

```text
RPA/
├─ README.md                         # 本文件
├─ .gitignore
└─ .agents/skills/
   ├─ yingdao-selfheal/             # 本自愈 skill（Git 跟踪的主体会）
   │  ├─ SKILL.md                   # Agent 执行规则的唯一入口
   │  ├─ scripts/                   # watch / dispatch / notify / authorize / keepalive 等
   │  ├─ checks/                    # check_dsh_env.py
   │  ├─ setup/                     # INSTALL.md、WORKOS.md、依赖项、DSH 插件补丁
   │  ├─ templates/                 # .env.example、WorkOS 模板
   │  └─ tests/                     # 回归测试 + run_all.py
   ├─ xbot-activity-dev/            # xbot-cli 安装时携带的配套 skill
   ├─ xbot-activity-fix/
   └─ xbot-cli/
```

- 本机运行数据不在仓库里：`%LOCALAPPDATA%\yingdao-selfheal\` 的 `.env`、`state\`、`logs\` 等都不进 Git。
- `.dsh-uploads/`、`_archive/`、`screenshots/`、根目录的 `屏幕截图_*.png` / `桌面截图_*.png` 已被 `.gitignore` 排除；**不要把这些或 `.env` 提交到 GitHub**。
- 详细安装与排障：见 [`setup/INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md)。

---

## 升级与测试

升级 skill：

```powershell
git pull
```

不要删除 `%LOCALAPPDATA%\yingdao-selfheal\`（那里有本机配置、日志和队列）。改过代码或升级 DSH/插件后建议重启 DSH Desktop 和守护。

运行回归测试：

```powershell
python .agents\skills\yingdao-selfheal\tests\run_all.py
```

测试会用临时运行目录，不碰真实队列和凭据。需要 Node 的飞书补丁测试命令见 `setup/patches/feishu-plugin/README.md`。

---

## 出问题先看这里

| 现象 | 先检查 |
|---|---|
| 没自动修 | 守护黑窗口是否还开着？电脑有没有睡眠/休眠？DSH Desktop 和飞书插件是否在线？ |
| 队列一直不动 | 跑 `watch.py --status`；看 `%LOCALAPPDATA%\yingdao-selfheal\logs\watch.log` |
| 派发卡住 | 等对应超时自动释放（本地飞书 180 秒未建会话 / 默认 2 小时无 `--done`；WorkOS starting 300 秒）；或看日志 |
| 自检报错 | 按 `[FAIL]` 项补配置；补丁/版本问题按 `setup/patches/` 的 README 处理 |
| 发布成功但调度还跑旧版 | 控制台调度任务可能钉了旧版本；改成跟随线上或手动指到新版本 |
| 锁屏后不修 | 配置 `SCREEN_UNLOCK_YINGDAO_APP_UUID`，或先解锁屏幕 |

更完整的 FAQ 见 [`setup/INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md)。

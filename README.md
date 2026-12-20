# 影刀 RPA 自愈

影刀调度失败后，由本地 DSH Agent 自动排查、修复、用原入参验收并发布，结果发飞书。Agent 按 [`SKILL.md`](.agents/skills/yingdao-selfheal/SKILL.md) 执行。

## ⚠️ 先设置电源（必须）

Windows **设置 → 系统 → 电源和电池 → 屏幕和睡眠**：

- 接通电源时（笔记本同时看电池）：**关闭屏幕 = 从不**，**睡眠 = 从不**，**休眠 = 从不**
- 笔记本：**关闭盖子 = 不采取任何操作**

睡眠、休眠或关机都会让守护停止，修复也会中断。另外：

- DSH Desktop 要一直开着，守护黑窗口不要关（最小化即可）
- 保持联网、影刀登录修复账号、Chrome 桥正常
- 不配置屏幕解锁时不要锁屏；要锁屏后继续跑，请在 `.env` 配 `SCREEN_UNLOCK_YINGDAO_APP_UUID`
- `.env` 有真实凭据，不要发给别人，也不要提交 Git

## 准备

- Windows 10/11、**Python 3.11+**
- 影刀客户端已登录**修复账号**，Chrome 桥正常
- `xbot-cli 0.13.0`：`xbot-cli info --json` 能正常返回
- DSH Desktop，以及已打补丁的 `dsh-api-gateway`、`dsh-plugin-feishu-im`

首次部署和 DSH/插件升级后的补丁处理，按 [`INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md) 操作。升级后先跑自检，不要直接硬套旧补丁。

## 首次使用

在 `RPA` 目录打开 PowerShell：

```powershell
# 1. 安装 Python 依赖
python -m pip install -r .agents\skills\yingdao-selfheal\setup\requirements.txt

# 2. 安装并配置影刀、xbot-cli、DSH 及插件（见 INSTALL.md）

# 3. 生成本机配置，然后编辑 %LOCALAPPDATA%\yingdao-selfheal\.env
python .agents\skills\yingdao-selfheal\scripts\install.py

# 4. 初始化/同步 DSH 工作区（路径换成你的 RPA 目录）
python .agents\skills\yingdao-selfheal\scripts\workspace_setup.py --path "D:\你的\RPA目录"

# 5. 自检，全部通过再继续
python .agents\skills\yingdao-selfheal\checks\check_dsh_env.py
python .agents\skills\yingdao-selfheal\scripts\check_env.py

# 6. 只读演练：不轮询、不派发、不写状态
python .agents\skills\yingdao-selfheal\scripts\watch.py --dry --once
```

`.env` 至少填这些：

```dotenv
DISPATCH_BACKEND=local_feishu
YINGDAO_ACCESS_KEY_ID=你的ID
YINGDAO_ACCESS_KEY_SECRET=你的Secret
MONITOR_ACCOUNTS=云桌面报错的账号
REPAIR_ACCOUNT=本机修复账号
DSH_API_KEY=你的DSH用户Key
RPA_WORKSPACE_PATH=你的RPA目录绝对路径
```

`DSH_WORKSPACE_ID` 不用填，第 4 步会自动写回。本地飞书方式还需要 DSH 的飞书插件「影刀修复助手」在线；群 Webhook、授权卡片是可选项。WorkOS 方式见 [`WORKOS.md`](.agents/skills/yingdao-selfheal/setup/WORKOS.md)。

**启动自动修复**：双击 `.agents\skills\yingdao-selfheal\scripts\启动守护.bat`，看到“即时修复守护已启动”即可，黑窗口保持开着。

## 日常使用

- 启动后一般不用管：`watch.py` 每 60 秒发现失败，交给 DSH Agent 修复并发布，结果发飞书。
- 只入队、不自动修：`.env` 加 `AUTO_DISPATCH=0`，保存后重启守护；改回 `1` 再重启恢复。
- 某个应用不想被修：把应用名写进 `%LOCALAPPDATA%\yingdao-selfheal\skip_apps.txt`，一行一个。
- 重启电脑后：先启动 DSH Desktop，再双击 `启动守护.bat`。
- 看状态：`python .agents\skills\yingdao-selfheal\scripts\watch.py --status`
- 日志和运行数据：`%LOCALAPPDATA%\yingdao-selfheal\logs\`、`state\`
- 临时停止：关掉守护窗口，或在该窗口按 Ctrl+C。

可选：每天固定时间补跑昨日遗漏（仍需守护在运行）：

```powershell
python .agents\skills\yingdao-selfheal\scripts\install.py --with-daily --time 08:00
```

## 更多

- 安装、配置、排障：[`setup/INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md)
- WorkOS 方式：[`setup/WORKOS.md`](.agents/skills/yingdao-selfheal/setup/WORKOS.md)
- 跑测试：`python .agents\skills\yingdao-selfheal\tests\run_all.py`
- 运行日志和 `.env` 不要提交；本仓库已用 `.gitignore` 排除。

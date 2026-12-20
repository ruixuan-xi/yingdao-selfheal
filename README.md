# 影刀 RPA 自愈

影刀调度失败后，由本地 DSH Agent 自动排查、修复、用原入参验收并发布，结果发飞书。Agent 按 [`SKILL.md`](.agents/skills/yingdao-selfheal/SKILL.md) 执行。

## 本地飞书模式（local_feishu）流程

默认模式，不需要公网服务器、反向隧道或 bridge。

```text
影刀开放平台（调度失败）
   │ watch.py 每 60 秒轮询，按 MONITOR_ACCOUNTS 过滤
   ▼
本地修复队列 repair_queue.jsonl
   │ 电脑空闲时派发
   ▼
dispatch.py → 本地 DSH 飞书插件「影刀修复助手」新会话
   ▼
DSH Agent（按 SKILL.md）：xbot-cli 取证 → 最小修复 → 原入参验收 → 发布
   │
   ├─ 需要人工确认时 → 飞书授权卡片 → authorize.py → 同一会话继续修
   ▼
notify.py → 飞书最终通报 → watch.py --done → 处理下一条
```

- `keepalive.py` 只常驻 `watch.py` 和 `authorize.py`，不启动 bridge 或隧道。
- 轮询、派发、修复、通报都在本机完成，只需要本机的 DSH 飞书插件「影刀修复助手」在线。

## ⚠️ 先设置电源（必须）

Windows **设置 → 系统 → 电源和电池 → 屏幕和睡眠**：

- 接通电源：从不
- 使用电池：从不

## 准备

- Windows 10/11、**Python 3.11+**
- 影刀客户端已登录**修复账号**
- `xbot-cli 0.13.0`：`xbot-cli info --json` 能正常返回
- DSH Desktop，以及已打补丁的 `dsh-api-gateway`、`dsh-plugin-feishu-im`
- 编辑 `%LOCALAPPDATA%\yingdao-selfheal\.env`，填写必要信息

首次部署和 DSH/插件升级后的补丁处理，按 [`INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md) 操作。升级后先跑自检，不要直接硬套旧补丁。

## 更多

- 安装、配置、排障：[`setup/INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md)

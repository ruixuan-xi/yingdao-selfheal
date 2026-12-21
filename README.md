# 影刀 RPA 自愈

![1 台本地电脑，运维 6 台电脑](assets/selfheal-overview.png)

影刀调度失败后，由本地 DSH Agent 自动排查、修复、用原入参验收并发布，结果发飞书。Agent 按 [`SKILL.md`](.agents/skills/yingdao-selfheal/SKILL.md) 执行。

```diff
自动修改范围（可自定义）

可以自动修改：
+• 更新已有定位：控件不变，页面层级或属性变化导致定位失效时，换成新的稳定定位。
+• 必要调用：只改修复定位所必需的最小调用。

不能自动修改：
• 业务逻辑、数据、默认值、流程结构、新增步骤、无关指令、人工备注。
• 登录、验证码、权限、依赖、表达式、页面未就绪、证据不足等问题。

超范围会停手，或等人工明确授权后再继续。
```

## 两种模式

两种模式只是把失败任务交给本机 DSH Agent 的方式不同，**实际修复都在本机完成**：

- **local_feishu（默认）**：用本机的 DSH 飞书插件直接触发本机 DSH Agent。部署最简单，不需要服务器、公网或桥接，适合单机使用。
- **workos**：先私聊 WorkOS 机器人，由 WorkOS Agent 通过公网 bridge 转交给本机 DSH Agent。适合已经使用 WorkOS、希望通过 WorkOS 机器人对话和追问的场景，需要服务器、隧道等配置。

默认用 `local_feishu`；要使用 `workos` 时按 [`WORKOS.md`](.agents/skills/yingdao-selfheal/setup/WORKOS.md) 配置。选择哪一种，在 `.env` 中设置。

## 两种模式流程图

`local_feishu`（左）与 `workos`（右）共用同一套轮询、队列和修复规则，区别在派发入口：

<table>
<tr>
<th align="left">local_feishu（默认）</th>
<th align="left">workos</th>
</tr>
<tr>
<td>

<pre>
影刀开放平台（调度失败）
  │ watch.py 每 60 秒轮询
  ▼
本地修复队列 repair_queue.jsonl
  │ 电脑空闲时派发
  ▼
dispatch.py → 飞书私聊本地机器人（/new 开新会话）
  ▼
本机 DSH 新建会话
  DSH Agent（按 SKILL.md）
  xbot-cli 取证 → 最小修复
  → 原入参验收 → 发布
  ▼
notify.py
  更新台账、发飞书群通知
  ▼
本地飞书私聊：「💬 DSH 回复」
  ▼
watch.py 确认完成 → 处理下一条
</pre>

</td>
<td>

<pre>
影刀开放平台（调度失败）
  │ watch.py 每 60 秒轮询
  ▼
本地修复队列 repair_queue.jsonl
  │ 电脑空闲时派发
  ▼
dispatch.py → 飞书私聊 WorkOS 机器人（/new 开新会话）
  ▼
WorkOS Agent 调 submit_selfheal_job
  ▼
公网 rpa-bridge → 反向 SSH 隧道 → 本机 bridge
  ▼
本机 DSH 新建会话
  DSH Agent（按 SKILL.md）
  xbot-cli 取证 → 最小修复
  → 原入参验收 → 发布
  ▼
notify.py
  更新台账、发飞书群通知
  ▼
WorkOS 飞书私聊：「💬 DSH 回复」
  ▼
watch.py 确认完成 → 处理下一条
</pre>

</td>
</tr>
</table>

## ⚠️ 先设置电源（必须）

Windows **设置 → 系统 → 电源和电池 → 屏幕和睡眠**：

| 设置                               | 已接通电源 | 使用电池 |
| ---------------------------------- | ---------- | -------- |
| 在此时间后关闭我的屏幕             | 从不       | 从不     |
| 使我的设备在以下时间后进入睡眠状态 | 从不       | 从不     |

关闭屏幕会让 Windows 进入新型待机（Modern Standby），暂停 `watch.py`、DSH 和网络。睡眠、休眠也一样。请把上表全部设为“从不”，不要手动关屏或合盖。锁屏不影响，修复的时候会自动解锁。

## 准备

- Windows 10/11、**Python 3.11+**
- 影刀客户端已登录**修复账号**
- 安装 xbot-cli `0.13.0`（需单独安装；本项目只包含使用说明）：`xbot-cli info --json` 能正常返回。项目地址：https://github.com/wn0x00/xbot-cli
- DSH Desktop（DeepSeek Harness）：[https://www.deepseek.com/harness/](https://www.deepseek.com/harness/)，以及已打补丁的 `dsh-api-gateway`、`dsh-plugin-feishu-im`
- 编辑 `%LOCALAPPDATA%\yingdao-selfheal\.env`，填写必要信息

首次部署和 DSH/插件升级后的补丁处理，按 [`INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md) 操作。升级后先跑自检，不要直接硬套旧补丁。

临时文件、截图统一放在 `_temp/`，不会提交到 Git。

## 更多

- 安装、配置、排障：[`setup/INSTALL.md`](.agents/skills/yingdao-selfheal/setup/INSTALL.md)

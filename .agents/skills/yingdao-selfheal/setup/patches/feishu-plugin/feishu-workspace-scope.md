# 飞书插件：审批/提问卡片按工作区过滤（本机定制）

## 为什么

DSH Desktop 的 `dsh-plugin-feishu-im` 把审批（`approval/request`）和结构化提问
（`user-questions/request`）监听器注册为全局 waterfall 前置监听器。只要设置里
`notify.approval` / `notify.question` 为 true、`answerMode: feishu`，任何工作区的会话
都会把卡片发到 `homeChatId` 对应的飞书对话。插件自带的「授权通知」开关是全局的，没有
按工作区/文件夹筛选的设置。

本机的使用约定：**只有 RPA 工作区里的会话走飞书；其他工作区使用 DSH Desktop 的本地审批/
提问界面。** 自愈任务仍在 RPA 工作区，飞书授权闭环不变。

## 生效范围

- 目标文件：`%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-plugin-feishu-im\lib\answers.js`
- 当前基线：`dsh-plugin-feishu-im` **1.16.1**。
- 判断字段：`state.json` 的 `sessionCwd`（本机为
  `<你的 RPA 工作区路径>`）与会话的
  `request.agent.session.header.cwd`。
- 在范围内：等于 RPA 根目录或其后代子目录（Windows 忽略路径大小写）。
- 其他目录、缺失 cwd、空 cwd、路径前缀类似 `RPA2`：一律 `return next()` → DSH 本地界面。
- 改动监听器：`onApproval`、`onQuestions`。辅助函数 `isFeishuWorkspaceSession` 同文件导出。
- 未改：`notify.*` 设置、`answerMode`、`sessionCwd`、权限模式、飞书普通消息入站、
  自愈任务派发、`notify.py` 群 webhook、`authorize.py` 的卡片转发。

## 重打补丁（插件升级/重装后）

补丁只存在 profile 的 `node_modules` 里，插件升级/重装可能覆盖它。逻辑和基线副本保存在
本目录的 `feishu_scope_patch.py`，升级后执行：

```bash
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_scope_patch.py --check
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_scope_patch.py
```

- `--check`：三个标记（`isFeishuWorkspaceSession`、`approval-delegated-local`、
  `question-delegated-local`）齐全退出 0，否则退出 1。
- 默认应用：幂等；已打补丁不改；未打则先在插件同目录留
  `answers.js.bak-pre-rpa-filter-<YYYYMMDD-HHMMSS>`，再写回。
- `--dry-run` 只预览；`--file` 可指向副本做验证。
- 如果新版插件源码不再有唯一落点（`const tool = request.toolName || 'tool'` 和
  `const questions = Array.isArray(request.questions) ? request.questions : []`），脚本退出 2
  且**不写文件**。此时按下面「必须保留的行为」把过滤逻辑人工移植到新版对应监听器，不要
  用整文件覆盖的方式跨版本硬套。
- 打完必须**重启 DSH Desktop**；已有挂起飞书卡片不会被撤回，仍要处理或等待超时。

### 必须保留的行为

1. 在读取 `state`、检查 `notify.*` 开关之后，进入发卡逻辑之前做过滤。
2. `approval/request` 用会话 `request.agent.session.header.cwd` 与 `state.sessionCwd` 比边界；
   非 RPA 走 `return next()`。不要影响 RPA 会话原有的授权/完全权限模式。
3. `user-questions/request` 同样过滤；非 RPA 走 `return next()`，本地问题控件会接管。
4. 取不到工作目录时默认**不发飞书**（安全默认）。
5. Windows 路径需规范化反斜杠并忽略大小写；必须按目录边界比较，不能只做字符串前缀。

### 基线校验值

- 原始 `answers.js`（v1.16.1，未含任何本机过滤）SHA-256：
  `13b80b39a7e2cfc6f73d6162942fd9eca1504c9e0e55920e910920e940eac4c7`
- 加过滤后的 `answers.js` SHA-256：
  `d1f2a3fcb8dabf350f0009bc074a3030819d374bf2784e6d756f823cc82271cf`
- 已做过：在原始副本上运行脚本，产物与运行中已打补丁文件逐字节一致；再次运行脚本提示已打补丁。
- 监听器无网络测试（mock Feishu send）：非 RPA 会话的 approval 与 question 都只调用本地
  `next()` 一次、不尝试发飞书卡片；路径单测覆盖 RPA 根/子目录/小写盘符、`RPA2` 前缀碰撞、
  其他工作区、缺失/空路径。

## 设置在哪里看

插件设置（DSH Desktop → 设置 → 飞书 IM）仍保持原来的全局值，因为过滤是代码级按目录的：
`notify.approval=true`、`notify.question=true`、`answerMode=feishu`。这些设置决定监听器
是否启用；目录过滤决定启用后某会话是否发飞书。**不要为了避开非 RPA 卡片把
`notify.approval`/`notify.question` 关掉**，否则补丁和 RPA 飞书卡片一起失效。

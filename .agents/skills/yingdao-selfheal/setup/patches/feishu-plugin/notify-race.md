# 飞书插件补丁：进度卡覆盖最终回复的竞态

## 现象与根因

飞书私聊发起的长轮次里，进度卡在 `turn/end` 后偶尔一直停在「⏳ DSH 正在处理…」，
最终回答已经写入会话记录，但卡片文字仍是最后一条 160 字预览。

根因在 `dsh-plugin-feishu-im/lib/notify.js` 的本地实时进度卡实现：

- `progressFlush()` 更新进度卡与 `deliverFinalReply()` 更新最终回复，PATCH 的是同一个
  `message_id`。
- `turn/end` 只清除了尚未触发的计时器，没有等待已经发出的进度 `PATCH`；
  `progressFlush()` 在 `await readState()` 之后也没有重新检查 `p.closed`。
- 因此迟到的进度更新可能晚于最终回复落地，把「💬 DSH 回复」覆盖回「⏳ DSH 正在处理…」；
  或者并发 PATCH 令最终更新失败。

2026-12-15 实际发生的一轮：`turn/end` 为 19:57:37.376，飞书该卡最后更新时间是
19:57:38.115，标题仍是处理中；会话记录里的最终回答完整（669 字）。用同一最终卡片
重新 PATCH 同一消息成功，排除了飞书内容长度/格式问题。

## 补丁位置与基线

- 目标文件：`%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-plugin-feishu-im\lib\notify.js`
- 插件版本：`dsh-plugin-feishu-im@1.16.1`
- 前置状态：本机 1.16.1 的 `notify.js` 已包含本地「实时进度卡」补丁（`progressFlush`、
  `deliverFinalReply`、`dropProgress` 等函数）。
- 补丁前快照：`baselines/v1.16.1-local-progress/notify.before-race-fix.js`
  - SHA-256 `79ef65cb021211e270f9c131e6515f9a9155f97ff786b168a9cf105e86ae674e`
- 补丁后快照：`baselines/v1.16.1-local-progress/notify.after-race-fix.js`
  - SHA-256 `165fdfff0e6f0c3b53dfeba99c1aa52c871f13f610679367801c10ebf6087de1`
- 当时插件目录备份：`lib/notify.js.bak-pre-race-fix-20261215`（只作当前版本即时回滚；
  插件升级/重装可能清掉 `node_modules`，不能把它当长期存档）。
- 同时把修复结果「补充修复：已完成」标绿的改动在自愈脚本 `selfheal.py` 的
  `_color_result()`，属于自愈逻辑，不在本插件补丁内。

## 改动

只改 `notify.js` 中进度卡结束阶段，不改请求格式、业务逻辑或轮次调用方：

1. `progressFlush()` 用 `p.flushPromise` 跟踪在途进度刷新（替代 `p.flushing` 布尔位）；
   在 `await readState()` 后复查 `p.closed`，轮次已结束就不再发出进度 PATCH。
2. `deliverFinalReply()` 先把 `p.closed` 置真，清掉 `timer`/`kick`，按对象身份从
   `progress` Map 摘掉旧卡；等待 `p.creating` 和 `p.flushPromise` 都完成后再写最终回复。
3. `dropProgress()` 同样先摘 Map，再等待 `p.creating`/`p.flushPromise`，最后删除卡片，
   避免取消或失败后迟到的进度 PATCH 把卡片写回。
4. 继续用 `progress.get(sid) === p` 校验对象身份，防止旧轮次的收尾误删下一轮的新进度对象。

没有新增计时器或子进程；每张活跃卡只多一个 Promise 引用。

## 升级/重装后如何重新打

在 RPA 工作区根目录执行：

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --check
```

- 退出码 `0`：补丁标记齐全，已打，不要重复写。
- 退出码 `1`：补丁缺失（通常被升级覆盖），执行：

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --dry-run
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --apply
node .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\tests\test_feishu_notify_race.mjs
```

- 退出码 `2`：锚点不唯一/缺失、或只有部分补丁标记；脚本不会写文件。说明新版源码已变化，
  按下面「必须保留的行为」人工移植到新版，不要直接拿旧快照覆盖新版。

其他选项：

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --revert
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --file D:\path\to\notify.js --check
```

`--apply`/`--revert` 写前会在目标文件旁生成带时间戳的备份；补丁幂等。
**写入后必须重启 DSH Desktop（或重新加载插件）**，当前正在运行的 Node 进程不会热加载。
重启前建议确认没有正在进行的飞书轮次。

## 如果新版源码已经变了

`notify.js` 来自 upstream 时很可能没有「实时进度卡」这段本地代码；本补丁是建立在该本地
功能上的增量修复，不是独立完整的进度卡实现。升级后先 diff 新旧文件：若新版的
`progressFlush`/`deliverFinalReply`/`dropProgress` 仍在（仅行号/注释变化），可更新本脚本
里的锚点后重跑；若整段功能被移除，先恢复/适配之前的进度卡本地补丁，再补本修复，
不要在未核对新版差异时整文件覆盖。

必须保留的行为：

1. 进度刷新入口在关闭后不再开始新的 PATCH；每次 `await` 之后、调用 `updateCard` 之前复查关闭状态。
2. 最终回复先停止计时器、按对象身份摘除当前进度对象，再等待在途 `progressFlush`；
   最后才发送最终 `updateCard`。
3. 取消/失败收尾 `dropProgress` 同样等待在途刷新后再删除消息。
4. 并发存在多轮时，旧轮次的收尾不能用 `progress.delete(sid)` 无条件删掉新轮次对象。

## 回归测试

`tests/test_feishu_notify_race.mjs` 使用完全 mock 的 `fetch` 和临时 `DSH_HOME`：
不请求飞书、不写真实 `message-sessions.json`。三个场景：

1. 进度 PATCH 卡在 mock 延迟中，`turn/end` 后最终 PATCH 必须等待，且最终回复最后写入；
2. `progressFlush` 在 `await readState()` 期间轮次结束：释放后可写最终回复，但不会再有迟到的进度 PATCH；
3. 取消轮次：等待在途刷新 → 不 PATCH → 删除进度卡。

同一测试对备份的旧代码会在场景 1 失败（最终 PATCH 与进度 PATCH 同时在途），对补丁后的
代码三个场景全部通过。测试也可用环境变量 `NOTIFY_TEST_TARGET` 指向另一份 `notify.js`。

## 回退

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --revert
```

确认输出还原后的 SHA-256 并重启 DSH Desktop。回退前会保留带时间戳的已修补文件备份。

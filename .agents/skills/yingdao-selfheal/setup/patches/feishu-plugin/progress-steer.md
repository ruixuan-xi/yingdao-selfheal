# 飞书插件补丁：进度卡之后用户插话（steer）

## 现象

飞书私聊里进度卡已经发出后，用户又追加消息（插件默认按 `steer` 并入当前回合）。
回合结束时原实现把最上面那张进度卡 PATCH 成最终「💬 DSH 回复」，所以最终回复留在
追加消息上方，不在对话末尾。

## 改法

目标：`%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-plugin-feishu-im\lib\notify.js`。
前置：`dsh-plugin-feishu-im@1.16.1` + 本地进度卡 + `feishu_notify_race_patch.py`（已修竞态）。

1. `progressEnsure` 发进度卡时记录 `p.createdAt`。
2. `deliverFinalReply` 比较 `pendingReply.at`（最新一条飞书入站消息时间）和 `p.createdAt`：
   - 没有更晚的追加：保持原行为，把进度卡原地 PATCH 成最终「💬 DSH 回复」；
   - 进度卡发出后有追加：最终「💬 DSH 回复」用新消息发到下方；旧进度卡 PATCH 为灰色
     `已处理完成，见下方`（正文 `👇`）。不删除旧消息。
3. 新最终消息发送失败时退回原路径（旧卡原地更新），避免结果丢失。

对应补丁脚本：`feishu_progress_steer_patch.py`（幂等，可 `--check/--dry-run/--apply/--revert`）。
应用顺序：先 `feishu_notify_race_patch.py`，再 `feishu_progress_steer_patch.py`。

已打补丁的 `notify.js` 快照：`baselines/v1.16.1-local-progress/notify.after-steer-fix.js`
（SHA-256 `4d41d41c55eca8bfef03c51cf54093ca4cbccbc20ca51cb2642d155500e52393`）。
快照只用于核对/回滚记录，插件升级后请按锚点脚本检查，不要覆盖新版。

回归：

```powershell
node .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\tests\test_feishu_progress_steer.mjs
node .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\tests\test_feishu_notify_race.mjs
```

测试使用 mock fetch，不发真实飞书消息。**写入后需重启 DSH Desktop 或重新加载插件**；
正在运行的 DSH 会话不会热加载已改的 `notify.js`。

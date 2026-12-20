# 飞书插件本地补丁（`dsh-plugin-feishu-im`）

这里集中保存本机飞书 IM 插件的补丁记录和重打脚本，不放进自愈 skill，避免每次加载
`yingdao-selfheal` 都带入插件维护内容。只有插件升级/重装或怀疑补丁被覆盖时才需要处理。

| 补丁 | 作用 | 入口 |
|---|---|---|
| 进度卡与最终回复 PATCH 竞态 | `turn/end` 后等待在途的进度刷新，再写入最终「💬 DSH 回复」，避免卡片停在「正在处理」或被覆盖 | [`notify-race.md`](notify-race.md)、[`feishu_notify_race_patch.py`](feishu_notify_race_patch.py)、[`tests/test_feishu_notify_race.mjs`](tests/test_feishu_notify_race.mjs) |
| 插话后最终回复位置 | 进度卡发出后用户追加（steer）仍属同一轮：旧卡改「已处理完成，见下方」，最终「💬 DSH 回复」另发到追加消息下面；没插话仍原地更新 | [`progress-steer.md`](progress-steer.md)、[`feishu_progress_steer_patch.py`](feishu_progress_steer_patch.py)、[`tests/test_feishu_progress_steer.mjs`](tests/test_feishu_progress_steer.mjs) |
| 审批/提问卡片只对 RPA 工作区发飞书 | 其他工作区的审批/提问回到 DSH 本地界面，避免所有项目都发到同一飞书对话 | [`feishu-workspace-scope.md`](feishu-workspace-scope.md)、[`feishu_scope_patch.py`](feishu_scope_patch.py) |

前两条都改 `%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-plugin-feishu-im\lib\notify.js`，并且先打竞态补丁、再打插话位置补丁；第三条改 `answers.js`，互不覆盖。
写入后都要重启 DSH Desktop 或重新加载插件。
**回滚必须倒序**：先 `feishu_progress_steer_patch.py --revert`，再 `feishu_notify_race_patch.py --revert`。race 脚本若检测到 steer 标记会拒绝单独回滚并退出 2；steer 在缺少完整 race 前置时也会拒绝 `--apply`/`--check` 并退出 2，避免混合状态被当成“已打补丁”。

## 快速检查

在 RPA 工作区根目录：

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_notify_race_patch.py --check
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_progress_steer_patch.py --check
python .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\feishu_scope_patch.py --check
node .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\tests\test_feishu_notify_race.mjs
node .agents\skills\yingdao-selfheal\setup\patches\feishu-plugin\tests\test_feishu_progress_steer.mjs
```

若检查提示未打补丁（退出码 1），查看对应说明后在根目录执行相应脚本的 `--dry-run` / `--apply`。
`feishu_scope_patch.py` 默认动作即应用，也支持 `--check` / `--dry-run` / `--file`。
脚本均幂等；锚点对不上时会停手，不可盲覆盖新版文件。
`--check` 退出码：0=已完整打补丁；1=未打（race/steer 在 `check_dsh_env.py` 中按必需项 FAIL）；2=不完整/混合状态，需人工按倒序处理。

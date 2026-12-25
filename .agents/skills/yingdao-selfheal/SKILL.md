---
name: yingdao-selfheal
description: 影刀 RPA 调度失败或应用报错自愈：按 7 步排障，最小修改，用报错原始入参验收，发布并飞书通报。
---
# 影刀自愈（Agent 版）

## 铁律

- **工程文件只读**，只用 `xbot-cli` 改元素/流程与发布。默认只改定位或必要调用，不改业务逻辑、数据、默认值、流程结构；超范围停手或等人工明确授权。
- 先排根因再改，不用换定位掩盖；证据不足就停手。
- **排障基线只认云端已发布版本，不认本地草稿**：云端调度运行的是已发布上线版（通常为当时最新发版；若报错后又发过版，按发版时间锁定报错时在跑的线上版）。本机 Studio 当前打开的应用可能是 Development、旧草稿或尚未同步的本地内容，**不得用它代替线上发版来读原调用、原定位或判断根因**。下载/取源前先核对云端版本的 `isOnlineVersion=true`、`versionId`、发布时间；必须使用该已发布版本下载到独立工作副本作为基线。若客户端有更新的草稿，保留它、不要直接打开或发布它；若拿不到与线上版本号/版本 ID 一致的已发布包，停手写证据不足并请人工提供，不能拿本地草稿猜着修。
- 修好后在改动指令前留**最新一条 AI 自愈备注**；有入参的调度应用必须用**报错时实际入参**验收，不用默认值。
- 云桌面报错账号与本地修复账号分开写。
- **本次任务临时文件只写脚本分配的任务临时目录**（如 `cloud_inputs.json`、截图、日志等），**不要写项目根目录**；任务到终态会自动清理。

## 7 步修复

1. **读原调用（先锁定线上发版）**：`xbot-cli info --json` → `xbot-cli app versions <app_id> --json`，先找出 `isOnlineVersion=true` 的版本并记录 `version/versionId/updateTime/versionLog`（可用 `xbot-cli oapi app detail <app_id> --json`，不带 `--dev`，复核 `publishVersion/publishTime`）。**版本号最大的那条不一定是线上版**：若最大号是 Development，那只是草稿，不能当云端基线。从已发布线上版下载云包到独立工作副本，确认工作副本对应同一版本后，再 `flow list` → `flow source read <flow> --offset 1 --limit 200 --expect-app <app_id> --json`。不要在本机既有草稿上直接 `app open` 后就把它的源码/元素库当线上配置。记录流程/行号、原定位、输入、用途。copilot 通道只用 `flow source read/edit`；`flow visual` 报 `MCP_CAPABILITY_UNAVAILABLE` 正常。
2. **先排根因**：`python watch.py --evidence <jobUuid>` 取云端日志和截图（`state/evidence/<jobUuid>.json/.png`），再看页面模式、输入数据，翻 `app versions` 对照报错时间确认当时在跑的线上发版，区分它和之后生成的 Development 草稿。命中登录/验证码/锁屏、权限、依赖、表达式、业务逻辑、数据、页面未就绪或证据不足 → 停手，不硬改。截图/日志取不到就写证据不足，不拿本机或历史日志顶替。
3. **观察**：`xbot-cli web snapshot --browser chrome --json`（或 `web browser list --json`；iframe 用 `--frame <frame-ref>`）。用 AccTree + 真实 DOM + iframe；页面变化后重取 ref，折叠或截断不等于不存在。closed ShadowRoot 不支持就停手。
4. **业务身份 + 定位**：用订单号、租户、区域、原输入、业务行确认目标；`xbot-cli web xpath <ref> --browser chrome --json` 取单目标定位，多真实样本生成集合 XPath。优先 `type`/`class`/`role`/业务容器，不用 `placeholder`、`value`、`title`、`alt`、错误态 class；禁用 union 取首、按位置猜；`regular` 的 innerText 是包含匹配，按钮用精确文案 XPath；命中不等于业务正确。
5. **查询验证**：只读核对唯一命中及身份；集合看成员、字段、过滤、排序、分页，不能把“全部”缩成一个；不点击试错。`web eval` 引号会被 CLI 吃掉，用 `String.fromCharCode(34)` 拼；返回 0 也不能直接判元素消失。
6. **最小修改**：用 `xbot-cli selector search '名' --details --expect-app <app_id> --json`、`selector update <id> <ref> --expect-app <app_id> --json`、`selector create '名' <ref> --expect-app <app_id> --json`，或 `flow source edit <flow> --old '@before' --new '@after' --expect-app <app_id> --json`。selector 接口只认 Studio 当前打开的应用，别用 `tool studio call selector.list`；`selector update` 吃当前快照 ref，先回读，共享定位查全部引用，元素确实缺失才 create，不删旧建新；回读或重跑不过就恢复原定位。自动定位带 `placeholder` 时，用 `web selector <ref> --name <名> --locator-mode xpath --output sel.json` 改稳定 XPath，再 `selector update <id> --file sel.json --expect-app <app_id>`。中文参数用文件或 Python 传，不走 PowerShell。只有已确认的定位/必要调用可改，其它结构需人工授权；块签名不猜，`element_display` 缺元素返回 `False` 不抛错。
   - **必写备注**：仅修复成功时，在改动指令正前方加独立 `programing.comment`，正文 `AI自愈 YYYY-MM-DD HH:MM：<具体改动，原值→新值>`。同一指令再次被自愈修改，只更新这条为最新时间和改动，**只留最新一条**，不动人工备注。copilot 用 `flow source edit` 插入 `#NOTE(programing.comment.begin): {"block_id":N}`、`# AI自愈 ...`、`#NOTE(programing.comment.end)`；回读确认备注紧邻目标且入参正确。插入后块号顺延、块 UUID 重生成属正常。
7. **验收发布**：`flow check` → 在编辑版验证：无入参应用执行 `flow verify`，有入参应用按下条在编辑页面用实际入参运行（同一 job 最多真跑 2 次，先判副作用，能拆最小子流程就拆）→ 验证通过后再 `app save` → `app exit` → `app publish <app_id> --yes --log "自愈：..." --json` → `app versions` 确认 `isOnlineVersion=true`。**发版后只核对版本与上线状态，不再运行应用（不再 `task run`/`flow verify` 或由编辑页复跑）。** 发布前再次确认本次改动基于线上发版工作副本，没有把本机旧草稿/他人的 Development 内容夹带进去。必须核对原入口、真实输入、Out/业务回执；静态通过或碰巧跑通不算修好。`PUBLISH_NOT_CONFIRMED` 先查 versions，不自动重发。调度若钉版本，发布后还要改任务版本或设为跟随线上；发版需审核则写「已发布，待审核」。
   - **有入参**：当前 `flow verify` 无传参选项，会走默认值，不算验收。必须在发布前于编辑页面/编辑版用报错时实际入参运行并核对 Out/业务回执：从 `job.status(jobUuid).robotParams.inputs` 取 `name/value/type`（对象或 JSON 字符串先解析），原样写到本次任务临时目录的 `cloud_inputs.json`，逐项核对编辑页面实际入参与之相同。编辑版验证通过后再走发布；**发版后不再用 `task run` 或其它方式复跑补验收**。无入参才用无参方式。拿不到 `robotParams` 或编辑版无法带入实际入参，就写证据不足并停手，不用默认值代替，也不要先发布再实跑。

- 人工授权后继续修：不重新入队、不重复 `--done`；补发通报的 `result` 固定用「补充修复：已完成并发版vXX，YYYY-MM-DD HH:MM:SS 上线。」（改动/验法写进 `process`），并更新最新备注。

## 停手、通知与发现

- 停手：**任何停手（包括用户要求先停止修复）也都必须收尾：**先把报告 JSON 直接通过 stdin 传给 `notify.py --stdin`（未修好也要发）→ `watch.py --done <jobUuid>` 出队后才能结束本轮；不能只停止操作而让任务占着 `dispatched`、堵住后续错误。需要人一句话授权继续的，用 `notify.py --stdin --card action --job <jobUuid>` → `watch.py --waiting-auth <jobUuid>`，不出队，2 分钟不点默认停止。
- 只在最终结束把报告 JSON 直接通过 stdin 传给 `notify.py --stdin` 发一条唯一版式通报，不手写消息。报告 JSON 关键字段：`job_uuid`、`app_name`、`report_account`、`repair_account`、`source`、`times`、`errors`、`process`（根因｜改动｜验收，≤120 字）、`result`、`published`；修好了不写 `advice`，没修好只写人工动作。**`result` 只写固定结论，不写任何验收细节/解释**：成功并发布时固定为 `已完成并发版vXX，YYYY-MM-DD HH:MM:SS 上线。`；补充修复时固定为 `补充修复：已完成并发版vXX，YYYY-MM-DD HH:MM:SS 上线。`（改动、验法、其他说明全部放 `process`）。`skip_apps.txt` 命中的应用在 watch 轮询入口就直接过滤：**不入队、不写报错台账**（也不会产生 WorkOS/DSH 任务）；之后加入名单的待处理项清出队列但不补写台账。
- 失败发现**只靠本地 `watch.py` 每 60 秒轮询开放平台**（控制台调度失败）；影刀任务运行回调已移除，无需配置回调 URL 或 token。轮询最多慢约 1 分钟；仍需外网、有效 AK/SK、watch 常驻。
- 派发/配置/安装/WorkOS 细节仅在需要排障时查 `setup/INSTALL.md`、`setup/WORKOS.md` 和脚本注释，日常修复不用加载。

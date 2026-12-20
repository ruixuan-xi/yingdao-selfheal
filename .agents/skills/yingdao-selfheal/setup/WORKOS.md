# WorkOS Agent 派发后端（可选）

`yingdao-selfheal` 支持两种派发后端，**每个部署选一种**，切换只影响之后的新错误：

| `DISPATCH_BACKEND` | 首次由谁触发本地 DSH | 你在哪跟 Agent 对话 |
|---|---|---|
| `local_feishu`（默认，现有流程） | 本地 watch 以你的飞书用户身份发消息给本地 DSH 的飞书插件（「影刀修复助手」） | 与本地 DSH 机器人私聊 |
| `workos` | 本地 watch 以你的飞书用户身份私聊 **WorkOS 绑定的飞书机器人** → WorkOS Agent 调自定义连接器 → 本地 bridge → 本地 DSH | 与 WorkOS 机器人私聊，可继续追问/修改 |

两种模式共用同一套 `watch.py` 60 秒轮询、`repair_queue.jsonl`、证据、台账和自愈步骤。
**同一个错误只走一个后端**；切换时在途任务继续按记录的后端完成，watch 的 busy 门会等它结束。

## 1. 链路与队列语义

```text
watch.py 每 60 秒轮询
│ 新错误 A：以用户身份私聊 WorkOS 机器人（前缀 /new + NEW_INCIDENT + job_uuid；每条新错误开一个新会话）
  ▼
WorkOS Agent ──submit_selfheal_job（只调一次）──▶ 公网 rpa-bridge ──▶ 本地 DSH 新建会话并修复
│ 回复“已转交本地 DSH，完成后会直接通知你”后结束，不轮询
  ▼
本地 watch.py 监控 DSH 任务；DSH 运行中 notify.py --relay 更新台账、保存报告并发飞书群 Webhook 通知
  → DSH 运行期间读取本地 session 事件，用同一个 WorkOS 机器人私聊发蓝色「⏳ DSH 正在处理…」进度卡并原地 PATCH
     显示「第 N 步 · 已用 X 秒」+ 最近工具/回答摘要（和 local_feishu 插件同样式）
  → 任务 done 后，把同一张进度卡 PATCH 成「💬 DSH 回复」
     副标题：<工作区> › <本地 DSH 话题名>；正文：DSH 原始最终回答 final_output；不引用原报错消息
```

- watch 派发 A 后把 A 记为 `dispatched`（`backend=workos`），在本地 DSH 任务 `done/failed` 之前**一直算 busy**。
- 期间轮询到的新错误 B、C 只追加进本地 `repair_queue.jsonl`，**不会发给 WorkOS**；A 完成后下一轮才发送 B。B 是新的 `job_uuid`，本地为它新建 DSH 话题。
- 本地 bridge 的 `submit` 还会校验：只接受当前已派发给 WorkOS 的 job、同一 `job_uuid` 幂等、另一 job 占用时返回 `busy`。不依赖 WorkOS 或大模型自己排队。
- WorkOS 模式下 `watch.py` 会在消息发出 **5 分钟**仍没收到 `submit` 时把该条标失败并释放 busy（防止云端机器人没触发导致队列永久卡住）。
- `watch.py` 每轮还会自己调一次本地 DSH 任务状态（不依赖 WorkOS Agent 是否继续轮询）：DSH 一结束就落终态释放 busy。WorkOS 任务结束后默认留 **20 秒**追问优先窗口（`WORKOS_DONE_GRACE_SECONDS`，设 0 关闭），期间新错误继续在本地排队，让你有机会先对刚修好的内容继续追问/修改。
- 用户在 WorkOS 里对**已完成**任务追问/要求修改时，bridge 的 `followup` 会重新占住 busy，再把消息发回**同一个 DSH 会话**；此时新错误继续在 watch 队列等待，避免和手动追问同时抢 Studio。
- **实时进度**：WorkOS 触发的 DSH 会话不是飞书入站轮次，本地飞书插件不会为它建进度卡。为此 `scripts/dsh_progress.py` 在 watch/bridge 进程里起一个 1 秒后台线程，读取 `~/.dsh/sessions/*/<session-id>/session.v4.jsonl.zstd` 的持久化事件（turn/start、step/start、tool/call、assistant/message、turn/end），用同一个 `WORKOS_BOT_FEISHU_*` 机器人发和插件同款的蓝色「⏳ DSH 正在处理…」卡片（副标题 `rpa › 本地话题名`，正文 `**第 N 步 · 已用 X 秒**` + `⚙ 工具：说明` / `💭 摘要`），约 1.2 秒后或首次工具调用出现才发，更新最多 2.5 秒一次。完成时 `deliver_dsh_reply` 把**同一张卡 PATCH 成最终「💬 DSH 回复」**；若进度卡发出后运行中又收到追问（steer），旧卡改成灰色「已处理完成，见下方」，最终「💬 DSH 回复」另发一条到追问下面；没有进度卡（很短的任务）则照旧新发最终卡。需要 Python 包 `zstandard`（`setup/requirements.txt` 已列出）。
- **WorkOS 派单消息 = 转发指令 + 实际发给 DSH 的原文**：`dispatch.build_workos_message` 只保留一小段给 WorkOS Agent 的转发/追问指令，下面的「发给本地 DSH 的消息」就是 `dispatch.build_prompt(..., workos=True)` 的紧凑原文；派发时把这段原文写进 `repair_status` 的 `workos_dsh_prompt`，bridge `submit_job` 原样使用它（旧在途任务没存时回退重新生成），所以可以仅凭 WorkOS 聊天记录中的那段原文定位 DSH 里对应的消息。

## 2. 本机配置

在 `%LOCALAPPDATA%\yingdao-selfheal\.env`（或 `YINGDAO_SELFHEAL_HOME` 对应目录）设置；模板见
`templates/.env.example`：

```dotenv
DISPATCH_BACKEND=workos

# 你与「绑定 WorkOS Agent 的飞书机器人」私聊的 chat_id（oc_ 开头）
WORKOS_CHAT_ID=

# WorkOS 自定义连接器专用的 X-Bridge-Token；与主 BRIDGE_TOKEN 分开，最小权限
WORKOS_BRIDGE_TOKEN=

# 可选：修复完成后的追问优先窗口（秒，默认 20；0=关闭）
WORKOS_DONE_GRACE_SECONDS=20

# 截图里“影刀RPA元素修复助手（通过WorkOS）”同一个飞书应用的 App ID / App Secret。
# 只用于任务 done 后以这个 WorkOS 机器人身份私聊发送独立的「💬 DSH 回复」卡片（不引用原消息）；
# 密钥只写本机运行目录 .env，不入库、不发飞书、不回显。
WORKOS_BOT_FEISHU_APP_ID=
WORKOS_BOT_FEISHU_APP_SECRET=
```

还需要原本的 `DSH_API_KEY`、`RPA_WORKSPACE_PATH`（以及由 `scripts/workspace_setup.py` 按这个路径生成的 `DSH_WORKSPACE_ID`）、`BRIDGE_PUBLIC_URL`、`BRIDGE_TOKEN`、隧道与 keepalive 正常。WorkOS 自愈和闲聊提交前都会校验 `DSH_WORKSPACE_ID` 对应目录等于 `RPA_WORKSPACE_PATH`，不一致直接拒绝。
`WORKOS_BRIDGE_TOKEN` 只允许调用 `local.selfheal.submit / status / followup / chat.new / chat.send` 五个中继接口。bridge 只保留这五个中继接口和 `/health`；旧 `publish`、`apply_repair`、`edit_flow`、`/ui` 等入口已经删除。

`WORKOS_CHAT_ID` 的找法：用当前派单用的同一个飞书用户身份（`lark-cli` 的 `rpa-selfheal` profile / `--as user`），列出与 WorkOS 机器人的单聊会话并取其 `chat_id`；不要填群 chat_id（群聊需要 @，和私聊触发语义不同）。填入前可先发一条测试消息确认机器人有回复。

改完后重启 `keepalive` / `watch`。切回本地模式只需把 `DISPATCH_BACKEND` 改回 `local_feishu`（或删掉该行）再重启；本地模式下 keepalive 只常驻 watch/authorize，不会启动 bridge 或隧道，不需要服务器或公网 URL。

## 3. 安装 WorkOS 自定义连接器

1. 生成供 WorkOS 导入的 OpenAPI 文件：

   ```powershell
   python .agents\skills\yingdao-selfheal\scripts\workos_export_openapi.py
   ```

   读到运行目录的 `BRIDGE_PUBLIC_URL` 后写到
   `%LOCALAPPDATA%\yingdao-selfheal\state\workos-selfheal-openapi.yaml`。文件只有接口描述，没有 token 值。

   > **Base URL 只显示域名是正常的**：WorkOS 导入连接器时只把 `servers.url` 的 scheme+host 作为 Base URL，会丢掉 URL 路径。生成脚本已把 `https://<你的域名>/rpa-bridge` 拆成 origin `https://<你的域名>`（Base URL）+ 路径前缀 `/rpa-bridge`（写进各操作的 path）。如果你导入过旧 YAML 且调试返回 404/HTML，请重新生成脚本并重新导入；新文件的 Base URL 应保持 `https://<域名>`，不要再手工加上 `/rpa-bridge`。

2. 打开 WorkOS → **连接器**（个人或团队空间）→ 右上角 **导入 HTTP API** → 上传该 YAML。
   工具集名称应为 **WorkOS-DSH桥接**（WorkOS 与本地 DSH 之间的影刀自愈桥接，底层走 RPA-bridge 公网入口；Agent 工具名称可用自动生成或手工填 `yingdao_selfheal_bridge`）；
   **3.4.0 版生成四个工具**：`submit_selfheal_job`、`send_selfheal_followup`、`new_dsh_chat`、`send_dsh_chat_message`。`get_selfheal_status` 已从 WorkOS 连接器移除（本地 bridge 接口保留给人工调试）；WorkOS Agent 不查状态，用户发的每条消息（包括“查进度”、`ok`、闲聊）都原样转交 DSH。旧连接器请停用/替换。

3. **授权配置**选择 API Key：
   - 参数名/Header：`X-Bridge-Token`
   - 值：本机 `.env` 里的 `WORKOS_BRIDGE_TOKEN`

4. 调试连通性：用 `submit_selfheal_job` 传一个不存在的 `job_uuid`，应返回
   `ok:false, error:not_found`（不会提交任何真实任务；能返回说明 HTTPS、隧道、token 都通了）；`401/unauthorized` 是 token 没对上。
   调试通过后**发布连接器**（保存草稿不等于发布）。

## 4. 配置 WorkOS Agent 与飞书渠道

1. 在 WorkOS 里创建/选择一个云端 Agent，把 `templates/workos-agent-instructions.md` 的内容放进
   「AI 工作规范 / 人设」（或做成技能绑定）。该规范要求它：
   - 看到 `【影刀自愈派单｜NEW_INCIDENT】` 才对当前 `job_uuid` 调 `submit_selfheal_job`；
- 调一次 `submit_selfheal_job` 后简短回复“已转交本地 DSH，完成后会直接通知你”并结束本轮；**不自动调用状态工具、不轮询**；
- 最终结果由本地 DSH 完成后，用同一 WorkOS 飞书机器人私聊发一张独立卡片「💬 DSH 回复」，样式复刻本机 DSH 飞书插件的蓝色卡片：副标题显示本地 DSH 话题名，正文是 DSH 原始最终回答 final_output，**不引用原报错消息**；WorkOS Agent 不再发最终报告；
   - 自愈任务提交后，用户在这个会话里发来的每条消息（包括查进度、`ok`、继续、追问）都走一次 `send_selfheal_followup`，message 用用户原话；不筛选、不查状态、不自己回答、不新建话题。
2. 在 Agent 的「构建 → 连接器」添加刚发布的连接器，按需设置 API Key 授权方式（个人/团队/静态）。
3. 发布 Agent；进入「接入 → 飞书」，选择/绑定 WorkOS 机器人的应用授权并启用。
   访问范围为能看到该机器人的你的账号（或目标客户账号）即可；你需要先在这个机器人私聊里能正常收到回复。
4. **运行方式选「同一任务」**：同一会话里你可以继续追问、让它修改；每条自动派单以 `/new` 开头，会让 WorkOS 为这条新错误新开一个会话，不会混进上一个错误的对话。下一条新错误只会在上一条结束后才发来，并再次 `/new` 开新会话。
5. 在飞书里直接私聊这个 WorkOS 机器人进行对话（不要和本地「影刀修复助手」混着用）。

## 5. 本地飞书插件要不要开关

- `local_feishu` 模式：本地 DSH 的飞书插件必须启用在线；WorkOS 渠道可以留着不用。
- `workos` 模式：**本地飞书插件不需要卸载，也不需要手动关闭**；watch 不再往它的会话发消息，它就不会触发自动修复。
  WorkOS 机器人和本地机器人是两个独立飞书应用，消息不会串。WorkOS 模式下的「💬 DSH 回复」卡片用 `WORKOS_BOT_FEISHU_APP_ID`/`_APP_SECRET` 对应的 **WorkOS 机器人同一个飞书应用** 发送到你的 WorkOS 私聊，不是本地机器人；两套 App ID/Secret 不要混用。
- 但客户不要给非当前后端的机器人发消息：在 `workos` 模式下私聊本地机器人仍会直接开一个不计入队列的本地 DSH 会话，可能和自动修复抢 Studio。要严格隔离，可在飞书/DSH 侧隐藏或停用非当前机器人入口。
- **WorkOS 会话里不要调用 `ask_user_question` 等 DSH 原生交互工具**：这类卡片走本地飞书插件绑定，会出现在本地「影刀修复助手」的会话里，而不是 WorkOS 绑定的机器人。需要向用户确认或给选项时，直接写进本轮最终回复，由 WorkOS 中继以「💬 DSH 回复」送达；用户从 WorkOS 回复后 bridge 会追加到同一个 DSH 会话。`notify.py --stdin --relay` 仍按原规则发群 Webhook/更新台账，不负责投递这类交互卡。**代码层兜底（2026-12-19）**：本地飞书插件现在按 `workos_jobs.json` / `workos_chats.json` 的 `session_id` 识别 WorkOS 会话，来自这些会话的 `user-questions/request`（含 CUA 应用授权表单）与 `approval/request` 在发卡前就会被拦截，不会再落到本地机器人；`ask_user_question` 返回错误并提示把问题写进最终回复。此隔离只针对 WorkOS 来源会话，`local_feishu` 会话的双向表单不受影响。
- **WorkOS 任务的结束通报**：按任务提示词用 `notify.py --stdin --relay`，不调用 `watch.py --done` / `watch.py --waiting-auth`，也不使用 `--card action` 授权卡；进度卡、闲聊、追问与队列细节见本文件前文，日常修复不需要读取本文件。
- **锁屏自动解锁**：WorkOS 模式下 watch 只是先通知云端；实际由 `workos_relay.submit_job` 在本地 DSH 会话创建之前调用 `screen_ready.ensure_screen_ready()`（使用公共配置 `SCREEN_UNLOCK_YINGDAO_APP_UUID`）。正常亮屏且未锁屏走毫秒级 Python 快速探测并直接放行，只有锁屏/灭屏/无法确定时才启动 `Ensure-ScreenReady.ps1`。锁屏且未配置或解锁失败时会返回 `screen_not_ready`，不会在锁屏状态下继续派发。普通 WorkOS 闲聊和追问不触发自动解锁；也没有“报错后再解锁”的兜底。
- WorkOS 模式下 `notify.py --relay` 仍会像 local_feishu 模式一样发送 **FEISHU_WEBHOOK_URL 的飞书群 Webhook 通知**（格式化报告），并更新台账、保存报告；它不再发本地机器人卡片、不再引用回复原报错消息。独立的「💬 DSH 回复」卡片由任务 done 后的 `deliver_dsh_reply` 发送：`dsh_reply_delivery` 按轮次+原始回答哈希记录 `message_ids`，同一轮只发一次，网络/飞书临时失败由 watch 每轮最多重试 20 次。

## 6. 本地 DSH 的话题命名与追问

- **只有新错误首次 `submit` 才新建 DSH 会话**：本地 bridge 在创建时用创建时刻的本地时间 + 应用名命名，格式
  `YYYY-MM-DD HH:MM:SS | [应用名]自愈`（见 `dispatch.new_session_title`）。同一 `job_uuid` 重试 `submit` 返回原会话，不重命名。
- 本地飞书插件模式的新会话标题也统一使用派发时刻的本地时间 + 应用名。
- 用户追问/要求修改走 `send_selfheal_followup(job_uuid, message)` → `followup_job` 用 DSH API 把消息追加到**同一个 session_id**，不新建话题；运行中用 `steer`，完成后用 `followup`。本轮需要通报时，把报告 JSON 直接通过 stdin 传给 `notify.py --stdin --relay`。无论是否发通报，本地都会用该轮 DSH 原始最终回答发「💬 DSH 回复」卡片。
- 另一条错误正在占用 DSH 时，`followup` 返回 `busy`，由 WorkOS Agent 如实告诉用户等待；不会并发操作 Studio。

## 6.5 用飞书 `/new` 和本地 DSH 闲聊

- WorkOS 连接器更新到 **3.4.0**（四个工具：`submit_selfheal_job`、`send_selfheal_followup`、`new_dsh_chat`、`send_dsh_chat_message`；不再暴露状态工具），并把 `templates/workos-agent-instructions.md` 新的人设更新到 WorkOS Agent。
- 用户在 WorkOS 飞书私聊发 `/new <消息>`（且不含 `【影刀自愈派单｜NEW_INCIDENT】`）→ WorkOS 新会话 → Agent 调一次 `new_dsh_chat(message=去掉 /new 的原话)` → 本地 `workos_chat.py` 用 **不传 title** 的 `POST /sessions` 新建 DSH 会话并提交原话；**标题由 DSH 自己生成**，不写固定标题。
- 工具返回 `chat_id`；同一 WorkOS 会话后续**每条**消息（包括查进度、`ok`、继续、普通闲聊）由 Agent 调 `send_dsh_chat_message(chat_id, message=用户原话)`，发回同一个 DSH `session_id`。**运行中用 `mode=steer` 插进当前回合**（继续更新原进度卡），已完成则用 `mode=followup` 开同一会话的下一轮；都不新建 DSH 会话。
- 这是独立闲聊通道（`state/workos_chats.json`）；不占自愈队列 busy、不写报错台账、不走自愈 `submit/followup`。后台轮询由 bridge 进程负责，bridge 重启会恢复未完成的闲聊任务。
- DSH 运行期间，`workos_chat.py` 读取本地 session 事件，用同一个 WorkOS 飞书机器人发蓝色「⏳ DSH 正在处理…」进度卡（步数、已用时间、最近工具/回答摘要），原地 PATCH 更新；完成后最终「💬 DSH 回复」新发到下方，旧进度卡改成灰色「已处理完成，见下方」指路提示。最终卡副标题 `<工作区> › <DSH 自动生成的标题>`，正文是 DSH 原始最终回答。
- OpenAPI 重新生成命令不变：`python scripts/workos_export_openapi.py`。WorkOS 连接器需要新增/替换工具并重新发布（注意保留已有授权和自定义工具名；如工具名不是 operationId，Agent 人设里对应改成实际名称）。

## 6.6 WorkOS 附件转发（v3.4.0）

- 用户在 WorkOS 飞书会话发图片/文件时，Agent 不再只转述图片内容：调用 `new_dsh_chat` / `send_dsh_chat_message` / `send_selfheal_followup` 时带 `attachments` 数组（最多 8 个）。纯图片/文件时 `message` 传空字符串。
- `attachments` 每项支持两种来源：`{"url": "<可下载的 http(s) 地址>", "filename": "x.png", "media_type": "image/png"}`，或 `{"message_id": "om_...", "image_key": "img_..."}`（文件用 `file_key`）。后者由本地 bridge 用 `WORKOS_BOT_FEISHU_*` 凭据调飞书消息资源接口下载。
- 实测（2026-12-19）：让 WorkOS Agent「先用 Delivery 工具把图片转成在线链接」后，它会调 Delivery 拿到 URL，再在 `send_dsh_chat_message` 的 `attachments[].url` 传进来；本地下载到的文件 SHA256 与用户发出的原图一致。人设在有图片/文件时统一引导这条 `Delivery → url` 路径。
- `workos_attachments.py` 负责下载到 `<运行目录>/uploads/workos/<日期>/`、校验大小和类型；只允许公网 http(s) 地址（测试时可用 `WORKOS_ATTACHMENT_ALLOW_PRIVATE=1` 放行本机）。图片（png/jpeg/webp/gif）以 base64 放进 DSH `/api/dsh/task` 的 `images` 字段，DSH 与原图附件一样把它作为视觉输入；其它文件用 `DshClient.upload_file()` 落到工作区 `.dsh-uploads/` 并把 relativePath 追加在消息末尾。
- OpenAPI 版本升到 **3.4.0**，新增 `Attachment` schema 和三个工具的 `attachments` 参数（3.3.0 的 `feishu_recent` 飞书兜底已按用户要求删除，不再读取飞书历史消息）；WorkOS 侧需要重新导入 `state/workos-selfheal-openapi.yaml` 并把人设更新为 `templates/workos-agent-instructions.md` 的内容。

## 7. 排障

| 现象 | 排查 |
|---|---|
| 派单后一直没反应，5 分钟内本地释放 | 飞书用户身份是否发到正确 `WORKOS_CHAT_ID`；WorkOS Agent 的飞书渠道是否启用；人设/skill 是否让它调用 `submit_selfheal_job` |
| WorkOS 工具返回 `unauthorized` / 401 | 连接器 API Key 是否 `X-Bridge-Token: <WORKOS_BRIDGE_TOKEN>`；本机 tunnel/bridge 是否在线；改过 token 是否重启 bridge |
| `not_dispatched` | 当前 job 还未轮到（前面有任务在修）或后端不是 `workos`；不要绕过队列换 job_uuid |
| `busy` | 另一个修复或用户追问正在占本地 DSH；等它结束后重试 |
| `dsh_session_failed` / `dsh_unavailable` | 本地 DSH Desktop 是否运行、API 网关是否开启、`DSH_API_KEY` / workspace 是否有效、`endpoint.json` 是否更新 |
| `done` 但 `report_saved=false` 或没有「DSH 回复」卡片 / 群通知 | 本地 DSH Agent 没成功调用 `notify.py --relay`；`WORKOS_BOT_FEISHU_APP_ID/SECRET` 不对、机器人无 `im:message` 权限，或 `FEISHU_WEBHOOK_URL` 不对。看 `workos_jobs.json` 的 `dsh_reply_delivery` 与 watch 日志重试结果 |
| 没有实时进度卡（但最终有 DSH 回复） | 确认 Python 可 `import zstandard`；看 `workos_jobs.json` 的 `progress_card` 是否记到 `message_id`；看 `~/.dsh/sessions/` 是否存在当前 `session_id` 的日志，以及 watch/bridge 是否在运行（进度线程由它们启动）；`WORKOS_BOT_FEISHU_*` 必须有更新自己发出的卡片权限 |
| 想查本地中继状态 | `python scripts/workos_relay.py`（只读列出 job/phase/session/task）；运行日志看 `logs/watch.log`、`logs/keepalive.log` |

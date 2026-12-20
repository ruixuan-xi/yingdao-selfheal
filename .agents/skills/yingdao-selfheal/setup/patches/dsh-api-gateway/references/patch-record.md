# dsh-api-gateway 兼容性补丁记录

| 项目 | 值 |
|---|---|
| 生成时间 | 2026-12-13（Asia/Shanghai）；2026-12-20 补记 fix11–fix13 与改名脚本 |
| 目标插件 | `dsh-api-gateway` **23.0.3**（npm `latest` 也是 23.0.3） |
| 目标运行时 | DeepSeek Harness **0.3.0-rc.1**，profile = `desktop` |
| 插件安装目录 | `%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-api-gateway` |
| 补丁文件 | ①–⑨ core + fix10 + fix11 + fix12 + `gateway_session_rename.py` + fix13；**完整顺序见 `../README.md`** |
| 改动规模 | 2 个文件、13 处，另有会话改名路由脚本 |

## 校验用哈希（SHA256）

> ⚠️ 本文件正文后面的步骤与哈希是 2026-12-13 只应用 ①–⑩ 时的历史记录，不再代表完整状态。重打请严格按 [`../README.md`](../README.md) 的 **①–⑨ → fix10 → fix11 → fix12 → 改名 → fix13** 顺序。
> 下面是 23.0.3 完整补丁（含 fix13 + 改名）的最终哈希：

| 文件 | SHA256 |
|---|---|
| `host.js`（最终） | `2AB2C56A68C0225BBC4FF4942BF1C6628F93D1FC03C3B0DEF1E099B3DE6AD1D7` |
| `client.js`（最终） | `D4FC3EEAE233742101709DD81774EDC2722CA8DC4455B1F3FF9FE774CE54B81A` |
| `dsh-api-gateway-23.0.3.patch` | `F47F4B3C6A91363E48EB21A0C6F994CF4E00A182F19EF50C6180DC1CF7354F1E` |
| `dsh-api-gateway-23.0.3-fix10.patch` | `8A10FFB11B6EA9B1E1D1EC7041ED800E4FC1E2FE30E8DEFA572C1E39C393FE5C` |
| `dsh-api-gateway-23.0.3-fix11.patch` | `294112079B3BB93B2835B547E89FF3573E647B1EAB5ABA7F14E4A6229B9A5E20` |
| `dsh-api-gateway-23.0.3-fix12.patch` | `09800CDC7D90530EC989FBE8CC6511B802C2569D83D0D6768B1EAEA28239F9A6` |
| `dsh-api-gateway-23.0.3-fix13.patch` | `DBC8041C2C573B2B618343DF93F25973EBFDED9AA5B4E8DCFA47200744078101` |

> 已实测：把 npm 上的 23.0.3 原包解开、在干净副本上应用本补丁，得到的 `host.js` / `client.js` 与当前安装逐字节相同。

---

## 一、为什么需要这个补丁

插件 23.0.3 是按更早的 DSH 写的，在 0.3.0-rc.1 上有 5 个可复现的故障：

| 现象 | 根因 | 对应改动 |
|---|---|---|
| 侧边栏图标点了没反应，设置页永远显示"已停用" | `client.js` 把控制端点地址写死成 `http://127.0.0.1:43120`，而 DSH 每次启动端口随机 | ① ② |
| 任何 `curl /api/dsh/*` 都返回 `401 unauthorized`（纯文本，非插件 JSON） | `webServer.register` 未声明 `auth`，DSH 的 `authPolicy` 缺省为 `"required"`，请求先被 DSH 会话登录取拦截 | ③ ④ |
| `GET /api/dsh/_gw/status` 任何人都能读到 `adminToken` | 该分支在 `requireAdmin` **之前**就 `return` 了 | ⑤ ⑥ |
| `GET /api/dsh/health` → `500 {"error":"subagents.list is not a function"}` | 该版本 `subagents` 服务没有 `list()` 方法 | ⑦ |
| `POST /api/dsh/workspaces` → `400 ... "agents.roots is not a function"` | 该版本 `agents` 服务没有 `roots()` 方法 | ⑧ |

---

## 二、十一处改动明细

行号均为**应用补丁后**的 `host.js` / `client.js`。

### ① `client.js:13` — 控制端点改为同源

```js
// 原
const CTL = "http://127.0.0.1:43120/api/dsh/_gw";
// 新
const CTL = (typeof window !== "undefined" && window.location && window.location.origin ? window.location.origin : "") + "/api/dsh/_gw";
```

DSH 端口每次启动随机（本次会话先后见过 4973 / 33138 / 22458 / 34864 / 48345）。改为同源后，请求自动跟随当前端口，且同源 `fetch` 默认携带 `dsh-auth-*` 会话 cookie，因此能通过 DSH 的 `required` 策略。

### ② `client.js:195` — 设置页地址文案同步

把写死的 `http://127.0.0.1:43120/api/dsh` 换成 `/api/dsh（同源，跟随当前 DSH 端口）`。纯显示文案，无逻辑影响。

### ③ `host.js:26-32` — 新增 `credentialGate`

```js
// DSH 的 webServer 对路由默认要求会话登录（auth 缺省 = 'required'）。
// 这里只放行“携带网关凭证”的请求，凭证本身仍由插件校验；
// 不带 x-api-key / Authorization 的匿名请求继续被 DSH 挡在 401。
const credentialGate = (request) => {
  const headers = (request && request.headers) || {}
  return headers['x-api-key'] || headers.authorization ? 'anonymous' : 'required'
}
```

`webServer` 的 `auth` 支持函数形式：`authPolicy(auth, request) = typeof auth === 'function' ? auth(request) : auth ?? 'required'`（见 `dsh-host-webserver/lib/index.js:653`）。回调收到的是 `{ headers, method, url, transport, signal, socket }`，其中 `headers` 就是 Node 原始头（键名小写）。

### ④ `host.js:748 / 815 / 832` — 三处 `register` 挂上闸门

```js
// 业务端点（启用时）
bizDisposer = webServer.register({ kind: 'prefix', path: BIZ_PREFIX, auth: credentialGate, handler: buildHandler(ctx) })
// 控制端点（启动时）
const ctlDisposer = webServer.register({ kind: 'prefix', path: CTL_PREFIX, auth: credentialGate, handler: buildControlHandler(ctx) })
// 业务端点（重启恢复）
bizDisposer = webServer.register({ kind: 'prefix', path: BIZ_PREFIX, auth: credentialGate, handler: buildHandler(ctx) })
```

语义：**没有凭证 → 仍被 DSH 拦成 401；带了 `x-api-key` 或 `Authorization` → 才放行给插件，由插件自己校验 admin token / 用户 apiKey**。不是完全匿名开放。

### ⑤ `host.js:716` — 控制处理器接收 `peer`

```js
// 原
function buildControlHandler(ctx) {
  return async (req, res) => {
// 新
function buildControlHandler(ctx) {
  return async (req, res, peer) => {
```

`webServer` 调用处理器时会传第三个参数 `admission.peer`（`responder.handler(req, res, admission.peer)`）。有 `peer` 说明请求经过 DSH 会话认证（即 DSH 页面本身）。

### ⑥ `host.js:727-734` — `/status` 收紧

```js
if (op === 'status') {
  if (req.method !== 'GET') throw httpError(405, 'method not allowed')
  // 有 DSH 会话（peer，即 DSH 页面本身）才允许免 token 读状态并带回 adminToken；
  // 凭 x-api-key 放行进来的外部请求必须先证明自己是 admin，否则连状态都不给看。
  if (peer === undefined) requireAdmin(req)
  sendJson(res, 200, { enabled: bizEnabled, adminToken, users: users.size, workspaces: workspaces.size })
  return
}
```

**这是必要修复**：原实现下，只要 ③④ 放行了带 `x-api-key: 任意值` 的请求，`/status` 就会把真实的 `adminToken` 原样吐出去，等于随便伪造一个头就能拿到管理令牌。

### ⑦ `host.js:639-644` — `/health` 防御 `subagents.list`

```js
if (segments[0] === 'health') {
  // 该版本 subagents 服务没有 list()，只在存在时调用，避免健康检查 500。
  const subagents = ctx.get('subagents')
  const providers = subagents && typeof subagents.list === 'function' ? subagents.list() : []
  payload = { ok: true, providers, users: users.size, workspaces: workspaces.size }
}
```

代价：`providers` 恒为 `[]`（该版本 `subagents` 只暴露 `getProvider` / `registerProvider`，没有枚举接口）。

### ⑧ `host.js:129-135` — `donorModel` 防御 `agents.roots`

```js
function donorModel(agents) {
  if (!agents) return { options: {}, presetId: undefined }
  // 该版本 agents 服务没有 roots()；存在才用，否则退回 list() 取第一个活着的 Agent 作为模板。
  const roots = typeof agents.roots === 'function' ? agents.roots() : []
  const all = typeof agents.list === 'function' ? agents.list() : []
  const donor = roots.length > 0 ? roots[0] : (all.length > 0 ? all[0] : undefined)
  ...
```

这是**创建任何工作区的前置条件**：`createWorkspace → ensureHost → donorModel`。原实现在这里抛 `TypeError`，被外层 catch 成 `400 workspace path invalid or host agent creation failed`，并回滚已建的 native workspace。

### ⑨ `host.js:777` 新增 `publishEndpoint` — 把访问地址落盘

```js
let lastPublished = null

function publishEndpoint(webServer) {
  if (!webServer || typeof webServer.getOrigin !== 'function' || !stateDir) return
  let origin
  try { origin = webServer.getOrigin() } catch { return } // 监听尚未绑定端口
  const key = origin + '|' + String(bizEnabled)
  if (key === lastPublished) return
  lastPublished = key
  try {
    const payload = {
      name: 'dsh-api-gateway',
      baseUrl: origin,
      controlPrefix: CTL_PREFIX,
      businessPrefix: BIZ_PREFIX,
      enabled: bizEnabled,
      adminTokenFile: join(stateDir, 'gateway-config.json'),
      updatedAt: Date.now(),
    }
    writeFileSync(join(stateDir, 'endpoint.json'), JSON.stringify(payload, null, 2) + '\n', 'utf8')
  } catch (err) {
    console.error(`[dsh-api-gateway] publish endpoint failed: ${err?.message ?? err}`)
  }
}
```

三个调用点：

1. `apply()` 中控制端点注册之后——先试一次，再以 250ms 间隔最多重试 40 次（10 秒）。因为 `getOrigin()` 在监听绑定端口前会抛 `origin read before the listener bound a port`。
2. 两个请求处理器的入口各调一次，保证 `enabled` 翻转后文件跟着刷新（内部用 `origin|enabled` 做幂等比较，不会重复写盘）。
3. `/_gw/toggle` 成功后调一次。

产物 `%USERPROFILE%\.dsh\.dsh-api\endpoint.json`：

```json
{
  "name": "dsh-api-gateway",
  "baseUrl": "http://127.0.0.1:48345",
  "controlPrefix": "/api/dsh/_gw",
  "businessPrefix": "/api/dsh",
  "enabled": true,
  "adminTokenFile": "C:\\Users\\<用户名>\\.dsh\\.dsh-api\\gateway-config.json",
  "updatedAt": 1797134999654
}
```

**理由**：DSH 每次启动端口随机（本次会话先后见过 4973 / 33138 / 22458 / 34864 / 48345），外部系统无法稳定寻址。写一个固定的地址文件后，调用方读文件即可，与端口解耦。

**已验证**：模拟 `getOrigin()` 前两次抛异常、第三次返回 `http://127.0.0.1:54321`，1.2 秒后 `endpoint.json` 正确落盘，`enabled` 与 `adminTokenFile` 字段均符合预期。

### ⑩ `host.js:320-345 / 573-591` — 补「会话」原语：`POST /sessions` + `sessionId` 路由

原实现里同一（用户 × 工作区）永远只有一条 `mem-<uid>-<wsid>` 会话，`DELETE /memory` 也重置不了，等于没法在同一工作区里另起一段对话。

两个原语：

```js
// POST /api/dsh/sessions  (user)
{ sessionId: await createSessionForWorkspace(ctx, workspace, args.agentPreset), workspaceId }

// POST /api/dsh/task  (user) —— 传了 sessionId 就送进那条会话
const explicitSid = typeof args.sessionId === 'string' && args.sessionId.trim() ? args.sessionId.trim() : null
const agent = explicitSid
  ? await resolveSessionAgent(ctx, explicitSid)                 // live 复用，否则 resume；失败 404
  : await ensureUserSession(ctx, workspace, userId, requested)  // 回落 mem-<uid>-<wsid>
```

`createSessionForWorkspace` 调 `sessionController.create({ workspaceId: workspace.nativeId })`——正是界面「新建会话」走的那条，以工作区路径为 cwd 并 `attachSession`，所以新会话会出现在侧边栏该工作区下。`GET /memory` 也接受 `sessionId`，读指定会话。

**为什么放原语、不放 `/new` 规则**：曾在这版补丁里内置过「prompt 以 `/new` 开头就新开会话」，后来撤掉了。原因有三：控制指令塞进 `prompt` 会让「用户真想谈论 `/new`」无法表达；网关没有持久化层，「当前会话」只能记内存，重启就丢；规则属于调用方的编排层，放这里等于每加一个约定就多背一处补丁。现在 `/new` 由调用方解析（示例见工作区 `dsh_client.py` 的 `SessionManager`）。

**实测**（临时工作区，同一用户）：

| 请求 | 结果 |
|---|---|
| `POST /sessions` ×2 | 两条不同的 `session-<uuid>` |
| 任务带 `sessionId=A`：`记住暗号是青柠` | 回复「青柠」 |
| 任务带 `sessionId=B`：`暗号是什么` | 回复「不知道」——隔离成立 |
| 再带 `sessionId=A`：`暗号是什么` | 回复「青柠」——接得上 |
| 带不存在的 id | `404 session not found` |
| 不带 `sessionId` | 回落 `mem-<uid>-<wsid>` |

### ⑪ `host.js:355-435 / 669-690` — 会话挂回 / 摘出工作区（修「未分组」）

```js
// POST /api/dsh/sessions/attach {workspaceId, sessionId?}   不给 sessionId 就挂全部
// POST /api/dsh/sessions/detach {workspaceId, sessionId}
```

**根因**：网关建会话时把 API 传来的 `D:/...`（正斜杠）直接当 `meta.cwd`，而工作区记录的 `path` 是注册表归一化后的 `D:\...`。`WorkspaceEntity.attachSession` 用**严格字符串比较** `cwd !== record.path`，于是抛错；错误又被 `attachToNative` 的 `try/catch` 吞掉。结果会话 cwd 明明在工作区目录下，却掉进了 GUI 的「未分组」。

两处修：

1. `createWorkspace` 改用 `registry.create()` 返回的 `native.path`（归一化）作为网关记录的 `workspace.path`，以后建的会话 cwd 与工作区一致，attach 一次成功。
2. 老会话在 attach 失败时走 `repairWorkingDirectory`：resume 出 agent → `workingDirectory.set(agent, entity.path)`（受支持的服务）→ 再 attach 一次。

`normPath()` 只用于**候选筛选**（统一分隔符、去尾斜杠、忽略大小写）；真正的 attach 仍走注册表严格校验，不会把别的目录的会话乱挂过来。

**实测**（rpa 工作区）：一次调用 `attached: 5`、`already attached: 4`、`repaired: 0`；另删掉 4 个已删临时工作区的孤儿宿主会话，并用 detach 摘掉 2 条悬空引用（登记了但日志已不存在）。之后 `未分组` 为空，登记数与磁盘会话数一致（10/10），无悬空引用。

**为什么得这么做**：GUI 的分组来自工作区记录里的 `sessionIds`，不按 cwd 自动归并；DSH 也没有「把会话移进工作区」的公开接口（`insertSessionBefore` 只重排已登记的），`attachSession` / `detachSession` 只存在于运行时对象上——只能由插件补这两个原语。

---

## 三、应用方法

### 3.1 前置条件

- 插件目录是 **23.0.3 原版**（未打过本补丁）。若已被改过，先 `dsh plugin --profile desktop remove dsh-api-gateway` 再 `add dsh-api-gateway@23.0.3` 复原。
- 本机 `core.autocrlf = true`，所以 **必须显式关掉换行转换**，否则应用后的文件会变成 CRLF（JS 仍能跑，但哈希对不上、后续 diff 噪音大）。

### 3.2 用 git apply（推荐）

> ⚠️ 下面代码块只覆盖当时的 ①–⑩，**不是完整重打配方**，找不到 fix11/fix12/fix13/改名脚本；完整配方与逐档哈希见 [`../README.md`](../README.md)。保留此块仅作历史记录。

```powershell
$plug   = "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-api-gateway"
$patch  = "$PWD\.agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\references\dsh-api-gateway-23.0.3.patch"
$patch2 = "$PWD\.agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\references\dsh-api-gateway-23.0.3-fix10.patch"

# 备份
Copy-Item "$plug\host.js"   "$plug\host.js.bak"   -Force
Copy-Item "$plug\client.js" "$plug\client.js.bak" -Force

# 先空跑（两个补丁都必须通过）
git -C $plug -c core.autocrlf=false apply --check -p1 --whitespace=nowarn "$patch"
git -C $plug -c core.autocrlf=false apply --check -p1 --whitespace=nowarn "$patch2"
# 正式应用（顺序不能反：$patch2 是在 $patch 结果之上的增量 diff）
git -C $plug -c core.autocrlf=false apply       -p1 --whitespace=nowarn "$patch"
git -C $plug -c core.autocrlf=false apply       -p1 --whitespace=nowarn "$patch2"
```

### 3.3 应用后自检

```powershell
Get-FileHash "$plug\host.js","$plug\client.js" -Algorithm SHA256 | Format-List Path, Hash
Get-Content "$env:USERPROFILE\.dsh\.dsh-api\endpoint.json" -Raw   # 重启后应存在，含 baseUrl 字段
```

历史阶段（①–⑩）的哈希值见 [`../README.md`](../README.md) 的“分阶段哈希”；不要拿它对比最终完整状态。

> 本节流程已实测：在一个**非 git 仓库**的干净 23.0.3 解包目录里执行上面两条命令，`--check` 与 `apply` 退出码均为 0，应用后两个文件的 SHA256 与上文记录完全一致。

### 3.4 手动改（没有 git 时）

按第二节 9 处逐条替换即可，顺序无关。搜索锚点：

| # | 文件 | 搜索串 |
|---|---|---|
| ① | client.js | `const CTL = "http://127.0.0.1:43120/api/dsh/_gw";` |
| ② | client.js | `\u63a5\u53e3\u5730\u5740: http://127.0.0.1:43120/api/dsh` |
| ③ | host.js | `const STATE_DIR = '.dsh-api'`（在其后插入函数） |
| ④ | host.js | `path: BIZ_PREFIX, handler: buildHandler(ctx) }`（2 处）、`path: CTL_PREFIX, handler: buildControlHandler(ctx) }`（1 处） |
| ⑤ | host.js | `function buildControlHandler(ctx) {` 之后那行 `return async (req, res) => {` |
| ⑥ | host.js | `if (op === 'status') {` 块内的 `sendJson(res, 200, { enabled: bizEnabled, adminToken, ...` |
| ⑦ | host.js | `payload = { ok: true, providers: subagents ? subagents.list() : [], ...` |
| ⑧ | host.js | `const roots = agents.roots()` |
| ⑨ | host.js | `export function apply(ctx) {`（在其前插入 `publishEndpoint`，并在 apply 内、两个 handler 入口、toggle 分支各加一行调用） |
| ⑩ | host.js | 新增 `createSessionForWorkspace` / `resolveSessionAgent`、`buildHandler` 里的 `segments[0] === 'sessions'` 分支、`submitTask` 的 `explicitSid` 分支、`getMemory` 的第 4 个参数 |
| ⑪ | host.js | `createWorkspace` 里改用 `native.path`、新增 `normPath` / `attachSessionsToWorkspace` / `repairWorkingDirectory` / `detachSessionFromWorkspace`、`sessions` 分支里的 `attach` 与 `detach` |

### 3.5 生效条件

- `host.js`：**必须重启 DSH Desktop**。早期记录的“数秒热载”不适用于后来含 fix13/改名路由的完整补丁；README 实测与后续记录均确认 host.js 改动不热载。
- `client.js`：刷新页面即可；重启自然也会带上。
- 所有补丁与改名完成后按 README 核对最终哈希：host.js `2AB2C56A…`、client.js `D4FC3EEA…`，并确认改名脚本 `--status` 为 patched。

---

## 四、验收清单

```powershell
$B = "http://127.0.0.1:<当前端口>"     # 见 DSH 窗口地址
$ADMIN = "x-api-key: " + (Get-Content "$env:USERPROFILE\.dsh\.dsh-api\gateway-config.json" -Raw | ConvertFrom-Json).adminToken

# 1. 匿名 → 期望 401（DSH 层）
curl.exe -s -o NUL -w "%{http_code}`n" "$B/api/dsh/_gw/status"
# 2. 正确 token → 期望 200，含 enabled/adminToken/users/workspaces
curl.exe -s -H $ADMIN "$B/api/dsh/_gw/status"
# 3. 伪造 token → 期望 401 {"error":"admin key required"}
curl.exe -s -H "x-api-key: bogus" "$B/api/dsh/_gw/status"
# 4. 健康检查 → 期望 200 {"ok":true,"providers":[],...}
curl.exe -s -H $ADMIN "$B/api/dsh/health"
```

本次验收的实际结果：

| 步骤 | 结果 |
|---|---|
| 匿名 `/status` | `401` ✅ |
| 正确 admin token | `200 {"enabled":true,"adminToken":"<已脱敏>","users":0,"workspaces":0}` ✅ |
| 伪造 token | `401 {"error":"admin key required"}` ✅ |
| `/health` | `200 {"ok":true,"providers":[],"users":1,"workspaces":0}` ✅ |
| `POST /users` | `200`，返回用户 id 和一次性 apiKey（此处不记录具体值） ✅ |
| `POST /workspaces` | `200`，返回 workspace id（此处不记录具体值），`nativeId` 已生成 ✅ |
| `POST /task` | `200`，返回 task id（此处不记录具体值），模型继承 `deepseek-official/deepseek-flash` ✅ |
| `GET /task/:id` | `status:"done"`，`output:"PONG"` ✅ |
| `GET /memory` | 5 条消息，含 assistant `PONG` ✅ |
| `GET /models` | `deepseek-flash`、`deepseek-v4-pro` 已列出 ✅ |

---

## 五、改后的鉴权模型

```
请求
  └─ DSH webServer.authPolicy(route.auth)
       ├─ 无 x-api-key / Authorization  → "required" → 无会话 cookie 则 401（DSH 直接拦下）
       └─ 带任一凭证                    → "anonymous" → 进入插件
                                              └─ requireAdmin(req) / requireUser(req)
                                                   ├─ 通过 → 正常处理
                                                   └─ 失败 → 401/403 JSON
```

| 调用方 | 结果 |
|---|---|
| 无凭证 curl | `401 unauthorized`（纯文本，来自 DSH） |
| 伪造 `x-api-key` | `401 {"error":"admin key required"}`（来自插件） |
| 正确 admin token | 管理接口可用 |
| 正确用户 apiKey | `/task`、`/memory`、`/models` 可用 |
| DSH 页面（有会话 cookie） | 控制端点可用，`/status` 会带回 `adminToken`（图标/设置页靠这个引导） |

---

## 六、依赖接口核对表（DSH 0.3.0-rc.1）

| 插件调用 | 实际情况 |
|---|---|
| `webServer.register({kind,path,auth,handler})` | ✅ 签名一致，`auth` 支持字符串或函数 |
| `agents.get / list / create / resume` | ✅ 齐全，参数与 `CreateAgentOptions` 一致 |
| `agents.roots()` | ❌ 不存在 → 已兼容（⑧） |
| `agent.followup()` / `agent.status` / `agent.session` / `agent.options` / `agent.ctx` | ✅ 内部 `ReactLoopAgent` 均提供 |
| `sessionQuery.readSession(id)` | ✅ 存在，返回带 `events` 的快照 |
| `agentPresets.mount(ctx, id?)` / `composedPreset(ctx)` | ✅ 存在 |
| `workspaceRegistry.create / get / delete` | ✅ 存在 |
| `llm.listProviders()` / `llm.listModels(id)` | ✅ 存在（插件对 `listModels` 已有 `typeof` 保护） |
| `subagents.list()` | ❌ 不存在 → 已兼容（⑦） |
| `attachments.*`（图片路径） | 未实测 |

---

## 七、已知限制（均为代码事实，非补丁引入）

1. **取消任务是"假取消"**。`cancelTask()` 只是把记录从内存 `pending` 表里删掉并返回 `{cancelled:true}`，**不会中断正在跑的 Agent**。要真取消，得走 DSH 自带的会话中断能力。
2. **任务记录只在内存**。`GET /task/:id` 依赖进程内的 `pending` 表，DSH 一重启，旧 `taskId` 一律 `404`。会话本身还在磁盘上，只是网关不再认这个 id。
3. **`DELETE /memory` 不一定真的清空上下文**。它只 `sessions.delete(key)`；但会话 id 是确定性的 `mem-<uid>-<wsid>`，下次 `ensureUserSession` 会先 `agents.get(sid)` 命中**仍存活的 agent** 并复用，历史照样在。只有该 agent 已被回收（或重启 DSH）后才真正开新会话。返回值里那句 `history remains in DSH persistence` 也是这个意思。
4. **返回的 `messages` 含框架噪音**。实测 5 条里有 3 条是 `<system-reminder>`（工作目录、技能目录、时间）。业务侧取值建议只认 `role === 'assistant'`。
5. **`/health` 的 `providers` 恒为 `[]`**（见 ⑦）。
6. **`adminToken` 会明文返回**给"有 DSH 会话"或"已证明是 admin"的调用方。插件的出厂默认值 `dsh-admin-2024` 是公开的；**本机已于 2026-12-13 改成随机串，存放在 `gateway-config.json`，请始终从那里读取，不要写死**。
7. **会话上下文累积**。同（用户 × 工作区）复用同一会话，token 成本随轮次增长；换模型会触发 `409 model mismatch`。

---

## 八、升级/重装后如何重打

`node_modules\dsh-api-gateway` 是安装快照，`dsh plugin add/remove` 或 `npm` 升级都会覆盖，补丁会丢。

```powershell
# 1. 看是否有新版本
npm view dsh-api-gateway version

# 2. 若仍是 23.0.3：复原 → 重打
$plug = "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-api-gateway"
git -C $plug -c core.autocrlf=false apply --check -p1 "$PWD\.agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\references\dsh-api-gateway-23.0.3.patch"

# 3. 若已升级：先确认上游是否已修，再决定是否需要本补丁；
#    多数情况会是"部分失效"（diff 上下文对不上），此时按第二节手动挑仍需要的改动。
```

判断上游是否已修的最快方式：

```powershell
$plug = "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-api-gateway"
Select-String -Path "$plug\host.js" -Pattern "credentialGate|agents\.roots\(\)|subagents\.list\(\)|auth:" |
  Select-Object LineNumber, Line
Select-String -Path "$plug\client.js" -Pattern "43120|window\.location\.origin" |
  Select-Object LineNumber, Line
```

---

## 九、相关路径

| 用途 | 路径 |
|---|---|
| 插件源码 | `%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-api-gateway\` |
| 插件接口文档 | 同目录 `docs\api.md`（或 `README.md`） |
| 网关状态持久化 | `%USERPROFILE%\.dsh\.dsh-api\gateway-config.json` |
| 对外访问地址（供外部系统发现） | `%USERPROFILE%\.dsh\.dsh-api\endpoint.json` |
| 网关用户 | `%USERPROFILE%\.dsh\.dsh-api\users.json` |
| 网关工作区 | `%USERPROFILE%\.dsh\.dsh-api\workspaces.json` |
| 加载诊断 | `%USERPROFILE%\.dsh\gateway-loaded-marker.txt`、`gateway-error.txt` |

---

## 十、补丁 #10：陈旧 live agent 吞掉 followup（2026-12-13 追加）

### 现象

同一个 `sessionId` 连续用几次之后，某一次开始**所有提交都返回空字符串**：

```
GET /api/dsh/task/<id>  ->  {status:'done', output:'', messages:[]}
```

会话历史不再增长（`GET /memory` 条数不变），但既不报错也不超时，调用方只能拿到 `""`。

### 根因

- `resolveSessionAgent()`（原 host.js:335-346）只要 `agents.get(sessionId)` 有值就**无条件复用**这个 live agent；
- 一旦该 agent 的 fiber 已释放、但注册表里还挂着它，`agent.followup(message)` 就被静默丢弃（不抛错、不入队）；
- `getTask()` 以「`seq > lastSeq` 的新事件」判断进度，没有新事件就立刻判定 `done`，于是 `output` 为空。

### 改动（只动 `host.js`）

1. 新增 `const handles = new Map()`：`resolveSessionAgent()` resume 出来的 `AgentHandle` 留一份，才能主动 `dispose()`；
2. 新增 `followupLanded(ctx, sessionId, afterSeq, timeoutMs=1500)`：轮询 `sessionQuery.readSession()`，确认会话里真的多了一条 `user/message`；读不到会话时返回 `true`，保持旧行为、不误伤；
3. 新增 `reviveSessionAgent(ctx, sessionId)`：`dispose()` 手中失效的 handle → `agents.resume()` 重开一条 → 记回 `handles`；不是本进程建的（没有 handle）则返回 `undefined`；
4. `submitTask()`：`agent` 由 `const` 改 `let`；`followup` 后校验送达，未送达就 revive 并重投一次，仍未送达则抛 `503 session agent is not accepting messages: <sid>; open this session in the DSH GUI once, or restart DSH`，**不再返回空结果**。

### 验收

- `node --check`（ESM）通过；
- 正向应用本补丁到 ①–⑨ 后的 `host.js`、反向撤销，`git apply --check` 均通过；
- 行为验证需重启 DSH（见下）。重启后复现步骤：对同一个 `sessionId` 连续提交多条，若 agent 陈旧会自动 revive 并在 2–3 秒内出结果；无法 revive 时得到明确的 503 而不是空串。

### 重启后实测（2026-12-13 15:47，DSH 端口 5440）

`gateway-loaded-marker.txt` = 15:45:57，晚于 `host.js` 的 15:40:14，确认加载的是补丁版本。

| 用例 | 结果 |
|---|---|
| `GET /health` | `{"ok": true, ...}` |
| 提交一条**磁盘上不存在的** sessionId | `404 {"error":"session not found: …"}`（原来会静默 `done` + 空串，现在是明确错误） |
| 新会话连发 3 轮（记暗号→问暗号→再问） | `ok` / `青竹` / `青竹`，每轮约 3.2s |
| 同一会话再连发 5 条短任务 | `1`…`5` 全对，**空结果 0 条**，耗时稳定在 3.1–3.2s |

注：`revive` 分支需要「注册表里挂着已失效的 agent」才能触发，健康会话上无法人为复现；本次验证覆盖的是「正常路径不误伤 + 空结果不再发生」。真正遇到陈旧 agent 时，要么自动 revive 成功，要么拿到 503，不会再是空字符串。

### 注意

`host.js` 改完**不会热载**：实测 `gateway-loaded-marker.txt` 的 mtime 不变、行为仍是旧的，必须重启 DSH。

---

## 十一、补丁 #11：新增 `POST /api/dsh/files` 文件上传（2026-12-13 追加）

### 背景

网关原本只支持图片（`POST /task` 的 `images`，base64 内联），没有通用文件通道：
PDF / Word / Excel / zip 只能靠调用方自己把文件放到工作区目录再在 prompt 里写路径。
外部系统（尤其跨机调用）没有这条路。

### 改动（只动 `host.js`）

1. 新增常量 `UPLOAD_DIR = '.dsh-uploads'`、`UPLOAD_MAX_BYTES = 64MB`；
2. `safeFileName()`：只取 basename，去掉路径分隔符与控制字符，空/`.`/`..` 兜底成 `file`，超长截断；
3. `safeSubDir()`：允许 `dir` 子目录，但丢掉 `.`、`..`、含 `:` 的段，长度上限 200；
4. `uploadFile(args)`：校验 workspaceId / base64 → `Buffer.from` → 大小检查（超限 413）→
   `mkdir -p <workspace>/.dsh-uploads/<dir>` → 以 `<时间戳36>-<随机6>-<name>` 落盘 →
   返回 `{workspaceId, name, path, relativePath, bytes}`；
5. 业务路由新增分支：`POST /api/dsh/files`（`requireUser`，与其它业务端点同一把用户 apiKey）。

### 安全

- 只写工作区内的 `.dsh-uploads/`，文件名与子目录都做了清洗，不接受绝对路径与 `..`；
- 单文件 64MB，base64 解码后判定；
- 仍走 `credentialGate`，匿名请求照旧 401。

### 验收

- `node --check` 通过；
- 补丁文件 `references/dsh-api-gateway-23.0.3-fix11.patch`（2 个 hunk），对 ①–⑩ 后的
  `host.js` 正向 `git apply --check`、对当前文件反向撤销均通过；
- 行为验证：重启 DSH 后 `POST /api/dsh/files` 传一个小文件，确认返回的 `path` 存在、
  内容一致，再在 prompt 里引用 `relativePath` 让 agent 读。

### 注意

`host.js` 改动不会热载，必须重启 DSH。

### 追加：`POST /api/dsh/conversations/:sessionId/execute`（同属 #11）

对齐其他平台「一个字典带 content + attachments」的调用形态：

```json
{ "content": "读一下附件", "attachments": [{ "url": "D:/docs/a.pdf", "filename": "a.pdf" }] }
```

实现要点：

- `workspaceForSession()`：显式 `workspaceId` → 会话 cwd（读 `storages/session_projcache/sessions/<id>.json` 的 `identity.cwd`）匹配 → 唯一工作区兜底；
- `materializeAttachment()`：url 支持 `data:` / `http(s)`（15s 超时，Content-Length 预检）/ 本机绝对路径；落 `<workspace>/.dsh-uploads/`；
- 图片（png/jpeg/webp/gif）转成 `images` 随消息给模型；其它文件把 `relativePath` 追加到 prompt 末尾；
- 复用 `submitTask()`，返回 `{taskId, sessionId, workspaceId, attachments}`，仍是异步轮询。

---

## 十二、补丁 #12：左下角网关按钮改成状态胶囊（2026-12-13 追加）

### 背景

`sidebar.footer.action` 里原来只有一�� 28×28 的方块，里面一个 `✔`，旁边才是「更多」——
看不出是「DSH API 网关已开启」，也分不清开启/停用状态。

### 改动（只动 `client.js`）

- `GatewayIcon` 由方形按钮改为胶囊：`✅ 已开启 DSH API 网关` / `⛔ 已停用 DSH API 网关`；
- `borderRadius: 13px`、`height: 26px`、`fontSize: 11px`，绿色底/边框表示开启；
- 侧边栏收窄（`props.wide === false`）时只渲染图标，避免撑破布局；
- `title` 提示同步成「已开启 / 已停用 - 点击切换」。

### 生效方式

`client.js` 是浏览器侧代码，**刷新页面即可**（实测 Ctrl+R 后立即生效，不需要重启 DSH）。
注意用 `Set-Content` 之类写文件会引入 CRLF，`git apply` 的上下文会对不上；改完应保持 LF。

### 验收

- `node --check client.js` 通过；
- 补丁 `references/dsh-api-gateway-23.0.3-fix12.patch`（2 个 hunk）正/反向 `git apply --check` 均通过；
- 界面实测：左下角显示 `✅ 已开启 DSH API 网关`。

## ⑬、fix13：运行中追问别误报 503 + 可选 steer 插话（2026-12-18）

### 现场

WorkOS Agent 调 `send_selfheal_followup` 时 DSH 还在修 `<job_uuid 前 8 位>`（session `<session-id>`）。
网关在 `submitTask` 里调 `agent.followup(message)` 后，`followupLanded` 只盯 `sessionQuery.readSession()` 的
`user/message` 事件（1.5 秒）；运行中的 agent 把消息放进 `inbox.next-turn` 队列，尚未落 `user/message`，
于是被误判吞消息并重投/最终返回 HTTP 503。实际同一轮结束后续跑了这条排队消息（DSH GUI 也显示排队），
`memory` 中只落了一次（seq 926），并正常更新了 relay 报告；但 bridge 已把这次 followup 记成失败。

### 改动（只动 `host.js`，补丁 `dsh-api-gateway-23.0.3-fix13.patch`）

- 新增 `inboxLanded(agent, messageId)`：检查 `agent.inbox.nextTurn` 与 `nextStep` 中是否有该 message.id；
- `followupLanded(ctx, agent, afterSeq, messageId)` 在检查 `user/message` 事件外也承认 inbox 已排队（运行中立即为真）；
- `POST /api/dsh/task` 增加可选 `mode: "followup" | "steer"`，默认 `followup` 保持原行为；
  `steer` 调 `agent.steer(message)`，运行中在下一个 step 边界消费（可中途引导，不终止当前工具/轮次），
  idle 时开启新轮；非法 mode 返回 400；任务返回增加 `mode` 字段，pending 记录也保留 mode。
- DSH 源码依据：`dsh-agent/src/runtime-types.ts` 的 followup()=next-turn、steer()=next-step；
  `dsh-agent-loop/src/agent.ts` 的 send 路由；`src/inbox.ts` 的 nextTurn/nextStep getters。

### 生效与注意

- host.js 不热载，**必须重启 DSH Desktop** 后新 API 才生效；重启前 `mode` 会被旧网关忽略，仍走 next-turn 且可能误报 503。
- 已用 Electron-as-Node 执行 `node --check host.js` 通过；运行验收需重启后由真实 followup/steer 验证。
- WorkOS bridge 侧：followup_job 在 phase=running 时 `DshClient.submit(..., mode="steer")`；完成后按新轮次再次用同一 WorkOS 飞书机器人私聊发送独立「💬 DSH 回复」卡片（不引用原消息），并重新发群 Webhook 通知。

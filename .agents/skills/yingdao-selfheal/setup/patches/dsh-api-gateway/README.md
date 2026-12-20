# dsh-api-gateway 本机补丁

> 2026-12-15 从 `~/.dsh/skills/dsh-api-gateway-patch` 迁入工作区 `.agents/skills/yingdao-selfheal/setup/patches/dsh-api-gateway/`，不再作为 skill。
> 2026-12-20 补全重打顺序：①–⑨ → fix10 → fix11 → fix12 → 改名脚本 → fix13；并补齐最终哈希和会话改名脚本的换行保留。

`dsh-api-gateway@23.0.3` 是按更早的 DSH 写的，在本机的 **DeepSeek Harness 0.3.0-rc.1**（profile `desktop`）上共有 **13 处兼容性/缺陷修复**（①–⑬），另有独立的会话改名路由脚本 `gateway_session_rename.py`。升级或重装插件后，必须按下面顺序完整重打全部补丁。

- 插件目录：`%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-api-gateway`
- 补丁文件（必须按这个顺序应用）：
  1. `references\dsh-api-gateway-23.0.3.patch`（①–⑨，`host.js` + `client.js`）
  2. `references\dsh-api-gateway-23.0.3-fix10.patch`（⑩，只动 `host.js`）
  3. `references\dsh-api-gateway-23.0.3-fix11.patch`（⑪，只动 `host.js`）
  4. `references\dsh-api-gateway-23.0.3-fix12.patch`（⑫，只动 `client.js`）
  5. `gateway_session_rename.py --apply`（会话改名路由，必须在 fix13 之前）
  6. `references\dsh-api-gateway-23.0.3-fix13.patch`（⑬，只动 `host.js`；基于 ①–⑫ + 改名补丁后的文件）
- 完整改动记录：`references\patch-record.md`（含早期历史；重打顺序与最终哈希以本文件为准）。

## 13 处改动速览

| # | 文件 | 内容 | 不修会怎样 |
|---|---|---|---|
| ① | client.js | `CTL` 改为 `window.location.origin` 同源 | 端口每次启动随机，图标永远点不动 |
| ② | client.js | 设置页地址文案同步 | 显示错误的 43120 |
| ③ | host.js | 新增 `credentialGate`（带凭证→anonymous，否则 required） | 所有 curl 被 DSH 登录取拦成 401 |
| ④ | host.js | 三处 `register` 挂 `auth: credentialGate` | 同上 |
| ⑤ | host.js | `buildControlHandler` 接收 `peer` | 无法区分页面请求与外部请求 |
| ⑥ | host.js | `/status` 无会话时先 `requireAdmin` | 任意伪造 header 可读到 adminToken |
| ⑦ | host.js | `/health` 对 `subagents.list` 做存在性判断 | 健康检查 500 |
| ⑧ | host.js | `donorModel` 对 `agents.roots` 做存在性判断 | 建工作区 400，无法创建任何工作区 |
| ⑨ | host.js | 新增 `publishEndpoint`，地址落盘 | 外部系统无法稳定寻址 |
| ⑩ | host.js | 提交后校验 `followup` 是否入会话；失效则 `dispose` + `resume` 重投，仍失败报 503 | 陈旧 live agent 吞消息，任务空跑返回空字符串 |
| ⑪ | host.js | 新增 `POST /api/dsh/files` 与 `POST /api/dsh/conversations/:id/execute` | 图片之外的文件没有传递通道 |
| ⑫ | client.js | 左下角按钮改成状态胶囊（已开启/已停用 DSH API 网关） | 看不出网关开关状态 |
| ⑬ | host.js | 修 `followupLanded`：承认 `nextTurn/nextStep` 已排队消息；`POST /api/dsh/task` 增加可选 `mode:"steer"` | 运行中追问已排队却误报 503；WorkOS 追问只能等当前轮结束 |

**所有 host.js 改动（含 fix13）生效都必须重启 DSH Desktop**（实测 host.js 不热载；只刷新页面不够）。

## 重打步骤（完整顺序）

只适用于 **`dsh-api-gateway@23.0.3` 原版**。升级/重装后先判断上游是否已修；版本或文本不同就不要硬套。任一步 `--check` 失败就停手，不要继续应用后续补丁。

```powershell
$plug = "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-api-gateway"
$refs = Join-Path $PWD ".agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\references"
$ren  = Join-Path $PWD ".agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py"

# 1. 确认是 23.0.3
(Get-Content "$plug\package.json" -Raw | ConvertFrom-Json).version

# 2. 备份（带时间戳，不覆盖旧备份）
$stamp = Get-Date -Format yyyyMMdd-HHmmss
Copy-Item "$plug\host.js"   "$plug\host.js.bak-$stamp"
Copy-Item "$plug\client.js" "$plug\client.js.bak-$stamp"

# 3. 先空跑再应用：core → fix10 → fix11 → fix12
foreach ($name in @(
  "dsh-api-gateway-23.0.3.patch",
  "dsh-api-gateway-23.0.3-fix10.patch",
  "dsh-api-gateway-23.0.3-fix11.patch",
  "dsh-api-gateway-23.0.3-fix12.patch"
)) {
  $p = Join-Path $refs $name
  git -C $plug -c core.autocrlf=false apply --check -p1 --whitespace=nowarn "$p"
  if ($LASTEXITCODE -ne 0) { throw "预检失败：$name（停止，不要继续后续补丁）" }
  git -C $plug -c core.autocrlf=false apply -p1 --whitespace=nowarn "$p"
  if ($LASTEXITCODE -ne 0) { throw "应用失败：$name" }
}

# 4. 改名脚本必须在 fix13 之前；它按字节写回，保留 LF 换行
python "$ren" --apply

# 5. 最后应用 fix13（依赖 ①–⑫ + 改名补丁）
$p = Join-Path $refs "dsh-api-gateway-23.0.3-fix13.patch"
git -C $plug -c core.autocrlf=false apply --check -p1 --whitespace=nowarn "$p"
if ($LASTEXITCODE -ne 0) { throw "fix13 预检失败" }
git -C $plug -c core.autocrlf=false apply -p1 --whitespace=nowarn "$p"
if ($LASTEXITCODE -ne 0) { throw "fix13 应用失败" }

# 6. 核对最终哈希与改名状态
(Get-FileHash "$plug\host.js","$plug\client.js" -Algorithm SHA256).Hash
python "$ren" --status     # 应显示 patched: True
```

> `gateway_session_rename.py` 已改为按字节读写，不会再把 LF 改成 CRLF；若手工复制过旧版脚本或手工替换文本，请先换成当前脚本。

### 分阶段哈希（本机在 23.0.3 上逐档实测）

| 阶段 | `host.js` SHA256 | `client.js` SHA256 |
|---|---|---|
| ①–⑨ core 后 | `B92B6904BBD8E1F3C7D2C164BCBA8728E81280F7B927E676906AD20741136E13` | `40630EDB0A2939CA18DBE751C755EBC08435A328DAFACA86341AFE2D47AF6E0B` |
| + fix10 | `D99645562133A3B7A6BA67670F9E5D9F46A109D0CAB17C1699B9930C0E8F4B3F` | 同上 |
| + fix11 | `208789738031AD99AFC2E6D87B201FDB87B6FBB12CF9EA9F6E143C659175C897` | 同上 |
| + fix12 | 同上 | `D4FC3EEAE233742101709DD81774EDC2722CA8DC4455B1F3FF9FE774CE54B81A` |
| + 改名脚本 | `7A15BC300B488BB8D0AB21542BF03BFCDB26996625F3514C12F7A6B77F8F267C` | `D4FC3EEAE233742101709DD81774EDC2722CA8DC4455B1F3FF9FE774CE54B81A` |
| + fix13（最终） | `2AB2C56A68C0225BBC4FF4942BF1C6628F93D1FC03C3B0DEF1E099B3DE6AD1D7` | `D4FC3EEAE233742101709DD81774EDC2722CA8DC4455B1F3FF9FE774CE54B81A` |

补丁资产 SHA256（用于核对拿到的补丁文件没有损坏）：

| 文件 | 期望 SHA256 |
|---|---|
| `dsh-api-gateway-23.0.3.patch` | `F47F4B3C6A91363E48EB21A0C6F994CF4E00A182F19EF50C6180DC1CF7354F1E` |
| `dsh-api-gateway-23.0.3-fix10.patch` | `8A10FFB11B6EA9B1E1D1EC7041ED800E4FC1E2FE30E8DEFA572C1E39C393FE5C` |
| `dsh-api-gateway-23.0.3-fix11.patch` | `294112079B3BB93B2835B547E89FF3573E647B1EAB5ABA7F14E4A6229B9A5E20` |
| `dsh-api-gateway-23.0.3-fix12.patch` | `09800CDC7D90530EC989FBE8CC6511B802C2569D83D0D6768B1EAEA28239F9A6` |
| `dsh-api-gateway-23.0.3-fix13.patch` | `DBC8041C2C573B2B618343DF93F25973EBFDED9AA5B4E8DCFA47200744078101` |

**生效**：所有 `.patch` 与改名脚本落盘后都要**重启 DSH Desktop**（host.js 不热载；`client.js` 刷新页面即可拿走缓存，但重启也会一起加载）。判断是否已载入新代码：看 `%USERPROFILE%\.dsh\gateway-loaded-marker.txt` 的修改时间是否晚于 `host.js`。

## 回滚顺序

必须倒序：**先撤 fix13 → 再 `gateway_session_rename.py --revert` → 再按 fix12、fix11、fix10、core 的逆序 `git apply -R`**。
不要在当前（含 fix13）文件上直接只 `--revert` 改名脚本或先撤底层补丁；那会得到未验证的混合状态。

## 判断「上游是否已修」

升级后先看新版是否已经修掉，不要盲目打补丁：

```powershell
$plug = "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-api-gateway"
Select-String -Path "$plug\host.js" -Pattern "credentialGate|agents\.roots\(\)|subagents\.list\(\)|auth:|inboxLanded|mode !== 'followup'" | Select-Object LineNumber, Line
Select-String -Path "$plug\client.js" -Pattern "43120|window\.location\.origin" | Select-Object LineNumber, Line
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --status
python .agents\skills\yingdao-selfheal\checks\check_dsh_env.py
```

`check_dsh_env.py` 现在会核对最终哈希、fix13 标记、改名路由状态，并运行全部飞书补丁检查；缺任一项必需补丁都会 FAIL，不再报假绿。

## 三个容易忘的事实

1. **升级或 `dsh plugin add/remove` 会覆盖 `node_modules` 快照，补丁全丢**，需要按上面完整顺序重打。本文记录基于 npm 23.0.3。
2. **本机 adminToken 已不是出厂默认值**，存在 `%USERPROFILE%\.dsh\.dsh-api\gateway-config.json`；`endpoint.json` 里的 `adminTokenFile` 指向该文件。不要写死出厂默认值。
3. **补丁只改行为，不改数据**；`users.json` / `workspaces.json` / `gateway-config.json` 与补丁无关。

## 额外的会话改名路由补丁

`gateway_session_rename.py` 新增 `POST /api/dsh/sessions/rename {sessionId, title}`，供自愈派发在新建会话后固定标题。它现在已包含在上面的重打顺序中（位于 fix12 之后、fix13 之前）：

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --status
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --apply
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --revert
```

- 改完必须重启 DSH Desktop；详细说明见 [`session-rename.md`](session-rename.md)。
- 脚本按字节读写 `host.js`，不会把 LF 改成 CRLF（2026-12-20 修复）。

调用侧（怎么用这些接口）见另一个 skill `dsh-api-client`。

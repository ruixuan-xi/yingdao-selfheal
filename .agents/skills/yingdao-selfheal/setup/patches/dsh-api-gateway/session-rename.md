# 本地补丁：dsh-api-gateway 会话改名

## 这个补丁解决什么

影刀自愈的新会话需要固定标题，比如：

```
2026-12-14 10:30:00 | [应用名]自愈
```

但 DSH 的会话标题是由 `@deepseek-ai/dsh-session-title-first-prompt-llm` **自动概括**的，
日期会被丢掉（实测 `【】`/`[]`/`｜`/裸日期 共 7 种写法都不可靠）。DSH 核心其实有
`sessionController.rename({sessionId, title})`，只是 `dsh-api-gateway` 没开放这条路由。

本补丁给网关加：

```
POST /api/dsh/sessions/rename
{"sessionId": "...", "title": "2026-12-14 10:30:00 | [应用名]自愈"}
```

`scripts/dsh_client.py` 的 `create_conversation()` 在建立自愈会话后调用它。

## 用法

```powershell
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --status   # 看有没有打上
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --apply    # 打补丁（幂等）
python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --revert   # 还原
```

**改完必须重启 DSH**（网关插件不热加载，实测改完直接调返回 404）。

## 升级后怎么办

DSH 或插件升级会覆盖：

```
%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-api-gateway\host.js
```

升级后重新执行 `--apply` 即可。若提示 `anchor not found`，说明上游改了
`sessions` 路由的写法，需要人工看一眼 host.js 再调整脚本里的 `ANCHOR` / `BLOCK`。

## 行为变化

- 只有打了补丁并重启后，新建会话的显式改名才会成功；否则 `rename_session()` 的改名请求
  被调用方忽略，标题退回自动概括（不影响建会话与修复）。
- 路由要求用户 apiKey（和 `/sessions` 一致），不开放给 adminToken。

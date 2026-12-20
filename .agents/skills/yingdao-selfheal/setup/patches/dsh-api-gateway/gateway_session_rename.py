#!/usr/bin/env python
"""给 dsh-api-gateway 补一条会话改名路由（本地补丁，2026-12-14）。

## 为什么需要它

DSH 核心有 `sessionController.rename({sessionId, title})`，但 `dsh-api-gateway`
只开放了 create / attach / detach，没有 rename。影刀自愈的新会话需要
固定标题（带日期，如 `2026-12-14 10:30:00 | [应用名]自愈`），否则标题由
`dsh-session-title-first-prompt-llm` 自动概括，日期会被丢掉（实测 7 种写法都不可靠）。

补一条路由：`POST /api/dsh/sessions/rename {sessionId, title}`。

## 用法

    python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --status
    python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --apply
    python .agents\skills\yingdao-selfheal\setup\patches\dsh-api-gateway\gateway_session_rename.py --revert

**改完必须重启 DSH 才生效**（网关插件不热加载，实测改完直接调 404）。
插件升级会覆盖 host.js，升级后重新执行 --apply 即可。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HOST = (Path(os.environ.get("USERPROFILE") or Path.home())
        / ".dsh" / "profiles" / "desktop" / "node_modules" / "dsh-api-gateway" / "host.js")

ANCHOR = ("          payload = { sessionId: await createSessionForWorkspace(ctx, workspace, args.agentPreset), workspaceId }\n")

BLOCK = """        } else if (req.method === 'POST' && segments.length === 2 && segments[1] === 'rename') {
          // 本地补丁（2026-12-14）：DSH 核心有 sessionController.rename，但网关没开口子。
          // 影刀自愈的「每日复核会话」需要固定标题（带日期），这里补一条路由。
          const args = await readJson(req)
          const sessionId = String(args.sessionId || '').trim()
          const title = String(args.title || '').trim()
          if (!sessionId) throw httpError(400, 'sessionId is required')
          if (!title) throw httpError(400, 'title is required')
          const controller = ctx.get('sessionController')
          if (!controller || typeof controller.rename !== 'function') {
            throw httpError(503, 'sessionController.rename unavailable')
          }
          payload = await controller.rename({ sessionId, title })
"""

MARKER = "segments[1] === 'rename'"


def _read() -> str:
    if not HOST.exists():
        raise SystemExit(f"find not found: {HOST}")
    # 按字节读取再解码，绝不让 Windows 文本模式把整份 host.js 的 LF 翻译成 CRLF。
    return HOST.read_bytes().decode("utf-8")


def _write(text: str) -> None:
    # 按字节写回，保留原有换行；否则后续按 LF 上下文做的 fix13.patch 会套不上。
    HOST.write_bytes(text.encode("utf-8"))


def status() -> int:
    text = _read()
    print(f"host: {HOST}")
    print("patched:" , MARKER in text)
    return 0


def apply_patch() -> int:
    text = _read()
    if MARKER in text:
        print("already patched, nothing to do")
        return 0
    if ANCHOR not in text:
        raise SystemExit("anchor not found; DSH upgrade changed host.js, inspect it first")
    _write(text.replace(ANCHOR, ANCHOR + BLOCK, 1))
    print("patched. restart DSH to take effect.")
    return 0


def revert() -> int:
    text = _read()
    if MARKER not in text:
        print("not patched, nothing to do")
        return 0
    if BLOCK not in text:
        raise SystemExit("marker present but block text differs; revert manually")
    _write(text.replace(BLOCK, "", 1))
    print("reverted. restart DSH to take effect.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="dsh-api-gateway 会话改名路由补丁")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--revert", action="store_true")
    a = ap.parse_args()
    if a.status:
        return status()
    if a.apply:
        return apply_patch()
    return revert()


if __name__ == "__main__":
    sys.exit(main())

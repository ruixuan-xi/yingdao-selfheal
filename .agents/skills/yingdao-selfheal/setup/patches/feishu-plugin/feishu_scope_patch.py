#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给本机 DSH 的飞书 IM 插件打「仅 RPA 工作区走飞书」过滤补丁。

过滤对象：审批/授权卡片（approval/request）与结构化提问卡片
（user-questions/request）。只有会话工作目录在插件 state.json 的
`sessionCwd`（当前为 RPA 目录）或其子目录内才发飞书；其他会话、缺失
工作目录的会话一律交回 DSH 桌面端本地处理。

插件升级/重装会覆盖 lib/answers.js；升级后运行本脚本即可重新应用。
补丁写入后还需要重启 DSH Desktop，运行中的进程不会热加载。

用法：
  python feishu_scope_patch.py             # 幂等应用（已打补丁则不改）
  python feishu_scope_patch.py --check     # 仅检查：已打补丁退出0，否则1
  python feishu_scope_patch.py --dry-run   # 仅预览，不写文件
  python feishu_scope_patch.py --file <...\\dsh-plugin-feishu-im\\lib\\answers.js>
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

MARKERS = ("isFeishuWorkspaceSession", "approval-delegated-local", "question-delegated-local")
DEFAULT_TARGET = (
    Path.home() / ".dsh" / "profiles" / "desktop" / "node_modules"
    / "dsh-plugin-feishu-im" / "lib" / "answers.js"
)

IMPORT_ANCHOR = "import { PERMISSION_MODES, shouldAutoApprove } from './permissions.js'\n"
HELPER_BLOCK = """import { isAbsolute, relative, resolve, sep } from 'node:path'

/**
 * [local patch] Whether a session's workspace belongs to the RPA tree.
 *
 * Approval and structured-question cards are routed to Feishu only for
 * sessions inside the configured RPA workspace. Other workspaces keep DSH's
 * own local prompts.
 * An unknown/missing cwd is never treated as RPA.
 */
export function isFeishuWorkspaceSession(sessionCwd, workspaceRoot) {
  if (typeof sessionCwd !== 'string' || typeof workspaceRoot !== 'string') return false
  const cwd = sessionCwd.trim()
  const root = workspaceRoot.trim()
  if (!cwd || !root) return false
  const normalize = (value) => {
    const resolved = resolve(value)
    return process.platform === 'win32' ? resolved.toLowerCase() : resolved
  }
  const rel = relative(normalize(root), normalize(cwd))
  return rel === '' || (rel !== '..' && !rel.startsWith('..' + sep) && !isAbsolute(rel))
}
"""

APPROVAL_ANCHOR = "    const tool = request.toolName || 'tool'\n"
APPROVAL_BLOCK = """    // [local patch] Only the configured RPA workspace uses Feishu approvals.
    // Every other session falls through to the normal DSH desktop prompt.
    const sessionCwd = request.agent?.session?.header?.cwd
    if (!isFeishuWorkspaceSession(sessionCwd, state.sessionCwd)) {
      trace?.('approval-delegated-local', {
        session: request.agent?.id ? sessionShort(request.agent) : undefined,
        cwd: typeof sessionCwd === 'string' ? sessionCwd : '',
      })
      return next()
    }
"""

QUESTION_ANCHOR = "    const questions = Array.isArray(request.questions) ? request.questions : []\n"
QUESTION_BLOCK = """    // [local patch] Only the configured RPA workspace uses Feishu question
    // cards. Other sessions keep the normal DSH desktop question widget.
    const sessionCwd = request.agent?.session?.header?.cwd
    if (!isFeishuWorkspaceSession(sessionCwd, state.sessionCwd)) {
      trace?.('question-delegated-local', {
        session: request.agent?.id ? sessionShort(request.agent) : undefined,
        cwd: typeof sessionCwd === 'string' ? sessionCwd : '',
      })
      return next()
    }
"""


def is_patched(text: str) -> bool:
    return all(marker in text for marker in MARKERS)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patch_text(text: str) -> str:
    if is_patched(text):
        return text
    if any(marker in text for marker in MARKERS):
        raise ValueError("检测到部分补丁标记，文件状态不完整；请先人工核对，未修改。")
    for label, anchor in (("import", IMPORT_ANCHOR), ("approval", APPROVAL_ANCHOR), ("question", QUESTION_ANCHOR)):
        if text.count(anchor) != 1:
            raise ValueError(
                f"找不到唯一的 {label} 落点（当前插件源码可能已升级/改写）；未修改。"
                "请按 .agents/skills/yingdao-selfheal/setup/patches/feishu-plugin/feishu-workspace-scope.md 人工移植过滤逻辑。"
            )
    text = text.replace(IMPORT_ANCHOR, IMPORT_ANCHOR + HELPER_BLOCK, 1)
    text = text.replace(APPROVAL_ANCHOR, APPROVAL_BLOCK + APPROVAL_ANCHOR, 1)
    text = text.replace(QUESTION_ANCHOR, QUESTION_BLOCK + QUESTION_ANCHOR, 1)
    if not is_patched(text):
        raise ValueError("补丁后自检失败；未修改。")
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description="为飞书插件的审批/提问卡片添加 RPA 工作区过滤")
    ap.add_argument("--file", default=str(DEFAULT_TARGET), help="要打补丁的 answers.js")
    ap.add_argument("--check", action="store_true", help="只检查，不写入")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不写入")
    a = ap.parse_args()
    target = Path(a.file)
    if not target.is_file():
        print(f"找不到插件文件：{target}", file=sys.stderr)
        return 2
    raw = target.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        print(f"不是 UTF-8 文本：{e}", file=sys.stderr)
        return 2
    if is_patched(text):
        print(f"已打补丁，无需修改：{target}")
        return 0
    if a.check:
        print(f"尚未打补丁（或插件升级后补丁被覆盖）：{target}")
        return 1
    try:
        patched = patch_text(text)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    if patched == text:
        print(f"已打补丁，无需修改：{target}")
        return 0
    if a.dry_run:
        print(f"预览：将在 {target} 添加审批/提问的 RPA 工作区过滤；未写入。")
        return 0
    backup = target.with_name(target.name + ".bak-pre-rpa-filter-" + time.strftime("%Y%m%d-%H%M%S"))
    backup.write_bytes(raw)
    tmp = target.with_name(target.name + ".tmp-rpa-scope-patch")
    tmp.write_bytes(patched.encode("utf-8"))
    os.replace(tmp, target)
    print(f"补丁已写入：{target}")
    print(f"备份：{backup}")
    print(f"before_sha256={sha256(raw)} after_sha256={sha256(patched.encode('utf-8'))}")
    print("请重启 DSH Desktop 后生效；已有待处理卡片需重新触发或处理/等待超时。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

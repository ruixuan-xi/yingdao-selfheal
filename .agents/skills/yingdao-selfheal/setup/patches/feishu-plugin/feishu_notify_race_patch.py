#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复本机飞书 IM 插件进度卡与最终回复的 PATCH 竞态。

目标：本机 DSH Desktop 的 dsh-plugin-feishu-im/lib/notify.js。
适用基线：dsh-plugin-feishu-im 1.16.1，且已包含本地「实时进度卡」补丁。
插件升级/重装会覆盖 notify.js；升级后运行本脚本检查并重新应用。
写入并重启 DSH Desktop 后生效（运行中的 Node 进程不会热加载）。

用法：
  python feishu_notify_race_patch.py --check
  python feishu_notify_race_patch.py --apply
  python feishu_notify_race_patch.py --dry-run
  python feishu_notify_race_patch.py --revert
  python feishu_notify_race_patch.py --file <path/to/notify.js> --check
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

DEFAULT_TARGET = (
    Path.home() / ".dsh" / "profiles" / "desktop" / "node_modules"
    / "dsh-plugin-feishu-im" / "lib" / "notify.js"
)

# 仅用于记录/人工核对；实际应用与检查以源码锚点为准。
KNOWN_BEFORE_SHA256 = "79ef65cb021211e270f9c131e6515f9a9155f97ff786b168a9cf105e86ae674e"
KNOWN_AFTER_SHA256 = "165fdfff0e6f0c3b53dfeba99c1aa52c871f13f610679367801c10ebf6087de1"

PATCH_MARKERS = (
    "p.flushPromise = Promise.resolve().then(async () => {",
    "try { await p.flushPromise } catch { /* progressFlush logs its own failure */ }",
    "try { await p.flushPromise } catch { /* best-effort cleanup */ }",
)

# Downstream overlay from feishu_progress_steer_patch.py. 必须先回滚它，才能回滚本补丁；
# 否则会把 steer 的代码留在没有竞态修复的 notify.js 上，形成自检仍报“已打补丁”的混合状态。
STEER_MARKERS = (
    "createdAt: 0, lastSentAt: 0, timer: null, kick: null,",
    "const interjected = Boolean(p.createdAt && replyAt && replyAt > p.createdAt + 100)",
    "content: '已处理完成，见下方'",
)


def has_steer_overlay(text: str) -> bool:
    return any(marker in text for marker in STEER_MARKERS)

OLD_PROGRESS_FLUSH = """  async function progressFlush(sid) {
    const p = progress.get(sid)
    if (!p || p.closed || !p.messageId || p.flushing) return
    p.flushing = true
    try {
      const state = await readState()
      if (!state.appId || !state.appSecret) return
      p.lastSentAt = Date.now()
      const r = await updateCard(state, p.messageId, progressCard(p))
      if (r?.error) trace?.('progress-update-failed', { error: r.error })
    } catch (error) {
      trace?.('progress-update-failed', { error: String((error && error.message) || error) })
    } finally {
      p.flushing = false
    }
  }
"""

NEW_PROGRESS_FLUSH = """  async function progressFlush(sid) {
    const p = progress.get(sid)
    if (!p || p.closed || !p.messageId || p.flushPromise) return
    p.flushPromise = Promise.resolve().then(async () => {
      try {
        const state = await readState()
        // turn/end 可能发生在 readState()/updateCard() 等待期间：已结束就不再写进度，
        // 否则迟到的进度 PATCH 会覆盖 deliverFinalReply() 已写入的最终回复。
        if (p.closed || !state.appId || !state.appSecret) return
        p.lastSentAt = Date.now()
        const r = await updateCard(state, p.messageId, progressCard(p))
        if (r?.error) trace?.('progress-update-failed', { error: r.error })
      } catch (error) {
        trace?.('progress-update-failed', { error: String((error && error.message) || error) })
      } finally {
        p.flushPromise = null
      }
    })
    return p.flushPromise
  }
"""

OLD_PROGRESS_STATE = "        closed: false, creating: null, flushing: false,\n"
NEW_PROGRESS_STATE = "        closed: false, creating: null, flushPromise: null,\n"

OLD_TURN_END_COMMENT = """      // Do not recall the card. deliverFinalReply() below awaits any in-flight
      // send and PATCHes the very same message into the final DSH 回复 card.
"""
NEW_TURN_END_COMMENT = """      // Do not recall the card. deliverFinalReply() below awaits any in-flight
      // send/progress PATCH, then patches the same message into the final card.
"""

OLD_FINAL_REPLY_WAIT = """    if (p.creating) {
      try { await p.creating } catch { /* progressEnsure logs its own failure */ }
    }
    progress.delete(sid)

    const state = await readState()
"""

NEW_FINAL_REPLY_WAIT = """    // 先封住这张卡的进度入口并摘掉映射，避免等待刷新期间下一轮又复用/删除它。
    p.closed = true
    if (p.timer) { clearTimeout(p.timer); p.timer = null }
    if (p.kick) { clearTimeout(p.kick); p.kick = null }
    if (progress.get(sid) === p) progress.delete(sid)

    if (p.creating) {
      try { await p.creating } catch { /* progressEnsure logs its own failure */ }
    }
    // 在途进度 PATCH 必须先落地，最终回复才能覆盖同一张卡；反过来会被它覆盖。
    if (p.flushPromise) {
      try { await p.flushPromise } catch { /* progressFlush logs its own failure */ }
    }

    const state = await readState()
"""

OLD_DROP_PROGRESS = """  /** Remove a temporary progress card when the turn will not produce a final reply. */
  async function dropProgress(sessionId) {
    const p = progress.get(String(sessionId))
    if (!p) return
    p.closed = true
    if (p.timer) { clearTimeout(p.timer); p.timer = null }
    if (p.kick) { clearTimeout(p.kick); p.kick = null }
    if (p.creating) {
      try { await p.creating } catch { /* best-effort cleanup */ }
    }
    progress.delete(String(sessionId))
    if (p.messageId) {
"""

NEW_DROP_PROGRESS = """  /** Remove a temporary progress card when the turn will not produce a final reply. */
  async function dropProgress(sessionId) {
    const sid = String(sessionId)
    const p = progress.get(sid)
    if (!p) return
    p.closed = true
    if (p.timer) { clearTimeout(p.timer); p.timer = null }
    if (p.kick) { clearTimeout(p.kick); p.kick = null }
    if (progress.get(sid) === p) progress.delete(sid)
    if (p.creating) {
      try { await p.creating } catch { /* best-effort cleanup */ }
    }
    if (p.flushPromise) {
      try { await p.flushPromise } catch { /* best-effort cleanup */ }
    }
    if (p.messageId) {
"""

BLOCK_REPLACEMENTS = (
    ("progressFlush", OLD_PROGRESS_FLUSH, NEW_PROGRESS_FLUSH),
    ("progress state", OLD_PROGRESS_STATE, NEW_PROGRESS_STATE),
    ("turn/end comment", OLD_TURN_END_COMMENT, NEW_TURN_END_COMMENT),
    ("deliverFinalReply", OLD_FINAL_REPLY_WAIT, NEW_FINAL_REPLY_WAIT),
    ("dropProgress", OLD_DROP_PROGRESS, NEW_DROP_PROGRESS),
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_patched(text: str) -> bool:
    return all(marker in text for marker in PATCH_MARKERS)


def has_partial_marker(text: str) -> bool:
    return any(marker in text for marker in PATCH_MARKERS) and not is_patched(text)


def patch_text(text: str) -> str:
    if is_patched(text):
        return text
    if has_partial_marker(text):
        raise ValueError("检测到不完整的补丁标记；请人工核对，未修改文件。")
    if has_steer_overlay(text):
        raise ValueError(
            "检测到已应用/残留的 feishu_progress_steer_patch.py（下游 steer 补丁），但竞态补丁不完整；"
            "这是混合状态。请按顺序修复：先处理 steer 补丁，再重新应用本竞态补丁；未修改文件。"
        )
    out = text
    for label, old, new in BLOCK_REPLACEMENTS:
        count = out.count(old)
        if count != 1:
            raise ValueError(
                f"补丁落点 {label!r} 不唯一或不匹配（匹配 {count} 次）；"
                "当前 notify.js 可能已升级/改写，未修改文件。"
                "请按 .agents/skills/yingdao-selfheal/setup/patches/feishu-plugin/notify-race.md 人工移植，不要整文件覆盖新版。"
            )
        out = out.replace(old, new, 1)
    if not is_patched(out):
        raise ValueError("补丁后自检失败；未修改文件。")
    return out


def unpatch_text(text: str) -> str:
    if not is_patched(text):
        if has_partial_marker(text):
            raise ValueError("检测到不完整的补丁标记；请人工核对，未修改文件。")
        return text
    if has_steer_overlay(text):
        raise ValueError(
            "检测到下游 feishu_progress_steer_patch.py 已应用；不能单独回滚竞态补丁。"
            "请先运行 feishu_progress_steer_patch.py --revert，再回滚本补丁；未修改文件。"
        )
    out = text
    for label, old, new in BLOCK_REPLACEMENTS:
        count = out.count(new)
        if count != 1:
            raise ValueError(
                f"回退落点 {label!r} 不唯一或不匹配（匹配 {count} 次）；未修改文件。"
            )
        out = out.replace(new, old, 1)
    if is_patched(out) or has_partial_marker(out):
        raise ValueError("回退后自检失败；未修改文件。")
    return out


def write_atomic(target: Path, data: bytes) -> None:
    tmp = target.with_name(target.name + ".tmp-feishu-notify-race-patch")
    tmp.write_bytes(data)
    try:
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description="修复飞书插件进度卡与最终回复的更新竞态")
    parser.add_argument("--file", default=str(DEFAULT_TARGET), help="要处理的 notify.js")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只检查：已打补丁退出0，未打退出1")
    mode.add_argument("--apply", action="store_true", help="应用补丁（默认动作；已打则不改）")
    mode.add_argument("--revert", action="store_true", help="还原为补丁前代码")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不写文件")
    args = parser.parse_args()
    target = Path(args.file)
    if not target.is_file():
        print(f"找不到插件文件：{target}", file=sys.stderr)
        return 2
    raw = target.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"不是 UTF-8 文本：{exc}", file=sys.stderr)
        return 2

    if args.check:
        if is_patched(text):
            print(f"已打补丁，无需修改：{target}")
            return 0
        if has_partial_marker(text):
            print(f"检测到不完整的补丁标记，请人工核对：{target}", file=sys.stderr)
            return 2
        if has_steer_overlay(text):
            print("检测到 steer 补丁标记但竞态补丁不完整（混合状态），请人工核对："
                  f"{target}", file=sys.stderr)
            return 2
        print(f"尚未打补丁（或插件升级后补丁被覆盖）：{target}")
        return 1

    if args.revert:
        try:
            reverted = unpatch_text(text)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if reverted == text:
            print(f"未打补丁，无需还原：{target}")
            return 0
        if args.dry_run:
            print(f"预览：将还原 {target}；before_sha256={sha256(raw)}；未写入。")
            return 0
        backup = target.with_name(target.name + ".bak-before-revert-progress-race-" + time.strftime("%Y%m%d-%H%M%S"))
        backup.write_bytes(raw)
        write_atomic(target, reverted.encode("utf-8"))
        if target.read_bytes() != reverted.encode("utf-8"):
            print("回退后回读不一致，请人工检查。", file=sys.stderr)
            return 2
        print(f"已还原：{target}")
        print(f"回退前备份：{backup}")
        print("请重启 DSH Desktop 后生效。")
        return 0

    if is_patched(text):
        print(f"已打补丁，无需修改：{target}")
        return 0
    try:
        patched = patch_text(text)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.dry_run:
        print(
            f"预览：将为 {target} 应用进度卡竞态补丁；"
            f"before_sha256={sha256(raw)} after_sha256={sha256(patched.encode('utf-8'))}；未写入。"
        )
        return 0
    backup = target.with_name(target.name + ".bak-pre-race-fix-" + time.strftime("%Y%m%d-%H%M%S"))
    backup.write_bytes(raw)
    patched_bytes = patched.encode("utf-8")
    write_atomic(target, patched_bytes)
    if target.read_bytes() != patched_bytes:
        print("补丁后回读不一致，请人工检查。", file=sys.stderr)
        return 2
    print(f"补丁已写入：{target}")
    print(f"备份：{backup}")
    print(f"before_sha256={sha256(raw)} after_sha256={sha256(patched_bytes)}")
    print("请重启 DSH Desktop 后生效；可用 .agents/skills/yingdao-selfheal/setup/patches/feishu-plugin/tests/test_feishu_notify_race.mjs 回归。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书插件：进度卡之后用户插话（steer），最终回复要发在追加消息下面。

目标：%USERPROFILE%\\.dsh\\profiles\\desktop\\node_modules\\dsh-plugin-feishu-im\\lib\\notify.js
前置：dsh-plugin-feishu-im 1.16.1 已包含本地进度卡 + feishu_notify_race_patch.py 补丁。
写入后需重启 DSH Desktop / 重新加载插件才生效。

行为：
  - 没有插话：进度卡原地 PATCH 成最终「💬 DSH 回复」（原行为，不变）。
  - 进度卡发出后收到飞书追加消息（pendingReply.at > p.createdAt）：
    最终回复另发一条新卡到下方，旧进度卡改成「已处理完成，见下方」。

用法：
  python feishu_progress_steer_patch.py --check
  python feishu_progress_steer_patch.py --apply
  python feishu_progress_steer_patch.py --dry-run
  python feishu_progress_steer_patch.py --revert
  python feishu_progress_steer_patch.py --file <notify.js> --check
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
KNOWN_BEFORE_SHA256 = "165fdfff0e6f0c3b53dfeba99c1aa52c871f13f610679367801c10ebf6087de1"
PATCH_MARKERS = (
    "createdAt: 0, lastSentAt: 0, timer: null, kick: null,",
    "const interjected = Boolean(p.createdAt && replyAt && replyAt > p.createdAt + 100)",
    "content: '已处理完成，见下方'",
)

# feishu_notify_race_patch.py 必须已完整应用，本补丁才能覆盖其上。
RACE_MARKERS = (
    "p.flushPromise = Promise.resolve().then(async () => {",
    "try { await p.flushPromise } catch { /* progressFlush logs its own failure */ }",
    "try { await p.flushPromise } catch { /* best-effort cleanup */ }",
)


def has_race_prereq(text: str) -> bool:
    return all(m in text for m in RACE_MARKERS)

OLD_STATE = """        chatId: waiting.chatId || '', messageId: '', lastSentAt: 0, timer: null, kick: null,
        closed: false, creating: null, flushPromise: null,
"""
NEW_STATE = """        chatId: waiting.chatId || '', messageId: '', createdAt: 0, lastSentAt: 0, timer: null, kick: null,
        closed: false, creating: null, flushPromise: null,
"""

OLD_SEND = """      try {
        const sent = await sendCard(state, target, progressCard(p))
        // Keep the id even if the turn ended while this send was in flight:
        // deliverFinalReply awaits p.creating and reuses this very message.
        p.messageId = sent?.messageId || ''
        p.lastSentAt = Date.now()
"""
NEW_SEND = """      try {
        // 记录进度卡发出时间：之后若有飞书追加消息（steer）晚于它，最终回复要发到下方。
        p.createdAt = Date.now()
        const sent = await sendCard(state, target, progressCard(p))
        // Keep the id even if the turn ended while this send was in flight:
        // deliverFinalReply awaits p.creating and reuses this very message.
        p.messageId = sent?.messageId || ''
        p.lastSentAt = Date.now()
"""

OLD_FINAL = """      let cards = buildContentCards(payload)
      let r = await updateCard(state, p.messageId, cards[0])
"""
NEW_FINAL = """      let cards = buildContentCards(payload)
      // 进度卡发出后，用户又发了飞书追加消息（steer）：仍属于同一个 turn，
      // 但最终回复不能 PATCH 到上面那张旧卡，否则会停在追加消息上方。
      // 最终回复另发到下方；旧卡只改成「已处理完成，见下方」的指路提示。
      const replyAt = Number(pendingReply?.at || 0)
      const interjected = Boolean(p.createdAt && replyAt && replyAt > p.createdAt + 100)
      if (interjected) {
        try {
          for (const card of cards) {
            const sent = await sendCard(state, { receiveId: chatId, receiveIdType: 'chat_id' }, card)
            if (sent?.messageId) await rememberMessageSession(sent.messageId, sid, chatId, 'outbound')
          }
          const superseded = {
            schema: '2.0',
            config: { update_multi: true, width_mode: 'fill' },
            header: {
              title: { tag: 'plain_text', content: '已处理完成，见下方' },
              subtitle: { tag: 'plain_text', content: answer.subtitle || p.label || 'DSH' },
              template: 'grey',
            },
            body: { elements: [{ tag: 'markdown', content: '👇' }] },
          }
          const done = await updateCard(state, p.messageId, superseded)
          if (done?.error) trace?.('reply-superseded-update-failed', { error: done.error })
          else trace?.('reply-sent-below-followup', { messageId: p.messageId, parts: cards.length })
          return
        } catch (error) {
          trace?.('reply-below-followup-failed', { error: String((error && error.message) || error) })
          // 新发最终回复失败时退回原路径（旧卡原地更新），至少保证最终结果送达。
        }
      }
      let r = await updateCard(state, p.messageId, cards[0])
"""

BLOCK_REPLACEMENTS = (
    ("progress state createdAt", OLD_STATE, NEW_STATE),
    ("progress send createdAt", OLD_SEND, NEW_SEND),
    ("final below followup", OLD_FINAL, NEW_FINAL),
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_patched(text: str) -> bool:
    return all(m in text for m in PATCH_MARKERS)


def has_partial(text: str) -> bool:
    return any(m in text for m in PATCH_MARKERS) and not is_patched(text)


def patch_text(text: str) -> str:
    if not has_race_prereq(text):
        raise ValueError("缺少前置 feishu_notify_race_patch.py（或该补丁不完整）；请先应用/修复竞态补丁，未修改文件。")
    if is_patched(text):
        return text
    if has_partial(text):
        raise ValueError("检测到不完整补丁标记，请人工核对；未修改文件。")
    out = text
    for label, old, new in BLOCK_REPLACEMENTS:
        n = out.count(old)
        if n != 1:
            raise ValueError(f"补丁落点 {label!r} 匹配 {n} 次（应 1）；当前 notify.js 可能已升级，未修改文件。")
        out = out.replace(old, new, 1)
    if not is_patched(out):
        raise ValueError("补丁后自检失败；未修改文件。")
    return out


def unpatch_text(text: str) -> str:
    if not is_patched(text):
        if has_partial(text):
            raise ValueError("检测到不完整补丁标记，请人工核对；未修改文件。")
        return text
    out = text
    for label, old, new in BLOCK_REPLACEMENTS:
        n = out.count(new)
        if n != 1:
            raise ValueError(f"回退落点 {label!r} 匹配 {n} 次（应 1）；未修改文件。")
        out = out.replace(new, old, 1)
    if is_patched(out) or has_partial(out):
        raise ValueError("回退后自检失败；未修改文件。")
    return out


def write_atomic(target: Path, data: bytes) -> None:
    tmp = target.with_name(target.name + ".tmp-feishu-progress-steer-patch")
    tmp.write_bytes(data)
    try:
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def main() -> int:
    ap = argparse.ArgumentParser(description="飞书插件：steer 后最终回复发到追加消息下面")
    ap.add_argument("--file", default=str(DEFAULT_TARGET))
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--revert", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    target = Path(a.file)
    if not target.is_file():
        print(f"找不到插件文件：{target}", file=sys.stderr); return 2
    raw = target.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        print(f"不是 UTF-8：{e}", file=sys.stderr); return 2
    if a.check:
        if is_patched(text):
            if not has_race_prereq(text):
                print(f"检测到 steer 标记但缺少竞态补丁（混合状态）：{target}", file=sys.stderr)
                return 2
            print(f"已打补丁，无需修改：{target}"); return 0
        if has_partial(text):
            print(f"检测到不完整补丁标记：{target}", file=sys.stderr); return 2
        print(f"未打补丁：{target}"); return 1
    if a.revert:
        try:
            out = unpatch_text(text)
        except ValueError as e:
            print(str(e), file=sys.stderr); return 2
        if out == text:
            print(f"未打补丁，无需还原：{target}"); return 0
        if a.dry_run:
            print(f"预览：将还原 {target}；未写入。"); return 0
        backup = target.with_name(target.name + ".bak-before-revert-progress-steer-" + time.strftime("%Y%m%d-%H%M%S"))
        backup.write_bytes(raw)
        write_atomic(target, out.encode("utf-8"))
        print(f"已还原：{target}\n备份：{backup}\n请重启 DSH Desktop 后生效。"); return 0
    if is_patched(text):
        if not has_race_prereq(text):
            print("检测到 steer 已打但竞态补丁缺失（混合状态）；请先按 README 修复竞态补丁："
                  f"{target}", file=sys.stderr); return 2
        print(f"已打补丁，无需修改：{target}"); return 0
    try:
        patched = patch_text(text)
    except ValueError as e:
        print(str(e), file=sys.stderr); return 2
    if a.dry_run:
        print(f"预览：将为 {target} 应用进度卡插话位置补丁；未写入。\nbefore_sha256={sha256(raw)} after_sha256={sha256(patched.encode('utf-8'))}"); return 0
    backup = target.with_name(target.name + ".bak-pre-progress-steer-" + time.strftime("%Y%m%d-%H%M%S"))
    backup.write_bytes(raw)
    data = patched.encode("utf-8")
    write_atomic(target, data)
    if target.read_bytes() != data:
        print("写入后回读不一致，请人工检查。", file=sys.stderr); return 2
    print(f"补丁已写入：{target}\n备份：{backup}\nbefore_sha256={sha256(raw)} after_sha256={sha256(data)}\n请重启 DSH Desktop 后生效。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

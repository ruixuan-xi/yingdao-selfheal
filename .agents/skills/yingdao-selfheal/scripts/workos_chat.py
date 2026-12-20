"""WorkOS 飞书 /new 闲聊 → 本地 DSH 会话。

与自愈 relay 分开：不占修复队列 busy、不写报错台账、不用固定会话标题。
WorkOS Agent 在用户发送 `/new <消息>`（且不是自愈派单）时调用 new_dsh_chat，
把去掉 /new 的原话发给本地 DSH 新会话；DSH 自己生成标题。后续同一 WorkOS
会话里的消息由 Agent 带返回的 chat_id 调 send_dsh_chat_message，回到同一
DSH 会话。后台线程查 DSH 任务；完成后用 WorkOS 飞书应用把 DSH 原始最终
文本作为「💬 DSH 回复」卡片发到 WORKOS_CHAT_ID 私聊。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from selfheal_runtime import STATE_DIR
from dsh_client import DshError
from workos_attachments import (AttachmentError, materialize_attachments, build_dsh_payload,
                                summarize, cleanup_attachments)

CHATS_FILE = STATE_DIR / "workos_chats.json"
MAX_MESSAGE_CHARS = 8000
MAX_DELIVERY_ATTEMPTS = 20
POLL_INTERVAL_SECONDS = 1.0

_WORKER_LOCK = threading.Lock()
_WORKER: dict = {"thread": None}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _err(code: str, message: str, **extra) -> dict:
    out = {"ok": False, "error": code, "message": message}
    out.update(extra)
    return out


def _load_state() -> dict:
    try:
        data = json.loads(CHATS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("chats"), dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"version": 1, "chats": {}}


def _save_state(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CHATS_FILE.with_name(CHATS_FILE.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CHATS_FILE)


def _clean_message(raw: object, *, strip_new_command: bool = False) -> str:
    msg = str(raw or "").strip()
    if strip_new_command and msg.startswith("/new"):
        rest = msg[4:]
        if not rest or rest[0].isspace():
            msg = rest.strip()
    return msg


def _session_title(session_id: str) -> str:
    """DSH 自动生成的标题在 session/title 事件里；只读不写，不改名。"""
    try:
        import dsh_progress
        path = dsh_progress.find_session_file(session_id)
        events = dsh_progress.read_session_events(path) if path else None
        for ev in reversed(events or []):
            if ev.get("type") != "session/title":
                continue
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            title = str(data.get("title") or "").strip()
            if title:
                return title
    except Exception:  # noqa: BLE001
        pass
    return ""


def _refresh_title(rec: dict) -> bool:
    title = _session_title(str(rec.get("session_id") or ""))
    if title and title != rec.get("title"):
        rec["title"] = title
        return True
    return False


def _delivery_uuid(chat_id: str, task_id: str, part: int) -> str:
    digest = hashlib.sha256(f"{chat_id}:{task_id}:{part}".encode("utf-8")).hexdigest()[:32]
    return "shchat-" + digest


def _progress_uuid(chat_id: str, task_id: str) -> str:
    digest = hashlib.sha256(f"{chat_id}:{task_id}:progress".encode("utf-8")).hexdigest()[:32]
    return "shchatpg-" + digest


def _deliver_chat(w, rec: dict) -> dict:
    """用 WorkOS 飞书机器人把 DSH 原始最终文本发成蓝色「💬 DSH 回复」卡片。"""
    chat_id = str(rec.get("chat_id") or "")
    task_id = str(rec.get("task_id") or "")
    prev = rec.get("delivery") if isinstance(rec.get("delivery"), dict) else {}
    if prev.get("ok") and str(prev.get("task_id") or "") == task_id:
        return prev
    if str(prev.get("task_id") or "") != task_id:
        prev = {}
    attempts = int(prev.get("attempts") or 0) + 1
    if attempts > MAX_DELIVERY_ATTEMPTS:
        return prev
    _refresh_title(rec)

    target = w._setting("WORKOS_CHAT_ID")
    app_id = w._setting("WORKOS_BOT_FEISHU_APP_ID")
    secret = w._setting("WORKOS_BOT_FEISHU_APP_SECRET")
    base = (w._setting("WORKOS_BOT_FEISHU_API_BASE") or "https://open.feishu.cn").rstrip("/")
    cards = w._build_dsh_reply_cards(rec) if target else []
    sent_ids = list(prev.get("message_ids") or []) if prev.get("task_id") == task_id else []
    image_messages = list(prev.get("image_messages") or []) if prev.get("task_id") == task_id else []
    progress = rec.get("progress_card") if isinstance(rec.get("progress_card"), dict) else {}
    progress_mid = str(progress.get("message_id") or "")
    pointer_ok = bool(prev.get("progress_pointer_ok")) or not progress_mid
    error_code, detail = "", ""

    if not target:
        error_code, detail = "missing_workos_chat_id", "缺 WORKOS_CHAT_ID"
    elif not app_id or not secret:
        error_code, detail = "not_configured", "缺 WORKOS_BOT_FEISHU_APP_ID / WORKOS_BOT_FEISHU_APP_SECRET"
    else:
        token_resp = w._feishu_http(
            "POST", base + "/open-apis/auth/v3/tenant_access_token/internal",
            body={"app_id": app_id, "app_secret": secret})
        token = str(token_resp.get("tenant_access_token") or "")
        if token_resp.get("code") != 0 or not token:
            error_code = "feishu_token_failed"
            detail = f"code={token_resp.get('code')} msg={str(token_resp.get('msg') or '')[:200]}"
        else:
            for idx in range(len(sent_ids), len(cards)):
                payload = {
                    "receive_id": target,
                    "msg_type": "interactive",
                    "content": json.dumps(cards[idx], ensure_ascii=False),
                    "uuid": _delivery_uuid(chat_id, task_id, idx),
                }
                resp = w._feishu_http(
                    "POST", base + "/open-apis/im/v1/messages?receive_id_type=chat_id",
                    token=token, body=payload)
                data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                mid = str(data.get("message_id") or "")
                if resp.get("code") == 0 and mid:
                    sent_ids.append(mid)
                else:
                    error_code = "feishu_send_failed"
                    detail = (f"part {idx + 1}/{len(cards)} code={resp.get('code')} "
                              f"msg={str(resp.get('msg') or '')[:200]}")
                    break
            if not error_code and len(sent_ids) != len(cards):
                error_code = "feishu_send_failed"
                detail = f"sent={len(sent_ids)} expected={len(cards)}"
            if not error_code:
                # 最终回答里的本地图片（如 ![截图](D:\...\x.png)）：先发完文字卡片，
                # 再把图片上传到飞书并作为 image 消息紧跟在下面。飞书卡片只接受
                # 上传得到的 image_key，直接写本地路径会导致整条回复发送失败。
                image_messages, img_error, img_detail = w._send_pending_local_images(
                    base, token, target, rec.get("final_output") or "", image_messages)
                if img_error:
                    error_code, detail = img_error, img_detail
            if not error_code and progress_mid and not pointer_ok:
                # 闲聊的进度卡统一留在原位置改成指路提示；最终回复永远是完成时新发到下方，
                # 这样用户等待期间的任何追加消息都不会把最终回复压在旧卡片位置。
                old_resp = w._feishu_http(
                    "PATCH", base + "/open-apis/im/v1/messages/" + progress_mid, token=token,
                    body={"content": json.dumps(w._build_superseded_progress_card(rec),
                                               ensure_ascii=False)})
                if old_resp.get("code") == 0:
                    pointer_ok = True
                else:
                    error_code = "progress_pointer_failed"
                    detail = f"code={old_resp.get('code')} msg={str(old_resp.get('msg') or '')[:200]}"

    delivery = {
        "ok": not error_code, "task_id": task_id, "attempts": attempts,
        "message_ids": sent_ids, "image_messages": image_messages,
        "at": _now_iso(), "target_chat_id": target,
        "progress_message_id": progress_mid, "progress_pointer_ok": pointer_ok,
    }
    if error_code:
        delivery.update(error=error_code, detail=str(detail)[:300])
    rec["delivery"] = delivery
    return delivery


def _chat_label(w, rec: dict) -> str:
    workspace = w._dsh_workspace_title()
    title = str(rec.get("title") or "").strip()
    return f"{workspace} › {title}" if title else workspace


def _update_progress(w, rec: dict, now: float | None = None) -> dict | None:
    """按 DSH 会话事件发/更新蓝色进度卡（和自愈同款文案）。完成后另发最终回复，旧卡改指路。"""
    import dsh_progress as dp
    now = time.time() if now is None else float(now)
    path = dp.find_session_file(str(rec.get("session_id") or ""))
    events = dp.read_session_events(path) if path else None
    turn = float(rec.get("turn_started_ts") or 0)
    progress = dp.parse_turn_progress(events or [], turn)
    if not progress.get("started") or progress.get("ended"):
        return None
    started_at = float(progress.get("started_at") or turn)
    elapsed = max(0.0, now - started_at)
    steps = int(progress.get("steps") or 0)
    last_note = str(progress.get("last_note") or "")
    target = w._setting("WORKOS_CHAT_ID")
    app_id = w._setting("WORKOS_BOT_FEISHU_APP_ID")
    secret = w._setting("WORKOS_BOT_FEISHU_APP_SECRET")
    base = (w._setting("WORKOS_BOT_FEISHU_API_BASE") or "https://open.feishu.cn").rstrip("/")
    if not target or not app_id or not secret:
        return None
    task_id = str(rec.get("task_id") or "")
    pc = rec.get("progress_card") if isinstance(rec.get("progress_card"), dict) else {}
    card = dp.build_progress_card(_chat_label(w, rec), steps, last_note, elapsed)
    card_hash = hashlib.sha256(
        json.dumps(card, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    if not pc.get("message_id"):
        if not progress.get("has_tool") and elapsed < 1.2:
            return None
        token = dp._tenant_token(w, base, app_id, secret, now)
        if not token:
            return None
        body = {"receive_id": target, "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
                "uuid": _progress_uuid(str(rec.get("chat_id") or ""), task_id)}
        resp = w._feishu_http(
            "POST", base + "/open-apis/im/v1/messages?receive_id_type=chat_id",
            token=token, body=body)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        mid = str(data.get("message_id") or "")
        if resp.get("code") != 0 or not mid:
            return None
        pc = {"task_id": task_id, "dsh_turn_started_at": started_at, "anchor_ts": turn,
              "created_ts": now, "message_id": mid, "last_sent_at": now,
              "last_hash": card_hash, "steps": steps, "last_note": last_note, "finalized": False}
        rec["progress_card"] = pc
        rec["updated_at"] = _now_iso()
        return {"chat_id": rec.get("chat_id"), "action": "progress_create", "message_id": mid}

    if now - float(pc.get("last_sent_at") or 0) < 2.5:
        return None
    if str(pc.get("last_hash") or "") == card_hash:
        return None
    token = dp._tenant_token(w, base, app_id, secret, now)
    if not token:
        return None
    mid = str(pc.get("message_id") or "")
    resp = w._feishu_http(
        "PATCH", base + "/open-apis/im/v1/messages/" + mid, token=token,
        body={"content": json.dumps(card, ensure_ascii=False)})
    if resp.get("code") != 0:
        return None
    pc.update(task_id=task_id, last_sent_at=now, last_hash=card_hash, steps=steps, last_note=last_note)
    rec["progress_card"] = pc
    rec["updated_at"] = _now_iso()
    return {"chat_id": rec.get("chat_id"), "action": "progress_update", "message_id": mid}


def step_once(w, now: float | None = None) -> list[dict]:
    """查一次所有 WorkOS 闲聊任务；DSH done 后发送/重试最终回复卡片。"""
    now = time.time() if now is None else float(now)
    actions: list[dict] = []
    with w._LOCK:
        st = _load_state()
        chats = st.get("chats") or {}
        changed = False
        for chat_id, rec in list(chats.items()):
            if not isinstance(rec, dict):
                continue
            try:
                if rec.get("phase") == "running":
                    task_id = str(rec.get("task_id") or "")
                    if not task_id:
                        continue
                    try:
                        client, _workspace = w._new_client()
                    except Exception:  # noqa: BLE001
                        continue
                    try:
                        task = client.task(task_id) or {}
                    except DshError as e:
                        if e.status == 404:
                            rec.update(phase="failed", error="本地 DSH 找不到该 task（可能已重启）",
                                       updated_at=_now_iso())
                            changed = True
                        continue
                    except Exception:  # noqa: BLE001
                        continue
                    if _refresh_title(rec):
                        rec["updated_at"] = _now_iso()
                        changed = True
                    if str(task.get("status") or "") == "done":
                        rec.update(phase="done", final_output=str(task.get("output") or "").strip(),
                                   completed_at=_now_iso(), updated_at=_now_iso())
                        changed = True
                        delivery = _deliver_chat(w, rec)
                        if delivery.get("ok") and isinstance(rec.get("progress_card"), dict):
                            rec["progress_card"]["finalized"] = True
                        actions.append({"chat_id": chat_id, "action": "deliver",
                                        "ok": bool(delivery.get("ok"))})
                    else:
                        progress_action = _update_progress(w, rec, now=now)
                        if progress_action is not None:
                            changed = True
                            actions.append(progress_action)
                    continue
                if rec.get("phase") == "done":
                    prev = rec.get("delivery") if isinstance(rec.get("delivery"), dict) else {}
                    if prev.get("ok") and str(prev.get("task_id") or "") == str(rec.get("task_id") or ""):
                        continue
                    if int(prev.get("attempts") or 0) >= MAX_DELIVERY_ATTEMPTS:
                        continue
                    delivery = _deliver_chat(w, rec)
                    if delivery.get("ok") and isinstance(rec.get("progress_card"), dict):
                        rec["progress_card"]["finalized"] = True
                    changed = True
                    actions.append({"chat_id": chat_id, "action": "retry_delivery",
                                    "ok": bool(delivery.get("ok"))})
            except Exception as e:  # noqa: BLE001
                actions.append({"chat_id": str(chat_id), "action": "error",
                                "error": f"{type(e).__name__}: {e}"})
        if changed:
            _save_state(st)
    return actions


def api_new(body: dict) -> dict:
    """WorkOS 用户 `/new <消息>`：新建本地 DSH 会话（标题由 DSH 自动生成）并提交原话/附件。"""
    import workos_relay as w
    msg = _clean_message(body.get("message"), strip_new_command=True)
    raw_attachments = body.get("attachments")
    if not msg and not raw_attachments:
        return _err("bad_request", "缺少 message（纯图片/文件时请带 attachments）")
    if len(msg) > MAX_MESSAGE_CHARS:
        return _err("bad_request", f"message 过长（最多 {MAX_MESSAGE_CHARS} 字）")
    try:
        local_attachments = materialize_attachments(raw_attachments)
    except AttachmentError as e:
        return _err("bad_attachment", str(e))
    chat_id = "dshchat-" + uuid.uuid4().hex[:16]
    try:
        client, workspace = w._new_client()
    except Exception as e:  # noqa: BLE001
        cleanup_attachments(local_attachments)
        return _err("dsh_unavailable", f"{type(e).__name__}: {e}")
    try:
        session_id = str(client.create_conversation(workspace, title=None) or "")
        if not session_id:
            raise RuntimeError("create_conversation 返回空 session_id")
    except Exception as e:  # noqa: BLE001
        cleanup_attachments(local_attachments)
        return _err("dsh_session_failed", f"新建本地 DSH 会话失败：{type(e).__name__}: {e}")
    try:
        msg_to_send, images = build_dsh_payload(client, workspace, msg, local_attachments)
        task = client.submit(workspace, msg_to_send, session_id=session_id,
                             images=images) or {}
        task_id = str(task.get("taskId") or task.get("task_id") or "")
        if not task_id:
            raise RuntimeError(f"本地 DSH 未返回 taskId：{task}")
    except Exception as e:  # noqa: BLE001
        cleanup_attachments(local_attachments)
        return _err("dsh_submit_failed", f"提交本地 DSH 失败：{type(e).__name__}: {e}")
    cleanup_attachments(local_attachments)
    now_ts = time.time()
    rec = {
        "chat_id": chat_id, "session_id": session_id, "workspace_id": workspace,
        "task_id": task_id, "title": "", "phase": "running", "turn": 1,
        "created_at": _now_iso(), "created_ts": now_ts, "updated_at": _now_iso(),
        "turn_started_ts": now_ts, "final_output": "", "delivery": {}, "progress_card": {},
    }
    with w._LOCK:
        st = _load_state()
        st["chats"][chat_id] = rec
        _save_state(st)
    ensure_worker()
    return {"ok": True, "chat_id": chat_id, "session_id": session_id, "task_id": task_id,
            "phase": "running", "title": "", "attachments": summarize(local_attachments),
            "message": "已转交本地 DSH；完成后会直接通知你。"}


def api_send(body: dict) -> dict:
    """同一 WorkOS 会话后续消息（可带附件）：用 chat_id 回到原 DSH 会话，不新建会话。"""
    import workos_relay as w
    chat_id = str(body.get("chat_id") or "").strip()
    msg = _clean_message(body.get("message"))
    raw_attachments = body.get("attachments")
    if not chat_id:
        return _err("bad_request", "缺少 chat_id")
    if not msg and not raw_attachments:
        return _err("bad_request", "缺少 message 或 attachments")
    if len(msg) > MAX_MESSAGE_CHARS:
        return _err("bad_request", f"message 过长（最多 {MAX_MESSAGE_CHARS} 字）")
    with w._LOCK:
        st = _load_state()
        rec = (st.get("chats") or {}).get(chat_id)
        if not isinstance(rec, dict):
            return _err("not_found", f"没有这个本地 DSH 对话：{chat_id}")
        if rec.get("phase") == "failed":
            return _err("failed", str(rec.get("error") or "该 DSH 会话已失败"))
        if rec.get("phase") == "running":
            # 和本地飞书插件一样：运行中追加默认 steer，并进当前 DSH 回合。
            mode = "steer"
        else:
            prev_delivery = rec.get("delivery") if isinstance(rec.get("delivery"), dict) else {}
            if rec.get("phase") != "done" or not prev_delivery.get("ok"):
                return _err("busy", "上一条回复还没送达，请稍后再发")
            mode = "followup"
        try:
            local_attachments = materialize_attachments(raw_attachments)
        except AttachmentError as e:
            return _err("bad_attachment", str(e))
        try:
            client, workspace = w._new_client()
            msg_to_send, images = build_dsh_payload(client, workspace, msg, local_attachments)
            task = client.submit(workspace, msg_to_send, session_id=rec.get("session_id"),
                                 mode=mode, images=images) or {}
            task_id = str(task.get("taskId") or task.get("task_id") or "")
            if not task_id:
                raise RuntimeError(f"本地 DSH 未返回 taskId：{task}")
        except Exception as e:  # noqa: BLE001
            cleanup_attachments(local_attachments)
            return _err("dsh_submit_failed", f"提交本地 DSH 失败：{type(e).__name__}: {e}")
        cleanup_attachments(local_attachments)
        now_ts = time.time()
        if mode == "steer":
            # 同一 DSH 回合：保留当前进度卡/定时起点，只换这个回合最新的 taskId。
            rec.update(task_id=task_id, updated_at=_now_iso())
        else:
            rec.update(task_id=task_id, phase="running", turn=int(rec.get("turn") or 1) + 1,
                       updated_at=_now_iso(), turn_started_ts=now_ts, final_output="", delivery={},
                       progress_card={}, completed_at="")
        _save_state(st)
    ensure_worker()
    return {"ok": True, "chat_id": chat_id, "session_id": rec.get("session_id"),
            "task_id": task_id, "phase": "running", "turn": rec.get("turn"),
            "delivery_mode": mode, "attachments": summarize(local_attachments),
            "message": "已插话到本地 DSH 当前回合。" if mode == "steer" else "已转交本地 DSH；完成后会直接通知你。"}


def ensure_worker() -> None:
    """bridge 进程内幂等启动 WorkOS 闲聊轮询线程（重启 bridge 后会恢复轮询）。"""
    with _WORKER_LOCK:
        thread = _WORKER.get("thread")
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=_worker_loop, name="workos-dsh-chat", daemon=True)
        _WORKER["thread"] = thread
        thread.start()


def _worker_loop() -> None:
    import workos_relay as w
    while True:
        try:
            step_once(w)
        except Exception as e:  # noqa: BLE001
            print(f"  ! WorkOS DSH 对话轮询异常：{type(e).__name__}: {e}", flush=True)
        time.sleep(POLL_INTERVAL_SECONDS)

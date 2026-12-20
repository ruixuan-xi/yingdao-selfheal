"""WorkOS Agent ⇄ 本地 bridge ⇄ 本地 DSH 的自愈中继。

WorkOS 模式下的链路（2026-12-17 改为派单即止，本地完成直发）：

  watch.py 轮询 → 以用户身份私聊 WorkOS 机器人（dispatch.py）
      → WorkOS Agent 只调一次 submit_selfheal_job，回复“已转交”后结束，不轮询
      → 本模块用 DshClient 新建本地 DSH 会话 / 提交任务 / 支持追问
      → DSH 用 `notify.py --relay` 保存报告并发群 Webhook 通报；
        任务完成后本地用**同一个 WorkOS 飞书机器人**（WORKOS_BOT_FEISHU_APP_ID /
        _APP_SECRET）在私聊里发一张独立的「💬 DSH 回复」卡片（不引用原报错消息）：
        副标题是本地 DSH 话题名，正文是 DSH 原始最终回答 final_output

关键约束：

1. **新错误才新建 DSH 会话**：同一个 job_uuid 重试 submit 直接返回已有会话，
   不重复建话题；标题由本地在创建时用「当前时间 + 应用名」生成。
2. **同一时间只允许一个 dispatched 任务**：沿用 watch.py 的 busy 门。
   一个错误在处理时，新错误继续留在 watch 的 pending 队列里，不会发给 WorkOS。
   对已完成任务的追问会重新占住 busy，避免它和下一轮自动修复抢 Studio。
3. **两路完成通知分开**：`notify.py --relay` 更新台账、保存格式化报告并发群 Webhook；
   独立「DSH 回复」卡片由 `deliver_dsh_reply` 在任务 done 时用同一个 WorkOS 机器人私聊发送，
   内容取 DSH 原始最终回答 final_output，带本地话题标题，不引用原报错消息。
4. get_selfheal_status 保留为诊断接口，不用于自动轮询，避免触发 WorkOS 的
   重复工具调用人工审核。
"""
from __future__ import annotations

import json
import hashlib
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import dlq  # noqa: E402
import error_ledger  # noqa: E402
import screen_ready  # noqa: E402
import selfheal  # noqa: E402
import workspace_config as workspace_cfg  # noqa: E402
from dsh_client import DshClient, DshError  # noqa: E402
from selfheal_runtime import STATE_DIR, file_lock  # noqa: E402
from workos_attachments import (  # noqa: E402
    AttachmentError, materialize_attachments, build_dsh_payload, summarize, cleanup_attachments)

STATE = STATE_DIR
JOBS_FILE = STATE / "workos_jobs.json"
REPORTS_DIR = STATE / "workos_reports"

# 跨进程锁：watch 的 reconcile/进度线程与 bridge 的 submit/followup/进度线程都会改状态。
_LOCK = file_lock(JOBS_FILE)
TERMINAL = ("done", "failed")
MAX_WAIT_SECONDS = 25.0
REPLY_MAX_ATTEMPTS = 20


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _setting(key: str, default: str = "") -> str:
    """环境变量优先，其次运行目录 .env（与 dispatch._setting 同口径）。"""
    v = os.environ.get(key)
    if v is not None and v.strip() != "":
        return v.strip()
    v = selfheal.load_env(selfheal.FEISHU_ENV).get(key)
    return (v if v is not None else default).strip()


def _load_state() -> dict:
    try:
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"version": 1, "jobs": {}}


def _save_state(data: dict) -> None:
    with file_lock(JOBS_FILE):
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = JOBS_FILE.with_name(JOBS_FILE.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, JOBS_FILE)


def _err(code: str, message: str, **extra) -> dict:
    out = {"ok": False, "error": code, "message": message}
    out.update(extra)
    return out


def _report_path(job_uuid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", job_uuid)[:120] or "_missing_"
    return REPORTS_DIR / f"{safe}.json"


def save_relay_report(job_uuid: str, report: dict, message: str) -> dict:
    """notify.py --relay 调用：保存结构化报告和 notify 格式化正文（供手动状态查询/历史留档）。"""
    job = (job_uuid or "").strip()
    if not job:
        return _err("missing_job_uuid", "缺少 job_uuid，无法保存 relay 报告")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    rec = {
        "job_uuid": job,
        "saved_at": _now_iso(),
        "saved_ts": time.time(),
        "report": report if isinstance(report, dict) else {},
        "message": message or "",
    }
    path = _report_path(job)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return {"ok": True, "job_uuid": job, "path": str(path), "saved_at": rec["saved_at"]}


def load_relay_report(job_uuid: str) -> dict | None:
    try:
        d = json.loads(_report_path(job_uuid).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _chat_has_user_message_after(base: str, token: str, chat_id: str, after_ts: float) -> bool:
    """WorkOS 机器人读取私聊记录：进度卡发出后是否出现过用户消息。

    WorkOS Agent 可能把「ok」这种短追加只当聊天回复，没有调用
    send_selfheal_followup，所以本地 rec.turn_started_ts 不会更新。这里直接看
    飞书聊天时间线兜底；只看 sender_type=user，Agent/机器人的卡片回复忽略。
    """
    if not (base and token and chat_id and after_ts):
        return False
    after_ms = int(float(after_ts) * 1000)
    params = {
        "container_id_type": "chat", "container_id": chat_id,
        "start_time": str(max(0, int(after_ts) - 1)), "end_time": str(int(time.time()) + 1),
        "sort_type": "ByCreateTimeAsc", "page_size": "50",
    }
    for _ in range(6):
        resp = _feishu_http(
            "GET", base + "/open-apis/im/v1/messages?" + urllib.parse.urlencode(params),
            token=token)
        if resp.get("code") != 0:
            return False
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        for item in data.get("items") or []:
            sender = item.get("sender") if isinstance(item.get("sender"), dict) else {}
            if sender.get("sender_type") != "user":
                continue
            try:
                created_ms = int(item.get("create_time") or 0)
            except (TypeError, ValueError):
                continue
            if created_ms > after_ms + 200:
                return True
        page_token = str(data.get("page_token") or "")
        if not data.get("has_more") or not page_token:
            break
        params["page_token"] = page_token
    return False


def _feishu_http(method: str, url: str, *, token: str = "",
                 body: dict | None = None, timeout: int = 20) -> dict:
    """Minimal Feishu OpenAPI JSON client. Never returns/logs credentials or tokens."""
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        obj = json.loads(raw) if raw.strip() else {}
        return obj if isinstance(obj, dict) else {"code": -1, "msg": "invalid JSON response"}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:  # noqa: BLE001
            pass
        return {"code": exc.code, "msg": raw[:300]}
    except Exception as exc:  # noqa: BLE001
        return {"code": -1, "msg": f"{type(exc).__name__}: {exc}"}


def _dsh_workspace_title() -> str:
    """从本机 DSH 飞书插件状态读取工作区显示名（截图里的 rpa）；读不到时回退 DSH。"""
    p = (Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
         / "feishu-im" / "state.json")
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
        title = str(st.get("workspaceTitle") or "").strip()
        if title:
            return title
    except Exception:  # noqa: BLE001
        pass
    return "DSH"


def _dsh_reply_uuid(job: str, turn_started_ts: float, message_hash: str, part: int) -> str:
    digest = hashlib.sha256(
        f"{job}:{turn_started_ts:.6f}:{message_hash}:{part}".encode("utf-8")
    ).hexdigest()[:32]
    return "shdsh-" + digest


def _split_card_markdown(text: str, budget: int = 6000, max_parts: int = 6) -> list[str]:
    """像本地 DSH 飞书插件的卡片一样分段；普通长度就是 1 张卡、正文不改。"""
    md = str(text or "").strip() or "（这一轮没有文本输出）"
    if len(md) <= budget:
        return [md]
    blocks = re.split(r"\n\s*\n", md)
    parts: list[str] = []
    cur: list[str] = []
    size = 0
    for block in blocks:
        if len(block) > budget:
            if cur:
                parts.append("\n\n".join(cur)); cur = []; size = 0
            for i in range(0, len(block), budget):
                parts.append(block[i:i + budget])
            continue
        if cur and size + len(block) + 2 > budget:
            parts.append("\n\n".join(cur)); cur = []; size = 0
        cur.append(block); size += len(block) + 2
    if cur:
        parts.append("\n\n".join(cur))
    total = len(parts)
    parts = parts[:max_parts]
    if total > max_parts:
        parts[-1] += f"\n\n<font color='grey'>（内容过长，后 {total - max_parts} 段已省略）</font>"
    return parts


def _build_dsh_reply_cards(rec: dict) -> list[dict]:
    """复刻本地 DSH 飞书插件的蓝色「💬 DSH 回复」卡片。

    副标题是 `<工作区> › <本地 DSH 话题标题>`；正文是本地 DSH 的原始最终回答，
    不是 notify.py 渲染的格式化报告。
    """
    raw = str(rec.get("final_output") or "").strip()
    # 飞书卡片的 Markdown 图片只接受上传后得到的 image_key，本地路径会令整张卡
    # 发送失败（code 230099 / ErrCode 200570）。本地图片由
    # _send_pending_local_images 单独上传并作为图片消息发送。
    raw, _local_images = _split_local_images(raw)
    parts = _split_card_markdown(raw)
    workspace = _dsh_workspace_title()
    session_title = str(rec.get("title") or "").strip()
    subtitle = f"{workspace} › {session_title}" if session_title else workspace
    cards: list[dict] = []
    for idx, part in enumerate(parts):
        heading = "💬 DSH 回复" if len(parts) == 1 else f"💬 DSH 回复（{idx + 1}/{len(parts)}）"
        cards.append({
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {
                "title": {"tag": "plain_text", "content": heading},
                "subtitle": {"tag": "plain_text", "content": subtitle},
                "template": "blue",
            },
            "body": {"elements": [{"tag": "markdown", "content": part}]},
        })
    return cards


_IMAGE_MD_RE = re.compile(r"!\[([^\]]*)\]\(\s*(?:<([^>]+)>|([^)\s]+))\s*\)")


def _split_local_images(text: str) -> tuple[str, list[dict]]:
    """摘出 Markdown 图片语法里的本地图片路径。

    Feishu 卡片正文不接受本地路径作为图片 key；返回替换后的文本和
    [{path, alt}] 列表，由发送方上传图片后再单独发图片消息。
    """
    images: list[dict] = []
    seen: set[str] = set()

    def repl(match: re.Match) -> str:
        alt = (match.group(1) or "").strip()
        raw = (match.group(2) or match.group(3) or "").strip()
        low = raw.lower()
        if low.startswith(("http://", "https://", "data:", "img_", "img-")):
            return match.group(0)
        path_text = raw
        if low.startswith("file://"):
            from urllib.request import url2pathname
            path_text = url2pathname(urllib.parse.unquote(raw[7:]))
            if path_text.startswith("/") and len(path_text) > 2 and path_text[2] == ":":
                path_text = path_text[1:]
        label = alt or Path(path_text).name or "图片"
        try:
            p = Path(path_text).expanduser().resolve()
            if p.is_file() and str(p) not in seen:
                images.append({"path": str(p), "alt": label})
                seen.add(str(p))
        except Exception:  # noqa: BLE001
            pass
        return f"（图片：{label}）"

    return _IMAGE_MD_RE.sub(repl, str(text or "")), images


def _upload_feishu_image(base: str, token: str, path: str, timeout: int = 90) -> dict:
    """上传本地图片到飞书 IM，返回 {ok, image_key} 或 {ok: False, detail}。"""
    try:
        import requests
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"requests unavailable: {exc}"}
    try:
        name = Path(path).name
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        with open(path, "rb") as fh:
            resp = requests.post(
                base.rstrip("/") + "/open-apis/im/v1/images",
                headers={"Authorization": "Bearer " + token},
                data={"image_type": "message"},
                files={"image": (name, fh, mime)},
                timeout=timeout)
        obj = resp.json()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not isinstance(obj, dict):
        return {"ok": False, "detail": "invalid Feishu response"}
    key = str((obj.get("data") or {}).get("image_key") or "")
    if obj.get("code") == 0 and key:
        return {"ok": True, "image_key": key}
    return {"ok": False, "detail": f"code={obj.get('code')} msg={str(obj.get('msg') or '')[:200]}"}


def _send_pending_local_images(base: str, token: str, chat_id: str, raw: str,
                               already: list | None = None) -> tuple[list, str, str]:
    """把 raw 中尚未发送的本地图片上传并作为 image 消息发出。

    返回 (image_messages, error_code, detail)。已成功的图片以 path 去重，
    重试不会重复发送；失败条目可在下一次重试里继续尝试。
    """
    _, images = _split_local_images(str(raw or ""))
    sent = list(already or [])
    ok_paths = {str(x.get("path") or "") for x in sent
                if isinstance(x, dict) and x.get("ok")}
    for img in images:
        if img["path"] in ok_paths:
            continue
        up = _upload_feishu_image(base, token, img["path"])
        if not up.get("ok"):
            return sent, "image_upload_failed", f"{Path(img['path']).name}: {str(up.get('detail') or '')[:200]}"
        payload = {
            "receive_id": chat_id,
            "msg_type": "image",
            "content": json.dumps({"image_key": up["image_key"]}),
            "uuid": "img-" + uuid.uuid4().hex[:32],
        }
        resp = _feishu_http(
            "POST", base.rstrip("/") + "/open-apis/im/v1/messages?receive_id_type=chat_id",
            token=token, body=payload)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        mid = str(data.get("message_id") or "")
        if resp.get("code") != 0 or not mid:
            return sent, "image_send_failed", f"{Path(img['path']).name}: code={resp.get('code')} msg={str(resp.get('msg') or '')[:160]}"
        sent.append({"path": img["path"], "alt": img.get("alt") or "",
                     "image_key": up["image_key"], "message_id": mid, "ok": True})
        ok_paths.add(img["path"])
    return sent, "", ""


def _build_superseded_progress_card(rec: dict) -> dict:
    """运行中被插话后，旧进度卡原地改成这个指路提示；最终回复另发到下方。"""
    workspace = _dsh_workspace_title()
    session_title = str(rec.get("title") or "").strip()
    subtitle = f"{workspace} › {session_title}" if session_title else workspace
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": {
            "title": {"tag": "plain_text", "content": "已处理完成，见下方"},
            "subtitle": {"tag": "plain_text", "content": subtitle},
            "template": "grey",
        },
        "body": {"elements": [{"tag": "markdown", "content": "👇"}]},
    }


def deliver_dsh_reply(job_uuid: str) -> dict:
    """本地 DSH 任务 done 后，用 WorkOS 飞书机器人私聊发独立的「DSH 回复」卡片。

    不再走 reply 接口、不引用原报错消息；收件人是 WORKOS_CHAT_ID 对应的私聊。
    同一轮（turn_started_ts）同一 final_output 只发一次；追问产生的新轮次重新发。
    失败记入 dsh_reply_delivery，watch 每轮最多重试 REPLY_MAX_ATTEMPTS 次。
    """
    job = (job_uuid or "").strip()
    if not job:
        return _err("bad_request", "缺少 job_uuid")
    with _LOCK:
        st = _load_state()
        rec = (st.get("jobs") or {}).get(job)
        if not isinstance(rec, dict):
            return _err("not_found", f"WorkOS 中继里没有这个 job_uuid：{job}")
        if rec.get("phase") != "done":
            return _err("not_done", "本地 DSH 任务还未完成，不能发送 DSH 回复卡片", job_uuid=job)
        raw = str(rec.get("final_output") or "").strip()
        try:
            turn_started = float(rec.get("turn_started_ts") or 0)
        except (TypeError, ValueError):
            turn_started = 0.0
        message_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        prev = rec.get("dsh_reply_delivery") if isinstance(rec.get("dsh_reply_delivery"), dict) else {}
        try:
            prev_turn = float(prev.get("turn_started_ts") or 0)
        except (TypeError, ValueError):
            prev_turn = 0.0
        if abs(prev_turn - turn_started) >= 1e-6:
            prev = {}  # 追问的新轮次：重新发一张
        prev_hash = str(prev.get("message_hash") or "")
        if prev.get("ok") and prev_hash == message_hash:
            return {"ok": True, "delivered": True, "duplicate": True, "job_uuid": job,
                    "message_id": str(prev.get("message_id") or ""),
                    "message_ids": list(prev.get("message_ids") or []),
                    "turn_started_ts": turn_started}

        target = _setting("WORKOS_CHAT_ID")
        if not target:
            cur = dlq._load_status().get(rec.get("key") or f"job_uuid:{job}") or {}
            target = str(cur.get("workos_chat_id") or "")
        app_id = _setting("WORKOS_BOT_FEISHU_APP_ID")
        secret = _setting("WORKOS_BOT_FEISHU_APP_SECRET")
        base = (_setting("WORKOS_BOT_FEISHU_API_BASE") or "https://open.feishu.cn").rstrip("/")
        attempts = int(prev.get("attempts") or 0) + 1
        if not prev.get("ok") and attempts > REPLY_MAX_ATTEMPTS:
            return {"ok": False, "job_uuid": job, "error": "reply_attempts_exhausted",
                    "detail": str(prev.get("detail") or "")[:300], "attempts": attempts - 1}
        sent_ids = list(prev.get("message_ids") or []) if prev_hash == message_hash else []
        image_messages = list(prev.get("image_messages") or []) if prev_hash == message_hash else []
        cards = _build_dsh_reply_cards(rec) if target else []
        progress = rec.get("progress_card") if isinstance(rec.get("progress_card"), dict) else {}
        try:
            progress_turn = float(progress.get("dsh_turn_started_at") or 0)
        except (TypeError, ValueError):
            progress_turn = 0.0
        progress_mid = str(progress.get("message_id") or "")
        # 进度卡以 DSH 真实 turn/start 为身份；运行中 steer 会更新 rec.turn_started_ts
        # 但不换 DSH 轮次，所以这里不能再拿两者相等来判断。
        use_progress = bool(progress_mid) and not progress.get("finalized") and progress_turn > 0
        try:
            progress_anchor = float(progress.get("anchor_ts") or 0)
        except (TypeError, ValueError):
            progress_anchor = 0.0
        # 进度卡发出后又有运行中追问（steer）会更新 rec.turn_started_ts。
        # 此时不能把旧卡 PATCH 成最终回复（消息位置会留在追问上面）：
        # 最终回复另发一条到下方，旧卡改成「已处理完成，见下方」。
        interjected = bool(use_progress and progress_anchor > 0
                           and turn_started > progress_anchor + 0.05)
        replaced_progress = False
        superseded_progress = False
        result: dict
        if not target:
            error_code, detail = "missing_workos_chat_id", "缺 WORKOS_CHAT_ID"
        elif not app_id or not secret:
            error_code, detail = "not_configured", "缺少 WORKOS_BOT_FEISHU_APP_ID / WORKOS_BOT_FEISHU_APP_SECRET"
        else:
            token_resp = _feishu_http(
                "POST", base + "/open-apis/auth/v3/tenant_access_token/internal",
                body={"app_id": app_id, "app_secret": secret})
            token = str(token_resp.get("tenant_access_token") or "")
            if token_resp.get("code") != 0 or not token:
                error_code = "feishu_token_failed"
                detail = f"code={token_resp.get('code')} msg={str(token_resp.get('msg') or '')[:200]}"
            else:
                error_code, detail = "", ""
                # WorkOS Agent 可能没把「ok」这种短追加转给本地 DSH（本地
                # turn_started_ts 不会变）。用同一机器人读取飞书聊天时间线兜底：
                # 只要进度卡发出后出现过用户消息，最终回复就新发到下方。
                if use_progress and not interjected and progress_mid:
                    try:
                        after_ts = float(progress.get("created_ts")
                                         or progress.get("dsh_turn_started_at")
                                         or progress_anchor or turn_started)
                        interjected = _chat_has_user_message_after(base, token, target, after_ts)
                    except Exception:  # noqa: BLE001 - 只是位置增强；读取失败退回原行为
                        pass
                for idx in range(len(sent_ids), len(cards)):
                    # 本轮已有「⏳ DSH 正在处理…」进度卡：把同一张卡原地 PATCH 成最终
                    # 「💬 DSH 回复」，和本地 dsh-plugin-feishu-im 的效果完全一致。
                    if idx == 0 and not sent_ids and use_progress and not interjected:
                        patch_resp = _feishu_http(
                            "PATCH", base + "/open-apis/im/v1/messages/" + progress_mid,
                            token=token,
                            body={"content": json.dumps(cards[0], ensure_ascii=False)})
                        if patch_resp.get("code") == 0:
                            sent_ids.append(progress_mid)
                            replaced_progress = True
                            continue
                        # 进度卡改不动（比如被撤回）：删掉旧卡后按普通新卡片发送。
                        _feishu_http("DELETE", base + "/open-apis/im/v1/messages/" + progress_mid,
                                     token=token)
                    payload = {
                        "receive_id": target,
                        "msg_type": "interactive",
                        "content": json.dumps(cards[idx], ensure_ascii=False),
                        "uuid": _dsh_reply_uuid(job, turn_started, message_hash, idx),
                    }
                    resp = _feishu_http(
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
                    image_messages, img_error, img_detail = _send_pending_local_images(
                        base, token, target, raw, image_messages)
                    if img_error:
                        error_code, detail = img_error, img_detail
                if not error_code and interjected and use_progress:
                    old_resp = _feishu_http(
                        "PATCH", base + "/open-apis/im/v1/messages/" + progress_mid,
                        token=token,
                        body={"content": json.dumps(_build_superseded_progress_card(rec),
                                                   ensure_ascii=False)})
                    if old_resp.get("code") == 0:
                        superseded_progress = True
                    else:
                        error_code = "progress_supersede_failed"
                        detail = (f"code={old_resp.get('code')} "
                                  f"msg={str(old_resp.get('msg') or '')[:200]}")

        delivered = {
            "ok": not error_code, "at": _now_iso(),
            "turn_started_ts": turn_started, "message_hash": message_hash,
            "attempts": attempts, "parts": len(cards), "message_ids": sent_ids,
            "image_messages": image_messages,
            "replaced_progress": replaced_progress,
            "interjected": interjected, "superseded_progress": superseded_progress,
        }
        if not error_code:
            delivered.update(message_id=(sent_ids[0] if sent_ids else ""), target_chat_id=target)
            result = {"ok": True, "delivered": True, "job_uuid": job,
                      "message_id": delivered["message_id"], "message_ids": sent_ids,
                      "parts": len(cards), "attempts": attempts,
                      "replaced_progress": replaced_progress,
                      "interjected": interjected,
                      "superseded_progress": superseded_progress}
        else:
            delivered.update(error=error_code, detail=str(detail)[:300])
            result = {"ok": False, "job_uuid": job, "error": error_code,
                      "detail": str(detail)[:300], "attempts": attempts,
                      "sent_parts": len(sent_ids)}

        # 重新读状态再合并，避免覆盖 watch 同时写入的 phase 等字段。
        st2 = _load_state()
        rec2 = (st2.get("jobs") or {}).get(job)
        if isinstance(rec2, dict):
            prev2 = rec2.get("dsh_reply_delivery") if isinstance(rec2.get("dsh_reply_delivery"), dict) else {}
            try:
                prev2_turn = float(prev2.get("turn_started_ts") or 0)
            except (TypeError, ValueError):
                prev2_turn = 0.0
            already = (prev2.get("ok") and abs(prev2_turn - turn_started) < 1e-6
                       and str(prev2.get("message_hash") or "") == message_hash)
            if not (already and not delivered.get("ok")):
                rec2["dsh_reply_delivery"] = delivered
                if delivered.get("ok") and isinstance(rec2.get("progress_card"), dict):
                    # 这张进度卡已经 PATCH 成最终回复（或本次已发新最终卡），下一次
                    # 追问的新轮次必须新建进度卡，不能复用本轮最终卡片。
                    rec2["progress_card"]["finalized"] = True
                _save_state(st2)
        return result


def retry_dsh_replies() -> list[dict]:
    """watch 每轮补发失败的「DSH 回复」卡片；同一轮最多尝试 REPLY_MAX_ATTEMPTS 次。"""
    out: list[dict] = []
    jobs = (_load_state().get("jobs") or {})
    for job, rec in list(jobs.items()):
        if not isinstance(rec, dict) or rec.get("phase") != "done":
            continue
        d = rec.get("dsh_reply_delivery")
        if not isinstance(d, dict) or d.get("ok"):
            continue
        try:
            if int(d.get("attempts") or 0) >= REPLY_MAX_ATTEMPTS:
                continue
        except (TypeError, ValueError):
            pass
        res = deliver_dsh_reply(str(job))
        res["retried"] = True
        out.append(res)
    return out


def is_workos_job(job_uuid: str) -> bool:
    job = (job_uuid or "").strip()
    if not job:
        return False
    return job in (_load_state().get("jobs") or {})


def _new_client() -> tuple[DshClient, str]:
    """构造本地 DSH API 客户端；失败抛 RuntimeError（调用方转成结构化错误）。"""
    key = _setting("DSH_API_KEY")
    workspace = _setting("DSH_WORKSPACE_ID")
    if not key or not workspace:
        raise RuntimeError("本地缺 DSH_API_KEY / DSH_WORKSPACE_ID，无法提交 DSH")
    # [hard requirement] Every DSH conversation must live under RPA_WORKSPACE_PATH.
    # Resolve the configured folder and verify the workspace id points at the
    # same directory before any WorkOS submit / chat / followup.
    try:
        expected = workspace_cfg.validate_workspace_path(_setting(workspace_cfg.PATH_KEY))
        client = DshClient(api_key=key)
        workspace_cfg.verify_dsh_workspace(client, workspace, expected)
    except workspace_cfg.WorkspaceConfigError as exc:
        raise RuntimeError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"无法校验 RPA 工作区：{type(exc).__name__}: {exc}") from exc
    return client, workspace


def _elapsed(start_ts: object) -> int:
    try:
        return max(0, int(time.time() - float(start_ts or 0)))
    except Exception:  # noqa: BLE001
        return 0


def _report_summary(report_rec: dict | None) -> dict:
    if not report_rec:
        return {}
    report = report_rec.get("report") or {}
    out = {}
    for k in ("result", "process", "published", "advice", "app_name"):
        if k in report and report.get(k) not in (None, "", [], {}):
            out[k] = report.get(k)
    out["saved_at"] = report_rec.get("saved_at") or ""
    return out


def _view(rec: dict, note: str = "") -> dict:
    """给 WorkOS Agent 看的稳定 JSON。"""
    phase = str(rec.get("phase") or "submitted")
    out = {
        "ok": True,
        "job_uuid": rec.get("job_uuid") or "",
        "app_name": rec.get("app_name") or "",
        "title": rec.get("title") or "",
        "phase": phase,
        "session_id": rec.get("session_id") or "",
        "task_id": rec.get("task_id") or "",
        "submitted_at": rec.get("submitted_at") or "",
        "updated_at": rec.get("updated_at") or "",
        "elapsed_seconds": _elapsed(rec.get("turn_started_ts") or rec.get("submitted_ts")),
    }
    if note:
        out["note"] = note
    if phase == "running":
        out["message"] = "本地 DSH 正在处理；完成后会由 WorkOS 飞书机器人直接私聊发送「DSH 回复」卡片。请结束本轮，不要再轮询或重复调用工具。"
        if rec.get("latest_assistant"):
            out["latest_assistant"] = str(rec["latest_assistant"])[:1200]
    elif phase == "done":
        out["final_reply"] = rec.get("final_reply") or rec.get("final_output") or ""
        out["report_saved"] = bool(rec.get("report_saved"))
        out["report_summary"] = (_report_summary(load_relay_report(rec.get("job_uuid") or ""))
                                 if rec.get("report_saved") else {})
        out["message"] = "本地 DSH 已结束；结果由本地通过 WorkOS 飞书机器人私聊发送，你无需再次发送最终报告。"
    elif phase == "failed":
        out["error"] = rec.get("error") or "本地 DSH 任务失败"
        out["message"] = "本地 DSH 任务失败；请告知用户查看失败原因，不要编造修复结果，也不要去轮询。"
    elif phase == "starting":
        out["message"] = "会话已创建，正在提交本地 DSH 任务，请稍后重试查询。"
    return out


def _mark_failed_locked(st: dict, rec: dict, error: str) -> dict:
    rec.update(phase="failed", error=error, updated_at=_now_iso(), completed_at=_now_iso(),
               completed_ts=time.time())
    _save_state(st)
    job = rec.get("job_uuid") or ""
    key = rec.get("key") or f"job_uuid:{job}"
    try:
        dlq.set_status(key, "failed", reason="workos_dsh_failed", message=error[:300],
                       backend="workos", dispatch_via="workos", job_uuid=job,
                       session_id=rec.get("session_id") or "", task_id=rec.get("task_id") or "",
                       workos_phase="failed", followup_active=False)
    except Exception:  # noqa: BLE001
        pass
    return _view(rec)


def submit_job(job_uuid: str) -> dict:
    """WorkOS Agent 把新错误交给本地 DSH：只有被 watch 派给 WorkOS 的当前 job 才能提交。"""
    job = (job_uuid or "").strip()
    if not job:
        return _err("bad_request", "缺少 job_uuid")
    with _LOCK:
        st = _load_state()
        rec = st["jobs"].get(job)
        if rec and rec.get("session_id"):
            return _view(rec, note="该 job 已提交过，返回已有会话（幂等，不新建话题）；无需轮询，完成后本地会用 WorkOS 机器人私聊发送 DSH 回复卡片。")
        ev = dlq.find_any(job)
        if not ev:
            return _err("not_found", f"本地队列里没有这个 job_uuid：{job}")
        key = ev.get("key") or f"job_uuid:{job}"
        statuses = dlq._load_status()
        cur = statuses.get(key) or {}
        if (cur.get("status") != "dispatched"
                or cur.get("dispatch_via") != "workos"
                or cur.get("backend") != "workos"):
            return _err("not_dispatched",
                        "该错误当前不是已派发给 WorkOS 的待提交状态；未轮到或不属于 WorkOS 后端")
        others = [k for k, v in statuses.items() if k != key and v.get("status") == "dispatched"]
        if others:
            active_job = ""
            other = statuses.get(others[0]) or {}
            active_job = str(other.get("job_uuid") or others[0].split(":", 1)[-1])
            return _err("busy", "已有另一个修复任务占用本地 DSH，请等待它完成",
                        active_job_uuid=active_job)

        app_name = (ev.get("robot_name") or "未知应用").strip()
        title = _title_for_new_error(app_name)
        app_id = dlq.resolve_app_id(ev) or ""
        evd = dlq.STATE / "evidence" / f"{job}.json"
        evidence = str(evd) if evd.exists() else ""
        try:
            # 优先用派发时写进状态的那一段；它与 WorkOS 消息里展示给用户的
            # 「发给本地 DSH 的消息」逐字一致，便于按 WorkOS 记录定位 DSH 消息。
            prompt = str(cur.get("workos_dsh_prompt") or "")
            if not prompt.strip():
                prompt = _build_dsh_prompt(ev, app_id, evidence)
        except Exception as e:  # noqa: BLE001
            return _err("prompt_failed", f"构造本地 DSH 提示词失败：{type(e).__name__}: {e}")
        try:
            client, workspace = _new_client()
        except Exception as e:  # noqa: BLE001
            return _err("dsh_unavailable", f"{type(e).__name__}: {e}")

        # [auto-unlock] WorkOS→bridge may arrive long after watch sent the dispatch
        # message, so ensure the screen is awake/unlocked here, right before the
        # actual local DSH repair session starts.
        try:
            screen = screen_ready.ensure_screen_ready()
        except Exception as e:  # noqa: BLE001
            return _err("screen_not_ready", f"锁屏检查失败：{type(e).__name__}: {e}", job_uuid=job)
        if not screen.get("ok"):
            return _err("screen_not_ready",
                        "电脑锁屏且自动解锁失败：" + str(screen.get("error") or "未知错误"),
                        job_uuid=job)
        if screen.get("changed"):
            print(f"  [屏幕] {screen.get('summary') or '已自动解锁'}", flush=True)

        # 新建会话：create_conversation 里会 rename_session(title) 并 attach 到工作区。
        try:
            sid = str(client.create_conversation(workspace, title=title) or "")
            if not sid:
                raise RuntimeError("create_conversation 返回空 sessionId")
        except Exception as e:  # noqa: BLE001
            return _err("dsh_session_failed", f"新建本地 DSH 会话失败：{type(e).__name__}: {e}")

        now_iso = _now_iso()
        now_ts = time.time()
        rec = {
            "job_uuid": job, "key": key, "app_name": app_name, "title": title,
            "session_id": sid, "task_id": "", "phase": "starting",
            "created_at": now_iso, "submitted_at": now_iso, "updated_at": now_iso,
            "created_ts": now_ts, "submitted_ts": now_ts, "turn_started_ts": now_ts,
            "completed_at": "", "completed_ts": 0, "turns": [],
        }
        st["jobs"][job] = rec
        _save_state(st)
        try:
            task = client.submit(workspace, prompt, session_id=sid) or {}
            task_id = str(task.get("taskId") or "")
            if not task_id:
                raise RuntimeError(f"本地 DSH 未返回 taskId：{task}")
        except Exception as e:  # noqa: BLE001
            return _mark_failed_locked(st, rec, f"提交本地 DSH 任务失败：{type(e).__name__}: {e}")

        rec.update(task_id=task_id, phase="running", updated_at=_now_iso(),
                   completed_at="", final_output="", final_reply="", error="")
        rec["turns"].append({"task_id": task_id, "kind": "initial",
                             "started_at": now_iso, "started_ts": now_ts})
        _save_state(st)
        try:
            error_ledger.record_session(job, sid, title)
        except Exception:  # noqa: BLE001
            pass
        dlq.set_status(key, "dispatched", backend="workos", dispatch_via="workos",
                       job_uuid=job, session_id=sid, task_id=task_id, title=title,
                       workos_phase="running", followup_active=False,
                       submitted_at=now_iso, followup_task=False)
        _ensure_progress_worker()
        return _view(rec, note="已提交本地 DSH。无需轮询，完成后本地会用 WorkOS 机器人私聊发送 DSH 回复卡片。")


def _title_for_new_error(app_name: str) -> str:
    import dispatch  # 延迟导入，避免和 dispatch 的模块加载互相依赖
    return dispatch.new_session_title(app_name)


def _build_dsh_prompt(ev: dict, app_id: str, evidence: str) -> str:
    import dispatch
    return dispatch.build_prompt(ev, app_id, evidence, workos=True)


def _ensure_progress_worker() -> None:
    """确保当前进程里有 DSH 实时进度线程（watch/bridge 谁先触发都可以）。"""
    try:
        import dsh_progress
        dsh_progress.ensure_worker()
    except Exception:  # noqa: BLE001 - 进度只是增强，不能影响提交
        pass


def _poll_once(job_uuid: str) -> dict:
    job = (job_uuid or "").strip()
    if not job:
        return _err("bad_request", "缺少 job_uuid")
    with _LOCK:
        st = _load_state()
        rec = st["jobs"].get(job)
        if not rec:
            return _err("not_found", f"WorkOS 中继里没有这个 job_uuid：{job}")
        if rec.get("phase") in TERMINAL:
            # 任务终态与 notify.py --relay 落盘之间可能有毫秒级竞态：已经判 done 但
            # 当时没读到本轮报告，下次查询再补读一次，避免返回原始 JSON 而不是格式化正文。
            if rec.get("phase") == "done" and not rec.get("report_saved"):
                rep = load_relay_report(job)
                try:
                    fresh = bool(rep) and float((rep or {}).get("saved_ts") or 0) >= float(rec.get("turn_started_ts") or 0)
                except (TypeError, ValueError):
                    fresh = False
                if fresh:
                    rec.update(final_reply=str(rep.get("message") or ""), report_saved=True,
                               updated_at=_now_iso())
                    _save_state(st)
            return _view(rec)
        task_id = str(rec.get("task_id") or "")
        if not task_id:
            return _view(rec)
        try:
            client, _workspace = _new_client()
        except Exception as e:  # noqa: BLE001
            return _err("dsh_unavailable", f"{type(e).__name__}: {e}", phase=rec.get("phase") or "")
        try:
            task = client.task(task_id) or {}
        except DshError as e:
            if e.status == 404:
                return _mark_failed_locked(st, rec, "本地 DSH 找不到该 taskId（DSH 可能重启过）")
            return _err("dsh_error", f"DSH HTTP {e.status}: {e.body[:200]}",
                        phase=rec.get("phase") or "", job_uuid=job)
        except Exception as e:  # noqa: BLE001
            return _err("dsh_unreachable", f"{type(e).__name__}: {e}",
                        phase=rec.get("phase") or "", job_uuid=job)

        now_iso = _now_iso()
        if str(task.get("status") or "") == "done":
            output = str(task.get("output") or "").strip()
            rep = load_relay_report(job)
            saved_ts = float(rep.get("saved_ts") or 0) if isinstance(rep, dict) else 0.0
            # 必须是当前这一轮开始之后保存的报告。不能加容差：追问可能在上一份报告
            # 保存后不到一秒就提交，把旧报告当本轮结果会返回过时文本。
            fresh = bool(rep) and saved_ts >= float(rec.get("turn_started_ts") or 0)
            if not output and not fresh:
                # 极少数情况下 followup 消息已落库但模型还没开始这一轮；避免误判 done 提前释放队列。
                try:
                    messages = task.get("messages") or []
                except Exception:  # noqa: BLE001
                    messages = []
                if len(messages) == 0 and _elapsed(rec.get("turn_started_ts")) < 3:
                    return _view(rec)
            final_reply = str(rep.get("message") or "") if fresh else output
            rec.update(phase="done", final_output=output, final_reply=final_reply,
                       report_saved=bool(fresh), completed_at=now_iso, updated_at=now_iso,
                       completed_ts=time.time(), error="", latest_assistant="")
            _save_state(st)
            report = (rep or {}).get("report") or {} if fresh else {}
            result = str(report.get("result") or "")
            if not result:
                result = output.splitlines()[0][:160] if output else ""
            key = rec.get("key") or f"job_uuid:{job}"
            try:
                dlq.set_status(key, "done", result=result, backend="workos",
                               dispatch_via="workos", job_uuid=job,
                               session_id=rec.get("session_id") or "", task_id=task_id,
                               title=rec.get("title") or "", workos_phase="done",
                               followup_active=False)
            except Exception:  # noqa: BLE001
                pass
            # 任务 done 后立即用同一 WorkOS 飞书机器人私聊发独立「💬 DSH 回复」卡片。
            # 失败记入 dsh_reply_delivery，由 watch.retry_dsh_replies 补发。
            try:
                deliver_dsh_reply(job)
            except Exception:  # noqa: BLE001
                pass
            return _view(rec)

        # running：记录一下可见的最新 assistant 文本，供 WorkOS 给用户做阶段同步。
        latest = ""
        for m in reversed(task.get("messages") or []):
            if isinstance(m, dict) and m.get("role") == "assistant" and str(m.get("text") or "").strip():
                latest = str(m.get("text") or "").strip()
                break
        rec.update(phase="running", updated_at=now_iso, latest_assistant=latest[:1200])
        _save_state(st)
        return _view(rec)


def status_job(job_uuid: str, wait_seconds: float = 0) -> dict:
    """查询一次进度；wait_seconds>0 时在本地做短长轮询，减少 WorkOS 工具调用次数。"""
    job = (job_uuid or "").strip()
    if not job:
        return _err("bad_request", "缺少 job_uuid")
    try:
        wait = float(wait_seconds or 0)
    except (TypeError, ValueError):
        wait = 0.0
    wait = max(0.0, min(wait, MAX_WAIT_SECONDS))
    deadline = time.monotonic() + wait
    while True:
        res = _poll_once(job)
        if not res.get("ok") or res.get("phase") in TERMINAL or time.monotonic() >= deadline:
            return res
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def followup_job(job_uuid: str, message: str, attachments: list | None = None) -> dict:
    """把用户在 WorkOS 会话里的追问/修改要求（可带图片/文件）发回同一个本地 DSH 会话。

    - 当前 job 正在跑：用 DSH 的 mode=steer 发到同一步骤边界的 inbox.next-step，可在下一个
      step 边界插入（不是终止当前工具，也不是等当前轮结束的 next-turn 队列）。
    - 当前 job 已完成且没有别的任务占用：重新占用 busy，再发回同一会话，完成后再次置 done。
    - 别的 job 正在占用本地 DSH：返回 busy，不并发操作 Studio。
    """
    job = (job_uuid or "").strip()
    msg = (message or "").strip() if isinstance(message, str) else ""
    raw_attachments = attachments
    if not job:
        return _err("bad_request", "缺少 job_uuid")
    if not msg and not raw_attachments:
        return _err("bad_request", "缺少 message 或 attachments（用户追问/修改要求）")
    if len(msg) > 8000:
        return _err("bad_request", "message 过长（最多 8000 字）")
    with _LOCK:
        st = _load_state()
        rec = st["jobs"].get(job)
        if not rec or not rec.get("session_id"):
            return _err("not_submitted", "该 job 尚未提交本地 DSH，无法追问")
        if rec.get("phase") == "starting":
            return _err("busy", "本地 DSH 任务正在提交中，请稍后重试")
        if rec.get("phase") == "failed":
            return _err("failed", "该本地 DSH 任务已失败，无法在其上继续追问")
        key = rec.get("key") or f"job_uuid:{job}"
        statuses = dlq._load_status()
        active = [k for k, v in statuses.items() if v.get("status") == "dispatched"]
        others = [k for k in active if k != key]
        if others:
            other = statuses.get(others[0]) or {}
            active_job = str(other.get("job_uuid") or others[0].split(":", 1)[-1])
            return _err("busy", "已有另一个修复任务占用本地 DSH，请等它完成后再继续修改",
                        active_job_uuid=active_job)
        # 确认 job 存在、可追问且没有别的任务占用后，才下载/落盘附件。
        try:
            local_attachments = materialize_attachments(raw_attachments)
        except AttachmentError as e:
            return _err("bad_attachment", str(e))
        reacquired = False
        prev_result = ""
        if key not in active:
            if rec.get("phase") != "done":
                return _err("not_ready", "本地 DSH 任务还没完成，请稍候")
            prev_result = str((statuses.get(key) or {}).get("result") or "")
            now_iso = _now_iso()
            dlq.set_status(key, "dispatched", backend="workos", dispatch_via="workos",
                           job_uuid=job, session_id=rec.get("session_id") or "",
                           title=rec.get("title") or "", dispatched_at=now_iso,
                           workos_phase="running", followup_active=True)
            reacquired = True

        prompt = (
            "用户通过 WorkOS 对本次修复会话追加消息，请在当前会话继续处理，不要另建会话。"
            "如需发通知，按 SKILL 把结果 JSON 直接通过 stdin 交给 "
            "`python .agents/skills/yingdao-selfheal/scripts/notify.py --stdin --relay`。\n\n"
            "用户消息：\n" + msg
        )
        delivery_mode = "steer" if (rec.get("phase") == "running" and not reacquired) else "followup"
        try:
            client, workspace = _new_client()
            prompt_to_send, images = build_dsh_payload(client, workspace, prompt, local_attachments)
            # 必须在提交前取时间：DSH 可能在 HTTP 响应回来前就已经跑完并写了 relay 报告。
            submit_started_ts = time.time()
            task = client.submit(workspace, prompt_to_send, session_id=rec["session_id"],
                                 mode=delivery_mode, images=images) or {}
            task_id = str(task.get("taskId") or "")
            if not task_id:
                raise RuntimeError(f"本地 DSH 未返回 taskId：{task}")
        except Exception as e:  # noqa: BLE001
            cleanup_attachments(local_attachments)
            if reacquired:
                dlq.set_status(key, "done", result=prev_result, backend="workos",
                               dispatch_via="workos", job_uuid=job,
                               session_id=rec.get("session_id") or "",
                               title=rec.get("title") or "", workos_phase="done",
                               followup_active=False)
            return _err("dsh_followup_failed", f"提交本地 DSH 追问失败：{type(e).__name__}: {e}")
        cleanup_attachments(local_attachments)

        now_iso = _now_iso()
        now_ts = submit_started_ts
        rec.update(task_id=task_id, phase="running", updated_at=now_iso,
                   turn_started_ts=now_ts, completed_at="", completed_ts=0,
                   final_output="",
                   final_reply="", report_saved=False, error="", latest_assistant="")
        rec.setdefault("turns", []).append({"task_id": task_id,
                                             "kind": "steer" if delivery_mode == "steer" else "followup",
                                             "delivery_mode": delivery_mode,
                                             "started_at": now_iso, "started_ts": now_ts})
        if delivery_mode != "steer":
            # 真正的新轮次：上一轮进度卡已 PATCH 成最终回复，清掉引用，等进度线程新建。
            rec.pop("progress_card", None)
        _save_state(st)
        dlq.set_status(key, "dispatched", backend="workos", dispatch_via="workos",
                       job_uuid=job, session_id=rec.get("session_id") or "",
                       task_id=task_id, title=rec.get("title") or "",
                       workos_phase="running", followup_active=True, followup_task=True)
        note = ("已把补充插到同一个本地 DSH 会话的下一步骤边界（steer），无需轮询，完成后本地会用 WorkOS 机器人私聊发送 DSH 回复卡片。"
                if delivery_mode == "steer" else
                "已把追问发回同一个本地 DSH 会话；无需轮询，完成后本地会用 WorkOS 机器人私聊发送 DSH 回复卡片。")
        _ensure_progress_worker()
        out = _view(rec, note=note)
        out["attachments"] = summarize(local_attachments)
        return out


def reap_stale_submissions(timeout_seconds: float = 300.0) -> list[str]:
    """watch 轮询时调用：回收两类卡死的 WorkOS 占用。

    1. 派给 WorkOS 后超过时限从未 submit；
    2. submit_job 已保存 phase=starting 但还没有 task_id（进程崩溃/中断），超过时限后标失败释放 busy。
    """
    released: list[str] = []
    now = time.time()
    with _LOCK:
        st = _load_state()
        statuses = dlq._load_status()
        for key, cur in list(statuses.items()):
            if cur.get("status") != "dispatched" or cur.get("dispatch_via") != "workos":
                continue
            job = str(cur.get("job_uuid") or key.split(":", 1)[-1])
            if job in st.get("jobs", {}):
                continue
            raw = cur.get("dispatched_at") or ""
            try:
                age = now - datetime.fromisoformat(str(raw)).timestamp()
            except Exception:  # noqa: BLE001
                continue
            if age < timeout_seconds:
                continue
            dlq.set_status(key, "failed", reason="workos_not_submitted",
                           message=f"派给 WorkOS 后 {int(timeout_seconds)} 秒内未收到本地 bridge 提交",
                           workos_phase="failed")
            released.append(job)
        # 已保存 starting（有 session_id）但还没写入 task_id：bridge 若在提交前后崩溃，
        # submit_job 会因已有 session_id 幂等返回、_poll_once 因无 task_id 跳过、reaper 又不管 → 永久 busy。
        for job, rec in list((st.get("jobs") or {}).items()):
            if not isinstance(rec, dict) or rec.get("phase") != "starting" or rec.get("task_id"):
                continue
            try:
                started = float(rec.get("submitted_ts") or rec.get("created_ts") or 0)
            except (TypeError, ValueError):
                started = 0.0
            if started and now - started < timeout_seconds:
                continue
            _mark_failed_locked(
                st, rec,
                f"本地 DSH 提交中断：starting 状态超过 {int(timeout_seconds)} 秒仍无 task_id；"
                "无法确认任务是否已提交，请人工确认该会话/任务后重试")
            released.append(job)
    return released


def active_job_uuids() -> list[str]:
    """当前已提交给 WorkOS、本地 DSH 任务还没到终态的 job（通常最多一个）。"""
    statuses = dlq._load_status()
    jobs = _load_state().get("jobs") or {}
    out: list[str] = []
    for key, cur in statuses.items():
        if cur.get("status") != "dispatched":
            continue
        if cur.get("dispatch_via") != "workos" or cur.get("backend") != "workos":
            continue
        job = str(cur.get("job_uuid") or key.split(":", 1)[-1])
        rec = jobs.get(job)
        if isinstance(rec, dict) and rec.get("phase") not in TERMINAL and rec.get("task_id"):
            out.append(job)
    return out


def reconcile_active() -> list[dict]:
    """watch.py 每轮顺手查一次本地 DSH 状态。

    不依赖 WorkOS Agent 是否还在轮询：即使 WorkOS 的工具循环中断/超时，
    本地任务一结束也能被 bridge 逻辑落为 done，释放 busy 让队列继续。
    """
    return [status_job(job, 0) for job in active_job_uuids()]


def done_grace_remaining() -> float:
    """WorkOS 修复刚结束后的短暂追问优先窗口（默认 20 秒，可配 0 关闭）。"""
    try:
        grace = float(_setting("WORKOS_DONE_GRACE_SECONDS", "20") or 0)
    except ValueError:
        grace = 20.0
    if grace <= 0:
        return 0.0
    last = 0.0
    for rec in (_load_state().get("jobs") or {}).values():
        if not isinstance(rec, dict):
            continue
        try:
            last = max(last, float(rec.get("completed_ts") or 0))
        except (TypeError, ValueError):
            continue
    return max(0.0, last + grace - time.time())


def api_submit(body: dict) -> dict:
    return submit_job(str((body or {}).get("job_uuid") or ""))


def api_status(body: dict) -> dict:
    body = body or {}
    return status_job(str(body.get("job_uuid") or ""), body.get("wait_seconds") or 0)


def api_followup(body: dict) -> dict:
    body = body or {}
    return followup_job(str(body.get("job_uuid") or ""), body.get("message") or "",
                        body.get("attachments"))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="查看 WorkOS 中继状态（调试用，不发起外部请求）")
    ap.add_argument("--job", help="jobUuid；不给则列出所有")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    state = _load_state()
    jobs = state.get("jobs") or {}
    if a.job:
        rec = jobs.get(a.job)
        print(json.dumps(_view(rec) if rec else _err("not_found", "没有该 job"), ensure_ascii=False, indent=2))
    else:
        out = [{k: (rec.get(k) or "") for k in ("job_uuid", "app_name", "title", "phase", "session_id", "task_id")}
               for rec in jobs.values()]
        print(json.dumps(out, ensure_ascii=False, indent=2))

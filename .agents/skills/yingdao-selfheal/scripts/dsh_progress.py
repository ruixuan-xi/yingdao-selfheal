"""WorkOS 模式下的本地 DSH 实时进度卡片（WorkOS 飞书机器人）。

local_feishu 模式由 dsh-plugin-feishu-im 给飞书入站轮次画「⏳ DSH 正在处理…」
进度卡，最后把同一张卡 PATCH 成「💬 DSH 回复」。WorkOS 模式是 API 触发的
DSH 会话，插件不会为它建进度卡；这里读取 DSH 持久化的 session 事件日志，
用同一个 WorkOS 机器人把同样样式的进度卡发到 WORKOS_CHAT_ID 私聊并原地更新。

只在 watch.py 进程里起一个后台守护线程（ensure_worker），每 1 秒检查当前
正在运行的 WorkOS 中继任务。进度卡 message_id 记在 workos_jobs.json 的
progress_card；任务完成时 workos_relay.deliver_dsh_reply 会直接把这张卡
PATCH 成最终「💬 DSH 回复」，和本地飞书插件效果一致。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

try:
    import zstandard as zstd
except Exception:  # pragma: no cover - requirements.txt 已声明
    zstd = None

_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE = {"key": "", "token": "", "expires": 0.0}
_PATH_CACHE: dict[str, Path] = {}
_WORKER_LOCK = threading.Lock()
_WORKER: dict = {"thread": None}
PROGRESS_SEND_DELAY_SECONDS = 1.2
PROGRESS_THROTTLE_SECONDS = 2.5


def _dsh_sessions_root() -> Path:
    return ((Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")))
            / "sessions")


def find_session_file(session_id: str) -> Path | None:
    """按 DSH 的 <sessions>/<encoded-workspace>/<session-id>/session.v4.jsonl.zstd 找日志。"""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    cached = _PATH_CACHE.get(sid)
    if cached is not None and cached.exists():
        return cached
    root = _dsh_sessions_root()
    if not root.is_dir():
        return None
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            p = child / sid / "session.v4.jsonl.zstd"
            if p.is_file():
                _PATH_CACHE[sid] = p
                return p
    except OSError:
        return None
    return None


def read_session_events(path: Path) -> list[dict] | None:
    """读取 zstd 压缩的 DSH 事件日志；正在写入/暂不可读时返回 None 让下轮重试。"""
    if zstd is None:
        return None
    try:
        with path.open("rb") as fh:
            with zstd.ZstdDecompressor().stream_reader(fh, read_across_frames=True) as reader:
                raw = reader.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - 文件可能正写到一半
        return None
    events: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _assistant_text(message: object) -> str:
    """复刻插件 lib/notify.js: 只取 assistant.message.content 里 type=text 的块。"""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    out: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            out.append(block["text"])
    return "\n".join(out).strip()


def parse_turn_progress(events: list[dict], turn_started_ts: float) -> dict:
    """读取最后一个 DSH turn 的进度。

    不能用 rec.turn_started_ts 去筛 turn/start：运行中追加（steer）会把那个锚点
    更新到“插话时刻”，而 DSH 的事件仍是同一个 turn/start。这里直接取日志里最后
    一个 turn/start，并用它是否已有 turn/end 判断进行中还是已结束。
    """
    evs = events or []
    start_idx = None
    for i, ev in enumerate(evs):
        if ev.get("type") == "turn/start":
            start_idx = i
    out = {"started": start_idx is not None, "started_at": float(turn_started_ts or 0),
           "steps": 0, "last_note": "", "has_tool": False, "ended": False, "ended_at": 0.0}
    if start_idx is None:
        return out
    try:
        start_time = float(evs[start_idx].get("time") or 0) / 1000.0
    except (TypeError, ValueError):
        start_time = 0.0
    if start_time > 0:
        out["started_at"] = start_time
    end_idx = None
    for j in range(start_idx + 1, len(evs)):
        if evs[j].get("type") == "turn/end":
            end_idx = j
            break
    for ev in evs[start_idx:(end_idx + 1 if end_idx is not None else len(evs))]:
        typ = ev.get("type")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if typ == "step/start":
            try:
                out["steps"] = max(out["steps"], int(data.get("step") or 0))
            except (TypeError, ValueError):
                pass
        elif typ == "tool/call":
            out["has_tool"] = True
            name = str(data.get("name") or "tool")
            args = data.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:  # noqa: BLE001
                    args = None
            desc = ""
            if isinstance(args, dict):
                desc = str(args.get("description") or args.get("title") or "")[:80]
            out["last_note"] = f"⚙ {name}" + (f"：{desc}" if desc else "")
        elif typ == "assistant/message":
            text = _assistant_text(data.get("message"))
            if text:
                out["last_note"] = "💭 " + re.sub(r"\s+", " ", text)[:160]
        elif typ == "turn/end":
            out["ended"] = True
            try:
                out["ended_at"] = float(ev.get("time") or 0) / 1000.0
            except (TypeError, ValueError):
                out["ended_at"] = 0.0
    return out


def _elapsed_label(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return f"{secs} 秒"
    return f"{secs // 60} 分 {secs % 60} 秒"


def build_progress_card(label: str, steps: int, last_note: str, elapsed_seconds: float) -> dict:
    """和 dsh-plugin-feishu-im 的 progressCard 同一个结构/文案。"""
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": {
            "title": {"tag": "plain_text", "content": "⏳ DSH 正在处理…"},
            "subtitle": {"tag": "plain_text", "content": label or "DSH"},
            "template": "blue",
        },
        "body": {"elements": [{
            "tag": "markdown",
            "content": f"**第 {max(1, int(steps))} 步 · 已用 {_elapsed_label(elapsed_seconds)}**\n"
                       f"{last_note or '正在思考…'}",
        }]},
    }


def _tenant_token(w, base: str, app_id: str, secret: str, now: float) -> str:
    key = f"{base}|{app_id}|{secret[:6]}"
    with _TOKEN_LOCK:
        if _TOKEN_CACHE["key"] == key and _TOKEN_CACHE["token"] and _TOKEN_CACHE["expires"] > now:
            return _TOKEN_CACHE["token"]
    resp = w._feishu_http("POST", base + "/open-apis/auth/v3/tenant_access_token/internal",
                          body={"app_id": app_id, "app_secret": secret})
    token = str(resp.get("tenant_access_token") or "")
    if resp.get("code") != 0 or not token:
        return ""
    try:
        expire = float(resp.get("expire") or 7200)
    except (TypeError, ValueError):
        expire = 7200.0
    with _TOKEN_LOCK:
        _TOKEN_CACHE.update(key=key, token=token, expires=now + max(60.0, expire - 60.0))
    return token


def reset_token_cache() -> None:
    with _TOKEN_LOCK:
        _TOKEN_CACHE.update(key="", token="", expires=0.0)


def _label(rec: dict, workspace: str) -> str:
    title = str(rec.get("title") or "").strip()
    return f"{workspace} › {title}" if title else workspace


def step_once(w, now: float | None = None) -> list[dict]:
    """检查一次当前 running 的 WorkOS 中继任务：建进度卡/原地更新；日志已 turn/end 时触发收尾。"""
    now = time.time() if now is None else float(now)
    actions: list[dict] = []
    with w._LOCK:
        st = w._load_state()
        jobs = st.get("jobs") or {}
        for job, rec in list(jobs.items()):
            if not isinstance(rec, dict) or rec.get("phase") != "running":
                continue
            sid = str(rec.get("session_id") or "")
            if not sid:
                continue
            try:
                turn = float(rec.get("turn_started_ts") or 0)
            except (TypeError, ValueError):
                continue
            path = find_session_file(sid)
            events = read_session_events(path) if path else None
            progress = parse_turn_progress(events or [], turn)
            if progress.get("started") and progress.get("ended"):
                ended_at = float(progress.get("ended_at") or 0)
                # 只认本次提交/steer 锚点之后结束的轮次。若日志最后是上一轮结束、
                # 新任务的新 turn/start 还没落盘（ended_at < turn），继续等。
                if ended_at + 0.5 >= turn:
                    # DSH 已把当前轮 turn/end 写进日志：立刻查任务状态；done 时
                    # deliver_dsh_reply 会把当前进度卡原地 PATCH 成最终「💬 DSH 回复」。
                    res = w.status_job(job, 0)
                    actions.append({"job_uuid": job, "action": "finalize", "ok": bool(res.get("ok")),
                                    "phase": res.get("phase")})
                continue
            if not progress.get("started"):
                continue
            started_at = float(progress.get("started_at") or turn)
            elapsed = max(0.0, now - started_at)
            steps = int(progress.get("steps") or 0)
            last_note = str(progress.get("last_note") or "")
            pc = rec.get("progress_card") if isinstance(rec.get("progress_card"), dict) else {}
            try:
                pc_turn = float(pc.get("dsh_turn_started_at") or 0)
            except (TypeError, ValueError):
                pc_turn = 0.0
            # 进度卡身份用 DSH 日志里真实的 turn/start 时间，不用会被 steer 更新的
            # rec.turn_started_ts；已 PATCH 成最终回复的旧卡也不再复用。
            if not (pc.get("message_id") and not pc.get("finalized")
                    and abs(pc_turn - started_at) < 0.05):
                pc = {}

            target = w._setting("WORKOS_CHAT_ID")
            app_id = w._setting("WORKOS_BOT_FEISHU_APP_ID")
            secret = w._setting("WORKOS_BOT_FEISHU_APP_SECRET")
            base = (w._setting("WORKOS_BOT_FEISHU_API_BASE") or "https://open.feishu.cn").rstrip("/")
            if not target or not app_id or not secret:
                continue
            card = build_progress_card(_label(rec, w._dsh_workspace_title()), steps, last_note, elapsed)
            card_hash = hashlib.sha256(
                json.dumps(card, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()

            if not pc.get("message_id"):
                if not progress.get("has_tool") and elapsed < PROGRESS_SEND_DELAY_SECONDS:
                    continue
                token = _tenant_token(w, base, app_id, secret, now)
                if not token:
                    continue
                progress_uuid = "shdshp-" + hashlib.sha256(
                    f"{job}:{turn:.6f}:progress".encode("utf-8")).hexdigest()[:32]
                body = {"receive_id": target, "msg_type": "interactive",
                        "content": json.dumps(card, ensure_ascii=False), "uuid": progress_uuid}
                resp = w._feishu_http("POST", base + "/open-apis/im/v1/messages?receive_id_type=chat_id",
                                      token=token, body=body)
                data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                mid = str(data.get("message_id") or "")
                if resp.get("code") == 0 and mid:
                    pc = {"dsh_turn_started_at": started_at, "anchor_ts": turn,
                          "created_ts": now, "message_id": mid,
                          "last_sent_at": now, "last_hash": card_hash,
                          "steps": steps, "last_note": last_note, "finalized": False}
                    rec["progress_card"] = pc
                    w._save_state(st)
                    actions.append({"job_uuid": job, "action": "create", "message_id": mid})
                continue

            if now - float(pc.get("last_sent_at") or 0) < PROGRESS_THROTTLE_SECONDS:
                continue
            if str(pc.get("last_hash") or "") == card_hash:
                continue
            token = _tenant_token(w, base, app_id, secret, now)
            if not token:
                continue
            mid = str(pc.get("message_id") or "")
            resp = w._feishu_http("PATCH", base + "/open-apis/im/v1/messages/" + mid,
                                  token=token, body={"content": json.dumps(card, ensure_ascii=False)})
            if resp.get("code") == 0:
                pc.update(last_sent_at=now, last_hash=card_hash, steps=steps, last_note=last_note)
                rec["progress_card"] = pc
                w._save_state(st)
                actions.append({"job_uuid": job, "action": "update", "message_id": mid,
                                "steps": steps})
    return actions


def ensure_worker() -> None:
    """watch.py 调用：进程内幂等启动 1 秒轮询进度线程。"""
    with _WORKER_LOCK:
        thread = _WORKER.get("thread")
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(target=_worker_loop, name="workos-dsh-progress", daemon=True)
        _WORKER["thread"] = thread
        thread.start()


def _worker_loop() -> None:
    # 延迟导入避免模块加载时的循环依赖。
    import workos_relay as w
    while True:
        try:
            step_once(w)
        except Exception as e:  # noqa: BLE001 - 进度线程绝不能死
            print(f"  ! WorkOS 进度卡异常：{type(e).__name__}: {e}", flush=True)
        time.sleep(1.0)

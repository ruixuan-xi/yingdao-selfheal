#!/usr/bin/env python
"""监听飞书卡片按钮回调（card.action.trigger），把「授权」写下来并让同一 DSH 会话接着干。

为什么需要它：自愈 Agent 判「修不了」时会停手等人拍板。`notify.py` 发的可交互卡片带
三个按钮（授权加块 / 只改定位 / 不用修了），本进程负责：收到点击 → 落授权记录 →
（可修时）用**原 session_id** 继续派发 → 在同一个私聊回执。

用法：

    python authorize.py                # 前台常驻，Ctrl+C 停
    python authorize.py --max-events 1 --timeout 60s    # 有界：测一次
    python authorize.py --dry          # 只解析，不派发

数据：
    state/authorizations.json   {job_uuid: {scope, note, by, at, consumed}}
    state/repair_status.json    dispatch 时写入的 session_id（同一会话续修的关键）
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BASE))

import dlq  # noqa: E402
import selfheal  # noqa: E402
import feishu_card  # noqa: E402
from dsh_client import DshClient  # noqa: E402
from selfheal_runtime import STATE_DIR, ENV_FILE  # noqa: E402

# 被 keepalive 拉起来时 stdout 是文件句柄，中文默认会被按系统代码页(GBK)编码，
# 日志里就变成「鐩戝惉」这种乱码。行缓冲 + 强制 UTF-8，日志才可读。
try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):   # 老 Python / 已被重定向时忽略
    pass

STATE = STATE_DIR
AUTH_FILE = STATE / "authorizations.json"
SCOPES = {
    "continue": "继续修（优先只改定位，确有必要才动结构并写明）",
    "stop": "停止（不再修）",
    "drop": "停止（不再修）",     # 旧卡片兼容
    "block": "授权改结构/加块",   # 旧卡片兼容
    "locator": "只改定位",        # 旧卡片兼容
}
# 按钮 name → scope 兜底（万一 value 没带回来，按点的哪个按钮判断）
NAME_SCOPE = {"btn_continue": "continue", "btn_stop": "stop", "btn_drop": "stop",
              "btn_block": "block", "btn_locator": "locator"}
STOP_SCOPES = {"stop", "drop"}
NODE = "node"
LARK_RUN = Path.home() / "AppData/Roaming/npm/node_modules/@larksuite/cli/scripts/run.js"


def env() -> dict:
    return selfheal.load_env(ENV_FILE)


def load_auth() -> dict:
    if AUTH_FILE.exists():
        try:
            return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_auth(d: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    AUTH_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def reply(chat_id: str, text: str) -> str:
    """用应用机器人回一句（失败不影响授权落库）。"""
    import feishu_card
    ok, detail = feishu_card.send_card(
        {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": text}]}},
        chat_id=chat_id)
    return "" if ok else detail


def resume(job: str, scope: str, note: str) -> tuple[bool, str]:
    """用原 session_id 续同一个会话；返回 (是否成功, task_id 或错误说明)。"""
    vals = env()
    ws = (vals.get("DSH_WORKSPACE_ID") or "").strip()
    key_api = (vals.get("DSH_API_KEY") or "").strip()
    st = dlq._load_status().get(f"job_uuid:{job}") or {}
    sid = (st.get("session_id") or "").strip()
    if not (ws and key_api):
        return False, "缺 DSH_WORKSPACE_ID / DSH_API_KEY"
    if not sid:
        return False, "该 job 没有 session_id（可能没派发过），需人工起会话"
    prompt = (
        f"【人工授权】job {job}，范围：{SCOPES.get(scope, scope)}（scope={scope}）。\n"
        f"人工备注：{note or '无'}\n\n"
        "按 yingdao-selfheal 继续：优先只改元素定位；确有必要改流程结构（如加一步切换）才动，"
        "并在通报里写明改了结构。修复成功后在目标指令前写入或更新最新一条 AI 自愈备注，"
        "同一指令重复修改只保留最新一条。有入参的调度应用必须用报错任务实际传入的入参显式验收，"
        "不能用默认入参。改完照第 7 步验收+发布，通报 result 以「补充修复：」开头，"
            "最终答复不要附本机报告文件链接（飞书打不开），需要就给精简正文。若超出范围，停下来说明还缺什么。"
    )
    try:
        r = DshClient(api_key=key_api).submit(ws, prompt, session_id=sid) or {}
        task = str(r.get("taskId") or "").strip()
        if not task:
            return False, "DSH 未返回 taskId"
        return True, task
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _obj(v) -> dict:
    """CLI 落盘时 action_value / form_value 是**字符串化的 JSON**，不是对象。"""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except json.JSONDecodeError:
            return {}
    return v if isinstance(v, dict) else {}


def normalize(ev: dict) -> dict:
    """两种形状都要认：
    ① 飞书原始嵌套：header.event_type + event.action.{value,form_value,name} + event.context
    ② CLI 落盘扁平：type + action_value + form_value + chat_id + operator_id + action_name
    （实测 --output-dir 落的是 ②）
    """
    if isinstance(ev.get("event"), dict):
        e = ev["event"]
        action = e.get("action") or {}
        val = _obj(action.get("value"))
        return {"job": val.get("job"), "scope": val.get("scope"),
                "note": _obj(action.get("form_value")).get("note"),
                "chat_id": (e.get("context") or {}).get("open_chat_id"),
                "operator": (e.get("operator") or {}).get("open_id"),
                "action_name": action.get("name"), "shape": "feishu",
                "token": e.get("token") or ev.get("token")}
    val = _obj(ev.get("action_value"))
    return {"job": val.get("job"), "scope": val.get("scope"),
            "note": _obj(ev.get("form_value")).get("note"),
            "chat_id": ev.get("chat_id"), "operator": ev.get("operator_id"),
            "action_name": ev.get("action_name"), "shape": "cli",
            "token": ev.get("token")}


def handle(ev: dict, dry: bool = False) -> dict:
    n = normalize(ev)
    job = str(n.get("job") or "").strip()
    scope = str(n.get("scope") or NAME_SCOPE.get(str(n.get("action_name") or ""), "")).strip()
    note = str(n.get("note") or "").strip()[:300]
    chat_id = str(n.get("chat_id") or "").strip()
    op = n.get("operator") or ""
    expect_chat = (env().get("FEISHU_CHAT_ID") or "").strip()

    if not job or scope not in SCOPES:
        return {"ok": False, "why": f"回调参数不合法 job={job!r} scope={scope!r}",
                "shape": n.get("shape"), "action_name": n.get("action_name")}
    # 授权卡片只发到与机器人的固定私聊。私聊对象由 FEISHU_CHAT_ID 唯一确定，
    # 不再另配操作人 open_id 白名单；但必须确认回调确实来自这个私聊。
    if not expect_chat:
        return {"ok": False, "why": "未配置 FEISHU_CHAT_ID，无法确认授权卡片的来源私聊"}
    if not chat_id or chat_id != expect_chat:
        return {"ok": False, "why": f"私聊不匹配（收到 {chat_id or '空'}）"}

    auth = load_auth()
    rec = auth.get(job) or {}
    if rec.get("consumed") and rec.get("scope") == scope:
        return {"ok": True, "why": "重复点击，已处理过", "job": job, "scope": scope}

    # 旧卡片/旧记录可能早已处理完或已换任务；只有真正处于 waiting_auth 的 job 才接受操作。
    status_key = f"job_uuid:{job}"
    cur_status = str((dlq._load_status().get(status_key) or {}).get("status") or "")
    if cur_status != "waiting_auth":
        return {"ok": False, "job": job, "scope": scope,
                "why": f"该 job 当前状态不是等待授权（{cur_status or '未登记'}），不接受按钮操作"}

    if dry:
        return {"ok": True, "dry": True, "job": job, "scope": scope, "note": note, "chat_id": chat_id}

    prev_attempts = int(rec.get("resume_attempts") or 0)
    auth[job] = {"scope": scope, "note": note, "by": op, "chat_id": chat_id,
                 "at": datetime.now().isoformat(timespec="seconds"), "consumed": False}
    save_auth(auth)

    resume_ok = True
    failure_detail = ""
    if scope in STOP_SCOPES:
        dlq.set_status(status_key, "done", result="人工停止")
        auth[job]["consumed"] = True
        save_auth(auth)
        status = f"已停止：job {job} 不再修，已出队。"
        msg = status
    else:
        ok_resume, detail = resume(job, scope, note)
        resume_ok = ok_resume
        if resume_ok:
            auth[job]["consumed"] = True
            auth[job]["resume_task"] = detail
            auth[job].pop("resume_error", None)
            save_auth(auth)
            status = f"已授权继续修 · 已让原会话接着干：{detail}"
            msg = status
        else:
            failure_detail = detail
            auth[job]["consumed"] = False
            auth[job]["resume_attempts"] = prev_attempts + 1
            auth[job]["resume_error"] = detail
            save_auth(auth)
            status = f"继续修提交失败，可再次点击「继续修」重试：{detail}"
            msg = status

    # 点完后如果把按钮置灰，就会把“继续修”锁死；提交失败时保持按钮可点击（pressed=""）。
    # 成功/停止才消耗并删除 pending 决策；失败保留原倒计时，到点仍会按默认停止处理。
    pressed = "stop" if scope in STOP_SCOPES else ("continue" if resume_ok else "")
    card_updated = False
    stored = feishu_card.load_card(job)
    if stored.get("card"):
        new_card = feishu_card.build_action_card(
            stored.get("text", ""), job, stored.get("app_name", ""),
            pressed=pressed, status=status)
        ok, err = (feishu_card.patch_card(stored.get("message_id", ""), new_card)
                   if stored.get("message_id") else (False, "卡片无 message_id"))
        if not ok and n.get("token"):
            ok, err = feishu_card.update_card(n["token"], new_card)
        card_updated = ok
        if not ok:
            msg += f"（卡片更新失败：{err}，用消息代替）"
    if resume_ok:
        feishu_card.drop_pending(job)
    if not card_updated and chat_id:
        err = reply(chat_id, msg)
        if err:
            msg += f"（回执发送失败：{err}）"
    out = {"ok": bool(resume_ok), "job": job, "scope": scope, "note": note,
           "card_updated": card_updated, "msg": msg}
    if not resume_ok:
        out["why"] = failure_detail
    return out


def expire(d: dict) -> dict:
    """倒计时到点没人点 → 默认「停止」（和手动点停止走同一条路径）。"""
    job = str(d.get("job") or "")
    status_key = f"job_uuid:{job}"
    cur_status = str((dlq._load_status().get(status_key) or {}).get("status") or "")
    cur_auth = load_auth().get(job) or {}
    if cur_status != "waiting_auth" or cur_auth.get("consumed"):
        # 旧卡片文件/已被别的流程推进的任务不能让超时兜底覆盖真实结果。
        feishu_card.drop_pending(job)
        return {"ok": True, "job": job, "scope": "stop(timeout)", "skipped": True,
                "why": f"任务已不在等待决策（status={cur_status or '未登记'}, consumed={bool(cur_auth.get('consumed'))}），不覆盖队列结果",
                "card_updated": False}
    chat_id = (env().get("FEISHU_CHAT_ID") or "").strip()
    deadline = float(d.get("deadline") or 0)
    human = time.strftime("%H:%M:%S", time.localtime(deadline)) if deadline else "截止时间"
    auth = load_auth()
    auth[job] = {"scope": "stop", "note": "", "by": "timeout",
                 "chat_id": chat_id,
                 "at": datetime.now().isoformat(timespec="seconds"),
                 "consumed": True, "reason": f"未在 {human} 前选择，默认停止"}
    save_auth(auth)
    dlq.set_status(status_key, "done", result=f"未在 {human} 前选择，默认停止")
    stored = feishu_card.load_card(job)
    updated = False
    if stored.get("card") and d.get("message_id"):
        card = feishu_card.build_action_card(
            stored.get("text", ""), job, stored.get("app_name", ""),
            pressed="stop", status=f"已停止：未在 {human} 前选择，默认停止并出队。")
        updated, err = feishu_card.patch_card(d["message_id"], card)
        if not updated:
            print(f"[authorize] 超时置灰失败：{err}", flush=True)
    feishu_card.drop_pending(job)
    notice = ""
    if chat_id:      # 超时也留一条极短记录，便于回看（点按钮时不发，只置灰）
        notice = reply(chat_id, f"⏰ job {job} 到点无人选择，已按默认「停止」处理。")
    return {"ok": True, "job": job, "scope": "stop(timeout)", "card_updated": updated,
            "notice_error": notice or ""}


def tick() -> None:
    """每秒调一次：只做到点默认停止（卡片上是截止时刻，不刷新）。"""
    now = time.time()
    for d in feishu_card.load_pending():
        job = str(d.get("job") or "")
        deadline = float(d.get("deadline") or 0)
        if now >= deadline:
            print(json.dumps(expire(d), ensure_ascii=False), flush=True)


def _iter_new_events(evdir: Path) -> list[Path]:
    """按修改时间返回未被处理的事件文件。"""
    done = evdir / "done"
    done.mkdir(parents=True, exist_ok=True)
    files = sorted((p for p in evdir.glob("*.json") if p.is_file()),
                   key=lambda p: p.stat().st_mtime)
    return files


def _process_file(p: Path, dry: bool = False) -> dict:
    try:
        ev = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": f"读事件文件失败: {e}", "file": str(p)}
    if (ev.get("header") or {}).get("event_type") != "card.action.trigger":
        ev = ev.get("event") or ev  # 有些落盘会再包一层
    return handle(ev, dry=dry)


def _parse_duration(raw: str) -> float:
    """把 60 / 60s / 10m / 12h 这类时长解析成秒；0=无限。"""
    s = str(raw or "").strip().lower()
    if not s:
        return 0.0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", s)
    if not m:
        raise ValueError(f"无法识别的时长：{raw!r}（示例：60s / 10m / 12h）")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def consume(max_events: int = 0, timeout_seconds: float = 0.0) -> int:
    """轮询 state/card_events（事件由 feishu-im 插件 gateway 转发写入）。

    为什么不再起 `lark-cli event consume`：飞书同一应用只允许一条 event bus，
    dsh-plugin-feishu-im 的长连接已经占用；再起 CLI 会 code=2
    「another event bus is already connected to this app」并每 35 秒被 keepalive 重启。
    ``max_events>0`` 或 ``timeout_seconds>0`` 时有界退出（用于自动化/回归）。
    """
    evdir = STATE / "card_events"
    evdir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None
    processed = 0
    print(f"[authorize] 监听 card.action.trigger（插件网关转发目录 {evdir}）", flush=True)
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            print(f"[authorize] 达到 --timeout={timeout_seconds:g}s，退出", flush=True)
            return 0
        try:
            for f in _iter_new_events(evdir):
                out = _process_file(f)
                print(json.dumps(out, ensure_ascii=False), flush=True)
                try:
                    f.replace(evdir / "done" / f.name)
                except OSError:
                    try:
                        f.unlink(missing_ok=True)
                    except OSError:
                        pass
                processed += 1
                if max_events > 0 and processed >= max_events:
                    print(f"[authorize] 达到 --max-events={max_events}，退出", flush=True)
                    return 0
            tick()
        except Exception as e:  # noqa: BLE001 倒计时/事件出错不能把守护带崩
            print(f"[authorize] 轮询异常：{type(e).__name__}: {e}", flush=True)
        sleep_for = 1.0
        if deadline is not None:
            remain = deadline - time.monotonic()
            if remain <= 0:
                continue
            sleep_for = min(sleep_for, remain)
        time.sleep(sleep_for)


def main() -> int:
    ap = argparse.ArgumentParser(description="飞书卡片回调 → 授权 → 续同一 DSH 会话")
    ap.add_argument("--dry", action="store_true", help="只打印解析结果，不落库不派发")
    ap.add_argument("--event", help="直接喂一条 card.action.trigger JSON（调试用）")
    ap.add_argument("--max-events", type=int, default=0,
                    help="处理多少个事件后退出（0=无限；测一次可传 1）")
    ap.add_argument("--timeout", default="0",
                    help="最长运行时长，支持 60s/10m/12h；0=无限")
    a = ap.parse_args()

    if a.event:
        ev = json.loads(Path(a.event).read_text(encoding="utf-8-sig")
                        if Path(a.event).exists() else a.event)
        print(json.dumps(handle(ev, dry=a.dry), ensure_ascii=False))
        return 0
    if a.max_events < 0:
        ap.error("--max-events 必须 >= 0")
    try:
        timeout_seconds = _parse_duration(a.timeout)
    except ValueError as exc:
        ap.error(str(exc))
    return consume(max_events=a.max_events, timeout_seconds=timeout_seconds)


if __name__ == "__main__":
    sys.exit(main())

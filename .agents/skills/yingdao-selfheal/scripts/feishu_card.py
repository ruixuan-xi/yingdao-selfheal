"""应用机器人发「可交互」卡片：按钮 + 输入框，回调走 card.action.trigger。

和 webhook 通道的分工：
  · webhook（自定义机器人，`selfheal.send_feishu`）：只能单向通知，卡片**不能**回调。
  · 本模块（应用机器人，tenant_access_token）：卡片带按钮/输入框，点了能回到服务端。

自愈流程里只在「停手、等人拍板」时用它，所以卡片正文复用 `selfheal.build_message()`
的版式，下面再挂一个表单。

用法（自测）：
    python feishu_card.py --job TEST-1234 --app-name 应用名 --text-file card_text.txt [--dry]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import selfheal  # noqa: E402

API = "https://open.feishu.cn/open-apis"
_TTL = 3600
_cache: dict[str, tuple[str, float]] = {}

# 两个决策按钮：必须点一个（按钮是唯一出口）；输入框只作补充说明，可以空着
ACTIONS = [
    ("btn_continue", "继续修", "primary", "continue"),
    ("btn_stop", "停止", "primary", "stop"),
]
from selfheal_runtime import STATE_DIR  # noqa: E402
CARD_DIR = STATE_DIR / "cards"
PENDING_DIR = STATE_DIR / "pending_decisions"
DEFAULT_DECIDE_SECONDS = 120        # 2 分钟没人点 → 默认「停止」


def _creds() -> tuple[str, str, str]:
    env = selfheal.load_env(selfheal.FEISHU_ENV)
    return (env.get("FEISHU_APP_ID", "").strip(),
            env.get("FEISHU_APP_SECRET", "").strip(),
            env.get("FEISHU_CHAT_ID", "").strip())


def _post(path: str, payload: dict, token: str = "") -> dict:
    req = urllib.request.Request(
        API + path, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 **({"Authorization": f"Bearer {token}"} if token else {})},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {"code": e.code, "msg": body[:500]}


def tenant_token(app_id: str, app_secret: str) -> tuple[str, str]:
    """返回 (token, 错误)。带进程内缓存，避免连发多张卡时重复换 token。"""
    hit = _cache.get(app_id)
    if hit and hit[1] > time.time():
        return hit[0], ""
    r = _post("/auth/v3/tenant_access_token/internal",
              {"app_id": app_id, "app_secret": app_secret})
    if r.get("code") != 0 or not r.get("tenant_access_token"):
        return "", f"token 失败: code={r.get('code')} msg={r.get('msg')}"
    tok = r["tenant_access_token"]
    _cache[app_id] = (tok, time.time() + min(int(r.get("expire", _TTL)), _TTL) - 60)
    return tok, ""


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def build_action_card(text: str, job_uuid: str, app_name: str = "",
                      pressed: str = "", status: str = "",
                      deadline: float | None = None) -> dict:
    """正文用 build_message 的 markdown，底部挂表单：输入框 + 两个决策按钮。

    pressed: 已点过的 scope（`continue`/`stop`）—— 两个按钮一起置灰；
    status:  点完/超时后写进底部的状态句；
    deadline: 等决策的截止时刻（epoch 秒）；卡片上只写截止时刻，**不做每秒刷新**，
              到点没人点就默认「停止」。
    """
    # 应用名已经进标题了，副标题只留 job 号（方便回查队列条目）
    tag = (job_uuid or "")[:8]
    subtitle = f"job {tag}" if tag else ""
    buttons = []
    for name, label, btype, scope in ACTIONS:
        btn = {
            "tag": "column", "width": "auto", "elements": [{
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": btype,
                "form_action_type": "submit",
                "name": name,
                "behaviors": [{"type": "callback",
                               "value": {"job": job_uuid, "scope": scope}}],
            }],
        }
        if pressed:
            # 点了任意一个就把**两个都置灰**：这张卡已经做过决定了，不接受第二次选择
            el = btn["elements"][0]
            if scope == pressed:
                el["text"]["content"] = label + "（已选）"
            el["disabled"] = True
        buttons.append(btn)

    # 顶部先给一句「要你干什么」，再放正文；表单内先按钮、后输入框
    elements = []
    if not pressed and deadline:
        elements.append({
            "tag": "markdown",
            "content": (f"**<font color='red'>请点下方「继续修」或「停止」——"
                        f"{_clock(deadline)} 前未选择将默认停止。</font>**"),
        })
    elements.append({"tag": "markdown", "content": text})
    elements.append({"tag": "hr"})
    elements.append({"tag": "form", "name": "form_decide", "elements": [
        {"tag": "column_set", "flex_mode": "none",
         "horizontal_spacing": "8px", "columns": buttons},
        {"tag": "input", "name": "note", "width": "fill",
         "required": False,
         "placeholder": {"tag": "plain_text",
                         "content": "选填：例如「只改搜索框，别动登录」"}},
    ]})
    if status:
        elements.append({"tag": "markdown",
                         "content": f"<font color='grey'>{status}</font>",
                         "text_size": "notation"})

    # 标题固定格式：`自愈 | [应用名] 修复确认`；决定之后只换状态词
    who = app_name or "该应用"
    if pressed:
        state = "已停止" if pressed == "stop" else "已继续修"
        title, template = f"自愈 | {who} {state}", (
            "grey" if pressed == "stop" else "green")
    else:
        title, template = f"自愈 | {who} 修复确认", "orange"
    header = {
        "title": {"tag": "plain_text", "content": title},
        "subtitle": {"tag": "plain_text", "content": subtitle or "—"},
        "template": template,
    }

    return {
        "schema": "2.0",
        "config": {"width_mode": "default", "update_multi": True},
        "header": header,
        "body": {"elements": elements},
    }


def send_card(card: dict, chat_id: str = "", app_id: str = "", app_secret: str = "") -> tuple[bool, str]:
    app_id = app_id or _creds()[0]
    app_secret = app_secret or _creds()[1]
    chat_id = chat_id or _creds()[2]
    if not (app_id and app_secret):
        return False, "缺 FEISHU_APP_ID / FEISHU_APP_SECRET"
    if not chat_id:
        return False, "缺 FEISHU_CHAT_ID（与授权机器人私聊的 chat_id）"
    tok, err = tenant_token(app_id, app_secret)
    if err:
        return False, err
    r = _post("/im/v1/messages?receive_id_type=chat_id",
              {"receive_id": chat_id, "msg_type": "interactive",
               "content": json.dumps(card, ensure_ascii=False)}, token=tok)
    if r.get("code") == 0:
        return True, (r.get("data") or {}).get("message_id", "")
    detail = f"code={r.get('code')} msg={r.get('msg')}"
    if r.get("code") in (99991672, 99991679) or "scope" in str(r.get("msg", "")).lower():
        detail += "（缺 scope，去开放平台给应用加 im:message 发消息权限）"
    return False, detail


def save_card(job_uuid: str, card: dict, text: str, app_name: str, message_id: str = "") -> None:
    """存一份原卡，点完按钮要拿它去「置灰」更新。"""
    CARD_DIR.mkdir(parents=True, exist_ok=True)
    (CARD_DIR / f"{job_uuid}.json").write_text(json.dumps(
        {"card": card, "text": text, "app_name": app_name, "message_id": message_id},
        ensure_ascii=False), encoding="utf-8")


def load_card(job_uuid: str) -> dict:
    p = CARD_DIR / f"{job_uuid}.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def update_card(token: str, card: dict) -> tuple[bool, str]:
    """用回调里的 token 原地更新卡片（token 有效期 30 分钟，最多 2 次）。

    注意：body 里的 `token` 是**回调凭证**，同时请求还要带
    `Authorization: Bearer <tenant_access_token>`——少带会报 99991661。
    """
    app_id, app_secret, _ = _creds()
    tok, err = tenant_token(app_id, app_secret)
    if err:
        return False, err
    r = _post("/interactive/v1/card/update", {"token": token, "card": card}, token=tok)
    if r.get("code") == 0:
        return True, ""
    return False, f"code={r.get('code')} msg={r.get('msg')}"


def patch_card(message_id: str, card: dict) -> tuple[bool, str]:
    """原地刷新已发送的卡片（倒计时/置灰）。走 im.v1.messages.patch，
    不消耗回调 token 的 2 次额度，所以可以按秒刷。"""
    app_id, app_secret, _ = _creds()
    tok, err = tenant_token(app_id, app_secret)
    if err:
        return False, err
    req = urllib.request.Request(
        f"{API}/im/v1/messages/{message_id}",
        data=json.dumps({"content": json.dumps(card, ensure_ascii=False)}).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Authorization": f"Bearer {tok}"},
        method="PATCH")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return False, f"http {e.code}: {e.read().decode('utf-8', 'replace')[:200]}"
    if res.get("code") == 0:
        return True, ""
    return False, f"code={res.get('code')} msg={res.get('msg')}"


def register_pending(job_uuid: str, message_id: str, seconds: int) -> None:
    """登记「等决策」：到点没人点就按停止处理。"""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + seconds
    (PENDING_DIR / f"{job_uuid}.json").write_text(json.dumps(
        {"job": job_uuid, "message_id": message_id,
         "seconds": seconds,
         "deadline": deadline, "last_patch": time.time(),
         "at": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False), encoding="utf-8")


def load_pending() -> list[dict]:
    if not PENDING_DIR.exists():
        return []
    out = []
    for p in PENDING_DIR.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        d["_path"] = p
        out.append(d)
    return out


def save_pending(d: dict) -> None:
    p = d.get("_path") or (PENDING_DIR / f"{d.get('job')}.json")
    body = {k: v for k, v in d.items() if not k.startswith("_")}
    Path(p).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def drop_pending(job_uuid: str) -> None:
    p = PENDING_DIR / f"{job_uuid}.json"
    if p.exists():
        p.unlink(missing_ok=True)


def send_action_card(text: str, job_uuid: str, app_name: str = "", chat_id: str = "",
                     seconds: int = 0) -> tuple[bool, str]:
    seconds = seconds or DEFAULT_DECIDE_SECONDS
    deadline = time.time() + seconds
    card = build_action_card(text, job_uuid, app_name, deadline=deadline)
    ok, detail = send_card(card, chat_id=chat_id)
    if ok:
        save_card(job_uuid, card, text, app_name, message_id=detail)
        register_pending(job_uuid, detail, seconds)
    return ok, detail


def main() -> int:
    ap = argparse.ArgumentParser(description="自测：发一张可交互卡片")
    ap.add_argument("--job", required=True)
    ap.add_argument("--app-name", default="通道自测")
    ap.add_argument("--text-file", required=True)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    text = Path(a.text_file).read_text(encoding="utf-8-sig").strip()
    card = build_action_card(text, a.job, a.app_name)
    if a.dry:
        print(json.dumps(card, ensure_ascii=False, indent=2))
        return 0
    # 必须走 send_action_card：它会把原卡存进 state/cards/，
    # 回调时才有底稿做「点完置灰」的原地更新
    ok, detail = send_action_card(text, a.job, a.app_name)
    print(json.dumps({"ok": ok, "detail": detail}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

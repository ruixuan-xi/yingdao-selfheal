#!/usr/bin/env python
"""Agent 修完一条失败后，发**唯一版式**的飞书通报。

代码只负责渲染和发送，字段由 Agent 填。版式与 `selfheal.build_message()` 完全一致，
不要再手写消息（2026-12-11 就因为手搓样例造成两种版式）。

用法：

```powershell
# 推荐：直接把报告 JSON 通过 stdin 管道传入
@'
{ "job_uuid": "...", "app_name": "...", ... }
'@ | python notify.py --stdin --dry

# 实际发送（local_feishu）
@'
{ ... }
'@ | python notify.py --stdin

# WorkOS 中继：更新台账、保存格式化报告、发群 Webhook 通知
@'
{ ... }
'@ | python notify.py --stdin --relay
```

旧版 `--json FILE` 读取文件的用法仍兼容。

WorkOS 中继任务（由 bridge 通过 DSH API 派发）会自动走 `--relay` 模式。`--relay`
只更新台账、保存格式化报告、发送 FEISHU_WEBHOOK_URL 的飞书群通报（和 local_feishu
模式的群 Webhook 通知一致），不再发本地机器人卡片、不再引用回复原报错消息。
独立的蓝色「💬 DSH 回复」卡片由本地 DSH 任务 done 后用 WorkOS 飞书机器人私聊发送。
WorkOS Agent 只负责转交 DSH，不轮询状态，也不再发送最终答复。

报告 JSON（字段都可选，缺了就不显示对应行）：

```json
{
  "app_name": "AI自动修复流程探索",
  "report_account": "<云桌面报错账号>",
  "repair_account": "<本机修复账号>",
  "source": "调度",
  "times": ["2026-12-14 11:45:47"],
  "errors": [{"flow": "搜索", "line_no": 2,
              "message": "Message:未找到元素, 元素名: 输入框_ds-input__input"}],
  "process": "链路已登录失效，未改元素库",
  "result": "未修复（需人工确认）",
  "published": {"ok": false},
  "advice": ["请先在云桌面登录 DeepSeek，再重跑"]
}
```
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import selfheal  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="发一条影刀自愈飞书通报")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--json", metavar="FILE", help="报告 JSON 文件")
    g.add_argument("--stdin", action="store_true", help="从标准输入读 JSON")
    ap.add_argument("--dry", action="store_true", help="只打印消息，不发送")
    ap.add_argument("--relay", action="store_true",
                    help="WorkOS 中继模式：更新台账、保存报告并发群 Webhook 通知")
    ap.add_argument("--card", choices=["webhook", "action"], default="webhook",
                    help="webhook=自定义机器人（单向，不能回调）；"
                         "action=应用机器人交互卡（停手等人工授权时用，带按钮）")
    ap.add_argument("--job", metavar="JOB_UUID",
                    help="action 卡片要带 jobUuid（也可写在报告 JSON 的 job_uuid）")
    a = ap.parse_args()

    try:
        raw = sys.stdin.read() if a.stdin else Path(a.json).read_text(encoding="utf-8-sig")
        report = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"读取/解析 JSON 失败：{e}"},
                         ensure_ascii=False))
        return 2
    if not isinstance(report, dict):
        print(json.dumps({"ok": False, "error": "JSON 顶层必须是对象"}, ensure_ascii=False))
        return 2

    report.setdefault("source", "调度")
    report.setdefault("repair_account", selfheal.repair_account())
    if not report.get("result"):
        report["result"] = "未修复（需人工确认）"
    if a.job and not report.get("job_uuid"):
        report["job_uuid"] = a.job

    text = selfheal.build_message(report)
    if a.dry:
        print(text)
        return 0

    # WorkOS 中继任务：即使 DSH 调用的是普通 notify.py（没带 --relay），也自动切到
    # 只落盘模式，避免本地机器人再发一份造成重复。只有已经 submit 到本地 DSH 的
    # WorkOS job 才会被识别；普通本地派发任务不受影响。
    relay = bool(a.relay)
    relay_job = str(report.get("job_uuid") or a.job or "").strip()
    if not relay and relay_job:
        try:
            import workos_relay
            relay = workos_relay.is_workos_job(relay_job)
        except Exception:  # noqa: BLE001
            relay = False
    if relay:
        if not relay_job:
            print(json.dumps({"ok": False, "mode": "relay",
                              "error": "relay 模式缺 job_uuid"}, ensure_ascii=False))
            return 2
        report["job_uuid"] = relay_job
        ledger_lr: dict
        try:
            import error_ledger
            ledger_lr = error_ledger.record_report(report)
        except Exception as e:  # noqa: BLE001
            ledger_lr = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        try:
            import workos_relay
            saved = workos_relay.save_relay_report(relay_job, report, text)
        except Exception as e:  # noqa: BLE001
            saved = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        group_notify: dict = {"ok": False, "detail": "report_not_saved"}
        if saved.get("ok"):
            try:
                ok, detail = selfheal.send_feishu(text)
                group_notify = {"ok": bool(ok), "detail": str(detail)[:400]}
            except Exception as e:  # noqa: BLE001
                group_notify = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
        overall_ok = bool(saved.get("ok")) and bool(group_notify.get("ok"))
        print(json.dumps({"ok": overall_ok, "mode": "relay",
                          "job_uuid": relay_job, "saved": saved,
                          "group_notify": group_notify,
                          "ledger_report": ledger_lr}, ensure_ascii=False))
        return 0 if overall_ok else 1

    # 顺手把本次修复的 状态/过程/建议 写回飞书报错台账对应行（失败不影响飞书通报发送）。
    ledger_job = ""
    try:
        import error_ledger
        lr = error_ledger.record_report(report)
        ledger_job = str(lr.get("job_uuid") or report.get("job_uuid") or "")
        print(json.dumps({"ledger_report": lr}, ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ledger_report": {"ok": False,
                                             "error": f"{type(e).__name__}: {e}"}},
                         ensure_ascii=False))
    if a.card == "action":
        import feishu_card  # 延迟导入：只有交互卡才需要应用机器人
        import dlq          # app_name 缺失时从队列条目里兜底取 robot_name
        job = (a.job or report.get("job_uuid") or "").strip()
        if not job:
            print(json.dumps({"ok": False,
                              "error": "action 卡片缺 jobUuid（--job 或 report.job_uuid）"},
                             ensure_ascii=False))
            return 2
        app_name = (report.get("app_name") or "").strip()
        if not app_name:
            app_name = ((dlq.find_any(job) or {}).get("robot_name") or "").strip()
        ok, detail = feishu_card.send_action_card(text, job, app_name or "该应用")
        print(json.dumps({"ok": ok, "mode": "action", "detail": detail,
                          "job_uuid": job, "app_name": app_name or "该应用"},
                         ensure_ascii=False))
        return 0 if ok else 1
    ok, detail = selfheal.send_feishu(text)
    print(json.dumps({"ok": ok, "detail": detail}, ensure_ascii=False))
    # 飞书私聊用户消息触发的自愈：这一轮结束时 feishu-im 插件已经自动回一张「DSH 回复」，
    # 这里再推私聊会变成一次任务两条，所以跳过定向私聊推送（群 webhook 照旧）。
    try:
        import error_ledger
        skip_im = bool(ledger_job and error_ledger.is_feishu_dispatched(ledger_job))
    except Exception:  # noqa: BLE001
        skip_im = False
    if skip_im:
        print(json.dumps({"feishu_im": {"skipped": "feishu-triggered; reply sent by plugin"}},
                         ensure_ascii=False))
        return 0 if ok else 1
    # 自愈专属推送：插件 dsh-plugin-feishu-im 的全局「任务完成通知」已关（所有会话都会推，
    # 太吵），改由自愈收尾必经的 notify.py 把这条通报定向发到机器人私聊 —— 只有自愈才推。
    im = _push_to_feishu_im(text, report.get("app_name") or "")
    if im is not None:
        print(json.dumps({"feishu_im": im}, ensure_ascii=False))
    return 0 if ok else 1


def _push_to_feishu_im(text: str, app_name: str = "") -> dict | None:
    """把通报以绿色「DSH 任务完成」卡片发到 ~/.dsh/feishu-im 那台机器人（影刀修复助手）的 homeChatId。

    读不到插件状态 / 没配 homeChat 就静默跳过（返回 None），不影响 webhook 主通道。
    """
    import os
    import re
    import urllib.request

    state_path = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")) / "feishu-im" / "state.json"
    try:
        st = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    app_id = st.get("appId") or ""
    app_secret = st.get("appSecret") or ""
    chat_id = st.get("homeChatId") or ""
    if not (app_id and app_secret and chat_id):
        return None
    try:
        body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=body, headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=15) as r:
            tok = json.loads(r.read().decode("utf-8"))
        token = tok.get("tenant_access_token") or ""
        if not token:
            return {"ok": False, "error": f"tenant token: {tok.get('msg') or tok.get('code')}"}
        plain = re.sub(r"</?font[^>]*>", "", text)
        # 版式照 dsh-plugin-feishu-im 的 buildContentCards（card JSON 2.0）：绿色 header + 正文 markdown
        card = {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {
                "title": {"tag": "plain_text", "content": "✅ DSH 任务完成"},
                "subtitle": {"tag": "plain_text",
                             "content": f"rpa > {app_name or '影刀自愈'}"},
                "template": "green",
            },
            "body": {"elements": [
                {"tag": "markdown", "content": plain},
                {"tag": "markdown",
                 "content": "<font color='grey'>自愈专属推送 · 在飞书发 /sessions 自愈 可查看/切到该会话</font>"},
            ]},
        }
        payload = {"receive_id": chat_id, "msg_type": "interactive",
                   "content": json.dumps(card, ensure_ascii=False)}
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8",
                     "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read().decode("utf-8"))
        return {"ok": res.get("code") == 0, "code": res.get("code"), "msg": res.get("msg")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":
    sys.exit(main())

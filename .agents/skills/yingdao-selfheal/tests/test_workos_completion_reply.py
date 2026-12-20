"""WorkOS 完成后：同机器人独立发「💬 DSH 回复」卡片 + notify 只发群 Webhook（本地假服务）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="workos-completion-test-") as tmp:
        calls: list[dict] = []
        state = {"fail_dsh": False, "cards": [], "webhook": [], "reply_calls": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _json(self, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except Exception:
                    body = {}
                calls.append({"path": self.path, "auth": self.headers.get("Authorization"),
                              "body": body})
                if self.path == "/open-apis/auth/v3/tenant_access_token/internal":
                    if body.get("app_id") == "cli_reply_test" and body.get("app_secret") == "secret_reply_test":
                        return self._json({"code": 0, "msg": "ok",
                                           "tenant_access_token": "t-test-token", "expire": 7200})
                    return self._json({"code": 10003, "msg": "bad credentials"})
                if self.path.startswith("/open-apis/im/v1/messages"):
                    if "/reply" in self.path:
                        state["reply_calls"] += 1
                        return self._json({"code": 400, "msg": "reply endpoint must not be used"})
                    if state["fail_dsh"]:
                        return self._json({"code": 230002, "msg": "simulated transient failure"})
                    state["cards"].append(body)
                    return self._json({"code": 0, "msg": "success",
                                       "data": {"message_id": f"om_dsh_{len(state['cards'])}"}})
                if self.path == "/hook":
                    state["webhook"].append(body)
                    return self._json({"code": 0, "msg": "success"})
                return self._json({"code": 404, "msg": "not found"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            os.environ.update({
                "YINGDAO_SELFHEAL_HOME": tmp,
                "DSH_HOME": str(Path(tmp) / "dsh_home"),
                "DISPATCH_BACKEND": "workos",
                "WORKOS_CHAT_ID": "oc_workos_test",
                "WORKOS_BRIDGE_TOKEN": "wo-test-token",
                "WORKOS_BOT_FEISHU_APP_ID": "cli_reply_test",
                "WORKOS_BOT_FEISHU_APP_SECRET": "secret_reply_test",
                "WORKOS_BOT_FEISHU_API_BASE": f"http://127.0.0.1:{port}",
                "DSH_API_KEY": "test-key", "DSH_WORKSPACE_ID": "ws-test",
                "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                "PYTHONPATH": str(SCRIPTS),
            })
            rt = Path(tmp)
            # 本地 DSH 插件状态：工作区显示名用于卡片副标题。
            fi = rt / "dsh_home" / "feishu-im"
            fi.mkdir(parents=True, exist_ok=True)
            (fi / "state.json").write_text(json.dumps({"workspaceTitle": "rpa"}, ensure_ascii=False), encoding="utf-8")
            # notify.py 的群 Webhook 走运行目录 .env（不碰真实群）。
            (rt / ".env").write_text(
                f"FEISHU_WEBHOOK_URL=http://127.0.0.1:{port}/hook\n"
                "FEISHU_WEBHOOK_SECRET=\n"
                "WORKOS_CHAT_ID=oc_workos_test\n"
                "WORKOS_BOT_FEISHU_APP_ID=cli_reply_test\n"
                "WORKOS_BOT_FEISHU_APP_SECRET=secret_reply_test\n"
                f"WORKOS_BOT_FEISHU_API_BASE=http://127.0.0.1:{port}\n"
                "DSH_API_KEY=test-key\nDSH_WORKSPACE_ID=ws-test\n",
                encoding="utf-8")

            sys.path.insert(0, str(SCRIPTS))
            import dlq
            import workos_relay

            job = "cccccccc-1111-2222-3333-444444444444"
            key = f"job_uuid:{job}"
            title = "2026-12-18 09:50:00 | [应用C]自愈"
            raw = "本地 DSH **原始最终回答**：已修复并发布 v9，验收入口正常。"
            t0 = time.time() - 0.01
            dlq.set_status(key, "dispatched", backend="workos", dispatch_via="workos",
                           job_uuid=job, workos_message_id="om_origin_error_message",
                           workos_chat_id="oc_workos_test",
                           dispatched_at="2026-12-18T09:50:00", title=title)
            st = workos_relay._load_state()
            st["jobs"][job] = {
                "job_uuid": job, "key": key, "app_name": "应用C", "title": title,
                "session_id": "session-test", "task_id": "task-test", "phase": "running",
                "created_ts": t0, "submitted_ts": t0, "turn_started_ts": t0, "turns": [],
            }
            workos_relay._save_state(st)

            report = {
                "job_uuid": job, "app_name": "应用C", "report_account": "bot@example.com",
                "repair_account": "local", "source": "调度",
                "times": [time.strftime("%Y-%m-%d %H:%M:%S")],
                "errors": [{"flow": "流程C", "line_no": 4, "message": "未找到元素, 元素名: 测试"}],
                "process": "根因｜改动｜验收", "result": "已完成（群通知测试）",
                "published": {"ok": True, "version": "9", "at": "2026-12-18 09:50:00"},
            }
            rp = rt / "report.json"
            rp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            env = dict(os.environ)
            p = subprocess.run([sys.executable, str(SCRIPTS / "notify.py"), "--json", str(rp), "--relay"],
                               env=env, capture_output=True, timeout=90)
            out = p.stdout.decode("utf-8", "replace")
            print("notify rc", p.returncode, out[-500:])
            assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-1000:]
            res = json.loads(out.strip().splitlines()[-1])
            assert res.get("mode") == "relay" and res["group_notify"]["ok"] is True, res
            assert len(state["webhook"]) == 1, calls
            hook_body = state["webhook"][0]
            assert hook_body.get("msg_type") == "interactive"
            hook_text = json.dumps(hook_body, ensure_ascii=False)
            assert "<font color='green'>已完成并发版v9，2026-12-18 09:50:00 上线。</font>" in hook_text
            assert "已完成（群通知测试）" not in hook_text
            # --relay 阶段绝不能发 WorkOS 机器人卡片、不能走引用回复。
            assert state["cards"] == [] and state["reply_calls"] == 0, calls
            assert not any("/open-apis/im/" in c["path"] for c in calls), calls

            # DSH 任务真正 done：由 watch/_poll_once 触发独立「DSH 回复」卡片（不引用原消息）。
            class DoneClient:
                def task(self, task_id):
                    return {"status": "done", "output": raw, "messages": [{"role": "assistant", "text": raw}]}
            workos_relay._new_client = lambda: (DoneClient(), "ws-test")
            view = workos_relay.status_job(job, 0)
            print("done view:", {k: view.get(k) for k in ("ok", "phase", "report_saved", "title")})
            assert view.get("ok") and view.get("phase") == "done" and view.get("report_saved") is True
            assert len(state["cards"]) == 1 and state["reply_calls"] == 0
            body = state["cards"][0]
            assert body["receive_id"] == "oc_workos_test" and body["msg_type"] == "interactive"
            assert body["uuid"].startswith("shdsh-") and len(body["uuid"]) <= 50
            card = json.loads(body["content"])
            print("card header:", json.dumps(card["header"], ensure_ascii=False))
            assert card["schema"] == "2.0" and card["header"]["template"] == "blue"
            assert card["header"]["title"]["content"] == "💬 DSH 回复"
            assert card["header"]["subtitle"]["content"] == f"rpa › {title}"
            assert card["body"]["elements"][0]["content"] == raw
            assert any(c["path"] == "/open-apis/auth/v3/tenant_access_token/internal" for c in calls)
            assert any(c["path"].startswith("/open-apis/im/v1/messages?receive_id_type=chat_id") for c in calls)
            rec = workos_relay._load_state()["jobs"][job]
            d = rec["dsh_reply_delivery"]
            assert d["ok"] is True and d["message_ids"] == ["om_dsh_1"] and d["turn_started_ts"] == t0
            before = len(calls)
            assert workos_relay.deliver_dsh_reply(job).get("duplicate") is True
            assert workos_relay.retry_dsh_replies() == [] and len(calls) == before

            # 追问进入新轮次：旧轮次记录不挡新卡片；新原始回答发新卡，并重新发群 Webhook。
            time.sleep(0.02)
            t1 = time.time()
            rec["turn_started_ts"] = t1
            rec["phase"] = "running"
            workos_relay._save_state({"version": 1, "jobs": {job: rec}})
            rp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            p = subprocess.run([sys.executable, str(SCRIPTS / "notify.py"), "--json", str(rp), "--relay"],
                               env=env, capture_output=True, timeout=90)
            assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-1000:]
            assert len(state["webhook"]) == 2
            raw2 = "第二轮 DSH 原始回答：已按你的补充改成更短的备注。"
            class DoneClient2:
                def task(self, task_id):
                    return {"status": "done", "output": raw2, "messages": []}
            workos_relay._new_client = lambda: (DoneClient2(), "ws-test")
            view2 = workos_relay.status_job(job, 0)
            assert view2.get("phase") == "done"
            assert len(state["cards"]) == 2
            card2 = json.loads(state["cards"][1]["content"])
            assert card2["body"]["elements"][0]["content"] == raw2
            assert card2["header"]["subtitle"]["content"] == f"rpa › {title}"
            assert workos_relay._load_state()["jobs"][job]["dsh_reply_delivery"]["message_ids"] == ["om_dsh_2"]

            # 卡片发送临时失败 -> 记录失败 -> watch 重试成功 -> 之后不再重发。
            time.sleep(0.02)
            t2 = time.time()
            rec = workos_relay._load_state()["jobs"][job]
            rec["turn_started_ts"] = t2
            rec["phase"] = "done"
            rec["final_output"] = "重试后的 DSH 原始回答"
            rec["final_reply"] = "（格式化报告正文不应出现在 DSH 回复卡片里）"
            rec["report_saved"] = False
            workos_relay._save_state({"version": 1, "jobs": {job: rec}})
            state["fail_dsh"] = True
            rfail = workos_relay.deliver_dsh_reply(job)
            print("transient failure:", rfail)
            assert rfail.get("ok") is False and rfail.get("error") == "feishu_send_failed"
            rec = workos_relay._load_state()["jobs"][job]
            assert rec["dsh_reply_delivery"]["ok"] is False and rec["dsh_reply_delivery"]["message_ids"] == []
            state["fail_dsh"] = False
            rr = workos_relay.retry_dsh_replies()
            assert rr and rr[0].get("ok") is True and rr[0].get("retried") is True, rr
            assert len(state["cards"]) == 3
            card3 = json.loads(state["cards"][2]["content"])
            assert card3["body"]["elements"][0]["content"] == "重试后的 DSH 原始回答"
            assert "格式化报告正文" not in json.dumps(card3, ensure_ascii=False)
            assert workos_relay.retry_dsh_replies() == []
            rec = workos_relay._load_state()["jobs"][job]
            assert rec["dsh_reply_delivery"]["ok"] is True and rec["dsh_reply_delivery"]["message_ids"] == ["om_dsh_3"]
            assert state["reply_calls"] == 0
        finally:
            srv.shutdown(); srv.server_close(); th.join(timeout=5)
    print("\nPASS: WorkOS completion (standalone DSH-reply card, group webhook only, per-turn idempotency, retry)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

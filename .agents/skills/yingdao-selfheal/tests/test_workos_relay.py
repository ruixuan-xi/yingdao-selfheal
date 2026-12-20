"""WorkOS 中继本地回归测试（临时运行目录，不访问真实 DSH / WorkOS / 飞书）。

运行：python .agents/skills/yingdao-selfheal/tests/test_workos_relay.py
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class FakeClient:
    def __init__(self):
        self.sessions = []
        self.tasks = {}
        self.submits = []
        self.n = 0

    def create_conversation(self, workspace, title=None):
        sid = f"session-{len(self.sessions) + 1}"
        self.sessions.append({"sid": sid, "workspace": workspace, "title": title})
        return sid

    def submit(self, workspace, prompt, session_id=None, mode=None, images=None):
        self.n += 1
        tid = f"task-{self.n}"
        self.tasks[tid] = {"status": "running", "output": "", "messages": []}
        self.submits.append({"workspace": workspace, "prompt": prompt,
                             "session_id": session_id, "mode": mode, "task_id": tid})
        return {"taskId": tid, "sessionId": session_id}

    def task(self, tid):
        if tid not in self.tasks:
            from dsh_client import DshError
            raise DshError(404, "task not found")
        return dict(self.tasks[tid])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="workos-relay-test-") as tmp:
        os.environ.update({
            "YINGDAO_SELFHEAL_HOME": tmp,
            "DISPATCH_BACKEND": "workos",
            "WORKOS_CHAT_ID": "oc_test",
            "WORKOS_BRIDGE_TOKEN": "wo-test-token",
            "DSH_API_KEY": "test-key",
            "DSH_WORKSPACE_ID": "ws-test",
        })
        sys.path.insert(0, str(SCRIPTS))
        import dlq
        import dispatch
        import workos_relay

        fake = FakeClient()
        workos_relay._new_client = lambda: (fake, "ws-test")
        workos_relay.screen_ready.ensure_screen_ready = lambda timeout_seconds=90: {
            "ok": True, "changed": False, "summary": "mock screen ready",
        }
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        A = "aaaaaaaa-0000-0000-0000-000000000001"
        B = "bbbbbbbb-0000-0000-0000-000000000002"
        C = "cccccccc-0000-0000-0000-000000000003"

        def mk(uuid, app, err):
            return {"robot_name": app, "robot_uuid": "app-" + uuid[:8], "job_uuid": uuid,
                    "task_uuid": "", "idempotent_uuid": "", "error": err, "status": "error",
                    "client": "bot@example.com", "account": "bot@example.com",
                    "start": now_s, "end": now_s, "received_at": now_s, "source": "调度"}

        def stat(tag, d):
            print(tag, json.dumps({k: d.get(k) for k in (
                "ok", "error", "phase", "title", "session_id", "task_id", "report_saved", "error")},
                ensure_ascii=False))

        assert dlq.enqueue([mk(A, "应用A", "在【主流程】中第1行：出错：测试A"),
                            mk(B, "应用B", "在【主流程】中第2行：出错：测试B"),
                            mk(C, "应用C", "在【主流程】中第3行：出错：测试C")])["added"] == 3
        keyA, keyB = f"job_uuid:{A}", f"job_uuid:{B}"
        assert dispatch.dispatch_backend() == "workos"
        title_now = dispatch.session_title(mk(C, "时间测试", "x"))
        assert datetime.now().strftime("%Y-%m-%d") in title_now and "[时间测试]" in title_now

        r = workos_relay.submit_job(A)
        stat("submit before dispatched:", r)
        assert r["ok"] is False and r["error"] == "not_dispatched"
        stored_prompt = f"【影刀自愈任务｜FromWorkOS】已保存的原始派单 A={A} --relay"
        dlq.set_status(keyA, "dispatched", backend="workos", dispatch_via="workos", job_uuid=A,
                       dispatched_at=datetime.now().isoformat(timespec="seconds"), title="pre",
                       workos_dsh_prompt=stored_prompt)
        r1 = workos_relay.submit_job(A)
        stat("submit A:", r1)
        assert r1["ok"] and r1["phase"] == "running" and r1["session_id"] == "session-1"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \| \[应用A\]自愈", r1["title"])
        assert fake.sessions[0]["title"] == r1["title"] and fake.sessions[0]["workspace"] == "ws-test"
        # bridge 必须原样使用派发时保存的消息（= WorkOS 聊天里展示的 DSH 消息原文）。
        assert fake.submits[0]["prompt"] == stored_prompt
        assert workos_relay.submit_job(A)["session_id"] == "session-1"
        assert len(fake.sessions) == 1 and len(fake.submits) == 1
        s = workos_relay.status_job(A)
        stat("status running:", s)
        assert s["ok"] and s["phase"] == "running"
        assert workos_relay.submit_job(B)["error"] == "not_dispatched"

        f1 = workos_relay.followup_job(A, "请顺便检查一下登录页")
        stat("followup while running:", f1)
        assert f1["ok"] and f1["task_id"] == "task-2" and f1["session_id"] == "session-1"
        assert fake.submits[-1]["session_id"] == "session-1"
        assert fake.submits[-1]["mode"] == "steer", "运行中追问应走 DSH 的 next-step steer"
        follow_prompt = fake.submits[-1]["prompt"]
        assert "请顺便检查一下登录页" in follow_prompt
        assert "report.json" not in follow_prompt
        assert "notify.py --stdin --relay" in follow_prompt
        fake.tasks["task-2"].update(status="done", output="DSH原始最终输出",
                                    messages=[{"role": "assistant", "text": "DSH原始最终输出"}])
        report = {"job_uuid": A, "app_name": "应用A", "report_account": "bot@example.com",
                  "repair_account": "local", "source": "调度", "times": [now_s],
                  "errors": [{"flow": "主流程", "line_no": 1, "message": "测试A"}],
                  "process": "已检查并修复定位", "result": "已完成修复", "published": {"ok": True}}
        robj = Path(tmp) / "report.json"
        robj.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                   SELFHEAL_NO_NOTIFY="1")
        # 故意不带 --relay：WorkOS job 应自动切到 relay。群 Webhook 的真实请求由
        # test_workos_completion_reply.py 用本地假 HTTP 服务覆盖；这里只验证自动识别+保存。
        p = subprocess.run([sys.executable, str(SCRIPTS / "notify.py"), "--json", str(robj)],
                           env=env, capture_output=True, timeout=90)
        out = p.stdout.decode("utf-8", "replace")
        assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-1000:] + out[-500:]
        assert '"mode": "relay"' in out
        rep = workos_relay.load_relay_report(A)
        assert rep and "已完成修复" in rep["message"] and rep["report"]["job_uuid"] == A
        rec = workos_relay.reconcile_active()
        print("reconcile_active after DSH task terminal:", [(x.get("job_uuid"), x.get("phase")) for x in rec])
        assert len(rec) == 1 and rec[0].get("ok") and rec[0].get("phase") == "done"
        s2 = workos_relay.status_job(A)
        stat("status done:", s2)
        assert s2["ok"] and s2["phase"] == "done" and s2["report_saved"] is True
        assert s2["final_reply"] == rep["message"]
        assert workos_relay.done_grace_remaining() > 0
        assert workos_relay.active_job_uuids() == []
        assert dlq.stats().get("dispatched", 0) == 0 and dlq.stats().get("done", 0) >= 1
        assert [e["job_uuid"] for e in dlq.pending()] == [B, C]
        assert workos_relay.submit_job(A)["phase"] == "done" and len(fake.sessions) == 1

        f2 = workos_relay.followup_job(A, "再把刚才的备注改短一点")
        stat("followup after done:", f2)
        assert f2["ok"] and f2["task_id"] == "task-3" and f2["session_id"] == "session-1"
        assert fake.submits[-1]["mode"] == "followup", "已完成后的追问应开启下一轮 followup"
        assert "report.json" not in fake.submits[-1]["prompt"]
        assert dlq.stats().get("dispatched", 0) == 1
        assert [e["job_uuid"] for e in dlq.pending()] == [B, C]
        dlq.set_status(keyB, "dispatched", backend="workos", dispatch_via="workos", job_uuid=B,
                       dispatched_at=datetime.now().isoformat(timespec="seconds"))
        fb = workos_relay.followup_job(A, "趁别的任务在跑再插一句")
        stat("followup while other active:", fb)
        assert fb["ok"] is False and fb["error"] == "busy"
        assert workos_relay.submit_job(B)["error"] == "busy"
        dlq.set_status(keyB, "pending")
        fake.tasks["task-3"].update(status="done", output="修改后的原始输出",
                                    messages=[{"role": "assistant", "text": "修改后的原始输出"}])
        s3 = workos_relay.status_job(A)
        stat("followup done, stale report must be ignored:", s3)
        assert s3["ok"] and s3["phase"] == "done" and s3["report_saved"] is False
        assert s3["final_reply"] == "修改后的原始输出" and s3["report_summary"] == {}
        # 报告在 done 之后才落盘：再次查询应补读并切到新报告。
        time.sleep(0.01)
        workos_relay.save_relay_report(A, {"job_uuid": A, "result": "已完成补充修改"},
                                       "【补充后的格式化报告】")
        s4 = workos_relay.status_job(A)
        stat("late fresh report picked up:", s4)
        assert s4["final_reply"] == "【补充后的格式化报告】" and s4["report_saved"] is True

        D = "dddddddd-0000-0000-0000-000000000004"
        dlq.enqueue([mk(D, "应用D", "测试D")])
        keyD = f"job_uuid:{D}"
        dlq.set_status(keyD, "dispatched", backend="workos", dispatch_via="workos", job_uuid=D,
                       dispatched_at=(datetime.now() - timedelta(seconds=600)).isoformat(timespec="seconds"))
        released = workos_relay.reap_stale_submissions()
        assert D in released and dlq._load_status()[keyD]["status"] == "failed"
        print("\nPASS: WorkOS relay lifecycle")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

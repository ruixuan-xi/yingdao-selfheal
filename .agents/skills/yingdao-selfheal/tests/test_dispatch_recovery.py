"""派发卡死恢复：本地飞书超时回收、WorkOS starting 恢复、追问轮次时间戳不丢报告。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def ago(seconds: float) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="dispatch-recovery-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        os.environ["DSH_HOME"] = str(Path(tmp) / ".dsh")
        sys.path.insert(0, str(SCRIPTS))
        import dlq
        import dispatch
        import workos_relay as relay

        # ---------- 本地飞书：超时未确认 / 长时间未 --done 的 dispatched 要释放 ----------
        for key, extra in {
            "job_uuid:no-session-old": dict(dispatch_via="feishu", dispatched_at=ago(600)),
            "job_uuid:session-old": dict(dispatch_via="feishu", dispatched_at=ago(8000),
                                         session_id="sess-old"),
            "job_uuid:no-session-new": dict(dispatch_via="feishu", dispatched_at=ago(5)),
            "job_uuid:session-new": dict(dispatch_via="feishu", dispatched_at=ago(5),
                                         session_id="sess-new"),
        }.items():
            dlq.set_status(key, "dispatched", **extra)

        released = dispatch.reap_stale_local_dispatches(unconfirmed_seconds=180, stale_seconds=7200)
        reasons = {r["job_uuid"]: r["reason"] for r in released}
        assert reasons == {"no-session-old": "feishu_session_not_created",
                           "session-old": "local_dispatch_stale"}, reasons
        st = dlq._load_status()
        assert st["job_uuid:no-session-old"]["status"] == "failed"
        assert st["job_uuid:session-old"]["status"] == "failed"
        assert st["job_uuid:no-session-new"]["status"] == "dispatched"
        assert st["job_uuid:session-new"]["status"] == "dispatched"

        # 插件只是慢了：旧任务在宽限后出现了新会话，应认领而不是释放。
        dsh_home = Path(os.environ["DSH_HOME"])
        state_path = dsh_home / "feishu-im" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text('{"chatSessions":{"oc_test":"slow-new-sid"}}', encoding="utf-8")
        late = "late-adopt-job"
        dlq.set_status(f"job_uuid:{late}", "dispatched", dispatch_via="feishu",
                       dispatched_at=ago(600), prev_session_id="old-sid",
                       feishu_chat_id="oc_test", title="迟到会话")
        class FakeDsh:
            def __init__(self, *a, **k):
                pass
            def rename_session(self, sid, title):
                return {"ok": True}
        old_cls = dispatch.DshClient
        dispatch.DshClient = FakeDsh
        try:
            released2 = dispatch.reap_stale_local_dispatches(unconfirmed_seconds=180, stale_seconds=7200)
        finally:
            dispatch.DshClient = old_cls
        assert not any(r["job_uuid"] == late for r in released2), released2
        st = dlq._load_status()
        assert st[f"job_uuid:{late}"]["session_id"] == "slow-new-sid"
        assert st[f"job_uuid:{late}"]["status"] == "dispatched"
        for key in ("job_uuid:no-session-new", "job_uuid:session-new", f"job_uuid:{late}"):
            dlq.set_status(key, "failed", reason="test_cleanup")

        # ---------- WorkOS：starting 且无 task_id 超过时限 → 标 failed 释放 busy ----------
        stale_job = "workos-start-stale"
        fresh_job = "workos-start-fresh"
        jobs = {
            stale_job: {"job_uuid": stale_job, "key": f"job_uuid:{stale_job}", "phase": "starting",
                        "session_id": "sid-stale", "task_id": "", "submitted_ts": time.time() - 1000,
                        "app_name": "A", "title": "T", "turns": []},
            fresh_job: {"job_uuid": fresh_job, "key": f"job_uuid:{fresh_job}", "phase": "starting",
                        "session_id": "sid-fresh", "task_id": "", "submitted_ts": time.time(),
                        "app_name": "B", "title": "T", "turns": []},
        }
        relay._save_state({"version": 1, "jobs": jobs})
        for job in jobs:
            dlq.set_status(f"job_uuid:{job}", "dispatched", backend="workos", dispatch_via="workos",
                           job_uuid=job, workos_phase="starting")
        released_w = relay.reap_stale_submissions(300)
        assert stale_job in released_w and fresh_job not in released_w, released_w
        st = dlq._load_status()
        assert st[f"job_uuid:{stale_job}"]["status"] == "failed"
        assert st[f"job_uuid:{fresh_job}"]["status"] == "dispatched"
        rec = relay._load_state()["jobs"][stale_job]
        assert rec["phase"] == "failed" and "starting" in str(rec.get("error") or "")
        assert relay._load_state()["jobs"][fresh_job]["phase"] == "starting"
        dlq.set_status(f"job_uuid:{fresh_job}", "failed", reason="test_cleanup")

        # ---------- 追问：报告可能在 submit HTTP 返回前就写好，时间戳必须用提交前时刻 ----------
        job = "followup-fast-report"
        key = f"job_uuid:{job}"
        rec = {"job_uuid": job, "key": key, "app_name": "A", "title": "T",
               "session_id": "sess-follow", "task_id": "task-old", "phase": "done",
               "turn_started_ts": time.time() - 10, "turns": [], "final_output": "old"}
        relay._save_state({"version": 1, "jobs": {job: rec}})
        dlq.set_status(key, "done", result="已完成", backend="workos", dispatch_via="workos", job_uuid=job,
                       workos_phase="done")
        class SlowSubmit:
            def __init__(self, w):
                self.w = w
                self.saved_ts = 0.0
            def submit(self, workspace, prompt, session_id=None, mode=None, images=None):
                time.sleep(0.05)
                self.w.save_relay_report(job, {"job_uuid": job, "result": "已完成",
                                                "process": "fast report"}, "formatted")
                self.saved_ts = (self.w.load_relay_report(job) or {}).get("saved_ts") or 0.0
                return {"taskId": "task-follow"}
        fake = SlowSubmit(relay)
        old_new_client = relay._new_client
        old_ensure = relay._ensure_progress_worker
        relay._new_client = lambda: (fake, "ws-test")
        relay._ensure_progress_worker = lambda: None
        try:
            r = relay.followup_job(job, "请确认")
        finally:
            relay._new_client = old_new_client
            relay._ensure_progress_worker = old_ensure
        assert r.get("ok") is True and r.get("phase") == "running", r
        rec2 = relay._load_state()["jobs"][job]
        assert rec2["turn_started_ts"] <= fake.saved_ts, (rec2["turn_started_ts"], fake.saved_ts)
        # 用刚写入的“本轮报告”轮询状态应被认作 fresh，而不是上一轮旧报告。
        class DoneClient:
            def task(self, task_id):
                return {"status": "done", "output": "raw", "messages": []}
        relay._new_client = lambda: (DoneClient(), "ws-test")
        try:
            res = relay.status_job(job, 0)
        finally:
            relay._new_client = old_new_client
        assert res.get("phase") == "done" and res.get("report_saved") is True, res

        print("PASS: local Feishu dispatch recovery, WorkOS starting-state recovery,"
              " and pre-submit timestamp for fast follow-up report")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

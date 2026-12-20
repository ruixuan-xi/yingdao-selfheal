"""授权卡片：提交失败可重试、只接受 waiting_auth、--max-events/--timeout 有界退出。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="authorize-retry-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        (Path(tmp) / ".env").write_text("FEISHU_CHAT_ID=oc_fixed_private_chat\n", encoding="utf-8")
        sys.path.insert(0, str(SCRIPTS))
        import authorize
        import dlq

        def ev(job):
            return {
                "action_value": json.dumps({"job": job, "scope": "continue"}),
                "chat_id": "oc_fixed_private_chat", "operator_id": "ou_private",
                "action_name": "btn_continue",
            }

        authorize.reply = lambda chat_id, text: ""
        job = "job-retry"
        key = f"job_uuid:{job}"
        dlq.set_status(key, "waiting_auth", session_id="sid-1")

        # 第一次 DSH 提交失败：不能标 consumed，卡片不能置灰；用户可第二次点击。
        calls = []
        authorize.resume = lambda j, scope, note: (calls.append("fail") or (False, "temporary network error"))
        r1 = authorize.handle(ev(job))
        assert r1.get("ok") is False and "temporary network error" in r1.get("why", ""), r1
        auth = authorize.load_auth()[job]
        assert auth.get("consumed") is False, auth
        assert auth.get("resume_attempts") == 1 and "temporary" in auth.get("resume_error", ""), auth
        assert dlq._load_status()[key]["status"] == "waiting_auth"

        # 第二次点击成功：resume 真的被再次调用，之后才标 consumed。
        authorize.resume = lambda j, scope, note: (calls.append("ok") or (True, "task-123"))
        r2 = authorize.handle(ev(job))
        assert r2.get("ok") is True and r2.get("msg", "").find("task-123") >= 0, r2
        auth = authorize.load_auth()[job]
        assert auth.get("consumed") is True and auth.get("resume_task") == "task-123", auth
        assert calls == ["fail", "ok"], calls

        # 成功后同一按钮再点：幂等忽略，不重复提交。
        before = len(calls)
        r3 = authorize.handle(ev(job))
        assert r3.get("ok") is True and "重复点击" in r3.get("why", ""), r3
        assert len(calls) == before

        # 旧卡片 / 已结束任务：即使来自正确私聊也不能再触发 DSH 提交。
        dlq.set_status("job_uuid:job-done", "done", result="已完成")
        authorize.resume = lambda j, scope, note: (_ for _ in ()).throw(AssertionError("不应 resume"))
        r4 = authorize.handle(ev("job-done"))
        assert r4.get("ok") is False and "不是等待授权" in r4.get("why", ""), r4
        # 超时兜底同样不能覆盖已结束任务的结果，只清掉残留 pending 文件。
        authorize.feishu_card.register_pending("job-done", "om_old", 60)
        expired = authorize.expire({"job": "job-done", "message_id": "om_old", "deadline": 0})
        assert expired.get("skipped") is True, expired
        assert dlq._load_status()["job_uuid:job-done"]["status"] == "done"
        assert dlq._load_status()["job_uuid:job-done"].get("result") == "已完成"
        assert not (authorize.feishu_card.PENDING_DIR / "job-done.json").exists()
        dlq.set_status("job_uuid:job-missing2", "dispatched", session_id="sid-x")
        r5 = authorize.handle(ev("job-missing2"))
        assert r5.get("ok") is False and "不是等待授权" in r5.get("why", ""), r5

        # 有界运行参数真的生效。
        assert authorize._parse_duration("60s") == 60
        assert authorize._parse_duration("10m") == 600
        assert authorize._parse_duration("12h") == 43200
        assert authorize._parse_duration("0") == 0
        try:
            authorize._parse_duration("abc")
        except ValueError:
            pass
        else:
            raise AssertionError("非法时长应报错")

        evdir = authorize.STATE / "card_events"
        evdir.mkdir(parents=True, exist_ok=True)
        (evdir / "001-test.json").write_text('{"type":"card.action.trigger"}', encoding="utf-8")
        seen = []
        old_process = authorize._process_file
        authorize._process_file = lambda p, dry=False: (seen.append(p.name) or {"ok": True, "dry": True})
        try:
            t0 = time.monotonic()
            assert authorize.consume(max_events=1, timeout_seconds=30) == 0
            assert seen == ["001-test.json"] and time.monotonic() - t0 < 5, (seen, time.monotonic() - t0)
            t1 = time.monotonic()
            assert authorize.consume(max_events=0, timeout_seconds=0.25) == 0
            elapsed = time.monotonic() - t1
            assert 0.15 <= elapsed < 3.0, elapsed
        finally:
            authorize._process_file = old_process

        print("PASS: authorize retries after failed resume, rejects non-waiting_auth cards,"
              " and honors --max-events/--timeout")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""skip_apps：轮询入口先过滤，跳过应用不入队、不写台账 outbox（也不补写已排队行）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="skip-apps-test-") as tmp:
        os.environ.update({
            "YINGDAO_SELFHEAL_HOME": tmp,
            "MONITOR_ACCOUNTS": "bot@example.com",
            "PYTHONUTF8": "1",
        })
        rt = Path(tmp)
        (rt / "skip_apps.txt").write_text(
            "# 跳过名单\n跳过的应用 | app-eeeeeeee\n\n", encoding="utf-8-sig")
        sys.path.insert(0, str(SCRIPTS))
        import dlq
        import error_ledger
        import monitor
        import watch

        now = time.strftime("%Y-%m-%d %H:%M:%S")
        def job(uuid: str, app: str) -> dict:
            return {
                "robotName": app, "robotUuid": "app-" + uuid[:8], "jobUuid": uuid,
                "remark": "在【主流程】中第1行：出错：测试", "robotClientName": "bot@example.com",
                "triggerTime": now, "updateTime": now,
            }
        skipped_job = job("eeeeeeee-0000-0000-0000-000000000001", "跳过的应用")
        normal_job = job("ffffffff-0000-0000-0000-000000000002", "正常应用")

        class FakeClient:
            def list_error_jobs(self, begin, end, statuses):
                return [skipped_job, normal_job]
        monitor.my_accounts = lambda: ["bot@example.com"]
        monitor.make_client = lambda: FakeClient()

        r = watch.poll_scheduler_failures(0)
        print("poll result:", r)
        assert r.get("ok") is True and r.get("new") == 1 and r.get("ignored") == 1, r
        # 跳过应用：本地状态、队列、ledger 都没有它
        pending = dlq.pending()
        assert [e.get("robot_name") for e in pending] == ["正常应用"], pending
        statuses = dlq._load_status()
        assert not any(v.get("robot_name") == "跳过的应用" for v in statuses.values())
        queued = [json.loads(l) for l in dlq.QUEUE.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert [e.get("robot_name") for e in queued] == ["正常应用"]
        led = error_ledger.load_ledger()
        led_jobs = list((led.get("jobs") or {}).values())
        assert len(led_jobs) == 1 and led_jobs[0].get("app") == "正常应用", led_jobs
        # outbox 只有正常应用的一行（跳过应用没有任何开单行）
        outbox_rows = [json.loads(l).get("row") for l in error_ledger.OUTBOX.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(outbox_rows) == 1 and outbox_rows[0][3] == "正常应用", outbox_rows

        # 即使跳过是在 outbox 落盘之后才设置的：flush 时也必须丢弃该应用的行，不写进飞书表格。
        info = {"day": "2026-12-18", "time": now, "app": "跳过的应用", "account": "bot@example.com",
                "job_uuid": "eeeeeeee-late-row", "app_id": "app-eeeeeeee", "flow": "主流程",
                "line": 1, "detail": "late"}
        error_ledger.add_outbox([error_ledger.make_row(info, 99, True, "不应写入")])
        fr = error_ledger.flush_outbox()
        print("flush:", fr)
        assert fr.get("ignored") == 1 and fr.get("written") == 0
        left = [json.loads(l).get("row") for l in error_ledger.OUTBOX.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert all(row[3] != "跳过的应用" for row in left), left
        assert any(row[3] == "正常应用" for row in left), left

        # 已入队后才被用户加入跳过名单：标 skipped 清出队头，但不再把“已跳过”同步进台账。
        normal_key = pending[0]["key"]
        before = json.loads(json.dumps(led))
        dlq.set_status(normal_key, "skipped", note="later skip", mark_ledger=False)
        after = error_ledger.load_ledger()
        assert after == before, "mark_ledger=False 不应改动台账"
        assert dlq.pending() == []
    print("\nPASS: skip_apps filtered before enqueue/ledger; late outbox rows dropped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

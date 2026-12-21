"""skip_apps：推荐按 robotUuid 精确跳过，兼容旧应用名写法，重名旧规则给出警告。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="skip-apps-id-test-") as tmp:
        os.environ.update({
            "YINGDAO_SELFHEAL_HOME": tmp,
            "MONITOR_ACCOUNTS": "bot@example.com",
            "PYTHONUTF8": "1",
        })
        rt = Path(tmp)
        (rt / "skip_apps.txt").write_text(
            "# 推荐按 ID 跳过；旧式名称仅用于兼容\n"
            "同名应用 | <app-id-one>\n"
            "旧式应用\n",
            encoding="utf-8-sig",
        )
        sys.path.insert(0, str(SCRIPTS))
        import dlq
        import error_ledger
        import monitor
        import selfheal_runtime
        import watch

        rules = selfheal_runtime.load_skipped_apps()
        assert rules.matches("同名应用", "app-id-one"), "带尖括号的 ID 规则应命中"
        assert not rules.matches("同名应用", "app-id-two"), "同名但 ID 不同不能跳过"
        assert not rules.matches("同名应用", ""), "ID 规则不能退化成按名称匹配"
        assert rules.matches("旧式应用", "other-id"), "旧式纯名称规则仍兼容"

        now = time.strftime("%Y-%m-%d %H:%M:%S")
        def job(uuid: str, app: str, app_id: str) -> dict:
            return {
                "robotName": app, "robotUuid": app_id, "jobUuid": uuid,
                "remark": "在【主流程】中第1行：出错：测试", "robotClientName": "bot@example.com",
                "triggerTime": now, "updateTime": now,
            }
        jobs = [
            job("11111111-0000-0000-0000-000000000001", "同名应用", "app-id-one"),
            job("22222222-0000-0000-0000-000000000002", "同名应用", "app-id-two"),
            job("33333333-0000-0000-0000-000000000003", "旧式应用", "app-id-three"),
            job("44444444-0000-0000-0000-000000000004", "旧式应用", "app-id-four"),
            job("55555555-0000-0000-0000-000000000005", "正常应用", "app-id-five"),
        ]

        collisions = rules.legacy_name_collisions(
            (j["robotName"], j["robotUuid"]) for j in jobs)
        assert collisions == {"旧式应用": ("app-id-four", "app-id-three")}, collisions

        class FakeClient:
            def list_error_jobs(self, begin, end, statuses):
                return jobs
        monitor.my_accounts = lambda: ["bot@example.com"]
        monitor.make_client = lambda: FakeClient()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            r = watch.poll_scheduler_failures(0)
        out = buf.getvalue()
        assert r.get("ok") is True and r.get("new") == 2 and r.get("ignored") == 3, r
        assert "旧式应用" in out and "多个应用 ID" in out, out

        pending = dlq.pending()
        assert [(e.get("robot_name"), e.get("robot_uuid")) for e in pending] == [
            ("同名应用", "app-id-two"), ("正常应用", "app-id-five")], pending
        led = error_ledger.load_ledger()
        assert led["jobs"]["55555555-0000-0000-0000-000000000005"]["app_id"] == "app-id-five", led

        # outbox flush 也必须按 ID 过滤：同名但 ID 不同的行不能漏掉。
        info = {"day": "2026-12-21", "time": now, "app": "同名应用", "account": "bot@example.com",
                "job_uuid": "late-row", "app_id": "app-id-one", "flow": "主流程",
                "line": 1, "detail": "late"}
        error_ledger.add_outbox([error_ledger.make_row(info, 99, True, "不应写入")])
        fr = error_ledger.flush_outbox()
        assert fr.get("ignored") == 1 and fr.get("written") == 0, fr
        left = [json.loads(l).get("row") for l in error_ledger.OUTBOX.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert all(row[7] != "app-id-one" for row in left), left

        print("PASS: skip_apps supports stable robotUuid rules, legacy names, and duplicate-name warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

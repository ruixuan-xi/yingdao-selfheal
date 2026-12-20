"""跨进程状态锁回归：两个独立进程同时改 dlq / error_ledger 时不能丢更新。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def spawn(code: str, *args: str, env: dict) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-B", "-c", code, *args], cwd=str(SCRIPTS),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")


def finish(p: subprocess.Popen) -> None:
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, (p.returncode, out[-800:], err[-1200:])


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="state-lock-test-") as tmp:
        tmp_p = Path(tmp)
        env = os.environ.copy()
        env.update({"YINGDAO_SELFHEAL_HOME": tmp, "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        sys.path.insert(0, str(SCRIPTS))
        from selfheal_runtime import file_lock

        # 1) 文件锁真的会阻塞另一个进程，而不是只锁当前线程。
        target, log = tmp_p / "lock-target.txt", tmp_p / "order.log"
        holder_code = (
            "import sys,time,pathlib\n"
            "sys.path.insert(0, sys.argv[3])\n"
            "from selfheal_runtime import file_lock\n"
            "with file_lock(sys.argv[1]):\n"
            "    open(sys.argv[2],'a',encoding='utf-8').write('child-start\\n')\n"
            "    time.sleep(0.8)\n"
            "    open(sys.argv[2],'a',encoding='utf-8').write('child-end\\n')\n"
        )
        child = spawn(holder_code, str(target), str(log), str(SCRIPTS), env=env)
        deadline = time.time() + 10
        while time.time() < deadline and not (log.exists() and "child-start" in log.read_text(encoding="utf-8")):
            time.sleep(0.02)
        assert log.exists() and "child-start" in log.read_text(encoding="utf-8")
        started = time.time()
        with file_lock(target):
            elapsed = time.time() - started
            assert elapsed >= 0.5, elapsed
            with log.open("a", encoding="utf-8") as f:
                f.write("parent-acquired\n")
            # 同线程可重入，不会自己卡死。
            with file_lock(target):
                pass
        finish(child)
        order = log.read_text(encoding="utf-8").splitlines()
        assert order == ["child-start", "child-end", "parent-acquired"], order

        # 2) 两个进程各写 40 条不同的 repair_status：跨进程锁下全部保留。
        dlq_code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[3])\n"
            "import dlq\n"
            "prefix = sys.argv[1]\n"
            "for i in range(40):\n"
            "    dlq.set_status('job_uuid:%s-%02d' % (prefix, i), 'pending', note='x')\n"
        )
        p1 = spawn(dlq_code, "a", str(tmp_p), str(SCRIPTS), env=env)
        p2 = spawn(dlq_code, "b", str(tmp_p), str(SCRIPTS), env=env)
        finish(p1); finish(p2)
        status_path = tmp_p / "state" / "repair_status.json"
        data = json.loads(status_path.read_text(encoding="utf-8"))
        assert len(data) == 80, len(data)
        assert all(f"job_uuid:{p}-{i:02d}" in data for p in "ab" for i in range(40))

        # 3) 两个进程同时改 error_ledger 的不同 job：两边的标记都不能被覆盖。
        led_path = tmp_p / "state" / "error_ledger.json"
        jobs = {f"{p}{i:02d}": {"seq": i + 1, "day": "2026-12-20"}
                for p in "ab" for i in range(40)}
        led_path.write_text(json.dumps({"version": 1, "next_seq": 1, "days": {}, "jobs": jobs},
                                       ensure_ascii=False), encoding="utf-8")
        led_code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[2])\n"
            "import error_ledger\n"
            "prefix = sys.argv[1]\n"
            "for i in range(40):\n"
            "    error_ledger.mark_feishu_dispatch('%s%02d' % (prefix, i), 'om_%s_%02d' % (prefix, i))\n"
        )
        p1 = spawn(led_code, "a", str(SCRIPTS), env=env)
        p2 = spawn(led_code, "b", str(SCRIPTS), env=env)
        finish(p1); finish(p2)
        led = json.loads(led_path.read_text(encoding="utf-8"))
        assert all(led["jobs"][f"{p}{i:02d}"].get("dispatch_via") == "feishu"
                   for p in "ab" for i in range(40)), "ledger updates were lost"

        # 4) outbox 崩溃恢复：遗留的 .flushing 行应被收回 outbox，不丢单。
        import error_ledger
        orphan = error_ledger.STATE / "error_sheet_outbox.99999.flushing"
        row = error_ledger.make_row(
            {"day": "2026-12-20", "time": "2026-12-20 10:00:00", "app": "应用", "account": "a",
             "job_uuid": "job-orphan", "app_id": "app", "flow": "主流程", "line": 1, "detail": "e"},
            1, True, "test")
        orphan.write_text(json.dumps({"row": row}, ensure_ascii=False) + "\n", encoding="utf-8")
        # 直接调用 flush（无 sheet 配置时失败也应把行放回 OUTBOX）
        error_ledger.flush_outbox()
        assert not orphan.exists()
        out_lines = [json.loads(x).get("row") for x in error_ledger.OUTBOX.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert any(r and len(r) > 6 and r[6] == "job-orphan" for r in out_lines), out_lines

        print("PASS: cross-process locks serialize state writes; ledger/queue updates not lost;"
              " orphaned outbox rows recovered")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

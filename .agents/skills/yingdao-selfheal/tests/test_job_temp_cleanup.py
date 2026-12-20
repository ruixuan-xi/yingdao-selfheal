"""自愈任务临时目录：运行中保留，done/failed/skipped 终态自动删除且不影响别任务。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="selfheal-jobtmp-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        sys.path.insert(0, str(SCRIPTS))
        import dlq
        import selfheal_runtime as rt

        job = "abcd1234-1111-2222-3333-444444444444"
        other = "beef5678-1111-2222-3333-444444444444"
        p = rt.ensure_job_temp_dir(job)
        (p / "cloud_inputs.json").write_text("{}", encoding="utf-8")
        (p / "info.err").write_text("", encoding="utf-8")
        q = rt.ensure_job_temp_dir(other)
        (q / "work.txt").write_text("keep", encoding="utf-8")
        print("job temp:", p)
        assert p.is_dir() and str(p).startswith(str(Path(tmp) / "state" / "job_tmp"))

        # 非终态不清理
        dlq.set_status("job_uuid:" + job, "dispatched", job_uuid=job)
        assert p.is_dir() and (p / "cloud_inputs.json").exists()

        # done 到终态后自动清理该任务目录，别的任务不受影响
        dlq.set_status("job_uuid:" + job, "done", job_uuid=job)
        assert not p.exists(), "done 后临时目录应自动清理"
        assert q.exists() and (q / "work.txt").read_text(encoding="utf-8") == "keep"

        # failed/skipped 同样清；不存在的目录不报错
        dlq.set_status("job_uuid:" + other, "failed", job_uuid=other)
        assert not q.exists()
        empt = rt.ensure_job_temp_dir("deadbeef-0000-0000-0000-000000000000")
        dlq.set_status("job_uuid:deadbeef-0000-0000-0000-000000000000", "skipped",
                       job_uuid="deadbeef-0000-0000-0000-000000000000")
        assert not empt.exists()
        assert dlq.set_status is not None
        print("PASS: job temporary directory is auto-removed on terminal status only")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

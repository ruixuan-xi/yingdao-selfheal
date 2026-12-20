"""pytest 可自动发现的入口：真正运行的是同目录 run_all.py 里的全部回归脚本。

没有 pytest 时也可以直接 `python tests/test_suite_entry.py` 或 `python tests/run_all.py`。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _run_suite() -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", str(HERE / "run_all.py")],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=600)


def test_skill_suite() -> None:
    proc = _run_suite()
    assert proc.returncode == 0, (proc.stdout[-2000:] + "\n" + proc.stderr[-2000:])


if __name__ == "__main__":
    result = _run_suite()
    print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    raise SystemExit(result.returncode)

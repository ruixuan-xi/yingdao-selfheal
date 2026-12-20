#!/usr/bin/env python
"""运行本 skill 的全部 Python 回归脚本；每个脚本用独立临时运行目录。

用法：python .agents/skills/yingdao-selfheal/tests/run_all.py
CI 也可以直接调用：python tests/run_all.py（返回码 0 才算全绿）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent


def main() -> int:
    tests = sorted(p for p in HERE.glob("test_*.py")
                   if p.name not in ("test_suite_entry.py",))
    failed: list[str] = []
    for test in tests:
        with tempfile.TemporaryDirectory(prefix="ysh-test-") as tmp:
            env = os.environ.copy()
            env.update({
                "YINGDAO_SELFHEAL_HOME": tmp,
                "DSH_HOME": str(Path(tmp) / ".dsh"),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            })
            t0 = time.time()
            try:
                proc = subprocess.run([sys.executable, "-B", str(test)], cwd=str(SKILL),
                                      env=env, capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=180)
            except subprocess.TimeoutExpired:
                print(f"TIMEOUT {test.name}")
                failed.append(test.name)
                continue
            ok = proc.returncode == 0
            print(f"{'PASS' if ok else 'FAIL'} {test.name} ({time.time() - t0:.1f}s)")
            if not ok:
                failed.append(test.name)
                sys.stderr.write((proc.stdout + proc.stderr)[-2000:] + "\n")
    print(f"python regression scripts: {len(tests) - len(failed)}/{len(tests)} passed")
    if failed:
        print("failed: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

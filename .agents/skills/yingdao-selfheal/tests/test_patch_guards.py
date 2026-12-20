"""补丁脚本回归：网关改名保 LF；飞书 race/steer 必须按顺序应用、倒序回滚。"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FEISHU = ROOT / "setup" / "patches" / "feishu-plugin"
BASE = FEISHU / "baselines" / "v1.16.1-local-progress"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_main(mod, argv: list[str]) -> tuple[int, str]:
    old = sys.argv
    out, err = io.StringIO(), io.StringIO()
    try:
        sys.argv = [str(argv[0]), *argv[1:]]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = mod.main()
    finally:
        sys.argv = old
    return rc, out.getvalue() + err.getvalue()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="patch-guards-test-") as tmp:
        t = Path(tmp)
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        race = load("race_guard", FEISHU / "feishu_notify_race_patch.py")
        steer = load("steer_guard", FEISHU / "feishu_progress_steer_patch.py")
        before = (BASE / "notify.before-race-fix.js").read_text(encoding="utf-8")
        after_race = (BASE / "notify.after-race-fix.js").read_text(encoding="utf-8")
        after_steer = (BASE / "notify.after-steer-fix.js").read_text(encoding="utf-8")

        # 纯基线：race → steer 顺序可逐字节复现两个基线。
        assert race.patch_text(before) == after_race
        assert steer.patch_text(after_race) == after_steer
        assert race.is_patched(after_race) and not steer.is_patched(after_race)
        assert race.is_patched(after_steer) and steer.is_patched(after_steer)

        # 直接回滚 race（steer 还在）必须拒绝，不能生成 steer 仍报“已打补丁”的混合状态。
        mixed = None
        try:
            mixed = race.unpatch_text(after_steer)
        except ValueError as exc:
            assert "steer" in str(exc) and "先运行" in str(exc), exc
        else:
            raise AssertionError("race 单独回滚应拒绝，实际返回了混合状态")
        assert mixed is None

        # 跳过 race 前置直接打 steer 必须拒绝。
        try:
            steer.patch_text(before)
        except ValueError as exc:
            assert "前置" in str(exc), exc
        else:
            raise AssertionError("缺 race 前置时不应允许应用 steer")

        # 倒序回滚：steer 还原回 after-race，race 再还原回 before。
        assert steer.unpatch_text(after_steer) == after_race
        assert race.unpatch_text(after_race) == before

        # CLI 层也要退出 2 且不改文件。
        bad_path = t / "notify.hybrid.js"
        bad_path.write_text(after_steer, encoding="utf-8", newline="")
        before_bytes = bad_path.read_bytes()
        rc, out = run_main(race, ["feishu_notify_race_patch.py", "--file", str(bad_path), "--revert"])
        assert rc == 2 and bad_path.read_bytes() == before_bytes, (rc, out)
        assert "先运行 feishu_progress_steer_patch.py --revert" in out, out

        no_race = t / "notify.no-race.js"
        no_race.write_text(before, encoding="utf-8", newline="")
        no_race_bytes = no_race.read_bytes()
        rc, out = run_main(steer, ["feishu_progress_steer_patch.py", "--file", str(no_race), "--apply"])
        assert rc == 2 and no_race.read_bytes() == no_race_bytes, (rc, out)
        assert "前置" in out, out

        # 正常倒序 CLI：steer --revert → race --revert 全部成功。
        ok_path = t / "notify.patched.js"
        ok_path.write_text(after_steer, encoding="utf-8", newline="")
        rc, out = run_main(steer, ["feishu_progress_steer_patch.py", "--file", str(ok_path), "--revert"])
        assert rc == 0 and ok_path.read_text(encoding="utf-8") == after_race, (rc, out)
        rc, out = run_main(race, ["feishu_notify_race_patch.py", "--file", str(ok_path), "--revert"])
        assert rc == 0 and ok_path.read_text(encoding="utf-8") == before, (rc, out)

        # 网关改名脚本：apply/revert 保留原文件 LF 字节，不再改成 CRLF。
        gw = load("gateway_rename_guard",
                  ROOT / "setup" / "patches" / "dsh-api-gateway" / "gateway_session_rename.py")
        host = t / "host.js"
        original = "// header\n" + gw.ANCHOR + "// tail\n"
        assert b"\r\n" not in original.encode("utf-8")
        host.write_bytes(original.encode("utf-8"))
        gw.HOST = host
        assert gw.apply_patch() == 0
        applied = host.read_bytes()
        assert b"\r\n" not in applied and gw.MARKER.encode() in applied
        assert applied.decode("utf-8").startswith("// header\n" + gw.ANCHOR)
        assert gw.revert() == 0
        assert host.read_bytes() == original.encode("utf-8")

        print("PASS: gateway rename preserves LF bytes; Feishu race/steer require order,"
              " refuse unsafe revert/apply, and unwind in reverse")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

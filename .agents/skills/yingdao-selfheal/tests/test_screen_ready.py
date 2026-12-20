"""锁屏自动解锁 helper：配置读取、调用参数与失败处理（mock PowerShell）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="screen-ready-test-") as tmp:
        rt = Path(tmp)
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        os.environ.pop("SCREEN_UNLOCK_YINGDAO_APP_UUID", None)
        (rt / ".env").write_text(
            "SCREEN_UNLOCK_YINGDAO_APP_UUID=from-dotenv\nDSH_API_KEY=keep\n", encoding="utf-8")
        sys.path.insert(0, str(SCRIPTS))
        import screen_ready

        assert screen_ready.SCRIPT.is_file(), screen_ready.SCRIPT
        assert screen_ready.configured_app_id() == "from-dotenv"
        os.environ["SCREEN_UNLOCK_YINGDAO_APP_UUID"] = "from-env"
        assert screen_ready.configured_app_id() == "from-env"
        os.environ.pop("SCREEN_UNLOCK_YINGDAO_APP_UUID")

        calls = []

        def fake_ok(cmd, **kwargs):
            calls.append(cmd)
            body = {
                "ready": True, "unlockAppRan": True,
                "summary": "已调用「屏幕解锁」应用，屏幕已亮且未锁屏",
            }
            return SimpleNamespace(returncode=0, stdout=json.dumps(body, ensure_ascii=False), stderr="")
        original = screen_ready.subprocess.run
        original_quick = screen_ready.quick_screen_status
        try:
            # Fast path: unlocked + display on → no PowerShell spawned at all.
            st = screen_ready.quick_screen_status()
            assert isinstance(st, dict) and isinstance(st.get("ready"), bool)
            assert st.get("state") in ("unlocked", "locked", "display_off", "unknown")
            screen_ready.quick_screen_status = lambda: {
                "ready": True, "state": "unlocked", "display": "on", "process": "explorer.exe",
            }
            def forbidden(cmd, **kwargs):
                raise AssertionError("fast path must not launch PowerShell")
            screen_ready.subprocess.run = forbidden
            fast = screen_ready.ensure_screen_ready(timeout_seconds=12)
            assert fast["ok"] is True and fast["changed"] is False and fast["fast_path"] is True, fast

            # Locked/unknown → fall through to the full PowerShell script.
            screen_ready.quick_screen_status = lambda: {"ready": False, "state": "locked", "process": "LockApp.exe"}
            screen_ready.subprocess.run = fake_ok
            res = screen_ready.ensure_screen_ready(timeout_seconds=12)
            assert res["ok"] is True and res["changed"] is True and res["fast_path"] is False, res
            cmd = calls[0]
            assert "-Json" in cmd and "-TimeoutSeconds" in cmd and "12" in cmd
            assert "-AppId" in cmd and cmd[cmd.index("-AppId") + 1] == "from-dotenv"
            assert str(screen_ready.SCRIPT) in cmd

            def fake_unlocked(cmd, **kwargs):
                assert "-AppId" not in cmd, "no AppId env should omit -AppId (script checks whether locked first)"
                body = {"ready": True, "unlockAppRan": False, "summary": "屏幕已亮且未锁屏，无需运行解锁应用"}
                return SimpleNamespace(returncode=0, stdout=json.dumps(body, ensure_ascii=False), stderr="")
            os.environ["SCREEN_UNLOCK_YINGDAO_APP_UUID"] = ""
            (rt / ".env").write_text("SCREEN_UNLOCK_YINGDAO_APP_UUID=\n", encoding="utf-8")
            screen_ready.subprocess.run = fake_unlocked
            res2 = screen_ready.ensure_screen_ready(timeout_seconds=5)
            assert res2["ok"] is True and res2["changed"] is False

            def fake_fail(cmd, **kwargs):
                body = {"ready": False, "summary": "电脑已锁屏，但未配置 SCREEN_UNLOCK_YINGDAO_APP_UUID，无法自动解锁"}
                return SimpleNamespace(returncode=1, stdout=json.dumps(body, ensure_ascii=False), stderr="")
            screen_ready.subprocess.run = fake_fail
            res3 = screen_ready.ensure_screen_ready(timeout_seconds=5)
            assert res3["ok"] is False and "SCREEN_UNLOCK_YINGDAO_APP_UUID" in res3["error"], res3
        finally:
            screen_ready.subprocess.run = original
            screen_ready.quick_screen_status = original_quick

        # dispatch layer converts failure into a clear pre-dispatch error, success into empty string.
        import dispatch
        original_guard = dispatch.screen_ready.ensure_screen_ready
        try:
            dispatch.screen_ready.ensure_screen_ready = lambda timeout_seconds=90: {"ok": False, "error": "屏幕锁定"}
            assert "锁屏自动解锁失败" in dispatch._screen_guard_or_error()
            dispatch.screen_ready.ensure_screen_ready = lambda timeout_seconds=90: {"ok": True, "changed": False}
            assert dispatch._screen_guard_or_error() == ""
        finally:
            dispatch.screen_ready.ensure_screen_ready = original_guard

        print("PASS: screen unlock config read, script invocation, failure guard")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

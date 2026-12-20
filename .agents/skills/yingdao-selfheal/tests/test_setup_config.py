"""安装/自检回归：WorkOS 必填校验、纯 WorkOS 初始化不依赖飞书插件、bat 换行正确。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="setup-config-test-") as tmp:
        rt = Path(tmp)
        home = rt / "runtime"
        home.mkdir()
        root = rt / "RPA Workspace"
        dsh_home = rt / "dsh_home"
        os.environ["YINGDAO_SELFHEAL_HOME"] = str(home)
        os.environ["DSH_HOME"] = str(dsh_home)
        for k in ("DISPATCH_BACKEND", "RPA_WORKSPACE_PATH", "DSH_WORKSPACE_ID", "AUTO_DISPATCH",
                  "WORKOS_CHAT_ID", "WORKOS_BRIDGE_TOKEN", "BRIDGE_PUBLIC_URL", "BRIDGE_TOKEN",
                  "WORKOS_BOT_FEISHU_APP_ID", "WORKOS_BOT_FEISHU_APP_SECRET", "TUNNEL_ENABLED",
                  "TUNNEL_SSH_HOST"):
            os.environ.pop(k, None)
        env_file = home / ".env"
        env_file.write_text("DISPATCH_BACKEND=workos\nDSH_API_KEY=test-key\n"
                            "RPA_WORKSPACE_PATH=\nDSH_WORKSPACE_ID=\n", encoding="utf-8")
        sys.path.insert(0, str(SCRIPTS))
        import check_env
        import install
        import workspace_config as wc
        import workspace_setup as ws

        # ---------- check_env：WorkOS 配置缺项必须 FAIL，不能假绿 ----------
        def run_check(vals):
            check_env.results.clear()
            old = {k: os.environ.pop(k, None) for k in list(vals) if k != "DISPATCH_BACKEND"}
            try:
                check_env.check_dispatch(vals)
                return list(check_env.results)
            finally:
                for k, v in old.items():
                    if v is not None:
                        os.environ[k] = v

        bad = run_check({"DISPATCH_BACKEND": "workos", "DSH_API_KEY": "k", "DSH_WORKSPACE_ID": "ws"})
        assert any(lvl == check_env.BAD for lvl, _item, _note in bad), bad
        note = "\n".join(n for lvl, _item, n in bad if lvl == check_env.BAD)
        for key in ("WORKOS_CHAT_ID", "WORKOS_BRIDGE_TOKEN", "BRIDGE_PUBLIC_URL", "BRIDGE_TOKEN",
                    "WORKOS_BOT_FEISHU_APP_ID", "WORKOS_BOT_FEISHU_APP_SECRET", "TUNNEL_SSH_HOST"):
            assert key in note, (key, note)

        full = {"DISPATCH_BACKEND": "workos", "DSH_API_KEY": "k", "DSH_WORKSPACE_ID": "ws",
                "WORKOS_CHAT_ID": "oc_x", "WORKOS_BRIDGE_TOKEN": "wo", "BRIDGE_PUBLIC_URL": "https://x/rpa-bridge",
                "BRIDGE_TOKEN": "bt", "WORKOS_BOT_FEISHU_APP_ID": "cli_x",
                "WORKOS_BOT_FEISHU_APP_SECRET": "sec", "TUNNEL_SSH_HOST": "host"}
        res = run_check(full)
        assert not any(lvl == check_env.BAD for lvl, _i, _n in res), res
        assert any("WorkOS" in item for _l, item, _n in res)
        no_tunnel = dict(full, TUNNEL_ENABLED="0")
        no_tunnel.pop("TUNNEL_SSH_HOST")
        res = run_check(no_tunnel)
        assert not any(lvl == check_env.BAD for lvl, _i, _n in res), res
        no_bot = dict(full); no_bot.pop("WORKOS_BOT_FEISHU_APP_SECRET")
        res = run_check(no_bot)
        assert any(lvl == check_env.BAD and "WORKOS_BOT_FEISHU_APP_SECRET" in n for lvl, _i, n in res), res

        # ---------- workspace_setup：纯 WorkOS 没有飞书插件也能完成初始化 ----------
        calls = []
        old_ensure = wc.ensure_dsh_workspace
        old_sync = wc.sync_feishu_session_cwd
        old_argv = sys.argv
        wc.ensure_dsh_workspace = lambda p, name=None: (
            calls.append(("ensure", str(p))) or {"id": "ws-workos-only", "name": "rpa", "path": p.as_posix()})
        def forbidden_sync(*a, **k):
            raise AssertionError("纯 WorkOS 没有飞书插件时不应同步 sessionCwd")
        try:
            sys.argv = ["workspace_setup.py", "--path", str(root)]
            out = io.StringIO()
            # WorkOS 没有 feishu state 文件：不应读取/同步插件。
            wc.sync_feishu_session_cwd = forbidden_sync
            with contextlib.redirect_stdout(out):
                rc = ws.main()
            assert rc == 0, (rc, out.getvalue())
            assert calls and calls[0][0] == "ensure"
            text = env_file.read_text(encoding="utf-8")
            assert "DISPATCH_BACKEND=workos" in text and "DSH_API_KEY=test-key" in text
            assert "DSH_WORKSPACE_ID=ws-workos-only" in text and f"RPA_WORKSPACE_PATH={root.resolve().as_posix()}" in text
            assert not (dsh_home / "feishu-im" / "state.json").exists()

            # 本地飞书模式仍然要求插件已存在（保持原来的硬校验）。
            env_file.write_text("DISPATCH_BACKEND=local_feishu\nDSH_API_KEY=test-key\n"
                                "RPA_WORKSPACE_PATH=\nDSH_WORKSPACE_ID=\n", encoding="utf-8")
            calls.clear()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc2 = ws.main()
            assert rc2 == 1 and not calls, (rc2, calls, out.getvalue())
            assert "找不到 DSH 飞书插件配置" in out.getvalue(), out.getvalue()
        finally:
            sys.argv = old_argv
            wc.ensure_dsh_workspace = old_ensure
            wc.sync_feishu_session_cwd = old_sync

        # ---------- install.make_bat：只用真正的 CRLF，不能出现 \r\r\n ----------
        bat = install.make_bat()
        raw = bat.read_bytes()
        assert b"chcp 65001 >nul\r\n" in raw, raw[:200]
        assert b"\r\r\n" not in raw, raw[:300]
        assert raw.count(b"\r\n") == raw.count(b"\n") and raw.count(b"\r\n") >= 4

        # ---------- dsh_client：只有 api_key 时不该因 admin gateway-config 缺失而崩 ----------
        import dsh_client
        api_dir = dsh_home / ".dsh-api"
        api_dir.mkdir(parents=True, exist_ok=True)
        (api_dir / "endpoint.json").write_text(json.dumps({
            "enabled": True, "baseUrl": "http://127.0.0.1:9", "controlPrefix": "/api/dsh/_gw",
        }), encoding="utf-8")
        client = dsh_client.DshClient(api_key="user-key")  # gateway-config.json 不存在
        assert client.base == "http://127.0.0.1:9" and client.key == "user-key"
        try:
            _ = client.admin
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("只有真正访问 admin 时才应读取 admin token")

        # ---------- check_dsh_env：AUTO_DISPATCH=0、无 Webhook 时不应因 DSH 缺失 FAIL ----------
        off_home = rt / "offhome"; off_home.mkdir()
        (off_home / ".env").write_text(
            "YINGDAO_ACCESS_KEY_ID=test\nYINGDAO_ACCESS_KEY_SECRET=test\nAUTO_DISPATCH=0\n",
            encoding="utf-8")
        fake_bin = rt / "bin"; fake_bin.mkdir()
        fake_cli = fake_bin / "xbot-cli.cmd"; fake_cli.write_text("@echo off\n", encoding="utf-8")
        sub_env = os.environ.copy()
        sub_env.update({
            "YINGDAO_SELFHEAL_HOME": str(off_home), "DSH_HOME": str(rt / "no-dsh"),
            "USERPROFILE": str(rt / "profile"), "HOME": str(rt / "profile"),
            "LOCALAPPDATA": str(rt / "localappdata"), "APPDATA": str(rt / "appdata"),
            "XBOT_CLI": str(fake_cli), "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        })
        proc = subprocess.run([sys.executable, "-B", str(SCRIPTS.parent / "checks" / "check_dsh_env.py")],
                              env=sub_env, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60)
        assert proc.returncode == 0, (proc.returncode, proc.stdout[-1500:], proc.stderr[-500:])
        assert "FAIL 0" in proc.stdout and "必填配置缺失" not in proc.stdout, proc.stdout[-800:]

        print("PASS: check_env WorkOS validation, WorkOS-only workspace setup, CRLF bat,"
              " lazy admin-token, and AUTO_DISPATCH=0 self-check")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

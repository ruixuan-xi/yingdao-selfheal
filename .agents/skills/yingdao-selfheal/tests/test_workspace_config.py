"""RPA_WORKSPACE_PATH 单一真源：路径校验、env 更新、插件目录同步与运行时硬校验。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def expect_error(fn, text: str):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        assert text in str(exc), (text, str(exc))
        return
    raise AssertionError("expected error containing: " + text)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="rpa-workspace-test-") as tmp:
        rt = Path(tmp)
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        os.environ["DSH_HOME"] = str(rt / "dsh_home")
        os.environ.pop("RPA_WORKSPACE_PATH", None)
        os.environ.pop("DSH_WORKSPACE_ID", None)
        os.environ.pop("DSH_API_KEY", None)
        sys.path.insert(0, str(SCRIPTS))
        import workspace_config as wc

        root = rt / "RPA Work"
        root.mkdir()
        envf = rt / ".env"
        envf.write_text(
            "# keep this comment\nDSH_API_KEY=secret-keep\nRPA_WORKSPACE_PATH=\n"
            "DSH_WORKSPACE_ID=old-id\nOTHER=value\n", encoding="utf-8")

        # .env update only touches requested keys and preserves credentials/comments.
        updated = wc.update_env_file({wc.PATH_KEY: root.as_posix(), wc.WORKSPACE_ID_KEY: "ws-new"}, envf)
        assert updated == sorted([wc.PATH_KEY, wc.WORKSPACE_ID_KEY])
        text = envf.read_text(encoding="utf-8")
        assert "# keep this comment" in text and "DSH_API_KEY=secret-keep" in text and "OTHER=value" in text
        assert f"RPA_WORKSPACE_PATH={root.as_posix()}\n" in text and "DSH_WORKSPACE_ID=ws-new\n" in text
        assert "DSH_WORKSPACE_ID=old-id" not in text

        # Path validation: absolute existing directory only.
        assert wc.validate_workspace_path(str(root)) == root.resolve()
        assert wc.same_path(str(root).replace("\\", "/"), root)
        expect_error(lambda: wc.validate_workspace_path(""), "RPA_WORKSPACE_PATH")
        expect_error(lambda: wc.validate_workspace_path("relative/path"), "绝对路径")
        expect_error(lambda: wc.validate_workspace_path(str(root / "missing")), "不存在")
        afile = rt / "a-file.txt"; afile.write_text("x", encoding="utf-8")
        expect_error(lambda: wc.validate_workspace_path(str(afile)), "不是目录")

        # Feishu plugin sessionCwd: read-only check then atomic sync + backup.
        state_path = Path(os.environ["DSH_HOME"]) / "feishu-im" / "state.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(json.dumps({
            "appSecret": "keep-secret", "sessionCwd": (rt / "wrong-dir").as_posix(),
            "workspaceTitle": "rpa", "updatedAt": 1,
        }), encoding="utf-8")
        st = wc.feishu_cwd_status(root, state_path)
        assert st["matches"] is False
        expect_error(lambda: wc.verify_feishu_session_cwd(root, state_path), "会话位置")
        res = wc.sync_feishu_session_cwd(root, state_path)
        assert res["changed"] is True and Path(res["backup"]).exists()
        data = json.loads(state_path.read_text(encoding="utf-8"))
        assert data["appSecret"] == "keep-secret" and data["workspaceTitle"] == "rpa"
        assert wc.same_path(data["sessionCwd"], root)
        assert wc.feishu_cwd_status(root, state_path)["matches"] is True
        assert wc.sync_feishu_session_cwd(root, state_path)["changed"] is False

        # DSH workspace id must resolve to exactly the configured path.
        class FakeClient:
            def __init__(self, rows):
                self.rows = rows
            def list_workspaces(self):
                return self.rows

        wsrow = {"id": "ws-good", "name": "rpa", "path": root.as_posix()}
        assert wc.verify_dsh_workspace(FakeClient([wsrow]), "ws-good", root)["id"] == "ws-good"
        expect_error(lambda: wc.verify_dsh_workspace(FakeClient([wsrow]), "ws-good", rt / "other"), "指向")
        expect_error(lambda: wc.verify_dsh_workspace(FakeClient([wsrow]), "ws-missing", root), "不存在")
        expect_error(lambda: wc.verify_dsh_workspace(FakeClient([wsrow]), "", root), "缺 DSH_WORKSPACE_ID")
        assert wc.find_workspace_by_path(FakeClient([wsrow]), str(root).replace("\\", "/"))["id"] == "ws-good"

        # Runtime hard guards: missing RPA_WORKSPACE_PATH fails before any network/Feishu send.
        envf.write_text("DSH_API_KEY=test-key\nDSH_WORKSPACE_ID=ws-good\nDISPATCH_BACKEND=workos\n",
                        encoding="utf-8")
        import dispatch
        import workos_relay
        r = dispatch._dispatch_via_feishu({}, "k", "t", "p", "app")
        assert r.get("ok") is False and "RPA_WORKSPACE_PATH" in r.get("error", ""), r
        expect_error(workos_relay._new_client, "RPA_WORKSPACE_PATH")

        # With a path configured but plugin sessionCwd mismatched, /new is stopped before sending.
        envf.write_text(
            f"DSH_API_KEY=test-key\nDSH_WORKSPACE_ID=ws-good\nDISPATCH_BACKEND=workos\n"
            f"RPA_WORKSPACE_PATH={root.as_posix()}\n", encoding="utf-8")
        state_path.write_text(json.dumps({"appSecret": "x", "sessionCwd": (rt / "wrong-dir").as_posix()}),
                              encoding="utf-8")
        r2 = dispatch._dispatch_via_feishu({}, "k", "t", "p", "app")
        assert r2.get("ok") is False and "会话位置" in r2.get("error", ""), r2

        # WorkOS path: _new_client rejects a workspace id that points elsewhere.
        os.environ["RPA_WORKSPACE_PATH"] = str(root)
        original_client = workos_relay.DshClient
        try:
            class WrongWsClient:
                def __init__(self, api_key=None):
                    self.api_key = api_key
                def list_workspaces(self):
                    return [{"id": "ws-good", "name": "other", "path": (rt / "other-workspace").as_posix()}]
            workos_relay.DshClient = WrongWsClient
            expect_error(workos_relay._new_client, "指向")
            class RightWsClient(WrongWsClient):
                def list_workspaces(self):
                    return [{"id": "ws-good", "name": "rpa", "path": root.as_posix()}]
            workos_relay.DshClient = RightWsClient
            client, wsid = workos_relay._new_client()
            assert wsid == "ws-good" and isinstance(client, RightWsClient)
        finally:
            workos_relay.DshClient = original_client

        print("PASS: workspace single-source config, plugin sync, DSH mapping and runtime guards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

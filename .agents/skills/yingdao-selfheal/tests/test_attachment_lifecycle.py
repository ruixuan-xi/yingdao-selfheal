"""附件生命周期：无效请求不下载；提交失败清理本次落盘文件。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="attachment-lifecycle-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        os.environ["DSH_HOME"] = str(Path(tmp) / ".dsh")
        sys.path.insert(0, str(SCRIPTS))
        import dlq
        import workos_attachments as wa
        import workos_chat
        import workos_relay as relay

        attachments = [{"url": "https://example.invalid/a.png", "filename": "a.png"}]

        # 过长追问不再静默截断，和闲聊路径一样明确报 bad_request。
        r = relay.followup_job("missing-job", "x" * 8001, None)
        assert r.get("ok") is False and r.get("error") == "bad_request" and "过长" in r.get("message", ""), r

        # followup_job：先校验 job 状态，无效 job 不应触发附件下载。
        relay._save_state({"version": 1, "jobs": {}})
        original_materialize = relay.materialize_attachments
        relay.materialize_attachments = lambda raw: (_ for _ in ()).throw(AssertionError("不应下载附件"))
        try:
            r = relay.followup_job("missing-job", "hi", attachments)
            assert r.get("ok") is False and r.get("error") == "not_submitted", r
        finally:
            relay.materialize_attachments = original_materialize

        # api_send：先校验 chat_id 存在，无效 chat 不应触发附件下载。
        workos_chat._save_state({"version": 1, "chats": {}})
        original_chat_materialize = workos_chat.materialize_attachments
        workos_chat.materialize_attachments = lambda raw: (_ for _ in ()).throw(AssertionError("不应下载附件"))
        try:
            r = workos_chat.api_send({"chat_id": "missing", "message": "hi", "attachments": attachments})
            assert r.get("ok") is False and r.get("error") == "not_found", r
        finally:
            workos_chat.materialize_attachments = original_chat_materialize

        # 下载后 DSH 不可用：api_new 必须清理本次 materialize 已经落盘的文件。
        wa.UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
        fake_file = wa.UPLOAD_ROOT / "fake-upload.bin"
        fake_file.write_bytes(b"x")
        rec = {"path": str(fake_file), "filename": "fake-upload.bin",
               "media_type": "application/octet-stream", "bytes": 1, "kind": "file"}
        workos_chat.materialize_attachments = lambda raw: [rec]
        old_new_client = relay._new_client
        relay._new_client = lambda: (_ for _ in ()).throw(RuntimeError("DSH down"))
        try:
            r = workos_chat.api_new({"message": "hi", "attachments": attachments})
            assert r.get("ok") is False and r.get("error") == "dsh_unavailable", r
            assert not fake_file.exists(), "DSH 不可用时已下载附件应被清理"
        finally:
            relay._new_client = old_new_client
            workos_chat.materialize_attachments = original_chat_materialize

        # 直接 add_outbox 不重要；确认没有残留文件。
        assert [p for p in wa.UPLOAD_ROOT.rglob("*") if p.is_file()] == []
        print("PASS: invalid followup/chat requests do not download attachments; failure paths clean up files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

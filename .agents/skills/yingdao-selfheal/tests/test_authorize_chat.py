"""授权卡片来源校验：固定私聊 chat_id 唯一确定操作人，不再需要 open_id 白名单。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="authorize-chat-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        (Path(tmp) / ".env").write_text("FEISHU_CHAT_ID=oc_fixed_private_chat\n", encoding="utf-8")
        sys.path.insert(0, str(SCRIPTS))
        import authorize
        import dlq
        # 授权按钮只接受仍处于 waiting_auth 的 job。
        dlq.set_status("job_uuid:job-1", "waiting_auth", result="")

        def ev(chat_id):
            return {
                "action_value": json.dumps({"job": "job-1", "scope": "continue"}),
                "chat_id": chat_id, "operator_id": "ou_any_private_chat_peer", "action_name": "btn_continue",
            }

        ok = authorize.handle(ev("oc_fixed_private_chat"), dry=True)
        assert ok.get("ok") is True, ok
        bad = authorize.handle(ev("oc_someone_else"), dry=True)
        assert bad.get("ok") is False and "私聊不匹配" in bad.get("why", ""), bad
        missing = authorize.handle(ev(""), dry=True)
        assert missing.get("ok") is False and "私聊不匹配" in missing.get("why", ""), missing

        # No FEISHU_CHAT_ID → cannot claim a fixed private-chat source.
        (Path(tmp) / ".env").write_text("FEISHU_CHAT_ID=\n", encoding="utf-8")
        no_chat = authorize.handle(ev("oc_fixed_private_chat"), dry=True)
        assert no_chat.get("ok") is False and "未配置 FEISHU_CHAT_ID" in no_chat.get("why", ""), no_chat

        print("PASS: authorization card accepts only the configured private chat (no operator allowlist needed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

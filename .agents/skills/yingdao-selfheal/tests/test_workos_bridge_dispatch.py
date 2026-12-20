"""WorkOS 模式的派发、watch 队列门、bridge 鉴权范围回归测试（隔离临时目录）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="workos-dispatch-test-") as tmp:
        rt = Path(tmp)
        (rt / ".env").write_text(
            "DSH_API_KEY=test-key\nDSH_WORKSPACE_ID=ws-test\n"
            "AUTO_DISPATCH=1\nDISPATCH_BACKEND=workos\nWORKOS_CHAT_ID=oc_test\n"
            "WORKOS_BRIDGE_TOKEN=wo-secret\n", encoding="utf-8")
        os.environ.update({
            "YINGDAO_SELFHEAL_HOME": tmp, "DISPATCH_BACKEND": "workos",
            "WORKOS_CHAT_ID": "oc_test", "WORKOS_BRIDGE_TOKEN": "wo-secret",
            "DSH_API_KEY": "test-key", "DSH_WORKSPACE_ID": "ws-test",
            "AUTO_DISPATCH": "1",
        })
        sys.path.insert(0, str(SCRIPTS))
        import bridge
        import dlq
        import dispatch
        import watch

        sent = []

        def fake_send(chat_id, text, idempotency_key=""):
            sent.append({"chat_id": chat_id, "text": text, "idem": idempotency_key})
            return True, {"message_id": f"om_test_{len(sent)}"}

        dispatch.send_feishu_user_text = fake_send
        dlq.resolve_app_id = lambda ev: "app-test"
        watch._flush_error_sheet = lambda: {"ok": True, "written": 0}
        watch.is_idle = lambda: (True, "test")

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        A = "aaaaaaaa-1111-0000-0000-000000000001"
        B = "bbbbbbbb-1111-0000-0000-000000000002"
        C = "cccccccc-1111-0000-0000-000000000003"

        def mk(uuid, app, sec):
            return {"robot_name": app, "robot_uuid": "app-" + uuid[:8], "job_uuid": uuid,
                    "task_uuid": "", "idempotent_uuid": "", "error": "在【主流程】中第1行：出错：测试",
                    "status": "error", "client": "bot@example.com", "account": "bot@example.com",
                    "start": now, "end": now, "received_at": now + f".{sec}", "source": "调度"}

        assert dlq.enqueue([mk(A, "应用A", "1"), mk(B, "应用B", "2"), mk(C, "应用C", "3")])["added"] == 3
        assert dispatch.dispatch_backend() == "workos" and dispatch.available() is True

        # 第一轮：派发 A 给 WorkOS（只发用户私聊，不直接建 DSH 会话）
        r = watch.tick(dry=False, verbose=False, poll_seconds=0)
        print("tick1:", r)
        assert r["did"] == "dispatched" and r.get("backend") == "workos" and len(sent) == 1
        s = sent[0]
        assert s["chat_id"] == "oc_test" and s["text"].startswith("/new 【影刀自愈派单｜NEW_INCIDENT】\n")
        assert A in s["text"] and s["idem"].startswith("wo-") and len(s["idem"]) <= 50
        keyA, keyB = f"job_uuid:{A}", f"job_uuid:{B}"
        stA = dlq._load_status()[keyA]
        assert stA["status"] == "dispatched" and stA["backend"] == "workos"
        assert stA["dispatch_via"] == "workos" and stA["job_uuid"] == A
        assert stA["workos_message_id"] == "om_test_1"
        stored_prompt = stA.get("workos_dsh_prompt")
        assert isinstance(stored_prompt, str) and stored_prompt.strip()
        assert s["text"].endswith(stored_prompt), "WorkOS 可见消息必须逐字包含实际发给 DSH 的消息"
        assert "【影刀自愈任务｜FromWorkOS】" in stored_prompt and "--relay" in stored_prompt
        assert "<failure_json>" in stored_prompt and '"queue_key"' in stored_prompt
        assert '"evidence_json"' in stored_prompt and '"error"' in stored_prompt
        assert "这是本地 watch.py 自动发现的新错误" not in s["text"]
        assert "不要再调用任何状态查询或轮询工具" not in s["text"]

        # 第二轮：A 还在忙，B/C 只能留在 pending，不能发第二条给 WorkOS
        r2 = watch.tick(dry=False, verbose=False, poll_seconds=0)
        print("tick2 while A busy:", r2)
        assert r2["did"] == "dispatched_wait" and len(sent) == 1
        assert [e["job_uuid"] for e in dlq.pending()] == [B, C]

        # 模拟云端 status 把 A 结束 → 下一轮 watch 才派发 B
        dlq.set_status(keyA, "done", backend="workos", workos_phase="done", result="已完成修复")
        r3 = watch.tick(dry=False, verbose=False, poll_seconds=0)
        print("tick3 after A done:", r3)
        assert r3["did"] == "dispatched" and len(sent) == 2
        assert B in sent[1]["text"] and A not in sent[1]["text"]
        assert [e["job_uuid"] for e in dlq.pending()] == [C]
        assert dlq._load_status()[keyB]["status"] == "dispatched"

        # 切回本地后端：只影响之后的新错误；在途 B 的 backend 记录仍是 workos。
        os.environ["DISPATCH_BACKEND"] = "local_feishu"
        assert dispatch.dispatch_backend() == "local_feishu" and dispatch.available() is True
        assert dlq._load_status()[keyB]["backend"] == "workos"

        # ---- bridge HTTP：WorkOS 专用 token 只能调 selfheal 中继接口
        main_token, wo_token = "main-secret", "wo-secret"
        srv = ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler(
            {"BRIDGE_TOKEN": main_token, "WORKOS_BRIDGE_TOKEN": wo_token}))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def post(path, body, token=None, bearer=False):
            headers = {"Content-Type": "application/json"}
            if token:
                if bearer:
                    headers["Authorization"] = "Bearer " + token
                else:
                    headers["X-Bridge-Token"] = token
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                         data=json.dumps(body).encode(), headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        def get(path):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            # 旧 UI / job 查询 GET 入口已删除，不再存在免鉴权读取。
            for old_get in ("/ui", "/ui?id=../../.dsh/.dsh-api/gateway-config", "/local.job?id=x"):
                code, body = get(old_get)
                assert code == 404, (old_get, code, body)
            code, body = get("/health")
            assert code == 200 and body.get("auth") is False, (code, body)

            code, body = post("/local.selfheal.status", {"job_uuid": "none"}, None)
            assert code == 401, (code, body)
            code, body = post("/local.selfheal.status", {"job_uuid": "none"}, wo_token)
            print("workos status via HTTP:", code, body)
            assert code == 200 and body.get("ok") is False and body.get("error") == "not_found"
            code, body = post("/local.selfheal.status", {"job_uuid": "none"}, wo_token, bearer=True)
            assert code == 200 and body.get("error") == "not_found"
            # 专用 token 不能调旧 bridge 能力（旧入口已删除）
            code, body = post("/local.capabilities", {}, wo_token)
            assert code == 401, (code, body)
            # 主 token 也不能再调用已删除的旧接口，但仍可调 selfheal 接口
            code, body = post("/local.capabilities", {}, main_token)
            assert code == 404 and body.get("error") == "unknown method: /local.capabilities", (code, body)
            for old_path in ("/local.apply_repair", "/local.edit_flow", "/local.write_flow_code",
                             "/local.create_flow", "/local.publish", "/local.create_app",
                             "/local.write_parameters", "/local.snapshot", "/local.notify",
                             "/local.pull_failures", "/local.diagnose"):
                code, body = post(old_path, {}, main_token)
                assert code == 404, (old_path, code, body)
            code, body = post("/local.selfheal.submit", {"job_uuid": "none"}, main_token)
            assert code == 200 and body.get("error") == "not_found"
            code, body = post("/local.selfheal.followup", {"job_uuid": "none", "message": "x"}, wo_token)
            assert code == 200 and body.get("error") == "not_submitted"
            # /new 闲聊的两个新工具也属于受限 WorkOS 连接器，但不能调用其他 local.* 能力。
            code, body = post("/local.selfheal.chat.send", {"chat_id": "missing", "message": "x"}, wo_token)
            assert code == 200 and body.get("error") == "not_found", (code, body)
            code, body = post("/local.selfheal.chat.new", {"message": ""}, wo_token)
            assert code == 200 and body.get("error") == "bad_request", (code, body)
            code, body = post("/local.selfheal.chat.new", {"message": "x"}, None)
            assert code == 401, (code, body)
        finally:
            srv.shutdown(); srv.server_close(); t.join(timeout=5)

        print("\nPASS: WorkOS dispatch, watch queue gating, backend switch, bridge token scoping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

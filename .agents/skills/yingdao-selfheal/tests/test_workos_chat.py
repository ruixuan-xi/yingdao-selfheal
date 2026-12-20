"""WorkOS `/new` 闲聊 → 新建本地 DSH 会话（自动标题）→ 同一会话续聊 → 飞书回复。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import zstandard as zstd

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _write_events(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = ("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n").encode("utf-8")
    path.write_bytes(zstd.ZstdCompressor().compress(raw))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="workos-chat-test-") as tmp:
        state = {"creates": [], "patches": [], "tokens": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _json(self, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except Exception:
                    body = {}
                if self.path == "/open-apis/auth/v3/tenant_access_token/internal":
                    state["tokens"] += 1
                    return self._json({"code": 0, "tenant_access_token": "t-chat-token", "expire": 7200})
                if self.path.startswith("/open-apis/im/v1/messages"):
                    state["creates"].append(body)
                    return self._json({"code": 0, "msg": "success",
                                       "data": {"message_id": f"om_chat_msg_{len(state['creates'])}"}})
                return self._json({"code": 404, "msg": "not found"})
            def do_PATCH(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                state["patches"].append({"path": self.path, "body": body})
                return self._json({"code": 0, "msg": "success"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            os.environ.update({
                "YINGDAO_SELFHEAL_HOME": tmp,
                "DSH_HOME": str(Path(tmp) / "dsh_home"),
                "DISPATCH_BACKEND": "workos",
                "WORKOS_CHAT_ID": "oc_workos_chat_test",
                "WORKOS_BOT_FEISHU_APP_ID": "cli_chat_test",
                "WORKOS_BOT_FEISHU_APP_SECRET": "secret_chat_test",
                "WORKOS_BOT_FEISHU_API_BASE": f"http://127.0.0.1:{port}",
                "DSH_API_KEY": "test-key", "DSH_WORKSPACE_ID": "ws-test",
                "PYTHONUTF8": "1",
            })
            rt = Path(tmp)
            fi = rt / "dsh_home" / "feishu-im"; fi.mkdir(parents=True, exist_ok=True)
            (fi / "state.json").write_text(json.dumps({"workspaceTitle": "rpa"}, ensure_ascii=False), encoding="utf-8")
            sys.path.insert(0, str(SCRIPTS))
            import workos_chat
            import workos_relay as w

            class FakeClient:
                def __init__(self):
                    self.sessions = []; self.submits = []; self.tasks = {}; self.n = 0
                def create_conversation(self, workspace, title=None):
                    # 闲聊不能写固定名字：title 必须不传，由 DSH 自己生成。
                    assert title is None, title
                    sid = f"session-chat-{len(self.sessions) + 1}"
                    self.sessions.append({"sid": sid, "workspace": workspace, "title": title})
                    return sid
                def submit(self, workspace, prompt, session_id=None, mode=None, images=None):
                    self.n += 1; tid = f"task-chat-{self.n}"
                    self.tasks[tid] = {"status": "running", "output": "", "messages": []}
                    self.submits.append({"workspace": workspace, "prompt": prompt,
                                         "session_id": session_id, "mode": mode, "task_id": tid})
                    return {"taskId": tid}
                def task(self, tid):
                    return dict(self.tasks[tid])

            fake = FakeClient()
            w._new_client = lambda: (fake, "ws-test")
            workos_chat.ensure_worker = lambda: None  # tests drive step_once deterministically

            # /new 后没有内容：不建会话，提示补充。
            bad = workos_chat.api_new({"message": "/new   "})
            assert bad.get("ok") is False and bad.get("error") == "bad_request", bad
            assert fake.sessions == []

            # 用户 /new 闲聊：去掉 /new，用原话新建 DSH 会话，不设置固定标题。
            msg = "帮我查看本机 DSH 的运行状态"
            r = workos_chat.api_new({"message": "/new " + msg})
            print("new chat:", r)
            assert r.get("ok") and r.get("phase") == "running"
            chat_id = r["chat_id"]
            assert chat_id.startswith("dshchat-") and r["session_id"] == "session-chat-1"
            assert len(fake.sessions) == 1 and fake.sessions[0]["title"] is None
            assert fake.submits[0]["prompt"] == msg and fake.submits[0]["session_id"] == "session-chat-1"
            assert fake.submits[0]["mode"] is None

            # DSH 自己生成标题（写进 session/title 事件）；worker 只读取，不改名。
            sess = rt / "dsh_home" / "sessions" / "rpa-workspace" / "session-chat-1" / "session.v4.jsonl.zstd"
            rec = workos_chat._load_state()["chats"][chat_id]
            turn_ts = float(rec["turn_started_ts"])
            events = [
                {"type": "session/title", "time": int(turn_ts * 1000) + 20, "data": {"title": "查看本机 DSH 状态"}},
                {"type": "turn/start", "time": int(turn_ts * 1000) + 30, "data": {"turn": 1}},
                {"type": "step/start", "time": int(turn_ts * 1000) + 100, "data": {"turn": 1, "step": 1}},
                {"type": "tool/call", "time": int(turn_ts * 1000) + 200,
                 "data": {"turn": 1, "step": 1, "callId": "p1", "name": "pwsh",
                          "arguments": json.dumps({"description": "查看 DSH 状态"})}},
            ]
            _write_events(sess, events)
            acts_p = workos_chat.step_once(w, now=turn_ts + 3.0)
            print("progress create:", acts_p)
            assert len(acts_p) == 1 and acts_p[0]["action"] == "progress_create"
            rec = workos_chat._load_state()["chats"][chat_id]
            assert rec["phase"] == "running" and rec["title"] == "查看本机 DSH 状态"
            assert rec["progress_card"]["message_id"] == "om_chat_msg_1"
            assert len(state["creates"]) == 1
            pcard = json.loads(state["creates"][0]["content"])
            print("progress header:", json.dumps(pcard["header"], ensure_ascii=False))
            assert pcard["header"]["title"]["content"] == "⏳ DSH 正在处理…"
            assert pcard["header"]["subtitle"]["content"] == "rpa › 查看本机 DSH 状态"
            ptxt = pcard["body"]["elements"][0]["content"]
            assert "**第 1 步 · 已用 3 秒**" in ptxt and "⚙ pwsh：查看 DSH 状态" in ptxt

            # 进度原地更新：PATCH 同一张进度卡，不发新卡。
            events += [
                {"type": "step/start", "time": int((turn_ts + 4) * 1000), "data": {"turn": 1, "step": 2}},
                {"type": "tool/call", "time": int((turn_ts + 4.1) * 1000),
                 "data": {"turn": 1, "step": 2, "callId": "p2", "name": "xbot-cli",
                          "arguments": json.dumps({"description": "读取 DSH 版本"})}},
            ]
            _write_events(sess, events)
            acts_pu = workos_chat.step_once(w, now=turn_ts + 6.0)
            print("progress update:", acts_pu)
            assert len(acts_pu) == 1 and acts_pu[0]["action"] == "progress_update"
            assert len(state["creates"]) == 1 and len(state["patches"]) == 1
            assert state["patches"][0]["path"] == "/open-apis/im/v1/messages/om_chat_msg_1"
            pu_card = json.loads(state["patches"][0]["body"]["content"])
            assert "**第 2 步 · 已用 6 秒**" in pu_card["body"]["elements"][0]["content"]

            # DSH 完成：最终「💬 DSH 回复」新发到下方；旧进度卡改成指路提示，副标题/正文用原始结果。
            raw1 = "本机 DSH 正常运行，当前工作区可用。"
            fake.tasks[r["task_id"]].update(status="done", output=raw1)
            acts = workos_chat.step_once(w, now=turn_ts + 7.0)
            print("deliver actions:", acts)
            assert acts and acts[0]["action"] == "deliver" and acts[0]["ok"] is True
            assert len(state["creates"]) == 2 and len(state["patches"]) == 2
            old_patch = state["patches"][-1]
            assert old_patch["path"] == "/open-apis/im/v1/messages/om_chat_msg_1"
            old_card = json.loads(old_patch["body"]["content"])
            assert old_card["header"]["title"]["content"] == "已处理完成，见下方"
            assert old_card["header"]["template"] == "grey"
            sent = state["creates"][1]
            assert sent["receive_id"] == "oc_workos_chat_test" and sent["msg_type"] == "interactive"
            card = json.loads(sent["content"])
            print("card header:", json.dumps(card["header"], ensure_ascii=False))
            assert card["header"]["title"]["content"] == "💬 DSH 回复"
            assert card["header"]["subtitle"]["content"] == "rpa › 查看本机 DSH 状态"
            assert card["header"]["template"] == "blue"
            assert card["body"]["elements"][0]["content"] == raw1
            rec = workos_chat._load_state()["chats"][chat_id]
            assert rec["phase"] == "done" and rec["delivery"]["ok"] is True
            assert rec["delivery"]["message_ids"] == ["om_chat_msg_2"]
            assert rec["delivery"]["progress_message_id"] == "om_chat_msg_1"
            assert rec["delivery"]["progress_pointer_ok"] is True
            assert rec["progress_card"]["finalized"] is True
            # 再次轮询不能重复发送。
            assert workos_chat.step_once(w) == []
            assert len(state["creates"]) == 2 and len(state["patches"]) == 2

            # 同一 WorkOS 会话的后续消息：带返回的 chat_id 回到同一个 DSH 会话。
            r2 = workos_chat.api_send({"chat_id": chat_id, "message": "再帮我看看版本"})
            print("send followup:", r2)
            assert r2.get("ok") and r2.get("phase") == "running" and r2["turn"] == 2
            assert fake.submits[-1]["prompt"] == "再帮我看看版本"
            assert fake.submits[-1]["session_id"] == "session-chat-1"
            assert fake.submits[-1]["mode"] == "followup"
            assert len(fake.sessions) == 1, "后续消息不能新建 DSH 会话"

            # 第二轮运行中：先有进度卡；随后再发消息应作为 steer 插进同一个 DSH 回合。
            rec2 = workos_chat._load_state()["chats"][chat_id]
            t2 = float(rec2["turn_started_ts"])
            events += [
                {"type": "turn/end", "time": int((t2 - 0.01) * 1000), "data": {"turn": 1, "reason": {"kind": "completed"}}},
                {"type": "turn/start", "time": int(t2 * 1000), "data": {"turn": 2}},
                {"type": "step/start", "time": int((t2 + 0.2) * 1000), "data": {"turn": 2, "step": 1}},
                {"type": "tool/call", "time": int((t2 + 0.3) * 1000),
                 "data": {"turn": 2, "step": 1, "callId": "q1", "name": "pwsh",
                          "arguments": json.dumps({"description": "查看第二轮状态"})}},
            ]
            _write_events(sess, events)
            act_p2 = workos_chat.step_once(w, now=t2 + 3.0)
            assert any(a.get("action") == "progress_create" for a in act_p2), act_p2
            assert len(state["creates"]) == 3
            rec2 = workos_chat._load_state()["chats"][chat_id]
            assert rec2["progress_card"]["message_id"] == "om_chat_msg_3"
            steer = workos_chat.api_send({"chat_id": chat_id, "message": "顺便也看看日志"})
            print("steer:", steer)
            assert steer.get("ok") and steer.get("phase") == "running"
            assert steer.get("delivery_mode") == "steer" and steer.get("turn") == 2
            assert fake.submits[-1]["mode"] == "steer" and fake.submits[-1]["prompt"] == "顺便也看看日志"
            assert fake.submits[-1]["session_id"] == "session-chat-1"
            assert len(fake.sessions) == 1 and len(fake.submits) == 3
            rec2 = workos_chat._load_state()["chats"][chat_id]
            assert rec2["task_id"] == steer["task_id"] and rec2["turn"] == 2
            assert rec2["progress_card"]["message_id"] == "om_chat_msg_3", "steer 不能换掉/丢掉当前进度卡"

            # steer 后同一个 DSH 回合继续推进：原进度卡原地 PATCH，不新发。
            events += [
                {"type": "step/start", "time": int((t2 + 4) * 1000), "data": {"turn": 2, "step": 2}},
                {"type": "tool/call", "time": int((t2 + 4.1) * 1000),
                 "data": {"turn": 2, "step": 2, "callId": "q2", "name": "xbot-cli",
                          "arguments": json.dumps({"description": "按追加要求查看日志"})}},
            ]
            _write_events(sess, events)
            act_p2u = workos_chat.step_once(w, now=t2 + 6.0)
            assert any(a.get("action") == "progress_update" for a in act_p2u), act_p2u
            assert len(state["creates"]) == 3 and len(state["patches"]) == 3
            assert state["patches"][-1]["path"] == "/open-apis/im/v1/messages/om_chat_msg_3"
            p2txt = json.loads(state["patches"][-1]["body"]["content"])["body"]["elements"][0]["content"]
            assert "**第 2 步 · 已用 6 秒**" in p2txt and "按追加要求查看日志" in p2txt

            # 含有 steer 的回合完成：最终回复新发到下方，旧进度卡改指路提示。
            raw2 = "当前版本是测试环境版本；日志也看过了。"
            fake.tasks[steer["task_id"]].update(status="done", output=raw2)
            acts2 = workos_chat.step_once(w, now=t2 + 7.0)
            assert acts2 and acts2[-1]["ok"] is True and len(state["creates"]) == 4
            assert len(state["patches"]) == 4
            ptr2 = json.loads(state["patches"][-1]["body"]["content"])
            assert state["patches"][-1]["path"] == "/open-apis/im/v1/messages/om_chat_msg_3"
            assert ptr2["header"]["title"]["content"] == "已处理完成，见下方"
            card2 = json.loads(state["creates"][3]["content"])
            assert card2["header"]["subtitle"]["content"] == "rpa › 查看本机 DSH 状态"
            assert card2["body"]["elements"][0]["content"] == raw2
            rec = workos_chat._load_state()["chats"][chat_id]
            assert rec["delivery"]["task_id"] == steer["task_id"] and rec["delivery"]["ok"] is True
            assert rec["delivery"]["message_ids"] == ["om_chat_msg_4"]
            assert rec["delivery"]["progress_message_id"] == "om_chat_msg_3"

            # 不存在的 chat_id：明确 not_found。
            nf = workos_chat.api_send({"chat_id": "dshchat-missing", "message": "x"})
            assert nf.get("ok") is False and nf.get("error") == "not_found", nf
            assert len(fake.sessions) == 1 and len(fake.submits) == 3
        finally:
            srv.shutdown(); srv.server_close(); th.join(timeout=5)
    print("\nPASS: WorkOS /new DSH chat (progress, pointer + final below, auto title, same-session followups + steer)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

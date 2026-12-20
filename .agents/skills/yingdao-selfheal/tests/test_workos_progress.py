"""WorkOS 模式下用 WorkOS 机器人发实时 DSH 进度卡，并把同一张卡 PATCH 成最终 DSH 回复。"""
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
    with tempfile.TemporaryDirectory(prefix="workos-progress-test-") as tmp:
        state = {"creates": [], "patches": [], "deletes": [], "token": 0,
                 "timeline_items": [], "timeline_reads": 0}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return
            def _json(self, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
            def _read(self) -> dict:
                n = int(self.headers.get("Content-Length") or 0)
                try: return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except Exception: return {}
            def do_POST(self):
                body = self._read()
                if self.path == "/open-apis/auth/v3/tenant_access_token/internal":
                    state["token"] += 1
                    return self._json({"code": 0, "tenant_access_token": "t-progress-token", "expire": 7200})
                if self.path.startswith("/open-apis/im/v1/messages"):
                    state["creates"].append(body)
                    return self._json({"code": 0, "data": {"message_id": f"om_progress_{len(state['creates'])}"}})
                return self._json({"code": 404, "msg": "not found"})
            def do_PATCH(self):
                body = self._read()
                state["patches"].append({"path": self.path, "body": body})
                return self._json({"code": 0, "msg": "success"})
            def do_DELETE(self):
                state["deletes"].append(self.path)
                return self._json({"code": 0, "msg": "success"})
            def do_GET(self):
                if self.path.startswith("/open-apis/im/v1/messages?"):
                    state["timeline_reads"] += 1
                    return self._json({"code": 0, "data": {
                        "items": state["timeline_items"], "has_more": False}})
                return self._json({"code": 404, "msg": "not found"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            os.environ.update({
                "YINGDAO_SELFHEAL_HOME": tmp,
                "DSH_HOME": str(Path(tmp) / "dsh_home"),
                "DISPATCH_BACKEND": "workos",
                "WORKOS_CHAT_ID": "oc_workos_test",
                "WORKOS_BOT_FEISHU_APP_ID": "cli_progress_test",
                "WORKOS_BOT_FEISHU_APP_SECRET": "secret_progress_test",
                "WORKOS_BOT_FEISHU_API_BASE": f"http://127.0.0.1:{port}",
                "DSH_API_KEY": "test-key", "DSH_WORKSPACE_ID": "ws-test",
                "PYTHONUTF8": "1",
            })
            sys.path.insert(0, str(SCRIPTS))
            import dlq
            import dsh_progress
            import workos_relay

            rt = Path(tmp)
            fi = rt / "dsh_home" / "feishu-im"; fi.mkdir(parents=True, exist_ok=True)
            (fi / "state.json").write_text(json.dumps({"workspaceTitle": "rpa"}, ensure_ascii=False), encoding="utf-8")
            job = "dddddddd-1111-2222-3333-444444444444"
            key = f"job_uuid:{job}"
            title = "2026-12-18 09:55:00 | [进度测试应用]自愈"
            now = time.time(); turn = now - 3.0; t0 = turn
            dlq.set_status(key, "dispatched", backend="workos", dispatch_via="workos",
                           job_uuid=job, workos_chat_id="oc_workos_test",
                           dispatched_at="2026-12-18T09:55:00", title=title)
            st = workos_relay._load_state()
            st["jobs"][job] = {"job_uuid": job, "key": key, "app_name": "进度测试应用",
                               "title": title, "session_id": "session-progress-test",
                               "task_id": "task-progress-test", "phase": "running",
                               "created_ts": t0, "submitted_ts": t0, "turn_started_ts": turn, "turns": []}
            workos_relay._save_state(st)
            dsh_progress.reset_token_cache()

            sess = rt / "dsh_home" / "sessions" / "rpa-workspace" / "session-progress-test" / "session.v4.jsonl.zstd"
            events = [{"type": "turn/start", "seq": 1, "time": int(turn * 1000), "data": {"turn": 1}}]
            _write_events(sess, events)
            # 1.2 秒内且还没有工具调用：不闪卡。
            assert dsh_progress.step_once(workos_relay, now=turn + 0.5) == []
            assert state["creates"] == [] and state["patches"] == []

            # 出现工具调用 -> 发进度卡（标题/副标题/正文复刻本地插件）。
            events += [
                {"type": "step/start", "seq": 2, "time": int((turn + 1.0) * 1000), "data": {"turn": 1, "step": 1}},
                {"type": "tool/call", "seq": 3, "time": int((turn + 1.1) * 1000),
                 "data": {"turn": 1, "step": 1, "callId": "c1", "name": "pwsh",
                          "arguments": json.dumps({"description": "检查影刀版本与流程", "command": "xbot-cli info"})}},
            ]
            _write_events(sess, events)
            acts = dsh_progress.step_once(workos_relay, now=turn + 3.0)
            print("create action:", acts)
            assert len(acts) == 1 and acts[0]["action"] == "create" and acts[0]["message_id"] == "om_progress_1"
            assert len(state["creates"]) == 1
            cbody = state["creates"][0]
            assert cbody["receive_id"] == "oc_workos_test" and cbody["msg_type"] == "interactive"
            card = json.loads(cbody["content"])
            print("progress header:", json.dumps(card["header"], ensure_ascii=False))
            print("progress body:", card["body"]["elements"][0]["content"])
            assert card["header"]["title"]["content"] == "⏳ DSH 正在处理…"
            assert card["header"]["subtitle"]["content"] == f"rpa › {title}"
            assert card["header"]["template"] == "blue"
            body_text = card["body"]["elements"][0]["content"]
            assert "**第 1 步 · 已用 3 秒**" in body_text and "⚙ pwsh：检查影刀版本与流程" in body_text
            rec = workos_relay._load_state()["jobs"][job]
            assert rec["progress_card"]["message_id"] == "om_progress_1"
            assert abs(rec["progress_card"]["dsh_turn_started_at"] - turn) < 0.01

            # 步骤变化 + 节流后 PATCH 同一张进度卡。
            events += [
                {"type": "step/start", "seq": 4, "time": int((turn + 3.2) * 1000), "data": {"turn": 1, "step": 2}},
                {"type": "tool/call", "seq": 5, "time": int((turn + 3.3) * 1000),
                 "data": {"turn": 1, "step": 2, "callId": "c2", "name": "xbot-cli",
                          "arguments": json.dumps({"description": "读取线上版本源码"})}},
            ]
            _write_events(sess, events)
            assert dsh_progress.step_once(workos_relay, now=turn + 3.5) == []  # 2.5s 节流内
            acts2 = dsh_progress.step_once(workos_relay, now=turn + 6.0)
            print("update action:", acts2)
            assert len(acts2) == 1 and acts2[0]["action"] == "update"
            assert len(state["patches"]) == 1 and state["patches"][0]["path"] == "/open-apis/im/v1/messages/om_progress_1"
            pcard = json.loads(state["patches"][0]["body"]["content"])
            ptxt = pcard["body"]["elements"][0]["content"]
            assert "**第 2 步 · 已用 6 秒**" in ptxt and "⚙ xbot-cli：读取线上版本源码" in ptxt

            # 运行中 steer：rec.turn_started_ts 会更新为插话时刻，但 DSH 仍是同一个 turn/start。
            # 进度卡必须继续更新同一张，不能另发一张。
            rec = workos_relay._load_state()["jobs"][job]
            rec["turn_started_ts"] = turn + 7.0
            workos_relay._save_state({"version": 1, "jobs": {job: rec}})
            events += [
                {"type": "step/start", "seq": 6, "time": int((turn + 7.5) * 1000), "data": {"turn": 1, "step": 3}},
                {"type": "tool/call", "seq": 7, "time": int((turn + 7.6) * 1000),
                 "data": {"turn": 1, "step": 3, "callId": "c3", "name": "pwsh",
                          "arguments": json.dumps({"description": "按你的补充继续检查", "command": "xbot-cli info"})}},
            ]
            _write_events(sess, events)
            acts_steer = dsh_progress.step_once(workos_relay, now=turn + 10.0)
            print("steer update action:", acts_steer)
            assert len(acts_steer) == 1 and acts_steer[0]["action"] == "update"
            assert acts_steer[0]["message_id"] == "om_progress_1"
            assert len(state["creates"]) == 1 and len(state["patches"]) == 2
            pcard3 = json.loads(state["patches"][-1]["body"]["content"])
            assert "**第 3 步 · 已用 10 秒**" in pcard3["body"]["elements"][0]["content"]

            # turn/end 写入日志 -> 进度线程触发任务收尾。本轮插过话：旧进度卡不能变成最终回复，
            # 要改成「已处理完成，见下方」，最终「💬 DSH 回复」另发到追加消息下面。
            raw_final = "本地 DSH 原始最终回答：已修复并上线。"
            events.append({"type": "turn/end", "seq": 8, "time": int((turn + 10.6) * 1000),
                           "data": {"turn": 1, "reason": {"kind": "completed"}}})
            _write_events(sess, events)
            class DoneClient:
                def task(self, task_id):
                    return {"status": "done", "output": raw_final, "messages": [{"role": "assistant", "text": raw_final}]}
            workos_relay._new_client = lambda: (DoneClient(), "ws-test")
            acts3 = dsh_progress.step_once(workos_relay, now=turn + 11.0)
            print("finalize actions:", acts3)
            assert any(a.get("action") == "finalize" and a.get("phase") == "done" for a in acts3), acts3
            # 新发最终消息 + PATCH 旧进度卡为指路提示；不删除消息。
            assert len(state["creates"]) == 2 and len(state["deletes"]) == 0
            assert len(state["patches"]) == 3
            old_patch = state["patches"][-1]
            assert old_patch["path"] == "/open-apis/im/v1/messages/om_progress_1"
            old_card = json.loads(old_patch["body"]["content"])
            print("old progress card:", json.dumps(old_card["header"], ensure_ascii=False))
            assert old_card["header"]["title"]["content"] == "已处理完成，见下方"
            assert old_card["header"]["subtitle"]["content"] == f"rpa › {title}"
            assert old_card["header"]["template"] == "grey"
            assert "💬 DSH 回复" not in json.dumps(old_card, ensure_ascii=False)

            final_sent = state["creates"][-1]
            assert final_sent["receive_id"] == "oc_workos_test"
            fcard = json.loads(final_sent["content"])
            print("final header:", json.dumps(fcard["header"], ensure_ascii=False))
            assert fcard["header"]["title"]["content"] == "💬 DSH 回复"
            assert fcard["header"]["subtitle"]["content"] == f"rpa › {title}"
            assert fcard["header"]["template"] == "blue"
            assert fcard["body"]["elements"][0]["content"] == raw_final
            rec = workos_relay._load_state()["jobs"][job]
            assert rec["phase"] == "done"
            assert rec["dsh_reply_delivery"]["ok"] is True
            assert rec["dsh_reply_delivery"]["replaced_progress"] is False
            assert rec["dsh_reply_delivery"]["interjected"] is True
            assert rec["dsh_reply_delivery"]["superseded_progress"] is True
            assert rec["dsh_reply_delivery"]["message_ids"] == ["om_progress_2"]
            # 完成后进度线程不再更新；重试队列为空。
            assert dsh_progress.step_once(workos_relay, now=turn + 15.0) == []
            assert workos_relay.retry_dsh_replies() == []
            assert len(state["patches"]) == 3

            # 对照：没有插话时仍保持“同一张进度卡原地变成最终 DSH 回复”，不新发消息。
            job2 = "eeeeeeee-1111-2222-3333-444444444444"
            now2 = time.time(); turn2 = now2 - 3.0
            st2 = workos_relay._load_state()
            st2["jobs"][job2] = {
                "job_uuid": job2, "key": "job_uuid:" + job2, "app_name": "进度测试应用",
                "title": title, "session_id": "session-progress-normal",
                "task_id": "task-progress-normal", "phase": "running",
                "created_ts": turn2, "submitted_ts": turn2, "turn_started_ts": turn2, "turns": [],
            }
            workos_relay._save_state(st2)
            sess2 = rt / "dsh_home" / "sessions" / "rpa-workspace" / "session-progress-normal" / "session.v4.jsonl.zstd"
            ev2 = [
                {"type": "turn/start", "seq": 1, "time": int(turn2 * 1000), "data": {"turn": 1}},
                {"type": "step/start", "seq": 2, "time": int((turn2 + 1) * 1000), "data": {"turn": 1, "step": 1}},
                {"type": "tool/call", "seq": 3, "time": int((turn2 + 1.1) * 1000),
                 "data": {"turn": 1, "step": 1, "callId": "n1", "name": "pwsh",
                          "arguments": json.dumps({"description": "没有插话的正常一轮"})}},
            ]
            _write_events(sess2, ev2)
            act_n = dsh_progress.step_once(workos_relay, now=turn2 + 3.0)
            assert len(act_n) == 1 and act_n[0]["action"] == "create"
            normal_mid = act_n[0]["message_id"]
            assert len(state["creates"]) == 3
            ev2.append({"type": "turn/end", "seq": 4, "time": int((turn2 + 3.1) * 1000),
                        "data": {"turn": 1, "reason": {"kind": "completed"}}})
            _write_events(sess2, ev2)
            acts_n2 = dsh_progress.step_once(workos_relay, now=turn2 + 3.5)
            assert any(a.get("action") == "finalize" and a.get("phase") == "done" for a in acts_n2), acts_n2
            assert len(state["creates"]) == 3, "无插话不应另发最终消息"
            assert len(state["patches"]) == 4
            patched_normal = state["patches"][-1]
            assert patched_normal["path"] == f"/open-apis/im/v1/messages/{normal_mid}"
            ncard = json.loads(patched_normal["body"]["content"])
            assert ncard["header"]["title"]["content"] == "💬 DSH 回复"
            assert ncard["body"]["elements"][0]["content"] == raw_final
            nd = workos_relay._load_state()["jobs"][job2]["dsh_reply_delivery"]
            assert nd["ok"] is True and nd["replaced_progress"] is True
            assert nd["interjected"] is False and nd["superseded_progress"] is False
            assert nd["message_ids"] == [normal_mid]

            # WorkOS Agent 没把用户追加的「ok」转给 DSH（本地没收到 steer）：
            # 用机器人读取聊天时间线兜底，照样把最终回复新发到追加消息下面。
            job3 = "abababab-1111-2222-3333-444444444444"
            now3 = time.time(); turn3 = now3 - 3.0
            st3 = workos_relay._load_state()
            st3["jobs"][job3] = {
                "job_uuid": job3, "key": "job_uuid:" + job3, "app_name": "进度测试应用",
                "title": title, "session_id": "session-progress-unforwarded",
                "task_id": "task-progress-unforwarded", "phase": "running",
                "created_ts": turn3, "submitted_ts": turn3, "turn_started_ts": turn3, "turns": [],
            }
            workos_relay._save_state(st3)
            sess3 = rt / "dsh_home" / "sessions" / "rpa-workspace" / "session-progress-unforwarded" / "session.v4.jsonl.zstd"
            ev3 = [
                {"type": "turn/start", "seq": 1, "time": int(turn3 * 1000), "data": {"turn": 1}},
                {"type": "step/start", "seq": 2, "time": int((turn3 + 1) * 1000), "data": {"turn": 1, "step": 1}},
                {"type": "tool/call", "seq": 3, "time": int((turn3 + 1.1) * 1000),
                 "data": {"turn": 1, "step": 1, "callId": "u1", "name": "pwsh",
                          "arguments": json.dumps({"description": "未转发的追加测试"})}},
            ]
            _write_events(sess3, ev3)
            act_u = dsh_progress.step_once(workos_relay, now=turn3 + 3.0)
            assert len(act_u) == 1 and act_u[0]["action"] == "create"
            unforwarded_mid = act_u[0]["message_id"]
            assert len(state["creates"]) == 4
            # 用户消息晚于进度卡创建；rec.turn_started_ts 没变（没有 steer 到本地）。
            state["timeline_items"] = [{
                "message_id": "om_user_ok", "msg_type": "text",
                "sender": {"sender_type": "user"}, "create_time": str(int((turn3 + 4.0) * 1000)),
            }]
            ev3.append({"type": "turn/end", "seq": 4, "time": int((turn3 + 4.3) * 1000),
                        "data": {"turn": 1, "reason": {"kind": "completed"}}})
            _write_events(sess3, ev3)
            acts_u2 = dsh_progress.step_once(workos_relay, now=turn3 + 4.5)
            assert any(a.get("action") == "finalize" and a.get("phase") == "done" for a in acts_u2), acts_u2
            assert state["timeline_reads"] >= 1
            assert len(state["creates"]) == 5, "时间线发现用户追加后，最终回复应新发"
            assert len(state["patches"]) == 5
            assert state["deletes"] == []
            u_old = state["patches"][-1]
            assert u_old["path"] == f"/open-apis/im/v1/messages/{unforwarded_mid}"
            u_old_card = json.loads(u_old["body"]["content"])
            assert u_old_card["header"]["title"]["content"] == "已处理完成，见下方"
            u_final = json.loads(state["creates"][-1]["content"])
            assert u_final["header"]["title"]["content"] == "💬 DSH 回复"
            assert u_final["body"]["elements"][0]["content"] == raw_final
            ud = workos_relay._load_state()["jobs"][job3]["dsh_reply_delivery"]
            assert ud["ok"] is True and ud["interjected"] is True and ud["superseded_progress"] is True
            assert ud["replaced_progress"] is False and ud["message_ids"] == ["om_progress_5"]
            state["timeline_items"] = []
        finally:
            srv.shutdown(); srv.server_close(); th.join(timeout=5)
    print("\nPASS: WorkOS live progress + steer (old card points down, final card sent below followup)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

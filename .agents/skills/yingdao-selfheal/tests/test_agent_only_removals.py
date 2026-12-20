"""旧脚本修复入口已移除：实时与每日巡检都转 Agent 修复队列，旧 bridge 写接口 404。"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="agent-only-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        sys.path.insert(0, str(SCRIPTS))
        import bridge
        import dispatch
        import monitor
        import selfheal
        import watch

        # 旧的测试卡清理解除工具与截图复核模块已整体删除。
        assert not (SCRIPTS / "cleanup_test_cards.py").exists()
        assert not (SCRIPTS / "vision.py").exists()

        # 旧自愈引擎和旧入口函数已从模块中删除。
        for name in ("do_run", "run_flow", "publish_app", "repair_in_selector_lib",
                     "repair_xpath_by_intent", "edit_flow_structure", "write_flow_code",
                     "publish_current", "create_app", "snapshot_flow"):
            assert not hasattr(selfheal, name), name
        for name in ("repair_one", "repair_mode", "_read_record", "parse_location"):
            assert not hasattr(watch, name), name
        assert not hasattr(monitor, "do_run")

        # 旧 bridge 写接口全部 404，只保留 WorkOS 中继路由。
        for path in ("/local.apply_repair", "/local.edit_flow", "/local.write_flow_code",
                     "/local.create_flow", "/local/publish", "/local.create_app",
                     "/local.write_parameters", "/local.snapshot", "/local.notify",
                     "/local.pull_failures", "/local.diagnose", "/local.capabilities"):
            code, body = bridge.dispatch(path, {})
            assert code == 404 and "unknown method" in body.get("error", ""), (path, code, body)
        assert "/local.selfheal.submit" in bridge.WORKOS_PATHS

        # --dry 是真只读：不刷台账、不轮询、不派发、不改状态。
        calls = []
        original_flush = watch._flush_error_sheet
        watch._flush_error_sheet = lambda: calls.append("flush")
        dispatch.dispatch_one = lambda ev: calls.append("dispatch") or {"ok": True}
        try:
            before = watch.dlq.STATUS.read_text(encoding="utf-8") if watch.dlq.STATUS.exists() else ""
            r = watch.tick(dry=True, verbose=False, poll_seconds=60)
            assert r == {"did": "dry", "pending": 0}, r
            assert calls == [], calls
            after = watch.dlq.STATUS.read_text(encoding="utf-8") if watch.dlq.STATUS.exists() else ""
            assert before == after
        finally:
            watch._flush_error_sheet = original_flush

        # 旧 REPAIR_MODE=script 不再存在；AUTO_DISPATCH=0 只入队不派发。
        os.environ["REPAIR_MODE"] = "script"
        os.environ["AUTO_DISPATCH"] = "0"
        assert not hasattr(watch, "repair_mode")
        assert watch.tick(dry=False, verbose=False, poll_seconds=0)["did"] == "idle"

        # monitor：未配置账号拒绝拉全租户；有账号时把失败写入共用队列并交给 watch→Agent。
        monitor.collect = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应拉取全租户"))
        monitor.send_feishu = lambda text: (_ for _ in ()).throw(AssertionError("不应发送"))
        monitor.my_accounts = lambda: set()
        assert monitor.run(datetime(2026, 12, 20), notify=True) == 2

        sent = []
        now = "2026-12-20 10:00:00"
        monitor.my_accounts = lambda: {"bot@example.com"}
        monitor.collect = lambda day, accounts: ([{
            "robotName": "测试应用", "robotUuid": "app-1", "jobUuid": "job-1",
            "remark": "在【主流程】中第1行：出错：Message:未找到元素",
            "robotClientName": "bot@example.com", "triggerTime": now, "updateTime": now,
        }], 1)
        monitor.send_feishu = lambda text: (sent.append(text) or True, "ok")
        assert monitor.run(datetime(2026, 12, 20), notify=True) == 0
        assert len(sent) == 1
        assert "已转交 DSH Agent 队列" in sent[0], sent[0]
        pending = watch.dlq.pending()
        assert [e.get("job_uuid") for e in pending] == ["job-1"], pending

        # monitor 入队后，watch 的下一轮会派发给 Agent（不是旧 selfheal.do_run）。
        captured = []
        watch.is_idle = lambda: (True, "test")
        dispatch.available = lambda: True
        dispatch.auto_dispatch = lambda: True
        dispatch.dispatch_one = lambda ev: captured.append(ev) or {
            "ok": True, "title": "t", "session_id": "s", "backend": "local_feishu"}
        r = watch.tick(dry=False, verbose=False, poll_seconds=0)
        assert r.get("did") == "dispatched" and len(captured) == 1, r
        assert captured[0].get("job_uuid") == "job-1", captured

        # 事件带了 robot_uuid 但本机找不到时，不能按名字误选同名旧应用。
        local = Path(tmp) / "localappdata"
        pkg = local / "ShadowBot" / "users" / "u1" / "apps" / "local-old-app" / "xbot_robot"
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text('{"name":"同名应用"}', encoding="utf-8")
        old_local = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = str(local)
        try:
            assert watch.dlq.resolve_app_id(
                {"robot_uuid": "cloud-other-app", "robot_name": "同名应用"}) == ""
            assert watch.dlq.resolve_app_id(
                {"robot_uuid": "local-old-app", "robot_name": "同名应用"}) == "local-old-app"
            assert watch.dlq.resolve_app_id({"robot_name": "同名应用"}) == "local-old-app"
        finally:
            if old_local is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = old_local

        print("PASS: legacy repair engine removed; daily monitor now enqueues for Agent repair"
              " (watch Agent dispatch preserved, dry-run verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

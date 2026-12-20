"""本地飞书与 WorkOS 共用同一版简洁 failure_json 提示词；仅任务来源标签/完成命令不同。"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def main() -> int:
    import dispatch
    ev = {
        "key": "job_uuid:test-1", "job_uuid": "test-1", "robot_name": "测试应用",
        "robot_uuid": "app-1", "account": "bot@example.com",
        "error": "在【主流程】中第1行：出错：测试",
        "start": "2026-12-18 10:00:00", "end": "2026-12-18 10:00:00",
    }
    evidence = "C:/evidence/test-1.json"
    local = dispatch.build_prompt(ev, "app-id", evidence)
    workos = dispatch.build_prompt(ev, "app-id", evidence, workos=True)
    print("local prompt chars:", len(local), "workos prompt chars:", len(workos))

    assert local.startswith("【影刀自愈任务｜FromLocalFeishu】\n")
    assert workos.startswith("【影刀自愈任务｜FromWorkOS】\n")
    for text in (local, workos):
        assert "<failure_json>" in text and "</failure_json>" in text
        for key in ('"queue_key"', '"job_uuid"', '"app_name"', '"app_id"',
                    '"report_account"', '"error_time"', '"error"', '"evidence_json"'):
            assert key in text, key
        assert "请加载 `yingdao-selfheal` 技能" in text
        assert "report.result" not in text and "report.json" not in text
        assert "你是影刀 RPA 自愈 Agent" not in text
        assert "按 SKILL 的 7 步执行：" not in text
        assert len(text) < 1100, "提示词必须保持简洁"

    assert "notify.py --stdin` 发通知" in local
    assert "watch.py --done test-1` 出队" in local
    assert "--relay" not in local, "local_feishu 不能走 WorkOS relay"
    assert "notify.py --stdin --relay" in workos
    assert "watch.py --done" not in workos
    assert "report.json" not in local and "report.json" not in workos
    assert "没修好也要发通知" in local and "没修好也要发通知" in workos
    print("PASS: local_feishu and WorkOS concise failure_json prompts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

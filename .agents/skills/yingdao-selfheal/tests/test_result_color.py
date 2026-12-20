"""修复结果上色：DSH 常见的成功措辞和传统「已完成」走同一个绿色判断。"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def main() -> int:
    import selfheal

    cases = {
        "已完成（原入口实跑成功）": "green",
        "无需修复": "green",
        "已修复并发布 v45：原入口 main 实跑 completed/success": "green",
        "可以插话，已收到；修复已完成：原入口正常": "green",
        "已成功修复并验证": "green",
        "已上线 v46": "green",
        "补充修复：已修复并发布": "green",
        "部分修复（仍需人工补充）": "orange",
        "未修复（需人工确认）": "red",
        "未处理（等人工授权）": "grey",
        "预演（未发布）": "grey",
    }
    for text, color in cases.items():
        got = selfheal._color_result(text)
        assert got == f"<font color='{color}'>{text}</font>", (text, got)

    report = {
        "app_name": "示例应用", "report_account": "report-account@example.com",
        "repair_account": "repair-account@example.com", "source": "调度",
        "times": ["2026-12-18 10:21:33"],
        "errors": [{"flow": "翻译一下", "line_no": 4, "message": "Message:未找到元素"}],
        "process": "根因｜改动｜验收",
        "result": "已修复并发布 v45：原入口 main 实跑 completed/success",
        "published": {"ok": True, "version": "45", "at": "2026-12-18 10:29:37",
                      "is_online_version": True},
    }
    msg = selfheal.build_message(report)
    line = [x for x in msg.splitlines() if "修复结果" in x][0]
    print(line)
    expected = ("**修复结果**：<font color='green'>"
                "已完成并发版v45，2026-12-18 10:29:37 上线。</font>")
    assert line == expected, line
    assert "原入口" not in line and "Good evening" not in line

    # 补充修复：保留固定前缀，后面仍是同一句，不带任何验收说明或重复时间。
    report2 = dict(report, result="补充修复：已修复并发布 v45：原入口实跑成功，细节不应上结果行")
    line2 = [x for x in selfheal.build_message(report2).splitlines() if "修复结果" in x][0]
    print(line2)
    assert line2 == ("**修复结果**：<font color='green'>"
                     "补充修复：已完成并发版v45，2026-12-18 10:29:37 上线。</font>"), line2
    assert "原入口" not in line2

    # 未修好不走成功模板，仍显示真实失败状态。
    report3 = dict(report, result="未修复（需人工确认）", published={"ok": False})
    line3 = [x for x in selfheal.build_message(report3).splitlines() if "修复结果" in x][0]
    assert "<font color='red'>未修复（需人工确认）</font>" in line3, line3
    print("PASS: one canonical green success sentence; supplement prefix preserved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

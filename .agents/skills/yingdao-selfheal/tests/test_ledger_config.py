"""报错台账配置：.env 公共区 FEISHU_LEDGER_* 优先，旧 state/error_sheet.json 兼容兜底。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="ledger-config-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        rt = Path(tmp)
        (rt / "state").mkdir(parents=True, exist_ok=True)
        sys.path.insert(0, str(SCRIPTS))
        import check_env
        import error_ledger

        # 1) 两处都没配 -> 空配置；自检要报 BAD。
        assert error_ledger.load_sheet_config() == {}
        check_env.results.clear()
        check_env.check_ledger()
        assert any(level == check_env.BAD for level, _item, _note in check_env.results), check_env.results

        # 2) 旧版 state/error_sheet.json 没有 .env 配置时继续生效（向后兼容）。
        state_path = rt / "state" / "error_sheet.json"
        state_path.write_text(json.dumps({
            "title": "旧台账",
            "spreadsheet_token": "legacy-token",
            "sheet_id": "legacy-sheet",
            "sheet_name": "旧子表",
            "lark_profile": "legacy-profile",
            "lark_identity": "user",
        }, ensure_ascii=False), encoding="utf-8")
        cfg = error_ledger.load_sheet_config()
        assert cfg["spreadsheet_token"] == "legacy-token", cfg
        assert cfg["sheet_id"] == "legacy-sheet", cfg
        check_env.results.clear()
        check_env.check_ledger()
        assert any(level == check_env.OK and item == "报错台账" for level, item, _note in check_env.results), check_env.results

        # 3) .env 填了 token 就以 .env 为准，不能再把旧 state 的 sheet_id 混进来。
        env_path = rt / ".env"
        env_path.write_text(
            "DISPATCH_BACKEND=local_feishu\n"
            "FEISHU_LEDGER_SPREADSHEET_TOKEN=env-token\n",
            encoding="utf-8",
        )
        cfg = error_ledger.load_sheet_config()
        assert cfg["spreadsheet_token"] == "env-token", cfg
        assert cfg["sheet_id"] == "", cfg
        assert cfg["sheet_name"] == "报错记录", cfg
        assert cfg["lark_profile"] == "rpa-selfheal", cfg
        assert cfg["lark_identity"] == "user", cfg

        # 4) 只贴飞书表格 URL 也能解析 token / sheet_id，其余可单独覆盖。
        env_path.write_text(
            'FEISHU_LEDGER_URL="https://example.com/sheets/url-token?sheet=url-sheet"\n'
            "FEISHU_LEDGER_SHEET_NAME=报错记录2\n"
            "FEISHU_LEDGER_LARK_PROFILE=customer-profile\n"
            "FEISHU_LEDGER_LARK_IDENTITY=tenant\n",
            encoding="utf-8",
        )
        cfg = error_ledger.load_sheet_config()
        assert cfg == {
            "spreadsheet_token": "url-token",
            "sheet_id": "url-sheet",
            "sheet_name": "报错记录2",
            "lark_profile": "customer-profile",
            "lark_identity": "tenant",
        }, cfg

        # 4a) 只填 URL 也够：token / sheet_id 从 URL 解析，其余走默认值。
        env_path.write_text(
            "FEISHU_LEDGER_URL=https://example.com/sheets/only-url-token?sheet=only-url-sheet\n",
            encoding="utf-8",
        )
        cfg = error_ledger.load_sheet_config()
        assert cfg == {
            "spreadsheet_token": "only-url-token",
            "sheet_id": "only-url-sheet",
            "sheet_name": "报错记录",
            "lark_profile": "rpa-selfheal",
            "lark_identity": "user",
        }, cfg

        # 4b) URL 填错时不能静默回退到旧 state，应该以空 token 让自检报 BAD。
        env_path.write_text("FEISHU_LEDGER_URL=https://example.com/wiki/not-a-sheet\n", encoding="utf-8")
        cfg = error_ledger.load_sheet_config()
        assert cfg["spreadsheet_token"] == "", cfg
        check_env.results.clear()
        check_env.check_ledger()
        assert any(level == check_env.BAD and item == "报错台账" for level, item, _note in check_env.results), check_env.results

        # 5) 显式 token / sheet_id 优先于 URL 里解析出来的值。
        env_path.write_text(
            "FEISHU_LEDGER_URL=https://example.com/sheets/url-token?sheet=url-sheet\n"
            "FEISHU_LEDGER_SPREADSHEET_TOKEN=explicit-token\n"
            "FEISHU_LEDGER_SHEET_ID=explicit-sheet\n",
            encoding="utf-8",
        )
        cfg = error_ledger.load_sheet_config()
        assert cfg["spreadsheet_token"] == "explicit-token", cfg
        assert cfg["sheet_id"] == "explicit-sheet", cfg

        # 6) 有 sheet_id 时写表不看子表名：先从 workbook-info 查它当前的真实名字。
        env_path.write_text(
            "FEISHU_LEDGER_URL=https://example.com/sheets/write-token?sheet=write-sheet-id\n",
            encoding="utf-8",
        )
        calls = []

        def fake_run_lark(args, stdin=None, timeout=180):
            calls.append((list(args), stdin))
            if "+workbook-info" in args:
                return True, {"ok": True, "data": {"sheets": [
                    {"sheet_id": "other-id", "sheet_name": "别的子表", "row_count": 2},
                    {"sheet_id": "write-sheet-id", "sheet_name": "改过名的台账", "row_count": 9},
                ]}}
            if "+table-put" in args:
                return True, {"ok": True}
            raise AssertionError(args)

        old_run_lark = error_ledger._run_lark
        error_ledger._run_lark = fake_run_lark
        try:
            row = ["1"] + [""] * (len(error_ledger.HEADERS) - 1)
            ok, detail = error_ledger.append_rows_to_sheet([row])
            assert ok, detail
            puts = [c for c in calls if "+table-put" in c[0]]
            assert len(puts) == 1, calls
            payload = json.loads(puts[0][1])
            assert payload["sheets"][0]["name"] == "改过名的台账", payload
        finally:
            error_ledger._run_lark = old_run_lark

        print("PASS: ledger config reads .env public section, parses URL, falls back to legacy state")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

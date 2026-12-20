"""开放平台 job.list 分页：翻完所有页；游标异常/超过安全上限必须报错，不能静默截断。"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    sys.path.insert(0, str(SCRIPTS))
    from yingdao_api import ApiError, YingDaoClient

    begin, end = datetime(2026, 12, 20), datetime(2026, 12, 21)

    class Fake(YingDaoClient):
        def __init__(self, pages):
            super().__init__("ak", "sk")
            self.pages = pages
            self.calls = 0
        def _call(self, name, *, query=None, body=None):
            assert name == "job.list"
            i = self.calls
            self.calls += 1
            return {"data": self.pages(i, body)}

    # 6 页（> 旧上限 5 页）应全部拉回，不能停在 500。
    total_pages = 6
    fake = Fake(lambda i, body: {
        "dataList": [{"jobUuid": f"job-{i:02d}"}],
        "hasData": i < total_pages - 1,
        "nextId": f"cur-{i + 1}" if i < total_pages - 1 else None,
    })
    jobs = fake.list_error_jobs(begin, end, ["error"])
    assert len(jobs) == total_pages and fake.calls == total_pages, (len(jobs), fake.calls)
    assert jobs[-1]["jobUuid"] == "job-05"

    # hasData=true 但 nextId 缺失：不能静默当最后一页返回。
    fake2 = Fake(lambda i, body: {"dataList": [{"jobUuid": "x"}], "hasData": True, "nextId": None})
    try:
        fake2.list_error_jobs(begin, end, ["error"])
    except ApiError as e:
        assert "游标异常" in str(e), e
    else:
        raise AssertionError("hasData=true 但 nextId 缺失应抛 ApiError")

    # 游标不前进同样报错。
    fake3 = Fake(lambda i, body: {"dataList": [{"jobUuid": "x"}], "hasData": True, "nextId": "same"})
    try:
        fake3.list_error_jobs(begin, end, ["error"])
    except ApiError as e:
        assert "游标异常" in str(e), e
    else:
        raise AssertionError("nextId 不前进应抛 ApiError")

    # 达到安全上限仍有下一页：明确失败（由调用方决定不推进游标）。
    fake4 = Fake(lambda i, body: {"dataList": [{"jobUuid": f"j{i}"}], "hasData": True,
                                  "nextId": f"cur-{i + 1}"})
    try:
        fake4.list_error_jobs(begin, end, ["error"], max_pages=2)
    except ApiError as e:
        assert "安全上限" in str(e), e
    else:
        raise AssertionError("超过 max_pages 应抛 ApiError")
    assert fake4.calls == 2, fake4.calls

    # 默认 max_pages 至少 500（不再沿用旧默认 5）。
    import inspect
    assert inspect.signature(YingDaoClient.list_error_jobs).parameters["max_pages"].default == 500
    print("PASS: job.list paginates fully; cursor anomalies / page cap raise ApiError instead of silent truncation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

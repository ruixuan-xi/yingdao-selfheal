"""影刀开放平台「只读」客户端（纯标准库，零第三方依赖）。

接口契约来源：xbot-cli oapi api list / api schema（离线可读）。
本模块只暴露 mutating=false、confirmation=none 的接口；任何写接口
（job.start / job.retry / app.publish 等）都不在能力范围内，调用前会硬拒绝。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any

# 允许调用的只读端点白名单（来自 oapi api list，mutating=false）
READONLY_ENDPOINTS: dict[str, tuple[str, str]] = {
    "auth.token":        ("GET",  "/oapi/token/v2/token/create"),
    "job.list":          ("POST", "/oapi/dispatch/v2/job/list"),
    "job.status":        ("POST", "/oapi/dispatch/v2/job/query"),
    "log.search":        ("POST", "/oapi/dispatch/v2/job/log/search"),
    "app.records":       ("POST", "/oapi/app/open/query/pageRunRecordData"),
    "app.online-detail": ("GET",  "/oapi/app/open/query/appOnlineDetailWithParam"),
}

DATETIME_FMT = "%Y-%m-%d %H:%M:%S"


class ApiError(Exception):
    """只读接口调用失败（网络、鉴权或业务码）。"""


class YingDaoClient:
    def __init__(
        self,
        ak: str,
        sk: str,
        base_url: str = "https://api.yingdao.com",
        timeout: int = 15,
        logger: Any = None,
    ) -> None:
        self.ak = ak
        self.sk = sk
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.log = logger
        self._token: str | None = None
        self._token_expire_at: float = 0.0

    def _debug(self, msg: str) -> None:
        if self.log:
            self.log.debug(msg)

    @staticmethod
    def _payload(result: dict) -> dict:
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    def _raw(self, method: str, url: str, *, body: dict | None = None,
             headers: dict | None = None) -> dict:
        data = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise ApiError("HTTP %s %s" % (exc.code, exc.reason)) from exc
        except urllib.error.URLError as exc:
            raise ApiError("网络不可达: %s" % exc.reason) from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError("响应不是合法 JSON") from exc

    def _call(self, name: str, *, query: dict | None = None,
              body: dict | None = None) -> dict:
        # 防呆：白名单之外的接口一律拒绝，避免误触写操作
        if name not in READONLY_ENDPOINTS:
            raise ApiError("拒绝调用非只读接口: %s" % name)
        method, path = READONLY_ENDPOINTS[name]
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers: dict[str, str] = {}
        if name != "auth.token":
            headers["Authorization"] = "Bearer " + self.access_token()
        result = self._raw(method, url, body=body, headers=headers)
        if not isinstance(result, dict):
            raise ApiError("%s 返回结构异常" % name)
        if result.get("success") is False:
            raise ApiError("%s 业务失败 msg=%s" % (name, result.get("msg")))
        code = result.get("code")
        if isinstance(code, int) and code != 200:
            raise ApiError("%s 业务码=%s msg=%s" % (name, code, result.get("msg")))
        return result

    def access_token(self) -> str:
        """GET /oapi/token/v2/token/create?accessKeyId=..&accessKeySecret=..

        accessToken 最长 2 小时；未过期时服务端返回老 token。
        """
        if self._token and time.time() < self._token_expire_at - 60:
            return self._token
        result = self._call(
            "auth.token",
            query={"accessKeyId": self.ak, "accessKeySecret": self.sk},
        )
        data = self._payload(result)
        token = data.get("accessToken")
        if not token:
            raise ApiError("鉴权未返回 accessToken（检查 AK/SK 与开放平台是否开通）")
        self._token = str(token)
        expires = int(data.get("expiresIn") or 7200)
        self._token_expire_at = time.time() + max(60, min(expires, 7200))
        self._debug("accessToken 已获取")
        return self._token

    def list_error_jobs(self, begin: datetime, end: datetime, statuses: list[str],
                        size: int = 100, max_pages: int = 500) -> list[dict]:
        """分页拉取窗口内全部异常 job（一直翻到 hasData=false）。

        不完整结果不能静默返回：游标异常或超过安全上限（默认 500 页 = 5 万条）时
        抛 ApiError，让调用方不要推进轮询游标，下一轮重试。
        """
        jobs: list[dict] = []
        cursor: Any = None
        for page in range(1, max_pages + 1):
            body: dict[str, Any] = {
                "statusList": statuses,
                "triggerTimeBegin": begin.strftime(DATETIME_FMT),
                "triggerTimeEnd": end.strftime(DATETIME_FMT),
                "cursorDirection": "next",
                "size": size,
            }
            if cursor is not None:
                body["cursorId"] = cursor
            result = self._call("job.list", body=body)
            data = self._payload(result)
            rows = data.get("dataList") or []
            if isinstance(rows, list):
                jobs.extend([r for r in rows if isinstance(r, dict)])
            if not data.get("hasData"):
                return jobs
            next_id = data.get("nextId")
            if next_id is None or next_id == cursor:
                raise ApiError(
                    f"job.list 分页游标异常（第 {page} 页 hasData=true 但 nextId 缺失或未前进），结果可能不完整")
            cursor = next_id
        raise ApiError(
            f"job.list 超过分页安全上限 {max_pages} 页（每页 {size} 条），结果可能不完整；"
            "已放弃本次拉取（不推进轮询游标），请缩小时间窗或调大 max_pages")

    def job_status(self, job_uuid: str) -> dict:
        """返回 remark（异常备注）、screenshotUrl（截屏）、robotName 等。"""
        return self._payload(self._call("job.status", body={"jobUuid": job_uuid}))

    def job_logs(self, job_uuid: str, page: int = 1, size: int = 50) -> dict:
        """日志取不到（机器人离线/查询超时）时降级为证据缺口，不抛给主流程。"""
        try:
            result = self._call(
                "log.search",
                body={"jobUuid": job_uuid, "page": page, "size": size},
            )
        except ApiError as exc:
            return {"available": False, "reason": str(exc), "logs": []}
        data = self._payload(result)
        raw = data.get("logs") or []
        if isinstance(raw, dict):
            raw = [raw]
        logs: list[dict] = []
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, dict):
                logs.append({
                    "time": item.get("time"),
                    "level": item.get("level"),
                    "text": str(item.get("text") or "")[:500],
                })
        return {"available": True, "reason": "", "logs": logs}

    def app_records(self, app_id: str | None, days: int = 7,
                    size: int = 50) -> dict:
        """近 N 天运行记录，用于判断是否首次/间歇；接口限制跨度 <= 7 天。"""
        days = max(1, min(days, 7))
        now = datetime.now()
        begin = now - timedelta(days=days) + timedelta(minutes=1)
        body: dict[str, Any] = {
            "minTime": begin.strftime(DATETIME_FMT),
            "maxTime": now.strftime(DATETIME_FMT),
            "page": 1,
            "size": size,
        }
        if app_id:
            body["appId"] = app_id
        try:
            result = self._call("app.records", body=body)
        except ApiError as exc:
            return {"available": False, "reason": str(exc), "days": days,
                    "total": 0, "error_in_page": 0}
        data = self._payload(result)
        page_dto = data.get("pageDTO") or {}
        rows = data.get("result") or []
        if not isinstance(rows, list):
            rows = []
        total = int(page_dto.get("total") or len(rows))
        error = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            blob = " ".join(
                str(row.get(k) or "")
                for k in ("runStatus", "runStatusDesc", "runScene")
            ).lower()
            if any(k in blob for k in ("error", "fail", "失败", "异常", "错误")):
                error += 1
        return {"available": True, "reason": "", "days": days,
                "total": total, "error_in_page": error}

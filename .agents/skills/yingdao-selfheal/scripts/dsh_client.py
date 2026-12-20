"""DSH (DeepSeek Harness) HTTP 客户端 —— 纯 Python 实现。

依赖：仅标准库（urllib）。若本机装了 requests，可把 USE_REQUESTS 改成 True，
     走 requests 分支，逻辑完全一致。

两步，和其他智能体平台一致（create conversation → execute）：

    sid  = client.create_conversation(workspace_id, title="【2026-12-14】RPA自愈")  # title 可选
    text = client.execute({                           # 唯一写法：一个字典
        "sessionId": sid,
        "content": "下午好",
        "attachments": [],
    })

发送只有 `execute(dict)` 一种形状；会话 id 由调用方持有并回传。

对应 skill: `dsh-api-client`（目录由 `DSH_HOME` 或用户主目录推导）
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

USE_REQUESTS = False  # 需 pip install requests

DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
ENDPOINT_FILE = DSH_HOME / ".dsh-api" / "endpoint.json"
ADMIN_CONFIG_FILE = DSH_HOME / ".dsh-api" / "gateway-config.json"


class DshError(RuntimeError):
    """DSH 返回错误时抛出，带 HTTP 状态码与原始响应体。"""

    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


# ---------------------------------------------------------------- 传输层


def _request(method: str, url: str, api_key: str, payload: dict | None = None,
             timeout: int = 60) -> Any:
    """发一个 JSON 请求，返回解析后的 JSON。401 是纯文本，也一并处理。"""
    data = None
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    if payload is not None:
        # 关键：显式 UTF-8 编码，避免中文乱码
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    if USE_REQUESTS:
        import requests

        resp = requests.request(method, url, headers=headers, data=data, timeout=timeout)
        status, text = resp.status_code, resp.text
    else:
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status, text = resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode("utf-8", "replace")

    if status >= 400:
        raise DshError(status, text)
    return json.loads(text) if text.strip() else {}


# ---------------------------------------------------------------- 配置读取


def load_base_url() -> str:
    """读 endpoint.json。DSH 每次启动端口都会变，绝不能硬编码。"""
    if not ENDPOINT_FILE.exists():
        raise FileNotFoundError(
            f"找不到 {ENDPOINT_FILE}：DSH 网关插件可能没装或没启动过。"
        )
    cfg = json.loads(ENDPOINT_FILE.read_text(encoding="utf-8"))
    if not cfg.get("enabled", False):
        raise RuntimeError(
            f"网关业务端点已关闭（enabled=false）。先 POST {cfg['baseUrl']}"
            f"{cfg.get('controlPrefix', '/api/dsh/_gw')}/toggle 打开。"
        )
    return cfg["baseUrl"].rstrip("/")


def load_admin_token() -> str:
    """adminToken 是随机串，必须从运行中的网关配置读取，不要写死在代码或提交到仓库。"""
    cfg = json.loads(ADMIN_CONFIG_FILE.read_text(encoding="utf-8"))
    return cfg["adminToken"]


# ---------------------------------------------------------------- 客户端


class DshClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 admin_token: str | None = None):
        self.base = (base_url or load_base_url()).rstrip("/")
        # 只传 api_key 的调用方不应该因为 gateway-config.json 不可读而全部失败。
        # admin token 延迟到真正调用 _admin() 时再读。
        self._admin_token = admin_token
        self.key = api_key  # 用户 apiKey，业务端点用

    @property
    def admin(self) -> str:
        if not self._admin_token:
            self._admin_token = load_admin_token()
        return self._admin_token

    @admin.setter
    def admin(self, value: str | None) -> None:
        self._admin_token = value

    # -- 底层
    def _admin(self, method: str, path: str, payload: dict | None = None) -> Any:
        return _request(method, self.base + path, self.admin, payload)

    def _user(self, method: str, path: str, payload: dict | None = None) -> Any:
        if not self.key:
            raise RuntimeError("这个操作需要用户 apiKey，构造时传 api_key=...")
        return _request(method, self.base + path, self.key, payload, timeout=120)

    # -- 管理类
    def status(self) -> dict:
        return self._admin("GET", "/api/dsh/_gw/status")

    def health(self) -> dict:
        return self._admin("GET", "/api/dsh/health")

    def list_workspaces(self) -> list[dict]:
        return self._admin("GET", "/api/dsh/workspaces")

    def get_or_create_workspace(self, path: str | Path, name: str | None = None) -> dict:
        """同一 path 重复创建会 400，所以先按 path 查一遍。"""
        target = str(Path(path).resolve()).replace("\\", "/")
        for ws in self.list_workspaces():
            if str(ws.get("path", "")).replace("\\", "/").rstrip("/") == target.rstrip("/"):
                return ws
        return self._admin("POST", "/api/dsh/workspaces",
                           {"path": target, "name": name or Path(path).name})

    def create_user(self, name: str) -> dict:
        """返回 {id, name, apiKey, createdAt}。apiKey 只在这里出现一次，务必存下来。"""
        return self._admin("POST", "/api/dsh/users", {"name": name})

    def list_users(self) -> list[dict]:
        return self._admin("GET", "/api/dsh/users")

    # -- 业务类
    def models(self) -> dict:
        return self._user("GET", "/api/dsh/models")

    def create_session(self, workspace_id: str, agent_preset: str | None = None) -> dict:
        """在工作区里新建一个会话，返回 {sessionId, workspaceId}。

        网关只提供「建会话」这个原语；什么时候建、之后把哪些任务送进去，
        由调用方自己决定（见本文件末尾的 SessionManager）。
        """
        body: dict[str, Any] = {"workspaceId": workspace_id}
        if agent_preset:
            body["agentPreset"] = agent_preset
        return self._user("POST", "/api/dsh/sessions", body)

    def rename_session(self, session_id: str, title: str) -> dict:
        """给会话改标题。

        DSH 的标题默认由 `session-title` 插件根据第一条消息自动概括，日期等前缀
        容易被丢掉。这里走网关的本地补丁路由 `POST /api/dsh/sessions/rename`
        （见 `.agents/skills/yingdao-selfheal/setup/patches/dsh-api-gateway/gateway_session_rename.py`）。

        网关没打补丁时该路由不存在（404），调用方可以忽略——只是标题没改成。
        """
        return self._user("POST", "/api/dsh/sessions/rename",
                          {"sessionId": session_id, "title": title})

    def submit(self, workspace_id: str, prompt: str, *,
               provider: str | None = None, model: str | None = None,
               max_tokens: int | None = None,
               images: list[dict] | None = None,
               session_id: str | None = None, mode: str | None = None) -> dict:
        body: dict[str, Any] = {"workspaceId": workspace_id, "prompt": prompt}
        if session_id:
            body["sessionId"] = session_id
        if mode:
            if mode not in ("followup", "steer"):
                raise ValueError("mode 只能是 followup 或 steer")
            body["mode"] = mode
        # provider 和 model 必须成对出现，否则 400
        if provider and model:
            body["provider"], body["model"] = provider, model
        elif provider or model:
            raise ValueError("provider 和 model 必须成对传")
        if max_tokens:
            body["maxTokens"] = max_tokens
        if images:
            body["images"] = images
        return self._user("POST", "/api/dsh/task", body)

    def task(self, task_id: str) -> dict:
        return self._user("GET", f"/api/dsh/task/{task_id}")

    def wait(self, task_id: str, timeout: float = 600,
             interval: float = 3.0) -> dict:
        """轮询到 done 或超时。超时不抛异常，返回最后一次快照。"""
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            last = self.task(task_id)
            if last.get("status") == "done":
                return last
            time.sleep(interval)
        return last

    def execute(self, payload: dict, *, timeout: float = 600,
                interval: float = 3.0) -> str:
        """唯一发送写法：一个字典，键是 `sessionId` / `content` / `attachments`。

        ```python
        client.execute({"sessionId": sid, "content": "下午好", "attachments": []})
        client.execute({
            "sessionId": sid,
            "content": "读一下附件，告诉我它有多少行",
            "attachments": [
                "D:/docs/报告.pdf",                                  # 本机路径，自动补 filename
                {"url": "https://example.com/a.md", "filename": "a.md"},
                {"url": "data:image/png;base64,…", "filename": "shot.png"},
            ],
        })
        ```

        `attachments` 必填（没有就写 `[]`）；元素可以是本机路径字符串或
        `{"url", "filename"}`，`url` 支持 `data:` / `http(s)` / 本机绝对路径。
        图片会作为视觉输入随消息发出；其它文件落到工作区 `.dsh-uploads/`，路径自动追加到 prompt。
        """
        if not isinstance(payload, dict):
            raise TypeError("execute() 只接受一个字典：{sessionId, content, attachments}")
        session_id = payload.get("sessionId") or payload.get("session_id")
        if not session_id:
            raise ValueError("字典里必须带 sessionId")
        if "attachments" not in payload:
            raise ValueError("字典里必须带 attachments（没有附件就写 []）")

        body: dict[str, Any] = {
            "content": payload.get("content", ""),
            "attachments": [],
        }
        if payload.get("workspaceId"):
            body["workspaceId"] = payload["workspaceId"]

        for a in payload.get("attachments") or []:
            if isinstance(a, (str, Path)):
                p = Path(a).resolve()
                body["attachments"].append({"url": str(p), "filename": p.name})
            else:
                body["attachments"].append(a)

        t = self._user("POST", f"/api/dsh/conversations/{session_id}/execute", body)
        print(f"[dsh] taskId={t['taskId']} model={t.get('model')}")
        result = self.wait(t["taskId"], timeout=timeout, interval=interval)
        if result.get("status") != "done":
            raise TimeoutError(f"任务未在 {timeout}s 内完成，taskId={t['taskId']}")
        return self._text_of(result)

    @staticmethod
    def _text_of(result: dict) -> str:
        """从任务快照里取 assistant 的最终文本（跳过 <system-reminder> 注入的 user 消息）。"""
        text = result.get("output") or ""
        if text:
            return text
        for msg in reversed(result.get("messages") or []):
            if msg.get("role") == "assistant" and (msg.get("text") or "").strip():
                return msg["text"]
        return ""

    def create_conversation(self, workspace_id: str, title: str | None = None) -> str:
        """建一条会话，返回它的 id（对齐其他平台「先建会话，再执行」的第一步）。

        建完顺手 `/sessions/attach` 挂回工作区：侧边栏只按工作区记录里的
        sessionIds 分组，不挂就会掉进「未分组」。

        title 可选：DSH 默认会自动概括标题（日期常被丢掉）；传了 title 就显式改名。
        改名失败不影响建会话本身。

        ⚠️ DSH 的「新会话」会**复用空白的命名会话**：建完不马上发消息，
        用户点「新会话」时可能被这条空白会话接走，标题也会沿用这里的 title。
        所以建完应立即使用；纯预建空会话不要做。
        """
        sid = self.create_session(workspace_id)["sessionId"]
        if title:
            try:
                self.rename_session(sid, title)
            except Exception:  # noqa: BLE001
                pass  # 改名只是锦上添花：超时/没打补丁都不能把已建好的会话报成失败
        try:
            self._user("POST", "/api/dsh/sessions/attach",
                       {"workspaceId": workspace_id, "sessionId": sid})
        except Exception:  # noqa: BLE001
            pass  # 只是侧边栏分组，超时/挂不上都不影响对话
        return sid

    def upload_file(self, workspace_id: str, file: str | Path | bytes,
                    name: str | None = None, dir: str | None = None) -> dict:
        """把文件传到工作区（落在 `<workspace>/.dsh-uploads/`），返回文件信息。

        返回 dict 至少含 `path`（绝对路径）与 `relativePath`（相对工作区）。
        把 `relativePath` 写进 prompt，agent 就会用文件工具去读它——这是图片之外的
        文件（PDF/Word/Excel/zip…）唯一的传递方式：网关没有通用附件接口。
        """
        if isinstance(file, (str, Path)):
            raw = Path(file).read_bytes()
            filename = name or Path(file).name
        else:
            raw = file
            filename = name or "file.bin"
        body: dict[str, Any] = {
            "workspaceId": workspace_id,
            "name": filename,
            "data": base64.b64encode(raw).decode("ascii"),
        }
        if dir:
            body["dir"] = dir
        return self._user("POST", "/api/dsh/files", body)

    def memory(self, workspace_id: str, session_id: str | None = None) -> Any:
        path = f"/api/dsh/memory?workspace={workspace_id}"
        if session_id:
            path += f"&sessionId={session_id}"
        return self._user("GET", path)

    def clear_memory(self, workspace_id: str) -> Any:
        return self._user("DELETE", f"/api/dsh/memory?workspace={workspace_id}")

    def cancel(self, task_id: str) -> Any:
        """仅把记录从内存排队表移除，不会真的打断执行。"""
        return self._user("POST", f"/api/dsh/task/{task_id}/cancel")


# ---------------------------------------------------------------- 示例


def demo() -> None:
    admin = DshClient()                                   # 只用 adminToken

    users = admin.list_users()
    me = next((u for u in users if u["name"] == "demo-user"), None) or \
        admin.create_user("demo-user")

    ws = admin.get_or_create_workspace(
        r"D:\work\rpa-workspace", name="rpa")

    client = DshClient(api_key=me["apiKey"])               # 业务操作用 apiKey
    print("可用模型:", json.dumps(client.models(), ensure_ascii=False)[:300])

    # 第一步：建会话，拿 id（对应其他平台的 POST /conversations）
    # title 可选：不传就由 DSH 自动概括；传了就显式改名（需要网关改名补丁）
    title = f"{time.strftime('%Y-%m-%d')} | RPA自愈"
    sid = client.create_conversation(ws["id"], title=title)
    print("会话 id:", sid)

    # 第二步：唯一写法 —— sessionId / content / attachments 一个字典
    print("DSH 回复:", client.execute({
        "sessionId": sid,
        "content": "下午好",
        "attachments": [],
        # "attachments": [r"D:\docs\报告.pdf"],   # 有附件时这样写（或 http(s) URL / data: URI）
    }, timeout=180))


if __name__ == "__main__":
    demo()

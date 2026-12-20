#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkOS → 本地 DSH 的最小桥接服务。

这里只保留 WorkOS 自愈/闲聊中继需要的五个接口；旧版 selfheal 云端的
pull_failures / diagnose / apply_repair / edit_flow / publish / snapshot / UI
等入口已经整体移除。修复与发布只由 DSH Agent 按 SKILL.md 调用 xbot-cli 完成。

接口（全部 POST JSON，Header: X-Bridge-Token 或 Authorization: Bearer）：
  /local.selfheal.submit    {job_uuid}
  /local.selfheal.status    {job_uuid, wait_seconds?}
  /local.selfheal.followup  {job_uuid, message?, attachments?}
  /local.selfheal.chat.new  {message?, attachments?}
  /local.selfheal.chat.send {chat_id, message?, attachments?}
GET /health

鉴权：
  · BRIDGE_TOKEN：本机管理员 token，可调用上述接口与 /health 详情；
  · WORKOS_BRIDGE_TOKEN：只允许上述五个 /local.selfheal.* 接口。

用法：
  python bridge.py serve       # 起本地服务（只绑回环，由 SSH 反向隧道暴露）
  python bridge.py selfcheck   # 打印配置与本地依赖状态
  python bridge.py call local.selfheal.status '{"job_uuid":"..."}'
"""
from __future__ import annotations

import hmac
import json
import os
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import selfheal  # noqa: E402

from selfheal_runtime import ENV_FILE  # noqa: E402

MAX_BODY = 64 * 1024
DEFAULT_PORT = 8793
WORKOS_PATHS = {
    "/local.selfheal.submit",
    "/local.selfheal.status",
    "/local.selfheal.followup",
    "/local.selfheal.chat.new",
    "/local.selfheal.chat.send",
}


# ---------------------------------------------------------------- 配置
def load_cfg() -> dict:
    """环境变量优先，其次 .env；只认白名单键。"""
    cfg: dict[str, str] = {}
    if ENV_FILE.exists():
        cfg.update(selfheal.load_env(ENV_FILE))
    for k in ("BRIDGE_TOKEN", "BIND_HOST", "BIND_PORT", "WORKOS_BRIDGE_TOKEN"):
        v = os.environ.get(k)
        if v is not None and v != "":
            cfg[k] = v
    return cfg


def dispatch(path: str, body: dict) -> tuple[int, dict]:
    """只路由 WorkOS 中继接口；其他旧 local.* 接口一律 404。"""
    if path not in WORKOS_PATHS:
        return 404, {"ok": False, "error": f"unknown method: {path}"}
    import workos_relay
    if path == "/local.selfheal.submit":
        return 200, workos_relay.api_submit(body)
    if path == "/local.selfheal.status":
        return 200, workos_relay.api_status(body)
    if path == "/local.selfheal.chat.new":
        import workos_chat
        return 200, workos_chat.api_new(body)
    if path == "/local.selfheal.chat.send":
        import workos_chat
        return 200, workos_chat.api_send(body)
    return 200, workos_relay.api_followup(body)


def make_handler(cfg: dict):
    token = (cfg.get("BRIDGE_TOKEN") or "").strip()
    workos_token = (cfg.get("WORKOS_BRIDGE_TOKEN") or "").strip()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

        def _reply(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth_ok(self, allow_workos: bool = False) -> bool:
            if not token:
                return True
            got = (self.headers.get("X-Bridge-Token") or "").strip()
            if not got:
                auth = self.headers.get("Authorization") or ""
                got = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if got and hmac.compare_digest(got, token):
                return True
            # 专用 WorkOS token 只放行五个 selfheal 中继接口。
            return bool(allow_workos and workos_token and got
                        and hmac.compare_digest(got, workos_token))

        def do_GET(self) -> None:
            path = self.path.split("?")[0].rstrip("/") or "/"
            if path == "/health":
                # 无 token 只给「活着吗」，账号等信息必须带 token 才返回。
                if not self._auth_ok():
                    self._reply(200, {"ok": True, "service": "local-bridge", "auth": False})
                    return
                self._reply(200, {"ok": True, "service": "local-bridge", "auth": True,
                                  "account": selfheal.shadowbot_account(),
                                  "time": datetime.now().isoformat(timespec="seconds")})
                return
            # 旧 /ui、/local.job 等 GET 入口已移除。
            self._reply(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            path = self.path.split("?")[0].rstrip("/") or "/"

            if not self._auth_ok(path in WORKOS_PATHS):
                self._reply(401, {"ok": False, "error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                self._reply(400, {"ok": False, "error": "invalid body size"})
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._reply(400, {"ok": False, "error": "invalid json"})
                return
            if not isinstance(body, dict):
                self._reply(400, {"ok": False, "error": "body must be object"})
                return
            try:
                code, obj = dispatch(path, body)
            except ValueError as e:
                code, obj = 400, {"ok": False, "error": "bad_request", "message": str(e)}
            except Exception as e:  # noqa: BLE001
                code, obj = 500, {"ok": False, "error": "internal", "message": f"{type(e).__name__}: {e}"}
            self._reply(code, obj)

    return Handler


def run_serve(cfg: dict) -> int:
    host = (cfg.get("BIND_HOST") or "127.0.0.1").strip()
    port = int(cfg.get("BIND_PORT") or DEFAULT_PORT)
    if not (cfg.get("BRIDGE_TOKEN") or "").strip():
        print("× BRIDGE_TOKEN 未配置，拒绝启动。请在 .env 或环境变量里设置。")
        return 2
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(f"! 注意：绑定在 {host}，非回环地址。确认这是你有意为之。")
    try:
        import workos_chat
        workos_chat.ensure_worker()
    except Exception as e:  # noqa: BLE001
        print(f"! WorkOS DSH 对话轮询线程启动失败：{type(e).__name__}: {e}", flush=True)
    srv = ThreadingHTTPServer((host, port), make_handler(cfg))
    print(f"local-bridge 已启动：http://{host}:{port}（仅 WorkOS 中继接口）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def selfcheck() -> int:
    cfg = load_cfg()
    print("=== 配置")
    print("  BRIDGE_TOKEN:", "已配置" if (cfg.get("BRIDGE_TOKEN") or "").strip() else "缺失")
    print("  WORKOS_BRIDGE_TOKEN:", "已配置" if (cfg.get("WORKOS_BRIDGE_TOKEN") or "").strip() else "未配置")
    print("  BIND:", f"{cfg.get('BIND_HOST') or '127.0.0.1'}:{cfg.get('BIND_PORT') or DEFAULT_PORT}")
    print("=== 依赖")
    print("  修复账号:", selfheal.repair_account() or "未识别")
    print("  接口范围:", ", ".join(sorted(WORKOS_PATHS)))
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    if cmd == "serve":
        return run_serve(load_cfg())
    if cmd == "selfcheck":
        return selfcheck()
    if cmd == "call":
        method = sys.argv[2] if len(sys.argv) > 2 else ""
        raw = sys.argv[3] if len(sys.argv) > 3 else "{}"
        code, obj = dispatch("/" + method.lstrip("/"), json.loads(raw))
        print(json.dumps(obj, ensure_ascii=False, indent=2))
        return 0 if code == 200 else 1
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python
"""生成可导入 WorkOS「自定义连接器」的 OpenAPI 文件。

读取运行目录 .env 的 BRIDGE_PUBLIC_URL（或同名环境变量），写到
state/workos-selfheal-openapi.yaml。

注意：WorkOS 自定义连接器导入时只把 servers.url 的 scheme+host 当作 Base URL，
会丢掉 URL 的路径部分（例如 https://<你的域名>/rpa-bridge 会显示成 https://<你的域名>）。
所以这里把 origin 填进 servers.url，把 /rpa-bridge 这样的路径前缀拼到每个 path 上；
这样 Base URL 显示域名是正常的，实际请求仍是 https://<你的域名>/rpa-bridge/local.selfheal.*。
文件只包含接口描述和认证头名称，不包含 token 值，可安全上传到 WorkOS。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import selfheal  # noqa: E402
from selfheal_runtime import STATE_DIR  # noqa: E402


def public_url() -> str:
    v = (os.environ.get("BRIDGE_PUBLIC_URL") or "").strip()
    if not v:
        v = (selfheal.load_env(selfheal.FEISHU_ENV).get("BRIDGE_PUBLIC_URL") or "").strip()
    return v.rstrip("/")


def split_public_url(url: str) -> tuple[str, str]:
    """把 BRIDGE_PUBLIC_URL 拆成 (origin, 路径前缀)。"""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"BRIDGE_PUBLIC_URL 不是合法 http(s) URL：{url!r}")
    origin = f"{parts.scheme}://{parts.netloc}"
    prefix = parts.path.rstrip("/")
    if prefix and not prefix.startswith("/"):
        prefix = "/" + prefix
    return origin, prefix


def main() -> int:
    url = public_url()
    if not url:
        print(json.dumps({"ok": False, "error": "缺 BRIDGE_PUBLIC_URL（运行目录 .env 或环境变量）"},
                         ensure_ascii=False))
        return 2
    try:
        origin, prefix = split_public_url(url)
    except ValueError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 2
    template = (BASE.parent / "templates" / "workos-selfheal-openapi.yaml").read_text(encoding="utf-8")
    out = STATE_DIR / "workos-selfheal-openapi.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    text = template.replace("__BRIDGE_ORIGIN__", origin).replace("__BRIDGE_PREFIX__", prefix)
    out.write_text(text, encoding="utf-8")
    print(json.dumps({"ok": True, "path": str(out), "base_url": origin,
                      "path_prefix": prefix or "/"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

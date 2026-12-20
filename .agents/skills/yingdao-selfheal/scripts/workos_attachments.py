"""WorkOS → 本地 DSH 的图片 / 文件附件。

WorkOS 的 connector 工具只传 JSON。``attachments`` 数组的每一项支持两种来源：

1. HTTP(S) 下载地址（推荐，WorkOS 给一个可下载的链接，最好是短时签名 URL）::

       {"url": "https://.../shot.png", "filename": "shot.png", "media_type": "image/png"}

2. 飞书消息资源（WorkOS 若拿得到 message_id 与 image_key/file_key）::

       {"message_id": "om_xxx", "image_key": "img_xxx"}
       {"message_id": "om_xxx", "file_key": "file_xxx", "filename": "report.pdf"}

下载后保存到 ``<运行目录>/uploads/workos/<日期>/...``，做大小与类型校验。
图片会转成 DSH /api/dsh/task 的 ``images`` 字段（base64 + mediaType），
其它文件通过 /api/dsh/files 上传到工作区，并把相对路径附加到消息末尾。
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import mimetypes
import os
import re
import socket
import ssl
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

from selfheal_runtime import RUNTIME_HOME

UPLOAD_ROOT = RUNTIME_HOME / "uploads" / "workos"

MAX_ATTACHMENTS = 8
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_FILE_BYTES = 24 * 1024 * 1024
MAX_TOTAL_BYTES = 24 * 1024 * 1024
MAX_REDIRECTS = 4

# DSH gateway /api/dsh/task 的 images 只接受这四种媒体类型（见 dsh-api-gateway host.js）
IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class AttachmentError(ValueError):
    """附件无效（参数、下载、大小、类型等），可以直接回给 WorkOS。"""


def _sniff_media_type(data: bytes, hint: str = "") -> str:
    """优先按文件魔数判断图片，其次用 Content-Type / 扩展名猜测。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    hint = (hint or "").split(";")[0].strip().lower()
    if hint and hint != "application/octet-stream":
        return hint
    return ""


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    name = os.path.basename(str(name or "").strip()) or fallback
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", name).strip(" .") or fallback
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = (stem[: 120 - len(ext)] if len(ext) < 20 else stem[:120]) + (ext if len(ext) < 20 else "")
    return name


def _url_filename(url: str) -> str:
    try:
        return unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    except Exception:  # noqa: BLE001
        return ""


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_REDIRECT_STATUS = (301, 302, 303, 307, 308)


def _ascii_host(host: str) -> str:
    """把域名规范成 IDNA ASCII（IP 字面量原样返回）。"""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        try:
            return host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise AttachmentError(f"URL 主机名不合法：{host!r}（{exc}）")


def _resolve_public_ips(host: str, port: int) -> list[str]:
    """解析并校验主机的全部地址，返回可用的已校验 IP 列表。

    只允许全局单播地址；显式拒绝 CGNAT（100.64.0.0/10，含 Tailscale/部分云 metadata）、
    私网、回环、链路本地、组播、保留地址和 IPv4-mapped IPv6 里的非公网地址。
    任何一条解析结果不合法都整体拒绝（避免攻击者用多 A 记录绕过）。
    """
    if not host:
        raise AttachmentError("URL 缺少主机名")
    allow_private = (os.environ.get("WORKOS_ATTACHMENT_ALLOW_PRIVATE") or "").strip() == "1"
    raw: list[str] = []
    if "%" in host:
        raise AttachmentError(f"URL 主机名不能带 zone id：{host}")
    try:
        ipaddress.ip_address(host)
        raw = [host]
    except ValueError:
        try:
            infos = socket.getaddrinfo(_ascii_host(host), port, type=socket.SOCK_STREAM)
        except Exception as exc:  # noqa: BLE001
            raise AttachmentError(f"无法解析 URL 主机名 {host}: {exc}")
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            if addr and addr not in raw:
                raw.append(addr)
    if not raw:
        raise AttachmentError(f"无法解析 URL 主机名 {host}")
    out: list[str] = []
    for addr in raw:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise AttachmentError(f"URL 解析结果不是有效 IP：{addr!r}") from exc
        # IPv4-mapped IPv6（::ffff:127.0.0.1 / ::ffff:100.64.0.1）按 IPv4 再判一次。
        check = getattr(ip, "ipv4_mapped", None) or ip
        bad = (not check.is_global or check.is_private or check.is_loopback
               or check.is_link_local or check.is_multicast or check.is_reserved
               or check.is_unspecified)
        if isinstance(check, ipaddress.IPv4Address) and check in _CGNAT_NET:
            bad = True
        if bad and not allow_private:
            raise AttachmentError(f"URL 指向非公网地址（{addr}），拒绝下载")
        text = str(check)
        if text not in out:
            out.append(text)
    return out


def _check_public_host(url: str) -> None:
    """兼容旧调用：校验 URL 主机的全部解析地址都是公网地址。"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    _resolve_public_ips(_ascii_host(host), port)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """TCP 只连已校验过的 IP；HTTP Host 仍用原域名。"""

    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        self._create_connection = (
            lambda address, timeout, source: socket.create_connection(
                (self._pinned_ip, address[1]), timeout, source))
        super().connect()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TLS 只连已校验 IP；证书校验与 SNI 仍绑定原始域名。"""

    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self):
        self._create_connection = (
            lambda address, timeout, source: socket.create_connection(
                (self._pinned_ip, address[1]), timeout, source))
        super().connect()


def _download_url(url: str, max_bytes: int) -> tuple[bytes, str]:
    """下载一个 http(s) URL；全程只连接本次解析并校验过的 IP。

    不再使用 requests：避免环境代理、自动重定向和二次 DNS 解析导致 DNS rebinding。
    每一跳重定向都重新解析+校验，并重新 pin IP；限流读取响应体。
    """
    if not isinstance(url, str) or not url.strip():
        raise AttachmentError("url 不能为空")
    current = url.strip()
    for _ in range(MAX_REDIRECTS + 1):
        try:
            parts = urlsplit(current)
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError as exc:
            raise AttachmentError(f"URL 不合法：{exc}")
        if parts.scheme not in ("http", "https"):
            raise AttachmentError("url 只支持 http/https")
        if parts.username is not None or parts.password is not None:
            raise AttachmentError("URL 不能带用户名/密码")
        host = parts.hostname or ""
        if not host:
            raise AttachmentError("URL 缺少主机名")
        if not (0 < port < 65536):
            raise AttachmentError("URL 端口不合法")
        ascii_host = _ascii_host(host)
        # 只解析一次：拿到全部地址先校验，再固定连第一个校验过的 IP。
        pinned_ip = _resolve_public_ips(ascii_host, port)[0]
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn = (_PinnedHTTPSConnection(ascii_host, port, pinned_ip, timeout=45.0)
                if parts.scheme == "https"
                else _PinnedHTTPConnection(ascii_host, port, pinned_ip, timeout=45.0))
        try:
            try:
                conn.request("GET", path, headers={
                    "User-Agent": "DSH-WorkOS-Bridge/1.0",
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                })
                resp = conn.getresponse()
            except Exception as exc:  # noqa: BLE001
                raise AttachmentError(f"下载失败：{type(exc).__name__}: {exc}")
            if resp.status in _REDIRECT_STATUS:
                loc = resp.getheader("Location")
                if not loc:
                    raise AttachmentError(f"下载失败：HTTP {resp.status} 没有 Location")
                current = urljoin(current, loc)
                continue
            if resp.status != 200:
                raise AttachmentError(f"下载失败：HTTP {resp.status}")
            ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if ctype in ("text/html", "application/xhtml+xml"):
                raise AttachmentError("该 URL 返回 HTML 页面，不是可直接下载的文件")
            data = bytearray()
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise AttachmentError(f"附件超过大小上限（{max_bytes // (1024 * 1024)} MB）")
            except AttachmentError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise AttachmentError(f"下载失败：{type(exc).__name__}: {exc}")
            return bytes(data), ctype
        finally:
            conn.close()
    raise AttachmentError("URL 重定向次数过多")


def _download_feishu_resource(message_id: str, key: str, res_type: str, max_bytes: int) -> tuple[bytes, str]:
    """通过飞书机器人凭据下载消息资源。res_type: image 或 file。"""
    try:
        import requests
    except Exception as exc:  # noqa: BLE001
        raise AttachmentError(f"requests unavailable: {exc}")
    import workos_relay as w

    app_id = w._setting("WORKOS_BOT_FEISHU_APP_ID")
    secret = w._setting("WORKOS_BOT_FEISHU_APP_SECRET")
    base = (w._setting("WORKOS_BOT_FEISHU_API_BASE") or "https://open.feishu.cn").rstrip("/")
    if not app_id or not secret:
        raise AttachmentError("未配置 WORKOS_BOT_FEISHU_APP_ID / WORKOS_BOT_FEISHU_APP_SECRET，无法从飞书下载消息资源")
    token_resp = w._feishu_http(
        "POST", base + "/open-apis/auth/v3/tenant_access_token/internal",
        body={"app_id": app_id, "app_secret": secret})
    token = str(token_resp.get("tenant_access_token") or "")
    if token_resp.get("code") != 0 or not token:
        raise AttachmentError("获取飞书 tenant token 失败")
    url = (base + "/open-apis/im/v1/messages/" + quote(str(message_id), safe="")
           + "/resources/" + quote(str(key), safe="") + "?type=" + res_type)
    try:
        resp = requests.get(url, headers={"Authorization": "Bearer " + token}, stream=True, timeout=(10, 60))
    except Exception as exc:  # noqa: BLE001
        raise AttachmentError(f"飞书资源下载失败：{type(exc).__name__}: {exc}")
    try:
        if resp.status_code != 200:
            raise AttachmentError(f"飞书资源下载失败：HTTP {resp.status_code}")
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        data = bytearray()
        for chunk in resp.iter_content(64 * 1024):
            if not chunk:
                continue
            data.extend(chunk)
            if len(data) > max_bytes:
                raise AttachmentError(f"附件超过大小上限（{max_bytes // (1024 * 1024)} MB）")
        raw = bytes(data)
        if ctype == "application/json" or raw.lstrip()[:1] == b"{":
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                obj = None
            if isinstance(obj, dict) and obj.get("code") not in (None, 0):
                raise AttachmentError(f"飞书资源下载失败：code={obj.get('code')} msg={str(obj.get('msg') or '')[:200]}")
        return raw, ctype
    finally:
        resp.close()


def _save_bytes(data: bytes, filename: str) -> Path:
    day = datetime.now().strftime("%Y%m%d")
    folder = UPLOAD_ROOT / day
    folder.mkdir(parents=True, exist_ok=True)
    saved = folder / f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{filename}"
    saved.write_bytes(data)
    return saved


def cleanup_attachments(attachments: list[dict] | None) -> None:
    """清理本次 materialize 落盘但未交付的附件（只删 UPLOAD_ROOT 下的文件）。"""
    if not attachments:
        return
    try:
        root = UPLOAD_ROOT.resolve()
    except OSError:
        return
    for a in attachments:
        try:
            p = Path(str(a.get("path") or "")).resolve()
            if root in p.parents:
                p.unlink(missing_ok=True)
        except (OSError, ValueError):
            continue


def materialize_attachments(raw, context: str = "") -> list[dict]:
    """校验并下载 WorkOS 传来的附件数组，返回本地附件记录。

    返回的每个记录: {path, filename, media_type, bytes, kind: image|file}
    任何一项失败都抛 AttachmentError，由调用方回给 WorkOS（不会提交半截附件）。
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise AttachmentError("attachments 必须是数组")
    if len(raw) > MAX_ATTACHMENTS:
        raise AttachmentError(f"attachments 最多 {MAX_ATTACHMENTS} 个")
    out: list[dict] = []
    total = 0
    for i, item in enumerate(raw):
        try:
            if isinstance(item, str):
                item = {"url": item}
            if not isinstance(item, dict):
                raise AttachmentError("必须是对象或 URL 字符串")
            provided_name = str(item.get("filename") or item.get("name") or "").strip()
            url = str(item.get("url") or "").strip()
            message_id = str(item.get("message_id") or "").strip()
            if url:
                data, ctype = _download_url(url, MAX_FILE_BYTES)
                if not provided_name:
                    provided_name = _url_filename(url)
                source = "url"
            elif message_id:
                image_key = str(item.get("image_key") or "").strip()
                file_key = str(item.get("file_key") or "").strip()
                if image_key:
                    key, res_type = image_key, "image"
                elif file_key:
                    key, res_type = file_key, "file"
                else:
                    raise AttachmentError("有 message_id 时必须带 image_key 或 file_key")
                data, ctype = _download_feishu_resource(message_id, key, res_type, MAX_FILE_BYTES)
                if not provided_name:
                    provided_name = str(item.get("file_name") or "").strip()
                    if not provided_name and image_key:
                        provided_name = "image"
                source = "feishu"
            else:
                raise AttachmentError("需要 url，或 message_id + image_key/file_key")
            if len(data) == 0:
                raise AttachmentError("下载到的文件是空的")
            media = _sniff_media_type(data, str(item.get("media_type") or item.get("mime") or ctype or ""))
            if not media:
                media = mimetypes.guess_type(provided_name)[0] or "application/octet-stream"
            is_image = media in IMAGE_TYPES
            if is_image and len(data) > MAX_IMAGE_BYTES:
                raise AttachmentError(f"图片超过大小上限（{MAX_IMAGE_BYTES // (1024 * 1024)} MB）")
            if not provided_name:
                provided_name = ("image" if is_image else "attachment")
            safe = _safe_filename(provided_name)
            if is_image and not Path(safe).suffix:
                safe += IMAGE_TYPES[media]
            if total + len(data) > MAX_TOTAL_BYTES:
                raise AttachmentError(f"全部附件合计超过 {MAX_TOTAL_BYTES // (1024 * 1024)} MB")
            path = _save_bytes(data, safe)
            rec = {"path": str(path), "filename": safe, "media_type": media,
                   "bytes": len(data), "kind": "image" if is_image else "file",
                   "source": source}
            total += len(data)
            out.append(rec)
        except AttachmentError as exc:
            cleanup_attachments(out)
            raise AttachmentError(f"attachments[{i}]：{exc}")
        except Exception as exc:  # noqa: BLE001
            cleanup_attachments(out)
            raise AttachmentError(f"attachments[{i}]：{type(exc).__name__}: {exc}")
    return out


def summarize(attachments: list[dict] | None) -> list[dict]:
    """给 WorkOS 返回值用的附件摘要（不含本机路径）。"""
    return [{"filename": a.get("filename"), "kind": a.get("kind"),
             "media_type": a.get("media_type"), "bytes": a.get("bytes")}
            for a in (attachments or [])]


def build_dsh_payload(client, workspace: str, content: str, attachments: list[dict] | None) -> tuple[str, list[dict]]:
    """把本地附件变成 DSH 可发送的 (text, images)。

    - 图片：images=[{data:base64, mediaType, name}]，经 /api/dsh/task 的 images 传给模型（与原图附件一致）。
    - 其它文件：client.upload_file(...) 落工作区 .dsh-uploads/，把 relativePath 追加在文字后。
    """
    text = str(content or "").strip()
    images: list[dict] = []
    file_lines: list[str] = []
    for a in attachments or []:
        path = Path(a.get("path") or "")
        if a.get("kind") == "image":
            raw = path.read_bytes()
            images.append({
                "data": base64.b64encode(raw).decode("ascii"),
                "mediaType": a.get("media_type") or "image/png",
                "name": a.get("filename") or path.name,
            })
        else:
            info = client.upload_file(workspace, path, name=a.get("filename") or path.name) or {}
            rel = str(info.get("relativePath") or info.get("path") or "")
            if not rel:
                raise AttachmentError(f"上传文件到工作区失败：{a.get('filename')}")
            file_lines.append(f"- {a.get('filename')}: {rel}")
    if file_lines:
        text += "\n\n用户附带文件（在本地工作区，需要时读取）：\n" + "\n".join(file_lines)
    if not text and (images or file_lines):
        text = "用户发送了附件，请查看。"
    return text, images

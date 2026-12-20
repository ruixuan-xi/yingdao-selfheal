"""附件 URL 下载安全回归：拒绝非公网/CGNAT、固定已校验 IP、重定向逐跳校验、忽略环境代理。"""
from __future__ import annotations

import http.server
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="attachments-ssrf-test-") as tmp:
        os.environ["YINGDAO_SELFHEAL_HOME"] = tmp
        os.environ.pop("WORKOS_ATTACHMENT_ALLOW_PRIVATE", None)
        sys.path.insert(0, str(SCRIPTS))
        import workos_attachments as wa

        # 1) 各种非公网地址一律拒绝（包括 Python 3.11 下 is_private=False 的 CGNAT / mapped）。
        real_getaddrinfo = socket.getaddrinfo
        socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(AssertionError("literal IP 不应查 DNS"))
        try:
            for addr in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "172.16.0.1",
                         "192.168.1.1", "100.64.0.1", "100.100.100.200", "224.0.0.1",
                         "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "::ffff:100.64.0.1"):
                try:
                    wa._resolve_public_ips(addr, 443)
                except wa.AttachmentError as e:
                    assert "非公网" in str(e), (addr, e)
                else:
                    raise AssertionError(f"应拒绝 {addr}")
            assert wa._resolve_public_ips("93.184.216.34", 443) == ["93.184.216.34"]
        finally:
            socket.getaddrinfo = real_getaddrinfo

        # 域名解析结果只要有一条不合法就整体拒绝；全公网才通过。
        def fake_addrs(addr, port, *a, **k):
            items = addr if isinstance(addr, list) else [addr]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in items]
        socket.getaddrinfo = lambda host, port, *a, **k: (
            fake_addrs(["93.184.216.34", "10.0.0.7"], port) if host == "mixed.test"
            else fake_addrs(["93.184.216.34"], port))
        try:
            try:
                wa._resolve_public_ips("mixed.test", 443)
            except wa.AttachmentError as e:
                assert "非公网" in str(e), e
            else:
                raise AssertionError("混合解析结果应整体拒绝")
            assert wa._resolve_public_ips("public.test", 443) == ["93.184.216.34"]
        finally:
            socket.getaddrinfo = real_getaddrinfo

        # 2) 真实本地 HTTP 服务：fake DNS 只负责把 public.test 映射到本机。
        #    若代码二次解析/走代理会直接失败；/ok 成功证明连接的是本次校验并 pin 的 IP。
        seen_hosts = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                seen_hosts.append(self.headers.get("Host", ""))
                if self.path == "/redir-private":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/ok")
                    self.end_headers(); return
                if self.path == "/redir-ok":
                    self.send_response(302)
                    self.send_header("Location", f"http://public.test:{self.server.server_port}/ok")
                    self.end_headers(); return
                if self.path == "/html":
                    body = b"<html>not a file</html>"
                    self.send_response(200); self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body))); self.end_headers()
                    self.wfile.write(body); return
                if self.path == "/big":
                    body = b"x" * 5000
                else:
                    body = b"\x89PNG\r\n\x1a\nhello"
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        orig_resolve = wa._resolve_public_ips
        resolved = []
        def fake_resolve(host, p):
            resolved.append((host, p))
            if host == "public.test":
                return ["127.0.0.1"]
            return orig_resolve(host, p)
        wa._resolve_public_ips = fake_resolve
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        try:
            data, ctype = wa._download_url(f"http://public.test:{port}/ok", 1024)
            assert data == b"\x89PNG\r\n\x1a\nhello" and ctype == "image/png", (data, ctype)
            assert resolved == [("public.test", port)], resolved
            assert seen_hosts and seen_hosts[-1] == f"public.test:{port}", seen_hosts

            # 同公网主机的相对重定向可以跟随，每跳都重新校验。
            resolved.clear()
            data2, _ = wa._download_url(f"http://public.test:{port}/redir-ok", 1024)
            assert data2 == data and len(resolved) == 2, resolved

            try:
                wa._download_url(f"http://public.test:{port}/redir-private", 1024)
            except wa.AttachmentError as e:
                assert "非公网" in str(e), e
            else:
                raise AssertionError("重定向到 127.0.0.1 应被拒绝")

            try:
                wa._download_url(f"http://public.test:{port}/big", 100)
            except wa.AttachmentError as e:
                assert "超过大小上限" in str(e), e
            else:
                raise AssertionError("超过大小上限应被拒绝")

            try:
                wa._download_url(f"http://public.test:{port}/html", 1024)
            except wa.AttachmentError as e:
                assert "HTML" in str(e), e
            else:
                raise AssertionError("HTML 应被拒绝")

            try:
                wa._download_url("file:///etc/passwd", 1024)
            except wa.AttachmentError as e:
                assert "http/https" in str(e), e
            else:
                raise AssertionError("非 http(s) 应被拒绝")
        finally:
            wa._resolve_public_ips = orig_resolve
            srv.shutdown(); srv.server_close(); thread.join(timeout=5)

        # 3) 落盘清理：后续附件失败/总大小超限时，不留下已保存的半截附件。
        png = b"\x89PNG\r\n\x1a\n" + b"payload"
        orig_download = wa._download_url
        wa._download_url = lambda url, max_bytes: (
            (_ for _ in ()).throw(wa.AttachmentError("boom")) if "bad" in url
            else (png, "image/png"))
        try:
            try:
                wa.materialize_attachments([
                    {"url": "https://x.test/a.png", "filename": "a.png"},
                    {"url": "https://x.test/bad.png", "filename": "b.png"},
                ])
            except wa.AttachmentError as e:
                assert "boom" in str(e), e
            else:
                raise AssertionError("第二个附件失败应抛 AttachmentError")
            assert [p for p in wa.UPLOAD_ROOT.rglob("*") if p.is_file()] == [], "失败后残留半截附件"

            old_total = wa.MAX_TOTAL_BYTES
            wa.MAX_TOTAL_BYTES = 10
            wa._download_url = lambda url, max_bytes: (b"0123456789ABCDEF", "text/plain")
            try:
                try:
                    wa.materialize_attachments([{"url": "https://x.test/a.txt", "filename": "a.txt"}])
                except wa.AttachmentError as e:
                    assert "合计超过" in str(e), e
                else:
                    raise AssertionError("总大小超限应抛 AttachmentError")
            finally:
                wa.MAX_TOTAL_BYTES = old_total
            assert [p for p in wa.UPLOAD_ROOT.rglob("*") if p.is_file()] == [], "超限时应先检查再落盘"

            wa._download_url = lambda url, max_bytes: (png, "image/png")
            recs = wa.materialize_attachments([{"url": "https://x.test/ok.png", "filename": "ok.png"}])
            assert len(recs) == 1 and Path(recs[0]["path"]).exists()
            wa.cleanup_attachments(recs)
            assert not Path(recs[0]["path"]).exists()
        finally:
            wa._download_url = orig_download

        print("PASS: attachment URL rejects CGNAT/private/mapped, pins validated IP,"
              " revalidates redirects, ignores proxies, enforces size/type and cleans partial files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""守护窗口的中文提示。

为什么不在 .bat 里直接 echo 中文：
  cmd 读 .bat 用的是「当时生效的代码页」，而窗口的实际代码页可能被父进程
  或终端设成 65001(UTF-8)。文件是 GBK、窗口是 UTF-8，中文就成了乱码。
  Python 打印时会按窗口当前代码页自适应，所以把中文放在这里最稳。
"""

import ctypes
import os
import pathlib
import sys

HOME = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HOME))
from selfheal_runtime import LOGS_DIR, ENV_FILE
LOG = LOGS_DIR / "keepalive.log"


def _env_value(key: str) -> str:
    """环境变量优先，其次运行目录 .env。"""
    v = (os.environ.get(key) or "").strip()
    if not v:
        try:
            for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith(key + "="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except OSError:
            v = ""
    return v


def _backend() -> str:
    v = _env_value("DISPATCH_BACKEND").lower()
    return "workos" if v in ("workos", "workos_im") else "local_feishu"


def _public_url() -> str:
    """公网入口地址。别人部署时用 BRIDGE_PUBLIC_URL 覆盖，不要写死某一台机器。"""
    v = _env_value("BRIDGE_PUBLIC_URL")
    return v or "（未配置 BRIDGE_PUBLIC_URL）"


def _title(text: str) -> None:
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(text)
    except Exception:
        pass


def start() -> None:
    if _backend() == "local_feishu":
        _title("影刀 RPA 自愈守护 - 本地飞书模式")
        print("=" * 64)
        print("   影刀 RPA 自愈守护   ( 本地轮询 + 本地 DSH 飞书插件 )")
        print("-" * 64)
        print("   本地飞书模式不需要公网服务器、反向隧道、BRIDGE_PUBLIC_URL 或 BRIDGE_TOKEN。")
        print("   这个黑窗口请一直开着（可以最小化）；关掉它 = 停止自动发现和派发新错误。")
        print(f"   运行日志  {LOG}")
        print("   停止方法  直接关掉本窗口，或按 Ctrl+C")
        print("=" * 64)
        print()
        return
    _title("影刀 RPA 运维守护 - 关掉这个窗口公网入口就没了")
    print("=" * 64)
    print("   影刀 RPA 自愈守护 - WorkOS-DSH桥接   ( 本机 bridge + 到服务器的反向隧道 )")
    print("-" * 64)
    print("   这个黑窗口请一直开着，最小化可以，但不要关。")
    print("   关掉它 = 云端 Agent 立刻失去入口，会返回 503 bridge_unreachable")
    print()
    print(f"   公网地址  {_public_url()}")
    print("   本地端口  127.0.0.1:8793")
    print(f"   运行日志  {LOG}")
    print("   停止方法  直接关掉本窗口，或按 Ctrl+C")
    print("=" * 64)
    print()


def busy() -> None:
    _title("影刀 RPA 运维守护 - 已经在运行了")
    print("[!] 检测到 8793 已经在监听，说明守护进程已经在跑了。")
    print("    不需要重复启动。确实想重启的话，先关掉那个黑窗口，再运行本文件。")
    print()
    print(f"    详细日志：{LOG}")
    print()


def stop() -> None:
    print()
    print("=" * 64)
    if _backend() == "local_feishu":
        print(" [已退出] 本地自愈守护已停止（watch/authorize 已结束）。")
    else:
        print(" [已退出] 隧道和 bridge 都停了，云端入口现在不可用。")
    print(" 如果上面有英文报错，请把输出保留给维护人员。")
    print("=" * 64)


MODES = {"start": start, "busy": busy, "exit": stop}

if __name__ == "__main__":
    MODES.get(sys.argv[1] if len(sys.argv) > 1 else "start", start)()

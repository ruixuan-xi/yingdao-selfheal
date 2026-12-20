"""本地常驻守护：按派发后端看住需要的本地进程。

- local_feishu（方式 A）：只常驻 watch（本地轮询 → 本地 DSH 飞书插件）和 authorize。
  不需要公网服务器、反向隧道、BRIDGE_PUBLIC_URL 或 BRIDGE_TOKEN。
- workos（方式 B）：除 watch/authorize 外，还看住本地 bridge 和到服务器的反向隧道。
  WorkOS Agent 要通过公网调本地 bridge；隧道断了公网地址就 502，所以以下说明针对方式 B。

为什么必须一起看：
1. 云端能访问本机，靠的是本机主动连服务器开出的反向隧道；隧道一断，公网地址就 502。
2. 家用/公司网络会掐掉闲置连接，所以 ssh 必须带心跳，且退出后要能自己重启，
   否则就是「昨晚还好好的，今早全挂」。
3. 只活一个会骗人：隧道在但 bridge 死了 → 502；bridge 在但隧道死了 → 公网全挂。

用法：
  python keepalive.py           常驻（Ctrl+C 退出）
  python keepalive.py --status  只看当前状态后退出

配置读 .env（环境变量优先，便于临时覆盖）：
  BIND_PORT        本地端口，默认 8793
  TUNNEL_SSH_HOST  隧道对端（启用隧道时必填；走 ~/.ssh/config 里的身份）
  TUNNEL_ENABLED   设为 0 则只跑 bridge，不开隧道（纯本地调试时用）
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import pathlib
from datetime import datetime

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from selfheal_runtime import RUNTIME_HOME, ENV_FILE, LOGS_DIR
LOG = LOGS_DIR / "keepalive.log"
PY = sys.executable

# 子进程统一用 UTF-8 输出。
# 不设的话 Python 会按系统代码页(GBK)编码 stdout，而我们用 utf-8 打开文件写日志，
# 中文就变成「鈫� 寮€濮嬩慨澶嶁€」这种乱码，日志等于白记。
# 放在模块顶层而不是只放在 start_watch 里：keepalive 自己也可能被子进程继承环境，
# 从哪一层带上来都不该丢。
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("PYTHONUTF8", "1")


def cfg(key: str, default: str = "") -> str:
    """环境变量优先，其次 .env —— 与 bridge.py 的 load_cfg 读同一个文件。"""
    v = os.environ.get(key)
    if v is not None and v.strip() != "":
        return v.strip()
    # 配置统一在用户运行目录的 .env；兼容旧的 bridge.env 文件名
    p = ENV_FILE
    if not p.exists():
        p = RUNTIME_HOME / "bridge.env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, val = line.partition("=")
            if k.strip() == key:
                return val.strip().strip('"').strip("'")
    return default


def dispatch_backend() -> str:
    """当前.env 选的派发方式：local_feishu 或 workos（与 dispatch.py 同口径）。"""
    v = cfg("DISPATCH_BACKEND", "local_feishu").strip().lower()
    return "workos" if v in ("workos", "workos_im") else "local_feishu"


def log(msg: str) -> None:
    line = f"{datetime.now().strftime('%F %T')} {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def start_bridge() -> subprocess.Popen:
    log("[bridge] 启动 bridge.py serve")
    return subprocess.Popen([PY, str(HERE / "bridge.py"), "serve"],
                            cwd=str(HERE), stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)


def start_tunnel(port: int, remote: str) -> subprocess.Popen:
    cmd = [
        "ssh", "-N",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",   # 转发建不起来就直接退出，别装活着
        "-o", "ServerAliveInterval=30",     # 心跳，防被网络设备掐掉闲置连接
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        "-R", f"{port}:127.0.0.1:{port}",
        remote,
    ]
    log(f"[tunnel] ssh -R {port} -> {remote}")
    errfile = None
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        errfile = open(LOGS_DIR / "tunnel.log", "a", encoding="utf-8", errors="replace")
    except OSError:
        errfile = None
    try:
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=errfile if errfile is not None else subprocess.DEVNULL)
    finally:
        if errfile is not None:
            errfile.close()


def free_remote_port(port: int, remote: str) -> None:
    """清掉服务器上占着转发端口的旧会话。

    本地 ssh 被非正常杀掉（关窗口、强杀进程）时，服务器端的 sshd 有时收不到正常断开，
    监听会一直挂着；此后每次 -R 都绑不上，ExitOnForwardFailure 让 ssh 立刻 255，
    表现就是「每 8 秒断开重连一次」。只在连续失败后做一次，且只杀占该端口的那个进程，
    不碰其它登录会话。
    """
    script = (
        # 监听端口由 root 父进程创建的会话 sshd 持有，不带 sudo 的 ss -p 看不到 pid
        "out=$(sudo -n ss -ltnp 2>/dev/null); [ -z \"$out\" ] && out=$(ss -ltnp 2>/dev/null); "
        "pid=$(echo \"$out\" | grep ':%d ' | sed -n 's/.*pid=\\([0-9]*\\).*/\\1/p' | head -1); "
        "if [ -n \"$pid\" ]; then kill $pid && echo killed:$pid; else echo none; fi"
    ) % port
    try:
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", remote, script],
            capture_output=True, text=True, timeout=30)
        out = (r.stdout or "").strip() or (r.stderr or "").strip() or "(无输出)"
        log(f"[tunnel] 服务器端清理 {port}：{out}")
    except Exception as e:  # noqa: BLE001
        log(f"[tunnel] 服务器端清理失败：{type(e).__name__}: {e}")


def status(port: int, bridge_on: bool = True) -> int:
    if not bridge_on:
        log("[status] 派发后端 local_feishu：本地模式不需要 bridge/隧道（watch/authorize 由 keepalive 看住）")
        return 0
    up = port_open(port)
    log(f"[status] 本地 {port}: {'在监听' if up else '未监听'}")
    if up:
        try:
            import json
            import urllib.request
            tok = cfg("BRIDGE_TOKEN")
            req = urllib.request.Request(f"http://127.0.0.1:{port}/health",
                                         headers={"X-Bridge-Token": tok})
            d = json.loads(urllib.request.urlopen(req, timeout=5).read().decode())
            log(f"[status] 账号 {d.get('account')}｜入口正常")
        except Exception as e:  # noqa: BLE001
            log(f"[status] health 调用失败 {type(e).__name__}: {e}")
    return 0 if up else 1


def start_watch() -> subprocess.Popen:
    """即时修复守护：轮询调度失败入队，客户端空闲就修。

    和 bridge 一样必须常驻 —— 它不跑，轮询到的失败就躺在队列里没人发现、没人处理。
    """
    log("[watch] 启动 watch.py（即时修复守护）")
    # PYTHONIOENCODING=utf-8 不能少：父进程把子进程 stdout 按 utf-8 写文件，
    # 而 Python 默认用系统代码页(GBK)编码 stdout，中文就会变成「鈫� 寮€濮嬩慨澶嶁€」
    # 这种乱码，日志等于白记。
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.Popen([PY, str(HERE / "watch.py")],
                            stdout=open(LOGS_DIR / "watch.log", "a", encoding="utf-8"),
                            stderr=subprocess.STDOUT,
                            env=env,
                            cwd=str(HERE))


def start_authorize() -> subprocess.Popen:
    """飞书卡片回调守护：收「继续修 / 停止」，并负责到点默认停止。

    它不跑，群里那张卡的按钮点了没人接（事件只会躺在 state/card_events/ 里，
    2 分钟兜底也不会触发）。所以要和 bridge/watch 一样常驻。
    """
    log("[authorize] 启动 authorize.py（卡片回调守护）")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.Popen([PY, str(HERE / "authorize.py")],
                            stdout=open(LOGS_DIR / "authorize.log", "a", encoding="utf-8"),
                            stderr=subprocess.STDOUT,
                            env=env,
                            cwd=str(HERE))


def main() -> int:
    port = int(cfg("BIND_PORT", "8793") or 8793)
    remote = cfg("TUNNEL_SSH_HOST", "").strip()
    backend = dispatch_backend()
    # 只有 WorkOS-DSH桥接需要公网 bridge；本地飞书插件模式不启动 bridge/隧道。
    bridge_on = backend == "workos"
    tunnel_on = bridge_on and cfg("TUNNEL_ENABLED", "1") != "0"
    if tunnel_on and not remote:
        log("[tunnel] 已启用 TUNNEL_ENABLED 但未配置 TUNNEL_SSH_HOST，仅运行本地 bridge")
        tunnel_on = False

    if "--status" in sys.argv:
        return status(port, bridge_on)

    if bridge_on and not cfg("BRIDGE_TOKEN"):
        log("x WorkOS 模式需要公网 bridge，但 BRIDGE_TOKEN 未配置，拒绝启动")
        return 2

    bridge = tunnel = watcher = authorizer = None
    backoff = 1
    fails = 0                     # 隧道连续失败次数
    if bridge_on:
        log(f"=== keepalive 启动｜派发后端 workos｜端口 {port}｜隧道 {'开 -> ' + remote if tunnel_on else '关'}")
    else:
        log("=== keepalive 启动｜派发后端 local_feishu｜仅本地 watch + authorize（不启动 bridge/隧道）")

    try:
        while True:
            # 即时修复守护：和 bridge 平级看住，挂了就重启
            if watcher is None or watcher.poll() is not None:
                if watcher is not None:
                    log(f"[watch] 退出（code={watcher.poll()}），重启")
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                watcher = start_watch()

            # 卡片回调守护：挂了就重启，否则群里点了按钮没人接
            if authorizer is None or authorizer.poll() is not None:
                if authorizer is not None:
                    log(f"[authorize] 退出（code={authorizer.poll()}），重启")
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                authorizer = start_authorize()

            if bridge_on:
                if bridge is None or bridge.poll() is not None:
                    if bridge is not None:
                        code = bridge.poll()
                        # 4294967295 是 -1，被 TerminateProcess 强杀的退出码 —— 多半是手动重启，
                        # 不是崩溃。不标出来的话，以后看日志会把正常重启当成故障。
                        why = "（进程被外部终止，通常是手动重启）" if isinstance(code, int) and code > 1000 else ""
                        log(f"[bridge] 退出（code={code}）{why}，重启")
                    bridge = start_bridge()
                    for _ in range(60):
                        if port_open(port):
                            log("[bridge] 端口就绪")
                            break
                        if bridge.poll() is not None:
                            break
                        time.sleep(0.5)

                if tunnel_on and (tunnel is None or tunnel.poll() is not None):
                    if tunnel is not None:
                        fails += 1
                        log(f"[tunnel] 断开（code={tunnel.poll()}），{backoff}s 后重连")
                        time.sleep(backoff)
                        backoff = min(backoff * 2, 30)   # 指数退避，别把对端当靶子
                        if fails >= 3 and fails % 3 == 0:
                            # 连续失败每 3 次清一次服务器端残留监听；不能只在第 3 次清，
                            # 否则清理命令偶发网络失败后就再也不重试，隧道会永久每 30s 重连。
                            log(f"[tunnel] 连续失败 {fails} 次，尝试清理服务器端残留监听")
                            free_remote_port(port, remote)
                            backoff = 1
                    tunnel = start_tunnel(port, remote)
                    time.sleep(3)
                    if tunnel.poll() is None:
                        backoff = 1                       # 连上了就复位
                        fails = 0

            time.sleep(5)
    except KeyboardInterrupt:
        log("=== 收到 Ctrl+C，收尾")
    finally:
        for p, name in ((tunnel, "tunnel"), (bridge, "bridge"),
                        (watcher, "watch"), (authorizer, "authorize")):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                log(f"[{name}] 已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

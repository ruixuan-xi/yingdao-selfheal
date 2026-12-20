"""锁屏自动解锁：调用随 skill 携带的 Ensure-ScreenReady.ps1。

只应在「确认有报错、真正要派发一次修复」前调用，不要在每轮轮询或普通闲聊时调用。
正常路径用毫秒级的 Python Win32 快速探测（前台窗口进程 + 显示器电源状态）；
只有探测到锁屏/灭屏/无法确定时，才启动 Ensure-ScreenReady.ps1 解锁并复检。
`.env` 公共区的 SCREEN_UNLOCK_YINGDAO_APP_UUID 对应影刀「屏幕解锁」应用。
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from selfheal_runtime import ENV_FILE

BASE = Path(__file__).resolve().parent
SCRIPT = BASE / "Ensure-ScreenReady.ps1"
ENV_KEY = "SCREEN_UNLOCK_YINGDAO_APP_UUID"


def configured_app_id() -> str:
    """环境变量优先，其次运行目录 .env；不提供任何硬编码默认值。"""
    value = (os.environ.get(ENV_KEY) or "").strip()
    if value:
        return value
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == ENV_KEY:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _parse_json(stdout: str) -> dict | None:
    text = (stdout or "").lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        a, b = text.find("{"), text.rfind("}")
        if a >= 0 and b > a:
            try:
                value = json.loads(text[a:b + 1])
                return value if isinstance(value, dict) else None
            except json.JSONDecodeError:
                pass
    return None


def quick_screen_status() -> dict:
    """毫秒级探测：当前是否亮屏且未锁屏，不启动 PowerShell。

    - 前台窗口属于 LockApp.exe / LogonUI.exe -> locked；
    - 其余前台窗口 + 显示器电源为开 -> ready；
    - 显示器电源为关 -> display_off；
    - 没有前台窗口或 API 失败 -> unknown（调用方应走完整 Ensure 脚本再判断）。
    """
    if os.name != "nt":
        return {"ready": True, "state": "non-windows"}
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"ready": False, "state": "unknown", "reason": "没有前台窗口"}
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return {"ready": False, "state": "unknown", "reason": "前台窗口没有进程 ID"}

        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, int(pid.value))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return {"ready": False, "state": "unknown", "reason": "OpenProcess 失败"}
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            kernel32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        finally:
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle(handle)
        if not ok:
            return {"ready": False, "state": "unknown", "reason": "读不到前台进程名"}
        process = buf.value.rsplit("\\", 1)[-1]
        if process.lower() in ("lockapp.exe", "logonui.exe"):
            return {"ready": False, "state": "locked", "process": process}

        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        hdev = kernel32.CreateFileW(r"\\.\LCD", 0xC0000000, 3, None, 3, 0, None)
        invalid_handle = wintypes.HANDLE(-1).value
        if hdev in (None, 0, invalid_handle):
            return {"ready": False, "state": "unknown", "reason": "无法打开显示器电源状态"}
        try:
            on = wintypes.BOOL(0)
            kernel32.GetDevicePowerState.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
            kernel32.GetDevicePowerState.restype = wintypes.BOOL
            ok = kernel32.GetDevicePowerState(hdev, ctypes.byref(on))
        finally:
            kernel32.CloseHandle(hdev)
        if not ok:
            return {"ready": False, "state": "unknown", "reason": "读不到显示器电源状态"}
        if not on.value:
            return {"ready": False, "state": "display_off", "process": process}
        return {"ready": True, "state": "unlocked", "display": "on", "process": process}
    except Exception as exc:  # noqa: BLE001
        return {"ready": False, "state": "unknown", "reason": f"{type(exc).__name__}: {exc}"}


def ensure_screen_ready(timeout_seconds: int = 90) -> dict:
    """确保亮屏且未锁屏。返回 {ok, changed, summary, result?} 或 {ok: false, error}。"""
    if os.name != "nt":
        return {"ok": True, "changed": False, "summary": "非 Windows 环境，跳过锁屏检查"}
    quick = quick_screen_status()
    if quick.get("ready") is True:
        return {
            "ok": True,
            "changed": False,
            "summary": "屏幕已亮且未锁屏（快速探测）",
            "fast_path": True,
            "probe": quick,
        }
    if not SCRIPT.is_file():
        return {"ok": False, "error": f"找不到锁屏解锁脚本：{SCRIPT}"}
    app_id = configured_app_id()
    cmd = [
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
        "-Json", "-TimeoutSeconds", str(int(timeout_seconds)),
    ]
    if app_id:
        cmd += ["-AppId", app_id]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=int(timeout_seconds) + 40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"锁屏检查/解锁超时（{timeout_seconds + 40} 秒）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"无法运行锁屏解锁脚本：{type(exc).__name__}: {exc}"}
    parsed = _parse_json(proc.stdout)
    if proc.returncode == 0 and parsed and parsed.get("ready") is True:
        return {
            "ok": True,
            "changed": bool(parsed.get("unlockAppRan")),
            "summary": str(parsed.get("summary") or "屏幕已亮且未锁屏"),
            "fast_path": False,
            "result": parsed,
        }
    message = ""
    if parsed:
        message = str(parsed.get("summary") or "")
    if not message:
        message = (proc.stderr or proc.stdout or "").strip()
    if not message:
        message = f"ExitCode={proc.returncode}"
    return {
        "ok": False,
        "error": message[:500],
        "exit_code": proc.returncode,
        "fast_path": False,
        "result": parsed,
    }

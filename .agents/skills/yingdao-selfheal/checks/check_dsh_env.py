#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查 DSH 自动派发所需的运行条件；只读，不会打印密钥或改文件。

在 RPA 工作区根目录执行：
    python .agents/skills/yingdao-selfheal/checks/check_dsh_env.py
退出码 0=未发现阻断项；1=有 FAIL 项（WARN 不会使脚本失败）。
"""
from __future__ import annotations

import json
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from selfheal_runtime import RUNTIME_HOME, ENV_FILE  # noqa: E402
except Exception as exc:  # pragma: no cover
    print(f"无法导入 selfheal_runtime：{exc}")
    raise SystemExit(2)

DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
PROFILE = DSH_HOME / "profiles" / "desktop"
PLUGINS = PROFILE / "node_modules"

ok = warn = fail = 0


def item(level: str, label: str, detail: str = "") -> None:
    global ok, warn, fail
    print(f"[{level}] {label}" + (f"：{detail}" if detail else ""))
    if level == "OK":
        ok += 1
    elif level == "WARN":
        warn += 1
    else:
        fail += 1


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def package_version(directory: Path) -> str:
    try:
        data = json.loads((directory / "package.json").read_text(encoding="utf-8"))
        return str(data.get("version") or "?")
    except Exception:
        return "?"


print("=" * 66)
print("影刀自愈 · DSH 环境检查（只读）")
print("=" * 66)
print(f"skill       : {SKILL_DIR}")
print(f"runtime home: {RUNTIME_HOME}")
print(f"DSH home    : {DSH_HOME}")
print("-" * 66)

# 1) 运行目录和配置
env = load_env(ENV_FILE)
auto_dispatch_off = env.get("AUTO_DISPATCH", "1").strip().lower() in ("0", "false", "no", "off")


def dsh_level(ok: bool) -> str:
    """AUTO_DISPATCH=0 时 DSH/插件只是可选增强，不应当阻断自检。"""
    return "OK" if ok else ("WARN" if auto_dispatch_off else "FAIL")


if ENV_FILE.is_file():
    item("OK", "运行配置", str(ENV_FILE))
else:
    item("FAIL", "运行配置", f"缺少 {ENV_FILE}；先运行 .agents/skills/yingdao-selfheal/scripts/install.py 生成模板")

required = {
    "YINGDAO_ACCESS_KEY_ID": "RPA 控制台 → 高级设置 → API Key 管理 的 API Key ID",
    "YINGDAO_ACCESS_KEY_SECRET": "RPA 控制台 → 高级设置 → API Key 管理 的 API Key Secret",
}
missing = [f"{k}（{label}）" for k, label in required.items() if not env.get(k)]
if missing:
    item("FAIL", "必填配置缺失", "、".join(missing))
else:
    item("OK", "必填凭据", "已配置（不显示值）")

for key, label in [("MONITOR_ACCOUNTS", "报错账号"), ("REPAIR_ACCOUNT", "修复账号")]:
    item("OK" if env.get(key) else "WARN", label, "已配置" if env.get(key) else "未配置，将尝试按本机环境推断")

if auto_dispatch_off:
    item("WARN", "自动派发", "AUTO_DISPATCH=0：仅入队，不调用 DSH")
else:
    for key in ("DSH_API_KEY", "RPA_WORKSPACE_PATH", "DSH_WORKSPACE_ID"):
        missing_note = "缺失；或把 AUTO_DISPATCH 设为 0 仅入队"
        if key in ("RPA_WORKSPACE_PATH", "DSH_WORKSPACE_ID"):
            missing_note = "缺失；在 .env 填 RPA_WORKSPACE_PATH 后运行 scripts/workspace_setup.py 自动生成/同步"
        item("OK" if env.get(key) else "FAIL", f"自动派发配置 {key}", "已配置" if env.get(key) else missing_note)
    raw_workspace_path = (env.get("RPA_WORKSPACE_PATH") or "").strip()
    if raw_workspace_path:
        try:
            import workspace_config as wc
            ws_path = wc.validate_workspace_path(raw_workspace_path)
            item("OK", "RPA 工作区目录", str(ws_path))
        except Exception as exc:  # noqa: BLE001
            item("FAIL", "RPA 工作区目录", str(exc))
    screen_id = (env.get("SCREEN_UNLOCK_YINGDAO_APP_UUID") or "").strip()
    item("OK" if screen_id else "WARN", "锁屏自动解锁",
         f"已配置屏幕解锁应用 UUID：{screen_id[:8]}…" if screen_id else
         "未配置 SCREEN_UNLOCK_YINGDAO_APP_UUID；锁屏时无法自动解锁（未锁屏不受影响）")
    if env.get("FEISHU_USER_DISPATCH", "1").strip().lower() in ("0", "false", "no", "off"):
        item("OK", "派发通道", "DSH API 网关直派（FEISHU_USER_DISPATCH=0）")
    else:
        item("WARN", "派发通道", "默认走飞书用户消息 → 需要已登录且运行的 dsh-plugin-feishu-im")

# 2) 本机依赖
item("OK" if sys.version_info >= (3, 11) else "FAIL", "Python", sys.version.split()[0] + ("（建议 3.11）" if sys.version_info < (3, 11) else ""))
cli = os.environ.get("XBOT_CLI") or shutil.which("xbot-cli")
item("OK" if cli else "FAIL", "xbot-cli", cli or "未找到；安装后确认在 PATH 中")
sb = Path(os.environ.get("LOCALAPPDATA", "")) / "ShadowBot"
item("OK" if sb.exists() else "WARN", "影刀客户端目录", str(sb) + ("" if sb.exists() else "（不存在或不在默认位置）"))
try:
    import requests  # noqa: F401
    item("OK", "requests", "已安装")
except Exception:
    item("WARN", "requests", "未安装（requirements.txt 里可安装；DSH HTTP 默认使用标准库）")

# 3) DSH 与网关插件
if DSH_HOME.is_dir() and PLUGINS.is_dir():
    item("OK", "DSH profile", str(PROFILE))
else:
    note = f"缺少 {PROFILE}；完整自动闭环需先安装并启动过 DSH Desktop"
    if auto_dispatch_off:
        note += "（AUTO_DISPATCH=0，仅入队模式可忽略）"
    item(dsh_level(False), "DSH profile", note)

gw = PLUGINS / "dsh-api-gateway"
if gw.is_dir():
    item("OK", "dsh-api-gateway", f"已安装 v{package_version(gw)}")
    try:
        host = (gw / "host.js").read_text(encoding="utf-8", errors="replace")
        client = (gw / "client.js").read_text(encoding="utf-8", errors="replace")
        host_marks = [
            "credentialGate", "publishEndpoint", "followup", "/api/dsh/files",
            "segments[1] === 'rename'",
            "function inboxLanded(agent, messageId)",
            "mode !== 'followup' && mode !== 'steer'",
        ]
        missing_host = [x for x in host_marks if x not in host]
        item("OK" if not missing_host else dsh_level(False), "网关 host.js 补丁标记",
             "齐全（含会话改名 + fix13 steer）" if not missing_host else "缺少: " + "、".join(missing_host))
        client_ok = "window.location.origin" in client
        item("OK" if client_ok else dsh_level(False), "网关 client.js 补丁标记", "已修补" if client_ok else "缺少同源地址修复")
        if package_version(gw) == "23.0.3":
            expected_hashes = {
                "host.js": "2AB2C56A68C0225BBC4FF4942BF1C6628F93D1FC03C3B0DEF1E099B3DE6AD1D7",
                "client.js": "D4FC3EEAE233742101709DD81774EDC2722CA8DC4455B1F3FF9FE774CE54B81A",
            }
            wrong = []
            for name, want in expected_hashes.items():
                got = hashlib.sha256((gw / name).read_bytes()).hexdigest().upper()
                if got != want:
                    wrong.append(f"{name} 当前 {got[:12]}… 期望 {want[:12]}…")
            item("OK" if not wrong else dsh_level(False), "网关补丁最终哈希",
                 "与 23.0.3 完整补丁（①–⑬ + 改名）一致" if not wrong
                 else "补丁不完整/文件被改动：" + "；".join(wrong) + "；请按 README 完整顺序重打")
        else:
            item("WARN", "网关补丁最终哈希",
                 f"版本 {package_version(gw)} 不是有记录哈希的 23.0.3，需人工核对全部补丁顺序")
    except Exception as exc:
        item(dsh_level(False), "网关补丁检查", str(exc))
    rename_script = SKILL_DIR / "setup/patches/dsh-api-gateway/gateway_session_rename.py"
    if rename_script.is_file():
        proc = subprocess.run([sys.executable, str(rename_script), "--status"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0 and "patched: True" in out:
            item("OK", "网关会话改名路由", "已打补丁（rename 脚本 --status=True）")
        elif proc.returncode == 0 and "patched: False" in out:
            item(dsh_level(False), "网关会话改名路由", "未应用；按 README 在 fix13 之前运行 gateway_session_rename.py --apply")
        else:
            item(dsh_level(False), "网关会话改名路由", f"检查失败（rc={proc.returncode}）：{out[:160]}")
    else:
        item(dsh_level(False), "网关会话改名路由", f"找不到补丁脚本 {rename_script}")
    item("OK", "网关补丁重打", "版本不匹配或升级覆盖时，按 setup/patches/dsh-api-gateway/README.md 的完整顺序重打并重启 DSH")
else:
    item(dsh_level(False), "dsh-api-gateway", "未安装；完整 DSH API 派发需要此插件（见 setup/INSTALL.md）")

fp = PLUGINS / "dsh-plugin-feishu-im"
if fp.is_dir():
    item("OK", "dsh-plugin-feishu-im", f"已安装 v{package_version(fp)}")
else:
    item("WARN", "dsh-plugin-feishu-im", "未安装；用 FEISHU_USER_DISPATCH=0 的网关直派可绕过飞书入站插件")

# Run packaged patch checks. Missing required patches are FAIL (not WARN) so a
# partially patched install can never exit 0 as "green".
patch_results: dict[str, int] = {}
for title, key, script, hint, optional in [
    ("飞书通知竞态补丁", "race", SKILL_DIR / "setup/patches/feishu-plugin/feishu_notify_race_patch.py",
     "仅适用于本机已含实时进度卡功能的 notify.js 基线；缺锚点时需人工移植", False),
    ("飞书进度卡 steer 补丁", "steer", SKILL_DIR / "setup/patches/feishu-plugin/feishu_progress_steer_patch.py",
     "依赖竞态补丁；按顺序先 race 后 steer", False),
    ("飞书审批/提问工作区过滤补丁", "scope", SKILL_DIR / "setup/patches/feishu-plugin/feishu_scope_patch.py",
     "全新原版插件可跳过此可选隔离；需要时按补丁说明逐版移植", True),
]:
    if not script.is_file():
        item(dsh_level(False), title, f"找不到补丁脚本 {script}")
        patch_results[key] = 3
        continue
    proc = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    patch_results[key] = proc.returncode
    if proc.returncode == 0:
        item("OK", title, "已打补丁")
    elif proc.returncode == 1:
        item("WARN" if optional or auto_dispatch_off else "FAIL", title, f"尚未打补丁；{hint}")
    else:
        item(dsh_level(False), title, "补丁状态不完整或锚点不匹配；请人工核对")
if patch_results.get("steer") == 0 and patch_results.get("race") != 0:
    item(dsh_level(False), "飞书补丁顺序", "steer 已打但竞态补丁不完整（混合状态）；按 README 先修复 race，或按顺序先回滚 steer 再回滚 race")

print("-" * 66)
print(f"结果：OK {ok} / WARN {warn} / FAIL {fail}")
if fail:
    print("仍有 FAIL 项：按 setup/INSTALL.md 补齐后重跑。仅查看诊断可以暂时保持 AUTO_DISPATCH=0。")
else:
    print("环境检查通过（WARN 项按需处理）。写入插件后记得重启 DSH Desktop 使其载入新代码。")
print("注意：本脚本只读，不发送测试消息、不修改插件和配置。")
raise SystemExit(1 if fail else 0)

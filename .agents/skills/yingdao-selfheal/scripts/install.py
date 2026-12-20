#!/usr/bin/env python
"""一键部署：生成配置模板 + 启动脚本。

**默认不再注册「每天 8 点巡检」**（2026-12-13 改）：`watch.py` 常驻，按间隔拉调度失败入队并派发 DSH Agent；
`monitor.py` 保留为每日补漏入口：发现失败后写入同一条 Agent 队列并发巡检摘要，不自己修改/发布。
需要补跑昨日或历史失败时手动执行 `monitor.py` 即可。

为什么不用纯 PowerShell 脚本：PS 5.1 读 UTF-8 无 BOM 的文件会按 GBK 解析，
中文全变乱码，还会报「字符串缺少终止符」然后从头到尾不执行 —— 装了半天以为装上了。

用法：
    python install.py              # 部署（不建定时任务）
    python install.py --with-daily --time 08:00   # 额外注册每日巡检（失败转 Agent 队列）
    python install.py --uninstall  # 删掉旧的定时任务
"""
from __future__ import annotations

import argparse
import io
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
SKILL = BASE.parent
sys.path.insert(0, str(BASE))
from selfheal_runtime import RUNTIME_HOME, ENV_FILE, LOGS_DIR, STATE_DIR, SKIP_APPS_FILE

TASK_NAME = "RPA调度报错监控"


def find_template(name: str) -> Path | None:
    """模板优先取 skill 内 templates/，也兼容从工作区模板目录读取。"""
    bases = [SKILL, *SKILL.parents, Path.cwd()]
    for base in bases:
        p = base / "templates" / name
        if p.is_file():
            return p
    return None


def make_env() -> bool:
    """.env 不存在才创建，绝不覆盖 —— 已经填过的配置不能被冲掉。"""
    envf = ENV_FILE
    tpl = find_template(".env.example")
    if envf.exists():
        print(f"  配置已存在，跳过：{envf}")
        return False
    if tpl is None:
        print(f"  ⚠️ 没找到模板 {tpl}")
        return False
    RUNTIME_HOME.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(tpl, envf)
    print(f"  已生成配置模板：{envf}")
    if not SKIP_APPS_FILE.exists():
        skip_tpl = find_template("skip_apps.example.txt")
        if skip_tpl:
            shutil.copyfile(skip_tpl, SKIP_APPS_FILE)
            print(f"  已生成跳过名单：{SKIP_APPS_FILE}")
    return True


def make_bat() -> Path:
    """任务计划不能指定工作目录，所以包一层 bat 固定 cwd。

    关键：bat 里**不能出现中文绝对路径**。cmd 用「启动时生效的代码页」解释 bat 里的字节，
    而窗口代码页不一定是文件编码（GBK）—— 中文路径被误解释后 cd 失败、
    重定向路径也失效，结果是「任务显示执行成功（结果 0）但日志一个字都没有」，静默失败。
    用 %~dp0（脚本自身目录，系统提供，不经过字节解码）就能完全避开这个问题。
    """
    bat = RUNTIME_HOME / "run_monitor.bat"
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    content = (
        "@echo off\n"
        "chcp 65001 >nul\n"
        f'pushd "{BASE}"\n'
        f'"{sys.executable}" monitor.py >> "{LOGS_DIR / "task.log"}" 2>&1\n'
        "popd\n"
    )
    bat.write_text(content, encoding="utf-8", newline="\r\n")
    print(f"  已生成启动脚本：{bat}")
    return bat


def register(bat: Path, at: str) -> bool:
    cmd = ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", f'"{bat}"',
           "/SC", "DAILY", "/ST", at, "/F"]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode == 0:
        print(f"  定时任务已注册：每天 {at}")
        return True
    print(f"  ✗ 注册失败：{out[:300]}")
    print("    可以手动建：任务计划程序 → 创建基本任务 → 每天 → 启动程序 → 选上面的 bat")
    return False


def unregister() -> bool:
    r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                       capture_output=True, text=True, errors="replace")
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    ok = r.returncode == 0
    print(("  已删除定时任务" if ok else f"  ✗ 删除失败：{out[:200]}"))
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--time", default="08:00", help="每天几点跑，默认 08:00")
    ap.add_argument("--with-daily", action="store_true",
                    help="额外注册每日巡检任务：把昨日失败转入 Agent 队列并发摘要（默认不注册）")
    ap.add_argument("--no-task", action="store_true",
                    help="（兼容旧参数）本来就不注册任务，加不加都一样")
    ap.add_argument("--uninstall", action="store_true", help="删掉定时任务")
    a = ap.parse_args()

    if sys.platform != "win32":
        print("这套依赖 Windows（影刀客户端只有 Windows 版），当前系统不支持。")
        return 1

    print("影刀自愈 · 安装")
    print("=" * 58)

    if a.uninstall:
        return 0 if unregister() else 1

    print("[1/2] 准备配置")
    created = make_env()

    print("[2/2] 生成启动脚本")
    bat = make_bat()

    if a.with_daily:
        print("[可选] 注册每天巡检任务")
        register(bat, a.time)
    else:
        print("[跳过] 不注册定时巡检")
        print("      调度失败由 watch.py 每 60 秒轮询入队，空闲即修；")
        print("      旧任务若存在请停用：schtasks /Change /TN \"RPA调度报错监控\" /DISABLE")

    print("=" * 58)
    if created:
        print("下一步：")
        print(f"  1. 打开 {ENV_FILE}：先在【第一步】选 DISPATCH_BACKEND，再填【公共】和所选方式那一段")
        print("     公共必填：影刀开放平台 AK/SK、MONITOR_ACCOUNTS=云桌面报错账号、REPAIR_ACCOUNT=本机修复账号、")
        print("               DSH_API_KEY、RPA_WORKSPACE_PATH=RPA 目录的绝对路径；方式 B 另填 WORKOS_* 和【公网入口】段")
        print("     DSH_WORKSPACE_ID 不用手填，下一步由脚本按路径自动生成并写回。")
        print(f"  2. 初始化/同步 RPA 工作区：python \"{BASE / 'workspace_setup.py'}\"")
        print("     会自动创建目录、创建/查找 DSH 工作区，并同步飞书插件的会话位置")
        print(f"  3. 跑自检：python \"{BASE / 'check_env.py'}\"")
        print(f"     运行目录：{RUNTIME_HOME}")
        print("  4. 自检全绿后，先只读查看当前待派发队列：")
        print(f"     python \"{BASE / 'watch.py'}\" --dry --once")
        print("     补跑昨日失败（会转入 Agent 队列）：python monitor.py --no-notify")
    else:
        print("配置已存在，没动它。要确认是否完整，跑：")
        print(f"  python \"{BASE / 'check_env.py'}\"")
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())

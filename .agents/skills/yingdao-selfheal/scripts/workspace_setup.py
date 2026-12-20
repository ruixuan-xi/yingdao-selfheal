#!/usr/bin/env python
"""初始化/同步 RPA 工作区：一个路径，管住所有 DSH 会话的落点。

用法：
    python workspace_setup.py --path "D:\\work\\yingdao-rpa"
    python workspace_setup.py                 # 读 .env 里已有的 RPA_WORKSPACE_PATH

做的事：
1. 目录不存在就创建；
2. 把规范化后的绝对路径写回 .env 的 RPA_WORKSPACE_PATH；
3. 按这个路径在 DSH 找到/创建工作区，把工作区 id 写回 DSH_WORKSPACE_ID；
4. 本地飞书模式：把 DSH 飞书插件的 sessionCwd 同步成这个路径（原 state.json 先备份）；
   WorkOS 模式不依赖本地飞书插件，插件不存在时跳过这一步。

这个脚本只应在初始化/改路径时运行；watch、派发等运行时会做只读硬校验，
不一致时直接报错，不会偷偷把会话建到别处。
"""
from __future__ import annotations

import argparse
import io
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from selfheal_runtime import ENV_FILE  # noqa: E402
import workspace_config as wc  # noqa: E402


def _env_value(key: str) -> str:
    value = os.environ.get(key)
    if value is not None and value.strip():
        return value.strip()
    return wc._read_env_file(ENV_FILE).get(key, "").strip()


def _dispatch_backend() -> str:
    v = _env_value("DISPATCH_BACKEND").strip().lower()
    return "workos" if v in ("workos", "workos_im") else "local_feishu"


def main() -> int:
    ap = argparse.ArgumentParser(description="创建/同步 RPA 工作区（本地飞书 + WorkOS 共用）")
    ap.add_argument("--path", default="", help="RPA 工作区绝对路径；不传则读 .env 的 RPA_WORKSPACE_PATH")
    ap.add_argument("--name", default="", help="DSH 工作区显示名（默认取目录名）")
    a = ap.parse_args()

    raw = (a.path or "").strip() or _env_value(wc.PATH_KEY)
    if not raw:
        print(f"✗ 缺路径。请传 --path \"D:\\你的\\RPA目录\"，或先在 .env 填 {wc.PATH_KEY}")
        return 2
    p = wc.expand_workspace_path(raw)
    if not p.is_absolute():
        print(f"✗ {wc.PATH_KEY} 必须是绝对路径，当前是：{raw!r}")
        return 2
    if not ENV_FILE.exists():
        print(f"✗ 配置文件不存在：{ENV_FILE}（请先运行 install.py 生成 .env 模板）")
        return 2
    feishu_required = _dispatch_backend() != "workos"

    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"✗ 无法创建工作区目录 {p}：{type(exc).__name__}: {exc}")
        return 1
    try:
        p = wc.validate_workspace_path(str(p))
    except wc.WorkspaceConfigError as exc:
        print(f"✗ {exc}")
        return 1
    if feishu_required:
        try:
            wc.read_feishu_state()  # 本地飞书模式先确认插件已经装好且完成连接，避免只改了一半
        except wc.WorkspaceConfigError as exc:
            print(f"✗ {exc}")
            return 1

    try:
        ws = wc.ensure_dsh_workspace(p, name=(a.name or "").strip() or None)
    except wc.WorkspaceConfigError as exc:
        print(f"✗ {exc}")
        return 1
    wid = str(ws.get("id") or "").strip()
    if not wid:
        print("✗ DSH 返回的工作区没有 id")
        return 1

    current = wc._read_env_file(ENV_FILE)
    desired_path = p.as_posix()
    updates: dict[str, str] = {}
    if current.get(wc.PATH_KEY, "").strip() != desired_path:
        updates[wc.PATH_KEY] = desired_path
    if current.get(wc.WORKSPACE_ID_KEY, "").strip() != wid:
        updates[wc.WORKSPACE_ID_KEY] = wid
    try:
        if updates:
            wc.update_env_file(updates, ENV_FILE)
    except wc.WorkspaceConfigError as exc:
        print(f"✗ {exc}")
        return 1

    st: dict = {}
    if feishu_required:
        try:
            st = wc.sync_feishu_session_cwd(p)
        except wc.WorkspaceConfigError as exc:
            print(f"✗ {exc}")
            return 1
    elif wc.feishu_state_path().exists():
        # WorkOS 不依赖本地飞书插件；如果恰好装了，就顺手同步，失败也不阻断。
        try:
            st = wc.sync_feishu_session_cwd(p)
        except wc.WorkspaceConfigError as exc:
            print(f"  ⚠ WorkOS 模式无需本地飞书插件，跳过 sessionCwd 同步：{exc}")

    print("✅ RPA 工作区已就绪")
    print(f"   目录          : {p}")
    print(f"   DSH 工作区    : {ws.get('name') or p.name} ({wid})")
    print(f"   .env 更新     : {', '.join(sorted(updates)) if updates else '无（已一致）'}")
    if st:
        print(f"   飞书会话目录  : {'已同步' if st.get('changed') else '无（已一致）'} -> {desired_path}")
        if st.get("backup"):
            print(f"   插件状态备份  : {st['backup']}")
    else:
        print("   飞书会话目录  : 跳过（WorkOS 模式不依赖本地飞书插件）")
    print("下一步：python check_env.py")
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())

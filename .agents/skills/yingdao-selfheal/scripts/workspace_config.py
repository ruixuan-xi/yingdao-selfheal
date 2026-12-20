"""RPA 工作区单一真源：`RPA_WORKSPACE_PATH`。

所有 DSH 会话（本地飞书新会话、WorkOS 自愈/闲聊）都必须落在同一个
RPA 工作区。这个模块负责：

- 校验 `RPA_WORKSPACE_PATH`（绝对路径、目录必须存在）；
- 对比/同步 DSH 飞书插件的 `sessionCwd`；
- 对比 DSH 工作区 ID 实际指向的路径；
- 在初始化脚本里创建/查找工作区并回写 `.env`。

运行时只做只读校验；只有 `workspace_setup.py` 会改 `.env` 和插件 state.json。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from selfheal_runtime import ENV_FILE

PATH_KEY = "RPA_WORKSPACE_PATH"
WORKSPACE_ID_KEY = "DSH_WORKSPACE_ID"
DEFAULT_FEISHU_CWD = "~/dsh-plugin-feishu-im"


class WorkspaceConfigError(RuntimeError):
    """工作区路径配置缺失或不一致。"""


def dsh_home() -> Path:
    return Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")).expanduser()


def feishu_state_path() -> Path:
    return dsh_home() / "feishu-im" / "state.json"


def _expanded(raw: Any) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(raw or "").strip())))


def expand_workspace_path(raw: Any) -> Path:
    """把配置里的路径展开成 Path（不创建目录、不校验存在）。"""
    return _expanded(raw)


def normalized_path(raw: Any) -> str:
    """规范化用于比较的路径（Windows 下忽略大小写和斜杠方向）。"""
    p = _expanded(raw).resolve()
    return os.path.normcase(os.path.normpath(str(p)))


def same_path(a: Any, b: Any) -> bool:
    try:
        if not str(a or "").strip() or not str(b or "").strip():
            return False
        return normalized_path(a) == normalized_path(b)
    except (OSError, ValueError):
        return False


def validate_workspace_path(raw: Any) -> Path:
    """校验必填的 RPA_WORKSPACE_PATH，返回解析后的绝对路径。"""
    text = str(raw or "").strip()
    if not text:
        raise WorkspaceConfigError(
            f"缺 {PATH_KEY}：请在运行目录 .env 里填 RPA 工作区的绝对路径，"
            "然后运行 scripts/workspace_setup.py（或初始化时 --path 指定）。"
        )
    p = _expanded(text)
    if not p.is_absolute():
        raise WorkspaceConfigError(f"{PATH_KEY} 必须是绝对路径，当前是：{text!r}")
    try:
        p = p.resolve()
    except OSError as exc:
        raise WorkspaceConfigError(f"{PATH_KEY} 解析失败：{text!r}（{exc}）") from exc
    if not p.exists():
        raise WorkspaceConfigError(
            f"{PATH_KEY} 指向的目录不存在：{p}；"
            "请先创建目录，或运行 scripts/workspace_setup.py --path <目录> 自动创建。"
        )
    if not p.is_dir():
        raise WorkspaceConfigError(f"{PATH_KEY} 不是目录：{p}")
    return p


def _read_env_file(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_file.exists():
        return out
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def update_env_file(updates: dict[str, str], env_file: Path | None = None) -> list[str]:
    """只改指定 key = value 行，保留其余内容（含凭据、注释）不变。"""
    envf = Path(env_file) if env_file is not None else ENV_FILE
    if not envf.exists():
        raise WorkspaceConfigError(f"配置文件不存在：{envf}（先运行 install.py 生成模板）")
    text = envf.read_text(encoding="utf-8")
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    found: set[str] = set()
    pattern = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*=)(.*)$")
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        m = pattern.match(body)
        if not m:
            continue
        key = m.group(2)
        if key in updates:
            lines[i] = f"{m.group(1)}{key}{m.group(3)}{updates[key]}{ending or eol}"
            found.add(key)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += eol
    for key, value in updates.items():
        if key not in found:
            lines.append(f"{key}={value}{eol}")
    tmp = envf.with_name(envf.name + f".{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))
    try:
        shutil.copymode(envf, tmp)
    except OSError:
        pass
    os.replace(tmp, envf)
    return sorted(updates)


def read_feishu_state(state_path: Path | None = None) -> dict:
    p = Path(state_path) if state_path is not None else feishu_state_path()
    if not p.exists():
        raise WorkspaceConfigError(
            f"找不到 DSH 飞书插件配置：{p}。请先安装并连接 DSH 飞书插件，"
            "再运行 scripts/workspace_setup.py。"
        )
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceConfigError(f"DSH 飞书插件配置读不了：{p}（{exc}）") from exc
    if not isinstance(data, dict):
        raise WorkspaceConfigError(f"DSH 飞书插件配置格式不对：{p}")
    return data


def feishu_cwd_status(expected: str | Path, state_path: Path | None = None) -> dict:
    """返回插件的 sessionCwd 是否等于期望路径，只读、不修改。"""
    path = Path(state_path) if state_path is not None else feishu_state_path()
    data = read_feishu_state(path)
    current = str(data.get("sessionCwd") or DEFAULT_FEISHU_CWD).strip()
    return {
        "state_path": str(path),
        "current": current,
        "expected": str(Path(expected)),
        "matches": same_path(current, expected),
    }


def verify_feishu_session_cwd(expected: str | Path, state_path: Path | None = None) -> None:
    """硬校验：本地飞书插件新会话必须创建在 RPA_WORKSPACE_PATH。"""
    st = feishu_cwd_status(expected, state_path)
    if not st["matches"]:
        raise WorkspaceConfigError(
            f"DSH 飞书插件的会话位置是 {st['current']}，"
            f"但 {PATH_KEY} 要求 {expected}。请运行 scripts/workspace_setup.py 修正后再派发。"
        )


def sync_feishu_session_cwd(expected: str | Path, state_path: Path | None = None) -> dict:
    """把插件 state.json 的 sessionCwd 改为期望路径（原子写、先备份）。"""
    path = Path(state_path) if state_path is not None else feishu_state_path()
    data = read_feishu_state(path)
    current = str(data.get("sessionCwd") or DEFAULT_FEISHU_CWD).strip()
    if same_path(current, expected):
        return {"ok": True, "changed": False, "path": str(Path(expected)), "state_path": str(path)}
    backup = path.with_name(path.name + time.strftime(".bak-workspace-sync-%Y%m%d-%H%M%S"))
    try:
        shutil.copy2(path, backup)
    except OSError:
        backup = None
    data["sessionCwd"] = Path(expected).resolve().as_posix()
    data["updatedAt"] = int(time.time() * 1000)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        shutil.copymode(path, tmp)
    except OSError:
        pass
    os.replace(tmp, path)
    return {
        "ok": True, "changed": True, "path": data["sessionCwd"], "state_path": str(path),
        "backup": str(backup) if backup is not None else "",
    }


def _workspace_items(client: Any) -> list[dict]:
    try:
        data = client.list_workspaces()
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceConfigError(
            f"读取 DSH 工作区失败（DSH 桌面端是否已启动并开启 API 网关？）：{type(exc).__name__}: {exc}"
        ) from exc
    if isinstance(data, dict):
        data = data.get("workspaces") or data.get("items") or []
    return [x for x in (data or []) if isinstance(x, dict)]


def find_workspace_by_path(client: Any, expected: str | Path) -> dict | None:
    for ws in _workspace_items(client):
        if same_path(ws.get("path"), expected):
            return ws
    return None


def ensure_dsh_workspace(expected: str | Path, name: str | None = None) -> dict:
    """按路径找到 DSH 工作区；没有就创建。返回工作区 dict（含 id/name/path）。"""
    from dsh_client import DshClient

    expected_path = validate_workspace_path(str(expected))
    try:
        client = DshClient()
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceConfigError(
            f"无法连接本地 DSH 网关（需要已安装并启用 dsh-api-gateway）：{type(exc).__name__}: {exc}"
        ) from exc
    ws = find_workspace_by_path(client, expected_path)
    if ws is not None:
        return ws
    try:
        ws = client.get_or_create_workspace(expected_path, name=name or expected_path.name)
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceConfigError(f"在 DSH 创建/读取工作区失败：{type(exc).__name__}: {exc}") from exc
    if not isinstance(ws, dict) or not str(ws.get("id") or "").strip():
        raise WorkspaceConfigError(f"DSH 返回的工作区没有 id：{ws!r}")
    return ws


def verify_dsh_workspace(client: Any, workspace_id: str, expected: str | Path) -> dict:
    """硬校验：DSH_WORKSPACE_ID 对应的路径必须等于 RPA_WORKSPACE_PATH。"""
    wid = str(workspace_id or "").strip()
    if not wid:
        raise WorkspaceConfigError(f"缺 {WORKSPACE_ID_KEY}，请运行 scripts/workspace_setup.py 生成。")
    ws = next((x for x in _workspace_items(client) if str(x.get("id") or "") == wid), None)
    if ws is None:
        raise WorkspaceConfigError(
            f"{WORKSPACE_ID_KEY}={wid} 在 DSH 里不存在；请运行 scripts/workspace_setup.py 重新生成。"
        )
    actual = str(ws.get("path") or "")
    if not same_path(actual, expected):
        raise WorkspaceConfigError(
            f"{WORKSPACE_ID_KEY}={wid} 指向 {actual or '(空)'}，"
            f"但 {PATH_KEY} 是 {expected}。请运行 scripts/workspace_setup.py 修正后再派发。"
        )
    return ws

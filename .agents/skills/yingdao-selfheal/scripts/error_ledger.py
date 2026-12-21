"""报错台账：飞书在线表格记录 + 报错签名统计。

- 本地 ``state/error_ledger.json`` 的「日期 → 签名 → 最近一条 job」只用于统计；
  **不再用于拦截同日报错**——新 jobUuid 无论当天同类报错是否出现过，都入队修复。
- 每条新的报错都会写一行到 ``state/error_sheet_outbox.jsonl``；
  ``watch.py`` 的每一轮 tick 调用 ``flush_outbox()``，用 lark-cli 批量追加到
  飞书在线表格。轮询入队只做本地追加，不会被表格网络调用拖慢。
- 表格定位优先读运行目录 ``.env`` 公共区的 ``FEISHU_LEDGER_*`` 变量；旧版
  ``state/error_sheet.json`` 仅作兼容兜底（.env 配了台账时不再混用旧文件）。

只写台账/表格，不碰自愈应用工程文件。
"""
from __future__ import annotations

import hashlib
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
from selfheal_runtime import STATE_DIR, LOGS_DIR, load_skipped_apps, file_lock, ENV_FILE  # noqa: E402
STATE = STATE_DIR
LEDGER = STATE / "error_ledger.json"
SHEET_CONFIG = STATE / "error_sheet.json"
OUTBOX = STATE / "error_sheet_outbox.jsonl"
LOG = LOGS_DIR / "error_sheet.log"

# watch、notify 子进程、bridge 等会同时读改写台账。锁顺序固定：LEDGER → OUTBOX。
_LOCK = file_lock(LEDGER)
_OUTBOX_LOCK = file_lock(OUTBOX)


def _ledger_locked(fn):
    """把一次完整的台账读取-修改-写回串行化（可重入，网络调用也应在本锁内完成后再保存）。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)
    return wrapper


def _outbox_and_ledger_locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _LOCK, _OUTBOX_LOCK:
            return fn(*args, **kwargs)
    return wrapper


SHEET_NAME = "报错记录"
HEADERS = [
    "序号",
    "日期",
    "报错时间",
    "应用名称",
    "报错账号",
    "报错信息",
    "Job UUID",
    "应用 ID",
    "是否入队",
    "结果说明",
    "DSH Session ID",
    "修复状态",
    "修复过程",
    "修复建议",
]

# 与 monitor.parse_remark 同一口径（这里不 import monitor，避免给入队链路引入依赖）。
_REMARK_RE = re.compile(r"在【(?P<flow>[^】]+)】中第(?P<line>\d+)行：出错：(?P<err>.+)")
_PREFIX_RE = re.compile(r"^【[^】]*】")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm(text: object) -> str:
    """折叠空白、去首尾空格，防止只差空格的报错被当成两种。"""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _load_json(path: Path, default: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return default


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_ledger() -> dict:
    data = _load_json(LEDGER, {})
    if not isinstance(data.get("days"), dict):
        data["days"] = {}
    if not isinstance(data.get("next_seq"), int) or data["next_seq"] < 1:
        data["next_seq"] = 1
    data.setdefault("version", 1)
    return data


def save_ledger(data: dict) -> None:
    _write_json(LEDGER, data)


def _ledger_url_parts(url: str) -> tuple[str, str]:
    """从飞书表格 URL 解析 spreadsheet_token 和 sheet_id（取不出来就返回空串）。"""
    try:
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(str(url or "").strip())
        segments = [part for part in parsed.path.split("/") if part]
        try:
            idx = segments.index("sheets")
            token = segments[idx + 1] if idx + 1 < len(segments) else ""
        except ValueError:
            token = ""
        sheet_values = parse_qs(parsed.query).get("sheet") or []
        return token, (sheet_values[0] if sheet_values else "")
    except Exception:  # noqa: BLE001
        return "", ""


def _ledger_env_config() -> dict:
    """读 .env 公共区的 FEISHU_LEDGER_*。

    只要填了 FEISHU_LEDGER_URL（形如 /sheets/<token>?sheet=<sheet_id>）
    或 FEISHU_LEDGER_SPREADSHEET_TOKEN，就启用 .env 配置并整体以此为准，
    不把旧 state/error_sheet.json 的 sheet_id 等混进来。URL 填错时会得到
    空 token（由调用方报配置错误），不会静默回退到旧表。
    """
    try:
        from selfheal import load_env
        env = load_env(ENV_FILE)
    except Exception:  # noqa: BLE001
        return {}
    token = str(env.get("FEISHU_LEDGER_SPREADSHEET_TOKEN") or "").strip()
    sheet_id = str(env.get("FEISHU_LEDGER_SHEET_ID") or "").strip()
    url = str(env.get("FEISHU_LEDGER_URL") or "").strip()
    if url:
        url_token, url_sheet_id = _ledger_url_parts(url)
        if not token:
            token = url_token
        if not sheet_id:
            sheet_id = url_sheet_id
    if not url and not token:
        return {}
    return {
        "spreadsheet_token": token,
        "sheet_id": sheet_id,
        "sheet_name": str(env.get("FEISHU_LEDGER_SHEET_NAME") or SHEET_NAME).strip() or SHEET_NAME,
        "lark_profile": str(env.get("FEISHU_LEDGER_LARK_PROFILE") or "rpa-selfheal").strip() or "rpa-selfheal",
        "lark_identity": str(env.get("FEISHU_LEDGER_LARK_IDENTITY") or "user").strip() or "user",
    }


def load_sheet_config() -> dict:
    """报错台账配置：优先 .env 公共区 ENV 变量，兼容旧 state/error_sheet.json。"""
    env_cfg = _ledger_env_config()
    if env_cfg:
        return env_cfg
    return _load_json(SHEET_CONFIG, {})


def save_sheet_config(data: dict) -> None:
    _write_json(SHEET_CONFIG, data)


def event_day(ev: dict) -> str:
    """报错发生日（本地时区）。优先报错结束时间，其次开始/接收时间。"""
    for key in ("end", "start", "received_at"):
        m = _DATE_RE.search(str(ev.get(key) or ""))
        if m:
            return m.group(1)
    return datetime.now().strftime("%Y-%m-%d")


def split_error(raw: str) -> tuple[str, int | None, str]:
    """把「【job】任务失败，在【流程】中第N行：出错：…」拆成 流程/行号/报错详情。"""
    text = str(raw or "").strip()
    m = _REMARK_RE.search(text)
    if m:
        return m.group("flow").strip(), int(m.group("line")), m.group("err").strip()
    cleaned = _PREFIX_RE.sub("", text).strip()
    cleaned = re.sub(r"^任务失败[，,]\s*", "", cleaned).strip()
    return "", None, cleaned or text


def signature_of(app: str, flow: str, line: object, detail: str) -> str:
    # 同应用 + 同流程 + 同行 + 同报错详情 → 同一种报错
    return hashlib.sha1(
        "\x1f".join([_norm(app), _norm(flow), str(line if line not in (None, "") else ""), _norm(detail)]).encode("utf-8")
    ).hexdigest()


def event_info(ev: dict) -> dict:
    app = _norm(ev.get("robot_name") or "")
    flow, line, detail = split_error(ev.get("error") or "")
    signature = signature_of(app, flow, line, detail)
    return {
        "day": event_day(ev),
        "app": app,
        "account": _norm(ev.get("account") or ev.get("client") or ""),
        "flow": flow,
        "line": line,
        "detail": detail,
        "signature": signature,
        "time": str(ev.get("end") or ev.get("start") or ev.get("received_at") or "").strip(),
        "job_uuid": str(ev.get("job_uuid") or "").strip(),
        "app_id": str(ev.get("robot_uuid") or "").strip(),
    }


def make_row(info: dict, seq: int | str, queued: bool, note: str, session_id: str = "",
             repair_status: str = "", repair_process: str = "", repair_advice: str = "") -> list:
    """构造一行台账数据；seq 是 A 列展示序号（实际值在 flush 写表前续号）。"""
    flow = info.get("flow") or ""
    line = info.get("line")
    detail = info.get("detail") or ""
    if flow and line is not None:
        error_text = f"在【{flow}】中第{line}行：出错：{detail}"
    else:
        error_text = detail
    return [
        str(seq),
        info.get("day") or "",
        info.get("time") or "",
        info.get("app") or "",
        info.get("account") or "",
        error_text,
        info.get("job_uuid") or "",
        info.get("app_id") or "",
        "是" if queued else "否",
        note or "",
        str(session_id or ""),
        repair_status or "",
        repair_process or "",
        repair_advice or "",
    ]


def add_outbox(rows: list[list]) -> int:
    if not rows:
        return 0
    STATE.mkdir(parents=True, exist_ok=True)
    with _OUTBOX_LOCK:
        with OUTBOX.open("a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps({"row": row}, ensure_ascii=False) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
    return len(rows)


# ------------------------------------------------------------------ 表格同步

def _log(message: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{_now()} {message}\n")
    except OSError:
        pass


def _lark_cli() -> str:
    """找 lark-cli 可执行入口（保留 .cmd，Windows subprocess 可直接拉起）。"""
    for name in ("lark-cli.cmd", "lark-cli.exe", "lark-cli"):
        p = shutil.which(name)
        if p:
            return p
    for p in (
        Path(os.environ.get("APPDATA", "")) / "npm" / "lark-cli.cmd",
        Path(os.environ.get("APPDATA", "")) / "npm" / "lark-cli.ps1",
    ):
        if p.exists():
            return str(p)
    return "lark-cli.cmd"


def _run_lark(args: list[str], stdin: str | None = None, timeout: int = 180) -> tuple[bool, dict]:
    exe = _lark_cli()
    cfg = load_sheet_config()
    # 台账读写统一走「影刀修复助手」这个智能体的应用授权（用户在 2026-12-15 授权）。
    # 之前默认的 lark-cli profile 是用户个人的飞书 CLI；用户要求不要再用它操作这张表。
    profile = str(cfg.get("lark_profile") or "rpa-selfheal").strip()
    identity = str(cfg.get("lark_identity") or "user").strip()
    cmd = [exe]
    if profile:
        cmd += ["--profile", profile]
    if identity:
        cmd += ["--as", identity]
    cmd += args
    try:
        proc = subprocess.run(
            cmd,
            input=stdin.encode("utf-8") if stdin is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            cwd=str(BASE),
            env={**os.environ, "PYTHONIOENCODING": "utf-8",
                 "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1", "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1"},
        )
    except Exception as e:  # noqa: BLE001
        return False, {"error": f"{type(e).__name__}: {e}"}
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    payload: dict = {}
    for text in (out, err):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                payload = obj
                break
        except Exception:  # noqa: BLE001
            continue
    if proc.returncode == 0 and payload.get("ok") is True:
        return True, payload
    return False, {
        "returncode": proc.returncode,
        "stdout": out[-1500:],
        "stderr": err[-1500:],
        "payload": payload or None,
    }


def _sheet_job_rows(cfg: dict, job_ids: set[str]) -> tuple[dict[str, int], dict | None]:
    """按 G 列 Job UUID 找每条的当前实际行号，返回 ({job_uuid: row}, error)。

    本地 seq 是只增的台账序号，不是表格行号：表格可能被压缩、重建，
    此时同一 seq 对应的实际行会变。同步 K:N 前必须从表内身份列定位。
    """
    if not job_ids:
        return {}, None
    token = str(cfg.get("spreadsheet_token") or "").strip()
    sheet_id = str(cfg.get("sheet_id") or "").strip()
    sheet_name = str(cfg.get("sheet_name") or SHEET_NAME).strip()
    ok, info = _run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token])
    if not ok:
        return {}, {"step": "workbook-info", "detail": info}
    sheets = (info.get("data") or {}).get("sheets") or []
    target = next((s for s in sheets
                   if (sheet_id and str(s.get("sheet_id") or "") == sheet_id)
                   or (not sheet_id and str(s.get("sheet_name") or "") == sheet_name)), None)
    if target is None:
        return {}, {"error": "workbook-info 未找到报错记录子表", "sheet_id": sheet_id, "sheet_name": sheet_name}
    if not sheet_id:
        sheet_id = str(target.get("sheet_id") or "")
    row_count = int(target.get("row_count") or 0)
    if not sheet_id or row_count < 1:
        return {}, {"error": "报错记录子表没有可读取的行", "sheet_id": sheet_id, "row_count": row_count}
    ok, res = _run_lark([
        "sheets", "+cells-get", "--spreadsheet-token", token,
        "--sheet-id", sheet_id, "--range", f"G1:G{row_count}", "--include", "value",
    ])
    if not ok:
        return {}, {"step": "cells-get", "detail": res}
    data = res.get("data") or {}
    if data.get("has_more"):
        return {}, {"error": "G 列读取被截断，拒绝猜测行号"}
    found: dict[str, int] = {}
    for rg in data.get("ranges") or []:
        rows = rg.get("row_indices") or []
        values = rg.get("values") or rg.get("cells") or []
        for row, line in zip(rows, values):
            cell = line[0] if isinstance(line, list) and line else {}
            value = cell.get("value") if isinstance(cell, dict) else cell
            value = str(value or "").strip()
            if value in job_ids:
                found[value] = int(row)
    return found, None


def _assign_display_serials(cfg: dict, batch: list[list]) -> tuple[bool, dict]:
    """给即将追加的行分配 A 列展示序号：从在线表 A 列最大数字 +1 顺延。

    本地入队流水号 seq 只用于内部排序，不参与这里计算；不允许用 seq+1。
    """
    if not batch:
        return True, {}
    token = str(cfg.get("spreadsheet_token") or "").strip()
    sheet_id = str(cfg.get("sheet_id") or "").strip()
    sheet_name = str(cfg.get("sheet_name") or SHEET_NAME).strip()
    if not token:
        return False, {"error": "未配置飞书台账：state/error_sheet.json 缺 spreadsheet_token"}
    ok, info = _run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token])
    if not ok:
        return False, {"step": "workbook-info", "detail": info}
    sheets = (info.get("data") or {}).get("sheets") or []
    target = next((s for s in sheets
                   if (sheet_id and str(s.get("sheet_id") or "") == sheet_id)
                   or (not sheet_id and str(s.get("sheet_name") or "") == sheet_name)), None)
    if target is None:
        return False, {"error": "workbook-info 未找到报错记录子表", "sheet_id": sheet_id, "sheet_name": sheet_name}
    if not sheet_id:
        sheet_id = str(target.get("sheet_id") or "")
    row_count = int(target.get("row_count") or 0)
    if not sheet_id or row_count < 1:
        return False, {"error": "报错记录子表没有可读取的行", "sheet_id": sheet_id, "row_count": row_count}
    ok, res = _run_lark([
        "sheets", "+cells-get", "--spreadsheet-token", token,
        "--sheet-id", sheet_id, "--range", f"A1:A{row_count}", "--include", "value",
    ])
    if not ok:
        return False, {"step": "cells-get", "detail": res}
    data = res.get("data") or {}
    if data.get("has_more"):
        return False, {"error": "A 列读取被截断，拒绝猜测展示序号"}
    highest = 0
    for rg in data.get("ranges") or []:
        for line in rg.get("values") or rg.get("cells") or []:
            cell = line[0] if isinstance(line, list) and line else {}
            value = cell.get("value") if isinstance(cell, dict) else cell
            try:
                number = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if number > highest:
                highest = number
    start = highest + 1
    for row, number in zip(batch, range(start, start + len(batch))):
        row[0] = str(number)
    return True, {"start": start, "end": start + len(batch) - 1}


@_ledger_locked
def _remember_display_serials(rows: list[list]) -> None:
    """把已成功写入 A 列的展示序号记回本地 job（仅审计用，不改内部 seq）。"""
    try:
        led = load_ledger()
        jobs = led.get("jobs") or {}
        changed = False
        for row in rows:
            jid = str(row[6] or "").strip() if len(row) > 6 else ""
            job = jobs.get(jid)
            if not isinstance(job, dict):
                continue
            try:
                job["display_seq"] = int(str(row[0]).strip())
                changed = True
            except (TypeError, ValueError):
                continue
        if changed:
            save_ledger(led)
    except Exception as e:  # noqa: BLE001 - 已写表成功，本地审计字段失败不回滚、不重试
        _log(f"remember display_seq failed: {type(e).__name__}: {e}")


def append_rows_to_sheet(rows: list[list]) -> tuple[bool, dict]:
    """用 +table-put 的 append 模式把若干行追加到「报错记录」子表末尾。"""
    if not rows:
        return True, {"skipped": "empty"}
    cfg = load_sheet_config()
    token = str(cfg.get("spreadsheet_token") or "").strip()
    if not token:
        return False, {"error": "未配置飞书台账：state/error_sheet.json 缺 spreadsheet_token"}
    sheet_name = str(cfg.get("sheet_name") or SHEET_NAME).strip()
    sheet_id = str(cfg.get("sheet_id") or "").strip()
    if sheet_id:
        # +table-put 只能按子表名定位（且不存在的名字会被新建）；有 sheet_id 时
        # 先从 workbook-info 查出这个 id 当前的真实名字，子表改名后也照写不误。
        ok, info = _run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token])
        if not ok:
            return False, {"step": "workbook-info", "detail": info}
        sheets = (info.get("data") or {}).get("sheets") or []
        target = next((s for s in sheets if str(s.get("sheet_id") or "") == sheet_id), None)
        if target is None:
            return False, {"error": "workbook-info 未找到报错记录子表", "sheet_id": sheet_id}
        sheet_name = str(target.get("sheet_name") or "").strip()
        if not sheet_name:
            return False, {"error": "workbook-info 返回的子表缺少 sheet_name", "sheet_id": sheet_id}
    payload = {
        "sheets": [{
            "name": sheet_name,
            "mode": "append",
            "header": False,
            "columns": HEADERS,
            "data": rows,
        }]
    }
    # 「序号」= 表格行号 - 1（第 1 行是表头）→ 新行的区域可直接算出来，
    # 写入时带上与历史行一致的边框 / 行高 / 自动换行，续写不丢样式。
    args = ["sheets", "+table-put", "--spreadsheet-token", token, "--sheets", "-"]
    style_path = None
    try:
        seqs = [int(str(r[0])) for r in rows]
        start, end = min(seqs) + 1, max(seqs) + 1
        border = {k: {"style": "solid", "weight": "thin", "color": "#D9D9D9"}
                  for k in ("top", "bottom", "left", "right")}
        styles = {"styles": [{
            "name": sheet_name,
            "cell_styles": [
                {"range": f"A{start}:N{end}", "vertical_alignment": "middle", "border_styles": border},
                {"range": f"A{start}:A{end}", "horizontal_alignment": "center"},
                {"range": f"B{start}:B{end}", "horizontal_alignment": "center"},
                {"range": f"I{start}:I{end}", "horizontal_alignment": "center"},
                {"range": f"L{start}:L{end}", "horizontal_alignment": "center"},
                {"range": f"F{start}:F{end}", "word_wrap": "auto-wrap"},
                {"range": f"J{start}:J{end}", "word_wrap": "auto-wrap"},
                {"range": f"M{start}:N{end}", "word_wrap": "auto-wrap"},
            ],
            "row_sizes": [{"range": f"{start}:{end}", "type": "pixel", "size": 30}],
        }]}
        style_path = STATE / f".error_sheet_styles_{os.getpid()}.tmp.json"
        style_path.write_text(json.dumps(styles, ensure_ascii=False), encoding="utf-8")
        rel = style_path.relative_to(BASE).as_posix()
        args += ["--styles", "@" + rel]
    except Exception as e:  # noqa: BLE001 - 样式兜底失败不影响数据写入
        _log(f"style payload skipped: {type(e).__name__}: {e}")
        style_path = None
    try:
        return _run_lark(args, stdin=json.dumps(payload, ensure_ascii=False))
    finally:
        if style_path is not None:
            try:
                style_path.unlink()
            except OSError:
                pass


def _recover_orphan_outbox_lines() -> int:
    """把上次 flush 在改名后崩溃遗留的 ``*.flushing`` 行收回 outbox。

    调用方必须已持有 LEDGER + OUTBOX 两把锁。按整行去重，保证至少不丢行。
    """
    orphans = sorted((p for p in STATE.glob("error_sheet_outbox.*.flushing") if p.is_file()),
                     key=lambda p: p.stat().st_mtime)
    if not orphans:
        return 0
    existing: list[str] = []
    if OUTBOX.exists():
        try:
            existing = [ln for ln in OUTBOX.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            existing = []
    seen = set(existing)
    recovered: list[str] = []
    for tmp in orphans:
        try:
            lines = [ln for ln in tmp.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            continue
        for ln in lines:
            if ln not in seen:
                seen.add(ln)
                recovered.append(ln)
    if recovered:
        combined = recovered + existing
        tmp_out = OUTBOX.with_name(OUTBOX.name + f".recover.{os.getpid()}.tmp")
        tmp_out.write_text("\n".join(combined) + "\n", encoding="utf-8")
        os.replace(tmp_out, OUTBOX)
    for tmp in orphans:
        try:
            tmp.unlink()
        except OSError:
            pass
    return len(recovered)


@_outbox_and_ledger_locked
def flush_outbox(limit: int = 200) -> dict:
    """把本地 outbox 的行批写入飞书表格；失败保留待下次 tick 重试。"""
    _recover_orphan_outbox_lines()
    if not OUTBOX.exists():
        return {"ok": True, "written": 0, "pending": 0}
    tmp = OUTBOX.with_name(f"error_sheet_outbox.{os.getpid()}.flushing")
    try:
        os.replace(OUTBOX, tmp)
    except FileNotFoundError:
        return {"ok": True, "written": 0, "pending": 0}
    except OSError as e:
        return {"ok": False, "written": 0, "error": f"{type(e).__name__}: {e}"}
    try:
        lines = [ln for ln in tmp.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "written": 0, "error": f"读取 outbox 失败: {e}"}
    rows: list[list] = []
    rest: list[str] = []
    ignored_apps = load_skipped_apps()
    ignored_rows = 0
    for ln in lines:
        try:
            row = json.loads(ln).get("row")
            if isinstance(row, list) and len(row) == len(HEADERS):
                if ignored_apps.matches(row[3], row[7]):
                    ignored_rows += 1
                    continue
                rows.append(row)
            else:
                rest.append(ln)
        except Exception:  # noqa: BLE001
            rest.append(ln)
    batch, tail = rows[:limit], rows[limit:]
    written = 0
    ok = True
    err: dict = {}
    if batch:
        serial_ok, serial_info = _assign_display_serials(load_sheet_config(), batch)
        if not serial_ok:
            ok, err = False, serial_info
            _log(f"display serial lookup failed: {json.dumps(err, ensure_ascii=False)[:800]}")
        else:
            ok, err = append_rows_to_sheet(batch)
            if ok:
                written = len(batch)
                _remember_display_serials(batch)
            else:
                _log(f"append failed: {json.dumps(err, ensure_ascii=False)[:800]}")
    # 没写成的（失败批次 + 超 limit 的尾巴 + 坏行）放回 outbox 头部顺序重试
    if not ok and batch:
        tail = batch + tail
    remaining_lines = [json.dumps({"row": r}, ensure_ascii=False) for r in tail] + rest
    try:
        if remaining_lines:
            with OUTBOX.open("a", encoding="utf-8") as f:
                for ln in remaining_lines:
                    f.write(ln + "\n")
        try:
            tmp.unlink()
        except OSError:
            pass
    except OSError as e:
        return {"ok": False, "written": written, "error": f"回写 outbox 失败: {e}"}
    pending = len(tail) + len(rest)
    return {"ok": ok, "written": written, "pending": pending, "ignored": ignored_rows,
            "error": err or None}


@_ledger_locked
def record_session(job_uuid: str, session_id: str, title: str = "") -> dict:
    """把 dispatch 刚建出的 DSH sessionId 写回该报错在台账里的那一行（M 列）。

    同时把映射存进本地 ledger.jobs，供 ``sync_pending_sessions`` 失败重试。
    """
    jid = str(job_uuid or "").strip()
    sid = str(session_id or "").strip()
    if not jid or not sid:
        return {"ok": False, "error": "empty job_uuid/session_id"}
    led = load_ledger()
    job = (led.get("jobs") or {}).get(jid)
    if not isinstance(job, dict):
        return {"ok": False, "error": f"台账里没有这个 job_uuid: {jid}"}
    job["session_id"] = sid
    job["session_title"] = title or ""
    job["session_saved_at"] = _now()
    job["session_sheet_synced"] = False
    save_ledger(led)
    r = sync_pending_sessions()
    return {"ok": bool(r.get("ok")), "row": (r.get("rows") or {}).get(jid),
            "written": r.get("written", 0), "error": r.get("error")}


@_ledger_locked
def sync_pending_sessions(limit: int = 20) -> dict:
    """把 ledger 里记录了 session_id 但还没写进表格 M 列的行补写。"""
    led = load_ledger()
    jobs = led.get("jobs") or {}
    ignored_apps = load_skipped_apps()
    pend = [(jid, j) for jid, j in jobs.items()
            if isinstance(j, dict) and j.get("session_id") and not j.get("session_sheet_synced")
            and not ignored_apps.matches(j.get("app"), j.get("app_id"))]
    if not pend:
        return {"ok": True, "written": 0, "pending": 0}
    cfg = load_sheet_config()
    token = str(cfg.get("spreadsheet_token") or "").strip()
    if not token:
        return {"ok": False, "written": 0, "pending": len(pend),
                "error": "未配置飞书台账：state/error_sheet.json 缺 spreadsheet_token"}
    rows, rerr = _sheet_job_rows(cfg, {str(jid) for jid, _ in pend[:limit]})
    if rerr:
        _log(f"session_id row lookup failed: {json.dumps(rerr, ensure_ascii=False)[:600]}")
        return {"ok": False, "written": 0, "pending": len(pend), "error": rerr}
    written = 0
    written_rows: dict[str, int] = {}
    error: dict = {}
    for jid, j in pend[:limit]:
        seq = int(j.get("seq") or 0)
        if seq <= 0:
            continue
        row = rows.get(str(jid))
        if not row:
            error = {"error": "报错记录 G 列未找到该 job_uuid，未写入（不再按 seq+1 猜行号）", "job_uuid": jid}
            _log(f"session_id cells-set skipped for {jid}: {json.dumps(error, ensure_ascii=False)}")
            break
        payload = [[{"value": str(j["session_id"])}]]
        ok, res = _run_lark([
            "sheets", "+cells-set", "--spreadsheet-token", token,
            "--sheet-id", str(cfg.get("sheet_id") or ""),
            "--range", f"K{row}",
            "--cells", json.dumps(payload, ensure_ascii=False),
        ])
        if ok:
            j["session_sheet_synced"] = True
            written += 1
            written_rows[jid] = row
        else:
            error = res
            _log(f"session_id cells-set failed for {jid}: {json.dumps(res, ensure_ascii=False)[:600]}")
            break
    if written:
        save_ledger(led)
    pending = sum(1 for _jid, j in (led.get("jobs") or {}).items()
                  if isinstance(j, dict) and j.get("session_id") and not j.get("session_sheet_synced")
                  and not ignored_apps.matches(j.get("app"), j.get("app_id")))
    return {"ok": not error, "written": written, "pending": pending, "rows": written_rows,
            "error": error or None}


def classify_repair(result: object) -> str:
    """把 notify 的 result 文案归类成「修复状态」：已修复 / 部分修复 / 未修复。"""
    text = str(result or "").strip()
    if not text:
        return ""
    verdict = text
    while verdict.startswith(("补充修复：", "补充修复:")):
        verdict = verdict[5:].lstrip()
    if verdict.startswith("部分修复"):
        return "部分修复"
    negative = ("未修复", "未解决", "未通过", "失败", "停止", "不修", "无法")
    positive = ("已完成", "已修复", "无需修复", "验证通过", "已解决", "运行正常")
    if any(k in verdict for k in negative):
        return "未修复"
    if any(k in verdict for k in positive):
        return "已修复"
    return "未修复"


def _find_job_for_report(report: dict, led: dict) -> str:
    jobs = led.get("jobs") or {}
    for k in ("job_uuid", "jobUuid"):
        ju = str(report.get(k) or "").strip()
        if ju and ju in jobs:
            return ju
    app = _norm(report.get("app_name") or report.get("appName") or "")
    errors = report.get("errors") or []
    err = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
    flow = _norm(err.get("flow") or "")
    line = err.get("line_no", err.get("line"))
    msg = str(err.get("message") or "").strip()
    if app and msg:
        sig = signature_of(app, flow, line, msg)
        cand = [jid for jid, j in jobs.items()
                if isinstance(j, dict) and j.get("app") == app and j.get("signature") == sig]
        if cand:
            return max(cand, key=lambda x: int((jobs[x].get("seq") or 0)))
    # 最后退到 应用 + 日期（同一天同应用的最近一条），避免模板缺 job_uuid 时丢报告。
    times = report.get("times") or []
    day = str(times[0])[:10] if times else ""
    if app and day:
        cand = [jid for jid, j in jobs.items()
                if isinstance(j, dict) and j.get("app") == app and j.get("day") == day]
        if cand:
            return max(cand, key=lambda x: int((jobs[x].get("seq") or 0)))
    return ""


@_ledger_locked
def record_report(report: dict) -> dict:
    """notify.py 发通报时调用：把 修复状态/修复过程/修复建议 写进对应台账行。

    兼容 report 不带 job_uuid 的旧模板：退到「应用+流程+行号+报错」签名匹配，
    再退到「应用+日期」最近一条。写入失败保留在 ledger.jobs，watch 下一轮重试。
    """
    if not isinstance(report, dict):
        return {"ok": False, "error": "report 不是对象"}
    led = load_ledger()
    jid = _find_job_for_report(report, led)
    if not jid:
        return {"ok": False, "error": "台账里找不到对应的报错行（job_uuid/应用+报错/应用+日期 均未匹配）"}
    jobs = led.setdefault("jobs", {})
    job = jobs[jid]
    result = str(report.get("result") or "").strip()
    advice = report.get("advice") or []
    if isinstance(advice, list):
        advice_text = "\n".join(f"{i + 1}. {str(x).strip()}"
                                 for i, x in enumerate(advice) if str(x).strip())
    else:
        advice_text = str(advice).strip()
    job["repair_status"] = classify_repair(result) or "未修复"
    job["repair_process"] = str(report.get("process") or "").strip()
    job["repair_result"] = result
    job["repair_advice"] = advice_text
    job["repair_saved_at"] = _now()
    job["repair_sheet_synced"] = False
    save_ledger(led)
    r = sync_pending_reports()
    return {"ok": bool(r.get("ok")), "job_uuid": jid,
            "status": job.get("repair_status"), "written": r.get("written", 0),
            "error": r.get("error")}


@_ledger_locked
def sync_pending_reports(limit: int = 20) -> dict:
    """把 ledger 里已记录、但还没写进表格 L:N 列的修复信息补写。"""
    led = load_ledger()
    jobs = led.get("jobs") or {}
    ignored_apps = load_skipped_apps()
    pend = [(jid, j) for jid, j in jobs.items()
            if isinstance(j, dict) and j.get("repair_status") and not j.get("repair_sheet_synced")
            and not ignored_apps.matches(j.get("app"), j.get("app_id"))]
    if not pend:
        return {"ok": True, "written": 0, "pending": 0}
    cfg = load_sheet_config()
    token = str(cfg.get("spreadsheet_token") or "").strip()
    if not token:
        return {"ok": False, "written": 0, "pending": len(pend),
                "error": "未配置飞书台账：state/error_sheet.json 缺 spreadsheet_token"}
    rows, rerr = _sheet_job_rows(cfg, {str(jid) for jid, _ in pend[:limit]})
    if rerr:
        _log(f"repair report row lookup failed: {json.dumps(rerr, ensure_ascii=False)[:600]}")
        return {"ok": False, "written": 0, "pending": len(pend), "error": rerr}
    written = 0
    written_rows: dict[str, int] = {}
    error: dict = {}
    for jid, j in pend[:limit]:
        seq = int(j.get("seq") or 0)
        if seq <= 0:
            continue
        row = rows.get(str(jid))
        if not row:
            error = {"error": "报错记录 G 列未找到该 job_uuid，未写入（不再按 seq+1 猜行号）", "job_uuid": jid}
            _log(f"repair report cells-set skipped for {jid}: {json.dumps(error, ensure_ascii=False)}")
            break
        payload = [[
            {"value": str(j.get("repair_status") or "")},
            {"value": str(j.get("repair_process") or "")},
            {"value": str(j.get("repair_advice") or "")},
        ]]
        ok, res = _run_lark([
            "sheets", "+cells-set", "--spreadsheet-token", token,
            "--sheet-id", str(cfg.get("sheet_id") or ""),
            "--range", f"L{row}:N{row}",
            "--cells", json.dumps(payload, ensure_ascii=False),
        ])
        if ok:
            j["repair_sheet_synced"] = True
            written += 1
            written_rows[jid] = row
        else:
            error = res
            _log(f"repair report cells-set failed for {jid}: {json.dumps(res, ensure_ascii=False)[:600]}")
            break
    if written:
        save_ledger(led)
    pending = sum(1 for _jid, j in (led.get("jobs") or {}).items()
                  if isinstance(j, dict) and j.get("repair_status") and not j.get("repair_sheet_synced")
                  and not ignored_apps.matches(j.get("app"), j.get("app_id")))
    return {"ok": not error, "written": written, "pending": pending, "rows": written_rows,
            "error": error or None}


def _job_by_key(key: str):
    led = load_ledger()
    jobs = led.get("jobs") or {}
    k = str(key or "")
    for jid, j in jobs.items():
        if isinstance(j, dict) and j.get("key") == k:
            return led, jid, j
    if k.startswith("job_uuid:"):
        jid = k.split(":", 1)[1]
        j = jobs.get(jid)
        if isinstance(j, dict):
            return led, jid, j
    return led, None, None


@_ledger_locked
def mark_skipped_by_key(key: str, note: str = "") -> dict:
    """`dlq.set_status(..., "skipped")` 时同步把 修复状态 标成「已跳过」。"""
    led, jid, job = _job_by_key(key)
    if not isinstance(job, dict):
        return {"ok": False, "error": f"台账里找不到 key: {key}"}
    changed = job.get("repair_status") != "已跳过"
    job["repair_status"] = "已跳过"
    job["repair_skip_note"] = str(note or "")
    if changed:
        job["repair_sheet_synced"] = False
        save_ledger(led)
    return {"ok": True, "job_uuid": jid, "changed": changed}


@_ledger_locked
def mark_feishu_dispatch(job_uuid: str, message_id: str = "") -> dict:
    """记下这条报错是通过「用户身份飞书私聊消息」派发的（供 notify.py 避免重复私聊推送）。"""
    led = load_ledger()
    jobs = led.get("jobs") or {}
    job = jobs.get(str(job_uuid or ""))
    if not isinstance(job, dict):
        return {"ok": False, "error": f"台账里没有这个 job_uuid: {job_uuid}"}
    job["dispatch_via"] = "feishu"
    job["feishu_message_id"] = str(message_id or "")
    job["dispatch_marked_at"] = _now()
    save_ledger(led)
    return {"ok": True}


def is_feishu_dispatched(job_uuid: str) -> bool:
    """该报错是否由「用户身份飞书私聊消息」触发的自愈会话。"""
    if not job_uuid:
        return False
    led = load_ledger()
    job = (led.get("jobs") or {}).get(str(job_uuid)) or {}
    return isinstance(job, dict) and str(job.get("dispatch_via") or "") == "feishu"


def _cmd() -> int:
    """手工入口：--flush 刷新 outbox；--status 看台账；--cols 看列名。"""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--flush", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--sync-sessions", action="store_true")
    ap.add_argument("--sync-reports", action="store_true")
    a = ap.parse_args()
    if a.flush:
        print(json.dumps(flush_outbox(), ensure_ascii=False, indent=2))
        return 0
    if a.sync_sessions:
        print(json.dumps(sync_pending_sessions(), ensure_ascii=False, indent=2))
        return 0
    if a.sync_reports:
        print(json.dumps(sync_pending_reports(), ensure_ascii=False, indent=2))
        return 0
    if a.status:
        led = load_ledger()
        cfg = load_sheet_config()
        days = {d: len(v or {}) for d, v in (led.get("days") or {}).items()}
        print(json.dumps({"sheet": cfg, "next_seq": led.get("next_seq"), "days": days,
                          "outbox_exists": OUTBOX.exists(),
                          "outbox_lines": len(OUTBOX.read_text(encoding="utf-8").splitlines()) if OUTBOX.exists() else 0},
                         ensure_ascii=False, indent=2))
        return 0
    print(json.dumps({"headers": HEADERS, "sheet_name": SHEET_NAME}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cmd())

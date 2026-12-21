"""即时修复队列：登记 watch.py 轮询到的调度失败 → 落盘排队 → 等客户端空闲再修。

设计取舍（2026-12-17 起只保留轮询发现，任务运行回调已移除）：

1. **登记与修复分离**。
   watch.py 每 60 秒从开放平台拉取调度失败任务，只做「转换 + 落盘登记」；
   修复要占 Studio，必须等空闲 —— 所以这些事都放进队列，等 watch.py 下一轮再干。

2. **幂等靠 jobUuid**（历史队列项可能还带 idempotentUuid，继续兼容）。
   同一个失败只登记一次，不会因为轮询窗口重叠而修好几遍。

3. **只收 status=error**。

4. **队列是 append-only 的 jsonl，状态更新写 repair_status.json**。
   不用 sqlite：条目少，文件足够，而且出问题时能直接用眼睛看、用手改。

5. **只收「控制台调度」的失败**（2026-12-13 收窄）。
   本机计划触发器不在自愈范围内，所以队列里不再有 log_poll 来源的条目。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import error_ledger

BASE = Path(__file__).resolve().parent
from selfheal_runtime import STATE_DIR, cleanup_job_temp, file_lock  # noqa: E402
STATE = STATE_DIR
QUEUE = STATE / "repair_queue.jsonl"      # 登记过的失败项（append-only）
STATUS = STATE / "repair_status.json"     # 每条的状态：pending/running/done/failed/skipped

# 跨进程锁：watch / authorize / bridge 都会改 repair_status.json。
_LOCK = file_lock(STATUS)

# 队列项的终态。到了终态就不再被 watch 捞起来。
FINAL = ("done", "failed", "skipped", "expired")

# 超过这个时长的待修项不再自动动手，只在日报里标「已过期」。
# 理由：页面结构天天变，两天前的「元素找不到」拿现在的页面去修，很可能修错。
EXPIRE_HOURS = 24


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _load_status() -> dict:
    try:
        return json.loads(STATUS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_status(d: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATUS)


def _dedup_key(ev: dict) -> str:
    """幂等键。

    **优先 jobUuid**：watch.py 轮询到的失败事件带 jobUuid，历史队列项可能还带
    idempotentUuid；统一用 jobUuid 做身份，保证同一条失败只登记一次。

    没有 jobUuid 才退到 idempotentUuid，再没有就用「应用+报错原文」合并。
    """
    # 队列里存的是 snake_case（job_uuid / idempotent_uuid），
    # 但历史上也见过 camelCase 的载荷，两种都认，别因为字段名不同又退化成签名去重。
    for k in ("job_uuid", "idempotent_uuid", "jobUuid", "idempotentUuid"):
        v = str(ev.get(k) or "").strip()
        if v:
            return k + ":" + v
    return "sig:%s|%s" % (ev.get("robot_name") or "", (ev.get("error") or "")[:120])


def enqueue(events: list[dict]) -> dict:
    """登记轮询到的新失败。同一个 job 重复的直接忽略；其它新报错一律入队（不再按当日同类去重）。

    每条新的报错都会写一行到飞书报错台账的 outbox，
    由 watch.py 每一轮 tick 追加到在线表格（这里只做本地快速写入，不阻塞后续轮询）。
    """
    if not events:
        return {"ok": True, "added": 0, "dup": 0, "day_dup": 0}
    # 状态、台账、outbox 一起串行化；锁顺序固定为 STATUS → LEDGER → OUTBOX。
    with _LOCK, error_ledger._LOCK:
        STATE.mkdir(parents=True, exist_ok=True)
        st = _load_status()
        ledger = error_ledger.load_ledger()
        seq = int(ledger.get("next_seq") or 1)
        rows: list[list] = []
        added, dup = 0, 0
        with QUEUE.open("a", encoding="utf-8") as f:
            for ev in events:
                key = _dedup_key(ev)
                # 同一个 key 已经登记过（不管是待修还是已修完），都不再重复入队
                if key in st:
                    dup += 1
                    continue

                info = error_ledger.event_info(ev)
                day = info["day"]
                sig = info["signature"]
                daymap = ledger.setdefault("days", {}).setdefault(day, {})
                # 仅保留按日签名的统计信息；不再用它去重/跳过——有报错就入队修复。
                daymap[sig] = {
                    "job_uuid": info.get("job_uuid") or "",
                    "key": key,
                    "app": info.get("app") or "",
                    "flow": info.get("flow") or "",
                    "line": info.get("line"),
                    "detail": info.get("detail") or "",
                    "first_at": _now(),
                }
                ev["key"] = key
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                st[key] = {"status": "pending", "at": _now(), "robot_name": ev.get("robot_name") or "",
                           "error": (ev.get("error") or "")[:200],
                           "error_signature": sig}
                # A 列展示序号在 flush_outbox 写表前按在线表 A 列顺延；
                # seq 仅是本地内部流水号，不再展示。
                rows.append(error_ledger.make_row(info, "", True, "有报错 → 已入队"))
                ledger.setdefault("jobs", {})[info.get("job_uuid") or key] = {
                    "seq": seq, "day": day, "signature": sig, "key": key, "queued": True,
                    "app": info.get("app") or "", "app_id": info.get("app_id") or "",
                    "flow": info.get("flow") or "",
                    "line": info.get("line"), "detail": info.get("detail") or "",
                }
                seq += 1
                added += 1
            # flush/fsync 必须在 with 块**里面**：
            # 退出 with 时文件已关闭，再 flush 会 ValueError: I/O operation on closed file。
            # 必须 fsync：watch 随后会推进轮询游标，只 flush 到 OS 缓冲时断电会丢条目。
            f.flush()
            os.fsync(f.fileno())
        ledger["next_seq"] = seq
        error_ledger.save_ledger(ledger)
        _save_status(st)
        if rows:
            error_ledger.add_outbox(rows)
    # day_dup 保留为 0：兼容 watch.py 等旧调用方读取该字段。
    return {"ok": True, "added": added, "dup": dup, "day_dup": 0}


def pending(include_running: bool = False) -> list[dict]:
    """取出还没处理的项，按登记时间先后。"""
    with _LOCK:
        st = _load_status()
    if not QUEUE.exists():
        return []
    want = ("pending", "running") if include_running else ("pending",)
    out: dict[str, dict] = {}
    for line in QUEUE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001  坏行跳过，不要因为一行坏了整天不干活
            continue
        s = (st.get(ev.get("key") or "") or {}).get("status")
        if s in want:
            out[ev.get("key") or ""] = ev     # 同 key 以最后一行为准
    return sorted(out.values(), key=lambda e: e.get("received_at") or "")


def find_any(key_or_job: str) -> dict | None:
    """按 key 或 jobUuid 在**整个队列**里找一条（包括 dispatched/done）。"""
    want = (key_or_job or "").strip()
    if not want or not QUEUE.exists():
        return None
    found = None
    for line in QUEUE.read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if ev.get("key") == want or ev.get("job_uuid") == want:
            found = ev
    return found


def is_expired(ev: dict, hours: int = EXPIRE_HOURS) -> bool:
    raw = str(ev.get("received_at") or "")
    try:
        return datetime.now() - datetime.fromisoformat(raw) > timedelta(hours=hours)
    except Exception:  # noqa: BLE001
        return False                      # 时间解析不出来就不当作过期，宁可多修一次


def set_status(key: str, status: str, *, mark_ledger: bool = True, **extra) -> None:
    with _LOCK:
        st = _load_status()
        cur = st.get(key) or {}
        cur.update({"status": status, "updated_at": _now()})
        cur.update(extra)
        st[key] = cur
        _save_status(st)
        if status in FINAL:
            job_uuid = str(cur.get("job_uuid") or extra.get("job_uuid") or "").strip()
            if not job_uuid and str(key).startswith("job_uuid:"):
                job_uuid = str(key).split(":", 1)[1]
            if job_uuid:
                try:
                    cleanup_job_temp(job_uuid)
                except Exception:  # noqa: BLE001 - 清理失败不能影响状态落盘
                    pass
    if status == "skipped" and mark_ledger:
        # 修复状态列也标「已跳过」；下次 watch tick 会补写到台账。
        try:
            error_ledger.mark_skipped_by_key(key, extra.get("note") or "")
        except Exception:  # noqa: BLE001
            pass


def stats() -> dict:
    with _LOCK:
        st = _load_status()
    out: dict[str, int] = {}
    for v in st.values():
        s = str(v.get("status") or "unknown")
        out[s] = out.get(s, 0) + 1
    return out


def waiting_auth_fresh(minutes: int = 15) -> int:
    """还在等授权的条数（算「占用」）。

    为什么要把 waiting_auth 也算占用：一条失败停手等人拍板时，如果只把 dispatched
    当在修，watch 会再派一个新会话，等人点了「继续修」就变成两个会话同时动 Studio。

    为什么加时效：authorize.py 万一没跑，waiting_auth 会永远不动 —— 不能让几条
    过期的 waiting_auth 把整条队列永久堵死。
    """
    with _LOCK:
        st = _load_status()
    n = 0
    for v in st.values():
        if str(v.get("status") or "") != "waiting_auth":
            continue
        raw = str(v.get("updated_at") or "")
        try:
            if datetime.now() - datetime.fromisoformat(raw) <= timedelta(minutes=minutes):
                n += 1
        except Exception:  # noqa: BLE001  时间坏了就当它还新鲜，保守不派发
            n += 1
    return n


def find_app_id(robot_name: str) -> str:
    """按应用名找 app_id。

    失败事件里可能只有 robotName（应用显示名），而下发修复只认 app_id。
    这里查客户端本地工程目录，找 package.json 里 name 对得上的那个，作为兜底。
    找不到就返回空 —— 宁可跳过，也不拿猜的 id 去乱修。
    """
    want = (robot_name or "").strip()
    if not want:
        return ""
    users = Path(os.environ.get("LOCALAPPDATA") or "") / "ShadowBot" / "users"
    if not users.exists():
        return ""
    hits: list[str] = []
    for pkg in users.glob("*/apps/*/xbot_robot/package.json"):
        # `apps/<app_id>_Release/` 是运行时的下载副本，跟 `apps/<app_id>/` 是同一个应用。
        # 不排除它，「同名应用出现两个」会让唯一性判断永远失败 —— 实测就是这么踩的：
        # AI自动修复流程探索 同时存在 6ebf802e-… 和 6ebf802e-…_Release，结果 find_app_id 返回空。
        if pkg.parents[1].name.endswith("_Release"):
            continue
        try:
            d = json.loads(pkg.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if str(d.get("name") or "").strip() == want:
            hits.append(pkg.parents[1].name)      # …/apps/<app_id>/xbot_robot/package.json
    # 同名应用可能存在于多个账号目录下，去重后只认唯一那个
    uniq = list(dict.fromkeys(hits))
    return uniq[0] if len(uniq) == 1 else ""


def resolve_app_id(ev: dict) -> str:
    """确定这条失败该修哪个本地应用。

    优先用事件里的 robotUuid（就是应用 id，最准），但**必须在本机存在**才认：
    应用只在云桌面账号名下、没共享给本机修复账号时，本地没有它的工程目录，
    拿这个 id 去 `app open` 只会得到「打不开」，不如早点说清楚。

    只有事件确实没带 robotUuid（老队列项）时才按应用名兜底。
    带了 id 但本机没有对应工程时直接返回空：即使本机有同名旧应用也不能改错。
    """
    app_id = (ev.get("robot_uuid") or "").strip()
    name = (ev.get("robot_name") or "").strip()
    if app_id:
        users = Path(os.environ.get("LOCALAPPDATA") or "") / "ShadowBot" / "users"
        if users.is_dir():
            for u in users.iterdir():
                if (u / "apps" / app_id).is_dir():
                    return app_id
        return ""
    return find_app_id(name)


GENERIC_ROBOT = re.compile(r"^\s*$")

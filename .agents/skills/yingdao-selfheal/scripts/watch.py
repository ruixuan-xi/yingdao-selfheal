"""即时修复守护：轮询调度失败 → 落盘排队 → 等客户端空闲就立刻修。

## 为什么要它

每日巡检（monitor.py）把漏掉的失败补入同一条 Agent 队列，用户真正想要的是**出错就修**。
本进程每 60 秒从开放平台拉取控制台调度的失败任务（status=error），
按账号过滤后落到 repair_queue.jsonl，再把这些排队项真正修掉。
2026-12-17 起不再接收影刀「任务运行回调」，失败发现只有轮询这一条路。

## 覆盖范围（2026-12-13 收窄）

**只管「控制台调度」这一条通道。** 本机客户端里配的计划触发器不再纳入：
用户明确说「先不考虑触发器运行报错，只考虑调度」。

所以本进程**不再扫本机日志找失败**。那种做法是 2026-12-12 为了兜住本机触发器才加的，
现在没有意义，而且会把「本地手动跑一下」也当成故障去改线上应用。
日志仍然读，但只用来判断客户端忙不忙（见 is_idle_fast）。

## 失败从哪来

**轮询开放平台**：默认每 60 秒拉一次最近的失败任务，按 `MONITOR_ACCOUNTS`
过滤后入队。这是唯一的发现方式，不依赖公网服务器或回调配置，最多慢约 1 分钟。
每次拉取的时间窗有 10 分钟重叠，入队靠 `jobUuid` 去重，同一个失败不会修两遍。
任务运行回调已移除，不再需要任何回调 URL / token。

## 核心约束：必须等空闲

轮询到失败时，客户端可能正在跑别的应用，或者人正在 Studio 里改它。此时动手会直接触发
「触发时有应用正在编辑，任务执行失败」——**自愈自己把生产任务挤掉了**。
所以每次动手前都要确认「没有任何任务在跑、Studio 没开着应用」。

用户明确要求：**一直被占就无限等**，不设放弃超时。
但队列项本身有 24 小时时效（dlq.EXPIRE_HOURS）：过期的不再动手，
只在日报里标出来 —— 页面结构天天变，拿两天前的报错去修很可能修错。

## 判定空闲的三条依据（都要满足）

1. `xbot-cli info` 的 `mode == console`（不是 studio/编辑态）
2. `hasStudioOpened == False`
3. 本地日志里最后一个 `xbot engine running` 之后出现过 `xbot engine exited`（或从没 running 过）

第 3 条是必要的：`info` 只反映 Studio 是否打开，**不反映有没有任务在跑**。
"""
from __future__ import annotations

import argparse
import re
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import dlq  # noqa: E402
import selfheal  # noqa: E402
from selfheal_runtime import load_skipped_apps  # noqa: E402

CLI = selfheal.CLI
LOG_DIR = Path(os.environ.get("LOCALAPPDATA") or "") / "ShadowBot" / "log"

# 调度失败轮询：唯一发现方式（2026-12-17 起任务运行回调已移除）。
# 每次拉取最近时间窗的 status=error 任务，靠 jobUuid 去重入队。
DEFAULT_POLL_SECONDS = 60
POLL_OVERLAP_MIN = 10          # 每次往前多取 10 分钟，防边界漏单
POLL_LOOKBACK_MIN = 120        # 首次启动 / 状态丢失时，回看 2 小时
POLL_MAX_HOURS = 24            # 再怎么补也只看最近 24 小时（太老的不修）
_WARNED_SKIP_NAMES: set[tuple[str, str, tuple[str, ...]]] = set()


# 主动修之前，还要额外确认「刚刚没人刚启动任务」。
# 光看「当前空闲」不够：调度器可能正准备在下一秒拉起下一个应用，
# 我们先动手就会把它挤掉。所以要求「最近 QUIET_SECONDS 秒内没有任务状态变化」。
QUIET_SECONDS = 20


def _cli_json(*args: str, timeout: int = 60) -> dict:
    """调 CLI。这里刻意不复用 selfheal.cli，避免把自愈的全局开关带进来。"""
    env = dict(os.environ)
    env.pop("CODEBUDDY_SESSION_ID", None)
    try:
        p = subprocess.run([CLI, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"message": "timeout"}}
    for stream in (p.stdout, p.stderr):
        raw = (stream or "").strip()
        if raw.startswith("Stdout:"):
            raw = raw[len("Stdout:"):].strip()
        if raw.startswith("{"):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                continue
    return {"ok": False, "error": {"message": "not json"}}


def client_state() -> dict:
    """读客户端状态：是否 Studio 打开、当前模式。"""
    d = _cli_json("info", "--json")
    data = d.get("data") or {}
    rep = ((data.get("health") or {}).get("report") or {})
    sc = rep.get("shell_cli") or {}
    client = data.get("client") or {}
    return {
        "running": bool(client.get("running")),
        "mode": sc.get("mode") or "",
        "studio_open": bool(sc.get("hasStudioOpened")),
        "ok": bool(d.get("ok")),
    }


def _today_log() -> Path:
    return LOG_DIR / (datetime.now().strftime("%Y%m%d") + ".log")


def _active_log() -> Path:
    """当前该看的日志文件。

    **不能只按「今天」取**（2026-12-13 00:01 实锤）：影刀是懒创建日志文件的，
    过了零点如果当天还没有任何任务跑过，`20261213.log` 根本不存在。
    这时如果只认今天，就会判定「影刀没运行」而整个停摆 —— 昨晚就是这样：
    00:01 用户通过触发器跑了一个应用、失败了，watch 却因为「今天的日志不存在」
    彻底不动，队列里的东西也一直卡着。

    取法：今天存在就用今天；否则用目录里**修改时间最新**的那份（通常就是昨天那份，
    还在被影刀继续写）。两份都不存在才返回今天路径（调用方按「无日志」处理）。
    """
    today = _today_log()
    if today.exists():
        return today
    try:
        # 只认主日志 `YYYYMMDD.log`。目录里还有 `YYYYMMDD.browserbridge.Chrome_01.log`
        # 这类子日志，按 mtime 排序会把它们排到前面 —— 扫那份永远扫不到任务失败。
        cands = sorted(
            (p for p in LOG_DIR.glob("2*.log") if re.fullmatch(r"\d{8}\.log", p.name)),
            key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:  # noqa: BLE001
        return today
    # 只接受最近 3 天内还在写的（别把几个月前的陈年日志当当前日志扫）
    for p in cands[:3]:
        try:
            if time.time() - p.stat().st_mtime < 3 * 86400:
                return p
        except Exception:  # noqa: BLE001
            continue
    return today


# ---------------------------------------------------------------- 本地日志：只判忙闲，不再找失败
# 2026-12-13 起失败记录只来自「控制台调度」（开放平台 job.list，watch 轮询入队），
# 本机计划触发器已不在自愈范围内，所以这里**不再扫日志找失败**。
# 日志仍然要读，但只做一件事：判断客户端此刻是不是在跑任务 / 刚跑完（见 is_idle_fast）。


def task_running_by_log() -> bool:
    """按客户端日志判断有没有任务正在跑。

    `xbot engine running` 出现后、`xbot engine exited` 出现前 = 任务在跑。
    只看当天日志的尾部若干行，整份文件可能有几万行，全读没必要。

    判不出来（文件不存在/读失败）时返回 False：
    宁可误判为「空闲」也不误判为「忙」——忙的误判会让队列永远卡住，
    而派发前还有 is_idle() 的 xbot-cli 状态复核兜底。
    """
    p = _active_log()
    if not p.exists():
        return False
    try:
        # 尾读：任务日志一行几百字节，读最后 200KB 足够覆盖最近几次启停
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 200_000:
                f.seek(size - 200_000)
            tail = f.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return False
    last_run = tail.rfind("xbot engine running")
    last_exit = tail.rfind("xbot engine exited")
    return last_run > last_exit


def last_activity_ts() -> float:
    """最近一次任务状态变化的时间（用日志 mtime 近似，够用且便宜）。"""
    p = _active_log()
    try:
        return p.stat().st_mtime
    except Exception:  # noqa: BLE001
        return 0.0


def is_idle_fast() -> tuple[bool, str]:
    """便宜的预检：只读文件，不碰 CLI。用来决定「要不要继续往下判断」。

    **为什么要有这一层**（2026-12-12 实测）：
    `xbot-cli info` 单次要 **7.5~8.2 秒**（它要探测多个安装路径、MCP 连接、url 协议）。
    每轮都调等于守护进程一直在等 CLI 返回，CPU 虽然不高但毫无必要地占着资源 ——
    一个用来判断「客户端忙不忙」的检查，本身先忙起来了。
    而这三条判断全是 read-only 的文件操作，合计 **不到 1 毫秒**：

      · 日志文件在不在、多久没动过
      · 日志里最后一个 engine running 之后有没有 exited

    返回 False 时说明「现在肯定不该动手」，直接跳过，连 CLI 都不用起。
    """
    p = _active_log()
    if not p.exists():
        return False, "找不到客户端日志（影刀可能没运行）"
    try:
        mtime = p.stat().st_mtime
    except Exception:  # noqa: BLE001
        return False, "读不到日志文件时间"
    quiet = time.time() - mtime
    if quiet < QUIET_SECONDS:
        return False, f"刚有任务状态变化（{int(quiet)}s 前），再等一会避免抢跑"
    if task_running_by_log():
        return False, "有任务正在运行（日志见 engine running 未 exited）"
    return True, "预检通过"


def is_idle(verbose: bool = False) -> tuple[bool, str]:
    """客户端是否空闲到可以让我们动手修。

    **两层**：先做几乎零成本的 is_idle_fast，只有它通过才去调昂贵的 CLI info。
    顺序不能反 —— 反了就是每轮都白等 8 秒。
    """
    ok, why = is_idle_fast()
    if not ok:
        return False, why
    # 到这里说明「日志看起来空闲」，再用 CLI 确认 Studio 没开着应用。
    # 这个检查绕不过去：info 是唯一能知道 Studio 有没有打开应用的办法，
    # 而 Studio 开着应用时去修，会直接撞「触发时有应用正在编辑」。
    st = client_state()
    if not st["ok"]:
        return False, "读不到 xbot-cli 状态，暂不派发"
    if not st["running"]:
        return False, "影刀客户端没在运行"
    if st["studio_open"]:
        return False, "Studio 正开着应用"
    if st["mode"] and st["mode"] != "console":
        return False, f"客户端处于 {st['mode']} 模式，不是控制台"
    return True, "空闲"


# ---------------------------------------------------------------- 调度失败轮询
def _poll_state_path() -> Path:
    return dlq.STATE / "job_poll.json"


def _load_poll_state() -> dict:
    try:
        return json.loads(_poll_state_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_poll_state(d: dict) -> None:
    try:
        dlq.STATE.mkdir(parents=True, exist_ok=True)
        _poll_state_path().write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def poll_scheduler_failures(interval_seconds: int = DEFAULT_POLL_SECONDS) -> dict:
    """拉一次「控制台调度」的失败任务，把新的丢进即时修复队列。

    ## 为什么用失败任务列表（2026-12-17 起唯一发现方式）

    影刀的任务运行回调需要控制台配置 API Key 回调地址，而且只有直接调 OpenAPI
    原子运行（如 job.start）才可能推终态；控制台「计划触发」「常规任务」「高级任务」
    都不保证推。回调已移除，不再配置任何回调 URL / token。
    这里直接用开放平台的失败任务列表：默认每 60 秒拉一次、按 `MONITOR_ACCOUNTS`
    过滤、靠 `jobUuid` 去重入队；最多晚约 1 分钟，但覆盖稳定、不需要公网入口。

    ## 安全

    开放平台是**租户级**的：不按 `MONITOR_ACCOUNTS` 过滤就会把同事账号的失败
    也拉进来，然后拿本机的 Studio 去改别人的应用。所以没配账号时直接拒绝拉取。
    """
    now = datetime.now()
    st = _load_poll_state()
    last_poll = float(st.get("last_poll") or 0)
    if time.time() - last_poll < interval_seconds:
        return {"ok": True, "due": False, "new": 0}
    # 先把「这次尝试的时间」落盘：接口失败时下一轮按间隔重试，而不是每轮都打。
    st["last_poll"] = time.time()
    _save_poll_state(st)

    import monitor  # 延迟导入：只有轮询时才需要，别拖慢守护进程启动

    accounts = monitor.my_accounts()
    if not accounts:
        return {"ok": False, "due": True, "new": 0,
                "reason": "未配置 MONITOR_ACCOUNTS，拒绝拉全租户任务（会去改别人的应用）"}

    earliest = now - timedelta(hours=POLL_MAX_HOURS)
    last_ok = (st.get("last_ok") or "").strip()
    if last_ok:
        try:
            begin = datetime.fromisoformat(last_ok) - timedelta(minutes=POLL_OVERLAP_MIN)
        except ValueError:
            begin = now - timedelta(minutes=POLL_LOOKBACK_MIN)
    else:
        begin = now - timedelta(minutes=POLL_LOOKBACK_MIN)
    if begin < earliest:
        begin = earliest

    try:
        api = monitor.make_client()
        jobs = api.list_error_jobs(begin, now, ["error"])
    except Exception as e:  # noqa: BLE001  网络/凭据问题不该杀死守护进程
        return {"ok": False, "due": True, "new": 0,
                "reason": f"{type(e).__name__}: {e}"}

    picked = [j for j in jobs
              if (j.get("robotClientName") or "").strip() in accounts]
    # 跳过名单必须在这里先过滤：不入队、不写报错台账 outbox、不产生开单行。
    # 之前是在 watch.tick 取出队列后才标 skipped，那时已经入队并写过台账了。
    ignored = load_skipped_apps()
    collisions = ignored.legacy_name_collisions(
        (j.get("robotName"), j.get("robotUuid")) for j in jobs)
    for name, ids in collisions.items():
        if ("skip-legacy-name", name, ids) not in _WARNED_SKIP_NAMES:
            _WARNED_SKIP_NAMES.add(("skip-legacy-name", name, ids))
            print(f"  ! 跳过名单旧式名称「{name}」对应多个应用 ID：{', '.join(ids)}；"
                  f"同名应用都会被跳过。建议改成「{name} | <robotUuid>」", flush=True)
    ignored_jobs = [j for j in picked if ignored.matches(j.get("robotName"), j.get("robotUuid"))]
    if ignored:
        picked = [j for j in picked if not ignored.matches(j.get("robotName"), j.get("robotUuid"))]
    events = []
    for j in picked:
        events.append({
            "robot_name": str(j.get("robotName") or "").strip(),
            "robot_uuid": str(j.get("robotUuid") or "").strip(),
            "job_uuid": str(j.get("jobUuid") or "").strip(),
            "error": (str(j.get("remark") or "").strip()
                      or "调度失败（任务备注为空）"),
            "status": "error",
            "client": str(j.get("robotClientName") or "").strip(),
            "account": str(j.get("robotClientName") or "").strip(),
            "start": str(j.get("triggerTime") or "").strip(),
            "end": str(j.get("updateTime") or "").strip(),
            "received_at": datetime.now().isoformat(timespec="seconds"),
            "source": "调度",
        })
    r = dlq.enqueue(events)
    st["last_ok"] = now.isoformat(timespec="seconds")
    _save_poll_state(st)
    return {"ok": True, "due": True, "fetched": len(jobs),
            "scoped": len(picked), "ignored": len(ignored_jobs),
            "new": r.get("added", 0), "dup": r.get("dup", 0)}


def _flush_error_sheet() -> dict:
    """把排队中的报错台账行追加到飞书在线表格；失败不影响自愈主流程。"""
    try:
        import error_ledger
        r = error_ledger.flush_outbox()
        if r.get("written"):
            print(f"  · 报错台账已追加 {r['written']} 行", flush=True)
        if not r.get("ok") and r.get("error"):
            print(f"  ! 报错台账写入失败（下次重试）：{str(r.get('error'))[:200]}", flush=True)
        sr = error_ledger.sync_pending_sessions()
        if sr.get("written"):
            print(f"  · 报错台账补写 DSH sessionId {sr['written']} 行", flush=True)
        if not sr.get("ok") and sr.get("error"):
            print(f"  ! DSH sessionId 写表失败（下次重试）：{str(sr.get('error'))[:200]}", flush=True)
        rr = error_ledger.sync_pending_reports()
        if rr.get("written"):
            print(f"  · 报错台账补写修复状态/过程/建议 {rr['written']} 行", flush=True)
        if not rr.get("ok") and rr.get("error"):
            print(f"  ! 修复信息写表失败（下次重试）：{str(rr.get('error'))[:200]}", flush=True)
        return r
    except Exception as e:  # noqa: BLE001
        print(f"  ! 报错台账同步异常：{type(e).__name__}: {e}", flush=True)
        return {"ok": False, "error": str(e)}


def tick(dry: bool = False, verbose: bool = False,
         poll_seconds: int = DEFAULT_POLL_SECONDS) -> dict:
    """跑一轮。

    顺序刻意如此，**便宜的在前面**：
      ① 按间隔拉一次调度失败（默认 60s；没到点就只读一个 json）
      ② 看队列 → 空就直接返回，连 CLI 都不调
      ③ 队列有条目 → 才去判空闲（xbot-cli info 一次要 8 秒）
      ④ 空闲才修一条

    一次只修一条，修完回到主循环重新判空闲 —— 因为修的过程会占 Studio，
    连续修会让「是否空闲」的判断失真。
    """
    if dry:
        # 真只读：不轮询、不写台账、不派发、不改队列状态。
        pending = len(dlq.pending())
        if verbose:
            print(f"  · 演练模式：当前待派发 {pending} 条，未做任何写入/派发", flush=True)
        return {"did": "dry", "pending": pending}
    # 先把上一轮积压的台账行刷到飞书在线表格（没有 outbox 时几乎零成本）。
    _flush_error_sheet()
    polled: dict = {}
    if not dry and poll_seconds > 0:
        try:
            polled = poll_scheduler_failures(poll_seconds)
            if polled.get("ignored"):
                print(f"  × 跳过名单过滤 {polled['ignored']} 条：不入队、不写台账", flush=True)
            if polled.get("new"):
                print(f"  + 调度失败入队 {polled['new']} 条"
                      f"（本次拉取 {polled.get('fetched', 0)} 条，"
                      f"账号内 {polled.get('scoped', 0)} 条）", flush=True)
            elif polled.get("reason") and verbose:
                print(f"  ! 调度失败轮询：{polled['reason'][:120]}", flush=True)
        except Exception as e:  # noqa: BLE001  轮询异常不能杀死守护进程
            print(f"  ! 轮询异常：{type(e).__name__}: {e}", flush=True)
        # 本轮 poll 里新登记的报错马上写表，不用等下一轮 10s。
        _flush_error_sheet()

    # WorkOS 模式：消息发出后云端一直没回调 submit（WorkOS 机器人没被触发/没调用工具），
    # 超过时限就释放 busy，避免一条“卡在云端”的任务永远挡住后面的队列。
    # 无论当前配置是否已切回本地后端都要检查：在途的 WorkOS 任务仍按原后端完成。
    if not dry:
        try:
            import workos_relay
            for _job in workos_relay.reap_stale_submissions():
                print(f"  ! WorkOS 派发/提交超时或中断，已释放占用：{_job[:8]}…", flush=True)
            # 不依赖 WorkOS Agent 持续轮询：本地每轮顺手查一次已提交任务，
            # DSH 一结束就落终态并释放 busy，避免云端超时把队列卡死。
            for _res in workos_relay.reconcile_active():
                if _res.get("ok") and _res.get("phase") in ("done", "failed"):
                    print(f"  · 本地 DSH 中继任务已结束：{str(_res.get('job_uuid'))[:8]}… "
                          f"phase={_res.get('phase')}", flush=True)
            # DSH 完成时已用 WorkOS 机器人私聊发「DSH 回复」卡片；失败（网络/飞书临时错误）在这里补发。
            for _res in workos_relay.retry_dsh_replies():
                if _res.get("ok"):
                    print(f"  · 已补发 DSH 回复卡片：{str(_res.get('job_uuid'))[:8]}… "
                          f"message={_res.get('message_id')}", flush=True)
            # 有在途的 WorkOS→DSH 任务时确保实时进度线程在跑（watch 重启后也能接上）。
            if workos_relay.active_job_uuids():
                import dsh_progress
                dsh_progress.ensure_worker()
        except Exception as e:  # noqa: BLE001
            print(f"  ! WorkOS 提交超时检查异常：{type(e).__name__}: {e}", flush=True)

    # 本地飞书模式：消息已发但 45 秒内没等到新会话、或 Agent 一直没 --done，
    # 不能让一条 dispatched 永久占住 busy。超时后释放；稍后出现的会话会先被认领。
    try:
        import dispatch
        for _stale in dispatch.reap_stale_local_dispatches():
            print(f"  ! 本地飞书派发超时，已释放占用：{str(_stale.get('job_uuid'))[:8]}…"
                  f"（{_stale.get('reason')}）", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 本地飞书派发回收异常：{type(e).__name__}: {e}", flush=True)

    items = dlq.pending()
    if not items:
        return {"did": "idle", "pending": 0, "poll": polled}

    # 先清掉过期的，别让它们一直占着队头
    # 跳过名单在用户运行目录（SKIP_APPS_FILE，一行一个“应用名 | robotUuid”，
    # 或兼容旧写法的应用名；可 # 注释）。
    # 新报错在轮询入口就过滤掉（不入队、不写台账）；这里兜底之前已经排进队列的：
    # 标 skipped 清出队头，但不把“已跳过”再写回台账。
    ignored_apps = load_skipped_apps()

    live = []
    for ev in items:
        if dlq.is_expired(ev):
            dlq.set_status(ev["key"], "expired",
                           note=f"超过 {dlq.EXPIRE_HOURS} 小时未处理，不再自动修")
            print(f"  × 过期跳过：{ev.get('robot_name')}｜{(ev.get('error') or '')[:40]}", flush=True)
            continue
        # 历史遗留：2026-12-13 之前队列里有「本机触发器日志扫描」的条目（source=log_poll）。
        # 那条通道已经下线，不能拿它去改线上应用 —— 一条本机手动运行的报错，
        # 拿去修云桌面正在跑的应用，风险比不修大得多。直接标 skipped 清出队头。
        if (ev.get("source") or "") == "log_poll":
            dlq.set_status(ev["key"], "skipped",
                           note="本机触发器通道已下线（2026-12-13），不再处理")
            print(f"  × 跳过（本机触发器通道已下线）：{(ev.get('error') or '')[:50]}", flush=True)
            continue
        # 应用名为空 = 事件里没给出这是哪个应用。这种**不能修**（不知道修哪个），
        # 但绝不能一直占着队头 —— 否则后面的有效条目永远轮不到
        # （2026-12-13 实测：一条空名记录把 3 条有效项全堵住了）。
        if not (ev.get("robot_name") or "").strip():
            dlq.set_status(ev["key"], "skipped",
                           note="日志里定位不到应用名，无法确定修哪个应用")
            print(f"  × 跳过（应用名未知）：{(ev.get('error') or '')[:50]}", flush=True)
            continue
        if ignored_apps.matches(ev.get("robot_name"), ev.get("robot_uuid")):
            dlq.set_status(ev["key"], "skipped",
                           note="应用在忽略名单中（用户指定跳过，不修）",
                           mark_ledger=False)
            print(f"  × 跳过（skip_apps 名单，不入队、不写台账）：{ev.get('robot_name')}", flush=True)
            continue
        live.append(ev)
    if not live:
        return {"did": "expired_all", "pending": 0}

    # 本进程不改应用：把第一条失败派发成一个独立 DSH 会话，
    # 由会话里的 Agent 调用 yingdao-selfheal 并按 7 步修复、验收、发布。
    import dispatch
    if not (dispatch.auto_dispatch() and dispatch.available()):
        if verbose:
            print(f"  · 队列 {len(live)} 条待修（AUTO_DISPATCH=0 或派发依赖未配齐，等 Agent 处理）", flush=True)
        return {"did": "agent_wait", "pending": len(live)}
    st = dlq.stats()
    # waiting_auth 也算"在修"：一条停手等授权时不能再派新会话去抢 Studio
    busy = st.get("dispatched", 0) + dlq.waiting_auth_fresh()
    if busy:
        if verbose:
            print("  · 已有一条失败在修/在等授权，先不派发", flush=True)
        return {"did": "dispatched_wait", "pending": len(live),
                "dispatched": st.get("dispatched", 0),
                "waiting_auth": st.get("waiting_auth", 0)}
    if dispatch.dispatch_backend() == "workos":
        import workos_relay
        remain = workos_relay.done_grace_remaining()
        if remain > 0:
            if verbose:
                print(f"  · 上一条 WorkOS 修复刚完成，先留 {int(remain)}s 给用户追问；"
                      f"新错误继续排队（{len(live)} 条）", flush=True)
            return {"did": "workos_followup_grace", "pending": len(live),
                    "grace_seconds": round(remain, 1)}
    ok_idle, why = is_idle()
    if not ok_idle:
        if verbose:
            print(f"  · 暂不派发：{why}（队列 {len(live)} 条待修）", flush=True)
        return {"did": "wait", "reason": why, "pending": len(live)}
    r = dispatch.dispatch_one(live[0])
    if r.get("ok"):
        if r.get("backend") == "workos":
            print(f"  → 已派发给 WorkOS Agent：{r.get('title')}｜message={r.get('message_id')}",
                  flush=True)
        else:
            print(f"  → 已派发 DSH 会话：{r.get('title')}｜session={r.get('session_id')}",
                  flush=True)
        return {"did": "dispatched", "title": r.get("title"),
                "session_id": r.get("session_id"), "backend": r.get("backend") or "local_feishu",
                "pending": len(live)}
    print(f"  ! 派发失败：{r.get('error')}", flush=True)
    return {"did": "dispatch_failed", "error": r.get("error"),
            "pending": len(live)}

def main() -> int:
    ap = argparse.ArgumentParser(description="即时修复守护：轮询入队 → 空闲即修")
    # 默认 10 秒：队列空时只读一个 json，一次不到 1 毫秒。
    # 真正请求开放平台由 poll_scheduler_failures 按 --poll 间隔节流（默认 60 秒）。
    ap.add_argument("--interval", type=int, default=10,
                    help="轮询间隔秒（默认 10；队列空时成本 <1ms/次）")
    ap.add_argument("--poll", type=int, default=DEFAULT_POLL_SECONDS,
                    help=f"多久拉一次开放平台的调度失败任务（默认 {DEFAULT_POLL_SECONDS}s；0=不拉新失败，只处理已有队列）")
    ap.add_argument("--no-poll", action="store_true",
                    help="等价于 --poll 0：不拉取新失败（仅处理已有队列，排障/维护用）")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出（调试用）")
    ap.add_argument("--dry", action="store_true",
                    help="只读演练：只打印当前待派发数量，不轮询、不写台账、不派发")
    ap.add_argument("--status", action="store_true", help="打印队列状态后退出")
    ap.add_argument("--pending-json", action="store_true",
                    help="把待修队列输出成 JSON（给 Agent 读）")
    ap.add_argument("--evidence", metavar="JOB_UUID",
                    help="按 jobUuid 拉取云端日志+截图并存档，输出 JSON")
    ap.add_argument("--done", metavar="JOB_UUID",
                    help="把某条待办标记为已处理（Agent 修完/发完通知后调用）")
    ap.add_argument("--waiting-auth", metavar="JOB_UUID",
                    help="标记为「等人工授权」：不出队、不重派，等飞书卡片回执再继续")
    a = ap.parse_args()

    if a.pending_json:
        items = []
        for ev in dlq.pending():
            jid = (ev.get("job_uuid") or "").strip()
            p = dlq.STATE / "evidence" / f"{jid}.json" if jid else None
            items.append({
                "key": ev.get("key"),
                "job_uuid": jid,
                "robot_name": ev.get("robot_name"),
                "robot_uuid": ev.get("robot_uuid"),
                "report_account": ev.get("account") or ev.get("client") or "",
                "error": ev.get("error"),
                "start": ev.get("start") or ev.get("received_at") or "",
                "received_at": ev.get("received_at"),
                "evidence": str(p) if (p and p.exists()) else "",
            })
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0

    if a.evidence:
        import monitor  # 延迟导入
        r = monitor.fetch_evidence(a.evidence)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r.get("ok") else 1

    if a.done:
        ev = dlq.find_any(a.done)
        if ev:
            dlq.set_status(ev["key"], "done",
                           note="Agent 按 SKILL 处理完成")
            print(json.dumps({"ok": True, "key": ev["key"],
                              "job_uuid": ev.get("job_uuid")},
                             ensure_ascii=False))
            return 0
        print(json.dumps({"ok": False, "error": "待办里没有这个 jobUuid/key"},
                         ensure_ascii=False))
        return 1

    if a.waiting_auth:
        ev = dlq.find_any(a.waiting_auth)
        if ev:
            dlq.set_status(ev["key"], "waiting_auth",
                           note="停手等人工授权（飞书卡片：继续修/停止）")
            print(json.dumps({"ok": True, "status": "waiting_auth",
                              "key": ev["key"], "job_uuid": ev.get("job_uuid")},
                             ensure_ascii=False))
            return 0
        print(json.dumps({"ok": False, "error": "待办里没有这个 jobUuid/key"},
                         ensure_ascii=False))
        return 1

    if a.status:
        import dispatch as _dispatch
        print("队列状态：", json.dumps(dlq.stats(), ensure_ascii=False))
        print("调度失败轮询：", json.dumps(_load_poll_state(), ensure_ascii=False))
        print("派发后端：", _dispatch.dispatch_backend())
        if _dispatch.dispatch_backend() == "workos":
            import workos_relay
            for row in workos_relay._load_state().get("jobs", {}).values():
                print(f"  · WorkOS {row.get('phase')} {row.get('job_uuid')[:8]}… "
                      f"{row.get('app_name')}｜{row.get('title')}")
        for ev in dlq.pending():
            print(f"  · {ev.get('robot_name')}｜{(ev.get('error') or '')[:60]}｜{ev.get('received_at')}")
        ok, why = is_idle()
        print("客户端：", "空闲" if ok else f"不可动（{why}）")
        return 0

    poll_desc = "关闭（不拉取新失败）" if (a.no_poll or a.poll <= 0) else f"每 {a.poll}s"
    try:
        import dispatch as _dispatch
        backend_desc = _dispatch.dispatch_backend()
    except Exception:  # noqa: BLE001
        backend_desc = "local_feishu"
    print(f"即时修复守护已启动（间隔 {a.interval}s，调度失败拉取 {poll_desc}，"
          f"派发后端 {backend_desc}，"
          f"{'演练（只读）' if a.dry else 'Agent 自动修复并发布'}）", flush=True)
    poll_seconds = 0 if (a.no_poll or a.poll <= 0) else a.poll
    while True:
        try:
            tick(dry=a.dry, verbose=True, poll_seconds=poll_seconds)
        except KeyboardInterrupt:
            print("\n已停止", flush=True)
            return 0
        except Exception as e:  # noqa: BLE001  守护进程不能因为一次异常就死掉
            print(f"  ! 本轮异常：{type(e).__name__}: {e}", flush=True)
        if a.once:
            return 0
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())

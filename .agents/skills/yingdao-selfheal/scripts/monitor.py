#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日巡检：拉取昨日调度失败 → 写入与 watch.py 共用的 Agent 队列 → 发巡检摘要。

旧版 monitor 内嵌的 selfheal.do_run 自动修复已删除；monitor 不自己修改/发布，也不是只读空转：
发现失败后会调用 dlq.enqueue(...) 转交 Agent 队列，由常驻 watch.py 派发 DSH Agent 按 SKILL.md
打开应用、修复、重跑验收并发布，最终结果以 Agent 的通报为准。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import dlq  # noqa: E402
from selfheal import LOGS, load_env, send_feishu, repair_account  # noqa: E402
from yingdao_api import YingDaoClient, ApiError  # noqa: E402
from selfheal_runtime import ENV_FILE, STATE_DIR, RUNTIME_HOME, load_skipped_apps  # noqa: E402

ENV_PATH = ENV_FILE
SHADOW_USERS = Path(os.environ.get("LOCALAPPDATA", "")) / "ShadowBot" / "users"
ACCOUNT_XML = SHADOW_USERS / "Account.xml"
REMARK_RE = re.compile(r"在【(?P<flow>[^】]+)】中第(?P<line>\d+)行：出错：(?P<err>.+)")
PREFIX_RE = re.compile(r"^【[^】]*】")
EVIDENCE = STATE_DIR / "evidence"

def _uuid_of(app_id: str, create_time: str) -> str:
    return f"{app_id}|{create_time}"

def my_accounts() -> set[str]:
    """当前要监控的【报错账号】：云桌面跑调度那个（如 <云桌面报错账号>）。

    配置统一收在 .env（原 monitor.env 已并入）。老部署若还留着 monitor.env，
    在 .env 里没写这一项时会回退读它，不至于突然统计范围变大。

    **不能只按本机 Account.xml 的 Autologin 猜**（2026-12-13 改）：
    这台机器上 <云桌面报错账号> 和 <本机修复账号> 两条都是 Autologin=true，
    猜出来的集合会把「修复账号」也算进监控范围 —— 而修复账号不跑调度，
    日报里就永远多一条对不上的账号。兜底时显式把它去掉。
    """
    raw = os.environ.get("MONITOR_ACCOUNTS", "").strip()
    if not raw:
        for cfg in (ENV_PATH, RUNTIME_HOME / "monitor.env"):
            if cfg.exists():
                raw = load_env(cfg).get("MONITOR_ACCOUNTS", "").strip()
                if raw:
                    break
    if raw:
        return {x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()}
    # 兜底：Autologin 账号 - 修复账号。只为「配置漏了别把整个租户都监控上」。
    skip = repair_account()
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(str(ACCOUNT_XML)).getroot()
        mine = {(i.findtext("UserName") or i.findtext("Name") or "").strip()
                for i in root.findall("AccountInfo")
                if (i.findtext("Autologin") or "").strip().lower() == "true"}
        return {x for x in mine if x and x != skip}
    except Exception:
        return set()

def make_client() -> YingDaoClient:
    env = load_env(ENV_PATH)
    ak = env.get("YINGDAO_ACCESS_KEY_ID", "")
    sk = env.get("YINGDAO_ACCESS_KEY_SECRET", "")
    if not ak or not sk:
        raise ApiError(f"未配置开放平台凭据（{ENV_PATH}）")
    return YingDaoClient(ak, sk, env.get("YINGDAO_BASE_URL", "https://api.yingdao.com"))

def parse_remark(remark: str) -> tuple[str, int | None, str]:
    """从异常备注里取出 (流程, 行号, 原始报错)；取不到就整条当报错。"""
    text = PREFIX_RE.sub("", (remark or "").strip())
    m = REMARK_RE.search(text)
    if m:
        return m.group("flow").strip(), int(m.group("line")), m.group("err").strip()
    # 「任务失败，」这类前缀去掉，保留原话
    text = re.sub(r"^任务失败[，,]\s*", "", text)
    return "", None, text or (remark or "")

def collect(day: datetime, accounts: set[str] | None = None) -> tuple[list[dict], int]:
    """返回 (属于我的报错任务, 全部报错任务数)。只保留本人账号跑的。"""
    api = make_client()
    begin = day.replace(hour=0, minute=0, second=0, microsecond=0)
    jobs = api.list_error_jobs(begin, begin + timedelta(days=1), ["error"])
    total = len(jobs)
    if accounts:
        jobs = [j for j in jobs if (j.get("robotClientName") or "").strip() in accounts]
    return jobs, total

def group_jobs(jobs: list[dict]) -> list[dict]:
    """按 (应用, 流程, 行号, 报错) 聚合并计数。"""
    buckets: dict[tuple, dict] = defaultdict(lambda: {"count": 0, "times": []})
    for j in jobs:
        flow, line, err = parse_remark(j.get("remark") or "")
        key = (j.get("robotUuid") or "", j.get("robotName") or "", flow, line, err)
        b = buckets[key]
        b.update({"robot_uuid": j.get("robotUuid"), "robot_name": j.get("robotName"),
                  "task_name": j.get("taskName"), "flow": flow, "line": line, "error": err,
                  "client": j.get("robotClientName")})
        b["count"] += 1
        ts = str(j.get("triggerTime") or "").strip()
        b["times"].append(ts)
        # 【证据要跟着最新的那一次失败走】云端日志和异常截图都按 jobUuid 取。
        # 聚合时把这个字段丢掉，后面就只能干瞪眼 —— 这正是以前「取不到云端日志」的原因。
        if not b.get("job_uuid") or ts >= str(b.get("_last_ts") or ""):
            b["job_uuid"] = str(j.get("jobUuid") or "").strip()
            b["screenshot_url"] = str(j.get("screenshotUrl") or "").strip()
            b["_last_ts"] = ts
    out = sorted(buckets.values(), key=lambda x: -x["count"])
    for b in out:
        ts = sorted(t for t in b["times"] if t)
        b["time_range"] = f"{ts[0]}–{ts[-1]}" if ts else ""
        # bridge 的 mark_handled 用这个 key 对账，格式保持「app_id|首次报错时间」
        b["uuid"] = _uuid_of(str(b.get("robot_uuid") or ""), ts[0] if ts else "")
        b.pop("_last_ts", None)
    return out

def fetch_evidence(job_uuid: str, screenshot_url: str = "") -> dict:
    """把云端这次失败的日志和异常截图取到本机，落在 `state/evidence/`。

    **为什么需要它**（2026-12-13）：失败发生在云桌面，本机根本没有它的
    `%LOCALAPPDATA%\\ShadowBot\\log`。以前自愈读的是本机日志 —— 对云桌面的报错
    要么读到别人的日志，要么什么都读不到。云端能给的证据只有两样：

      · `job.status`  → 完整 remark（含「在【流程】中第N行：出错：…」）；不含截图
      · `job.logs`    → 引擎日志（log.search），机器人离线时直接查不到
      · `screenshotUrl` → 异常截图；任务运行回调已移除，job 列表/详情通常不给，
        只有历史队列项可能还带

    2026-12-13 实测：`job.status` 的返回里没有 screenshotUrl；`log.search` 在
    「机器人未连接」时返回业务失败。所以这两个都按「可能取不到」处理。

    取不到就**明确写出来**，不要拿本机日志或上一次的日志顶替：
    证据不足时宁可让结论写「需人工」，也不能让人以为「日志看过了没问题」。
    """
    out: dict = {"ok": False, "job_uuid": job_uuid, "reason": "", "saved": "",
                 "remark": "", "logs": [], "screenshot": ""}
    if not job_uuid:
        out["reason"] = "没有 jobUuid，取不到云端日志（job.list 里缺这个字段）"
        return out
    try:
        api = make_client()
    except Exception as e:  # noqa: BLE001
        out["reason"] = f"开放平台凭据不可用：{type(e).__name__}: {e}"
        return out

    try:
        st = api.job_status(job_uuid)
        out["remark"] = str(st.get("remark") or "").strip()
        screenshot_url = screenshot_url or str(st.get("screenshotUrl") or "").strip()
    except Exception as e:  # noqa: BLE001
        out["reason"] = f"job.status 失败：{type(e).__name__}: {e}"

    try:
        lg = api.job_logs(job_uuid, page=1, size=100)
        out["logs"] = lg.get("logs") or []
        if not lg.get("available"):
            out["reason"] = (out["reason"] + "；" if out["reason"] else "") + \
                f"日志不可用：{lg.get('reason') or '未知原因'}"
    except Exception as e:  # noqa: BLE001
        out["reason"] = (out["reason"] + "；" if out["reason"] else "") + \
            f"job.logs 失败：{type(e).__name__}: {e}"

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.-]+", "_", job_uuid)[:80]
    if screenshot_url:
        try:
            import urllib.request
            dst = EVIDENCE / f"{safe}.png"
            with urllib.request.urlopen(screenshot_url, timeout=30) as r:
                dst.write_bytes(r.read())
            out["screenshot"] = str(dst)
        except Exception as e:  # noqa: BLE001
            out["reason"] = (out["reason"] + "；" if out["reason"] else "") + \
                f"截图下载失败：{type(e).__name__}: {e}"

    # ok / saved 必须在**落盘之前**算好：先写文件再补这两个字段，磁盘上那份就会是
    # ok=false、没有 saved 的半成品 —— 2026-12-13 实测踩到，人去看证据文件会以为什么都没取到。
    out["ok"] = bool(out["remark"] or out["logs"] or out["screenshot"])
    path = EVIDENCE / f"{safe}.json"
    out["saved"] = str(path)
    try:
        path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        out["reason"] = (out["reason"] + "；" if out["reason"] else "") + f"证据落盘失败：{e}"
    return out

# ---------------------------------------------------------------- 每日巡检 → Agent 队列
def events_from_jobs(jobs: list[dict]) -> list[dict]:
    """把开放平台的原始失败任务转成 watch/dlq 共用的队列事件（与 watch.poll 同字段）。"""
    now = datetime.now().isoformat(timespec="seconds")
    events: list[dict] = []
    for j in jobs:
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
            "received_at": now,
            "source": "调度",
        })
    return events


def build_report(day_str: str, items: list[dict], accounts: set[str], repair_acc: str,
                 queued: dict, ignored: int = 0) -> str:
    """每日巡检摘要：只说明发现了什么、交给谁；修复结果由 Agent 的通报负责。"""
    who = "、".join(sorted(accounts)) if accounts else "未过滤账号"
    head = (f"**报错日期**：{day_str}\n"
            f"**报错账号**：{who}\n"
            f"**本机账号**：{repair_acc or '未识别'}")
    if not items:
        return (f"<font color='green'>✅ 无失败任务</font>\n\n{head}\n\n"
                f"这天该账号没有待处理的调度任务报错。")
    added, dup = int(queued.get("added") or 0), int(queued.get("dup") or 0)
    lines = [
        f"**巡检结论**：发现 {len(items)} 类调度失败，已转交 DSH Agent 队列"
        f"（新增 {added} 条，已登记 {dup} 条）。",
        head,
        "**修复方式**：watch 会依次派发 DSH Agent 打开应用、修复、重跑验收并发布；"
        "每条最终结果以 Agent 的单独通报为准。",
    ]
    if ignored:
        lines.append(f"**跳过名单**：{ignored} 条命中 skip_apps，未入队。")
    lines.append("---")
    for it in items:
        flow = it.get("flow") or "未知流程"
        line = it.get("line")
        where = f"第{line}行" if line else ""
        err = (it.get("error") or "").replace("\n", " ")[:160]
        cnt = int(it.get("count") or 0)
        lines.append(f"**{it.get('robot_name') or ''}**｜{flow}{where}｜{cnt} 次｜{err}")
    return "\n".join(lines)


def run(day: datetime, notify: bool) -> int:
    LOGS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    day_str = day.strftime("%Y-%m-%d")

    print(f"[{datetime.now().strftime('%H:%M:%S')}] 拉取 {day_str} 的调度任务报错（每日巡检 → Agent 队列）…", flush=True)
    accounts = my_accounts()
    if not accounts:
        print("× 未识别到报错账号（MONITOR_ACCOUNTS 未配置或 Account.xml 不可读），拒绝拉取全租户任务。", flush=True)
        return 2
    print(f"  账号过滤：只统计 {', '.join(sorted(accounts))}", flush=True)
    try:
        jobs, total = collect(day, accounts)
    except ApiError as e:
        print(f"× 拉取失败：{e}")
        if notify:
            send_feishu(f"调度任务报错监控\n拉取 {day_str} 数据失败：{e}\n请检查开放平台凭据与网络。")
        return 2

    ignored_apps = load_skipped_apps()
    for name, ids in ignored_apps.legacy_name_collisions(
            (j.get("robotName"), j.get("robotUuid")) for j in jobs).items():
        print(f"  ! 跳过名单旧式名称「{name}」对应多个应用 ID：{', '.join(ids)}；"
              f"同名应用都会被跳过。建议改成「{name} | <robotUuid>」", flush=True)
    ignored_jobs = [j for j in jobs if ignored_apps.matches(j.get("robotName"), j.get("robotUuid"))]
    if ignored_jobs:
        jobs = [j for j in jobs if not ignored_apps.matches(j.get("robotName"), j.get("robotUuid"))]
    items = group_jobs(jobs)
    for it in items:
        it["source"] = "调度"
    print(f"  调度报错 {total} 次，其中账号内 {len(jobs) + len(ignored_jobs)} 次；"
          f"跳过名单 {len(ignored_jobs)} 次；进入 Agent 队列 {len(jobs)} 次，聚合为 {len(items)} 类", flush=True)

    queued = dlq.enqueue(events_from_jobs(jobs)) if jobs else {"added": 0, "dup": 0}
    print(f"  Agent 队列：新增 {queued.get('added', 0)} 条，已登记 {queued.get('dup', 0)} 条", flush=True)

    text = build_report(day_str, items, accounts, repair_account(), queued, len(ignored_jobs))
    if notify:
        ok, detail = send_feishu(text)
        print(f"  飞书{'已发送' if ok else '发送失败：' + detail[:80]}", flush=True)
    else:
        print(text)

    log = {"day": day_str, "raw_count": total, "mine_count": len(jobs) + len(ignored_jobs),
           "accounts": sorted(accounts), "items": items, "queued": queued,
           "ignored": len(ignored_jobs),
           "fetched_at": datetime.now().isoformat(timespec="seconds")}
    (LOGS / f"monitor_{stamp}.json").write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  记录：monitor_{stamp}.json")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="每日巡检：把昨日调度失败转入 Agent 队列（修复发布由 Agent 完成）")
    ap.add_argument("--date", help="指定日期 YYYY-MM-DD，默认昨天")
    ap.add_argument("--no-notify", action="store_true", help="不发飞书摘要，只在终端打印")
    a = ap.parse_args()
    if a.date:
        day = datetime.strptime(a.date, "%Y-%m-%d")
    else:
        day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    return run(day, notify=not a.no_notify)


if __name__ == "__main__":
    sys.exit(main())

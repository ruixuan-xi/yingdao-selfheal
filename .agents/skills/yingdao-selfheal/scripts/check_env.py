#!/usr/bin/env python
"""环境自检：装完以后先跑这个，哪一项不对会直接告诉你。

为什么要有它：这套东西依赖外部环境（影刀客户端、xbot-cli、开放平台凭据），
装错一步的后果是「程序不报错，但永远显示今天没有失败」——
这比装不上更危险，因为你以为它在工作。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from selfheal_runtime import RUNTIME_HOME, ENV_FILE, STATE_DIR  # noqa: E402

OK, BAD, WARN = "✅", "❌", "⚠️ "
results: list[tuple[str, str, str]] = []   # (级别, 项目, 说明+怎么修)


def add(level: str, item: str, note: str) -> None:
    results.append((level, item, note))


def check_python() -> None:
    v = sys.version_info
    if v >= (3, 11):
        add(OK, "Python 版本", f"{v.major}.{v.minor}.{v.micro}")
    else:
        add(BAD, "Python 版本", f"{v.major}.{v.minor} 太低，需要 3.11+（requirements.txt / 运行时一致）")


def check_xbot() -> None:
    """xbot-cli 是操作影刀的唯一通道，找不到就啥也干不了。"""
    env_cli = (os.environ.get("XBOT_CLI") or "").strip().strip('"')
    if env_cli:
        exe = Path(env_cli)
        if not exe.exists():
            add(BAD, "xbot-cli", f"XBOT_CLI 指向的文件不存在：{exe}")
            return
    else:
        cands = [
            Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" /
            "@guanzhu.me" / "xbot-cli" / "native" / "win32-x64" / "xbot-cli.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "xbot-cli" / "xbot-cli.exe",
        ]
        exe = next((c for c in cands if c.exists()), None)
        if not exe:
            # 退一步：看 PATH 里有没有
            import shutil
            w = shutil.which("xbot-cli")
            if w:
                exe = Path(w)
    if not exe:
        add(BAD, "xbot-cli", "找不到。装一下：npm i -g @guanzhu.me/xbot-cli\n"
                              "       国内网络加 --registry=https://registry.npmmirror.com")
        return
    try:
        r = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                           timeout=30, errors="replace")
        out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        add(OK, "xbot-cli", f"{exe}\n       版本：{out[0][:60] if out else '(无输出)'}")
    except Exception as e:  # noqa: BLE001
        add(WARN, "xbot-cli", f"找到了但跑不起来：{type(e).__name__}: {e}")


def check_shadowbot() -> None:
    """本机影刀客户端 = **修复账号**那一侧。它只负责改应用，不跑调度。

    注意这里查的目录不是「报错来源」：报错来自云桌面账号，走开放平台接口；
    本机这个账号只用来打开应用、改元素库、发布。
    """
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    sb = local / "ShadowBot"
    if not sb.exists():
        add(BAD, "本机修复客户端", f"没找到 {sb}\n       先装影刀并登录修复账号")
        return
    users = sb / "users"
    if not users.exists():
        add(WARN, "本机修复账号目录", f"{users} 不存在，可能还没登录过影刀")
        return
    # 找带 apps 的子目录（那才是真正有应用的账号）
    hits = [d for d in users.iterdir() if d.is_dir() and (d / "apps").exists()]
    if not hits:
        add(WARN, "本机修复账号目录", f"{users} 下没有含 apps 的账号目录，先打开影刀客户端跑一次流程")
    else:
        names = ", ".join(d.name for d in hits[:3])
        add(OK, "本机修复账号目录", f"{len(hits)} 个账号目录：{names}")

    log = sb / "log"
    add(OK if log.exists() else WARN, "客户端日志", str(log) if log.exists()
        else f"{log} 不存在（本地重跑时拿不到 traceback；云端日志走开放平台）")


def check_env_file() -> dict:
    """.env 是配置来源；影刀开放平台的两个凭据是公共必填，其余按所选派发方式检查。"""
    envf = ENV_FILE
    if not envf.exists():
        add(BAD, "配置文件 .env", f"没有 {envf}\n       复制 templates/.env.example 改名成 .env，把四项填上")
        return {}
    vals: dict[str, str] = {}
    for line in envf.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")

    need = {
        "YINGDAO_ACCESS_KEY_ID": "RPA 控制台 → 高级设置 → API Key 管理 的 API Key ID",
        "YINGDAO_ACCESS_KEY_SECRET": "RPA 控制台 → 高级设置 → API Key 管理 的 API Key Secret",
    }
    missing = [k for k in need if not vals.get(k)]
    if missing:
        lines = "\n       ".join(f"{k}  ← {need[k]}" for k in missing)
        add(BAD, "配置项", f"缺 {len(missing)} 项：\n       {lines}")
    else:
        add(OK, "配置项", "影刀开放平台凭据已填")

    # 【两个账号必须分开配】只配一个，日报就会把报错账号写成修复账号，
    # 或者把修复账号也纳入监控范围（本机两个账号都可能是 Autologin）。
    if vals.get("MONITOR_ACCOUNTS"):
        add(OK, "报错账号（监控）", vals["MONITOR_ACCOUNTS"])
    else:
        add(BAD, "报错账号（监控）", "没配 MONITOR_ACCOUNTS：会退化成『本机 Autologin 账号 - 修复账号』，"
                                    "云桌面账号可能压根不在里面。请显式填云桌面账号（如 <云桌面报错账号>）")
    if vals.get("REPAIR_ACCOUNT"):
        add(OK, "修复账号（本机）", vals["REPAIR_ACCOUNT"])
    else:
        add(WARN, "修复账号（本机）", "没配 REPAIR_ACCOUNT：按本机自动登录账号算。"
                                     "本机有两个账号时容易认错，建议显式写 <本机修复账号>")
    return vals


def check_feishu(vals: dict) -> None:
    """真的发一条测试消息 —— 只看配置填了没，不知道对不对。

    注意这是**群自定义机器人，只能发不能收**。自愈不需要反向交互：
    修不了就发一条让人工接手，所以这里只验证「发得出去」。
    """
    url = vals.get("FEISHU_WEBHOOK_URL", "")
    if not url:
        backend = (os.environ.get("DISPATCH_BACKEND") or vals.get("DISPATCH_BACKEND") or "local_feishu").strip().lower()
        if backend in ("workos", "workos_im"):
            add(OK, "飞书通知", "WorkOS 模式由 WorkOS Agent 在飞书回复，不需要群 Webhook")
        else:
            add(WARN, "飞书通知", "方式 A 未配可选群 Webhook，跳过群通报（飞书插件对话仍可用）")
        return
    try:
        import selfheal
        ok, msg = selfheal.send_feishu("影刀自愈｜环境自检：这条是测试消息，收到说明配置正确。")
        if ok:
            add(OK, "飞书通知", "测试消息已发出，去群里看一眼")
        else:
            add(BAD, "飞书通知", f"发送失败：{msg[:160]}\n"
                                  "       常见原因：签名密钥不对、机器人被移出群、webhook 过期")
    except Exception as e:  # noqa: BLE001
        add(BAD, "飞书通知", f"{type(e).__name__}: {e}")


def check_workspace(vals: dict) -> None:
    """硬性要求：所有 DSH 会话都在 RPA_WORKSPACE_PATH 对应的工作区里。

    只做只读校验。缺配/不一致时提示运行 workspace_setup.py；不要静默使用
    飞书插件默认目录或别的工作区。
    """
    import workspace_config as wc

    raw = (vals.get(wc.PATH_KEY) or "").strip()
    try:
        expected = wc.validate_workspace_path(raw)
    except wc.WorkspaceConfigError as exc:
        add(BAD, "RPA 工作区路径", f"{exc}\n       初始化：python scripts/workspace_setup.py --path \"D:\\你的\\RPA目录\"")
        return
    add(OK, "RPA 工作区路径", str(expected))

    try:
        st = wc.feishu_cwd_status(expected)
        if st["matches"]:
            add(OK, "飞书插件会话目录", f"sessionCwd = {st['current']}")
        else:
            add(BAD, "飞书插件会话目录",
                f"当前是 {st['current']}，应为 {expected}。\n"
                "       修正：python scripts/workspace_setup.py（先填好 .env 的 RPA_WORKSPACE_PATH）")
    except wc.WorkspaceConfigError as exc:
        add(BAD, "飞书插件会话目录", str(exc))

    wid = (vals.get(wc.WORKSPACE_ID_KEY) or "").strip()
    if not wid:
        add(BAD, "DSH 工作区绑定",
            "缺 DSH_WORKSPACE_ID（不要手填，运行 python scripts/workspace_setup.py 自动生成）")
        return
    try:
        from dsh_client import DshClient
        ws = wc.verify_dsh_workspace(DshClient(), wid, expected)
        add(OK, "DSH 工作区绑定", f"{ws.get('name') or expected.name} ({wid}) -> {expected}")
    except wc.WorkspaceConfigError as exc:
        add(BAD, "DSH 工作区绑定", f"{exc}\n       修正：python scripts/workspace_setup.py")
    except Exception as exc:  # noqa: BLE001
        add(BAD, "DSH 工作区绑定", f"无法校验 DSH 工作区路径：{type(exc).__name__}: {exc}")


def check_ledger() -> None:
    """检查报错台账配置：.env 公共区 FEISHU_LEDGER_*，或旧 state/error_sheet.json。"""
    try:
        import error_ledger
        cfg = error_ledger.load_sheet_config()
    except Exception as e:  # noqa: BLE001
        add(BAD, "报错台账", f"读取配置失败：{type(e).__name__}: {e}")
        return
    token = str(cfg.get("spreadsheet_token") or "").strip()
    if not token:
        add(BAD, "报错台账",
            "未配置：在 .env【公共】填 FEISHU_LEDGER_URL，或填 "
            "FEISHU_LEDGER_SPREADSHEET_TOKEN + FEISHU_LEDGER_SHEET_ID"
            "（表格 URL 的 /sheets/<token>?sheet=<sheet_id>）")
        return
    sheet_id = str(cfg.get("sheet_id") or "").strip()
    profile = str(cfg.get("lark_profile") or "rpa-selfheal").strip()
    identity = str(cfg.get("lark_identity") or "user").strip()
    target = sheet_id or str(cfg.get("sheet_name") or error_ledger.SHEET_NAME).strip()
    add(OK, "报错台账", f"表格 {token[:6]}…，子表 {target}，授权 {profile}/{identity}")


def check_api(vals: dict) -> None:
    """能拉到数据才算真的通 —— 凭据错了会在这一步暴露。

    顺便验一件最容易错的事：**账号过滤到底能不能匹配上**。
    `MONITOR_ACCOUNTS` 是拿 job 的 robotClientName 去比的；如果这个字段其实是
    「客户端名」而不是账号邮箱，过滤就会永远 0 条，而日报看起来像是「今天没失败」。
    所以这里把「租户内有报错」和「过滤后有几条」一起打出来。
    """
    ak = vals.get("YINGDAO_ACCESS_KEY_ID", "")
    sk = vals.get("YINGDAO_ACCESS_KEY_SECRET", "")
    if not ak or not sk:
        add(BAD, "开放平台凭据", "没配 AK/SK：调度报错一条都拉不到，整套等于没装")
        return
    try:
        from datetime import datetime, timedelta
        from yingdao_api import YingDaoClient
        c = YingDaoClient(ak, sk)
        begin = (datetime.now() - timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        jobs = c.list_error_jobs(begin, begin + timedelta(days=1), ["error"])
        acc = (vals.get("MONITOR_ACCOUNTS") or "").strip()
        hit = [j for j in jobs
               if (j.get("robotClientName") or "").strip() in {a.strip() for a in acc.split(",") if a.strip()}]
        msg = f"凭据可用；昨天租户内报错 {len(jobs)} 条"
        if acc:
            msg += f"，账号「{acc}」匹配到 {len(hit)} 条"
        add(OK, "开放平台凭据", msg)
        if acc and jobs and not hit:
            add(WARN, "账号过滤没匹配上",
                f"租户内确实有报错任务（客户端：{', '.join(sorted({(j.get('robotClientName') or '?') for j in jobs})[:5])}），"
                f"但没有一条等于配置的账号「{acc}」。"
                "robotClientName 实测就是账号邮箱，所以多半是账号填错了；"
                "否则日报会天天显示『今天没有失败』")
    except Exception as e:  # noqa: BLE001
        add(BAD, "开放平台凭据", f"调用失败：{type(e).__name__}: {str(e)[:140]}")


def check_screen_unlock(vals: dict) -> None:
    """锁屏自动解锁是可选项；缺 ID 时只在锁屏场景无法自动解锁。"""
    script = BASE / "Ensure-ScreenReady.ps1"
    add(OK if script.is_file() else BAD, "锁屏解锁脚本",
        str(script) if script.is_file() else f"缺少 {script}")
    app_id = (vals.get("SCREEN_UNLOCK_YINGDAO_APP_UUID") or "").strip()
    if app_id:
        add(OK, "锁屏自动解锁", f"已配置屏幕解锁应用 UUID：{app_id[:8]}…")
    else:
        add(WARN, "锁屏自动解锁", "未配置 SCREEN_UNLOCK_YINGDAO_APP_UUID；锁屏时无法自动解锁（未锁屏不受影响）")


def check_task() -> None:
    """旧的每天巡检任务。**现在默认应该是停用的**（2026-12-13 改）。

    失败发现已经交给常驻的 watch.py（每 60 秒轮询），每天 8 点那条只用于补漏。
    它要是还启用着，等于「当天出错要等到第二天早上才处理」。
    """
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", "RPA调度报错监控", "/V", "/FO", "LIST"],
                           capture_output=True, text=True, timeout=20, errors="replace")
        blob = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0:
            add(OK, "定时巡检", "未注册（按设计：失败由 watch.py 轮询发现）")
            return
        if "Disabled" in blob or "已禁用" in blob:
            add(OK, "定时巡检", "已停用（按设计：失败由 watch.py 轮询发现）")
        else:
            add(WARN, "定时巡检", "还启用着：问题会攒到早上 8 点才处理。"
                                  "停用：schtasks /Change /TN \"RPA调度报错监控\" /DISABLE")
    except Exception:  # noqa: BLE001
        add(WARN, "定时巡检", "查不了（schtasks 不可用？）")


def check_watch() -> None:
    """常驻的 watch.py 有没有在跑。看它最近一次成功轮询的时间。"""
    p = STATE_DIR / "job_poll.json"
    if not p.exists():
        add(WARN, "即时修复守护", "还没轮询过（state/job_poll.json 不存在）。"
                                  "启动：python watch.py（或双击 启动守护.bat）")
        return
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        add(WARN, "即时修复守护", f"状态文件读不了：{e}")
        return
    last_ok = str(st.get("last_ok") or "")
    if not last_ok:
        add(WARN, "即时修复守护", "有轮询记录但从未成功（检查开放平台凭据 / MONITOR_ACCOUNTS）")
        return
    try:
        from datetime import datetime as _dt
        mins = (_dt.now() - _dt.fromisoformat(last_ok)).total_seconds() / 60
    except ValueError:
        add(OK, "即时修复守护", f"最近一次成功轮询：{last_ok}")
        return
    if mins <= 10:
        add(OK, "即时修复守护", f"最近一次成功轮询 {int(mins)} 分钟前"
                                "（守护停掉后这个时间会变旧）")
    else:
        add(WARN, "即时修复守护", f"最近一次成功轮询是 {int(mins)} 分钟前，可能没在跑")


def check_dispatch(vals: dict) -> None:
    """每条失败是否自动派发给 DSH。"""
    def val(key: str) -> str:
        return (os.environ.get(key) or vals.get(key) or "").strip()

    auto = (val("AUTO_DISPATCH") or "1").strip().lower()
    backend = (os.environ.get("DISPATCH_BACKEND") or vals.get("DISPATCH_BACKEND") or "local_feishu").strip().lower()
    backend = "workos" if backend in ("workos", "workos_im") else "local_feishu"
    if auto in ("0", "false", "no", "off"):
        add(OK, "自动派发", "关闭：只入队，等人工 Agent 取")
        return
    if not val("DSH_API_KEY"):
        add(BAD, "自动派发", "缺 DSH_API_KEY，失败只会入队")
    elif not val("DSH_WORKSPACE_ID"):
        add(BAD, "自动派发", "缺 DSH_WORKSPACE_ID，失败只会入队")
    elif backend == "workos":
        required = [
            "WORKOS_CHAT_ID", "WORKOS_BRIDGE_TOKEN", "BRIDGE_PUBLIC_URL", "BRIDGE_TOKEN",
            "WORKOS_BOT_FEISHU_APP_ID", "WORKOS_BOT_FEISHU_APP_SECRET",
        ]
        tunnel_enabled = (val("TUNNEL_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off")
        if tunnel_enabled:
            required.append("TUNNEL_SSH_HOST")
        missing = [key for key in required if not val(key)]
        if missing:
            extras = []
            if "BRIDGE_TOKEN" in missing:
                extras.append("BRIDGE_TOKEN 缺失时 keepalive 会拒绝启动 WorkOS bridge")
            if "WORKOS_BOT_FEISHU_APP_ID" in missing or "WORKOS_BOT_FEISHU_APP_SECRET" in missing:
                extras.append("缺少 WORKOS_BOT_FEISHU_* 时最终「DSH 回复」卡片发不出去")
            if "TUNNEL_SSH_HOST" in missing:
                extras.append("TUNNEL_ENABLED!=0 时必须配 TUNNEL_SSH_HOST")
            add(BAD, "自动派发（WorkOS）", "缺 " + "、".join(missing)
                + ("；" + "；".join(extras) if extras else ""))
        else:
            add(OK, "自动派发（WorkOS）",
                "开启：watch 以用户身份私聊 WorkOS 机器人；本地 bridge 接单后由 DSH 修复，标题取创建时刻+应用名")
    else:
        add(OK, "自动派发",
            "开启（本地飞书插件）：每条失败一个会话，标题「YYYY-MM-DD HH:MM:SS | [应用名]自愈」")


def main() -> int:
    print("影刀自愈 · 环境自检")
    print("=" * 58)
    check_python()
    check_xbot()
    check_shadowbot()
    vals = check_env_file()
    check_workspace(vals)
    check_feishu(vals)
    check_api(vals)
    check_task()
    check_watch()
    check_screen_unlock(vals)
    check_dispatch(vals)
    check_ledger()

    bad = 0
    for level, item, note in results:
        if level == BAD:
            bad += 1
        print(f"{level} {item}")
        for ln in note.splitlines():
            print(f"   {ln}")
    print("=" * 58)
    if bad:
        print(f"有 {bad} 项必须修，修完再跑一次这个脚本。")
        return 1
    print("全部通过。下一步：python watch.py --status（确认守护在跑、轮询是新的）")
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    raise SystemExit(main())

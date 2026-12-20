#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享的通报、分类与配置辅助（不再包含自动修复引擎）。

旧版 selfheal.py 的 do_run / run_flow / 元素库写回 / 发布 / snapshot / 结构编辑
入口已经移除。默认修复链路只有 watch.py → DSH Agent → 按 SKILL.md 用 xbot-cli 修复；
这里只保留通知、判因、账号和配置读取等共用函数。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

CLI = (os.environ.get("XBOT_CLI", "").strip()
       or shutil.which("xbot-cli")
       or "")
BASE = Path(__file__).resolve().parent
from selfheal_runtime import RUNTIME_HOME, ENV_FILE, LOGS_DIR  # noqa: E402
LOGS = LOGS_DIR
FEISHU_ENV = ENV_FILE
ACCOUNT_XML = Path(os.environ.get("LOCALAPPDATA", "")) / "ShadowBot" / "users" / "Account.xml"
SILENT_NOTIFY = False      # 兼容旧调用；当前链路只发 Agent 最终报告
NOTIFY_DEFERRED = False

# ---------------------------------------------------------------- CLI / 账号 / 流程显示名
def cli(*args: str, timeout: int = 600, extra_env: dict | None = None) -> tuple[int, dict]:
    env = dict(os.environ)
    env.pop("CODEBUDDY_SESSION_ID", None)
    env["XBOT_WEB_SESSION"] = WEB_SESSION
    if extra_env:
        env.update(extra_env)
    try:
        p = subprocess.run([CLI, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 124, {"ok": False, "error": {"message": "CLI 调用超时"}}
    # 坑：流程失败（退出码非 0）时 CLI 把 JSON 写在 stderr，成功才在 stdout
    for stream in (p.stdout, p.stderr):
        raw = (stream or "").strip()
        if raw.startswith("Stdout:"):
            raw = raw[len("Stdout:"):].strip()
        if not raw.startswith("{"):
            continue
        try:
            return p.returncode, json.loads(raw)
        except json.JSONDecodeError:
            continue
    return p.returncode, {"ok": False, "error": {"message": "输出不是 JSON",
                                                "raw": (p.stdout or "")[:300],
                                                "stderr": (p.stderr or "")[:300]}}

def cli_json(*args: str, timeout: int = 600) -> dict:
    return cli(*args, timeout=timeout)[1]

def shadowbot_account() -> str:
    """当前影刀登录账号（只取账号名，绝不读密码字段）。"""
    try:
        root = ET.parse(str(ACCOUNT_XML)).getroot()
        first = ""
        for info in root.findall("AccountInfo"):
            nm = (info.findtext("UserName") or info.findtext("Name") or "").strip()
            if not nm:
                continue
            if (info.findtext("Autologin") or "").strip().lower() == "true":
                return nm
            first = first or nm
        return first
    except Exception:
        return ""

def repair_account() -> str:
    """本机执行修复的账号（这台机器上登录的，如 <本机修复账号>）。

    **和「报错账号」不是一回事**（2026-12-13 定）：
      · 报错账号 = 云桌面账号 <云桌面报错账号>，调度在它名下跑，失败记录在开放平台；
      · 修复账号 = 本机账号 <本机修复账号>，Studio/元素库/发布都发生在它这边。

    以前通报里只有一个「影刀账号」，取的是本机登录账号，于是云桌面的报错
    被写成了本机账号，人看了不知道去哪个客户端核对。现在显式区分。

    取数：REPAIR_ACCOUNT（env/.env）→ 本机自动登录账号。
    """
    v = (os.environ.get("REPAIR_ACCOUNT") or "").strip()
    if v:
        return v
    for cfg in (FEISHU_ENV, RUNTIME_HOME / "monitor.env"):
        if cfg.exists():
            v = (load_env(cfg).get("REPAIR_ACCOUNT") or "").strip()
            if v:
                return v
    return shadowbot_account()

def _version_time(app_id: str, version: str) -> str:
    """按版本号反查该版本的上线时间（`createTime`）。

    用于兜底：历史记录里可能没存 `published.at`，但版本号一定在。
    查不到就返回空，不编造时间。
    """
    v = str(version or "").strip()
    if not v or not app_id:
        return ""
    try:
        d = cli_json("app", "versions", app_id, "--json")
    except Exception:  # noqa: BLE001
        return ""
    for it in ((d.get("data") or {}).get("versions") or []):
        if str(it.get("version") or "") == v:
            return str(it.get("createTime") or it.get("updateTime") or "")
    return ""

def flow_display_name(app_id: str, name: str) -> str:
    """把 flow_id / 接口返回的名字，换成**影刀编辑器里看到的那个名字**。

    坑（2026-12-11）：main 在影刀的工程文件里 `name` 字段就是 "main"（package.json 里
    写的是 {"name": "main", "filename": "main", "is_main": true}），并没有存中文名；
    编辑器上显示的「主流程」是按 is_main 推出来的界面标签。
    所以通报里照抄 flow_name 会出现「在【main】中第3行」，用户对不上编辑器。
    """
    nm = (name or "").strip()
    if not nm:
        return "未知流程"
    # main 是唯一的内建主流程 id，直接映射，不必多查一次接口
    if nm in ("main", "主流程"):
        return "主流程"
    try:
        d = cli_json("flow", "list", "--json", "--expect-app", app_id)
        for f in ((d.get("data") or {}).get("flows") or []):
            if (f.get("flow_id") or "").strip() != nm:
                continue
            if f.get("is_main"):
                return "主流程"
            return (f.get("flow_name") or "").strip() or nm
    except Exception:  # noqa: BLE001
        pass
    return nm

# ---------------------------------------------------------------- 报错语义分类
_SENT_SPLIT = re.compile(r"[。；;！!？?\r\n]+")
_CLAUSE_SPLIT = re.compile(r"[，,、]+|\s+(?:but|however)\s+")
_CN_CHAR = re.compile(r"[\u4e00-\u9fff]")
ENTITY_ELEMENT = ("元素", "控件", "选择器", "定位器", "selector", "element", "xpath", "css")
PRED_MISSING = ("不存在", "未找到", "找不到", "没有找到", "未匹配", "无法定位", "定位失败", "定位不到",
                "丢失", "失效", "已被删除", "已删除", "悬空", "取不到", "获取不到", "未获取到",
                "未设置", "未绑定", "为空", "不能为none", "不能为 null", "不能为null",
                "为none", "为 null", "为null", "none", "null", "undefined",
                "not found", "no such", "missing", "is none", "is null")
NEG_OK = ("已找到", "已定位", "正常", "成功", "不是元素", "非元素", "无需", "无须")
PRED_ELEMENT_CTX = ("等待元素", "元素出现", "元素加载", "元素可见", "元素不可见", "元素不可点击",
                    "元素被遮挡", "元素未出现", "元素未加载", "元素状态", "元素对象",
                    # selector 参数类型不正确 = 引擎拿到的不是 Selector 对象。
                    # 源头几乎都是 `package.selector("名字")` 取不到元素（元素被改名/删除），
                    # 于是把 None 传进了引擎。它是**元素引用失效**，不是"业务参数写错"。
                    # 坑（2026-12-12）：措辞里没有「未找到/不存在」，被归成「其他→未能归类」，
                    # 一条本可自动修的元素故障就这么被推给了人工。
                    "selector参数类型", "selector 参数类型", "参数类型不正确",
                    "selector param", "param type")
ENTITY_LOGIC = ("流程", "指令", "变量", "参数", "循环", "列表", "字典", "下标", "索引", "表达式", "类型")
PRED_LOGIC = ("不能循环", "未定义", "未被定义", "无法使用", "越界", "为空", "类型错误",
              "不能为none", "下标", "for循环")
HARD_LOGIC = ("indexerror", "keyerror", "typeerror", "valueerror", "attributeerror", "nonetype",
              "unboundlocalerror", "zerodivisionerror", "syntaxerror", "nameerror")
ENTITY_NET = ("浏览器", "网络", "连接", "页面加载", "证书", "代理", "域名", "dns", "socket",
              "browser", "chromedriver", "webdriver")
PRED_NET = ("失败", "超时", "拒绝", "断开", "未响应", "无法访问", "refused", "timed out",
            "timeout", "err_", "net::", "502", "503", "504", "econn")
HARD_NET = ("net::err", "err_connection", "econnrefused", "etimedout", "dns_probe",
            "启动浏览器失败", "timeout waiting for page",
            # 影刀自己的措辞：「影刀无法与Google Chrome 浏览器建立连接，请尝试重启浏览器或重启插件」
            # 这是浏览器插件/管道没连上，属环境阻塞（不是应用坏了），要能认出来，
            # 否则会给出「网络或响应超时」这种完全不对路的建议。
            "无法与", "浏览器建立连接", "重启插件", "浏览器插件")
HARD_DEP = ("modulenotfounderror", "no module named", "importerror", "cannot import name")
ENTITY_EXPR = ("表达式", "expression", "变量值", "公式")
PRED_EXPR = ("无效字符", "无效的字符", "非法字符", "语法错误", "无法解析", "解析失败",
             "表达式错误", "表达式有误", "不合法", "格式不正确", "无法识别")
ENTITY_DATA = ("excel", "csv", "文件", "数据库", "路径", "文件夹", "sheet", "json", "附件")
PRED_DATA = ("不存在", "被占用", "权限", "编码", "格式错误", "读取失败", "写入失败",
             "no such file", "permission denied", "打不开")
_CAT_PRIORITY = ("元素定位", "表达式错误", "依赖缺失", "流程逻辑", "环境网络", "数据文件", "其他")

def _clauses(text: str) -> list[str]:
    """把报错切成小句。语义共现只在句内判断，跨句组合会误判。"""
    out: list[str] = []
    for sent in _SENT_SPLIT.split(text or ""):
        for c in _CLAUSE_SPLIT.split(sent):
            c = c.strip().lower()
            if c:
                out.append(c)
    return out

def _slot(clauses: list[str], entity: tuple, pred: tuple, *, neg: tuple = (),
          ctx: tuple = (), base: int = 6) -> tuple[int, str]:
    """实体 × 谓词 句内共现打分，返回 (最高分, 证据小句)。

    ctx 是「自带实体语义」的短语：命中就算一次谓词，用来兜住「等待元素出现超时」
    这类没有显式缺失谓词、但语义上就是在说元素取不到的措辞。
    """
    best, evidence = 0, ""
    for c in clauses:
        if not any(w in c for w in entity):
            continue
        hits = [w for w in pred if w in c]
        if not hits and not any(w in c for w in ctx):
            continue
        s = base + min(len(hits), 3) * 2
        if neg and any(w in c for w in neg):
            s -= 6          # 「元素已找到，但后续步骤失败」这种要先减掉，别当成元素缺失
        if s > best:
            best, evidence = s, c
    return best, evidence

def classify_detail(res: dict) -> dict:
    """语义判因：返回类别、置信度、证据小句与各类得分，便于云端解释「凭什么这么判」。"""
    text = ((res.get("message") or "") + "\n" + (res.get("traceback") or "")).strip()
    if not text:
        return {"category": "未知", "confidence": "待核实（无错误文本）", "score": 0,
                "evidence": "", "scores": {}}
    low = text.lower()
    cls = _clauses(low)

    scores: dict[str, tuple[int, str]] = {}
    scores["元素定位"] = _slot(cls, ENTITY_ELEMENT, PRED_MISSING, neg=NEG_OK,
                           ctx=PRED_ELEMENT_CTX)
    scores["流程逻辑"] = _slot(cls, ENTITY_LOGIC, PRED_LOGIC)
    scores["环境网络"] = _slot(cls, ENTITY_NET, PRED_NET)
    scores["数据文件"] = _slot(cls, ENTITY_DATA, PRED_DATA)
    scores["表达式错误"] = _slot(cls, ENTITY_EXPR, PRED_EXPR)

    # 唯一异常名/唯一错误串属于硬信号，不需要共现也几乎不会错，直接压过打分结果
    if any(h in low for h in HARD_DEP):
        scores["依赖缺失"] = (14, next((h for h in HARD_DEP if h in low), ""))
    for h in HARD_LOGIC:
        if h in low:
            sc, ev = scores["流程逻辑"]
            scores["流程逻辑"] = (max(sc, 12), ev or h)
            break
    for h in HARD_NET:
        if h in low:
            sc, ev = scores["环境网络"]
            scores["环境网络"] = (max(sc, 13), ev or h)
            break

    ranked = sorted(scores.items(),
                    key=lambda kv: (-kv[1][0], _CAT_PRIORITY.index(kv[0]) if kv[0] in _CAT_PRIORITY else 9))
    cat, (score, evidence) = ranked[0]
    if score < 5:
        return {"category": "其他", "confidence": "待核实（没有足够的语义线索）", "score": score,
                "evidence": evidence, "scores": {k: v[0] for k, v in scores.items()}}

    if score >= 12:
        strength = "已确认"
    elif score >= 8:
        strength = "高可能"
    else:
        strength = "可能"
    hint = {"元素定位": "元素没取到（不存在/为空/引用悬空）",
            "表达式错误": "表达式不合法（无效字符/语法错误）",
            "流程逻辑": "流程逻辑异常（空值/越界/类型）",
            "环境网络": "浏览器或网络层失败",
            "依赖缺失": "缺少模块/依赖",
            "数据文件": "数据或文件读写异常"}.get(cat, "")
    conf = f"{strength}（{hint}，依据「{evidence[:48]}」）" if evidence else f"{strength}（{hint}）"
    return {"category": cat, "confidence": conf, "score": score,
            "evidence": evidence, "scores": {k: v[0] for k, v in scores.items()}}

def classify(res: dict) -> tuple[str, str]:
    """返回 (类别, 结论强度)。异常优先，日志兜底。"""
    d = classify_detail(res)
    return d["category"], d["confidence"]

SCHEDULE_CONFLICT = ("触发时有应用正在编辑", "有应用正在编辑", "任务执行失败。请关闭",
                     "应用正在运行", "正在编辑")
def is_schedule_conflict(msg: str) -> bool:
    """这次失败是不是「调度撞上编辑器占用」这类非应用故障。"""
    m = (msg or "")
    return any(k in m for k in SCHEDULE_CONFLICT)

# ---------------------------------------------------------------- 飞书通报
def load_env(path: Path) -> dict:
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out

def send_feishu(text: str, final: bool = True) -> tuple[bool, str]:
    """发飞书。

    final=False 表示这是**过程消息**（尝试中、单轮失败、临时回滚），一律不发：
    用户只想知道「最后修好没好」，中间那些半成品结论只会造成误判。
    """
    if not final:
        return False, "deferred（过程消息不发，等最终结果统一通报）"
    if NOTIFY_DEFERRED:
        return False, "deferred（本轮还没结束，最终结果统一通报）"
    if SILENT_NOTIFY:
        return False, "silent（批量模式下不逐条发送）"
    # 由 bridge 托管时（云端负责通报），本地不要再发一遍，避免双份消息
    if os.environ.get("SELFHEAL_NO_NOTIFY") == "1":
        return True, "suppressed by SELFHEAL_NO_NOTIFY"
    env = load_env(FEISHU_ENV)
    url = env.get("FEISHU_WEBHOOK_URL", "")
    secret = env.get("FEISHU_WEBHOOK_SECRET", "")
    if not url:
        return False, f"未找到 webhook 配置（{FEISHU_ENV}）"
    # 用**卡片**发，不用纯文本：纯文本的 post/text 在自定义机器人上都不支持加粗
    # （实测 post 只认 un_style「取消样式」，写 style:["bold"] 直接 19002 params error），
    # 而卡片的 markdown 能加粗、能上色，字段名和结论才分得开。
    # 用卡片发：卡片能真加粗、能给结论上色，比 post 的【】符号清楚。
    # 卡片和 post 共用同一份 `build_message()` 文本，所以布局天然一致，
    # 只是渲染形式不同（换回 post 只需把这里改成 build_post）。
    payload = build_card(text)
    if secret:
        ts = str(int(time.time()))
        key = f"{ts}\n{secret}"
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(
            hmac.new(key.encode("utf-8"), digestmod=hashlib.sha256).digest()).decode("utf-8")
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", "replace")
        ok = re.search(r'"(code|StatusCode)"\s*:\s*0', body) is not None
        return ok, body[:200]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

def _is_report(text: str) -> bool:
    """判断这段文本是「巡检日报」还是「单条修复通知」。

    别只看某一个字段名 —— 字段改名就失效（`**日期**` 改成 `**报错日期**` 时就翻过车，
    结果日报被当成单条通知、标题变成「修复通知」）。
    这里认「日报头部独有的：总体效果 + 报错日期」，并同时兼容旧字段名和分隔线。
    """
    t = text or ""
    if "**总体效果**：" in t or "**效果**：" in t:
        return True
    if "**报错日期**：" in t or "**日期**：" in t:
        return True
    return "\n---\n" in t

def build_post(text: str) -> dict:
    """把通报文本包成飞书 **post 富文本**（纯文本气泡，不用卡片）。

    为什么换成 post：卡片带标题栏和边框，一条消息占很长一块，内容显得多；
    post 是普通气泡，紧凑得多。代价是**没法真加粗**（飞书自定义机器人的
    post/text 都不支持 `style:["bold"]`，实测直接 19002 params error），
    所以字段名改用 `【应用】` 这种方括号做视觉强调。

    布局和卡片版**完全一致**：字段顺序、冒号、换行都一样，只是渲染形式不同。
    输入是 `build_message()` 产出的 markdown 文本（`**字段**：值`），这里做转换：
      · `**字段**：值`  → `【字段】值`
      · `<font color='x'>文字</font>` → 文字（post 不支持颜色）
      · 空行 / 分隔线 → 保留
    """
    import re as _re

    rows: list[list[dict]] = []
    for raw in (text or "").splitlines():
        line = raw
        # 去掉颜色标签，只留文字
        line = _re.sub(r"</?font[^>]*>", "", line)
        if not line.strip():
            # 空行就用空字符串，别塞一个空格（post 里会渲染成一个空文本块，间距忽大忽小）
            rows.append([{"tag": "text", "text": ""}])
            continue
        if line.strip() == "---":
            # post 里只能用固定长度的 ─ 拼（飞书不支持 hr 标签），撑不满气泡宽度。
            # 按用户要求固定 48 个。
            rows.append([{"tag": "text", "text": "─" * 48}])
            continue
        m = _re.match(r"^\*\*(.+?)\*\*：?(.*)$", line)
        if m:
            label, rest = m.group(1), m.group(2)
            # 报错内容本身带 `在【主流程】中`，外层再套 `【报错详情】` 两种括号会糊在一起。
            # 只在**显示层**把内层的【】换成全角方头括号 ［］ 做区分，文字一个字不改 ——
            # 类名/流程名仍是原文，复制出来对照日志不受影响。
            if "【" in rest:
                rest = rest.replace("【", "［").replace("】", "］")
            rows.append([{"tag": "text", "text": f"【{label}】"},
                         {"tag": "text", "text": rest}])
        else:
            rows.append([{"tag": "text", "text": line}])

    # 压掉连续空行：原来「分隔线」两侧各有一个空行，删掉分隔线后会连成两三个空行，
    # 气泡里显得中间空了一大块。统一压成最多一个空行。
    compact: list[list[dict]] = []
    for row in rows:
        if all((c.get("text") or "") == "" for c in row):
            if compact and all((c.get("text") or "") == "" for c in compact[-1]):
                continue
        compact.append(row)
    while compact and all((c.get("text") or "") == "" for c in compact[0]):
        compact.pop(0)
    while compact and all((c.get("text") or "") == "" for c in compact[-1]):
        compact.pop()
    rows = compact

    # 标题：沿用卡片那套判断，但不带「影刀自愈」
    title = _is_report(text) and "巡检日报" or "修复通知"
    return {
        "msg_type": "post",
        "content": {"post": {"zh_cn": {"title": title, "content": rows}}},
    }

def build_card(text: str) -> dict:
    """把通报文本包成飞书卡片；标题和配色跟着结论走，一眼能看出修好没修好。

    为什么要卡片：纯文本消息（text / post）在自定义机器人上**都不支持加粗**，
    字段名和正文混成一坨，长句子尤其难读。
    """
    # 标题只说「这一条是什么类型」，**不再用红/绿表达成败** ——
    # 踩过的坑：一条日报里既有修好的也有没修好的，原来一律判成红色「需人工处理」，
    # 用户看到红标题就以为整个自愈失败了，其实可能大部分已经修好。
    # 现在：成败由正文第一行的结论行表达（那里会写「已修复 N 项，另 M 项需人工修复」），
    # 标题只区分「单条通报」还是「巡检日报」，用中性蓝，不误导。
    body = text or ""
    # 标题只写「这是什么」，不写「影刀自愈」四个字（用户明确要求去掉）
    if _is_report(body):
        title = "巡检日报"
    else:
        title = "修复通知"
    # 标题固定中性蓝。不再根据成败变红变绿 ——
    # 红色标题会让人以为整条都失败了，而正文的「总体效果」已经把成败说得很清楚。
    template = "blue"
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title},
                       "template": template},
            "elements": [{"tag": "markdown", "content": text}],
        },
    }

def _fmt_error(e: dict, app_id: str = "") -> str:
    """按影刀运行日志的原样式还原：在【流程】中第N行：出错：原文。

    流程名同样要换成编辑器里那个（main → 主流程），否则用户对不上界面。
    """
    flow = (e.get("flow") or "").strip()
    flow = flow_display_name(app_id, flow) if flow else ""
    ln = e.get("line_no")
    msg = (e.get("message") or "").strip()
    if not flow:
        # 调度层错误（「触发时有应用正在编辑」这类）压根没有流程和行号。
        # 硬拼一个【未知流程】等于在通报里凭空造了个不存在的流程，
        # 人拿着这个名字去 Studio 里找，什么也找不到。没有就不写。
        return f"出错：{msg}"
    where = f"在【{flow}】中第{ln}行：" if ln else f"在【{flow}】中："
    return f"{where}出错：{msg}"

def build_message(o: dict) -> str:
    """把自愈结果排成一条**言简意赅**的通报（卡片 markdown）。

    版式（2026-12-11 定稿，全项目只用这一种，别再出现第二套）：
        **应用名称**：xxx
        **报错账号**：<云桌面报错账号>（调度运行） ← 云桌面跑调度那个；括号里是触发方式
        **报错时间**：2026-12-11 22:26:01
        **修复账号**：<本机修复账号>      ← 本机改应用那个
        **报错详情**：在【主流程】中第4行：出错：Message:未找到元素, 元素名: 百度一下
        **修复过程**：xxx
        **修复结果**：<font color='green'>已完成并发版v16，2026-12-12 18:30:00 上线。</font>

    **整条中间不留空行**，字段一路排下去；报错时间紧跟报错账号，统一 `YYYY-MM-DD HH:MM:SS`，
    多次报错按时刻列出（走 `_fmt_when()`）。

    规则：
      · 字段名加粗，值紧跟其后，冒号用全角「：」；
      · **报错保持影刀日志的原始句式**（在【】中第N行：出错：原文），一字不改写 ——
        要能和 Studio / 客户端日志逐字对上，人去核对时不用做二次翻译；
        统一走 `_fmt_error()`，别自己拼；
      · 报错原文**不上色**（红色太抢眼，会盖过真正的结论行），结论才上色：绿=已修复 / 橙=部分 / 红=需人工 / 灰=未处理；
      · 成功并发版的「修复结果」只允许固定句式 `已完成并发版vXX，时间 上线。`（补充修复加前缀），由结构化 published 生成，不再把验收细节塞进这一行；细节统一写「修复过程」；
      · 修好了就不写「建议」，免得让人以为还有事要做。
    """
    app_id = o.get("app") or ""

    # ---- 谁、什么时候、哪个应用（紧接报错，中间不留空行）
    # `show_account=False` 用于日报：日报顶部已经写了账号，每条再写一遍是噪音
    lines = [f"**应用名称**：{o.get('app_name') or '—'}"]
    # 【两个账号分开写】报错发生在云桌面账号上，修复是在本机账号上做的。
    # 只写一个「影刀账号」会让人分不清「这条是哪个账号跑的」和「我该去哪个客户端看」。
    # 2026-12-13：触发方式并进报错账号的括号里（`<云桌面报错账号>（调度运行）`），
    # 不再单独占一行 —— 调度场景下两者本来就是同一件事，重复两行反而啰嗦。
    report_acc = (o.get("report_account") or "").strip()
    repair_acc = (o.get("repair_account") or o.get("account") or "").strip()
    mode = _trigger_mode(o.get("source") or "")
    show = o.get("show_account", True)
    if report_acc and show:
        lines.append(f"**报错账号**：{report_acc}" + (f"（{mode}）" if mode else ""))

    # 报错时间紧跟报错账号（用户明确要求的位置），没有时间就不写这一行。
    when = _fmt_when(o)
    if when:
        lines.append(f"**报错时间**：{when}")

    if show:
        if report_acc:
            if repair_acc:
                lines.append(f"**修复账号**：{repair_acc}")
        else:
            # 手动单应用自愈没有「报错账号」这个来源，但改动确实是有个账号做的 ——
            # 统一叫「修复账号」，别再产出一个语义含糊的「影刀账号」。
            lines.append(f"**修复账号**：{repair_acc or '未识别'}")

    # ---- 出了什么事：用影刀日志的原始样式，别自己改写句式
    # 固定格式：`在【主流程】中第4行：出错：Message:未找到元素, 元素名: 百度一下`
    # 这样能直接和 Studio 日志、客户端日志逐字对上，人去核对时不用做二次翻译。
    errs = o.get("errors") or []
    if errs:
        # 报错原文**不上色**：整段红色太抢眼，而且报错本身可能不止一处，
        # 真正要突出的「修好没修好」在最后一行，别让红色抢了注意力。
        lines.append(f"**报错详情**：{_fmt_error(errs[0], app_id)}")
        if len(errs) > 1:
            rest = "、".join(f"第{e.get('line_no')}行" for e in errs[1:4] if e.get("line_no"))
            if rest:
                lines.append(f"另有 {len(errs) - 1} 处：{rest}")
    else:
        raw_fn = (o.get("flow_name") or o.get("flow") or "").strip()
        fname = flow_display_name(app_id, raw_fn) if raw_fn else "未知流程"
        ln = o.get("block_no")
        where = f"在【{fname}】中第{ln}行：" if ln else f"在【{fname}】中："
        lines.append(f"**报错详情**：{where}出错："
                     f"{(o.get('error') or '—').strip()}")

    # ---- 做了什么
    proc = (o.get("process") or "").strip()
    if proc:
        lines.append(f"**修复过程**：{proc}")

    # ---- 结论：上色，发布信息（版本 + 发版时间）并到同一行，不另起「发布」行
    result = (o.get("result") or "—").strip()
    pub = o.get("published") or {}
    ver = str(pub.get("version") or "")
    at = ""
    if pub.get("ok") and not pub.get("same_as_online") and ver:
        at = _norm_ts(pub.get("at") or "", day=str(o.get("day") or ""))
        if not at:
            # 兜底：老记录里没有 at 字段，就按版本号去 app versions 反查发版时间。
            at = _norm_ts(_version_time(app_id, ver), day=str(o.get("day") or ""))

    # 用户只认一种成功样式：只从结构化 published 拼出固定短语，不再把
    # DSH 写的验收说明/版本解释塞进「修复结果」行（那些细节放「修复过程」）。
    supplement = result.startswith(("补充修复：", "补充修复:"))
    prefix = "补充修复：" if supplement else ""
    success = _color_result(result).startswith("<font color='green'>")
    if success and pub.get("ok") and not pub.get("same_as_online") and ver and at:
        canonical = f"{prefix}已完成并发版v{ver}，{at} 上线。"
        lines.append(f"**修复结果**：{_color_result(canonical)}")
    else:
        # 没修好/未发版等旧格式兜底：保留现有结论与发布时间展示。
        tail = ""
        if pub.get("ok") and not pub.get("same_as_online") and ver:
            if ver not in result:
                tail = f" · 线上 v{ver}"
            if at:
                tail += f"，{at} 上线"
        lines.append(f"**修复结果**：{_color_result(result)}{tail}")

    # ---- 只有需要人做事时才写建议（且只留动作，不复述现象）
    # 注意：这里**不加空行**，和上面几行一路排下去（用户明确说过不要多余空行）
    acts = _dedupe_advice(o.get("advice") or [], proc)
    if not acts and pub and not pub.get("ok"):
        acts = [f"发布未成功：{pub.get('error') or '未知原因'}，可在 Studio 手动发布"]
    if acts:
        lines.append("**修复建议**：")
        # 用无序列表 `·`，不用 `1. 2.`：
        # 有序列表在 markdown 里可以跨 `---`、跨空行继续识别，会把后面各应用的
        # 「应用名称」自动续号成 1. 2.（踩过；插零宽字符也挡不住飞书的渲染）。
        # 无序列表不存在续号问题。
        lines.extend(f"· {a}" for a in acts)

    return "\n".join(lines)

def _trigger_mode(source: str) -> str:
    """把内部来源值翻译成给人看的触发方式（拼在报错账号后面的括号里）。

    2026-12-13 起只保留一条通道（用户明确不再考虑本机触发器）：
      · 调度运行 —— 云桌面账号在影刀控制台配的定时任务，
        报错记录在开放平台的调度记录里，由 watch.py 每 60 秒轮询发现。

    传空（比如手动单应用自愈）就不加括号，避免凭空造一个来源。
    历史队列项里可能还留着「客户端触发器」来源 —— 那条路已经下线，
    直接返回空，不要换个名字把已删掉的概念又写回通报。
    """
    s = (source or "").strip()
    if not s:
        return ""
    if "客户端" in s or "本地" in s or "触发器" in s:
        return ""
    if "调度" in s:
        return "调度运行"
    return s

def _norm_ts(raw: str, day: str = "") -> str:
    """把各种时间戳写法规范成 `YYYY-MM-DD HH:MM:SS`。

    见过的时间戳来源至少四种，不统一就会一会儿带日期一会儿不带：
      · 开放平台 `triggerTime`：`2026-12-11 09:37:02.078`（带毫秒）
      · 客户端日志：`2026-12-11 22:25:01`（已到秒）
      · 有人只给了 `22:26`（时分）→ 补上 day 参数的日期，秒补 00
      · ISO：`2026-12-11T22:25:01`（带 T）
    认不出来就原样返回，别编造时间。
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("T", " ")
    # 去掉毫秒与后缀（.078 / ,078 / Z / +08:00）
    s = re.sub(r"[.,]\d+", "", s)
    s = re.sub(r"(Z|[+-]\d{2}:?\d{2})$", "", s).strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?$", s)
    if m:
        y, mo, d, hh, mi, ss = m.groups()
        return f"{int(y):04d}-{int(mo):02d}-{int(d):02d} {int(hh):02d}:{int(mi):02d}:{int(ss or 0):02d}"
    m = re.match(r"^(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?$", s)
    if m:
        hh, mi, ss = m.groups()
        hm = f"{int(hh):02d}:{int(mi):02d}:{int(ss or 0):02d}"
        return f"{day} {hm}".strip() if day else hm
    return s

def _fmt_when(o: dict) -> str:
    """报错时间，统一成 `YYYY-MM-DD HH:MM:SS`，多次报错时按时刻列出。

    数据来源（优先更细的）：
      · `times`：每次报错的完整时间戳 —— monitor 聚合出来的
      · `time_range` / `occurred_at`：兜底
    输出：
      1 次   → `2026-12-11 22:26:01`
      2~4 次 → 换行列出，每条一行（带日期太长，挤一行读不了）
      更多    → 前 4 条 + 「共 N 次」
    """
    day = str(o.get("day") or "").strip()
    raw = [str(x).strip() for x in (o.get("times") or []) if str(x).strip()]
    if not raw:
        alt = str(o.get("occurred_at") or o.get("time_range") or "").strip()
        raw = [alt] if alt else []

    ts: list[str] = []
    for x in raw:
        v = _norm_ts(x, day)
        if v and v not in ts:
            ts.append(v)
    if not ts:
        return ""

    if len(ts) == 1:
        return ts[0]
    # 时间多就**一路拼成一行**，用顿号分隔，不换行、不编号 ——
    # 一行装不下自然折行，没必要手动排成竖列（竖排看着像另一组字段，还占地方）。
    if len(ts) <= 4:
        return "、".join(ts)
    return "、".join(ts[:4]) + f" …（共 {len(ts)} 次）"

def _color_result(result: str) -> str:
    """结论按好坏上色，四种状态用同一个函数，避免各处各写一套。"""
    r = (result or "").strip()
    # “补充修复：”是人工授权后继续修时要求加在 result 开头的前缀（见 SKILL
    # 第七节）。上色看冒号后的真实结论，但保留前缀文字一起着色。
    verdict = r
    while verdict.startswith(("补充修复：", "补充修复:")):
        verdict = verdict[5:].lstrip()
    # DSH 写报告时除了「已完成 / 无需修复」，也常用「已修复并发布 v45」
    # 「修复已完成」「已上线」等同样明确的成功措辞。颜色判断不能只认两个开头词，
    # 否则 WorkOS 群 Webhook 的同一版式里这一行会漏标绿色（local_feishu 同样受影响）。
    success_prefixes = ("已完成", "无需修复", "已修复", "已发布", "修复成功",
                        "修复已完成", "已解决", "已上线", "已成功修复")
    if (verdict.startswith(success_prefixes)
            or "修复已完成" in verdict or "已成功修复" in verdict):
        return f"<font color='green'>{r}</font>"
    if verdict.startswith("部分修复"):
        return f"<font color='orange'>{r}</font>"
    if verdict.startswith("未处理") or verdict.startswith("预演"):
        return f"<font color='grey'>{r}</font>"
    if verdict.startswith("未修复"):
        return f"<font color='red'>{r}</font>"
    return r

def _dedupe_advice(advice: list[str], process: str) -> list[str]:
    """把建议里「复述现象」的条目去掉，只留可执行的动作。

    判据（比字符串比对靠谱）：**这条建议里有没有让人去做的动作词**。
    「元素 X 的原定位在页面上已不命中」是在说现象，属于「处理」行已经讲过的事，删；
    「请在 Studio 里重新捕获」有动作，留。
    """
    ACT = ("请", "建议", "需要", "重新", "改用", "清掉", "加上", "调大", "确认",
           "核对", "登录", "手动", "检查", "重试", "参数", "捕获", "打开")

    def norm(s: str) -> str:
        return re.sub(r"[\s`'\"“”「」（）()，,。.:：;；]+", "", s or "")

    proc_n = norm(process)
    out: list[str] = []
    seen: list[str] = []
    for a in advice:
        a_n = norm(a)
        if not a_n:
            continue
        # 跟「处理」整段重合一模一样的，直接丢
        if proc_n and a_n in proc_n:
            continue
        # 没有任何动作词的 = 只是在描述现象，交给「处理」行说就够了
        if not any(k in a for k in ACT):
            continue
        if any(a_n == s or (len(a_n) > 10 and a_n in s) for s in seen):
            continue
        seen.append(a_n)
        out.append(a)
    return out

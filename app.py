#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
巴迪托肯 Token 消耗看板 · 单文件桌面程序
- 本地 HTTP 服务（看板前端）
- 系统托盘（最小化到托盘、打开看板、开机自启、退出）
- 真实 token 消耗数据源：扫描 ~/.workbuddy/logs 下每个会话的模型响应日志
  （prompt_tokens / completion_tokens / total_tokens），按 会话 / 模型 /
  工作空间 / 日期 / 小时 聚合，并支持按时间范围(全部/近N天)与自定义日志目录过滤。
- 会话档案：合并当前 workbuddy.db 与重装前备份库，按会话 ID 去重，重装前后统一展示；
  session_usage.used 是上下文窗口占用，不并入任何 Token 消耗总量。
- 控制项（换端口、换数据源、开机自启、刷新、时间范围）全部在网页内完成，无独立窗口。

打包：
  pyinstaller --noconfirm --onefile --windowed --name 巴迪托肯 \
             --icon app.ico --add-data "index.html;." \
             --hidden-import win32gui --hidden-import win32con \
             --hidden-import win32api --hidden-import pystray --hidden-import PIL \
             --hidden-import sqlite3 app.py
"""

import sys
import os
import re
import json
import time
import threading
import datetime
import urllib.parse
import webbrowser
import glob
import ctypes
import socket
import subprocess
import sqlite3

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import winreg
    HAS_WINREG = True
except Exception:
    HAS_WINREG = False

try:
    from PIL import Image, ImageDraw, ImageFont
    HAS_PIL = True
except Exception:
    HAS_PIL = False

try:
    import pystray
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

APP_NAME = "BuddyTokenBoard"
DEFAULT_PORT = 18866  # 不常用端口

WB_ROOT = os.path.expanduser(r"~/.workbuddy")
LOGS_DIR = os.path.join(WB_ROOT, "logs")
DB_PATH = os.path.join(WB_ROOT, "workbuddy.db")

# 估算单价（元 / 百万 tokens）—— 仅作示意
PRICING = {
    "hy3": 2.0, "hy4free": 0.0, "hy3.1": 1.5, "hy3.2": 1.5,
    "deepseek-v4.1-flash": 0.5, "deepseek-v4.1": 0.8, "glm-5.3-flash": 0.4,
    "ty-v3": 1.0, "ty v3": 1.0, "fsd-mini": 1.2, "unknown": 0.0,
}

STATE = {"port": DEFAULT_PORT, "server": None, "tray": None,
         "logs_dir": LOGS_DIR, "usage": None, "usage_lock": threading.Lock(),
         "extra_sources": [], "archive_db": "", "removed_dirs": []}
LOCK = threading.Lock()

# --------------------------------------------------------------------------
# 配置（写入 LOCALAPPDATA，避免装在 Program Files 时无写入权限）
# --------------------------------------------------------------------------
def config_dir():
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(local, APP_NAME)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def config_path():
    return os.path.join(config_dir(), "config.json")


def load_config():
    cfg = {"port": DEFAULT_PORT, "autostart": get_autostart(),
           "logsDir": LOGS_DIR, "extraSources": [], "archiveDb": "",
           "removedDirs": []}
    p = config_path()
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d.get("port"), int):
                cfg["port"] = d["port"]
            if isinstance(d.get("logsDir"), str) and d["logsDir"].strip():
                cfg["logsDir"] = d["logsDir"].strip()
            if isinstance(d.get("archiveDb"), str):
                cfg["archiveDb"] = d["archiveDb"].strip()
            if isinstance(d.get("extraSources"), list):
                out = []
                for i, s in enumerate(d["extraSources"]):
                    if not isinstance(s, dict):
                        continue
                    sd = (s.get("dir") or "").strip()
                    if not sd:
                        continue
                    out.append({
                        "id": str(s.get("id") or ("src%d" % (i + 1))),
                        "dir": os.path.abspath(sd),
                        "name": str(s.get("name") or
                                    os.path.basename(os.path.normpath(sd))),
                        "enabled": bool(s.get("enabled", True)),
                    })
                cfg["extraSources"] = out
            if isinstance(d.get("removedDirs"), list):
                cfg["removedDirs"] = [os.path.abspath(str(x))
                                      for x in d["removedDirs"] if str(x).strip()]
        except Exception:
            pass
    return cfg


def save_config_field(key, value):
    p = config_path()
    cur = {}
    if os.path.exists(p):
        try:
            cur = json.load(open(p, "r", encoding="utf-8"))
        except Exception:
            cur = {}
    cur[key] = value
    try:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False)
    except Exception:
        pass


# --------------------------------------------------------------------------
# 多数据源：主源 + 附加归档源；以及当前库与备份库合并的会话档案
# --------------------------------------------------------------------------
def source_list():
    """主源固定 id=main，其后是用户添加的附加源（可单独开关）。"""
    main_dir = os.path.abspath(STATE.get("logs_dir") or LOGS_DIR)
    out = [{"id": "main", "name": "WorkBuddy", "dir": main_dir,
            "enabled": True, "primary": True}]
    for s in STATE.get("extra_sources", []):
        out.append({"id": s["id"], "name": s["name"], "dir": s["dir"],
                    "enabled": bool(s.get("enabled", True)), "primary": False})
    return out


def save_sources(clear_cache=True):
    save_config_field("extraSources", STATE.get("extra_sources", []))
    save_config_field("removedDirs", STATE.get("removed_dirs", []))
    # 用户变更数据源才清缓存；启动时的自动注册沿用磁盘增量缓存，避免首屏长时间重扫
    if clear_cache:
        clear_usage_cache()


def clear_usage_cache():
    try:
        os.remove(os.path.join(config_dir(), "usage_cache.json"))
    except Exception:
        pass
    # 同时清空内存结果缓存（_USAGE_RESULT_CACHE 在模块加载后定义）
    try:
        with _USAGE_RESULT_LOCK:
            _USAGE_RESULT_CACHE.clear()
    except Exception:
        pass


def auto_register_restores():
    """把 ~/.workbuddy/restored-* 归档自动挂为附加数据源，并定位历史会话库。"""
    try:
        roots = sorted(glob.glob(os.path.join(WB_ROOT, "restored-*")))
    except Exception:
        roots = []
    known = {os.path.normcase(s["dir"]) for s in STATE.get("extra_sources", [])}
    removed = {os.path.normcase(d) for d in STATE.get("removed_dirs", [])}
    for r in roots:
        db = os.path.join(r, "workbuddy.db")
        if os.path.isfile(db) and (not STATE.get("archive_db")
                                   or not os.path.isfile(STATE["archive_db"])):
            db = os.path.abspath(db)
            STATE["archive_db"] = db
            save_config_field("archiveDb", db)
        ld = os.path.join(r, "logs")
        if not os.path.isdir(ld):
            continue
        ap = os.path.abspath(ld)
        if os.path.normcase(ap) in known:
            continue
        if os.path.normcase(ap) in removed:
            continue  # 用户显式移除过，不再自动挂回
        if not glob.glob(os.path.join(ap, "**", "*.log"), recursive=True):
            continue
        STATE["extra_sources"].append({
            "id": "src%d" % (len(STATE["extra_sources"]) + 1),
            "dir": ap, "name": os.path.basename(r), "enabled": True,
        })
        known.add(os.path.normcase(ap))
    if roots:
        save_sources(clear_cache=False)


def auto_register_codebuddy():
    """把 CodeBuddy 的会话用量目录自动挂为附加数据源。

    新版 CodeBuddy（CN 客户端 / IDE / 终端）每次模型调用都把用量写进
    ~/.codebuddy/projects/<项目>/<会话>.jsonl 的 providerData.rawUsage，
    逐请求带 model / cwd / prompt_cache_hit_tokens，是完整的一手口径。
    旧版只有 %LOCALAPPDATA%\\CodeBuddyExtension\\Logs\\CodeBuddyIDE 的 .log
    快照（12-21 之后不再写 token 行，且同一批会话会被重复记录），
    所以以 projects 目录为准；配置里若还挂着旧的 IDE 日志目录，就地迁移过来。"""
    home = os.path.expanduser("~")
    cb_proj = os.path.abspath(os.path.join(home, ".codebuddy", "projects"))
    for s in STATE.get("extra_sources", []):
        if s.get("id") != "codebuddy":
            continue
        cur = os.path.normcase(os.path.abspath(s.get("dir", "")))
        if cur != os.path.normcase(cb_proj) and os.path.isdir(cb_proj):
            s["dir"] = cb_proj
            s["name"] = "CodeBuddy"
            save_sources(clear_cache=True)
        return
    if not os.path.isdir(cb_proj):
        return
    if not glob.glob(os.path.join(cb_proj, "**", "*.jsonl"), recursive=True):
        return
    if os.path.normcase(cb_proj) in {os.path.normcase(d) for d in STATE.get("removed_dirs", [])}:
        return  # 用户显式移除过，不再自动挂回
    STATE["extra_sources"].append({
        "id": "codebuddy",
        "dir": cb_proj,
        "name": "CodeBuddy",
        "enabled": True,
    })
    save_sources(clear_cache=False)


def _ts(v):
    """会话库里的时间戳可能是 int / 字符串毫秒，也可能是秒。"""
    try:
        t = int(float(v or 0))
        return t if t > 0 else 0
    except Exception:
        return 0


def _ts_seconds(v):
    t = _ts(v)
    return t / 1000.0 if t > 10_000_000_000 else float(t)


def _ts_date(v):
    t = _ts(v)
    if not t:
        return "未知"
    try:
        return datetime.datetime.fromtimestamp(_ts_seconds(t)).strftime("%Y-%m-%d")
    except Exception:
        return "未知"


def session_db_sources(extra_db=None):
    """列出需要合并展示的会话库：当前库 + 备份库（配置 / restored-* / 附加源同级）。"""
    seen = set()
    out = []

    def add(path, name, kind):
        if not path or not os.path.isfile(path):
            return
        ap = os.path.abspath(path)
        key = os.path.normcase(os.path.realpath(ap))
        if key in seen:
            return
        seen.add(key)
        out.append({
            "id": "current" if kind == "current" else "arch%d" % (len(out) + 1),
            "name": name, "path": ap, "kind": kind,
            "sessions": 0, "usageRows": 0,
        })

    add(DB_PATH, "当前会话库", "current")
    cfg_db = STATE.get("archive_db") or ""
    if extra_db:
        add(extra_db, os.path.basename(os.path.dirname(os.path.abspath(extra_db)))
            or "指定会话库", "archive")
    if cfg_db:
        add(cfg_db, os.path.basename(os.path.dirname(os.path.abspath(cfg_db)))
            or "历史会话库", "archive")
    try:
        roots = sorted(glob.glob(os.path.join(WB_ROOT, "restored-*")))
    except Exception:
        roots = []
    for r in roots:
        add(os.path.join(r, "workbuddy.db"), os.path.basename(r), "archive")
    for s in STATE.get("extra_sources", []):
        d = s.get("dir") or ""
        if not d:
            continue
        parent = os.path.dirname(os.path.abspath(d))
        add(os.path.join(parent, "workbuddy.db"),
            s.get("name") or os.path.basename(parent) or "附加会话库", "archive")
    return out


def _read_session_db(src):
    """只读一个 workbuddy.db；单个库损坏不影响其它库。"""
    path = src["path"]
    sessions = {}
    rows = []
    con = sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro",
                          uri=True, timeout=0.6)
    try:
        cols = {r[1] for r in con.execute("pragma table_info(sessions)")}
        sel = [c for c in ("id", "title", "custom_title", "model", "cwd",
                           "created_at", "updated_at") if c in cols]
        if "id" in sel:
            for r in con.execute("select %s from sessions" % ",".join(sel)):
                d = dict(zip(sel, r))
                if d.get("id"):
                    sessions[str(d["id"])] = d
        cols = {r[1] for r in con.execute("pragma table_info(session_usage)")}
        sel = [c for c in ("session_id", "used", "size", "updated_at")
               if c in cols]
        if "session_id" in sel:
            for r in con.execute("select %s from session_usage" % ",".join(sel)):
                rows.append(dict(zip(sel, r)))
    finally:
        con.close()
    return sessions, rows


def read_archive(db_path=None):
    """合并当前会话库与重装前备份会话库，按会话 ID 去重，统一按日期倒序展示。

    注意：session_usage.used 是上下文窗口占用，不是 Token 消耗，
    绝不并入看板上方任何消耗总量。
    """
    sources = session_db_sources(db_path)
    if not sources:
        return {"ok": False, "error": "未找到任何会话数据库（当前库与备份库均不存在）",
                "db": "", "sources": [], "items": []}

    merged = {}
    errors = []

    def ensure(sid):
        if sid not in merged:
            merged[sid] = {
                "id": sid, "title": "", "hasCustomTitle": False,
                "model": "", "cwd": "",
                "created": 0, "archiveUpdated": 0, "currentUpdated": 0,
                "kinds": [], "names": [], "usage": [],
            }
        return merged[sid]

    for src in sources:
        try:
            sessions, rows = _read_session_db(src)
        except Exception as e:
            errors.append("%s: %s" % (src["name"], e))
            continue
        src["sessions"] = len(sessions)
        src["usageRows"] = len(rows)
        for sid, s in sessions.items():
            m = ensure(sid)
            if src["kind"] not in m["kinds"]:
                m["kinds"].append(src["kind"])
            if src["name"] not in m["names"]:
                m["names"].append(src["name"])
            custom = (s.get("custom_title") or "").strip()
            title = custom or (s.get("title") or "").strip()
            # 当前库里被同步下来的旧会话 model/cwd 常为空，备份库的字段优先；
            # 但用户后来改过的自定义标题优先级最高。
            if title and (not m["title"]
                          or (custom and not m["hasCustomTitle"])
                          or (src["kind"] == "archive" and not m["hasCustomTitle"])):
                m["title"] = title
                m["hasCustomTitle"] = bool(custom)
            model = (s.get("model") or "").strip()
            if model and (not m["model"] or src["kind"] == "archive"):
                m["model"] = model
            cwd = (s.get("cwd") or "").strip()
            if cwd and (not m["cwd"] or src["kind"] == "archive"):
                m["cwd"] = cwd
            created = _ts(s.get("created_at"))
            if created and (not m["created"] or created < m["created"]):
                m["created"] = created
            updated = _ts(s.get("updated_at"))
            if updated:
                if src["kind"] == "archive":
                    m["archiveUpdated"] = (min(m["archiveUpdated"], updated)
                                           if m["archiveUpdated"] else updated)
                else:
                    m["currentUpdated"] = max(m["currentUpdated"], updated)
        for r in rows:
            sid = r.get("session_id")
            if not sid:
                continue
            m = ensure(str(sid))
            m["usage"].append({
                "used": _ts(r.get("used")), "size": _ts(r.get("size")),
                "ts": _ts(r.get("updated_at")), "kind": src["kind"],
                "name": src["name"],
            })

    by_model = {}; by_date = {}; items = []; ctx_total = 0
    counts = {"archive": 0, "current": 0, "both": 0}
    for sid, m in merged.items():
        in_archive = "archive" in m["kinds"]
        in_current = "current" in m["kinds"]
        origin = "both" if in_archive and in_current else (
            "archive" if in_archive else "current")
        counts[origin] += 1
        # 同一会话在多个库都有占用记录时取最新快照，避免重复累加。
        u = max(m["usage"], key=lambda x: (x["ts"], x["used"])) if m["usage"] else None
        used = u["used"] if u else 0
        ctx_total += used
        # 旧会话在两个库都存在时，当前库的 updated_at 往往只是同步时间，
        # 用备份库的时间戳，避免 30 条历史记录被误标成「今天」。
        ts = (u["ts"] if u and u["ts"] else
              (m["archiveUpdated"] or m["currentUpdated"] or m["created"]))
        date = _ts_date(ts)
        model = m["model"] or "unknown"
        by_model[model] = by_model.get(model, 0) + used
        if date != "未知":
            by_date[date] = by_date.get(date, 0) + used
        items.append({
            "id": sid[:8],
            "title": (m["title"] or "(无标题)")[:90],
            "model": model,
            "workspace": os.path.basename(m["cwd"].rstrip("\\/")) or "未知",
            "date": date, "ts": round(_ts_seconds(ts), 3),
            "used": used, "size": u["size"] if u else 0,
            "origin": origin,
            "originLabel": {"archive": "备份", "current": "当前",
                            "both": "两库都有"}[origin],
            "sources": m["names"],
        })
    items.sort(key=lambda x: (x["ts"], x["used"], x["id"]), reverse=True)

    readable = [s for s in sources if s["sessions"] or s["usageRows"]]
    if not readable:
        return {"ok": False, "error": "会话数据库读取失败：" + "; ".join(errors[:2]),
                "db": sources[0]["path"], "sources": sources, "items": []}
    db_names = " + ".join(s["name"] for s in readable)
    return {
        "ok": True,
        "db": readable[0]["path"],
        "dbList": [s["path"] for s in readable],
        "sources": readable,
        "sessions": len(merged),
        "usageRows": sum(1 for i in items if i["used"] > 0),
        "rawUsageRows": sum(s["usageRows"] for s in readable),
        "counts": counts,
        "contextUsed": ctx_total,
        "byModel": sorted([{"model": k, "used": v} for k, v in by_model.items()],
                          key=lambda x: -x["used"]),
        "byDate": [{"date": k, "used": v} for k, v in sorted(by_date.items())],
        "items": items[:300],
        "partialErrors": errors,
        "note": ("汇总 %d 个会话库的会话记录，按会话 ID 去重、按日期倒序排列。"
                 "这里的数值是会话的上下文窗口占用量，用于了解历史会话规模，"
                 "并非 Token 消耗，不计入上方的消耗总量。") % (len(readable),),
    }


# --------------------------------------------------------------------------
# 开机自启（注册表）
# --------------------------------------------------------------------------
def get_autostart():
    if not HAS_WINREG:
        return False
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run")
        winreg.QueryValueEx(key, APP_NAME)
        return True
    except Exception:
        return False


def set_autostart(enable):
    if not HAS_WINREG:
        return False
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_SET_VALUE)
        if enable:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ,
                              '"' + os.path.abspath(sys.executable) + '"')
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# 数据层：扫描日志，计算真实 token 消耗
# --------------------------------------------------------------------------
# 时间戳的月/日可能是 1 位（如 2026/12/4）也可能是 2 位（如 2026/11/30），
# 用 \d{1,2} 兼容两种格式，构造日期时统一补零保证 YYYY-MM-DD 定长可排序。
TS_RE = re.compile(r"^\[(\d{4})/(\d{1,2})/(\d{1,2}) (\d{2}):(\d{2}):(\d{2})")
WS_RE = re.compile(r"^Workspace Path:\s*(.+?)\s*$")
TOK_RE = re.compile(r'"prompt_tokens"\s*:\s*"(\d+)"')
COMP_RE = re.compile(r'"completion_tokens"\s*:\s*"(\d+)"')
TOT_RE = re.compile(r'"total_tokens"\s*:\s*"(\d+)"')
MODEL_RE = re.compile(r'"model"\s*:\s*"([^"]+)"')
CONV_RE = re.compile(r'"conversation_id"\s*:\s*"([^"]+)"')

# CodeBuddy IDE 日志格式：usage:{"inputTokens":N,"outputTokens":N,"totalTokens":N,...}
# 数据位于 %LOCALAPPDATA%\CodeBuddyExtension\Logs\CodeBuddyIDE\<日期>\<工作空间>__<会话>.log
# 同一毫秒同一数值会在 BaseAgent:craft 与 AgentReporter 各记一次，需按 (毫秒+数值) 去重。
CB_TS_RE = re.compile(r"^\[(\d{4})/(\d{1,2})/(\d{1,2}) (\d{2}):(\d{2}):(\d{2})\.(\d{3})\]")
CB_INPUT_RE = re.compile(r'"inputTokens"\s*:\s*(\d+)')
CB_OUTPUT_RE = re.compile(r'"outputTokens"\s*:\s*(\d+)')
CB_TOTAL_RE = re.compile(r'"totalTokens"\s*:\s*(\d+)')
CB_CACHE_RE = re.compile(r'"cachedReadTokens"\s*:\s*(\d+)')
CB_MODEL_RE = re.compile(r"modelId=([A-Za-z0-9.\-_]+)")
CB_CONV_RE = re.compile(r"conversation(?:Id)?=([0-9a-f\-]{12,})", re.I)
# 会话明细里同一模型的两种写法（hy4-flash / hy4flash）归并成同一个名字
CB_SESS_MODEL_ALIAS = {"hy4-flash": "hy4flash", "hy4-flash-free": "hy4flash-free"}

SIZE_BUCKETS = [
    (0, 1000, "＜1K"), (1000, 5000, "1K-5K"), (5000, 10000, "5K-10K"),
    (10000, 50000, "10K-50K"), (50000, 100000, "50K-100K"),
    (100000, 200000, "100K-200K"), (200000, 10**12, "≥200K"),
]


def short_workspace(path):
    if not path:
        return "unknown"
    p = path.strip().rstrip("\\/")
    return os.path.basename(p) or p


def bucket_of(total):
    for lo, hi, label in SIZE_BUCKETS:
        if lo <= total < hi:
            return label
    return SIZE_BUCKETS[-1][2]


def _empty_file_data():
    return {
        "input": 0, "output": 0, "total": 0, "requests": 0, "cached": 0,
        "by_date_input": {}, "by_date_output": {}, "by_date_total": {},
        "by_date_requests": {}, "by_date_model": {}, "by_date_workspace": {},
        "by_date_hour": {}, "by_date_conv": {}, "by_date_size": {},
        "by_date_cached": {},
        # 交叉维度明细：date -> 工作空间 -> 模型 -> {t:总量, i:输入, o:输出, c:缓存读, r:请求数, h:{小时:总量}}
        # 供「点击工作空间 / 模型 -> 其余图表与 KPI 联动」做服务端筛选聚合
        "by_date_cell": {},
        # 口径：request=逐请求（WorkBuddy），step/turn/run 见 CodeBuddy 解析器
        "granularity": "request",
    }


def _cell_add(d, date, ws, model, hour, total, inp, out, cached, requests=1):
    """向文件级交叉维度明细累加一条记录（工作空间 × 模型 × 小时）。"""
    day = d["by_date_cell"].setdefault(date, {})
    wm = day.setdefault(ws, {})
    c = wm.get(model)
    if c is None:
        c = {"t": 0, "i": 0, "o": 0, "c": 0, "r": 0, "h": {}}
        wm[model] = c
    c["t"] += int(total); c["i"] += int(inp); c["o"] += int(out)
    c["c"] += int(cached); c["r"] += int(requests)
    hk = str(int(hour))
    c["h"][hk] = c["h"].get(hk, 0) + int(total)


CB_GRAN_LABEL = {"step": "逐步骤", "turn": "逐轮", "run": "逐次运行",
                 "request": "逐请求"}


def _turn_snapshot_to_deltas(rows):
    """turn 记录是「会话累计快照」而非单轮增量：同一 conversation 的 totalTokens
    单调递增（12-11 一天 20 条从 6507 万涨到 3.09 亿）。直接求和等于把同一次
    会话重复累加十几遍，所以按会话排序后取相邻差分，只保留每轮真实新增。
    计数回退（换会话/计数重置）时，把回退后的值整段算作新增。"""
    by_conv = {}
    for r in rows:
        by_conv.setdefault(r[7], []).append(r)
    out = []
    for conv, rs in by_conv.items():
        rs.sort(key=lambda x: x[8])
        pi = po = pt = pc = 0
        for date, hour, inp, out_, tot, cch, model, _c, ts in rs:
            di = inp - pi if inp >= pi else inp
            do = out_ - po if out_ >= po else out_
            dt = tot - pt if tot >= pt else tot
            dc = cch - pc if cch >= pc else cch
            pi, po, pt, pc = inp, out_, tot, cch
            if dt <= 0 and di <= 0:
                continue
            out.append((date, hour, max(di, 0), max(do, 0), max(dt, 0),
                        max(dc, 0), model, conv, ts))
    return out


def _scan_codebuddy_log(path, d):
    """解析 CodeBuddy IDE 的 usage:{inputTokens,outputTokens,totalTokens,cachedReadTokens}。

    三条口径规则：
      · 粒度去重：step / turn / run 是包含关系，同一文件只取最细的一档
        （有 step 用 step，否则 turn，最后退到 run），避免重复相加；
      · turn 是会话累计快照，按会话取差分（见 _turn_snapshot_to_deltas），不求和；
      · totalTokens 中的 cachedReadTokens 是命中缓存的上下文重读，占比可达 99%
        （12-11 的 3.09 亿里 3.07 亿是缓存），统计口径一律剔除缓存、只算真实新增，
        缓存量单独记在 d["cached"] 里备查。
    """
    buckets = {"step": [], "turn": [], "run": []}
    seen = set()  # 文件内去重：同一调用的双记录毫秒与数值完全相同
    # 文件名前缀（Wgateway__xxx.log）是通道名，不是工作空间，不能拿来当归属
    ws = "未标注（CodeBuddy）"
    cur_model = "unknown"
    cur_conv = "unknown"
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                mm = CB_MODEL_RE.search(line)
                if mm:
                    cur_model = mm.group(1).strip() or "unknown"
                mc = CB_CONV_RE.search(line)
                if mc:
                    cur_conv = mc.group(1)
                if '"inputTokens"' not in line:
                    continue
                ii = CB_INPUT_RE.search(line)
                oi = CB_OUTPUT_RE.search(line)
                ti = CB_TOTAL_RE.search(line)
                if not (ii and oi and ti):
                    continue
                ts = CB_TS_RE.match(line)
                if not ts:
                    continue
                if '"sessionUpdate"' in line:
                    kind = "turn"
                elif "Agent execution successful" in line:
                    kind = "run"
                else:
                    kind = "step"
                ccr = CB_CACHE_RE.search(line)
                cch = int(ccr.group(1)) if ccr else 0
                key = (kind,) + ts.groups() + (ii.group(1), oi.group(1),
                                               ti.group(1), cch)
                if key in seen:
                    continue
                seen.add(key)
                y, mo, da, hh = ts.group(1), ts.group(2), ts.group(3), ts.group(4)
                buckets[kind].append((
                    f"{y}-{int(mo):02d}-{int(da):02d}",  # 补零：12/4 -> 2026-12-04
                    int(hh), int(ii.group(1)), int(oi.group(1)), int(ti.group(1)),
                    cch, cur_model, cur_conv,
                    tuple(int(x) for x in ts.groups())))
    except Exception:
        pass
    gran = ("step" if buckets["step"]
            else "turn" if buckets["turn"]
            else "run" if buckets["run"] else "none")
    d["granularity"] = gran
    rows = buckets.get(gran, [])
    if gran == "turn":
        rows = _turn_snapshot_to_deltas(rows)
    for date, hour, inp, out, tot, cch, model, conv, _ts in rows:
        net_in = max(inp - cch, 0)
        net_tot = max(tot - cch, 0)
        if net_tot <= 0 and net_in <= 0:
            continue
        d["cached"] += cch
        d["by_date_cached"][date] = d["by_date_cached"].get(date, 0) + cch
        d["input"] += net_in; d["output"] += out; d["total"] += net_tot
        d["requests"] += 1
        d["by_date_input"][date] = d["by_date_input"].get(date, 0) + net_in
        d["by_date_output"][date] = d["by_date_output"].get(date, 0) + out
        d["by_date_total"][date] = d["by_date_total"].get(date, 0) + net_tot
        d["by_date_requests"][date] = d["by_date_requests"].get(date, 0) + 1
        dm = d["by_date_model"].setdefault(date, {})
        dm[model] = dm.get(model, 0) + net_tot
        dw = d["by_date_workspace"].setdefault(date, {})
        dw[ws] = dw.get(ws, 0) + net_tot
        dh = d["by_date_hour"].setdefault(date, {})
        dh[hour] = dh.get(hour, 0) + net_tot
        bk = bucket_of(net_tot)
        ds = d["by_date_size"].setdefault(date, {})
        ds[bk] = ds.get(bk, 0) + 1
        dc = d["by_date_conv"].setdefault(date, {})
        e = dc.get(conv)
        if e is None:
            e = {"total": 0, "requests": 0, "model": model, "workspace": ws}
            dc[conv] = e
        e["total"] += net_tot; e["requests"] += 1
        e["model"] = model; e["workspace"] = ws
        _cell_add(d, date, ws, model, hour, net_tot, net_in, out, cch)
    return d


def _looks_like_codebuddy(path):
    """按路径特征判定 CodeBuddy IDE 日志：位于 CodeBuddyExtension/Logs/CodeBuddyIDE 下。
    这类日志往往很大（数十 MB），token 行散布全文，不能只看文件开头。"""
    p = path.replace("\\", "/").lower()
    return ("codebuddyextension/logs/codebuddyide/" in p)


def _looks_like_codebuddy_session(path):
    """CodeBuddy 会话明细 jsonl：~/.codebuddy/projects/<项目>/<会话>.jsonl"""
    p = path.replace("\\", "/").lower()
    return p.endswith(".jsonl") and ("/.codebuddy/projects/" in p)


def _cb_session_conv(path):
    """会话 id：子代理文件归到父会话（.../<父会话>/subagents/agent-xxx.jsonl）。"""
    parts = os.path.normpath(path).split(os.sep)
    for i, seg in enumerate(parts):
        if seg.lower() == "subagents" and i >= 1:
            return parts[i - 1]
    return os.path.splitext(parts[-1])[0]


def _scan_codebuddy_session(path, d):
    """解析 CodeBuddy 逐请求用量（~/.codebuddy/projects/**/*.jsonl）。

    新版 CodeBuddy（CN 客户端 / IDE / 终端）每次模型调用把用量写进会话明细：
    providerData.rawUsage = prompt_tokens / completion_tokens / total_tokens /
    prompt_cache_hit_tokens / prompt_cache_miss_tokens，模型在 providerData.model，
    工作空间在顶层 cwd。它是逐请求明细（不是累计快照），也是 12-22 之后唯一
    还在更新的 CodeBuddy 用量来源（旧的 CodeBuddyIDE\\*.log 已不再写 token 行）。
    口径与 CodeBuddy 界面显示的 Tokens 一致：total_tokens = prompt_tokens(含缓存
    读) + completion_tokens，即含缓存读；缓存命中量另记 d["cached"] 备查，
    不再从总量里扣除（12-24 核对：界面按条汇总与明细 total_tokens 合计逐位相等）。
    """
    d["granularity"] = "request"
    conv = _cb_session_conv(path)
    seen = set()  # 文件内去重：同一调用的 (id, messageId, 时间戳) 唯一
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if '"rawUsage"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                pd = o.get("providerData") or {}
                ru = pd.get("rawUsage")
                if not isinstance(ru, dict):
                    continue
                ts = o.get("timestamp")
                if not ts:
                    continue
                key = (o.get("id"), pd.get("messageId"), ts)
                if key in seen:
                    continue
                seen.add(key)
                dt = datetime.datetime.fromtimestamp(int(ts) / 1000.0)
                date = dt.strftime("%Y-%m-%d"); hour = dt.hour
                model = (pd.get("model") or "unknown").strip() or "unknown"
                model = CB_SESS_MODEL_ALIAS.get(model.lower(), model)
                ws = short_workspace(o.get("cwd") or "")
                if ws == "unknown":
                    ws = "未标注（CodeBuddy）"
                tot = int(ru.get("total_tokens") or 0)
                inp = int(ru.get("prompt_tokens") or 0)
                out = int(ru.get("completion_tokens") or 0)
                hit = int(ru.get("prompt_cache_hit_tokens") or 0)
                if tot <= 0:
                    tot = inp + out
                if tot <= 0:
                    continue
                d["cached"] += hit
                d["by_date_cached"][date] = d["by_date_cached"].get(date, 0) + hit
                d["input"] += inp; d["output"] += out; d["total"] += tot
                d["requests"] += 1
                d["by_date_input"][date] = d["by_date_input"].get(date, 0) + inp
                d["by_date_output"][date] = d["by_date_output"].get(date, 0) + out
                d["by_date_total"][date] = d["by_date_total"].get(date, 0) + tot
                d["by_date_requests"][date] = d["by_date_requests"].get(date, 0) + 1
                dm = d["by_date_model"].setdefault(date, {})
                dm[model] = dm.get(model, 0) + tot
                dw = d["by_date_workspace"].setdefault(date, {})
                dw[ws] = dw.get(ws, 0) + tot
                dh = d["by_date_hour"].setdefault(date, {})
                dh[hour] = dh.get(hour, 0) + tot
                bk = bucket_of(tot)
                ds = d["by_date_size"].setdefault(date, {})
                ds[bk] = ds.get(bk, 0) + 1
                dc = d["by_date_conv"].setdefault(date, {})
                e = dc.get(conv)
                if e is None:
                    e = {"total": 0, "requests": 0, "model": model, "workspace": ws}
                    dc[conv] = e
                e["total"] += tot; e["requests"] += 1
                e["model"] = model; e["workspace"] = ws
                _cell_add(d, date, ws, model, hour, tot, inp, out, hit)
    except Exception:
        pass
    return d


def scan_log_file(path):
    d = _empty_file_data()
    if path.lower().endswith(".jsonl") and _looks_like_codebuddy_session(path):
        return _scan_codebuddy_session(path, d)
    if _looks_like_codebuddy(path):
        return _scan_codebuddy_log(path, d)
    ws = "unknown"
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = WS_RE.match(line)
                if m:
                    ws = short_workspace(m.group(1))
                    continue
                if not (('"prompt_tokens"' in line) and TOK_RE.search(line)):
                    continue
                pm = TOK_RE.search(line)
                cm = COMP_RE.search(line)
                tm = TOT_RE.search(line)
                if not (pm and cm and tm):
                    continue
                inp = int(pm.group(1)); out = int(cm.group(1)); tot = int(tm.group(1))
                d["input"] += inp; d["output"] += out; d["total"] += tot
                d["requests"] += 1
                mm = MODEL_RE.search(line)
                model = (mm.group(1) if mm else "unknown").strip()
                ts = TS_RE.match(line)
                date = None; hour = 0
                if ts:
                    y, mo, da, hh, mi, se = ts.groups()
                    date = f"{y}-{int(mo):02d}-{int(da):02d}"  # 补零：12/4 -> 2026-12-04
                    hour = int(hh)
                if date:
                    d["by_date_input"][date] = d["by_date_input"].get(date, 0) + inp
                    d["by_date_output"][date] = d["by_date_output"].get(date, 0) + out
                    d["by_date_total"][date] = d["by_date_total"].get(date, 0) + tot
                    d["by_date_requests"][date] = d["by_date_requests"].get(date, 0) + 1
                    dm = d["by_date_model"].setdefault(date, {})
                    dm[model] = dm.get(model, 0) + tot
                    dw = d["by_date_workspace"].setdefault(date, {})
                    dw[ws] = dw.get(ws, 0) + tot
                    dh = d["by_date_hour"].setdefault(date, {})
                    dh[hour] = dh.get(hour, 0) + tot
                    bk = bucket_of(tot)
                    ds = d["by_date_size"].setdefault(date, {})
                    ds[bk] = ds.get(bk, 0) + 1
                    cm2 = CONV_RE.search(line)
                    if cm2:
                        cid = cm2.group(1)
                        dc = d["by_date_conv"].setdefault(date, {})
                        e = dc.get(cid)
                        if e is None:
                            e = {"total": 0, "requests": 0, "model": model, "workspace": ws}
                            dc[cid] = e
                        e["total"] += tot; e["requests"] += 1
                        e["model"] = model; e["workspace"] = ws
                    _cell_add(d, date, ws, model, hour, tot, inp, out, 0)
    except Exception:
        pass
    return d


def _merge_date_dict(target, src):
    for k, v in src.items():
        target[k] = target.get(k, 0) + v


def _merge_nested(target, src):
    for date, inner in src.items():
        ti = target.setdefault(date, {})
        for k, v in inner.items():
            ti[k] = ti.get(k, 0) + v


def _merge_conv(target, src):
    for date, convs in src.items():
        ti = target.setdefault(date, {})
        for cid, e in convs.items():
            g = ti.get(cid)
            if g is None:
                ti[cid] = {"total": e["total"], "requests": e["requests"],
                           "model": e["model"], "workspace": e["workspace"]}
            else:
                g["total"] += e["total"]; g["requests"] += e["requests"]
                g["model"] = e["model"]; g["workspace"] = e["workspace"]


def _merge_cells(target, src):
    """合并 by_date_cell：date -> 工作空间 -> 模型 -> {t,i,o,c,r,h}。"""
    for date, day in src.items():
        td = target.setdefault(date, {})
        for ws, wm in day.items():
            tw = td.setdefault(ws, {})
            for m, c in wm.items():
                g = tw.get(m)
                if g is None:
                    g = {"t": 0, "i": 0, "o": 0, "c": 0, "r": 0, "h": {}}
                    tw[m] = g
                for k in ("t", "i", "o", "c", "r"):
                    g[k] += int(c.get(k, 0))
                th = g["h"]; ch = c.get("h") or {}
                for h, v in ch.items():
                    th[h] = th.get(h, 0) + int(v)


def merge_file_into(global_d, fd):
    global_d["input"] += fd["input"]
    global_d["output"] += fd["output"]
    global_d["total"] += fd["total"]
    global_d["requests"] += fd["requests"]
    global_d["cached"] = global_d.get("cached", 0) + fd.get("cached", 0)
    _merge_date_dict(global_d["by_date_input"], fd["by_date_input"])
    _merge_date_dict(global_d["by_date_output"], fd["by_date_output"])
    _merge_date_dict(global_d["by_date_total"], fd["by_date_total"])
    _merge_date_dict(global_d["by_date_requests"], fd["by_date_requests"])
    _merge_nested(global_d["by_date_model"], fd["by_date_model"])
    _merge_nested(global_d["by_date_workspace"], fd["by_date_workspace"])
    _merge_nested(global_d["by_date_hour"], fd["by_date_hour"])
    _merge_nested(global_d["by_date_size"], fd["by_date_size"])
    _merge_conv(global_d["by_date_conv"], fd["by_date_conv"])
    _merge_date_dict(global_d["by_date_cached"], fd.get("by_date_cached", {}))
    _merge_cells(global_d["by_date_cell"], fd.get("by_date_cell") or {})


def _alloc_int(total, weights):
    """按权重把整数 total 分摊到各 key，和恰好等于 total（最大余数法）。"""
    out = {k: 0 for k in weights}
    total = int(total)
    if total <= 0:
        return out
    ks = [k for k, w in weights.items() if w > 0]
    s = sum(weights[k] for k in ks)
    if not ks or s <= 0:
        return out
    raw = {k: weights[k] / s * total for k in ks}
    for k in ks:
        out[k] = int(raw[k])
    rem = total - sum(out[k] for k in ks)
    for k in sorted(ks, key=lambda k: raw[k] - out[k], reverse=True)[:rem]:
        out[k] += 1
    return out


def _synth_cells(d):
    """旧版归档数据没有 by_date_cell 时，用已有字段重建「日期→工作空间→模型」交叉明细。

    已删除的旧主源日志无法重扫，只能在已有汇总上分配：
    - 行和（当日各工作空间总量）取自 by_date_workspace，列和（当日各模型总量）取自
      by_date_model，都是精确值；初值取自会话级证据 by_date_conv（会话记录的
      工作空间/模型/总量），用迭代比例拟合（IPF）把矩阵调平，取整时同时守住行和
      与列和。因此按工作空间或按模型单独筛选时结果与未筛选口径完全一致；只有
      「工作空间×模型」同时筛选时是分配值（近似）。
    - 当日输入/输出/缓存读/请求数按各格总量占比分摊；小时分布按格内总量摊回
      当日小时分布，保证每格小时之和等于该格总量。总量、请求总数精确。
    """
    dm = d.get("by_date_model") or {}
    dw = d.get("by_date_workspace") or {}
    dcv = d.get("by_date_conv") or {}
    di = d.get("by_date_input") or {}
    do = d.get("by_date_output") or {}
    dc = d.get("by_date_cached") or {}
    dh = d.get("by_date_hour") or {}
    dr = d.get("by_date_requests") or {}
    cells = {}
    for date in sorted(set(dm) | set(dw)):
        rows = {w: int(v) for w, v in (dw.get(date) or {}).items() if int(v) > 0}
        cols = {m: int(v) for m, v in (dm.get(date) or {}).items() if int(v) > 0}
        if not rows or not cols:
            continue
        # 初值：会话级证据 + 极小平滑项（防止零初始行/列在 IPF 里永远为 0）
        x = {}
        day_total = sum(rows.values())
        for w in rows:
            for m in cols:
                x[(w, m)] = rows[w] * cols[m] / float(day_total) * 1e-9
        for e in (dcv.get(date) or {}).values():
            w = e.get("workspace") or "unknown"
            m = e.get("model") or "unknown"
            t = int(e.get("total") or 0)
            if t > 0 and w in rows and m in cols:
                x[(w, m)] = x[(w, m)] + t
        # IPF：交替缩放，使行和 = rows、列和 = cols
        for _ in range(40):
            for w in rows:
                s = sum(x[(w, m)] for m in cols)
                if s > 0:
                    f = rows[w] / s
                    for m in cols:
                        x[(w, m)] *= f
            for m in cols:
                s = sum(x[(w, m)] for w in rows)
                if s > 0:
                    f = cols[m] / s
                    for w in rows:
                        x[(w, m)] *= f
        # 取整：先下取整，余数先按分数余量从大到小补，再按行列余量配平，守住行和与列和
        base = {(w, m): int(x[(w, m)]) for w in rows for m in cols}
        row_rem = {w: rows[w] - sum(base[(w, m)] for m in cols) for w in rows}
        col_rem = {m: cols[m] - sum(base[(w, m)] for w in rows) for m in cols}
        for (w, m) in sorted(base, key=lambda k: x[k] - base[k], reverse=True):
            add = min(row_rem[w], col_rem[m])
            if add > 0:
                base[(w, m)] += add
                row_rem[w] -= add
                col_rem[m] -= add
        for w in rows:
            for m in cols:
                add = min(row_rem[w], col_rem[m])
                if add > 0:
                    base[(w, m)] += add
                    row_rem[w] -= add
                    col_rem[m] -= add
        keys = [(w, m) for w in rows for m in cols if base[(w, m)] > 0]
        if not keys:
            continue
        weights = {k: base[k] for k in keys}
        req_a = _alloc_int(dr.get(date, 0), weights)
        in_a = _alloc_int(di.get(date, 0), weights)
        out_a = _alloc_int(do.get(date, 0), weights)
        ch_a = _alloc_int(dc.get(date, 0), weights)
        dhours = {}
        for h, v in (dh.get(date) or {}).items():
            v = int(v)
            if v > 0:
                dhours[str(int(h))] = v
        day = {}
        for (w, m) in keys:
            c = {"t": base[(w, m)], "i": in_a.get((w, m), 0), "o": out_a.get((w, m), 0),
                 "c": ch_a.get((w, m), 0), "r": req_a.get((w, m), 0), "h": {}}
            if dhours:
                c["h"] = {h: v for h, v in _alloc_int(c["t"], dhours).items() if v}
            day.setdefault(w, {})[m] = c
        cells[date] = day
    d["by_date_cell"] = cells
    return d


def _empty_global():
    return {"input": 0, "output": 0, "total": 0, "requests": 0, "cached": 0,
            "by_date_input": {}, "by_date_output": {}, "by_date_total": {},
            "by_date_requests": {}, "by_date_model": {}, "by_date_workspace": {},
            "by_date_hour": {}, "by_date_conv": {}, "by_date_size": {},
            "by_date_cached": {}, "by_date_cell": {}}


# --------------------------------------------------------------------------
# 文件级归档：WorkBuddy 只保留最近几天的 logs，这里把每次扫描结果按
# 「绝对路径 + mtime + size」落进 sqlite。日志被轮转删除后，仍能从归档里
# 取回这批文件的统计结果继续参与合并，避免历史数据一到保留期就彻底消失。
# --------------------------------------------------------------------------
ARCHIVE_DB = "files_archive.db"
# 归档数据版本：解析口径变化（如 CodeBuddy 累计改差分、剔除缓存）时递增，
# 旧版本行不再参与合并，避免历史错误口径被长期固化。主源（WorkBuddy）
# 解析口径未变，其历史归档仍然有效。
ARCHIVE_VER = 2


def _archive_conn():
    con = sqlite3.connect(os.path.join(config_dir(), ARCHIVE_DB), timeout=5)
    con.execute("""create table if not exists files(
        path text primary key, source text, mtime integer, size integer,
        last_seen integer, data text, ver integer default 1)""")
    try:                        # 老库补列
        con.execute("alter table files add column ver integer default 1")
    except Exception:
        pass
    return con


def archive_upsert(entries):
    """entries = [(path, source, mtime, size, data)]；只存有 token 记录的文件。"""
    rows = [(p, s, mt, sz, int(time.time()),
             json.dumps(d, ensure_ascii=False), ARCHIVE_VER)
            for p, s, mt, sz, d in entries if d and d.get("requests")]
    if not rows:
        return 0
    con = _archive_conn()
    try:
        con.executemany(
            "insert into files(path,source,mtime,size,last_seen,data,ver) "
            "values(?,?,?,?,?,?,?) on conflict(path) do update set "
            "source=excluded.source, mtime=excluded.mtime, size=excluded.size, "
            "last_seen=excluded.last_seen, data=excluded.data, ver=excluded.ver",
            rows)
        con.commit()
    finally:
        con.close()
    return len(rows)


def archive_load(srcs):
    """取出磁盘上已不存在、但路径仍属于启用数据源目录的归档文件。"""
    out = []
    try:
        con = _archive_conn()
    except Exception:
        return out
    try:
        dirs = [(s["id"], os.path.normcase(os.path.abspath(s["dir"]))) for s in srcs]
        for path, data in con.execute(
                "select path,data from files where source='main' or ver>=?",
                (ARCHIVE_VER,)):
            try:
                if os.path.exists(path):
                    continue        # 文件还在，用实时扫描结果，避免双算
            except Exception:
                continue
            ncap = os.path.normcase(path)
            owner = next((i for i, d in dirs
                          if ncap == d or ncap.startswith(d + os.sep)), None)
            if not owner:
                continue            # 数据源目录已换掉，旧归档不再参与
            try:
                d = json.loads(data)
            except Exception:
                continue
            # 防御：只接受完整的文件级统计结构，历史脏行直接跳过
            if not isinstance(d, dict) or "by_date_total" not in d:
                continue
            # 旧版归档缺少交叉维度明细：当场合成（总量/请求精确，输入输出与小时按占比分摊）
            if "by_date_cell" not in d:
                try:
                    _synth_cells(d)
                except Exception:
                    pass
            out.append((path, owner, d))
    except Exception:
        pass
    finally:
        try:
            con.close()
        except Exception:
            pass
    return out


def archive_count():
    try:
        con = _archive_conn()
    except Exception:
        return 0
    try:
        return con.execute("select count(*) from files").fetchone()[0]
    except Exception:
        return 0
    finally:
        try:
            con.close()
        except Exception:
            pass


def build_global_data(force=False, logs_dir=None, only_source=None):
    """扫描主源 + 启用的附加源（带按文件 mtime 增量缓存）并合并。
    返回 (global_d, 文件数, 主源目录, per_source)。同一绝对路径只计一次，
    且附加源目录即使位于主源之下也归附加源所有，避免重复统计或停用无效。"""
    all_srcs = source_list()
    if logs_dir:
        all_srcs[0]["dir"] = os.path.abspath(logs_dir)
    if only_source:
        srcs = [s for s in all_srcs if s["id"] == only_source]
    else:
        srcs = [s for s in all_srcs if s["enabled"]]
    enabled_ids = {s["id"] for s in srcs}
    main_dir = all_srcs[0]["dir"]
    extra_dirs = [(s["id"], os.path.normcase(os.path.abspath(s["dir"])))
                  for s in all_srcs if not s["primary"]]

    cache_path = os.path.join(config_dir(), "usage_cache.json")
    # 缓存版本号：解析器逻辑变化（如时间戳正则支持一位数月日、
    # CodeBuddy 按 step/turn/run 去重、会话明细口径改为含缓存读与 CodeBuddy
    # 界面 Tokens 对齐、新增交叉维度 by_date_cell 支持联动筛选）时递增，
    # 让旧缓存整体失效强制重扫，避免旧数字一直被复用。
    CACHE_VER = 6
    mtimes = {}; cached_files = {}
    if not force and os.path.exists(cache_path):
        try:
            cc = json.load(open(cache_path, "r", encoding="utf-8"))
            if cc.get("ver", 1) == CACHE_VER:
                mtimes = cc.get("mtimes", {}); cached_files = cc.get("files", {})
        except Exception:
            mtimes, cached_files = {}, {}

    file_source = {}
    for s in srcs:
        candidates = glob.glob(os.path.join(s["dir"], "**", "*.log"), recursive=True)
        if not s["primary"]:
            # 附加源也收 CodeBuddy 会话明细 jsonl（逐请求用量）
            candidates += [p for p in glob.glob(
                os.path.join(s["dir"], "**", "*.jsonl"), recursive=True)
                if _looks_like_codebuddy_session(p)]
        for fp in candidates:
            ap = os.path.abspath(fp)
            if s["primary"]:
                ncap = os.path.normcase(ap)
                owner = next((sid for sid, d in extra_dirs
                              if ncap.startswith(d + os.sep)), None)
                if owner:
                    if owner in enabled_ids:
                        file_source[ap] = owner
                    continue          # 归附加源管；未启用则整体排除
            file_source[ap] = s["id"]

    new_files = {}; changed = False; scanned = []
    for ap, sid in file_source.items():
        try:
            st = os.stat(ap)
            mt = int(st.st_mtime)
            sz = st.st_size
        except Exception:
            continue
        ent = cached_files.get(ap)
        # 同时校验 mtime 和文件大小：日志实时追加时，Windows mtime 精度可能漏检，
        # 但文件 size 一定变化，用 size 兜底避免长期运行后数据僵死。
        if (ent and mtimes.get(ap) == mt
                and ent.get("size") == sz
                and (ent.get("source") or "main") == sid):
            new_files[ap] = ent
        else:
            new_files[ap] = {"mtime": mt, "size": sz,
                             "data": scan_log_file(ap), "source": sid}
            changed = True
            scanned.append((ap, sid, mt, sz, new_files[ap]["data"]))
    if changed or force:
        try:
            json.dump({"ver": CACHE_VER,
                       "mtimes": {k: v["mtime"] for k, v in new_files.items()},
                       "files": new_files},
                      open(cache_path, "w", encoding="utf-8"))
        except Exception:
            pass
    # 归档：本轮扫到的文件写库（归档库为空时全量补写），
    # 再把「磁盘上已消失但归档过」的文件补进合并
    try:
        pending = scanned
        if archive_count() == 0:          # 首次启用归档：全量补写一次
            pending = [(ap, e.get("source") or "main", e["mtime"], e["size"],
                        e["data"]) for ap, e in new_files.items()]
        archive_upsert(pending)
    except Exception:
        pass
    try:
        retired = archive_load(srcs)
    except Exception:
        retired = []

    global_d = _empty_global(); per_source = {}
    entries = [(ap, e.get("source") or "main", e["data"], False)
               for ap, e in new_files.items()]
    entries += [(ap, sid, d, True) for ap, sid, d in retired]
    n_archived = 0
    for ap, sid, data, is_arch in entries:
        if only_source and sid != only_source:
            continue
        merge_file_into(global_d, data)
        info = per_source.setdefault(sid, {"d": _empty_global(), "files": 0,
                                           "gran": {}, "records": 0,
                                           "archived": 0})
        merge_file_into(info["d"], data)
        info["files"] += 1
        info["records"] += data.get("requests", 0)
        if is_arch:
            info["archived"] += 1
            n_archived += 1
        g = data.get("granularity") or "request"
        if g != "none":                     # 无记录的文件不参与口径判定
            info["gran"][g] = info["gran"].get(g, 0) + 1
    return global_d, len(new_files), main_dir, per_source, n_archived


def _date_minus(datestr, days):
    y, mo, da = datestr.split("-")
    dt = datetime.date(int(y), int(mo), int(da)) - datetime.timedelta(days=days)
    return dt.strftime("%Y-%m-%d")


def _agg_cells(d, dates, ws=None, model=None):
    """按 (工作空间, 模型) 从交叉明细 by_date_cell 聚合（参数为 None 表示该维度不过滤）。
    仅用于「点击工作空间 / 模型」后的筛选视图；未筛选时仍走 compute_usage 原有快路径，保证数字零变化。"""
    inp = out = tot = req = cch = 0
    by_model = {}; by_ws = {}; by_hour = [0] * 24
    by_date = {}; by_date_model = {}
    by_date_input = {}; by_date_output = {}; by_date_cached = {}; by_date_requests = {}
    convs = {}
    cells = d.get("by_date_cell") or {}
    date_set = set(dates)
    for day, wm in cells.items():
        if day not in date_set:
            continue
        day_tot = 0
        for w, mm in wm.items():
            if ws and w != ws:
                continue
            for m, c in mm.items():
                if model and m != model:
                    continue
                ct = int(c.get("t", 0)); ci = int(c.get("i", 0)); co = int(c.get("o", 0))
                cc = int(c.get("c", 0)); cr = int(c.get("r", 0))
                tot += ct; inp += ci; out += co; cch += cc; req += cr
                by_model[m] = by_model.get(m, 0) + ct
                by_ws[w] = by_ws.get(w, 0) + ct
                for h, v in (c.get("h") or {}).items():
                    by_hour[int(h)] += int(v)
                day_tot += ct
                dmi = by_date_model.setdefault(day, {})
                dmi[m] = dmi.get(m, 0) + ct
                by_date_input[day] = by_date_input.get(day, 0) + ci
                by_date_output[day] = by_date_output.get(day, 0) + co
                by_date_cached[day] = by_date_cached.get(day, 0) + cc
                by_date_requests[day] = by_date_requests.get(day, 0) + cr
        if day_tot:
            by_date[day] = by_date.get(day, 0) + day_tot
    for day, cv in (d.get("by_date_conv") or {}).items():
        if day not in date_set:
            continue
        for cid, e in cv.items():
            if ws and e.get("workspace") != ws:
                continue
            if model and e.get("model") != model:
                continue
            g = convs.get(cid)
            if g is None:
                convs[cid] = {"total": e.get("total", 0), "requests": e.get("requests", 0),
                              "model": e.get("model", ""), "workspace": e.get("workspace", ""),
                              "date": day}
            else:
                g["total"] += e.get("total", 0); g["requests"] += e.get("requests", 0)
                if day > g["date"]:
                    g["date"] = day
    return {"input": inp, "output": out, "total": tot, "requests": req, "cached": cch,
            "by_model": by_model, "by_ws": by_ws, "by_hour": by_hour,
            "by_date": by_date, "by_date_model": by_date_model,
            "by_date_input": by_date_input, "by_date_output": by_date_output,
            "by_date_cached": by_date_cached, "by_date_requests": by_date_requests,
            "by_conv": convs}


def compute_usage(range_days=0, force=False, logs_dir=None, source_filter=None,
                  ws=None, model=None):
    """基于全局嵌套数据，按时间范围 / 数据源 / 工作空间 / 模型过滤并聚合。线程安全由调用方保证。"""
    sf = None if (not source_filter or source_filter == "all") else source_filter
    ws = (ws or "").strip() or None
    model = (model or "").strip() or None
    # 防御：若筛选的源已被移除/停用，回退到「全部合并」，避免页面显示全空。
    valid_ids = {s["id"] for s in source_list() if s.get("enabled", True)}
    if sf and sf not in valid_ids:
        sf = None
    global_d, log_files, used_dir, per_source, n_archived = build_global_data(
        force=force, logs_dir=logs_dir, only_source=sf)
    dates = sorted(global_d["by_date_total"].keys())
    if range_days and range_days > 0 and dates:
        anchor = max(dates)
        cutoff = _date_minus(anchor, range_days - 1)
        dates = [d for d in dates if d >= cutoff]

    if ws or model:
        # ---- 筛选视图：从交叉明细聚合 ----
        a = _agg_cells(global_d, dates, ws, model)
        input_t, output_t, total_t = a["input"], a["output"], a["total"]
        requests_t, cached_t = a["requests"], a["cached"]
        by_model, by_ws, by_hour, by_conv = a["by_model"], a["by_ws"], a["by_hour"], a["by_conv"]
        by_date_out = a["by_date"]; by_date_model_out = a["by_date_model"]
        active_days = sorted(by_date_out.keys())
        size_hist_out = [{"bucket": b[2], "count": 0} for b in SIZE_BUCKETS]
        # 交叉筛选：本维度不过滤自己，列表保留全部选项供切换 / 取消
        ws_items = _agg_cells(global_d, dates, None, model)["by_ws"] if ws else by_ws
        model_items = _agg_cells(global_d, dates, ws, None)["by_model"] if model else by_model
        models = sorted(by_model.items(), key=lambda x: -x[1])  # 主视图（含全部筛选）的模型数
        workspaces = sorted(ws_items.items(), key=lambda x: -x[1])
        model_facet = sorted(model_items.items(), key=lambda x: -x[1])
    else:
        input_t = output_t = total_t = requests_t = cached_t = 0
        by_model = {}; by_ws = {}; by_hour = [0] * 24
        by_conv = {}; size_hist = {}
        for d in dates:
            input_t += global_d["by_date_input"].get(d, 0)
            output_t += global_d["by_date_output"].get(d, 0)
            total_t += global_d["by_date_total"].get(d, 0)
            requests_t += global_d["by_date_requests"].get(d, 0)
            cached_t += global_d["by_date_cached"].get(d, 0)
            for m, v in global_d["by_date_model"].get(d, {}).items():
                by_model[m] = by_model.get(m, 0) + v
            for w, v in global_d["by_date_workspace"].get(d, {}).items():
                by_ws[w] = by_ws.get(w, 0) + v
            for h, v in global_d["by_date_hour"].get(d, {}).items():
                by_hour[int(h)] += v
            for cid, e in global_d["by_date_conv"].get(d, {}).items():
                g = by_conv.get(cid)
                if g is None:
                    by_conv[cid] = {"total": e["total"], "requests": e["requests"],
                                    "model": e["model"], "workspace": e["workspace"], "date": d}
                else:
                    g["total"] += e["total"]; g["requests"] += e["requests"]
                    if d > g["date"]:
                        g["date"] = d; g["model"] = e["model"]; g["workspace"] = e["workspace"]
            for b, v in global_d["by_date_size"].get(d, {}).items():
                size_hist[b] = size_hist.get(b, 0) + v
        by_date_out = global_d["by_date_total"]; by_date_model_out = global_d["by_date_model"]
        active_days = dates
        models = sorted(by_model.items(), key=lambda x: -x[1])
        workspaces = sorted(by_ws.items(), key=lambda x: -x[1])
        model_facet = models
        size_hist_out = [{"bucket": b[2], "count": size_hist.get(b[2], 0)}
                         for b in SIZE_BUCKETS]

    convs = sorted(by_conv.items(), key=lambda x: -x[1]["total"])[:15]

    # 全局模型顺序（不随筛选变化，用于前端固定配色）
    gm = {}
    for dm in global_d["by_date_model"].values():
        for m, v in dm.items():
            gm[m] = gm.get(m, 0) + v
    model_order = [m for m, _ in sorted(gm.items(), key=lambda x: -x[1])]

    ratio = (input_t / output_t) if output_t else 0
    est_cost = sum(by_model.get(m, 0) / 1_000_000 * PRICING.get(m, 0.5)
                  for m in by_model)

    # 各数据源在当前时间范围内的贡献（合并统计 ≠ 丢失来源信息）
    src_meta = {s["id"]: s for s in source_list()}
    date_set = set(dates)
    by_source = []
    for sid, info in per_source.items():
        gd = info["d"]
        if ws or model:
            fa = _agg_cells(gd, dates, ws, model)
            sds = sorted(fa["by_date"].keys())
            s_total = fa["total"]; s_cached = fa["cached"]; s_requests = fa["requests"]
            s_sessions = len(fa["by_conv"])
        else:
            sds = [d for d in sorted(gd["by_date_total"]) if d in date_set]
            cids = set()
            for d in sds:
                cids.update(gd["by_date_conv"].get(d, {}).keys())
            s_total = sum(gd["by_date_total"].get(d, 0) for d in sds)
            s_cached = sum(gd.get("by_date_cached", {}).get(d, 0) for d in sds)
            s_requests = sum(gd["by_date_requests"].get(d, 0) for d in sds)
            s_sessions = len(cids)
        meta = src_meta.get(sid, {})
        gran = info.get("gran") or {}
        used = [k for k in ("step", "turn", "run", "request") if gran.get(k)]
        if not used:
            metric = "无明细"
        elif len(used) == 1:
            metric = CB_GRAN_LABEL.get(used[0], used[0])
        else:
            metric = "混合(" + "+".join(CB_GRAN_LABEL.get(k, k) for k in used) + ")"
        by_source.append({
            "id": sid, "name": meta.get("name", sid),
            "dir": meta.get("dir", ""), "primary": sid == "main",
            "enabled": bool(meta.get("enabled", True)),
            "logFiles": info["files"], "archivedFiles": info.get("archived", 0),
            "records": info.get("records", 0),
            "metric": metric,
            "total": s_total,
            "cached": s_cached,
            "requests": s_requests,
            "sessions": s_sessions,
            "days": len(sds),
            "dateFrom": sds[0] if sds else "", "dateTo": sds[-1] if sds else "",
        })
    by_source.sort(key=lambda x: (not x["primary"], -x["total"]))

    return {
        "generatedAt": datetime.datetime.now().isoformat(timespec="seconds"),
        "sources": {"logFiles": log_files, "logsDir": used_dir,
                    "archivedFiles": n_archived,
                    "cached": cached_t,
                    "count": len(src_meta), "list": list(src_meta.values()),
                    "active": sf or "all",
                    "dateFrom": dates[0] if dates else "",
                    "dateTo": dates[-1] if dates else "",
                    "days": len(dates),
                    "rangeDays": int(range_days or 0),
                    "archiveDb": STATE.get("archive_db", "")},
        "bySource": by_source,
        "totals": {
            "input": input_t, "output": output_t, "total": total_t,
            "cached": cached_t,
            "requests": requests_t, "sessions": len(by_conv),
            "models": len(models), "inputOutputRatio": round(ratio, 1),
            "estCost": round(est_cost, 2),
        },
        "pricing": PRICING,
        "filters": {"workspace": ws or "", "model": model or ""},
        "modelOrder": model_order,
        "byModel": [{"model": m, "total": v} for m, v in model_facet],
        "byWorkspace": [{"workspace": w, "total": v} for w, v in workspaces],
        "byDate": [{"date": d, "total": by_date_out.get(d, 0)} for d in dates],
        "byDateModel": {d: by_date_model_out.get(d, {}) for d in dates},
        "byHour": [{"hour": h, "total": by_hour[h]} for h in range(24)],
        "byConv": [{"convId": c, **e} for c, e in convs],
        "sizeHist": size_hist_out,
        "activeDays": active_days,
        "autostart": get_autostart(),
        "port": STATE["port"],
    }


_USAGE_RESULT_CACHE = {}   # key -> (expire_ts, data)
_USAGE_RESULT_TTL = 3.0    # 3 秒内相同请求直接复用，避免自动刷新/重试造成并发重扫
_USAGE_RESULT_LOCK = threading.Lock()


def get_usage(force=False, range_days=0, source=None, ws=None, model=None):
    """带短 TTL 结果缓存 + 串行化：防止自动刷新和超时重试并发触发重复扫描而卡死。"""
    ws = (ws or "").strip() or None
    model = (model or "").strip() or None
    key = (int(range_days or 0), source or "all", ws or "", model or "")
    now = time.time()
    if not force:
        with _USAGE_RESULT_LOCK:
            hit = _USAGE_RESULT_CACHE.get(key)
            if hit and hit[0] > now:
                return hit[1]
    # 用 usage_lock 串行化真正的计算（避免多线程同时读写 usage_cache.json）
    with STATE["usage_lock"]:
        data = compute_usage(range_days=range_days, force=force,
                             source_filter=source, ws=ws, model=model)
    if not force:
        with _USAGE_RESULT_LOCK:
            _USAGE_RESULT_CACHE[key] = (now + _USAGE_RESULT_TTL, data)
    return data


def refresh_usage(range_days=0, source=None, ws=None, model=None):
    ws = (ws or "").strip() or None
    model = (model or "").strip() or None
    d = get_usage(force=True, range_days=range_days, source=source, ws=ws, model=model)
    # 强制刷新后同步更新缓存，避免紧接着的普通请求又触发重扫
    key = (int(range_days or 0), source or "all", ws or "", model or "")
    with _USAGE_RESULT_LOCK:
        _USAGE_RESULT_CACHE[key] = (time.time() + _USAGE_RESULT_TTL, d)
    return d


# 后台预计算
def precompute():
    try:
        get_usage(force=False)
    except Exception:
        pass


# 归档守护：即使没人打开看板，也每 6 小时扫一次并把结果写进归档库，
# 保证日志在 WorkBuddy 轮转删除前已经留档。
ARCHIVE_INTERVAL = 6 * 3600


def archive_keeper():
    while True:
        try:
            get_usage(force=False)
        except Exception:
            pass
        time.sleep(ARCHIVE_INTERVAL)


# --------------------------------------------------------------------------
# 数据源「根目录搜索发现」
# 从给定根目录（留空 = 用户目录及常见位置）向下限深扫描，找出真正含
# WorkBuddy 模型响应日志（prompt_tokens / Workspace Path）的目录，供网页
# 里一键切换。带目录数 / 耗时 / 结果数预算，避免扫全盘卡死服务。
# --------------------------------------------------------------------------
DISCOVER_SKIP = {
    "node_modules", ".git", ".svn", ".hg", "__pycache__", "site-packages",
    "venv", ".venv", "$recycle.bin", "system volume information",
    "windows", "perflogs", "recovery", "program files",
    "program files (x86)", "temp", "tmp", "cache", "caches",
}
DISCOVER_ANCHOR_NAMES = {"logs", "log", "logs_workbuddy", "workbuddy-logs"}
_PROBE_SKIP = {"$recycle.bin", "system volume information", "node_modules", ".git"}


def _is_wb_log_bytes(b):
    return (b"prompt_tokens" in b or b"Workspace Path:" in b
            or b'"total_tokens"' in b)


def _head_has_marker(path, n=262144):
    """只读文件头：绝大多数模型响应日志在开头就有 token 字段。"""
    try:
        with open(path, "rb") as f:
            return _is_wb_log_bytes(f.read(n))
    except Exception:
        return False


def _file_has_parseable(path, max_bytes=48 * 1024 * 1024):
    """用与 scan_log_file 相同的标准判定：同一行能解析出三个 token 字段。

    只看「出现过 prompt_tokens 字样」会误判——有些日志只是把字段名写进
    普通消息里，切过去看板会是空的。
    """
    try:
        read = 0
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                read += len(line)
                if read > max_bytes:
                    break
                if ('"prompt_tokens"' in line and TOK_RE.search(line)
                        and COMP_RE.search(line) and TOT_RE.search(line)):
                    return True
    except Exception:
        pass
    return False


def _file_has_marker(path, limit=24 * 1024 * 1024):
    """二进制流式检索特征串（文本模式 seek 到任意字节会失败，必须二进制）。"""
    try:
        with open(path, "rb") as f:
            tail = b""; read = 0
            while read < limit:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                read += len(chunk)
                buf = tail + chunk
                if _is_wb_log_bytes(buf):
                    return True
                tail = buf[-64:]      # 防止特征串跨块被切断
            return False
    except Exception:
        return False


def _is_reparse(entry):
    """跳过 junction / 符号链接，避免 AppData ↔ Local Settings 无限递归。"""
    try:
        st = entry.stat(follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except Exception:
        return False


def _probe_log_dir(d, deadline):
    """统计目录 d 下所有 .log，并抽样校验是否是 WorkBuddy Token 日志。

    注意：logs 目录里常混有 main.log / renderer.log 等普通小日志，只读
    「前几个」会误判成无 token 日志，进而把日期子目录列成碎片候选。
    这里优先抽样体积最大的几个文件（模型响应日志通常远大于启动日志），
    并对大文件做 头/中/尾 三段抽样。
    """
    files = 0; size = 0; latest = 0; candidates = []
    stack = [d]; visited = 0
    while stack and visited < 1500 and time.time() < deadline:
        cur = stack.pop(); visited += 1
        try:
            ents = list(os.scandir(cur))
        except Exception:
            continue
        for e in ents:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in _PROBE_SKIP and not _is_reparse(e):
                        stack.append(e.path)
                elif e.is_file() and e.name.lower().endswith(".log"):
                    st = e.stat()
                    files += 1; size += st.st_size
                    latest = max(latest, st.st_mtime)
                    candidates.append((st.st_size, e.path))
                    if files > 20000:
                        break
            except Exception:
                continue
        if files > 20000:
            break
    if not files:
        return None
    # 不能只挑「最大几个」：最大的往往是 sandbox/renderer 进程日志，
    # 真正含 token 的会话日志反而是 3~15MB 的中等文件。两阶段抽样：
    # 1) 所有 .log 各读头部 256KB（命中率最高、成本低）
    # 2) 未命中再按「最大 + 中位」分层做流式深扫
    seen = set(); uniq = []
    for _, p in candidates:
        if p not in seen:
            seen.add(p); uniq.append(p)
    marker_hits = []
    for p in uniq[:400]:
        if time.time() > deadline or len(marker_hits) >= 6:
            break
        if _head_has_marker(p):
            marker_hits.append(p)
    if not marker_hits:
        by_size = sorted(candidates, reverse=True)
        mid = len(by_size) // 2
        picks = ([p for _, p in by_size[:6]] +
                 [p for _, p in by_size[mid:mid + 6]] +
                 [p for _, p in candidates[:3]])
        for p in picks:
            if time.time() > deadline or len(marker_hits) >= 6:
                break
            if _file_has_marker(p, limit=48 * 1024 * 1024):
                marker_hits.append(p)
    # 再用看板真实解析标准复核，避免「只是提到字段名」的日志被误标
    verified = False
    for p in marker_hits:
        if time.time() > deadline:
            break
        if _file_has_parseable(p):
            verified = True; break
    return {"files": files, "size": size, "latest": latest,
            "verified": verified}


def _default_discover_roots():
    roots = []
    home = os.path.expanduser("~")
    if os.path.isdir(home):
        roots.append(home)
    la = os.environ.get("LOCALAPPDATA")
    if la and os.path.isdir(la) and os.path.abspath(la) not in roots:
        roots.append(la)   # 覆盖「日志装在 AppData」的情形
    return roots[:2]


def discover_sources(root=None, max_depth=5, budget=8.0,
                     max_dirs=12000, max_results=24):
    raw = (root or "").strip().strip('"')
    if raw:
        if not os.path.isdir(raw):
            return {"ok": False, "error": "根目录不存在：" + raw,
                    "roots": [], "items": []}
        roots = [os.path.abspath(raw)]
    else:
        roots = _default_discover_roots()
        if not roots:
            return {"ok": False, "error": "无法确定默认根目录，请手动填写",
                    "roots": [], "items": []}
    started = time.time(); deadline = started + float(budget)
    found = {}; scanned = 0; truncated = False
    visited_real = set()
    cur_dir = STATE.get("logs_dir") or LOGS_DIR
    current = os.path.normcase(os.path.abspath(cur_dir))

    def pri(e):
        n = e.name.lower()
        if any(k in n for k in (".workbuddy", ".codebuddy", "workbuddy", "codebuddy")):
            return 0
        if n in ("appdata", "temp", "tmp", "cache", "caches"):
            return 2
        return 1

    for rt in roots:
        stack = [(rt, 0)]
        while stack and scanned < max_dirs and len(found) < max_results:
            if time.time() > deadline:
                truncated = True; break
            d, depth = stack.pop(); scanned += 1
            try:
                rp = os.path.normcase(os.path.realpath(d))
                if rp in visited_real:
                    continue
                visited_real.add(rp)
            except Exception:
                pass
            try:
                ents = list(os.scandir(d))
            except Exception:
                continue
            subdirs = []; has_log = False
            for e in ents:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name.lower() not in DISCOVER_SKIP and not _is_reparse(e):
                            subdirs.append(e)
                    elif e.is_file() and e.name.lower().endswith(".log"):
                        has_log = True
                except Exception:
                    continue
            name = os.path.basename(d).lower()
            anchor = (name in DISCOVER_ANCHOR_NAMES or
                      (name.endswith("logs") and any(
                          k in d.lower() for k in
                          (".workbuddy", ".codebuddy", "workbuddy", "codebuddy"))))
            if has_log or anchor:
                info = _probe_log_dir(d, deadline)
                if info:
                    ap = os.path.abspath(d); key = os.path.normcase(ap)
                    # 只列「验到 token 特征」的目录；另外 WorkBuddy/CodeBuddy
                    # 自家 logs 目录即便没验到也保留（标记未验证），避免漏掉
                    # 格式不同的安装。命中后剪枝，不把日期子目录列成碎片。
                    is_wb = any(k in d.lower() for k in
                                (".workbuddy", ".codebuddy", "workbuddy", "codebuddy"))
                    keep = info["verified"] or (anchor and is_wb)
                    if keep and key not in found:
                        found[key] = {
                            "dir": ap, "files": info["files"],
                            "sizeMB": round(info["size"] / 1048576, 1),
                            "latest": (datetime.datetime.fromtimestamp(
                                info["latest"]).strftime("%m-%d %H:%M")
                                if info["latest"] else ""),
                            "verified": bool(info["verified"]),
                            "isCurrent": key == current,
                        }
                    if keep:
                        continue
            if depth < int(max_depth):
                # LIFO：优先级高的最后入栈，先被弹出访问
                for e in sorted(subdirs, key=pri, reverse=True):
                    stack.append((e.path, depth + 1))
        if time.time() > deadline or scanned >= max_dirs:
            truncated = True
            break
    items = sorted(found.values(), key=lambda x: (
        0 if x["isCurrent"] else 1,
        0 if x["verified"] else 1,
        -x["files"]))
    # 当前数据源单独由 /api/source 提供，不混入搜索结果，避免「扫 A 根目录
    # 却列出 B 目录」的困惑。
    return {"ok": True, "roots": roots, "items": items[:max_results],
            "scanned": scanned, "elapsedMs": int((time.time() - started) * 1000),
            "truncated": truncated}


def auto_discover_default():
    """默认数据源失效时，快速搜索一个可用目录作为兜底（不写回配置）。"""
    cur = STATE.get("logs_dir") or LOGS_DIR
    try:
        if os.path.isdir(cur) and glob.glob(
                os.path.join(cur, "**", "*.log"), recursive=True):
            return cur
    except Exception:
        pass
    try:
        r = discover_sources(None, max_depth=4, budget=3.0,
                             max_dirs=1200, max_results=8)
        for it in r.get("items", []):
            if it.get("files"):
                STATE["logs_dir"] = it["dir"]
                return it["dir"]
    except Exception:
        pass
    return cur


# --------------------------------------------------------------------------
# 原生文件夹选择对话框（Windows，ctypes 调用 Shell，无需额外依赖）
# --------------------------------------------------------------------------
def browse_folder(title="选择日志目录"):
    """打开 Windows 原生文件夹选择弹窗；返回绝对路径，取消或失败返回 None。

    两个关键点（否则在无控制台的托盘程序里会表现为「点了浏览没反应」）：
    1. SHBrowseForFolderW 返回的是 64 位 PIDL 指针，必须把 restype 设为
       c_void_p。ctypes 默认按 32 位 c_int 接收，在 64 位系统上指针被截断，
       弹窗选完也会被误判为「未选择文件夹」。
    2. 对话框必须在已 CoInitializeEx(STA) 的线程里创建，并把前台窗口设为
       hwndOwner，否则后台线程弹出的窗口不会置前显示。
    """
    if os.name != "nt":
        return None
    try:
        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32
        user32 = ctypes.windll.user32

        class BROWSEINFOW(ctypes.Structure):
            _fields_ = [
                ("hwndOwner", ctypes.c_void_p),
                ("pidlRoot", ctypes.c_void_p),
                ("pszDisplayName", ctypes.c_void_p),
                ("lpszTitle", ctypes.c_void_p),
                ("ulFlags", ctypes.c_uint),
                ("lpfn", ctypes.c_void_p),
                ("lParam", ctypes.c_void_p),
                ("iImage", ctypes.c_int),
            ]

        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        shell32.SHGetPathFromIDListW.restype = ctypes.c_int
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        ole32.CoInitializeEx.restype = ctypes.c_long

        box = [None]
        done = threading.Event()

        def _dialog():
            uninit = False
            try:
                hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
                uninit = hr in (0, 1)                 # S_OK / S_FALSE
                disp = ctypes.create_unicode_buffer(1024)
                tbuf = ctypes.create_unicode_buffer(title, 1024)
                pbuf = ctypes.create_unicode_buffer(1024)
                bi = BROWSEINFOW()
                bi.hwndOwner = user32.GetForegroundWindow() or None
                bi.pidlRoot = None
                bi.pszDisplayName = ctypes.cast(disp, ctypes.c_void_p)
                bi.lpszTitle = ctypes.cast(tbuf, ctypes.c_void_p)
                bi.ulFlags = 0x50                     # BIF_USENEWUI：带地址栏的现代对话框
                bi.lpfn = None
                bi.lParam = None
                bi.iImage = 0
                pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
                if pidl:
                    try:
                        if shell32.SHGetPathFromIDListW(pidl, ctypes.cast(pbuf, ctypes.c_void_p)):
                            box[0] = pbuf.value or None
                    finally:
                        shell32.ILFree(pidl)
            except Exception:
                pass
            finally:
                if uninit:
                    try:
                        ole32.CoUninitialize()
                    except Exception:
                        pass
                done.set()

        threading.Thread(target=_dialog, daemon=True).start()
        done.wait(120)   # 用户可能花时间选目录；上限 2 分钟避免请求永久挂起
        return box[0]
    except Exception:
        return None


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------
def resource_path(rel):
    if getattr(sys, "_MEIPASS", None):
        return os.path.join(sys._MEIPASS, rel)
    cand = os.path.join(os.path.dirname(os.path.abspath(__file__)), rel)
    return cand


_HTML_CACHE = {}


def get_html():
    if "html" in _HTML_CACHE:
        return _HTML_CACHE["html"]
    p = resource_path("index.html")
    try:
        with open(p, "r", encoding="utf-8") as f:
            html = f.read()
    except Exception:
        html = "<h1>index.html 未找到</h1>"
    _HTML_CACHE["html"] = html
    return html


class Handler(BaseHTTPRequestHandler):
    server_version = "BuddyTokenBoard/1.0"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _range(self):
        qp = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            return int(qp.get("range", ["0"])[0] or 0)
        except Exception:
            return 0

    def _source(self):
        qp = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (qp.get("source", [""])[0] or "").strip() or None

    def _ws(self):
        qp = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (qp.get("ws", [""])[0] or "").strip() or None

    def _model(self):
        qp = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (qp.get("model", [""])[0] or "").strip() or None

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, get_html(), "text/html; charset=utf-8")
        elif path == "/api/usage":
            self._send(200, get_usage(force=False, range_days=self._range(),
                                      source=self._source(),
                                      ws=self._ws(), model=self._model()))
        elif path == "/api/sources":
            self._send(200, {"ok": True, "items": source_list(),
                             "archiveDb": STATE.get("archive_db", "")})
        elif path == "/api/archive":
            self._send(200, read_archive())
        elif path == "/api/source":
            self._send(200, {"logsDir": STATE.get("logs_dir") or LOGS_DIR})
        elif path == "/api/discover":
            qp = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            root = (qp.get("root", [""])[0] or "").strip()
            try:
                deep = int(qp.get("deep", ["5"])[0] or 5)
            except Exception:
                deep = 5
            deep = max(1, min(deep, 8))
            try:
                self._send(200, discover_sources(root=root or None, max_depth=deep))
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
        elif path == "/api/pick_source":
            d = browse_folder("选择日志目录")
            if d and os.path.isdir(d):
                self._send(200, {"ok": True, "dir": d})
            else:
                self._send(200, {"ok": False, "dir": None})
        elif path == "/api/health":
            self._send(200, {"ok": True, "port": STATE["port"]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/set_port":
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
                data = json.loads(self.rfile.read(n) or b"{}")
                new_port = int(data.get("port", 0))
                if not (1024 < new_port < 65535):
                    self._send(400, {"ok": False, "error": "端口范围 1025-65534"})
                    return
            except Exception as e:
                self._send(400, {"ok": False, "error": str(e)})
                return
            if new_port != STATE.get("port") and port_busy(new_port):
                self._send(400, {"ok": False, "error": "端口已被占用，请换一个"})
                return
            save_config_field("port", new_port)
            self._send(200, {"ok": True, "newPort": new_port})
            threading.Timer(0.4, restart_server, args=(new_port,)).start()
        elif path == "/api/set_source":
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
                data = json.loads(self.rfile.read(n) or b"{}")
                d = (data.get("dir") or "").strip()
                if not d:
                    d = LOGS_DIR
                if not os.path.isdir(d):
                    self._send(400, {"ok": False, "error": "目录不存在"})
                    return
                cnt = len(glob.glob(os.path.join(d, "**", "*.log"), recursive=True))
                if cnt == 0:
                    self._send(400, {"ok": False, "error": "该目录下未找到任何 .log 日志文件"})
                    return
                STATE["logs_dir"] = d
                save_config_field("logsDir", d)
                # 清掉旧缓存，强制下次重扫
                try:
                    os.remove(os.path.join(config_dir(), "usage_cache.json"))
                except Exception:
                    pass
                # 目录里若没有可解析的 token 记录，提前告诉用户，避免切过去
                # 看到一张空看板还以为程序坏了
                warning = ""
                try:
                    info = _probe_log_dir(d, time.time() + 3.0)
                    if not info or not info.get("verified"):
                        warning = "该目录未检出可解析的 Token 记录，看板数据可能为空"
                except Exception:
                    pass
                self._send(200, {"ok": True, "dir": d, "files": cnt,
                                 "warning": warning})
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
        elif path == "/api/refresh":
            try:
                self._send(200, refresh_usage(range_days=self._range(),
                                              source=self._source(),
                                              ws=self._ws(), model=self._model()))
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
        elif path == "/api/sources":
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
                data = json.loads(self.rfile.read(n) or b"{}")
                act = (data.get("action") or "").strip()
                sid = (data.get("id") or "").strip()
                srcs = list(STATE.get("extra_sources", []))
                if act == "add":
                    d = (data.get("dir") or "").strip()
                    if not d or not os.path.isdir(d):
                        self._send(400, {"ok": False, "error": "目录不存在"})
                        return
                    d = os.path.abspath(d)
                    nc = os.path.normcase(d)
                    main_dir = os.path.abspath(STATE.get("logs_dir") or LOGS_DIR)
                    if nc == os.path.normcase(main_dir):
                        self._send(400, {"ok": False, "error": "该目录已是主数据源"})
                        return
                    if any(os.path.normcase(s["dir"]) == nc for s in srcs):
                        self._send(400, {"ok": False, "error": "该目录已在数据源列表中"})
                        return
                    if not glob.glob(os.path.join(d, "**", "*.log"), recursive=True):
                        self._send(400, {"ok": False, "error": "该目录下未找到 .log 日志"})
                        return
                    newid = "src%d" % (len(srcs) + 1)
                    while any(s["id"] == newid for s in srcs):
                        newid += "x"
                    srcs.append({
                        "id": newid, "dir": d,
                        "name": str(data.get("name") or
                                    os.path.basename(os.path.normpath(d))).strip(),
                        "enabled": True,
                    })
                    STATE["extra_sources"] = srcs
                    # 手动加回时，从移除记忆中清除，避免下次启动又被跳过
                    STATE["removed_dirs"] = [x for x in STATE.get("removed_dirs", [])
                                             if os.path.normcase(x) != nc]
                    save_sources()
                    self._send(200, {"ok": True, "items": source_list()})
                    return
                if act in ("remove", "toggle"):
                    hit = next((s for s in srcs if s["id"] == sid), None)
                    if not hit:
                        self._send(400, {"ok": False, "error": "数据源不存在"})
                        return
                    if act == "remove":
                        srcs.remove(hit)
                        # 记住被移除的目录，防止下次启动被自动注册又"复活"
                        rd = STATE.setdefault("removed_dirs", [])
                        if os.path.normcase(hit["dir"]) not in {os.path.normcase(x) for x in rd}:
                            rd.append(hit["dir"])
                    else:
                        hit["enabled"] = bool(
                            data.get("enabled", not hit.get("enabled", True)))
                    STATE["extra_sources"] = srcs
                    save_sources()
                    self._send(200, {"ok": True, "items": source_list()})
                    return
                self._send(400, {"ok": False, "error": "未知操作"})
            except Exception as e:
                self._send(500, {"ok": False, "error": str(e)})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        pass


# --------------------------------------------------------------------------
# 端口占用处理
# Windows 下 ThreadingHTTPServer 默认的 allow_reuse_address=True 会配合
# SO_REUSEADDR 允许多个进程同时监听同一端口，导致请求被随机分发到「旧实例」，
# 页面时新时旧。这里禁用 reuse，并在端口被占用时：
#   1) 先尝试结束占用端口的本程序旧实例（仅旧 exe / python 进程，避免误杀）
#   2) 仍失败则顺序回退到相邻端口，并把实际端口写回配置，保证打开的是新实例
# --------------------------------------------------------------------------
class BoardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def _no_window_flags():
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _listener_pid(port):
    try:
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "TCP"],
            stderr=subprocess.DEVNULL, creationflags=_no_window_flags(),
        ).decode("utf-8", "ignore")
        for line in out.splitlines():
            p = line.split()
            if len(p) >= 5 and "LISTENING" in p and p[1].endswith(":" + str(port)):
                return int(p[-1])
    except Exception:
        pass
    return None


def _pid_name(pid):
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
            stderr=subprocess.DEVNULL, creationflags=_no_window_flags(),
        ).decode("utf-8", "ignore")
        lines = out.strip().splitlines()
        return lines[0].split(",")[0].strip('"').lower() if lines else ""
    except Exception:
        return ""


def free_port(port):
    """仅在占用者是本程序旧实例时结束它，避免误杀其它服务。"""
    if os.name != "nt":
        return False
    pid = _listener_pid(port)
    if not pid or pid == os.getpid():
        return False
    if _pid_name(pid) not in ("巴迪托肯.exe", "badytokenboard.exe", "buddytokenboard.exe",
                              "workbuddytokenboard.exe", "codebuddytokenboard.exe",
                              "python.exe", "pythonw.exe"):
        return False
    try:
        subprocess.check_call(
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_no_window_flags(),
        )
        time.sleep(0.5)
        return True
    except Exception:
        return False


def port_busy(port):
    s = socket.socket()
    s.settimeout(0.25)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


class BoardServer:
    def __init__(self):
        self.httpd = None
        self.thread = None

    def start(self, port):
        with LOCK:
            bound = None
            # 目标端口：失败时先尝试结束本程序旧实例，再重试一次
            for attempt in (0, 1):
                try:
                    self.httpd = BoardHTTPServer(("127.0.0.1", port), Handler)
                    bound = port
                    break
                except OSError:
                    if attempt == 0 and free_port(port):
                        continue
                    break
            # 仍被占用（可能是其它程序）：顺序回退到相邻端口
            if bound is None:
                for off in range(1, 21):
                    p = port + off
                    try:
                        self.httpd = BoardHTTPServer(("127.0.0.1", p), Handler)
                        bound = p
                        break
                    except OSError:
                        continue
            if bound is None:
                raise OSError("端口 %d~%d 均不可用" % (port, port + 20))
            self.port = bound
            STATE["port"] = bound
            if bound != port:
                try:
                    save_config_field("port", bound)
                except Exception:
                    pass
            self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
            self.thread.start()
            return bound

    def stop(self):
        with LOCK:
            if self.httpd:
                try:
                    self.httpd.shutdown()
                    self.httpd.server_close()
                except Exception:
                    pass
                self.httpd = None


def restart_server(new_port):
    srv = STATE["server"]
    actual = new_port
    if srv:
        srv.stop()
        actual = srv.start(new_port)
    STATE["port"] = actual
    if STATE["tray"]:
        try:
            STATE["tray"].title = f"巴迪托肯 Token 看板 · :{actual}"
        except Exception:
            pass
    return actual


# --------------------------------------------------------------------------
# 托盘
# --------------------------------------------------------------------------
def make_icon():
    if not HAS_PIL:
        return None
    img = Image.new("RGBA", (64, 64), (109, 40, 217, 255))  # 品牌紫 #6d28d9
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([8, 8, 56, 56], radius=13, fill=(255, 255, 255, 38))
    # 优先用中文字体画「巴」，失败回退 BT，避免默认字体把中文画成方块
    font = None
    for fp in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc",
               r"C:\Windows\Fonts\simhei.ttf"):
        try:
            font = ImageFont.truetype(fp, 30)
            break
        except Exception:
            continue
    if font:
        d.text((16, 14), "巴", fill=(255, 255, 255, 255), font=font)
    else:
        d.text((14, 16), "BT", fill=(255, 255, 255, 255))
        d.text((20, 38), "OK", fill=(255, 255, 255, 220))
    return img


def build_tray():
    if not HAS_TRAY:
        return None

    def open_board(icon, item):
        webbrowser.open(f"http://127.0.0.1:{STATE['port']}/")

    def toggle_autostart(icon, item):
        set_autostart(not get_autostart())

    def quit_app(icon, item):
        icon.stop()
        try:
            if STATE["server"]:
                STATE["server"].stop()
        except Exception:
            pass
        os._exit(0)

    icon = pystray.Icon(
        APP_NAME, icon=make_icon(),
        title=f"巴迪托肯 Token 看板 · :{STATE['port']}",
    )
    icon.menu = pystray.Menu(
        pystray.MenuItem("打开看板", open_board, default=True),
        pystray.MenuItem("开机自启动", toggle_autostart,
                         checked=lambda i: get_autostart()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", quit_app),
    )
    return icon


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main():
    cfg = load_config()
    STATE["port"] = cfg["port"]
    STATE["logs_dir"] = cfg["logsDir"]
    STATE["extra_sources"] = cfg["extraSources"]
    STATE["archive_db"] = cfg["archiveDb"]
    STATE["removed_dirs"] = cfg.get("removedDirs", [])
    # 配置里的日志目录被移动/删除时，自动从用户目录发现一个可用数据源
    auto_discover_default()
    # 把 ~/.workbuddy/restored-* 归档自动挂为附加数据源，实现新旧合并查看
    auto_register_restores()
    # 把 CodeBuddy IDE 的 token 日志自动挂为附加数据源（独立位置/格式）
    auto_register_codebuddy()

    server = BoardServer()
    server.start(STATE["port"])
    STATE["server"] = server

    # 后台预计算 token 数据（首次扫描日志约数秒）
    threading.Thread(target=precompute, daemon=True).start()
    # 定时归档：日志被轮转删除前先落库
    threading.Thread(target=archive_keeper, daemon=True).start()

    if "--server-only" in sys.argv:
        print(f"[server-only] 看板服务已启动: http://127.0.0.1:{STATE['port']}/")
        try:
            while True:
                time.sleep(3600)
        except Exception:
            pass
        return

    tray = build_tray()
    STATE["tray"] = tray
    if tray:
        threading.Thread(target=tray.run, daemon=True).start()

    # 启动后自动打开看板
    try:
        webbrowser.open(f"http://127.0.0.1:{STATE['port']}/")
    except Exception:
        pass

    try:
        while True:
            time.sleep(3600)
    except Exception:
        pass
    finally:
        try:
            server.stop()
        except Exception:
            pass
        if tray:
            try:
                tray.stop()
            except Exception:
                pass


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""AgentsDone 远端监听：把集群上的 Codex/Claude 事件吐成 NDJSON。

用法（Mac 侧通过 ssh 喂进来）：  ssh <host> python3 - [--dump]
  --dump  只跑一轮并把历史全吐出来（调试用）
"""
import os
import sys
import re
import json
import glob
import time
import sqlite3

HOME = os.path.expanduser("~")


def _env_path(name, default):
    """路径可被环境变量覆盖（Mac 侧按主机配置传过来），支持 ~"""
    v = os.environ.get(name, "")
    return os.path.expanduser(v) if v else default


# Codex 的会话目录（默认 ~/.codex/sessions，可用 AGENTSDONE_CODEX_ROOT 覆盖）
CODEX_HOME = _env_path("AGENTSDONE_CODEX_ROOT", os.path.join(HOME, ".codex"))
CODEX = os.path.join(CODEX_HOME, "sessions")
# Claude 的配置目录：默认 ~/.claude，可用 CLAUDE_CONFIG_DIR 覆盖
CLAUDE_DIR = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR")
                                or os.path.join(HOME, ".claude"))
SPOOL = _env_path("AGENTSDONE_SPOOL", os.path.join(HOME, ".agentsdone", "spool.jsonl"))
DUMP = "--dump" in sys.argv
INTERVAL = 1.5

offs = {}
waiting = {}
state = {}

# Codex 里值得监听的事件：任务边界 + 「等你批准/回答」+ 批准后接着跑的各种执行事件
CODEX_REQUEST_EVENTS = ("exec_approval_request", "apply_patch_approval_request",
                        "request_user_input", "request_permissions", "elicitation_request")
CODEX_WATCH_EVENTS = ("task_started", "task_complete") + CODEX_REQUEST_EVENTS + (
    "exec_command_begin", "exec_command_end", "patch_apply_begin", "patch_apply_end",
    "item_completed", "agent_message", "network_approval_resolved",
)
meta = {}
spool_off = 0
primed = False


def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def read_new(path, off):
    try:
        size = os.path.getsize(path)
    except OSError:
        return off, b""
    if size <= off:
        return size, b""
    if size - off > 8 * 1024 * 1024:      # 异常大就跳到尾部，别把内存撑爆
        off = size - 128 * 1024
    try:
        with open(path, "rb") as f:
            f.seek(off)
            return size, f.read()
    except OSError:
        return off, b""


def approval_detail(ev):
    """「等待批准：Bash · git push」——远端也要能看出批的是什么"""
    if not ev.get("tool_name"):
        return ""
    tool = ev.get("tool_name") or "工具"
    args = ev.get("tool_input") or {}
    what = ""
    for key in ("command", "question", "file_path", "plan", "pattern", "url"):
        if args.get(key):
            what = str(args[key])
            break
    if what and "/" in what and len(what) > 60:
        what = os.path.basename(what.rstrip("/"))
    what = re.sub(r"\s+", " ", what).strip()
    return ("等待批准：%s · %s" % (tool, what))[:80] if what else ("等待批准：%s" % tool)


def clean_title(raw):
    """去掉「引用别的会话」等噪声：扩展常把 [Chat thread](codex://threads/<uuid>) 写成首条消息"""
    if not raw:
        return ""
    text = re.sub(r"\[[^\]]*\]\(codex://[^)]*\)", "", raw)
    text = re.sub(r"\[([^\]]*)\]\(([^)]+)\)", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"codex://\S*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip("，,。.、:：;；-—~·…")
    return text[:60] if len(text) >= 2 else ""


def codex_db_title(sid):
    """VS Code 扩展里显示的会话名就存在 ~/.codex/state_*.sqlite 的 threads 表"""
    if not sid:
        return ""
    dbs = sorted(glob.glob(os.path.join(CODEX_HOME, "state_*.sqlite")))
    if not dbs:
        return ""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % dbs[-1], uri=True, timeout=1.0)
    except Exception:
        return ""
    try:
        row = con.execute(
            "select coalesce(nullif(name,''), nullif(title,'')) from threads where id = ? limit 1",
            (sid,)).fetchone()
        return clean_title(row[0]) if row and row[0] else ""
    except Exception:
        return ""
    finally:
        con.close()


def codex_needs_detail(kind, p):
    """Codex 等你批准/回答时给一行摘要"""
    def pick(*keys):
        for k in keys:
            v = p.get(k)
            if isinstance(v, list):
                v = " ".join(str(x) for x in v if isinstance(x, (str, int, float)))
            if isinstance(v, str) and v.strip():
                return re.sub(r"\\s+", " ", v).strip()[:56]
        return ""

    if kind == "exec_approval_request":
        cmd = pick("command", "reason")
        return "等待批准：%s" % cmd if cmd else "等待批准：执行命令"
    if kind == "apply_patch_approval_request":
        target = pick("grant_root", "path", "reason")
        return "等待批准：修改 %s" % target if target else "等待批准：修改文件"
    if kind == "request_user_input":
        qs = p.get("questions")
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            q = re.sub(r"\\s+", " ", str(qs[0].get("question") or "")).strip()[:56]
            if q:
                return "等待回答：%s" % q
        q = pick("question")
        return "等待回答：%s" % q if q else "等待回答"
    if kind == "request_permissions":
        r = pick("reason", "scope")
        return "等待授权：%s" % r if r else "等待授权"
    r = pick("reason")
    return "等待你的确认：%s" % r if r else "等待你的确认"


def codex_title(path):
    """兜底：rollout 里第一条真实用户输入（跳过系统包装和会话引用）"""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for _, line in zip(range(400), f):
                line = line.strip()
                if '"response_item"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                p = obj.get("payload", {}) or {}
                if obj.get("type") != "response_item" or p.get("type") != "message" or p.get("role") != "user":
                    continue
                text = clean_title("".join(c.get("text", "") for c in p.get("content", [])
                                           if isinstance(c, dict)))
                if not text or text.startswith("<") or text.startswith("#"):
                    continue
                return text
    except Exception:
        pass
    return ""


def codex_meta(path):
    if path in meta:
        return meta[path]
    info = ("", "", "", "")
    try:
        with open(path, "rb") as f:
            p = json.loads(f.readline()).get("payload", {}) or {}
        sid = os.path.basename(path)
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", sid)
        title = codex_db_title(m.group(1) if m else "") or codex_title(path)
        info = (p.get("cwd") or "", p.get("originator") or "", p.get("source") or "", title)
    except Exception:
        pass
    meta[path] = info
    return info


def last_assistant(path):
    """从 Claude transcript 尾巴里取最后一条助手文本"""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 96 * 1024))
            tail = f.read().decode("utf-8", "ignore")
    except Exception:
        return ""
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("isSidechain"):
            continue
        msg = obj.get("message") or {}
        if obj.get("type") == "assistant" and msg.get("role") == "assistant":
            content = msg.get("content")
            texts = []
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "text":
                        texts.append(c.get("text") or "")
            elif isinstance(content, str):
                texts.append(content)
            joined = " ".join(t for t in texts if t).strip()
            if joined:
                return joined[:80]
    return ""


def claude_title(path):
    """会话名：transcript 里最后一行的 custom-title"""
    if not path:
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 96 * 1024))
            tail = f.read().decode("utf-8", "ignore")
    except Exception:
        return ""
    title = ""
    for line in tail.splitlines():
        if '"custom-title"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "custom-title" and obj.get("customTitle"):
            title = obj["customTitle"]
    return title[:60]


CLAUDE_KIND = {
    "Stop": "done",
    "Notification": "needs",
    "PermissionRequest": "needs",
    "SessionStart": "working",
    "UserPromptSubmit": "working",
    "PostToolUse": "working",
    "SessionEnd": "gone",
}


def codex_tail_state(path):
    """从文件尾部推断当前状态：进行中 / 已完成 / 等你批准。

    只看 event_msg 里的"有意义"事件，token_count、response_item 这些跳过。
    """
    try:
        size = os.path.getsize(path)
    except Exception:
        return None
    # 一轮对话可能跑很久，task_started 会被埋到很前面。窗口从小到大试，
    # 直到找到"边界事件"为止；只看尾部会把长回合误判成未知，
    # 于是运行中的会话在重连后不显示，直到跑完才冒出来。
    for window in (200_000, 1_000_000, 4_000_000, 16_000_000):
        try:
            with open(path, "rb") as f:
                f.seek(max(0, size - window))
                tail = f.read().decode("utf-8", "ignore")
        except Exception:
            return None
        st = None
        for line in tail.splitlines():
            if '"event_msg"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            k = (obj.get("payload") or {}).get("type") or ""
            if k == "task_complete":
                st = "done"
            elif k in CODEX_REQUEST_EVENTS:
                st = "needs"
            elif k == "task_started":
                st = "working"
            elif k in ("turn_aborted", "error"):
                st = "done"
        if st is not None or window >= size:
            return st
    return None


def _claude_transcript(sid, hint):
    """找会话的转写文件：优先用事件里带的路径，否则按 session id 找。"""
    if hint and os.path.exists(hint):
        return hint
    hits = glob.glob(os.path.join(CLAUDE_DIR, "projects", "*", sid + ".jsonl"))
    return hits[0] if hits else ""


def recover_claude(data):
    """打底阶段把"还在跑"的 Claude 会话补回来。

    钩子只在事件发生时发消息，重连或重启后不会补发，于是正在跑的会话
    会一直不出现（看起来像"又是没有"）。这里从 spool 还原每个会话的最后
    事件，只补运行中、且转写文件 15 分钟内还在写的：已有结论的（完成 / 等你）
    不重发，早就停下的旧会话也不会被翻出来。
    """
    last = {}
    for line in data.decode("utf-8", "ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        sid = ev.get("session_id") or ""
        if sid:
            last[sid] = ev
    for sid, ev in last.items():
        if CLAUDE_KIND.get(ev.get("hook_event_name") or "") != "working":
            continue
        path = _claude_transcript(sid, ev.get("transcript_path") or "")
        try:
            if not path or (time.time() - os.path.getmtime(path)) >= 900:
                continue
        except Exception:
            continue
        out({"agent": "claude", "kind": "working", "session": sid,
             "cwd": ev.get("cwd") or "", "tp": ev.get("_tp") or "",
             "title": claude_title(path), "detail": ""})


def scan(emit):
    global spool_off
    # ---- Codex：直接读它的 rollout 日志 ----
    for path in sorted(glob.glob(os.path.join(CODEX, "*", "*", "*", "rollout-*.jsonl"))):
        off = offs.get(path, 0)
        new, data = read_new(path, off)
        offs[path] = new
        if not data:
            continue
        cwd, originator, source, title = codex_meta(path)
        sid = os.path.basename(path).replace("rollout-", "").replace(".jsonl", "")
        if not emit:
            # 启动打底：历史事件不发，但"正在跑"的会话要立刻出现（working 不响铃）
            st = codex_tail_state(path)
            state[path] = st
            # 只有最近还在写的才算在跑：崩溃或早就不动的会话不该永远挂"运行中"
            try:
                fresh = (time.time() - os.path.getmtime(path)) < 900
            except Exception:
                fresh = False
            if st == "working" and fresh:
                out({"agent": "codex", "kind": "working", "session": sid, "cwd": cwd,
                     "originator": originator, "source": source, "title": title, "detail": ""})
            continue
        text = data.decode("utf-8", "ignore")
        for line in text.splitlines():
            if not any(k in line for k in CODEX_WATCH_EVENTS):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") != "event_msg":
                continue
            p = obj.get("payload", {}) or {}
            kind = p.get("type") or ""
            if kind == "task_started":
                waiting.pop(path, None)
                out({"agent": "codex", "kind": "working", "session": sid, "cwd": cwd,
                     "originator": originator, "source": source, "title": title, "detail": ""})
            elif kind == "task_complete":
                waiting.pop(path, None)
                out({"agent": "codex", "kind": "done", "session": sid, "cwd": cwd,
                     "originator": originator, "source": source, "title": title,
                     "detail": (p.get("last_agent_message") or "")[:80]})
            elif kind in CODEX_REQUEST_EVENTS:
                waiting[path] = True
                out({"agent": "codex", "kind": "needs", "session": sid, "cwd": cwd,
                     "originator": originator, "source": source, "title": title,
                     "detail": codex_needs_detail(kind, p)})
            elif waiting.get(path):
                waiting.pop(path, None)
                out({"agent": "codex", "kind": "working", "session": sid, "cwd": cwd,
                     "originator": originator, "source": source, "title": title, "detail": ""})

    # ---- Claude：读 hook 写进来的 spool ----
    new, data = read_new(SPOOL, spool_off)
    spool_off = new
    if not data:
        return
    if not emit:
        recover_claude(data)
        return
    for line in data.decode("utf-8", "ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        name = ev.get("hook_event_name") or ""
        kind = CLAUDE_KIND.get(name)
        if not kind:
            continue
        detail = ""
        if kind in ("done", "needs"):
            if kind == "needs":
                detail = approval_detail(ev) or (ev.get("message") or "")[:80]
            if not detail:
                detail = last_assistant(ev.get("transcript_path") or "")
        out({"agent": "claude", "kind": kind,
             "session": ev.get("session_id") or "",
             "cwd": ev.get("cwd") or "",
             "tp": ev.get("_tp") or "",
             "title": claude_title(ev.get("transcript_path") or ""),
             "detail": detail})


if DUMP:
    scan(emit=True)
    sys.exit(0)

# 启动时静默打底：把历史偏移量吃掉，不往外发
scan(emit=False)
primed = True

while True:
    time.sleep(INTERVAL)
    try:
        scan(emit=True)
    except Exception as e:
        out({"err": str(e)})

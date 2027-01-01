"""纯逻辑层：配置、命令解析、规则引擎、OCR 行解析、回复决策。

不依赖任何 macOS 框架，可独立单元测试。
"""
from __future__ import annotations

import copy
import json
import re
import time
from typing import Any

BOT_PREFIX = "🤖"
DEFAULT_CONTROL_CHAT = "文件传输助手"
DEFAULT_REPLY = "收到～我稍后回复你。"

DEFAULT_CONFIG: dict[str, Any] = {
    "control_chat": DEFAULT_CONTROL_CHAT,
    # 中英文界面下文件传输助手的可能显示名
    "control_aliases": ["文件传输助手", "File Transfer"],
    "poll_interval_sec": 20,
    "paused": False,
    # 仅在用户离开键盘 N 分钟后才动作；0 = 不启用（随时可动作）
    "only_when_idle_minutes": 0,
    # 深夜不自动回复（控制台命令始终可用）
    "quiet_hours": {"start": "", "end": ""},
    "global": {
        "max_replies_per_hour": 20,
    },
    "chats": {},  # name -> rule
    "ai": {
        "enabled": False,
        "api_base": "https://api.deepseek.com",
        "api_key_env": "WECHAT_AGENT_API_KEY",
        "api_key": "",
        "model": "deepseek-chat",
        "system_prompt": (
            "你是主人的微信自动回复助手。用简体中文礼貌、简短地回复（不超过60字）。"
            "不要编造事实、不要承诺具体时间、不确定就说主人稍后会亲自回复。"
            "不要提及自己是AI或助手。"
        ),
    },
}

DEFAULT_RULE: dict[str, Any] = {
    "enabled": True,
    "mode": "fixed",  # fixed | keyword | ai
    "reply": DEFAULT_REPLY,
    "keywords": {},  # 关键词 -> 回复
    "cooldown_min": 15,
}

# ---------------------------------------------------------------- config

def deep_merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    cfg = deep_merge(DEFAULT_CONFIG, raw)
    # 每个 chat 规则也补齐默认值
    for name, rule in list(cfg.get("chats", {}).items()):
        cfg["chats"][name] = deep_merge(DEFAULT_RULE, rule)
    return cfg


def save_config(path: str, cfg: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    import os

    os.replace(tmp, path)


def add_chat(cfg: dict, name: str, reply: str | None = None) -> dict:
    rule = copy.deepcopy(DEFAULT_RULE)
    if reply:
        rule["reply"] = reply
    cfg["chats"][name] = rule
    return rule


# ---------------------------------------------------------------- text utils

_WS_RE = re.compile(r"\s+")
_PAREN_RE = re.compile(r"[（(]\d+[)）]\s*$")


def norm_text(s: str) -> str:
    """OCR 文本归一化：去空白、统一大小写，用于模糊比较。"""
    if not s:
        return ""
    return _WS_RE.sub("", s).lower()


def norm_name(s: str) -> str:
    """会话名归一化：去掉尾部 (12) 成员数、空白。"""
    if not s:
        return ""
    s = s.strip()
    s = _PAREN_RE.sub("", s)
    return _WS_RE.sub("", s).lower()


def fuzzy_same(a: str, b: str, threshold: float = 0.8) -> bool:
    """归一化后比较，容忍 OCR 抖动。"""
    na, nb = norm_text(a), norm_text(b)
    if na == nb:
        return True
    if not na or not nb:
        return False
    import difflib

    shorter, longer = sorted((na, nb), key=len)
    if len(shorter) >= 4 and shorter in longer:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= threshold


def is_bot_message(text: str) -> bool:
    return (text or "").lstrip().startswith(BOT_PREFIX)


# ---------------------------------------------------------------- commands

_VERB_ALIASES = {
    # 中文
    "帮助": "help", "状态": "status", "暂停": "pause", "继续": "resume",
    "监听": "watch", "取消": "unwatch", "回复": "setreply",
    "关键词": "keyword", "冷却": "cooldown", "列表": "list", "ai": "ai",
    # English
    "help": "help", "status": "status", "pause": "pause", "resume": "resume",
    "watch": "watch", "unwatch": "unwatch", "reply": "setreply",
    "keyword": "keyword", "cooldown": "cooldown", "list": "list",
}

# 不带斜杠时也认的动词（避免把普通备注当命令）
_BARE_VERBS = set(_VERB_ALIASES.keys())


def parse_command(text: str) -> tuple[str, list[str]] | None:
    """解析控制台命令。

    - '/帮助'、'/watch 张三'、'暂停'、'AI 张三 开' 均可
    - 返回 (verb, args)；不是命令返回 None
    """
    if not text:
        return None
    line = text.strip().splitlines()[0].strip()
    if not line:
        return None
    has_slash = line.startswith("/") or line.startswith("／")
    if has_slash:
        line = line[1:].strip()
        if not line:
            return None
        parts = line.split(None, 1)
        verb_raw = parts[0]
        verb = _VERB_ALIASES.get(verb_raw.lower()) or _VERB_ALIASES.get(verb_raw)
        if not verb:
            return ("unknown", [verb_raw] + parts[1:])
        args = parts[1].split() if len(parts) > 1 else []
        return (verb, args)
    # 无斜杠：动词必须在白名单里
    parts = line.split(None, 1)
    verb_raw = parts[0]
    if verb_raw.lower() not in _BARE_VERBS and verb_raw not in _BARE_VERBS:
        return None
    verb = _VERB_ALIASES.get(verb_raw.lower()) or _VERB_ALIASES[verb_raw]
    args = parts[1].split() if len(parts) > 1 else []
    return (verb, args)


def format_help() -> str:
    return (
        f"{BOT_PREFIX} 微信助手命令：\n"
        "/状态 /列表 /暂停 /继续\n"
        "/监听 <名字> [默认回复]  — 开始自动回复这个聊天\n"
        "/取消 <名字> — 停止监听\n"
        "/回复 <名字> <内容> — 改固定回复\n"
        "/关键词 <名字> <词> = <回复> — 命中关键词才回\n"
        "/冷却 <名字> <分钟> — 两次回复最小间隔\n"
        "/AI <名字> 开|关 — 用 AI 生成回复\n"
        "/帮助 — 显示本说明"
    )


def format_list(cfg: dict) -> str:
    chats = cfg.get("chats", {})
    if not chats:
        return f"{BOT_PREFIX} 还没有监听任何聊天。用 /监听 <名字> 添加。"
    lines = [f"{BOT_PREFIX} 已监听 {len(chats)} 个聊天："]
    for name, rule in chats.items():
        mode = rule.get("mode", "fixed")
        cd = rule.get("cooldown_min", 15)
        extra = ""
        if mode == "keyword":
            extra = f"，关键词 {len(rule.get('keywords', {}))} 个"
        elif mode == "ai":
            extra = "，AI 生成"
        else:
            extra = f"，固定回复「{rule.get('reply', '')[:20]}」"
        lines.append(f"· {name}（冷却 {cd} 分钟{extra}）")
    return "\n".join(lines)


def format_status(cfg: dict, runtime: dict) -> str:
    state = "暂停" if cfg.get("paused") else "运行中"
    return (
        f"{BOT_PREFIX} 状态：{state}\n"
        f"轮询间隔：{cfg.get('poll_interval_sec', 20)} 秒\n"
        f"监听聊天：{len(cfg.get('chats', {}))} 个\n"
        f"最近轮询：{runtime.get('last_poll_text', '—')}\n"
        f"今日回复：{runtime.get('replies_this_hour', 0)} 条/小时上限 "
        f"{cfg.get('global', {}).get('max_replies_per_hour', 20)}"
    )


def apply_command(cfg: dict, verb: str, args: list[str]) -> str:
    """执行配置类命令，返回给用户的回复文本。"""
    chats = cfg.setdefault("chats", {})
    if verb == "help":
        return format_help()
    if verb == "list":
        return format_list(cfg)
    if verb == "pause":
        cfg["paused"] = True
        return f"{BOT_PREFIX} 已暂停自动回复。发 /继续 恢复。"
    if verb == "resume":
        cfg["paused"] = False
        return f"{BOT_PREFIX} 已恢复自动回复。"
    if verb == "watch":
        if not args:
            return f"{BOT_PREFIX} 用法：/监听 <名字> [默认回复]"
        name = args[0]
        reply = " ".join(args[1:]) if len(args) > 1 else None
        add_chat(cfg, name, reply)
        rule = cfg["chats"][name]
        return f"{BOT_PREFIX} 已监听「{name}」，固定回复：{rule['reply']}"
    if verb == "unwatch":
        if not args:
            return f"{BOT_PREFIX} 用法：/取消 <名字>"
        name = args[0]
        if name in chats:
            del chats[name]
            return f"{BOT_PREFIX} 已取消监听「{name}」。"
        return f"{BOT_PREFIX} 没有在监听「{name}」。"
    if verb == "setreply":
        if len(args) < 2:
            return f"{BOT_PREFIX} 用法：/回复 <名字> <内容>"
        name, text = args[0], " ".join(args[1:])
        rule = chats.get(name)
        if not rule:
            return f"{BOT_PREFIX} 「{name}」还没监听，先发 /监听 {name}"
        rule["reply"] = text
        rule["mode"] = "fixed" if not rule.get("keywords") else rule["mode"]
        return f"{BOT_PREFIX} 「{name}」的固定回复已更新。"
    if verb == "keyword":
        if len(args) < 2 or "=" not in " ".join(args[1:]):
            return f"{BOT_PREFIX} 用法：/关键词 <名字> <词> = <回复>"
        name = args[0]
        rest = " ".join(args[1:])
        kw, _, reply = rest.partition("=")
        kw, reply = kw.strip(), reply.strip()
        if not kw or not reply:
            return f"{BOT_PREFIX} 用法：/关键词 <名字> <词> = <回复>"
        rule = chats.get(name)
        if not rule:
            return f"{BOT_PREFIX} 「{name}」还没监听，先发 /监听 {name}"
        rule.setdefault("keywords", {})[kw] = reply
        rule["mode"] = "keyword"
        return f"{BOT_PREFIX} 「{name}」已添加关键词「{kw}」。"
    if verb == "cooldown":
        if len(args) < 2 or not args[1].isdigit():
            return f"{BOT_PREFIX} 用法：/冷却 <名字> <分钟>"
        name = args[0]
        rule = chats.get(name)
        if not rule:
            return f"{BOT_PREFIX} 「{name}」还没监听。"
        rule["cooldown_min"] = int(args[1])
        return f"{BOT_PREFIX} 「{name}」冷却时间设为 {args[1]} 分钟。"
    if verb == "ai":
        if len(args) < 2:
            return f"{BOT_PREFIX} 用法：/AI <名字> 开|关"
        name, flag = args[0], args[1]
        rule = chats.get(name)
        if not rule:
            return f"{BOT_PREFIX} 「{name}」还没监听。"
        if flag in ("开", "on", "1", "true"):
            rule["mode"] = "ai"
            return f"{BOT_PREFIX} 「{name}」已切换为 AI 回复。"
        rule["mode"] = "fixed"
        return f"{BOT_PREFIX} 「{name}」已切换回固定回复。"
    if verb == "unknown":
        return f"{BOT_PREFIX} 不认识的命令。发 /帮助 看用法。"
    return f"{BOT_PREFIX} 不认识的命令。发 /帮助 看用法。"


# ---------------------------------------------------------------- OCR parsing
# OCR 行格式：(text, cx, cy, left, right)，归一化坐标，原点左下。

OcrLine = tuple[str, float, float, float, float]

SIDEBAR_X_MAX = 0.21
SIDEBAR_Y_MAX = 0.945  # 其上是搜索框
SIDEBAR_Y_MIN = 0.10   # 其下是底部工具栏


def preview_rows(lines: list[OcrLine]) -> list[dict]:
    """把左侧会话列表 OCR 行聚合成会话行。

    返回 [{name, all_text, y, cx}]，按 y 降序（最上面第一）。
    """
    side = [
        ln for ln in lines
        if ln[1] < SIDEBAR_X_MAX and SIDEBAR_Y_MIN < ln[2] < SIDEBAR_Y_MAX
    ]
    side.sort(key=lambda ln: -ln[2])
    rows: list[list[OcrLine]] = []
    for ln in side:
        if rows and abs(rows[-1][-1][2] - ln[2]) <= 0.035:
            rows[-1].append(ln)
        else:
            rows.append([ln])
    out = []
    for band in rows:
        band.sort(key=lambda ln: -ln[2])
        name = band[0][0]
        out.append({
            "name": name,
            "all_text": " ".join(ln[0] for ln in band),
            "y": band[0][2],
            "cx": band[0][1],
        })
    return out


def find_row(rows: list[dict], chat_name: str) -> dict | None:
    target = norm_name(chat_name)
    if not target:
        return None
    for row in rows:
        if target in norm_name(row["all_text"]):
            return row
    return None


CHAT_X_MIN = 0.21


def parse_messages(lines: list[OcrLine]) -> list[dict]:
    """把聊天区 OCR 行解析成消息列表（旧 → 新，末尾最新）。

    发送者按 x 位置判断：气泡在左 = OTHER，在右 = ME。
    依据实测布局：对方消息左边缘 ≈0.28，自己的消息左边缘 ≥0.59 或右边缘 ≥0.85。
    """
    chat = [ln for ln in lines if ln[3] >= CHAT_X_MIN and ln[2] > 0.30]
    chat.sort(key=lambda ln: -ln[2])
    msgs = []
    for text, cx, cy, left, right in chat:
        if left < 0.34:
            sender = "OTHER"
        elif left > 0.56 or right > 0.84:
            sender = "ME"
        else:
            sender = "UNKNOWN"
        msgs.append({"sender": sender, "text": text, "y": cy})
    return msgs


SYSTEM_HINTS = (
    "撤回了一条消息", "recalled a message", "加入了群聊", "移出了群聊",
    "以下为新消息", "以上是打招呼的内容", "修改了群名", "开启了朋友验证",
)


def is_system_message(text: str) -> bool:
    t = norm_text(text)
    return any(norm_text(h) in t for h in SYSTEM_HINTS)


def latest_relevant(messages: list[dict]) -> dict | None:
    """最新一条非系统消息（只看文字类）。messages 为旧 → 新顺序。"""
    for m in reversed(messages):
        if is_system_message(m["text"]):
            continue
        if not m["text"].strip():
            continue
        return m
    return None


# ---------------------------------------------------------------- reply policy

def keyword_reply(rule: dict, text: str) -> str | None:
    for kw, reply in (rule.get("keywords") or {}).items():
        if kw and kw in (text or ""):
            return reply
    return None


def in_quiet_hours(cfg: dict, now: time.struct_time | None = None) -> bool:
    qh = cfg.get("quiet_hours") or {}
    start, end = (qh.get("start") or "").strip(), (qh.get("end") or "").strip()
    if not start or not end:
        return False
    try:
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
    except ValueError:
        return False
    t = now or time.localtime()
    cur = t.tm_hour * 60 + t.tm_min
    s, e = sh * 60 + sm, eh * 60 + em
    if s == e:
        return False
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e  # 跨午夜


def replies_in_last_hour(timestamps: list[float], now_ts: float) -> int:
    return sum(1 for t in timestamps if now_ts - t <= 3600)


def decide_reply(
    cfg: dict,
    rule: dict,
    chat_state: dict,
    now_ts: float,
    incoming_text: str,
    global_reply_times: list[float],
) -> tuple[bool, str, str | None]:
    """决定是否回复。

    返回 (should_reply, reason, reply_text_or_None)。
    reply_text 为 None 且 should_reply=True 表示需要 AI 生成。
    """
    if cfg.get("paused"):
        return (False, "全局暂停", None)
    if not rule.get("enabled", True):
        return (False, "该聊天已停用", None)
    if in_quiet_hours(cfg):
        return (False, "免打扰时段", None)
    if replies_in_last_hour(global_reply_times, now_ts) >= cfg.get(
        "global", {}
    ).get("max_replies_per_hour", 20):
        return (False, "达到每小时回复上限", None)

    cooldown = float(rule.get("cooldown_min", 15)) * 60
    last_reply = float(chat_state.get("last_reply_ts", 0) or 0)
    if last_reply and now_ts - last_reply < cooldown:
        left = int((cooldown - (now_ts - last_reply)) / 60) + 1
        return (False, f"冷却中（约 {left} 分钟）", None)

    # 同一条消息连续触发保护
    prev_in = chat_state.get("last_incoming_text", "")
    repeat = chat_state.get("repeat_count", 0)
    if prev_in and fuzzy_same(prev_in, incoming_text):
        repeat += 1
        if repeat >= 3:
            return (False, "连续相同消息过多，已跳过", None)

    mode = rule.get("mode", "fixed")
    if mode == "keyword":
        reply = keyword_reply(rule, incoming_text)
        if reply:
            return (True, "命中关键词", reply)
        fallback = (rule.get("reply") or "").strip()
        if fallback and rule.get("keyword_fallback"):
            return (True, "关键词兜底回复", fallback)
        return (False, "未命中关键词", None)
    if mode == "ai":
        if not cfg.get("ai", {}).get("enabled"):
            return (False, "AI 未启用", None)
        return (True, "AI 生成", None)
    reply = (rule.get("reply") or "").strip()
    if not reply:
        return (False, "未配置回复内容", None)
    return (True, "固定回复", reply)


def note_incoming(chat_state: dict, incoming_text: str) -> None:
    prev = chat_state.get("last_incoming_text", "")
    if prev and fuzzy_same(prev, incoming_text):
        chat_state["repeat_count"] = int(chat_state.get("repeat_count", 0)) + 1
    else:
        chat_state["repeat_count"] = 0
    chat_state["last_incoming_text"] = incoming_text


def note_reply_sent(chat_state: dict, now_ts: float) -> None:
    chat_state["last_reply_ts"] = now_ts
    chat_state["repeat_count"] = 0


# ---------------------------------------------------------------- AI prompt

def build_ai_messages(cfg: dict, chat_name: str, messages: list[dict]) -> list[dict]:
    """最近对话 → OpenAI chat messages。"""
    sys_prompt = (cfg.get("ai", {}) or {}).get("system_prompt") or DEFAULT_CONFIG["ai"]["system_prompt"]
    sys_prompt = sys_prompt.replace("{chat_name}", chat_name)
    convo = []
    for m in messages[-12:]:  # 旧 → 新
        if is_system_message(m["text"]):
            continue
        role = "assistant" if m["sender"] == "ME" else "user"
        convo.append({"role": role, "content": m["text"]})
    return [{"role": "system", "content": sys_prompt}] + convo


def clean_ai_reply(text: str, max_len: int = 300) -> str:
    t = (text or "").strip()
    t = t.strip('"“”「」『』')
    t = re.sub(r"^🤖\s*", "", t)
    if len(t) > max_len:
        t = t[:max_len].rstrip() + "…"
    return t
#!/usr/bin/env python3
"""微信自动回复助手（macOS / 微信 4.x / Weixin）。

架构：
- 轮询：后台截取微信窗口（不抢焦点）→ OCR 左侧会话列表 → 对比预览文本发现新消息
- 动作：仅当需要查看/回复时才激活微信 → 点会话 → OCR 消息 → 决策 → 粘贴 + 点 Send
- 控制台：在「文件传输助手」里发 /命令 即可远程控制（手机也能发）
- 配置：config.json；状态：state.json；日志：logs/agent.log

用法：
  python agent.py            # 前台运行
  python agent.py --once     # 只跑一轮（调试）
  python agent.py --inspect 名字 [名字...]   # 打开会话并打印 OCR 到的消息（调试）
  python agent.py --simulate-command "/状态"  # 不操作微信，打印命令回复
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import signal
import sys
import time

import ai_reply
import core
import weixin_ui

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")

log = logging.getLogger("wechat-agent")


def setup_logging(verbose: bool = False) -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(sh)
    fh = logging.handlers.RotatingFileHandler(
        os.path.join(LOG_DIR, "agent.log"), maxBytes=5 * 1024 * 1024, backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    log.addHandler(fh)


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"chats": {}, "global_replies": []}
    except Exception:
        log.warning("state.json 损坏，使用空状态")
        return {"chats": {}, "global_replies": []}


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def load_config_or_default() -> dict:
    if not os.path.exists(CONFIG_PATH):
        core.save_config(CONFIG_PATH, core.deep_merge(core.DEFAULT_CONFIG, {}))
        log.info("已生成默认配置 %s", CONFIG_PATH)
    return core.load_config(CONFIG_PATH)


class Agent:
    def __init__(self) -> None:
        self.cfg = load_config_or_default()
        self.state = load_state()
        self.state.setdefault("chats", {})
        self.state.setdefault("global_replies", [])
        self.runtime = {"last_poll_text": "—", "replies_this_hour": 0}
        self._last_control_hint = 0.0
        self._last_maint = 0.0
        self._maint_backoff = 600.0
        self._maint_missing: list[str] = []

    # ------------------------------------------------------------ persist
    def save_all(self) -> None:
        core.save_config(CONFIG_PATH, self.cfg)
        save_state(self.state)

    def _chat_state(self, key: str) -> dict:
        return self.state["chats"].setdefault(key, {})

    def _control_names(self) -> list[str]:
        name = self.cfg.get("control_chat") or core.DEFAULT_CONTROL_CHAT
        aliases = list(self.cfg.get("control_aliases") or [])
        out = [name]
        for a in aliases:
            if a not in out:
                out.append(a)
        return out

    def _find_control_row(self, rows: list[dict]):
        for alias in self._control_names():
            row = core.find_row(rows, alias)
            if row is not None:
                return row, alias
        return None, None

    def _ensure_rows_visible(self, wid: int, bounds: dict, rows: list[dict]) -> list[dict]:
        """配置里的会话不在可见列表里时，短暂把列表拉回顶部（每 10 分钟最多一次）。"""
        candidates = self._control_names() + list(self.cfg.get("chats", {}))
        missing = [n for n in candidates if core.find_row(rows, n) is None]
        if not missing:
            return rows
        now = time.time()
        if now - self._last_maint < self._maint_backoff:
            return rows
        self._last_maint = now
        # 同样的会话一直缺失（可能是名字写错/会话不存在）：逐步退避，避免频繁抢焦点
        if sorted(missing) == self._maint_missing:
            self._maint_backoff = min(self._maint_backoff * 2, 3600.0)
        else:
            self._maint_backoff = 600.0
            self._maint_missing = sorted(missing)
        log.info("会话不在可见列表里（%s），把会话列表拉回顶部", "、".join(missing[:5]))
        try:
            weixin_ui.activate()
            weixin_ui.sidebar_scroll_top(wid, bounds)
            rows = weixin_ui.read_sidebar(wid)
        except Exception as e:
            log.warning("整理会话列表失败：%s", e)
        return rows

    # ------------------------------------------------------------ poll
    def poll_once(self) -> None:
        prev_front = weixin_ui.frontmost_bundle()
        try:
            self._poll_cycle()
        finally:
            # 把焦点还给用户原来的应用（若我们把它抢过来了）
            try:
                if (
                    prev_front
                    and prev_front != weixin_ui.WECHAT_BUNDLE
                    and weixin_ui.is_frontmost()
                ):
                    weixin_ui.restore_frontmost(prev_front)
            except Exception as e:
                log.debug("恢复前台应用失败：%s", e)

    def _poll_cycle(self) -> None:
        wid, bounds = weixin_ui.ensure_window()
        rows = weixin_ui.read_sidebar(wid)
        self.runtime["last_poll_text"] = time.strftime("%H:%M:%S")
        self.runtime["replies_this_hour"] = core.replies_in_last_hour(
            self.state["global_replies"], time.time()
        )
        rows = self._ensure_rows_visible(wid, bounds, rows)

        # 1) 控制台（文件传输助手）
        self.handle_control(wid, bounds, rows)

        # 2) 被监听的聊天：预览变化才检查
        for name in list(self.cfg.get("chats", {})):
            rule = self.cfg["chats"][name]
            if not rule.get("enabled", True):
                continue
            row = core.find_row(rows, name)
            if row is None:
                continue  # 不在当前列表可见范围，跳过
            st = self._chat_state(name)
            prev = st.get("preview", "")
            cur = row["all_text"]
            if not st.get("baseline_done"):
                st["preview"] = cur
                st["baseline_done"] = True
                self.save_all()
                log.info("[%s] 记录初始预览（不回复旧消息）", name)
                continue
            if core.norm_text(prev) == core.norm_text(cur):
                continue
            st["preview"] = cur
            save_state(self.state)
            self.inspect_and_reply(wid, bounds, name, rule, st)

    # ------------------------------------------------------------ control chat
    def handle_control(self, wid: int, bounds: dict, rows: list[dict]) -> None:
        name = self.cfg.get("control_chat") or core.DEFAULT_CONTROL_CHAT
        row, matched = self._find_control_row(rows)
        if row is None:
            now = time.time()
            if now - self._last_control_hint > 600:
                self._last_control_hint = now
                log.info(
                    "控制台「%s」不在会话列表里。在手机微信给它发一条消息（如 /帮助）即可出现。",
                    name,
                )
            return
        st = self._chat_state("__control__")
        cur = row["all_text"]
        prev = st.get("preview", "")
        if not st.get("baseline_done"):
            st["preview"] = cur
            st["baseline_done"] = True
            save_state(self.state)
            return
        if core.norm_text(prev) == core.norm_text(cur):
            return
        st["preview"] = cur
        save_state(self.state)

        if not weixin_ui.open_chat(wid, bounds, matched):
            log.warning("控制台打开失败（%s）", matched)
            return
        msgs = weixin_ui.read_messages(wid)
        self.process_commands(wid, bounds, matched, msgs)

    def process_commands(self, wid: int, bounds: dict, name: str, msgs: list[dict]) -> None:
        st = self._chat_state("__control__")
        newest = msgs[-1]["text"] if msgs else ""
        anchor = st.get("last_seen_text", "")
        now = time.time()

        recent = [r for r in st.get("recent_commands", []) if now - r.get("ts", 0) < 600]
        seen = {core.norm_text(r["text"]) for r in recent}

        new_msgs: list[dict] = []
        if anchor:
            anchor_found = False
            for i in range(len(msgs) - 1, -1, -1):
                if core.fuzzy_same(msgs[i]["text"], anchor):
                    anchor_found = True
                    new_msgs = msgs[i + 1:]
                    break
            if not anchor_found:
                # 锚点丢了（消息被清空/OCR 抖动）：只处理明确的、近期没处理过的命令
                new_msgs = [
                    m for m in msgs
                    if core.parse_command(m["text"]) is not None
                    and core.norm_text(m["text"]) not in seen
                ]
        # anchor 为空 = 第一次处理该会话：不执行历史命令，只记锚点

        handled = []
        for m in new_msgs:
            text = m["text"]
            if core.is_bot_message(text):
                continue
            parsed = core.parse_command(text)
            if parsed is None:
                continue  # 自由文本（用户在文件传输助手的普通笔记）不处理
            verb, args = parsed
            response = core.apply_command(self.cfg, verb, args)
            handled.append(text)
            log.info("控制台命令：%s → %s", text, response.splitlines()[0])
            ok, detail = weixin_ui.send_text(wid, bounds, response)
            if not ok:
                log.warning("控制台回复发送失败：%s", detail)
            time.sleep(0.4)

        if newest:
            st["last_seen_text"] = newest
        if handled:
            for h in handled:
                recent.append({"text": h, "ts": now})
            st["recent_commands"] = recent[-20:]
            self.save_all()
        else:
            save_state(self.state)

    # ------------------------------------------------------------ replies
    def inspect_and_reply(self, wid: int, bounds: dict, name: str, rule: dict, st: dict) -> None:
        idle_need = float(self.cfg.get("only_when_idle_minutes", 0) or 0) * 60
        if idle_need and weixin_ui.idle_seconds() < idle_need:
            log.info("[%s] 用户正在使用电脑，跳过（only_when_idle_minutes）", name)
            return
        if not weixin_ui.open_chat(wid, bounds, name):
            log.info("[%s] 会话行不可点击，跳过", name)
            return
        if weixin_ui.has_chat_history_view(wid):
            log.warning("检测到聊天历史搜索视图，重置窗口")
            weixin_ui.reset_window()
            return
        msgs = weixin_ui.read_messages(wid)
        latest = core.latest_relevant(msgs)
        if latest is None:
            log.info("[%s] 没读到有效消息", name)
            return
        if latest["sender"] == "ME":
            log.info("[%s] 最新一条是自己发的，不回复", name)
            return
        if latest["sender"] != "OTHER":
            log.info("[%s] 无法判断发送者，跳过：%s", name, latest["text"][:20])
            return
        incoming = latest["text"]

        now = time.time()
        should, reason, reply = core.decide_reply(
            self.cfg, rule, st, now, incoming, self.state["global_replies"]
        )
        if not should:
            log.info("[%s] 不回复：%s（对方：%s）", name, reason, incoming[:20])
            core.note_incoming(st, incoming)
            save_state(self.state)
            return

        if reply is None:  # AI 生成
            try:
                reply = ai_reply.generate_reply(self.cfg, name, msgs)
            except ai_reply.AiError as e:
                log.warning("[%s] AI 生成失败：%s", name, e)
                fallback = (rule.get("reply") or "").strip()
                if fallback:
                    reply = fallback
                else:
                    core.note_incoming(st, incoming)
                    save_state(self.state)
                    return

        if self.cfg.get("dry_run"):
            log.info("[%s][dry_run] 将回复：%s", name, reply)
            core.note_incoming(st, incoming)
            save_state(self.state)
            return

        ok, detail = weixin_ui.send_text(wid, bounds, reply)
        if ok:
            core.note_reply_sent(st, now)
            core.note_incoming(st, incoming)
            self.state["global_replies"].append(now)
            self.save_all()
            log.info("[%s] 已回复「%s」← 对方「%s」（%s）", name, reply, incoming[:20], reason)
            time.sleep(0.5)
            self._refresh_preview(wid, name, st)
        else:
            log.warning("[%s] 发送失败：%s", name, detail)

    def _refresh_preview(self, wid: int, name: str, st: dict) -> None:
        try:
            rows = weixin_ui.read_sidebar(wid)
            row = core.find_row(rows, name)
            if row:
                st["preview"] = row["all_text"]
                save_state(self.state)
        except Exception as e:
            log.debug("刷新预览失败：%s", e)


# ---------------------------------------------------------------- debug cmds

def cmd_inspect(names: list[str]) -> None:
    wid, bounds = weixin_ui.ensure_window()
    for name in names:
        rows = weixin_ui.read_sidebar(wid)
        row = core.find_row(rows, name)
        if not row:
            weixin_ui.activate()
            weixin_ui.sidebar_scroll_top(wid, bounds)
            rows = weixin_ui.read_sidebar(wid)
            row = core.find_row(rows, name)
        print(f"\n=== {name} ===")
        if not row:
            print("  左侧列表里没找到")
            continue
        if not weixin_ui.open_chat(wid, bounds, name, rows):
            print("  打开失败")
            continue
        print("  标题:", weixin_ui.read_title(wid))
        msgs = weixin_ui.read_messages(wid)
        for m in msgs[-15:]:
            print(f"  [{m['sender']:<7}] y={m['y']:.3f} {m['text'][:60]}")
        print("  输入框当前内容:", repr(weixin_ui.read_input_text(wid)))


def cmd_simulate(text: str) -> None:
    cfg = load_config_or_default()
    parsed = core.parse_command(text)
    if not parsed:
        print("不是命令。")
        return
    verb, args = parsed
    print(core.apply_command(cfg, verb, args))


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="微信自动回复助手")
    ap.add_argument("--once", action="store_true", help="只跑一轮轮询")
    ap.add_argument("--inspect", nargs="+", metavar="NAME", help="打开会话并打印 OCR 消息（调试）")
    ap.add_argument("--simulate-command", metavar="TEXT", help="模拟一条控制台命令（不操作微信）")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    setup_logging(args.verbose)

    if args.simulate_command:
        cmd_simulate(args.simulate_command)
        return
    if args.inspect:
        cmd_inspect(args.inspect)
        return

    agent = Agent()
    log.info("微信助手启动。轮询间隔 %ss，监听 %d 个聊天",
             agent.cfg.get("poll_interval_sec", 20), len(agent.cfg.get("chats", {})))

    stop = {"flag": False}

    def _sig(_s, _f):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    if args.once:
        agent.poll_once()
        return

    while not stop["flag"]:
        try:
            agent.poll_once()
        except Exception as e:
            log.exception("轮询出错：%s", e)
        interval = max(5, int(agent.cfg.get("poll_interval_sec", 20)))
        for _ in range(interval * 10):
            if stop["flag"]:
                break
            time.sleep(0.1)
    agent.save_all()
    log.info("已退出。")


if __name__ == "__main__":
    main()
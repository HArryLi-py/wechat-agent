"""core.py 单元测试：python -m unittest discover -s tests -v"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core


class TestNorm(unittest.TestCase):
    def test_norm_name_strips_member_count(self):
        self.assertEqual(core.norm_name("My Group（23）"), "mygroup")
        self.assertEqual(core.norm_name("My Group(23)"), "mygroup")
        self.assertEqual(core.norm_name(" 母亲 "), "母亲")

    def test_fuzzy_same(self):
        self.assertTrue(core.fuzzy_same("收到，我稍后回复你。", "收到,我稍后回复你"))
        self.assertTrue(core.fuzzy_same("你好呀今天天气不错", "你好呀今天天气不错。"))
        self.assertFalse(core.fuzzy_same("你好", "完全不同的一句话"))

    def test_bot_message(self):
        self.assertTrue(core.is_bot_message("🤖 已暂停"))
        self.assertFalse(core.is_bot_message("abc"))


class TestParseCommand(unittest.TestCase):
    def test_slash_chinese(self):
        self.assertEqual(core.parse_command("/帮助"), ("help", []))
        self.assertEqual(core.parse_command("／帮助"), ("help", []))

    def test_watch_with_reply(self):
        verb, args = core.parse_command("/监听 张三 我稍后回复你")
        self.assertEqual(verb, "watch")
        self.assertEqual(args, ["张三", "我稍后回复你"])

    def test_bare_verb(self):
        self.assertEqual(core.parse_command("暂停"), ("pause", []))
        self.assertEqual(core.parse_command("状态"), ("status", []))

    def test_free_text_not_command(self):
        self.assertIsNone(core.parse_command("今天天气不错"))
        self.assertIsNone(core.parse_command(""))

    def test_unknown_slash(self):
        verb, args = core.parse_command("/foobar x")
        self.assertEqual(verb, "unknown")

    def test_english(self):
        self.assertEqual(core.parse_command("/watch Bob")[0], "watch")
        self.assertEqual(core.parse_command("list")[0], "list")


class TestApplyCommand(unittest.TestCase):
    def setUp(self):
        self.cfg = core.deep_merge(core.DEFAULT_CONFIG, {})

    def test_watch_and_unwatch(self):
        core.apply_command(self.cfg, "watch", ["张三", "收到"])
        self.assertIn("张三", self.cfg["chats"])
        self.assertEqual(self.cfg["chats"]["张三"]["reply"], "收到")
        core.apply_command(self.cfg, "unwatch", ["张三"])
        self.assertNotIn("张三", self.cfg["chats"])

    def test_setreply(self):
        core.apply_command(self.cfg, "watch", ["张三"])
        core.apply_command(self.cfg, "setreply", ["张三", "好的", "收到"])
        self.assertEqual(self.cfg["chats"]["张三"]["reply"], "好的 收到")

    def test_keyword(self):
        core.apply_command(self.cfg, "watch", ["李四"])
        msg = core.apply_command(self.cfg, "keyword", ["李四", "在吗", "=", "在的"])
        rule = self.cfg["chats"]["李四"]
        self.assertEqual(rule["mode"], "keyword")
        self.assertEqual(rule["keywords"]["在吗"], "在的")
        self.assertIn("关键词", msg)

    def test_cooldown(self):
        core.apply_command(self.cfg, "watch", ["王五"])
        core.apply_command(self.cfg, "cooldown", ["王五", "30"])
        self.assertEqual(self.cfg["chats"]["王五"]["cooldown_min"], 30)

    def test_pause_resume(self):
        core.apply_command(self.cfg, "pause", [])
        self.assertTrue(self.cfg["paused"])
        core.apply_command(self.cfg, "resume", [])
        self.assertFalse(self.cfg["paused"])

    def test_ai_toggle(self):
        core.apply_command(self.cfg, "watch", ["赵六"])
        core.apply_command(self.cfg, "ai", ["赵六", "开"])
        self.assertEqual(self.cfg["chats"]["赵六"]["mode"], "ai")
        core.apply_command(self.cfg, "ai", ["赵六", "关"])
        self.assertEqual(self.cfg["chats"]["赵六"]["mode"], "fixed")

    def test_help_contains_verbs(self):
        text = core.format_help()
        for kw in ("监听", "取消", "回复", "关键词", "冷却", "AI", "暂停"):
            self.assertIn(kw, text)


class TestOcrParsing(unittest.TestCase):
    def test_preview_rows_grouping(self):
        lines = [
            ("妈妈", 0.12, 0.932, 0.10, 0.14),
            ("21:29", 0.19, 0.913, 0.17, 0.20),
            ("好的", 0.15, 0.890, 0.12, 0.18),
            ("爸爸", 0.12, 0.845, 0.10, 0.14),
            ("在吗", 0.16, 0.826, 0.13, 0.19),
            ("Search", 0.18, 0.965, 0.13, 0.22),  # 搜索框，应排除
            ("Send", 0.95, 0.041, 0.93, 0.97),    # 聊天区，应排除
        ]
        rows = core.preview_rows(lines)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "妈妈")
        self.assertIn("21:29", rows[0]["all_text"])
        self.assertEqual(rows[1]["name"], "爸爸")

    def test_find_row(self):
        rows = [
            {"name": "妈妈", "all_text": "妈妈 21:29 好的", "y": 0.93, "cx": 0.12},
            {"name": "爸爸", "all_text": "爸爸 在吗", "y": 0.84, "cx": 0.12},
        ]
        self.assertIsNotNone(core.find_row(rows, "妈妈"))
        self.assertIsNone(core.find_row(rows, "不存在"))

    def test_parse_messages_sender(self):
        lines = [
            ("你好啊", 0.42, 0.80, 0.33, 0.51),      # 左侧 → OTHER
            ("我很好", 0.80, 0.75, 0.62, 0.96),      # 右侧 → ME
            ("2026年11月15日 16:42", 0.50, 0.90, 0.40, 0.60),  # 居中 → UNKNOWN
        ]
        msgs = core.parse_messages(lines)
        by_text = {m["text"]: m["sender"] for m in msgs}
        self.assertEqual(by_text["你好啊"], "OTHER")
        self.assertEqual(by_text["我很好"], "ME")
        self.assertEqual(by_text["2026年11月15日 16:42"], "UNKNOWN")

    def test_latest_relevant_skips_system(self):
        msgs = [
            {"sender": "UNKNOWN", "text": "You recalled a message", "y": 0.8},
            {"sender": "OTHER", "text": "在吗", "y": 0.75},
        ]
        m = core.latest_relevant(msgs)
        self.assertEqual(m["text"], "在吗")


class TestDecideReply(unittest.TestCase):
    def setUp(self):
        self.cfg = core.deep_merge(core.DEFAULT_CONFIG, {})
        self.rule = core.deep_merge(core.DEFAULT_RULE, {"reply": "收到"})
        self.state = {}
        self.now = time.time()

    def test_fixed_reply(self):
        ok, reason, reply = core.decide_reply(
            self.cfg, self.rule, self.state, self.now, "你好", []
        )
        self.assertTrue(ok)
        self.assertEqual(reply, "收到")

    def test_paused_blocks(self):
        self.cfg["paused"] = True
        ok, _, _ = core.decide_reply(self.cfg, self.rule, self.state, self.now, "你好", [])
        self.assertFalse(ok)

    def test_cooldown_blocks(self):
        self.state["last_reply_ts"] = self.now - 60  # 1 分钟前
        ok, reason, _ = core.decide_reply(
            self.cfg, self.rule, self.state, self.now, "你好", []
        )
        self.assertFalse(ok)
        self.assertIn("冷却", reason)

    def test_cooldown_passed(self):
        self.state["last_reply_ts"] = self.now - 3600
        ok, _, _ = core.decide_reply(self.cfg, self.rule, self.state, self.now, "你好", [])
        self.assertTrue(ok)

    def test_global_rate_limit(self):
        times = [self.now - 100] * 20
        ok, reason, _ = core.decide_reply(
            self.cfg, self.rule, self.state, self.now, "你好", times
        )
        self.assertFalse(ok)
        self.assertIn("上限", reason)

    def test_repeat_guard(self):
        self.state["last_incoming_text"] = "在吗"
        self.state["repeat_count"] = 2
        ok, reason, _ = core.decide_reply(
            self.cfg, self.rule, self.state, self.now, "在吗", []
        )
        self.assertFalse(ok)

    def test_keyword_mode(self):
        rule = core.deep_merge(
            core.DEFAULT_RULE, {"mode": "keyword", "keywords": {"在吗": "在的"}}
        )
        ok, _, reply = core.decide_reply(self.cfg, rule, {}, self.now, "你在吗？", [])
        self.assertTrue(ok)
        self.assertEqual(reply, "在的")
        ok2, _, _ = core.decide_reply(self.cfg, rule, {}, self.now, "今天天气", [])
        self.assertFalse(ok2)

    def test_ai_mode(self):
        rule = core.deep_merge(core.DEFAULT_RULE, {"mode": "ai"})
        ok, _, reply = core.decide_reply(self.cfg, rule, {}, self.now, "你好", [])
        self.assertFalse(ok)  # ai 未启用
        self.cfg["ai"]["enabled"] = True
        ok, _, reply = core.decide_reply(self.cfg, rule, {}, self.now, "你好", [])
        self.assertTrue(ok)
        self.assertIsNone(reply)  # 需要 AI 生成

    def test_quiet_hours(self):
        self.cfg["quiet_hours"] = {"start": "00:00", "end": "23:59"}
        fake = time.localtime(time.time())
        self.assertTrue(core.in_quiet_hours(self.cfg, fake))

    def test_quiet_hours_cross_midnight(self):
        self.cfg["quiet_hours"] = {"start": "23:00", "end": "08:00"}
        t = time.struct_time((2026, 1, 1, 2, 0, 0, 0, 0, -1))
        self.assertTrue(core.in_quiet_hours(self.cfg, t))
        t2 = time.struct_time((2026, 1, 1, 12, 0, 0, 0, 0, -1))
        self.assertFalse(core.in_quiet_hours(self.cfg, t2))

    def test_note_incoming_repeat(self):
        st = {}
        core.note_incoming(st, "在吗")
        core.note_incoming(st, "在吗")
        self.assertEqual(st["repeat_count"], 1)
        core.note_incoming(st, "别的话")
        self.assertEqual(st["repeat_count"], 0)


class TestAiHelpers(unittest.TestCase):
    def test_build_ai_messages(self):
        cfg = core.deep_merge(core.DEFAULT_CONFIG, {})
        msgs = [
            {"sender": "OTHER", "text": "你好", "y": 0.8},
            {"sender": "ME", "text": "你好呀", "y": 0.75},
            {"sender": "OTHER", "text": "在干嘛", "y": 0.7},
        ]
        out = core.build_ai_messages(cfg, "张三", msgs)
        self.assertEqual(out[0]["role"], "system")
        self.assertEqual(out[1], {"role": "user", "content": "你好"})
        self.assertEqual(out[2], {"role": "assistant", "content": "你好呀"})
        self.assertEqual(out[3], {"role": "user", "content": "在干嘛"})

    def test_clean_ai_reply(self):
        self.assertEqual(core.clean_ai_reply('"你好呀"'), "你好呀")
        self.assertEqual(core.clean_ai_reply("🤖 好的"), "好的")
        self.assertTrue(core.clean_ai_reply("x" * 400).endswith("…"))


if __name__ == "__main__":
    unittest.main()
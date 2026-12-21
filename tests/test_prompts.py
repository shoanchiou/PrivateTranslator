"""Golden provider messages, sampling options and retry policy. No model or network."""
import unittest
from collections import deque
from unittest.mock import AsyncMock, Mock

from core.providers import PromptBuilder, RunawayLoopError, build_general_messages, default_profiles
from core.translator import Translator, _opts_for_style

TEXT = " 星宮先輩、おはよう。 "
HISTORY = [("前", "之前"), ("昨日", "昨天")]
TERMS = [("星宮先輩", "星宮學姊"), ("星宮", "星宮")]


def msg(role, content):
    return {"role": role, "content": content}


# One retained history turn plus both glossary entries, in caller-supplied order.
EXPECTED = {
    "sakura": [
        msg("system", "你是一个轻小说翻译模型，可以流畅通顺地以日本轻小说的风格将日文翻译成简体中文，"
                      "并联系上下文正确使用人称代词，不擅自添加原文中没有的代词。"),
        msg("user", "将下面的日文文本翻译成中文：昨日"),
        msg("assistant", "昨天"),
        msg("user", "根据以下术语表（可以为空）：\n星宮先輩->星宮學姊\n星宮->星宮\n\n"
                    "将下面的日文文本翻译成中文：星宮先輩、おはよう。"),
    ],
    "galtransl": [
        msg("system", "你是一个视觉小说翻译模型，可以通顺地使用给定的术语表以指定的风格将日文翻译成简体中文，"
                      "并联系上下文正确使用人称代词，注意不要混淆使役态和被动态的主语和宾语，"
                      "不要擅自添加原文中没有的特殊符号，也不要擅自增加或减少换行。"),
        msg("user", "历史翻译：\n昨日\n昨天\n\n参考以下术语表（可为空，格式为src->dst #备注）：\n"
                    "星宮先輩->星宮學姊\n星宮->星宮\n\n"
                    "根据以上术语表的对应关系和备注，结合历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                    "星宮先輩、おはよう。"),
    ],
    "general": [
        msg("system", "你是一位專業的翻譯人員，請將輸入的原文自然、準確地翻譯成簡體中文"
                      "（後續會統一轉換為台灣繁體中文），嚴格遵守提供的術語表與上下文，"
                      "僅輸出譯文，不添加任何解釋、標註或多餘換行。"),
        msg("user", "請翻譯以下文字：\n昨日"),
        msg("assistant", "昨天"),
        msg("user", "術語表（請嚴格遵守）：\n星宮先輩 -> 星宮學姊\n星宮 -> 星宮\n\n"
                    "請翻譯以下文字：\n星宮先輩、おはよう。"),
    ],
}


class PromptTests(unittest.TestCase):
    def test_full_messages_turns_and_exact_budget(self):
        for style, expected in EXPECTED.items():
            with self.subTest(style=style):
                size = sum(len(m["content"]) for m in expected)
                history = deque(HISTORY)
                build = PromptBuilder.build_messages
                for turns, budget in [(1, 9999), (2, size)]:
                    self.assertEqual(build(style, TEXT, history, TERMS, turns, budget),
                                     (expected, HISTORY[-1:]))
                trimmed, used = build(style, TEXT, history, TERMS, 2, size - 1)
                self.assertEqual(used, [])
                self.assertEqual(trimmed, [expected[0], msg("user", expected[-1]["content"].removeprefix(
                    "历史翻译：\n昨日\n昨天\n\n"))])
                self.assertEqual(list(history), HISTORY)
        self.assertEqual(build_general_messages(TEXT, HISTORY, TERMS, 1), (EXPECTED["general"], HISTORY[-1:]))

    def test_no_glossary_or_history_and_zero_budget(self):
        bare = {
            "sakura": "将下面的日文文本翻译成中文：星宮先輩、おはよう。",
            "galtransl": "根据以上历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n星宮先輩、おはよう。",
            "general": "請翻譯以下文字：\n星宮先輩、おはよう。",
        }
        for style, text in bare.items():
            with self.subTest(style=style):
                actual = PromptBuilder.build_messages(style, TEXT, HISTORY, [], 0, 0)
                self.assertEqual(actual, ([EXPECTED[style][0], msg("user", text)], []))

    def test_generation_options(self):
        for style in EXPECTED:
            for live in (True, False):
                for retry in (True, False):
                    with self.subTest(style=style, live=live, retry=retry):
                        sakura = style == "sakura"
                        opts = dict(temperature=0.3 if retry else 0.1,
                                    top_p=0.85 if retry else (0.6 if sakura else 0.8),
                                    num_predict=256 if live or sakura else 768)
                        opts["repeat_penalty"] = (1.2 if retry else 1.12) if sakura else (1.18 if retry else 1.05)
                        if sakura or (style == "galtransl" and retry):
                            opts["repeat_last_n"] = 64
                        self.assertEqual(_opts_for_style(style, live, retry), opts)


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_runaway_or_echo_retries_once_without_history(self):
        profile = default_profiles()[0]
        for first, runaway in [(RunawayLoopError("啊" * 24), True), (("不要" * 8, "stop", 7), True),
                               (("昨天", "stop", 7), False)]:
            with self.subTest(first=first):
                tr = Translator.__new__(Translator)
                tr._cc = tr._cc_t2s = Mock()
                tr._cc.convert.side_effect = lambda s: s
                tr._invoke_provider = AsyncMock(side_effect=[first, ("早安", "stop", 8)])
                result = await tr._execute_provider_translation(profile, TEXT, HISTORY, TERMS, 1, 9999, False, 5)
                self.assertEqual(result[:3], ("早安", "早安", False))
                initial, retry = tr._invoke_provider.await_args_list
                self.assertEqual(initial.kwargs["messages"], EXPECTED["sakura"])
                self.assertEqual(retry.kwargs["messages"], [EXPECTED["sakura"][0], EXPECTED["sakura"][-1]])
                self.assertEqual(retry.kwargs["options"], _opts_for_style("sakura", False, runaway))

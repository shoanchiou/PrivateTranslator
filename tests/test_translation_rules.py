"""Characterize translation rules without loading a translator or language model."""
import unittest
from unittest.mock import Mock

from core.translator import (
    Translator,
    _clean_output,
    _echoes_history,
    _has_runaway_loop,
    _split_long_line,
    convert_to_tw_with_glossary,
)


class TranslationRuleTests(unittest.TestCase):
    def test_runaway_vs_genuine_repetition(self):
        for unit, count in [("啊", 10), ("等等", 5), ("不要", 5)]:
            with self.subTest(unit=unit):
                phrase = unit * count
                self.assertTrue(_has_runaway_loop(phrase, "待って"))
                self.assertFalse(_has_runaway_loop(phrase, phrase))
        self.assertFalse(_has_runaway_loop("……！？" * 4, "えっ"))

    def test_natural_split_and_unsafe_line(self):
        self.assertEqual(_split_long_line(" 甲。乙！丙？ ", 4), ["甲。乙！", "丙？"])
        self.assertEqual(_split_long_line("ABC、DEF，G", 4), ["ABC、", "DEF，", "G"])
        self.assertEqual(_split_long_line("abcdef", 3), ["abcdef"])
        with self.assertRaises(ValueError):
            _split_long_line("abcdefg", 3)

    def test_latin_word_boundaries_survive_chunking(self):
        source = "The meeting starts at eight, please bring the agenda."
        chunks = _split_long_line(source, 20)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), source)

    def test_echo_including_short_repeat(self):
        history = [("また明日", "明天再見"), ("はい", "好")]
        self.assertTrue(_echoes_history("明天再見，我走了", history, "行きます"))
        self.assertTrue(_echoes_history("好", history, "別の文"))
        self.assertFalse(_echoes_history("好", history, "はい"))
        self.assertFalse(_echoes_history("大家好", history, "こんにちは"))

    def test_cleaning_labels_quotes_and_multiline(self):
        self.assertEqual(_clean_output("譯文：「好」", "はい"), ("好", False))
        self.assertEqual(_clean_output("「好」", "「はい」"), ("「好」", False))
        self.assertEqual(_clean_output("甲\n乙", "はい"), ("甲\n乙", True))

    def test_longest_match_and_traditional_target_protection(self):
        glossary = {"星宮": "星宮", "星宮先輩": "星宮學姊"}
        self.assertEqual(Translator._matched_glossary("星宮先輩", glossary), [("星宮先輩", "星宮學姊")])
        tw = Mock()
        tw.convert.side_effect = lambda s: s.replace("宫", "宮").replace("学姐", "學姐").replace("来", "來")
        simplified = Mock()
        simplified.convert.side_effect = lambda s: s.replace("宮", "宫").replace("學姊", "学姐")
        result = convert_to_tw_with_glossary("星宫学姐来了", glossary, tw, simplified)
        self.assertEqual(result, "星宮學姊來了")

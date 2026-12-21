"""Provider prompts, history budgets and generation parameters."""
from __future__ import annotations

from collections import deque
from typing import Any

SAKURA_SYS = (
    "你是一个轻小说翻译模型，可以流畅通顺地以日本轻小说的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，不擅自添加原文中没有的代词。"
)

# Official GalTransl-v4-4B-2601 / Sakura-GalTransl-7B-v3.7 system prompt.
GALTRANSL_SYS = (
    "你是一个视觉小说翻译模型，可以通顺地使用给定的术语表以指定的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，注意不要混淆使役态和被动态的主语和宾语，"
    "不要擅自添加原文中没有的特殊符号，也不要擅自增加或减少换行。"
)

GENERAL_SYS = (
    "你是一位專業的翻譯人員，請將輸入的原文自然、準確地翻譯成簡體中文"
    "（後續會統一轉換為台灣繁體中文），嚴格遵守提供的術語表與上下文，"
    "僅輸出譯文，不添加任何解釋、標註或多餘換行。"
)


class PromptBuilder:
    """Single shared prompt/message builder for sakura, galtransl, and general multilingual styles."""

    @staticmethod
    def build_messages(
        style: str,
        text: str,
        history: list[tuple[str, str]] | deque[tuple[str, str]] | None,
        matched_glossary: list[tuple[str, str]],
        max_turns: int,
        char_budget: int,
    ) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
        effective_hist = list(history)[-max_turns:] if (history and max_turns > 0) else []
        while True:
            if style == "general":
                messages = PromptBuilder._general_messages(text, effective_hist, matched_glossary)
            elif style == "galtransl":
                messages = PromptBuilder._galtransl_messages(text, effective_hist, matched_glossary)
            else:
                messages = PromptBuilder._sakura_messages(text, effective_hist, matched_glossary)
            total_chars = sum(len(m["content"]) for m in messages)
            if total_chars <= char_budget or not effective_hist:
                return messages, effective_hist
            effective_hist = effective_hist[1:]

    @staticmethod
    def _sakura_messages(
        text: str,
        hist: list[tuple[str, str]],
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [{"role": "system", "content": SAKURA_SYS}]
        for src, dst in hist:
            s = (src or "").strip()
            d = (dst or "").strip()
            if s and d:
                messages.append({"role": "user", "content": "将下面的日文文本翻译成中文：" + s})
                messages.append({"role": "assistant", "content": d})
        if matched_glossary:
            gloss_lines = "\n".join(f"{src}->{dst}" for src, dst in matched_glossary)
            user_content = (
                "根据以下术语表（可以为空）：\n"
                + gloss_lines
                + "\n\n将下面的日文文本翻译成中文："
                + text.strip()
            )
        else:
            user_content = "将下面的日文文本翻译成中文：" + text.strip()
        messages.append({"role": "user", "content": user_content})
        return messages

    @staticmethod
    def _galtransl_messages(
        text: str,
        hist: list[tuple[str, str]],
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        parts: list[str] = []
        recent = [
            f"{src}\n{dst}"
            for src, dst in hist
            if (src or "").strip() and (dst or "").strip()
        ]
        if recent:
            parts.append("历史翻译：\n" + "\n".join(recent))
        if matched_glossary:
            gloss_block = "\n".join(f"{src}->{dst}" for src, dst in matched_glossary)
            parts.append("参考以下术语表（可为空，格式为src->dst #备注）：\n" + gloss_block)
            parts.append(
                "根据以上术语表的对应关系和备注，结合历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                + text.strip()
            )
        else:
            parts.append(
                "根据以上历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                + text.strip()
            )
        return [
            {"role": "system", "content": GALTRANSL_SYS},
            {"role": "user", "content": "\n\n".join(parts)},
        ]

    @staticmethod
    def _general_messages(
        text: str,
        hist: list[tuple[str, str]],
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [{"role": "system", "content": GENERAL_SYS}]
        for src, dst in hist:
            s = (src or "").strip()
            d = (dst or "").strip()
            if s and d:
                messages.append({"role": "user", "content": "請翻譯以下文字：\n" + s})
                messages.append({"role": "assistant", "content": d})
        if matched_glossary:
            gloss_lines = "\n".join(f"{s} -> {d}" for s, d in matched_glossary)
            user_content = f"術語表（請嚴格遵守）：\n{gloss_lines}\n\n請翻譯以下文字：\n{text.strip()}"
        else:
            user_content = "請翻譯以下文字：\n" + text.strip()
        messages.append({"role": "user", "content": user_content})
        return messages


def build_general_messages(
    text: str,
    history: deque[tuple[str, str]] | list[tuple[str, str]] | None,
    matched_glossary: list[tuple[str, str]],
    max_turns: int = 4,
    char_budget: int = 1600,
) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
    """Compatibility helper delegating to PromptBuilder."""
    return PromptBuilder.build_messages("general", text, history, matched_glossary, max_turns, char_budget)


_SAKURA_DEFAULT_OPTS: dict[str, Any] = {
    "temperature": 0.1,
    "top_p": 0.6,
    "repeat_penalty": 1.12,
    "repeat_last_n": 64,
    "num_predict": 256,
}
_SAKURA_LOOP_RETRY_OPTS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.20,
    "repeat_last_n": 64,
    "num_predict": 256,
}
_GALTRANSL_DEFAULT_OPTS: dict[str, Any] = {
    "temperature": 0.1,
    "top_p": 0.8,
    "repeat_penalty": 1.05,
    "num_predict": 768,
}
_GALTRANSL_LOOP_RETRY_OPTS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.18,
    "repeat_last_n": 64,
    "num_predict": 768,
}
_GENERAL_DEFAULT_OPTS: dict[str, Any] = {
    "temperature": 0.1,
    "top_p": 0.8,
    "repeat_penalty": 1.05,
    "num_predict": 768,
}
_GENERAL_LOOP_RETRY_OPTS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.18,
    "num_predict": 768,
}


def generation_options(style: str, is_live: bool, loop_retry: bool) -> dict[str, Any]:
    if style == "galtransl":
        base = dict(_GALTRANSL_LOOP_RETRY_OPTS if loop_retry else _GALTRANSL_DEFAULT_OPTS)
        if is_live:
            base["num_predict"] = min(base["num_predict"], 256)
        return base
    if style == "general":
        base = dict(_GENERAL_LOOP_RETRY_OPTS if loop_retry else _GENERAL_DEFAULT_OPTS)
        if is_live:
            base["num_predict"] = min(base["num_predict"], 256)
        return base
    return dict(_SAKURA_LOOP_RETRY_OPTS if loop_retry else _SAKURA_DEFAULT_OPTS)

"""Pure translation quality, segmentation and glossary rules."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from opencc import OpenCC

_LEADING_LABEL_RE = re.compile(r"^(?:译文|譯文|翻译|翻譯|中文|翻译结果|翻譯結果)\s*[:：]\s*")
_WRAP_QUOTES = (
    ('"', '"'),
    ("“", "”"),
    ("「", "」"),
    ("『", "』"),
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？…!?])")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[、，；,;])|(?<=\s)(?=\S)")
_RUNAWAY_CHAR_RE = re.compile(r"([^\s…。.!！?？~〜ー―\-])\1{9,}")
_RUNAWAY_UNIT_RE = re.compile(r"([^\s…。.!！?？~〜ー―\-]{1,16}?)\1{4,}")
_COMPACT_WS_RE = re.compile(r"\s+")


def clean_output(text: str, source_text: str) -> tuple[str, bool]:
    """Return (cleaned_text, suspicious_multiline)."""
    out = text.strip()
    out = _LEADING_LABEL_RE.sub("", out).strip()
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    suspicious_multiline = len(lines) > 1 and ("\n" not in source_text.strip())
    if lines:
        out = lines[0] if len(lines) == 1 else out
    src = source_text.strip()
    for left, right in _WRAP_QUOTES:
        if (
            len(out) >= 2
            and out.startswith(left)
            and out.endswith(right)
            and not (src.startswith(left) and src.endswith(right))
        ):
            out = out[len(left) : -len(right)].strip()
    return out, suspicious_multiline


def has_runaway_loop(output_text: str, source_text: str) -> bool:
    """Detect pathological token/phrase repetition loops without suppressing legitimate dialogue."""
    compact = _COMPACT_WS_RE.sub("", output_text or "")
    if len(compact) < 10:
        return False
    src_compact = _COMPACT_WS_RE.sub("", source_text or "")

    for m in _RUNAWAY_CHAR_RE.finditer(compact):
        ch = m.group(1)
        if src_compact.count(ch) < 8:
            return True

    for m in _RUNAWAY_UNIT_RE.finditer(compact):
        unit = m.group(1)
        if src_compact.count(unit) < 4:
            return True

    if len(compact) >= max(48, len(src_compact) * 4):
        bigrams = [compact[i : i + 2] for i in range(len(compact) - 1)]
        if bigrams and (len(set(bigrams)) / len(bigrams)) < 0.35:
            return True

    return False


def echoes_history(
    output_text: str,
    history: list[tuple[str, str]] | None,
    current_src: str = "",
) -> bool:
    if not history or not output_text:
        return False
    out_clean = output_text.strip()
    cur_src_clean = current_src.strip()
    for src, dst in history:
        src_clean = (src or "").strip()
        dst_clean = (dst or "").strip()
        if (dst_clean and len(dst_clean) >= 4 and dst_clean in out_clean) or (
            src_clean and len(src_clean) >= 4 and src_clean in out_clean
        ):
            return True
        if dst_clean and out_clean == dst_clean and cur_src_clean != src_clean:
            return True
    return False


def split_long_line(text: str, max_chars: int) -> list[str]:
    """Split an overly long single line on natural sentence/clause boundaries."""
    src = text.strip()
    if not src:
        return []
    if len(src) <= max_chars:
        return [src]

    hard_limit = max_chars * 2
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(src) if s]
    parts: list[str] = []
    for sent in sentences:
        if len(sent) <= max_chars:
            parts.append(sent)
            continue
        clauses = [c for c in _CLAUSE_SPLIT_RE.split(sent) if c]
        for clause in clauses:
            if len(clause) > hard_limit:
                raise ValueError("單行文字過長且無自然斷句點，無法安全切分翻譯")
            parts.append(clause)

    chunks: list[str] = []
    current = ""
    for part in parts:
        if not current:
            current = part
        elif len(current) + len(part) <= max_chars:
            current += part
        else:
            chunks.append(current)
            current = part
    if current:
        chunks.append(current)

    for chunk in chunks:
        if len(chunk) > hard_limit:
            raise ValueError("單行文字過長且無自然斷句點，無法安全切分翻譯")
    return chunks


def convert_to_tw_with_glossary(
    text: str,
    glossary: dict[str, str],
    cc: OpenCC,
    cc_t2s: OpenCC | None = None,
) -> str:
    """Protect glossary targets deterministically without placeholder tokens or PUA collisions."""
    if not text:
        return ""
    raw_targets = sorted(
        {v.strip() for v in glossary.values() if isinstance(v, str) and v.strip()},
        key=lambda s: (-len(s), s),
    )
    if not raw_targets:
        return cc.convert(text)

    alias_to_target: dict[str, str] = {t: t for t in raw_targets}
    if cc_t2s is not None:
        simp_groups: dict[str, set[str]] = defaultdict(set)
        for target in raw_targets:
            simp = cc_t2s.convert(target).strip()
            if simp:
                simp_groups[simp].add(target)
        for simp, targets in sorted(simp_groups.items(), key=lambda kv: (-len(kv[0]), kv[0])):
            if simp not in alias_to_target and len(targets) == 1:
                alias_to_target[simp] = next(iter(targets))

    keys = sorted(alias_to_target.keys(), key=lambda s: (-len(s), s))
    occupied = [False] * len(text)
    spans: list[tuple[int, int, str]] = []
    for key in keys:
        start = 0
        klen = len(key)
        canonical = alias_to_target[key]
        while True:
            idx = text.find(key, start)
            if idx == -1:
                break
            end = idx + klen
            if not any(occupied[idx:end]):
                for pos in range(idx, end):
                    occupied[pos] = True
                spans.append((idx, end, canonical))
            start = idx + 1

    if not spans:
        return cc.convert(text)

    spans.sort(key=lambda item: item[0])
    out: list[str] = []
    cursor = 0
    for s, e, val in spans:
        if s > cursor:
            out.append(cc.convert(text[cursor:s]))
        out.append(val)
        cursor = e
    if cursor < len(text):
        out.append(cc.convert(text[cursor:]))
    return "".join(out)


def matched_glossary(ja_text: str, glossary: dict[str, str]) -> list[tuple[str, str]]:
    occupied = [False] * len(ja_text)
    matched: list[tuple[str, str]] = []
    for src in sorted(glossary.keys(), key=lambda s: (-len(s), s)):
        found_any = False
        start = 0
        slen = len(src)
        while True:
            idx = ja_text.find(src, start)
            if idx == -1:
                break
            end = idx + slen
            if not any(occupied[idx:end]):
                for pos in range(idx, end):
                    occupied[pos] = True
                found_any = True
            start = idx + 1
        if found_any:
            matched.append((src, glossary[src]))
    return matched

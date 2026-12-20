# -*- coding: utf-8 -*-
"""Zero-dependency subtitle/lyric/text parser & exporter with integer-millisecond timing and exact LRC preservation."""
from __future__ import annotations

import codecs
import html
import re
from dataclasses import dataclass

ALLOWED_ENCODINGS = ("auto", "utf-8", "utf-8-sig", "utf-16", "cp932", "euc_jp", "cp950", "gb18030")

_COMMON_CJK = frozenset(
    "，。！？、：「」“”一是在有了個个不我他她你們们的到說说就也和都要這这會会能讓让"
    "對对上來来還还沒没什麼么好大那去為为呢是但真很太只把吧知道嗎吗可以怎看現现已"
    "經经多愛爱生下人誰谁天世界時时间間想出再見见自心中日小它地著着過过要走做年今"
    "文歌詞词音樂乐字電影电视視幕語语國国繁體体簡简臺台灣湾測试試测翻譯译漢汉"
    "のにはをがとでたもてなますだですいるないこともの私君彼彼女先輩"
)
_JP_PUNCT = frozenset("「」『』、。！？・ー〜…（）")

_TIME = r"(?:\d{1,7}:)?\d{1,2}:[0-5]\d(?:[.,]\d{1,3})?"
_TIMING_RE = re.compile(rf"({_TIME})[ \t]*-->[ \t]*({_TIME})(?:[ \t].*)?")
_LYRIC_TAG_RE = re.compile(r"\[(\d{1,8}:[0-5]\d)(?:[.:](\d{1,3}))?\]")
_LRC_HEADER_RE = re.compile(r"^[ \t]*\[(ti|ar|al|by|au|length|re|ve|offset):[^\]]*\][ \t]*$", re.IGNORECASE)
_LRC_OFFSET_RE = re.compile(r"^[ \t]*\[offset:[ \t]*([+-]?\d{1,9})\][ \t]*$", re.IGNORECASE)
_ENHANCED_LRC_TIME_RE = re.compile(r"<\d{1,8}:[0-5]\d(?:[.:]\d{1,3})?>")
_MARKUP_RE = re.compile(
    rf"</?(?:b|i|u|s|font|ruby|rt|v|c|lang|strong|em|span)(?=[\s.>/])[^<>\n]*>"
    rf"|<{_TIME}>|\{{\\[^{{}}\n]*\}}",
    re.IGNORECASE,
)


@dataclass(slots=True)
class Cue:
    id: int
    start_ms: int | None
    end_ms: int | None
    text: str
    translation: str = ""
    truncated: bool = False
    error: str | None = None


@dataclass(slots=True)
class LrcEvent:
    raw_tags: list[str]
    times_ms: list[int]
    cue_id: int | None


@dataclass(slots=True)
class SubtitleDocument:
    source_format: str  # "srt" | "vtt" | "lrc" | "txt" | "media"
    detected_encoding: str
    cues: list[Cue]
    txt_lines: list[tuple[str, int | None]] | None = None
    txt_trailing_newline: bool = True
    lrc_headers: list[str] | None = None
    lrc_events: list[LrcEvent] | None = None
    lrc_offset_ms: int = 0


def _score_decoded_text(text: str) -> int:
    sample = text[:32768]
    score = 0
    for ch in sample:
        code = ord(ch)
        if ch in ("\t", "\n", "\r"):
            continue
        if code < 0x20 or (0x7F <= code <= 0x9F):
            score -= 8
        elif 0xE000 <= code <= 0xF8FF:
            score -= 6
        elif ch == "\ufffd" or (0xFF61 <= code <= 0xFF9F):
            score -= 3
        elif 0x3040 <= code <= 0x30FF:
            score += 3
        elif ch in _JP_PUNCT:
            score += 2
        elif ch in _COMMON_CJK:
            score += 1
        elif 0x4E00 <= code <= 0x9FFF:
            score += 0
    return score


def decode_text(data: bytes, encoding: str = "auto") -> tuple[str, str]:
    """Decode bytes to (text, detected_encoding) supporting UTF-*, CP932, EUC-JP, CP950, and GB18030."""
    enc = (encoding or "auto").strip().lower()
    if enc not in ALLOWED_ENCODINGS:
        raise ValueError(f"不支援的編碼：{encoding}")

    if enc != "auto":
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError as exc:
            raise ValueError(f"無法以 {enc} 解碼檔案內容，請改選其他編碼或存為 UTF-8。") from exc

    for markers, bom_enc in (
        ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
        ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
        ((codecs.BOM_UTF8,), "utf-8-sig"),
    ):
        if data.startswith(markers):
            try:
                return data.decode(bom_enc), bom_enc
            except UnicodeDecodeError as exc:
                raise ValueError("檔案的 Unicode 編碼不完整，請重新儲存為 UTF-8。") from exc

    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    candidates: list[tuple[int, str, str]] = []
    # Fixed priority order breaks ties cleanly: Japanese legacy -> Traditional Chinese -> Simplified Chinese.
    for cand_enc in ("cp932", "euc_jp", "cp950", "gb18030"):
        try:
            decoded = data.decode(cand_enc)
        except UnicodeDecodeError:
            continue
        candidates.append((_score_decoded_text(decoded), cand_enc, decoded))

    if not candidates:
        raise ValueError("無法自動辨識檔案編碼，請手動指定編碼或儲存為 UTF-8。")

    best_score, best_enc, best_text = max(candidates, key=lambda item: item[0])
    # In Python, max() keeps the first item on ties; our tuple order already favors cp932 > euc_jp > cp950 > gb18030.
    _ = best_score
    return best_text, best_enc


def _to_ms(stamp: str) -> int:
    time_part, _, fraction = stamp.replace(",", ".").partition(".")
    parts = ("0:" + time_part).split(":")[-3:]
    hours, minutes, seconds = (int(p) for p in parts)
    if minutes >= 60 and time_part.count(":") > 1:
        raise ValueError(f"字幕時間格式錯誤（{stamp}）。")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + int(fraction.ljust(3, "0")[:3])


def _clean_markup(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<rt>[^<>]*</rt>", "", text, flags=re.IGNORECASE)
    text = html.unescape(_MARKUP_RE.sub("", text))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _parse_timed_blocks(text: str, fmt: str, detected_encoding: str) -> SubtitleDocument:
    cues: list[Cue] = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = block.strip().splitlines()
        if not lines or lines[0].split()[0] in ("NOTE", "STYLE", "REGION"):
            continue
        timings = [i for i, line in enumerate(lines) if "-->" in line and re.match(r"^\s*\d+:", line)]
        for n, idx in enumerate(timings):
            match = _TIMING_RE.fullmatch(lines[idx].strip())
            if not match:
                raise ValueError(f"第 {len(cues) + 1} 段字幕的時間格式錯誤。")
            start_ms, end_ms = _to_ms(match.group(1)), _to_ms(match.group(2))
            if end_ms < start_ms:
                raise ValueError(f"第 {len(cues) + 1} 段字幕的結束時間早於開始時間。")
            stop = len(lines)
            if n + 1 < len(timings):
                stop = timings[n + 1]
                if stop > idx + 2 and lines[stop - 1].strip().isdecimal():
                    stop -= 1
            content = _clean_markup("\n".join(lines[idx + 1 : stop]))
            if content:
                cues.append(Cue(id=len(cues) + 1, start_ms=start_ms, end_ms=end_ms, text=content))

    if not cues:
        raise ValueError("找不到帶有時間碼的字幕。若為純文字檔，請使用 .txt 格式。")
    return SubtitleDocument(source_format=fmt, detected_encoding=detected_encoding, cues=cues)


def _parse_lrc(text: str, detected_encoding: str) -> SubtitleDocument:
    lrc_headers: list[str] = []
    lrc_events: list[LrcEvent] = []
    cues: list[Cue] = []
    raw_lines = text.splitlines()
    lrc_offset_ms = 0
    expanded_size = 0

    # Pre-scan full file so trailing [offset:] applies consistently to earlier cues too.
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _LYRIC_TAG_RE.match(stripped) is None:
            off_m = _LRC_OFFSET_RE.fullmatch(stripped)
            if off_m:
                lrc_offset_ms = int(off_m.group(1))

    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue

        raw_tags: list[str] = []
        times_ms: list[int] = []
        pos = 0
        while (match := _LYRIC_TAG_RE.match(stripped, pos)) is not None:
            raw_tags.append(match.group(0))
            frac = match.group(2) or "0"
            times_ms.append(_to_ms(f"{match.group(1)}.{frac}"))
            pos = match.end()

        if not times_ms:
            if _LRC_HEADER_RE.fullmatch(stripped):
                lrc_headers.append(stripped)
            continue

        lyric_raw = _ENHANCED_LRC_TIME_RE.sub("", stripped[pos:]).strip()
        expanded_size += len(times_ms) * (1 + len(lyric_raw))
        if expanded_size > 8_000_000:
            raise ValueError("歌詞展開後過長，請先分割檔案。")

        if not lyric_raw:
            # Preserve empty-lyric timestamp lines (players use them to clear the previous lyric).
            lrc_events.append(LrcEvent(raw_tags=raw_tags, times_ms=times_ms, cue_id=None))
            continue

        cue_id = len(cues) + 1
        preview_start = max(0, min(times_ms) - lrc_offset_ms)
        cues.append(Cue(id=cue_id, start_ms=preview_start, end_ms=None, text=lyric_raw))
        lrc_events.append(LrcEvent(raw_tags=raw_tags, times_ms=times_ms, cue_id=cue_id))

    if not cues:
        raise ValueError("找不到帶有時間標籤的歌詞內容。")
    return SubtitleDocument(
        source_format="lrc",
        detected_encoding=detected_encoding,
        cues=cues,
        lrc_headers=lrc_headers,
        lrc_events=lrc_events,
        lrc_offset_ms=lrc_offset_ms,
    )


def _parse_txt(text: str, detected_encoding: str) -> SubtitleDocument:
    # Never run _clean_markup / html.unescape on TXT; preserve exact text and blank lines.
    trailing_newline = text.endswith("\n")
    raw_lines = text.splitlines()
    txt_lines: list[tuple[str, int | None]] = []
    cues: list[Cue] = []

    for line in raw_lines:
        if not line.strip():
            txt_lines.append((line, None))
            continue
        cue_id = len(cues) + 1
        cues.append(Cue(id=cue_id, start_ms=None, end_ms=None, text=line))
        txt_lines.append((line, cue_id))

    if not cues:
        raise ValueError("文字檔不包含任何可翻譯的文字內容。")
    return SubtitleDocument(
        source_format="txt",
        detected_encoding=detected_encoding,
        cues=cues,
        txt_lines=txt_lines,
        txt_trailing_newline=trailing_newline,
    )


def parse_document(data: bytes | str, fmt: str, encoding: str = "auto") -> SubtitleDocument:
    """Parse SRT, VTT, LRC, or TXT into a structured integer-ms SubtitleDocument."""
    norm_fmt = fmt.lower().lstrip(".").rsplit(".", 1)[-1]
    if norm_fmt not in ("srt", "vtt", "lrc", "txt"):
        raise ValueError("不支援的文字／字幕格式，請使用 SRT、VTT、LRC 或 TXT。")

    if isinstance(data, bytes):
        text, detected_enc = decode_text(data, encoding=encoding)
    else:
        text, detected_enc = data, "str"

    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if norm_fmt == "txt":
        return _parse_txt(text, detected_enc)
    if norm_fmt == "lrc":
        return _parse_lrc(text, detected_enc)
    return _parse_timed_blocks(text, norm_fmt, detected_enc)


def _format_stamp(ms: int, fmt: str) -> str:
    safe_ms = max(0, int(ms))
    seconds, fraction = divmod(safe_ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    if fmt == "lrc":
        if fraction % 10 == 0:
            return f"[{minutes:02d}:{seconds:02d}.{fraction // 10:02d}]"
        return f"[{minutes:02d}:{seconds:02d}.{fraction:03d}]"
    hours, minutes = divmod(minutes, 60)
    sep = "," if fmt == "srt" else "."
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{sep}{fraction:03d}"


def _derive_timed_cues(doc: SubtitleDocument) -> list[tuple[int, int, str, str]]:
    """Derive sorted (start_ms, end_ms, source_text, translation_text) tuples for export."""
    if doc.source_format == "lrc" and doc.lrc_events is not None:
        cue_map = {c.id: c for c in doc.cues}
        groups: dict[int, list[Cue]] = {}
        for ev in doc.lrc_events:
            for t_ms in ev.times_ms:
                norm_ms = max(0, t_ms - doc.lrc_offset_ms)
                groups.setdefault(norm_ms, [])
                if ev.cue_id is not None and ev.cue_id in cue_map:
                    groups[norm_ms].append(cue_map[ev.cue_id])
        starts = sorted(groups.keys())
        derived: list[tuple[int, int, str, str]] = []
        for idx, start_ms in enumerate(starts):
            items = groups[start_ms]
            if not items:
                continue
            end_ms = starts[idx + 1] if idx + 1 < len(starts) else start_ms + 4000
            if end_ms <= start_ms:
                end_ms = start_ms + 1000
            src_text = "\n".join(c.text for c in items)
            tr_text = "\n".join((c.translation or c.text) for c in items)
            derived.append((start_ms, end_ms, src_text, tr_text))
        return derived

    derived = []
    for cue in doc.cues:
        if cue.start_ms is None:
            continue
        start_ms = max(0, int(cue.start_ms))
        end_ms = int(cue.end_ms) if cue.end_ms is not None else start_ms + 3000
        if end_ms < start_ms:
            end_ms = start_ms
        derived.append((start_ms, end_ms, cue.text, cue.translation or cue.text))
    return derived


def _compose_lines(source: str, translated: str, mode: str) -> list[str]:
    src = source.strip()
    tr = translated.strip()
    if mode == "original":
        content = src
    elif mode == "translation":
        content = tr or src
    else:
        content = src + ("\n" + tr if (tr and tr != src) else "")
    return [ln.strip() for ln in content.splitlines() if ln.strip()]


def render_document(doc: SubtitleDocument, fmt: str, mode: str = "bilingual") -> bytes:
    """Export SubtitleDocument to UTF-8-ready bytes (BOM+CRLF for SRT/TXT/LRC, no-BOM+LF for VTT)."""
    out_fmt = fmt.lower().lstrip(".").rsplit(".", 1)[-1]
    if out_fmt not in ("srt", "vtt", "lrc", "txt"):
        raise ValueError("匯出格式必須為 SRT、VTT、LRC 或 TXT。")
    if mode not in ("original", "translation", "bilingual"):
        raise ValueError("匯出模式必須為 original、translation 或 bilingual。")
    if doc.source_format == "txt" and out_fmt in ("srt", "vtt", "lrc"):
        raise ValueError("純文字檔不包含時間軸，無法匯出為字幕或歌詞格式。")

    # --- TXT output ---
    if out_fmt == "txt":
        if doc.source_format == "txt" and doc.txt_lines is not None:
            cue_map = {c.id: c for c in doc.cues}
            out_lines: list[str] = []
            for raw_line, cue_id in doc.txt_lines:
                if cue_id is None:
                    out_lines.append("")
                    continue
                cue = cue_map[cue_id]
                src = cue.text
                tr = cue.translation or src
                if mode == "original":
                    out_lines.append(src)
                elif mode == "translation":
                    out_lines.append(tr)
                else:
                    out_lines.append(src)
                    if tr.strip() and tr.strip() != src.strip():
                        out_lines.append(tr)
            body = "\r\n".join(out_lines)
            if doc.txt_trailing_newline and out_lines:
                body += "\r\n"
            return body.encode("utf-8-sig")

        blocks: list[str] = []
        for _s, _e, src, tr in _derive_timed_cues(doc):
            lines = _compose_lines(src, tr, mode)
            if lines:
                blocks.append("\r\n".join(lines))
        sep = "\r\n\r\n" if mode == "bilingual" else "\r\n"
        text = sep.join(blocks) + ("\r\n" if blocks else "")
        return text.encode("utf-8-sig")

    # --- LRC output ---
    if out_fmt == "lrc":
        out_lines = []
        if doc.source_format == "lrc" and doc.lrc_events is not None:
            if doc.lrc_headers:
                out_lines.extend(doc.lrc_headers)
            cue_map = {c.id: c for c in doc.cues}
            for ev in doc.lrc_events:
                prefix = "".join(ev.raw_tags)
                if ev.cue_id is None or ev.cue_id not in cue_map:
                    out_lines.append(prefix)
                    continue
                cue = cue_map[ev.cue_id]
                lines = _compose_lines(cue.text, cue.translation, mode)
                if not lines:
                    out_lines.append(prefix)
                    continue
                for line in lines:
                    out_lines.append(prefix + line)
        else:
            for start_ms, _end_ms, src, tr in _derive_timed_cues(doc):
                stamp = _format_stamp(start_ms, "lrc")
                for line in _compose_lines(src, tr, mode):
                    out_lines.append(stamp + line)
        text = "\r\n".join(out_lines) + ("\r\n" if out_lines else "")
        return text.encode("utf-8-sig")

    # --- SRT / VTT output ---
    newline = "\r\n" if out_fmt == "srt" else "\n"
    blocks = []
    for start_ms, end_ms, src, tr in _derive_timed_cues(doc):
        lines = _compose_lines(src, tr, mode)
        if not lines:
            continue
        timing = f"{_format_stamp(start_ms, out_fmt)} --> {_format_stamp(end_ms, out_fmt)}"
        raw_body = newline.join(lines)
        # Only VTT requires HTML escaping; keep SRT pure plain text so PotPlayer renders '&' literally.
        body = html.escape(raw_body, quote=False) if out_fmt == "vtt" else raw_body
        prefix = f"{len(blocks) + 1}{newline}" if out_fmt == "srt" else ""
        blocks.append(f"{prefix}{timing}{newline}{body}")

    if out_fmt == "vtt":
        text = "WEBVTT\n\n" + "\n\n".join(blocks) + ("\n" if blocks else "")
        return text.encode("utf-8")

    text = (newline + newline).join(blocks) + (newline if blocks else "")
    return text.encode("utf-8-sig")

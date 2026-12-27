"""Low frequency desktop lyric capture and local SMTC clock calibration."""
from __future__ import annotations

import asyncio
import ctypes
import difflib
import logging
import os
import re
import statistics
import threading
import time
import unicodedata
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional

from core.lyrics_parser import LyricLine, ParsedLyrics

log = logging.getLogger(__name__)


def set_process_dpi_awareness() -> bool:
    """Opt this process into per-monitor DPI awareness when Windows supports it."""
    if os.name != "nt":
        return False
    try:
        fn = ctypes.windll.user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        return bool(fn(ctypes.c_void_p(-4)))
    except Exception:
        return False


_cached_hwnd = None


def _find_desktop_lyrics_window():
    global _cached_hwnd
    if os.name != "nt":
        return None
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    if _cached_hwnd and user32.IsWindow(_cached_hwnd) and user32.IsWindowVisible(_cached_hwnd):
        return _cached_hwnd
    _cached_hwnd = None
    matches = []
    enum_cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        class_buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(hwnd, class_buf, len(class_buf)) == 0 or class_buf.value != "DesktopLyrics":
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process = kernel32.OpenProcess(0x1000, False, pid.value)
        if not process:
            return True
        try:
            path_buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(path_buf))
            if kernel32.QueryFullProcessImageNameW(process, 0, path_buf, ctypes.byref(size)):
                if path_buf.value.lower().endswith("cloudmusic.exe"):
                    matches.append(hwnd)
        finally:
            kernel32.CloseHandle(process)
        return True

    user32.EnumWindows.argtypes = [enum_cb_type, wintypes.LPARAM]
    user32.EnumWindows(enum_cb_type(visit), 0)
    _cached_hwnd = matches[0] if matches else None
    return _cached_hwnd


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def capture_desktop_lyrics() -> Optional[tuple[int, int, bytes]]:
    """Capture the NetEase desktop lyrics window as top-down 32-bit BGRA."""
    if os.name != "nt":
        return None
    hwnd = _find_desktop_lyrics_window()
    if not hwnd:
        return None
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
                                      ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    gdi32.CreateDIBSection.restype = wintypes.HANDLE
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi32.SelectObject.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0 or width * height > 16_000_000:
        return None
    screen_dc = user32.GetDC(None)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = old_bitmap = None
    try:
        info = _BITMAPINFO()
        info.bmiHeader = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), width, -height, 1, 32, 0, width * height * 4, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        bitmap = gdi32.CreateDIBSection(mem_dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits:
            return None
        old_bitmap = gdi32.SelectObject(mem_dc, bitmap)
        if not user32.PrintWindow(hwnd, mem_dc, 2):
            return None
        return width, height, ctypes.string_at(bits, width * height * 4)
    except Exception:
        log.debug("NetEase PrintWindow capture failed", exc_info=True)
        return None
    finally:
        if old_bitmap:
            gdi32.SelectObject(mem_dc, old_bitmap)
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if screen_dc:
            user32.ReleaseDC(None, screen_dc)


def compute_silhouette_signature(bgra: bytes, w: int, h: int) -> tuple[int, bytes]:
    sx, sy = 6, 3
    bits = bytearray()
    lit_count = bit_index = 0
    for y in range(0, h, sy):
        for x in range(0, w, sx):
            offset = (y * w + x) * 4
            lit = offset + 2 < len(bgra) and max(bgra[offset], bgra[offset + 1], bgra[offset + 2]) > 45
            if bit_index % 8 == 0:
                bits.append(0)
            if lit:
                bits[-1] |= 1 << (bit_index % 8)
                lit_count += 1
            bit_index += 1
    return lit_count, bytes(bits)


def silhouette_diff_ratio(sig1: bytes, sig2: bytes) -> float:
    if not sig1 and not sig2:
        return 0.0
    length = max(len(sig1), len(sig2))
    union_count = xor_count = 0
    for i in range(length):
        a = sig1[i] if i < len(sig1) else 0
        b = sig2[i] if i < len(sig2) else 0
        union_count += (a | b).bit_count()
        xor_count += (a ^ b).bit_count()
    return xor_count / max(union_count, 1)


def measure_band_color_stats(bgra: bytes, w: int, h: int, y_min: int, y_max: int) -> tuple[int, float, Optional[float]]:
    """Measure (lit_count, avg_saturation, fill_ratio) inside [y_min, y_max)."""
    if w <= 0 or h <= 0 or not bgra:
        return 0, 0.0, None
    start = max(0, int(y_min))
    end = min(h, int(y_max))
    if end <= start:
        return 0, 0.0, None
    step = 1 if w * (end - start) <= 4000 else 2
    lit_count = 0
    colored_count = 0
    sat_total = 0
    for y in range(start, end, step):
        row_base = y * w * 4
        for x in range(0, w, step):
            offset = row_base + x * 4
            if offset + 2 >= len(bgra):
                continue
            b, g, r = bgra[offset], bgra[offset + 1], bgra[offset + 2]
            hi = max(r, g, b)
            if hi > 45:
                sat = hi - min(r, g, b)
                lit_count += 1
                sat_total += sat
                if sat > 15:
                    colored_count += 1
    if lit_count == 0:
        return 0, 0.0, None
    avg_sat = sat_total / lit_count
    fill_ratio = (colored_count / lit_count) if lit_count >= 20 else None
    return lit_count, avg_sat, fill_ratio


def _measure_band_profile(
    bgra: bytes, w: int, h: int, band: tuple[int, ...]
) -> tuple[int, float, Optional[float], float, float]:
    y_min, y_max = band[0], band[1]
    x_min = band[2] if len(band) >= 4 else 0
    x_max = band[3] if len(band) >= 4 else w
    start, end = max(0, int(y_min)), min(h, int(y_max))
    left, right = max(0, int(x_min)), min(w, int(x_max))
    if not bgra or w <= 0 or h <= 0 or end <= start or right <= left:
        return 0, 0.0, None, 0.0, 0.0
    width = right - left
    q = max(1, width // 4)
    regions = ((left, min(right, left + q)), (max(left, right - q), right))
    lit_count = colored_count = sat_total = 0
    region_totals = [0, 0]
    region_counts = [0, 0]
    step = 1 if width * (end - start) <= 4000 else 2
    for y in range(start, end, step):
        row_base = y * w * 4
        for x in range(left, right, step):
            off = row_base + x * 4
            if off + 2 >= len(bgra):
                continue
            b, g, r = bgra[off], bgra[off + 1], bgra[off + 2]
            hi = max(r, g, b)
            if hi <= 45:
                continue
            sat = hi - min(r, g, b)
            lit_count += 1
            sat_total += sat
            if sat > 15:
                colored_count += 1
            for i, (lo, hi_x) in enumerate(regions):
                if lo <= x < hi_x:
                    region_totals[i] += sat
                    region_counts[i] += 1
                    break
    if not lit_count:
        return 0, 0.0, None, 0.0, 0.0
    return (
        lit_count,
        sat_total / lit_count,
        colored_count / lit_count if lit_count >= 20 else None,
        region_totals[0] / region_counts[0] if region_counts[0] else 0.0,
        region_totals[1] / region_counts[1] if region_counts[1] else 0.0,
    )


def detect_active_ocr_line(
    bgra: bytes, w: int, h: int, y_bounds: list[tuple[int, ...]]
) -> tuple[Optional[int], Optional[float]]:
    """Detect which of 2 OCR line Y-bands is highlighted (colored) vs white/inactive."""
    if len(y_bounds) < 2:
        if len(y_bounds) == 1:
            _, sat0, fill, _, _ = _measure_band_profile(bgra, w, h, y_bounds[0])
            return (0 if sat0 > 10.0 else None), fill
        return None, None
    _, sat0, fill0, left_sat0, right_sat0 = _measure_band_profile(bgra, w, h, y_bounds[0])
    _, sat1, fill1, left_sat1, right_sat1 = _measure_band_profile(bgra, w, h, y_bounds[1])
    if sat0 > 10.0 and (sat1 < 4.0 or sat0 > sat1 * 1.35):
        return 0, fill0
    if sat1 > 10.0 and (sat0 < 4.0 or sat1 > sat0 * 1.35):
        return 1, fill1
    if left_sat0 > 22.0 and left_sat0 > right_sat0 * 1.7 + 8.0 and left_sat0 > left_sat1 * 1.4 + 6.0:
        return 0, fill0
    if left_sat1 > 22.0 and left_sat1 > right_sat1 * 1.7 + 8.0 and left_sat1 > left_sat0 * 1.4 + 6.0:
        return 1, fill1
    return None, None


def detect_highlighted_half(bgra: bytes, w: int, h: int) -> Optional[int]:
    scores = []
    for start, end in ((0, h // 2), (h // 2, h)):
        total = count = 0
        for y in range(start, end):
            for x in range(w):
                offset = (y * w + x) * 4
                if offset + 2 >= len(bgra):
                    continue
                b, g, r = bgra[offset], bgra[offset + 1], bgra[offset + 2]
                if max(r, g, b) > 45:
                    total += max(r, g, b) - min(r, g, b)
                    count += 1
        scores.append(total / count if count else 0.0)
    top, bottom = scores
    if top > 25 and top > bottom * 1.5:
        return 0
    if bottom > 25 and bottom > top * 1.5:
        return 1
    return None


def measure_karaoke_fill_ratio(bgra: bytes, w: int, h: int, half: Optional[int] = None) -> Optional[float]:
    """Measure the ratio of highlighted (colored) lit pixels within the active lyric region."""
    if w <= 0 or h <= 0 or not bgra:
        return None
    if half == 0:
        start, end = 0, h // 2
    elif half == 1:
        start, end = h // 2, h
    else:
        start, end = 0, h
    if end <= start:
        return None
    step = 1 if w * (end - start) <= 4000 else 2
    lit_count = 0
    colored_count = 0
    for y in range(start, end, step):
        row_base = y * w * 4
        for x in range(0, w, step):
            offset = row_base + x * 4
            if offset + 2 >= len(bgra):
                continue
            b, g, r = bgra[offset], bgra[offset + 1], bgra[offset + 2]
            hi = max(r, g, b)
            if hi > 45:
                lit_count += 1
                if hi - min(r, g, b) > 25:
                    colored_count += 1
    if lit_count < 20:
        return None
    return colored_count / lit_count


def estimate_intra_line_time_ms(lyrics: ParsedLyrics, line_idx: int, fill_ratio: Optional[float]) -> int:
    """Estimate timestamp within a lyric line from its karaoke fill ratio."""
    line = lyrics.lines[line_idx]
    base_ms = int(line.time_ms)
    if fill_ratio is None or fill_ratio < 0.08 or fill_ratio > 0.92:
        return base_ms
    if line.duration_ms > 0:
        duration_ms = int(line.duration_ms)
    elif line.words:
        last = line.words[-1]
        duration_ms = max(0, int(last.time_ms + last.duration_ms - base_ms))
    elif line_idx + 1 < len(lyrics.lines):
        duration_ms = min(12000, max(0, int(lyrics.lines[line_idx + 1].time_ms - base_ms)))
    else:
        duration_ms = 0
    if duration_ms < 800:
        return base_ms
    if line.words:
        weights = [max(1, len(w.text.strip())) for w in line.words]
        total_weight = sum(weights)
        if total_weight > 0:
            target = fill_ratio * total_weight
            acc = 0.0
            for word, weight in zip(line.words, weights):
                if acc + weight >= target:
                    frac = max(0.0, min(1.0, (target - acc) / weight))
                    return int(word.time_ms + frac * max(0, int(word.duration_ms)))
                acc += weight
    return base_ms + int(duration_ms * fill_ratio)


def _pick_ocr_language(available: dict[str, object], preferred_prefixes: tuple[str, ...]) -> tuple[Optional[str], Optional[object]]:
    """Pick the best available OCR language matching preferred tags or prefixes."""
    lowered = {tag.lower(): (tag, obj) for tag, obj in available.items() if tag}
    for prefix in preferred_prefixes:
        p = prefix.lower()
        if p in lowered:
            return lowered[p]
        for key, pair in lowered.items():
            if key.startswith(p + "-"):
                return pair
    return None, None


def _pick_ocr_languages(available: dict[str, object], prefixes: tuple[str, ...] = ("zh", "ja", "en")) -> list[tuple[str, object]]:
    """Pick up to one available OCR language per preferred prefix, deduplicated."""
    picked: list[tuple[str, object]] = []
    seen_tags: set[str] = set()
    for prefix in prefixes:
        tag, obj = _pick_ocr_language(available, (prefix,))
        if tag and obj is not None and tag not in seen_tags:
            seen_tags.add(tag)
            picked.append((tag, obj))
    return picked


_NOISE = ("纯音乐请欣赏", "纯音乐", "没有填词", "暂无歌词", "music", "instrumental", "interlude")


def _normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).lower()
    return "".join(c for c in value if not c.isspace() and not unicodedata.category(c).startswith("P") and not unicodedata.category(c).startswith("S"))


def _similarity(ocr: str, lyric: str) -> tuple[float, int]:
    a, b = _normalize_text(ocr), _normalize_text(lyric)
    if not a or not b:
        return 0.0, 0
    sm = difflib.SequenceMatcher(None, a, b)
    blocks = [blk for blk in sm.get_matching_blocks() if blk.size > 0]
    matched_chars = sum(blk.size for blk in blocks)
    longest_block = max((blk.size for blk in blocks), default=0)
    ratio = sm.ratio()
    if min(len(a), len(b)) >= 4 and matched_chars >= 3 and longest_block >= 2:
        sub_score = (matched_chars / min(len(a), len(b))) * 0.80
    else:
        sub_score = 0.0
    return max(ratio, sub_score), matched_chars


def _valid_ocr_lines(ocr_lines):
    rows = []
    for item in ocr_lines:
        text, y = item[0], item[1]
        extra = item[2:]
        normalized = _normalize_text(text)
        if len(normalized) < 2 or any(noise in normalized for noise in map(_normalize_text, _NOISE)):
            continue
        rows.append((text, float(y), *extra))
    return sorted(rows, key=lambda row: row[1])


_METADATA_PREFIX_RE = re.compile(
    r"^\s*(?:作词|作詞|作曲|编曲|編曲|制作人|製作人|混音|母带|母帶|录音|錄音|演唱|歌手|原唱|翻唱|原曲|监制|監製|和声|吉他|贝斯|鼓|弦乐|文案|封面|策划|出品|词|詞|曲|编|編|lyricist|lyrics|composer|arranger|arrangement|vocal|vocals|produced\s*by|producer|mixed\s*by|mixing|mastered\s*by|mastering|album|original)\s*[:：/／]",
    re.IGNORECASE,
)


def _is_metadata_or_banner_line(text: str, lyrics: Optional[ParsedLyrics] = None) -> bool:
    norm_row = _normalize_text(text)
    if len(norm_row) < 2 or any(_normalize_text(noise) in norm_row for noise in _NOISE):
        return True
    if _METADATA_PREFIX_RE.search(str(text or "")):
        return True
    if lyrics is not None:
        raw = str(text or "")
        if "原曲" in raw and (":" in raw or "：" in raw):
            return True
        t_norm = _normalize_text(getattr(lyrics, "title", ""))
        a_norm = _normalize_text(getattr(lyrics, "artist", ""))
        if t_norm and a_norm and t_norm in norm_row and a_norm in norm_row:
            if not any(a_norm in _normalize_text(line.text) for line in lyrics.lines):
                return True
    return False


@dataclass(frozen=True)
class LyricSpan:
    start_idx: int
    end_idx: int
    g_start: int
    g_end: int
    norm_start: int
    norm_end: int
    norm_total: int
    start_ms: int
    end_ms: int
    kind: str
    score: float
    overlap: int
    is_subspan: bool = False


@dataclass(frozen=True)
class SpanMatchResult:
    span: LyricSpan
    resolved_ms: int
    confidence: float
    rank_score: float
    is_ambiguous: bool
    eligible_spans: tuple[LyricSpan, ...]


class _LyricIndex:
    def __init__(self, lyrics: ParsedLyrics):
        self.lyrics = lyrics
        self.norm_lines = [_normalize_text(line.text) for line in lyrics.lines]
        self.norm_trans = [_normalize_text(line.translation) for line in lyrics.lines]
        self.char_starts = []
        self.char_ends = []
        cursor = 0
        self.eff_end_ms = []
        for i, line in enumerate(lyrics.lines):
            self.char_starts.append(cursor)
            cursor += len(self.norm_lines[i])
            self.char_ends.append(cursor)
            if line.duration_ms > 0:
                self.eff_end_ms.append(int(line.time_ms + line.duration_ms))
            elif line.words:
                last = line.words[-1]
                self.eff_end_ms.append(int(last.time_ms + last.duration_ms))
            elif i + 1 < len(lyrics.lines):
                self.eff_end_ms.append(min(int(line.time_ms + 12000), max(int(line.time_ms + 800), int(lyrics.lines[i + 1].time_ms))))
            else:
                self.eff_end_ms.append(int(line.time_ms + 4000))


def _resolve_char_range_times(
    lyrics: ParsedLyrics, start_idx: int, end_idx: int, norm_start: int,
    norm_end: int, norm_total: int, is_subspan: bool, eff_end_ms: list[int],
) -> Optional[tuple[int, int]]:
    if not is_subspan:
        return int(lyrics.lines[start_idx].time_ms), int(eff_end_ms[end_idx])
    if start_idx == end_idx and not lyrics.lines[start_idx].words and norm_start >= 2:
        return None
    first = lyrics.lines[start_idx]
    s_ms = int(first.time_ms)
    if norm_start > 1:
        acc = 0
        found = False
        for idx in range(start_idx, end_idx + 1):
            line = lyrics.lines[idx]
            if line.words:
                for word in line.words:
                    wl = max(1, len(_normalize_text(word.text)))
                    if acc + wl > norm_start:
                        s_ms = int(word.time_ms)
                        found = True
                        break
                    acc += wl
                if found:
                    break
            else:
                acc += len(_normalize_text(line.text))
        if not found:
            if end_idx > start_idx and norm_start >= len(_normalize_text(first.text)) - 1:
                s_ms = int(lyrics.lines[start_idx + 1].time_ms)
            elif any(lyrics.lines[i].words for i in range(start_idx, end_idx + 1)) or end_idx > start_idx:
                total_dur = max(1, eff_end_ms[end_idx] - first.time_ms)
                s_ms = int(first.time_ms + total_dur * norm_start / max(1, norm_total))
    acc = 0
    e_ms = int(eff_end_ms[end_idx])
    found = False
    for idx in range(start_idx, end_idx + 1):
        line = lyrics.lines[idx]
        if line.words:
            for word in line.words:
                wl = max(1, len(_normalize_text(word.text)))
                if acc + wl >= norm_end:
                    e_ms = int(word.time_ms + word.duration_ms)
                    found = True
                    break
                acc += wl
            if found:
                break
        else:
            acc += len(_normalize_text(line.text))
    if not found and (any(lyrics.lines[i].words for i in range(start_idx, end_idx + 1)) or end_idx > start_idx):
        total_dur = max(1, eff_end_ms[end_idx] - first.time_ms)
        e_ms = int(first.time_ms + total_dur * norm_end / max(1, norm_total))
    return s_ms, max(e_ms, s_ms + 200)


def _find_substring_char_offset(needle: str, haystack: str) -> Optional[int]:
    """Return the normalized start offset of needle inside haystack, or None."""
    if not needle or not haystack:
        return None
    pos = haystack.find(needle)
    if pos >= 0:
        return pos
    blocks = [blk for blk in difflib.SequenceMatcher(None, needle, haystack).get_matching_blocks() if blk.size > 0]
    if not blocks:
        return None
    matched_chars = sum(blk.size for blk in blocks)
    if matched_chars >= max(2, int(len(needle) * 0.6)):
        return blocks[0].b
    return None


def _resolve_split_line_time_ms(ocr_text: str, line: LyricLine, kind: str) -> Optional[int]:
    """Resolve timestamp when NetEase splits a line that LyrikFlow holds as a single merged line."""
    a = _normalize_text(ocr_text)
    b = _normalize_text(line.text if kind == "text" else line.translation)
    if a and b and len(a) < len(b) * 0.78 and len(b) - len(a) >= 2:
        pos = _find_substring_char_offset(a, b)
        if pos is not None and pos >= 2 and (pos / max(1, len(b))) >= 0.2:
            if kind == "text" and line.words:
                acc = 0
                for word in line.words:
                    wlen = len(_normalize_text(word.text))
                    if acc + wlen > pos:
                        return int(word.time_ms)
                    acc += wlen
            return None
    return int(line.time_ms)


def _span_relation_bonus(curr: LyricSpan, ctx: LyricSpan) -> float:
    if curr.kind != ctx.kind and curr.start_idx <= ctx.end_idx and ctx.start_idx <= curr.end_idx:
        return 0.55 * ctx.score
    if curr.kind == "text" and ctx.kind == "text":
        tight = abs(ctx.g_start - curr.g_end) <= 1 or (
            not curr.is_subspan and not ctx.is_subspan and ctx.start_idx == curr.end_idx + 1
        )
        if tight:
            return 0.55 * ctx.score
        gap = ctx.g_start - curr.g_end
        if 0 < gap <= 10 and ctx.start_idx <= curr.end_idx + 2:
            return 0.32 * ctx.score
        prev_tight = abs(curr.g_start - ctx.g_end) <= 1 or (
            not curr.is_subspan and not ctx.is_subspan and curr.start_idx == ctx.end_idx + 1
        )
        if prev_tight:
            return 0.38 * ctx.score
    return 0.0


def _row_span_candidates(row, lyrics: ParsedLyrics, index: _LyricIndex):
    text = row[0]
    a = _normalize_text(text)
    active: list[LyricSpan] = []
    context: list[LyricSpan] = []
    if not a:
        return active, context
    lines = lyrics.lines

    def add(start, end, ns, ne, total, kind, score, overlap, sub=False):
        resolved = _resolve_char_range_times(lyrics, start, end, ns, ne, total, sub, index.eff_end_ms)
        if resolved is not None:
            span_start_ms, span_end_ms = resolved
        elif sub:
            base = int(lines[start].time_ms)
            duration = max(0, int(index.eff_end_ms[end]) - base)
            span_start_ms = base + int(duration * ns / max(1, total))
            span_end_ms = base + int(duration * ne / max(1, total))
            span_end_ms = max(span_end_ms, span_start_ms + 200)
        else:
            span_start_ms, span_end_ms = int(lines[start].time_ms), int(index.eff_end_ms[end])
        span = LyricSpan(start, end, index.char_starts[start] + ns,
                         index.char_starts[start] + ne, ns, ne, total,
                         span_start_ms, span_end_ms, kind, float(score), int(overlap), sub)
        context.append(span)
        if resolved is not None:
            active.append(span)

    # Full-line matches and source line merges.
    for i, line in enumerate(lines):
        for kind, value, b in (("text", line.text, index.norm_lines[i]), ("translation", line.translation, index.norm_trans[i])):
            if not b:
                continue
            score, overlap = _similarity(text, value)
            if len(b) < len(a) * 0.78 and len(a) - len(b) >= 2:
                pos = _find_substring_char_offset(b, a)
                if pos == 0:
                    score = min(1.0, score + 0.06)
                elif pos is not None and pos >= 2 and pos / max(1, len(a)) >= 0.25:
                    score = max(0.0, score - 0.12)
            short_exact_subline = (
                kind == "text" and len(a) >= 2 and len(b) - len(a) >= 2
                and len(a) <= len(b) * 0.82 and b.find(a) >= 0
            )
            if overlap >= 2 and not short_exact_subline:
                add(i, i, 0, len(b), len(b), kind, score, overlap, False)

        # One OCR row can cover two or three provider lines.
        if index.norm_lines[i]:
            for k in (2, 3):
                j = i + k - 1
                if j >= len(lines):
                    break
                if any(lines[m + 1].time_ms - index.eff_end_ms[m] > 6000 for m in range(i, j)):
                    continue
                pieces = index.norm_lines[i:j + 1]
                merged = "".join(pieces)
                if not merged or len(a) < len(merged) * 0.65:
                    continue
                sm = difflib.SequenceMatcher(None, a, merged)
                blocks = [z for z in sm.get_matching_blocks() if z.size]
                overlap = sum(z.size for z in blocks)
                merged_score = max(sm.ratio(), overlap / max(1, min(len(a), len(merged))) * 0.80)
                single_scores = [_similarity(text, lines[m].text)[0] for m in range(i, j + 1)]
                boundaries = [sum(len(p) for p in pieces[:q]) for q in range(1, k)]
                matched_positions = [(z.b, z.b + z.size) for z in blocks]
                first_overlap = sum(max(0, min(e, len(pieces[0])) - max(s, 0)) for s, e in matched_positions)
                last_start = len(merged) - len(pieces[-1])
                last_overlap = sum(max(0, min(e, len(merged)) - max(s, last_start)) for s, e in matched_positions)
                if (merged_score > max(single_scores, default=0.0) + 0.04 and
                        first_overlap >= min(2, len(pieces[0])) and last_overlap >= min(2, len(pieces[-1]))):
                    add(i, j, 0, len(merged), len(merged), "text", merged_score, overlap, False)

        # OCR may split one provider line into a shorter displayed sub-line.
        b = index.norm_lines[i]
        if len(a) >= 2 and len(b) - len(a) >= 2 and len(a) <= len(b) * 0.82:
            pos = b.find(a)
            exact = pos >= 0
            if exact:
                sub_s, sub_e, matched = pos, pos + len(a), len(a)
            else:
                blocks = [z for z in difflib.SequenceMatcher(None, a, b).get_matching_blocks() if z.size]
                matched = sum(z.size for z in blocks)
                sub_s = blocks[0].b if blocks else 0
                sub_e = blocks[-1].b + blocks[-1].size if blocks else 0
                if matched < max(3, int(len(a) * 0.75)) or sub_e - sub_s > len(a) * 1.35:
                    continue
            if exact:
                ratio = len(a) / max(1, len(b))
                score = 0.92 if len(a) >= 4 else (0.88 if len(a) in (2, 3) and ratio >= 0.35 else 0.0)
            else:
                score = matched / max(1, len(a)) * 0.90
            if score:
                add(i, i, sub_s, sub_e, len(b), "text", score, matched, True)

    # Misaligned split across the boundary of two adjacent source lines.
    for i in range(len(lines) - 1):
        left, right = index.norm_lines[i], index.norm_lines[i + 1]
        b = left + right
        if not b or len(a) >= len(b) * 0.95:
            continue
        cut = len(left)
        pos = b.find(a)
        if pos >= 0:
            sub_s, sub_e, matched = pos, pos + len(a), len(a)
        else:
            blocks = [z for z in difflib.SequenceMatcher(None, a, b).get_matching_blocks() if z.size]
            matched = sum(z.size for z in blocks)
            sub_s = blocks[0].b if blocks else 0
            sub_e = blocks[-1].b + blocks[-1].size if blocks else 0
        if sub_s < cut and sub_e >= cut + 2 and (sub_s >= 2 or sub_e < len(b)) and matched >= max(4, int(len(a) * 0.8)):
            score = min(1.0, matched / max(1, len(a)) * 0.90)
            add(i, i + 1, sub_s, sub_e, len(b), "text", score, matched, True)
    return active, context


def estimate_span_time_ms(lyrics: ParsedLyrics, span: LyricSpan, fill_ratio: Optional[float]) -> int:
    if span.start_idx == span.end_idx and not span.is_subspan:
        return estimate_intra_line_time_ms(lyrics, span.start_idx, fill_ratio)
    if fill_ratio is None or fill_ratio < 0.08 or fill_ratio > 0.92 or span.end_ms - span.start_ms < 800:
        return int(span.start_ms)
    rows = lyrics.lines[span.start_idx:span.end_idx + 1]
    if all(row.words for row in rows):
        pieces = []
        cursor = 0
        for row in rows:
            for word in row.words:
                weight = len(_normalize_text(word.text))
                lo, hi = max(cursor, span.norm_start), min(cursor + weight, span.norm_end)
                if hi > lo:
                    pieces.append((word, hi - lo))
                cursor += weight
        total = sum(weight for _, weight in pieces)
        target = fill_ratio * total
        elapsed = 0
        for word, weight in pieces:
            if elapsed + weight >= target:
                frac = max(0.0, min(1.0, (target - elapsed) / max(1, weight)))
                return int(word.time_ms + frac * max(0, word.duration_ms))
            elapsed += weight
    total_chars = max(1, span.norm_end - span.norm_start)
    return int(span.start_ms + (span.end_ms - span.start_ms) * fill_ratio)


def match_ocr_spans(
    ocr_lines, lyrics: ParsedLyrics, current_elapsed_ms: int, highlighted_half: Optional[int] = None,
    prev_matched_idx: Optional[int] = None, prev_matched_span: Optional[LyricSpan] = None,
    clock_locked: bool = False,
) -> Optional[SpanMatchResult]:
    rows = _valid_ocr_lines(ocr_lines)
    if not rows or not lyrics or not lyrics.lines:
        return None
    index = _LyricIndex(lyrics)
    rows = rows[:2]
    generated = [
        _row_span_candidates(row, lyrics, index)
        if not _is_metadata_or_banner_line(row[0], lyrics) else ([], [])
        for row in rows
    ]
    active_rows = [x[0] for x in generated]
    context_rows = [x[1] for x in generated]
    pair = len(rows) >= 2
    ranked: list[tuple[LyricSpan, int, float, float]] = []

    if pair and highlighted_half in (0, 1):
        active_i = highlighted_half
        ctx_i = 1 - active_i
        if _is_metadata_or_banner_line(rows[active_i][0], lyrics) or not active_rows[active_i]:
            return None
        for act in active_rows[active_i]:
            resolved = _resolve_char_range_times(lyrics, act.start_idx, act.end_idx, act.norm_start, act.norm_end, act.norm_total, act.is_subspan, index.eff_end_ms)
            if resolved is None:
                continue
            bonuses = [_span_relation_bonus(act, oth) for oth in context_rows[ctx_i]]
            best_bonus = max(bonuses, default=0.0)
            if best_bonus == 0.0 and any(b >= 0.25 and len(_normalize_text(rows[ctx_i][0])) >= 3 for b in bonuses):
                best_bonus -= 0.15
            rank = act.score + best_bonus
            confidence = min(1.0, act.score + (0.08 if best_bonus > 0.2 else 0.0))
            ranked.append((act, resolved[0], confidence, rank))
    elif pair:
        # Build normal single-row alternatives and apply bilingual/adjacent pair evidence.
        all_candidates = []
        for ri in range(2):
            for span in active_rows[ri]:
                resolved = _resolve_char_range_times(lyrics, span.start_idx, span.end_idx, span.norm_start, span.norm_end, span.norm_total, span.is_subspan, index.eff_end_ms)
                if resolved is not None:
                    all_candidates.append((ri, span, resolved[0]))
        for ri, span, resolved in all_candidates:
            pair_bonus = 0.0
            for rj, ctx, _ in all_candidates:
                if ri == rj:
                    continue
                if span.start_idx <= ctx.end_idx and ctx.start_idx <= span.end_idx and span.kind != ctx.kind:
                    pair_bonus = max(pair_bonus, 0.45)
                elif span.kind == ctx.kind == "text" and (
                    abs(ctx.g_start - span.g_end) <= 1 or abs(span.g_start - ctx.g_end) <= 1
                ):
                    pair_bonus = max(pair_bonus, 0.25)
            confidence = min(1.0, span.score + (0.08 if pair_bonus else 0.0))
            ranked.append((span, resolved, confidence, span.score + pair_bonus))
    else:
        for span in active_rows[0]:
            resolved = _resolve_char_range_times(lyrics, span.start_idx, span.end_idx, span.norm_start, span.norm_end, span.norm_total, span.is_subspan, index.eff_end_ms)
            if resolved is not None:
                ranked.append((span, resolved[0], span.score, span.score))
    if not ranked:
        return None

    dedup: dict[tuple[int, int], tuple[LyricSpan, int, float, float]] = {}
    for item in ranked:
        key = (item[0].start_idx, item[0].norm_start)
        if key not in dedup or item[3] > dedup[key][3]:
            dedup[key] = item
    candidates = list(dedup.values())
    peak = max(c[3] for c in candidates)
    eligible = [c for c in candidates if c[3] >= peak - 0.08]
    ambiguous = any(
        abs(a[0].start_idx - b[0].start_idx) >= 2 or
        (a[0].end_idx < b[0].start_idx or b[0].end_idx < a[0].start_idx)
        for pos, a in enumerate(eligible) for b in eligible[pos + 1:]
    )
    nearest = lambda c: abs(c[1] - current_elapsed_ms)
    chosen = None
    if pair and highlighted_half is None:
        chosen = min(eligible, key=nearest)
    if chosen is None and clock_locked:
        close = [c for c in eligible if c[0].start_ms - 1800 <= current_elapsed_ms <= c[0].end_ms + 1800 or nearest(c) <= 2200]
        if close:
            chosen = min(close, key=nearest)
    if chosen is None and prev_matched_span is not None:
        prev_idx = prev_matched_span.start_idx
        holding = [c for c in eligible if c[0].start_idx == prev_idx and
                   c[0].start_ms - 1500 <= current_elapsed_ms <= c[0].end_ms + 1500]
        if holding:
            chosen = min(holding, key=nearest)
    elif chosen is None and prev_matched_idx is not None:
        holding = [c for c in eligible if c[0].start_idx == prev_matched_idx and
                   c[0].start_ms - 1500 <= current_elapsed_ms <= c[0].end_ms + 1500]
        if holding:
            chosen = min(holding, key=nearest)
    if chosen is None and prev_matched_idx is not None:
        prev_end = prev_matched_span.end_idx if prev_matched_span else prev_matched_idx
        forward = [c for c in eligible if 1 <= c[0].start_idx - prev_end <= 3 or
                   (c[0].start_idx == prev_end and c[0].norm_start > (prev_matched_span.norm_end if prev_matched_span else 0))]
        other_near = any(nearest(c) <= 2000 for c in eligible if c not in forward)
        all_forward_far = bool(forward) and all(nearest(c) > 8000 for c in forward)
        if forward and not (other_near and all_forward_far):
            chosen = min(forward, key=lambda c: (max(0, c[0].start_idx - prev_end), nearest(c)))
    if chosen is None:
        chosen = min(eligible, key=nearest)
    span, resolved_ms, confidence, rank = chosen
    if span.score < 0.60 or (span.overlap < 3 and not (span.overlap == 2 and span.score >= 0.90)):
        return None
    return SpanMatchResult(span, int(resolved_ms), float(confidence), float(rank), ambiguous, tuple(c[0] for c in eligible))


def match_ocr_to_lyrics(
    ocr_lines: list[tuple], lyrics: ParsedLyrics, current_elapsed_ms: int,
    highlighted_half: Optional[int] = None, prev_matched_idx: Optional[int] = None,
) -> Optional[tuple[int, int, float]]:
    result = match_ocr_spans(ocr_lines, lyrics, current_elapsed_ms, highlighted_half, prev_matched_idx)
    if result is None:
        return None
    return result.span.start_idx, result.resolved_ms, result.confidence


@dataclass(frozen=True)
class _NetEaseRefProfile:
    global_delta_ms: int
    premature_spans: dict[int, tuple[int, int]]


def _build_netease_ref_profile(lyrics: ParsedLyrics, ref_lrc: str) -> Optional[_NetEaseRefProfile]:
    if not lyrics or not lyrics.lines or not ref_lrc:
        return None
    entries = []
    for raw in ref_lrc.splitlines():
        line = raw.strip()
        if not line or line.startswith("{") or re.match(r"^\[(?:ti|ar|al|by|re|ve|offset):", line, re.IGNORECASE):
            continue
        match = re.match(r"^\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\](.*)$", line)
        if not match:
            continue
        minutes, seconds, fraction, text = match.groups()
        if _is_metadata_or_banner_line(text, lyrics):
            continue
        frac_ms = int((fraction or "0").ljust(3, "0")[:3])
        ne_ms = (int(minutes) * 60 + int(seconds)) * 1000 + frac_ms
        entries.append((ne_ms, text.strip()))
    if not entries:
        return None
    index = _LyricIndex(lyrics)
    matches = []
    min_start = 0
    for pos, (ne_ms, text) in enumerate(entries):
        row = (text, 0.0)
        active, context = _row_span_candidates(row, lyrics, index)
        candidates = [sp for sp in context if sp.score >= 0.72 and sp.start_idx >= min_start]
        if not candidates:
            candidates = [sp for sp in active if sp.score >= 0.72 and sp.start_idx >= min_start]
        if not candidates:
            continue
        span = max(candidates, key=lambda sp: (sp.score, -sp.start_idx))
        matches.append((pos, ne_ms, span))
        min_start = span.start_idx
    if len(matches) < 2:
        return None
    delta_values = [span.start_ms - ne_ms for _, ne_ms, span in matches]
    if len(delta_values) >= 4:
        delta_values = delta_values[1:]
    global_delta = max(-15000, min(15000, int(statistics.median(delta_values))))
    if abs(global_delta) < 150:
        global_delta = 0
    premature = {}
    for match_i, (entry_pos, ne_ms, span) in enumerate(matches):
        mapped_start = ne_ms + global_delta
        mapped_end = span.end_ms
        first = match_i == 0
        next_gap_ok = False
        if entry_pos + 1 < len(entries):
            next_gap = entries[entry_pos + 1][0] - ne_ms
            next_gap_ok = next_gap >= (span.end_ms - span.start_ms) + 1500
        if span.start_ms - mapped_start >= 1800 and (first or next_gap_ok):
            premature[span.start_idx] = (mapped_start, mapped_end)
    return _NetEaseRefProfile(global_delta, premature)


class NetEaseOcrSyncer:
    def __init__(self, smtc_listener, enabled: bool = True):
        self.smtc_listener = smtc_listener
        self._enabled = bool(enabled)
        self._playing = False
        self._lyrics: Optional[ParsedLyrics] = None
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._prev_signature: Optional[bytes] = None
        self._prev_matched_idx: Optional[int] = None
        self._prev_matched_span: Optional[LyricSpan] = None
        self._prev_matched_target_ms: Optional[int] = None
        self._prev_fill_ratio: Optional[float] = None
        self._active_y_band: Optional[tuple[int, int]] = None
        self._known_y_bands: Optional[list[tuple[int, int]]] = None
        self._prev_active_row: Optional[int] = None
        self._last_active_fill: Optional[float] = None
        self._last_ocr_mono = 0.0
        self._last_cal_mono = 0.0
        self._last_seek_cal_mono = 0.0
        self._transition_mono: Optional[float] = None
        self._coarsely_synced = False
        self._transition_locked = False
        self._ocr_engines: dict[str, object] = {}
        self._ocr_engine_language = None
        self._ocr_disabled = False
        self._last_match_result: Optional[SpanMatchResult] = None
        self._tied_hypotheses: list[tuple[LyricSpan, int]] = []
        self._pending_ambiguous_seek: Optional[tuple[int, float]] = None
        self._intro_line0_premature = False
        self._ref_profile: Optional[_NetEaseRefProfile] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="NetEaseOcrSyncer", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

    def set_enabled(self, enabled: bool):
        with self._lock:
            self._enabled = bool(enabled)

    def set_lyrics(self, lyrics: Optional[ParsedLyrics]):
        with self._lock:
            if lyrics is not self._lyrics:
                self._prev_signature = None
                self._prev_matched_idx = None
                self._prev_matched_span = None
                self._prev_matched_target_ms = None
                self._prev_fill_ratio = None
                self._active_y_band = None
                self._known_y_bands = None
                self._prev_active_row = None
                self._last_active_fill = None
                self._coarsely_synced = False
                self._transition_locked = False
                self._transition_mono = None
                self._tied_hypotheses = []
                self._pending_ambiguous_seek = None
                self._intro_line0_premature = False
                self._ref_profile = None
                self._last_match_result = None
                if lyrics and lyrics.lines and not lyrics.is_instrumental and lyrics.provider != "netease":
                    ref_lrc = str(getattr(lyrics, "netease_ref_lrc", "") or "").strip()
                    if not ref_lrc:
                        try:
                            from core import db_cache
                            record = db_cache.get_song_translations(lyrics.title, lyrics.artist)
                            ref_lrc = str(record.get("netease", {}).get("ref_lrc", "") or "")
                        except Exception:
                            log.debug("Unable to load cached NetEase reference LRC", exc_info=True)
                    self._ref_profile = _build_netease_ref_profile(lyrics, ref_lrc)
            self._lyrics = lyrics

    def set_playing(self, is_playing: bool):
        with self._lock:
            self._playing = bool(is_playing)

    def _run(self):
        asyncio.run(self._poll())

    async def _poll(self):
        while not self._stop_event.is_set():
            with self._lock:
                active = self._enabled and self._playing and self._lyrics is not None
                lyrics = self._lyrics
            if active and self.smtc_listener.is_netease_without_timeline():
                poll_interval_s = 0.05 if not self._transition_locked else 0.2
                try:
                    frame = await asyncio.to_thread(capture_desktop_lyrics)
                    if frame and lyrics:
                        await self._process_frame(*frame, lyrics, poll_interval_s=poll_interval_s)
                except Exception:
                    log.debug("NetEase OCR sync frame failed", exc_info=True)
                delay = 0.05 if not self._transition_locked else 0.2
            else:
                delay = 0.5
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break

    async def _process_frame(self, w: int, h: int, bgra: bytes, lyrics: ParsedLyrics, poll_interval_s: float = 0.2):
        lit_count, signature = compute_silhouette_signature(bgra, w, h)
        if lit_count <= 30:
            return
        now = time.monotonic()
        has_words = bool(getattr(lyrics, "has_words", False))
        if self._prev_signature is None:
            self._prev_signature = signature
            self._transition_mono = now - (poll_interval_s / 2.0)
            if not self._coarsely_synced:
                match = await self._recognize_and_match(bgra, w, h, lyrics)
                result = self._last_match_result
                fill = self._last_active_fill
                if fill is None:
                    highlighted = detect_highlighted_half(bgra, w, h)
                    fill = measure_karaoke_fill_ratio(bgra, w, h, highlighted)
                if match:
                    span = result.span if result else LyricSpan(match[0], match[0], 0, 0, 0, 0, 0,
                                                                lyrics.lines[match[0]].time_ms,
                                                                lyrics.lines[match[0]].end_time_ms,
                                                                "text", match[2], 3, False)
                    elapsed_now = self.smtc_listener.get_raw_elapsed_ms()
                    premature = self._ref_profile.premature_spans.get(span.start_idx) if self._ref_profile else None
                    if premature:
                        ne_true_start, ne_true_end = premature
                        if fill is not None and 0.08 <= fill <= 0.92:
                            target_ms = int(ne_true_start + fill * max(0, ne_true_end - ne_true_start))
                        else:
                            target_ms = int(ne_true_start)
                        if abs(target_ms - elapsed_now) >= 2500:
                            if self.smtc_listener.calibrate_elapsed_ms(target_ms, min_diff_ms=2500):
                                self._last_cal_mono = now
                        self._transition_locked = False
                    else:
                        first_vocal_ms = int(lyrics.lines[0].time_ms) if lyrics.lines else 0
                        is_fresh = bool(getattr(self.smtc_listener, "is_fresh_song_start", lambda: False)())
                        if (self._ref_profile is None and span.start_idx == 0 and first_vocal_ms >= 4000
                                and (is_fresh or self._intro_line0_premature)
                                and elapsed_now < first_vocal_ms - 2000):
                            if elapsed_now < min(4500, first_vocal_ms - 2500):
                                self._intro_line0_premature = True
                            if elapsed_now < first_vocal_ms - 1200:
                                self._prev_matched_span = span
                                self._prev_matched_idx = span.start_idx
                                self._prev_matched_target_ms = match[1]
                                self._coarsely_synced = True
                                self._prev_fill_ratio = fill
                                return
                        elif span.start_idx >= 1:
                            self._intro_line0_premature = False
                        target_ms = estimate_span_time_ms(lyrics, span, fill)
                        if self.smtc_listener.calibrate_elapsed_ms(target_ms, min_diff_ms=1000):
                            self._last_cal_mono = now
                    self._prev_matched_span = span
                    self._prev_matched_idx = span.start_idx
                    self._prev_matched_target_ms = match[1]
                    self._coarsely_synced = True
                    if result and result.is_ambiguous:
                        self._tied_hypotheses = [(sp, sp.start_ms - int(now * 1000)) for sp in result.eligible_spans]
                self._prev_fill_ratio = fill
            return
        diff = silhouette_diff_ratio(self._prev_signature, signature)
        if diff > 0.18:
            self._transition_mono = now - (poll_interval_s / 2.0)
            self._prev_fill_ratio = None
            self._active_y_band = None
        self._prev_signature = signature
        if self._transition_mono is None:
            if diff <= 0.18 and self._known_y_bands is not None:
                cur_row, _ = detect_active_ocr_line(bgra, w, h, self._known_y_bands)
                if cur_row in (0, 1) and cur_row != self._prev_active_row:
                    self._transition_mono = now - (poll_interval_s / 2.0)
                    self._prev_active_row = cur_row
                    self._prev_fill_ratio = None
                    self._active_y_band = self._known_y_bands[cur_row]
                    return
            if (
                diff <= 0.18
                and self._prev_matched_idx is not None
                and 0 <= self._prev_matched_idx < len(lyrics.lines)
            ):
                if self._active_y_band is not None:
                    _, _, fill, _, _ = _measure_band_profile(bgra, w, h, self._active_y_band)
                else:
                    highlighted = detect_highlighted_half(bgra, w, h)
                    fill = measure_karaoke_fill_ratio(bgra, w, h, highlighted)
                if fill is not None and self._prev_fill_ratio is not None and (now - self._last_seek_cal_mono) >= 3.0:
                    if (self._prev_fill_ratio - fill) >= 0.35:
                        line_idx = self._prev_matched_idx
                        target_ms = (estimate_span_time_ms(lyrics, self._prev_matched_span, fill)
                                     if self._prev_matched_span is not None else
                                     (lyrics.lines[line_idx].time_ms if fill < 0.08 else estimate_intra_line_time_ms(lyrics, line_idx, fill)))
                        if self.smtc_listener.calibrate_elapsed_ms(target_ms, min_diff_ms=1200):
                            self._last_seek_cal_mono = now
                            self._last_cal_mono = now
                            self._transition_locked = False
                self._prev_fill_ratio = fill
            return
        settle_wait = 0.08 if not self._transition_locked else 0.15
        if not self._transition_locked:
            min_ocr_interval = 0.8
        else:
            min_ocr_interval = 2.5 if has_words else 1.5
        if now - self._transition_mono < settle_wait or now - self._last_ocr_mono < min_ocr_interval:
            return
        transition = self._transition_mono
        self._transition_mono = None
        self._last_ocr_mono = now
        match = await self._recognize_and_match(bgra, w, h, lyrics)
        result = self._last_match_result
        if match and result:
            # A tied refrain is resolved by observing which candidate's successor appears.
            if self._tied_hypotheses:
                eligible = list(result.eligible_spans)
                survivors = []
                for hyp, _ in self._tied_hypotheses:
                    nxt = [c for c in eligible if c.start_idx == hyp.end_idx + 1]
                    other_next = {h.end_idx + 1 for h, _ in self._tied_hypotheses if h != hyp}
                    if nxt and not any(c.start_idx in other_next for c in eligible):
                        survivors.extend(nxt)
                unique = {(sp.start_idx, sp.end_idx): sp for sp in survivors}
                if len(unique) == 1:
                    chosen_span = next(iter(unique.values()))
                    chosen_ms = estimate_span_time_ms(lyrics, chosen_span, self._last_active_fill)
                    result = SpanMatchResult(chosen_span, chosen_ms, min(1.0, chosen_span.score), chosen_span.score, False, (chosen_span,))
                    self._last_match_result = result
                    match = (chosen_span.start_idx, chosen_ms, result.confidence)
                    self._tied_hypotheses = []
            delay_ms = max(0, int((time.monotonic() - transition) * 1000))
            elapsed_now = self.smtc_listener.get_raw_elapsed_ms()
            span = result.span
            premature = self._ref_profile.premature_spans.get(span.start_idx) if self._ref_profile else None
            if premature:
                ne_true_start, _ = premature
                target = ne_true_start + delay_ms
                self._prev_matched_span = span
                self._prev_matched_idx = span.start_idx
                self._prev_matched_target_ms = match[1]
                self._prev_fill_ratio = self._last_active_fill
                self._coarsely_synced = True
                if abs(target - elapsed_now) >= 1500:
                    self.smtc_listener.calibrate_elapsed_ms(target, min_diff_ms=1500)
                    self._last_cal_mono = time.monotonic()
                self._transition_locked = False
                return
            first_vocal_ms = int(lyrics.lines[0].time_ms) if lyrics.lines else 0
            is_fresh = bool(getattr(self.smtc_listener, "is_fresh_song_start", lambda: False)())
            if (self._ref_profile is None and span.start_idx == 0 and first_vocal_ms >= 4000
                    and (is_fresh or self._intro_line0_premature)
                    and elapsed_now < first_vocal_ms - 2000):
                if elapsed_now < min(4500, first_vocal_ms - 2500):
                    self._intro_line0_premature = True
                if elapsed_now < first_vocal_ms - 1200:
                    self._prev_matched_span = span
                    self._prev_matched_idx = span.start_idx
                    self._prev_matched_target_ms = match[1]
                    self._prev_fill_ratio = self._last_active_fill
                    self._coarsely_synced = True
                    return
            elif span.start_idx >= 1:
                self._intro_line0_premature = False

            target = estimate_span_time_ms(lyrics, span, self._last_active_fill) + delay_ms
            prev_idx = self._prev_matched_idx
            prev_span = self._prev_matched_span
            prev_target_ms = self._prev_matched_target_ms
            self._prev_matched_span = span
            self._prev_matched_idx = span.start_idx
            self._prev_matched_target_ms = match[1]
            self._coarsely_synced = True
            self._prev_fill_ratio = self._last_active_fill
            if (
                prev_idx is not None
                and span.start_idx == prev_idx
                and (prev_span is None or span.end_idx == prev_span.end_idx)
                and (prev_target_ms is None or match[1] == prev_target_ms)
            ):
                return
            if result.is_ambiguous and (not self._transition_locked or self._pending_ambiguous_seek is not None):
                self._tied_hypotheses = [(sp, sp.start_ms - int(now * 1000)) for sp in result.eligible_spans]
            if not self._transition_locked:
                lock_min_diff = 150 if has_words else 80
                if self.smtc_listener.calibrate_elapsed_ms(target, min_diff_ms=lock_min_diff):
                    self._last_cal_mono = time.monotonic()
                self._transition_locked = True
            else:
                cal_cooldown = 2.5 if has_words else 1.5
                steady_min_diff = 1200 if has_words else 500
                elapsed_now = self.smtc_listener.get_raw_elapsed_ms()
                early_next_line = (
                    prev_idx is not None
                    and span.start_idx == (prev_span.end_idx if prev_span else prev_idx) + 1
                    and target > elapsed_now
                    and (
                        (self._last_active_fill is not None and self._last_active_fill < 0.15)
                        or (target - elapsed_now) <= 3500
                    )
                )
                if not early_next_line and (now - self._last_cal_mono) >= cal_cooldown:
                    ambiguous_jump = abs(target - elapsed_now) >= steady_min_diff and result.is_ambiguous and (
                        self._prev_active_row is None or span.score < 0.85
                    )
                    if ambiguous_jump:
                        pending = self._pending_ambiguous_seek
                        if pending is None or pending[0] != span.start_idx or now - pending[1] > 6.0:
                            self._pending_ambiguous_seek = (span.start_idx, now)
                            return
                        self._pending_ambiguous_seek = None
                    elif not result.is_ambiguous:
                        self._pending_ambiguous_seek = None
                    if self.smtc_listener.calibrate_elapsed_ms(target, min_diff_ms=steady_min_diff):
                        self._last_cal_mono = time.monotonic()
                        if has_words:
                            self._transition_locked = False

    @staticmethod
    def _extract_ocr_lines(result, h: int, w: int = 0) -> list[tuple]:
        lines = []
        for line in result.lines:
            words = list(line.words)
            text = "".join(word.text for word in words)
            if words:
                y = sum(float(word.bounding_rect.y + word.bounding_rect.height / 2) for word in words) / len(words) / h
                y_min = max(0, int(min(float(word.bounding_rect.y) for word in words)) - 2)
                y_max = min(h, int(max(float(word.bounding_rect.y + word.bounding_rect.height) for word in words)) + 3)
                x_min = max(0, int(min(float(word.bounding_rect.x) for word in words)) - 2)
                x_max = int(max(float(word.bounding_rect.x + word.bounding_rect.width) for word in words)) + 3
                if w > 0:
                    x_max = min(w, x_max)
            else:
                y = 0.5
                y_min, y_max = 0, h
                x_min, x_max = 0, max(0, int(w))
            if w > 0:
                lines.append((text, y, y_min, y_max, x_min, x_max))
            else:
                lines.append((text, y, y_min, y_max))
        return sorted(lines, key=lambda row: row[1])

    async def _recognize_and_match(self, bgra, w, h, lyrics, highlighted=None):
        elapsed = self.smtc_listener.get_raw_elapsed_ms()
        self._last_active_fill = None
        self._last_match_result = None
        if "_recognize" in self.__dict__ or type(self)._recognize is not NetEaseOcrSyncer._recognize:
            rows = await self._recognize(bgra, w, h, lyrics)
            if rows is None:
                return None
            result = match_ocr_spans(
                rows, lyrics, elapsed, highlighted, self._prev_matched_idx,
                self._prev_matched_span, self._transition_locked and not self._tied_hypotheses,
            )
            self._last_match_result = result
            if result is None:
                return None
            return result.span.start_idx, result.resolved_ms, result.confidence

        results = await self._recognize_all(bgra, w, h)
        if not results:
            return None
        best_match = None
        best_tag = None
        best_band = None
        best_bands = None
        best_row_hl = None
        best_fill = None
        preview_y_bands = None
        preview_only = False
        for tag, rows in results:
            valid = _valid_ocr_lines(rows)
            if not valid:
                continue
            row_hl = highlighted
            row_fill = None
            row_band = None
            row_bands = None
            if len(valid[0]) >= 4:
                if len(valid) >= 2:
                    y_bounds = [tuple(int(v) for v in r[2:6]) if len(r) >= 6 else (int(r[2]), int(r[3])) for r in valid[:2]]
                    row_bands = y_bounds
                    detected_hl, row_fill = detect_active_ocr_line(bgra, w, h, y_bounds)
                    if row_hl is None:
                        if detected_hl is None:
                            _, sat0, _ = measure_band_color_stats(bgra, w, h, y_bounds[0][0], y_bounds[0][1])
                            _, sat1, _ = measure_band_color_stats(bgra, w, h, y_bounds[1][0], y_bounds[1][1])
                            if sat0 <= 10.0 and sat1 <= 10.0:
                                preview_y_bands = y_bounds
                                preview_only = True
                                continue
                        row_hl = detected_hl
                    if row_hl in (0, 1):
                        row_band = y_bounds[row_hl]
                else:
                    row_band = (int(valid[0][2]), int(valid[0][3]))
                    _, sat0, row_fill = measure_band_color_stats(bgra, w, h, row_band[0], row_band[1])
                    if row_hl is None and sat0 <= 10.0:
                        preview_y_bands = [row_band]
                        preview_only = True
                        continue
                    row_bands = [row_band]
                    if row_hl is None:
                        row_hl = 0
            if row_hl in (0, 1) and row_hl < len(valid) and _is_metadata_or_banner_line(valid[row_hl][0], lyrics):
                continue
            if len(valid) == 1 and _is_metadata_or_banner_line(valid[0][0], lyrics):
                continue
            result = match_ocr_spans(
                valid, lyrics, elapsed, row_hl, self._prev_matched_idx,
                self._prev_matched_span, self._transition_locked and not self._tied_hypotheses,
            )
            candidate = (result.span.start_idx, result.resolved_ms, result.confidence) if result else None
            if candidate and (best_match is None or candidate[2] > best_match[2]):
                best_match = candidate
                self._last_match_result = result
                best_tag = tag
                best_band = row_band
                best_bands = row_bands
                best_row_hl = row_hl
                best_fill = row_fill
        if best_tag is not None:
            self._ocr_engine_language = best_tag
        if best_match is not None:
            self._active_y_band = best_band
            self._known_y_bands = best_bands
            self._prev_active_row = best_row_hl
            self._last_active_fill = best_fill
        elif preview_only and preview_y_bands is not None:
            self._known_y_bands = preview_y_bands
            self._prev_active_row = None
        return best_match

    async def _recognize_all(self, bgra: bytes, w: int, h: int) -> Optional[list[tuple[str, list[tuple[str, float]]]]]:
        if self._ocr_disabled:
            return None
        try:
            from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
            from winrt.windows.media.ocr import OcrEngine
            from winrt.windows.storage.streams import DataWriter
        except ImportError:
            if not self._ocr_disabled:
                log.info("WinRT OCR packages unavailable; NetEase OCR sync is disabled")
                self._ocr_disabled = True
            return None
        try:
            writer = DataWriter()
            writer.write_bytes(bgra)
            buffer = writer.detach_buffer()
            bitmap = SoftwareBitmap.create_copy_from_buffer(buffer, BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.IGNORE)
            languages = list(OcrEngine.available_recognizer_languages)
            available = {str(getattr(lang, "language_tag", "")): lang for lang in languages}
            picked = _pick_ocr_languages(available, ("zh", "ja", "en"))
            engines: list[tuple[str, object]] = []
            for tag_key, lang in picked:
                engine = self._ocr_engines.get(tag_key)
                if engine is None:
                    engine = OcrEngine.try_create_from_language(lang)
                    if engine is not None:
                        self._ocr_engines[tag_key] = engine
                if engine is not None:
                    engines.append((tag_key, engine))
            if not engines:
                default_engine = self._ocr_engines.get("__default__")
                if default_engine is None:
                    default_engine = OcrEngine.try_create_from_user_profile_languages()
                    if default_engine is not None:
                        self._ocr_engines["__default__"] = default_engine
                if default_engine is not None:
                    engines.append(("__default__", default_engine))
            if not engines:
                self._ocr_disabled = True
                return None

            raw_results = await asyncio.gather(
                *(engine.recognize_async(bitmap) for _, engine in engines),
                return_exceptions=True,
            )
            outputs: list[tuple[str, list[tuple]]] = []
            for (tag_key, _), res in zip(engines, raw_results):
                if isinstance(res, Exception):
                    log.debug("WinRT OCR engine %s failed: %s", tag_key, res)
                    continue
                outputs.append((tag_key, self._extract_ocr_lines(res, h, w)))
            return outputs
        except Exception:
            log.debug("WinRT OCR recognition failed", exc_info=True)
            return None

    async def _recognize(self, bgra: bytes, w: int, h: int, lyrics: Optional[ParsedLyrics] = None, force_chinese: bool = False):
        results = await self._recognize_all(bgra, w, h)
        if not results:
            return None
        if force_chinese:
            for tag, rows in results:
                if tag.lower().startswith("zh"):
                    self._ocr_engine_language = tag
                    return rows
        if lyrics is not None and any(re.search(r"[\u3040-\u30ff]", line.text) for line in lyrics.lines):
            for tag, rows in results:
                if tag.lower().startswith("ja"):
                    self._ocr_engine_language = tag
                    return rows
        self._ocr_engine_language = results[0][0]
        return results[0][1]

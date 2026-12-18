"""Low frequency desktop lyric capture and local SMTC clock calibration."""
from __future__ import annotations

import asyncio
import ctypes
import difflib
import logging
import os
import re
import threading
import time
import unicodedata
from ctypes import wintypes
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


def detect_active_ocr_line(
    bgra: bytes, w: int, h: int, y_bounds: list[tuple[int, int]]
) -> tuple[Optional[int], Optional[float]]:
    """Detect which of 2 OCR line Y-bands is highlighted (colored) vs white/inactive."""
    if len(y_bounds) < 2:
        if len(y_bounds) == 1:
            _, sat0, fill = measure_band_color_stats(bgra, w, h, y_bounds[0][0], y_bounds[0][1])
            return (0 if sat0 > 10.0 else None), fill
        return None, None
    _, sat0, fill0 = measure_band_color_stats(bgra, w, h, y_bounds[0][0], y_bounds[0][1])
    _, sat1, fill1 = measure_band_color_stats(bgra, w, h, y_bounds[1][0], y_bounds[1][1])
    if sat0 > 10.0 and (sat1 < 4.0 or sat0 > sat1 * 1.35):
        return 0, fill0
    if sat1 > 10.0 and (sat0 < 4.0 or sat1 > sat0 * 1.35):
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


_NOISE = ("纯音乐请欣赏", "纯音乐", "music", "instrumental")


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


def match_ocr_to_lyrics(
    ocr_lines: list[tuple], lyrics: ParsedLyrics, current_elapsed_ms: int,
    highlighted_half: Optional[int] = None, prev_matched_idx: Optional[int] = None,
) -> Optional[tuple[int, int, float]]:
    rows = _valid_ocr_lines(ocr_lines)
    if not rows or not lyrics or not lyrics.lines:
        return None
    pair = len(rows) >= 2
    candidates: dict[int, tuple[float, int, str, str]] = {}

    def _put_cand(idx: int, score: float, overlap: int, kind: str, ocr_text: str) -> None:
        if idx not in candidates or score > candidates[idx][0]:
            candidates[idx] = (score, overlap, kind, ocr_text)

    line_scores: list[list[tuple[float, int, int, str, str]]] = []
    for row in rows[:2]:
        text = row[0]
        a = _normalize_text(text)
        scores = []
        for idx, line in enumerate(lyrics.lines):
            for kind, value in (("text", line.text), ("translation", line.translation)):
                score, overlap = _similarity(text, value)
                matched_ocr_text = text
                b = _normalize_text(value)
                if a and b and len(b) < len(a) * 0.78 and len(a) - len(b) >= 2:
                    pos_in_ocr = _find_substring_char_offset(b, a)
                    if pos_in_ocr == 0:
                        score = min(1.0, score + 0.06)
                    elif pos_in_ocr is not None and pos_in_ocr >= 2 and (pos_in_ocr / max(1, len(a))) >= 0.25:
                        score = max(0.0, score - 0.12)
                if kind == "text" and idx + 1 < len(lyrics.lines):
                    merged_score, merged_overlap = _similarity(text, line.text + lyrics.lines[idx + 1].text)
                    if merged_score > score and merged_overlap >= 2:
                        score, overlap = merged_score, merged_overlap
                        matched_ocr_text = line.text
                if overlap >= 2:
                    scores.append((score, overlap, idx, kind, matched_ocr_text))
        line_scores.append(sorted(scores, reverse=True))

    if pair and len(line_scores) >= 2:
        # Case A: Two OCR rows matching source and translation of the same lyric line.
        for a_item in line_scores[0]:
            for b_item in line_scores[1]:
                if a_item[2] == b_item[2] and a_item[3] != b_item[3]:
                    idx = a_item[2]
                    primary = a_item if a_item[3] == "text" else b_item
                    _put_cand(
                        idx,
                        min(1.0, (a_item[0] + b_item[0]) / 2 + 0.1),
                        min(a_item[1], b_item[1]),
                        primary[3],
                        primary[4],
                    )

        if highlighted_half in (0, 1):
            active_scores = line_scores[highlighted_half]
            other_scores = line_scores[1 - highlighted_half]
            for act in active_scores:
                idx = act[2]
                score = act[0]
                overlap = act[1]
                for oth in other_scores:
                    if oth[2] in (idx + 1, idx - 1, idx):
                        boosted = min(1.0, (act[0] + oth[0]) / 2 + 0.08)
                        if boosted > score:
                            score = boosted
                            overlap = act[1]
                _put_cand(idx, score, overlap, act[3], act[4])
        else:
            # Ambiguous highlight: allow adjacent pairs in either order and fall back to both rows.
            for a_item in line_scores[0]:
                for b_item in line_scores[1]:
                    if b_item[2] == a_item[2] + 1 or a_item[2] == b_item[2] + 1:
                        score = min(1.0, (a_item[0] + b_item[0]) / 2)
                        overlap = min(a_item[1], b_item[1])
                        _put_cand(a_item[2], score, overlap, a_item[3], a_item[4])
                        _put_cand(b_item[2], score, overlap, b_item[3], b_item[4])
            for scores in line_scores:
                for score, overlap, idx, kind, matched_ocr_text in scores:
                    _put_cand(idx, score, overlap, kind, matched_ocr_text)
    else:
        for scores in line_scores:
            for score, overlap, idx, kind, matched_ocr_text in scores:
                _put_cand(idx, score, overlap, kind, matched_ocr_text)
    if not candidates:
        return None

    peak = max(item[0] for item in candidates.values())
    eligible = [idx for idx, item in candidates.items() if item[0] >= peak - 0.08]
    if prev_matched_idx is not None and not (pair and highlighted_half is None and prev_matched_idx in eligible):
        forward = [idx for idx in eligible if 1 <= idx - prev_matched_idx <= 3]
        if forward:
            chosen = min(forward, key=lambda idx: (idx - prev_matched_idx, abs(lyrics.lines[idx].time_ms - current_elapsed_ms)))
        else:
            chosen = min(eligible, key=lambda idx: abs(lyrics.lines[idx].time_ms - current_elapsed_ms))
    else:
        chosen = min(eligible, key=lambda idx: abs(lyrics.lines[idx].time_ms - current_elapsed_ms))
    score, overlap, chosen_kind, chosen_ocr_text = candidates[chosen]
    if score < 0.60 or (overlap < 3 and not (overlap == 2 and score >= 0.90)):
        return None
    resolved_ms = _resolve_split_line_time_ms(chosen_ocr_text, lyrics.lines[chosen], chosen_kind)
    if resolved_ms is None:
        return None
    return chosen, resolved_ms, score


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
                self._prev_matched_target_ms = None
                self._prev_fill_ratio = None
                self._active_y_band = None
                self._known_y_bands = None
                self._prev_active_row = None
                self._last_active_fill = None
                self._coarsely_synced = False
                self._transition_locked = False
                self._transition_mono = None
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
                fill = self._last_active_fill
                if fill is None:
                    highlighted = detect_highlighted_half(bgra, w, h)
                    fill = measure_karaoke_fill_ratio(bgra, w, h, highlighted)
                if match:
                    target_ms = estimate_intra_line_time_ms(lyrics, match[0], fill) if has_words else match[1]
                    if self.smtc_listener.calibrate_elapsed_ms(target_ms, min_diff_ms=1000):
                        self._last_cal_mono = now
                    self._prev_matched_idx = match[0]
                    self._prev_matched_target_ms = match[1]
                    self._coarsely_synced = True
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
                    _, _, fill = measure_band_color_stats(bgra, w, h, self._active_y_band[0], self._active_y_band[1])
                else:
                    highlighted = detect_highlighted_half(bgra, w, h)
                    fill = measure_karaoke_fill_ratio(bgra, w, h, highlighted)
                if fill is not None and self._prev_fill_ratio is not None and (now - self._last_seek_cal_mono) >= 3.0:
                    if (self._prev_fill_ratio - fill) >= 0.35:
                        line_idx = self._prev_matched_idx
                        target_ms = (
                            lyrics.lines[line_idx].time_ms
                            if fill < 0.08
                            else estimate_intra_line_time_ms(lyrics, line_idx, fill)
                        )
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
        if match:
            target = match[1] + max(0, int((time.monotonic() - transition) * 1000))
            prev_idx = self._prev_matched_idx
            prev_target_ms = self._prev_matched_target_ms
            self._prev_matched_idx = match[0]
            self._prev_matched_target_ms = match[1]
            self._coarsely_synced = True
            self._prev_fill_ratio = self._last_active_fill
            if (
                prev_idx is not None
                and match[0] == prev_idx
                and (prev_target_ms is None or match[1] == prev_target_ms)
            ):
                return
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
                    and match[0] == prev_idx + 1
                    and target > elapsed_now
                    and (
                        (self._last_active_fill is not None and self._last_active_fill < 0.15)
                        or (target - elapsed_now) <= 3500
                    )
                )
                if not early_next_line and (now - self._last_cal_mono) >= cal_cooldown:
                    if self.smtc_listener.calibrate_elapsed_ms(target, min_diff_ms=steady_min_diff):
                        self._last_cal_mono = time.monotonic()
                        if has_words:
                            self._transition_locked = False

    @staticmethod
    def _extract_ocr_lines(result, h: int) -> list[tuple[str, float, int, int]]:
        lines = []
        for line in result.lines:
            words = list(line.words)
            text = "".join(word.text for word in words)
            if words:
                y = sum(float(word.bounding_rect.y + word.bounding_rect.height / 2) for word in words) / len(words) / h
                y_min = max(0, int(min(float(word.bounding_rect.y) for word in words)) - 2)
                y_max = min(h, int(max(float(word.bounding_rect.y + word.bounding_rect.height) for word in words)) + 3)
            else:
                y = 0.5
                y_min, y_max = 0, h
            lines.append((text, y, y_min, y_max))
        return sorted(lines, key=lambda row: row[1])

    async def _recognize_and_match(self, bgra, w, h, lyrics, highlighted=None):
        elapsed = self.smtc_listener.get_raw_elapsed_ms()
        self._last_active_fill = None
        if "_recognize" in self.__dict__ or type(self)._recognize is not NetEaseOcrSyncer._recognize:
            rows = await self._recognize(bgra, w, h, lyrics)
            if rows is None:
                return None
            return match_ocr_to_lyrics(rows, lyrics, elapsed, highlighted, self._prev_matched_idx)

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
                    y_bounds = [(int(r[2]), int(r[3])) for r in valid[:2]]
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
            candidate = match_ocr_to_lyrics(valid, lyrics, elapsed, row_hl, self._prev_matched_idx)
            if candidate and (best_match is None or candidate[2] > best_match[2]):
                best_match = candidate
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
            outputs: list[tuple[str, list[tuple[str, float]]]] = []
            for (tag_key, _), res in zip(engines, raw_results):
                if isinstance(res, Exception):
                    log.debug("WinRT OCR engine %s failed: %s", tag_key, res)
                    continue
                outputs.append((tag_key, self._extract_ocr_lines(res, h)))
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

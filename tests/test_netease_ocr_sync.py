import asyncio
import time
import unittest
from types import SimpleNamespace

from core.lyrics_parser import LyricLine, LyricWord, ParsedLyrics
from core.netease_ocr_sync import (
    NetEaseOcrSyncer,
    _pick_ocr_language,
    _pick_ocr_languages,
    compute_silhouette_signature,
    detect_active_ocr_line,
    detect_highlighted_half,
    estimate_intra_line_time_ms,
    estimate_span_time_ms,
    match_ocr_spans,
    match_ocr_to_lyrics,
    measure_karaoke_fill_ratio,
    silhouette_diff_ratio,
)
from core.smtc_listener import SMTCListener


def _frame(width, height, pixel_fn):
    data = bytearray()
    for y in range(height):
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            data.extend((b, g, r, 255))
    return bytes(data)


class SilhouetteTests(unittest.TestCase):
    def test_color_change_preserves_signature_and_row_change_does_not(self):
        white = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + y // 3) % 3 == 0 else (0, 0, 0))
        pink = _frame(60, 30, lambda x, y: (255, 90, 170) if (x // 6 + y // 3) % 3 == 0 else (0, 0, 0))
        shifted = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + (y // 3 + 1)) % 3 == 0 else (0, 0, 0))
        _, sig_white = compute_silhouette_signature(white, 60, 30)
        _, sig_pink = compute_silhouette_signature(pink, 60, 30)
        _, sig_shifted = compute_silhouette_signature(shifted, 60, 30)
        self.assertEqual(silhouette_diff_ratio(sig_white, sig_pink), 0.0)
        self.assertGreater(silhouette_diff_ratio(sig_white, sig_shifted), 0.18)

    def test_highlighted_half(self):
        white = (255, 255, 255)
        pink = (255, 80, 180)
        for top, bottom, expected in ((pink, white, 0), (white, pink, 1), (white, white, None)):
            frame = _frame(12, 8, lambda x, y, t=top, b=bottom: t if y < 4 else b)
            self.assertEqual(detect_highlighted_half(frame, 12, 8), expected)


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.lyrics = ParsedLyrics(lines=[
            LyricLine(1000, text="夜空に咲く", translation="Flowers bloom in the night sky"),
            LyricLine(3000, text="星が流れる", translation="Stars are falling"),
            LyricLine(5000, text="夜空に咲く", translation="Flowers bloom in the night sky"),
        ])

    def test_noise_prompt_is_ignored(self):
        result = match_ocr_to_lyrics([("纯音乐请欣赏", .25), ("夜空に咲く", .7)], self.lyrics, 1100)
        self.assertEqual(result[0], 0)

    def test_source_and_translation_double_line(self):
        result = match_ocr_to_lyrics([("夜空に咲く", .3), ("Flowers bloom in the night sky", .7)], self.lyrics, 1000)
        self.assertEqual(result[0], 0)
        self.assertGreaterEqual(result[2], .55)

    def test_adjacent_rows_highlight_selects_current_line(self):
        lyrics = ParsedLyrics(lines=[LyricLine(1000, text="夜空に咲く"), LyricLine(3000, text="星が流れる")])
        result = match_ocr_to_lyrics([("夜空に咲く", .3), ("星が流れる", .7)], lyrics, 3000, highlighted_half=1)
        self.assertEqual(result[0], 1)

    def test_repeated_chorus_prefers_next_line(self):
        result = match_ocr_to_lyrics([("夜空に咲く", .5)], self.lyrics, 5100, prev_matched_idx=1)
        self.assertEqual(result[0], 2)


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.listener = SMTCListener()
        self.listener._last_title = "Song"
        self.listener._is_playing = True
        self.listener._play_start_wall = time.monotonic() - 5

    def test_calibrate_playing_and_min_diff(self):
        self.assertFalse(self.listener.calibrate_elapsed_ms(5300, min_diff_ms=350))
        self.assertTrue(self.listener.calibrate_elapsed_ms(7000, min_diff_ms=350))
        self.assertGreaterEqual(self.listener.get_raw_elapsed_ms(), 7000)

    def test_calibrate_paused_clamps_and_native_timeline_skips(self):
        self.listener._is_playing = False
        self.assertTrue(self.listener.calibrate_elapsed_ms(-100, min_diff_ms=0))
        self.assertEqual(self.listener.get_raw_elapsed_ms(), 0)
        self.listener._has_native_timeline = True
        self.assertFalse(self.listener.calibrate_elapsed_ms(5000))


class KaraokeProgressTests(unittest.TestCase):
    def test_pick_ocr_language_matches_ja_and_prefix(self):
        available = {"en-US": "en_obj", "ja": "ja_obj", "zh-Hans-CN": "zh_obj"}
        self.assertEqual(_pick_ocr_language(available, ("ja", "zh", "en")), ("ja", "ja_obj"))
        self.assertEqual(_pick_ocr_language(available, ("zh", "en")), ("zh-Hans-CN", "zh_obj"))

    def test_measure_karaoke_fill_ratio(self):
        # 24x8 frame (>20 lit pixels even on single half)
        all_white = _frame(24, 8, lambda x, y: (255, 255, 255))
        all_pink = _frame(24, 8, lambda x, y: (255, 80, 180))
        half_pink = _frame(24, 8, lambda x, y: (255, 80, 180) if x < 12 else (255, 255, 255))
        blank = _frame(24, 8, lambda x, y: (0, 0, 0))
        self.assertAlmostEqual(measure_karaoke_fill_ratio(all_white, 24, 8), 0.0)
        self.assertAlmostEqual(measure_karaoke_fill_ratio(all_pink, 24, 8), 1.0)
        self.assertAlmostEqual(measure_karaoke_fill_ratio(half_pink, 24, 8, half=0), 0.5)
        self.assertIsNone(measure_karaoke_fill_ratio(blank, 24, 8))

    def test_estimate_intra_line_time_ms_line_and_words(self):
        lyrics = ParsedLyrics(lines=[
            LyricLine(1000, duration_ms=4000, text="abcdef"),
            LyricLine(
                6000,
                duration_ms=4000,
                text="ab cde",
                words=[LyricWord(6000, 1000, "ab"), LyricWord(7000, 3000, "cde")],
            ),
        ])
        self.assertEqual(estimate_intra_line_time_ms(lyrics, 0, 0.05), 1000)
        self.assertEqual(estimate_intra_line_time_ms(lyrics, 0, 0.95), 1000)
        self.assertEqual(estimate_intra_line_time_ms(lyrics, 0, 0.5), 3000)
        # Total weight = 2 + 3 = 5; 0.6 -> target 3.0 -> 1/3 into second word (7000 + 1000 = 8000)
        self.assertEqual(estimate_intra_line_time_ms(lyrics, 1, 0.6), 8000)

    def test_same_line_backward_seek_calibrates_without_ocr(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - 14.0
        lyrics = ParsedLyrics(lines=[LyricLine(10000, duration_ms=5000, text="hello world")])
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        ocr_calls = 0

        async def fake_recognize(*args, **kwargs):
            nonlocal ocr_calls
            ocr_calls += 1
            return [("hello world", 0.5)]

        syncer._recognize = fake_recognize
        w, h = 60, 30
        frame_80 = _frame(
            w, h,
            lambda x, y: ((255, 80, 180) if x < 48 else (255, 255, 255)) if (x // 6 + y // 3) % 2 == 0 else (0, 0, 0),
        )
        frame_15 = _frame(
            w, h,
            lambda x, y: ((255, 80, 180) if x < 9 else (255, 255, 255)) if (x // 6 + y // 3) % 2 == 0 else (0, 0, 0),
        )

        async def run():
            await syncer._process_frame(w, h, frame_80, lyrics)
            syncer._transition_mono = None
            syncer._last_seek_cal_mono = time.monotonic() - 4.0
            await syncer._process_frame(w, h, frame_15, lyrics)

        asyncio.run(run())
        self.assertEqual(ocr_calls, 1)
        self.assertLess(listener.get_raw_elapsed_ms(), 11500)

    def test_pick_ocr_languages_and_multilang_best_match(self):
        available = {"en-US": "en_obj", "ja": "ja_obj", "zh-Hans-CN": "zh_obj"}
        self.assertEqual(
            _pick_ocr_languages(available, ("zh", "ja", "en")),
            [("zh-Hans-CN", "zh_obj"), ("ja", "ja_obj"), ("en-US", "en_obj")],
        )

        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - 1.0
        lyrics = ParsedLyrics(lines=[
            LyricLine(1000, text="You are all we need"),
            LyricLine(5000, text="Another line here"),
        ])
        syncer = NetEaseOcrSyncer(listener, enabled=True)

        async def fake_recognize_all(bgra, w, h):
            return [
                ("zh-Hans-CN", [("You are 削 we need", 0.5)]),
                ("en-US", [("You are all we need", 0.5)]),
            ]

        syncer._recognize_all = fake_recognize_all
        matched = asyncio.run(syncer._recognize_and_match(b"", 10, 10, lyrics))
        self.assertIsNotNone(matched)
        self.assertEqual(matched[0], 0)
        self.assertEqual(matched[2], 1.0)
        self.assertEqual(syncer._ocr_engine_language, "en-US")

    def test_detect_active_ocr_line_ignores_midpoint_leakage(self):
        # Layout matching 120x180 where line 0 spans y=80..105 (across h//2=90) and line 1 is y=125..150.
        w, h = 120, 180
        white = (255, 255, 255)
        pink = (255, 190, 215)  # light pink (~25 saturation)
        bounds = [(78, 107), (123, 152)]

        frame_top_active = _frame(
            w, h,
            lambda x, y: pink if 80 <= y < 105 else (white if 125 <= y < 150 else (0, 0, 0)),
        )
        row_idx0, fill0 = detect_active_ocr_line(frame_top_active, w, h, bounds)
        self.assertEqual(row_idx0, 0)
        self.assertIsNotNone(fill0)
        self.assertGreater(fill0, 0.9)

        frame_bot_active = _frame(
            w, h,
            lambda x, y: white if 80 <= y < 105 else (pink if 125 <= y < 150 else (0, 0, 0)),
        )
        row_idx1, fill1 = detect_active_ocr_line(frame_bot_active, w, h, bounds)
        self.assertEqual(row_idx1, 1)
        self.assertIsNotNone(fill1)
        self.assertGreater(fill1, 0.9)

    def test_ping_pong_dual_line_respects_active_half(self):
        lyrics = ParsedLyrics(lines=[
            LyricLine(1000, text="Line zero start"),
            LyricLine(3000, text="Active bottom noisy line"),
            LyricLine(5000, text="Next top clean line"),
            LyricLine(7000, text="Line three end"),
        ])
        # Ping-pong odd state: Top = lines[2] (white, 100% OCR), Bottom = lines[1] (pink active, slightly noisy OCR)
        res_odd = match_ocr_to_lyrics(
            [("Next top clean line", 0.51), ("Active botton nois line", 0.76)],
            lyrics,
            current_elapsed_ms=3200,
            highlighted_half=1,
        )
        self.assertIsNotNone(res_odd)
        self.assertEqual(res_odd[0], 1)

        # Even state: Top = lines[2] (pink active), Bottom = lines[3] (white next)
        res_even = match_ocr_to_lyrics(
            [("Next top clean line", 0.51), ("Line three end", 0.76)],
            lyrics,
            current_elapsed_ms=5100,
            highlighted_half=0,
        )
        self.assertIsNotNone(res_even)
        self.assertEqual(res_even[0], 2)

    def test_locked_steady_state_ignores_small_drift_no_twitch(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        lyrics = ParsedLyrics(
            has_words=True,
            lines=[
                LyricLine(1000, text="Line one"),
                LyricLine(5000, text="Line two"),
                LyricLine(10000, text="Line three"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        frame_a = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + y // 3) % 3 == 0 else (0, 0, 0))
        frame_b = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + (y // 3 + 1)) % 3 == 0 else (0, 0, 0))

        target_line = ["Line two"]

        async def fake_recognize(*args, **kwargs):
            return [(target_line[0], 0.5)]

        syncer._recognize = fake_recognize

        async def run():
            # Seed locked steady-state near 5000ms (with 600ms drift -> 5600ms)
            listener._play_start_wall = time.monotonic() - 5.6
            syncer._prev_signature = compute_silhouette_signature(frame_a, 60, 30)[1]
            syncer._coarsely_synced = True
            syncer._transition_locked = True
            syncer._last_ocr_mono = time.monotonic() - 5.0
            syncer._last_cal_mono = time.monotonic() - 5.0

            # Trigger transition to frame_b; settle past 150ms
            await syncer._process_frame(60, 30, frame_b, lyrics)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(60, 30, frame_b, lyrics)
            # 600ms drift < 1200ms deadzone -> MUST NOT recalibrate
            self.assertGreater(listener.get_raw_elapsed_ms(), 5400)
            self.assertTrue(syncer._transition_locked)

            # Simulate real Seek jump to Line three (10000ms, ~4400ms diff >= 1200ms)
            target_line[0] = "Line three"
            syncer._last_ocr_mono = time.monotonic() - 5.0
            syncer._last_cal_mono = time.monotonic() - 5.0
            await syncer._process_frame(60, 30, frame_a, lyrics)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(60, 30, frame_a, lyrics)
            self.assertGreaterEqual(listener.get_raw_elapsed_ms(), 9800)
            self.assertFalse(syncer._transition_locked)

        asyncio.run(run())

    def test_non_word_lyrics_tight_lockin_and_steady_threshold(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        lyrics = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(1000, text="Line one"),
                LyricLine(5000, text="Line two"),
                LyricLine(10000, text="Line three"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        frame_a = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + y // 3) % 3 == 0 else (0, 0, 0))
        frame_b = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + (y // 3 + 1)) % 3 == 0 else (0, 0, 0))
        target_line = ["Line two"]

        async def fake_recognize(*args, **kwargs):
            return [(target_line[0], 0.5)]

        syncer._recognize = fake_recognize

        async def run():
            # Initial lock-in with 200ms error -> non-word lyrics MUST refine (threshold 80ms)
            listener._play_start_wall = time.monotonic() - 5.2
            syncer._prev_signature = compute_silhouette_signature(frame_a, 60, 30)[1]
            syncer._coarsely_synced = True
            syncer._transition_locked = False
            syncer._last_ocr_mono = time.monotonic() - 5.0

            await syncer._process_frame(60, 30, frame_b, lyrics, poll_interval_s=0.05)
            syncer._transition_mono = time.monotonic() - 0.1
            await syncer._process_frame(60, 30, frame_b, lyrics, poll_interval_s=0.05)
            self.assertTrue(syncer._transition_locked)
            self.assertLess(abs(listener.get_raw_elapsed_ms() - 5100), 80)

            # Steady-state 600ms drift -> non-word lyrics MUST recalibrate (threshold 500ms)
            target_line[0] = "Line three"
            listener._play_start_wall = time.monotonic() - 10.75
            syncer._last_ocr_mono = time.monotonic() - 3.0
            syncer._last_cal_mono = time.monotonic() - 3.0
            await syncer._process_frame(60, 30, frame_a, lyrics, poll_interval_s=0.2)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(60, 30, frame_a, lyrics, poll_interval_s=0.2)
            self.assertLess(abs(listener.get_raw_elapsed_ms() - 10200), 80)

        asyncio.run(run())

    def test_active_row_color_flip_triggers_transition(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - 3.5
        lyrics = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(1000, text="Top line"),
                LyricLine(3000, text="Bottom line"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        w, h = 60, 40
        white = (255, 255, 255)
        pink = (255, 80, 180)
        # Same silhouette (diff == 0), only top vs bottom pink/white flips!
        frame_top_active = _frame(
            w, h,
            lambda x, y: (pink if 6 <= y < 14 else white) if (6 <= y < 14 or 24 <= y < 32) else (0, 0, 0),
        )
        frame_bot_active = _frame(
            w, h,
            lambda x, y: (white if 6 <= y < 14 else pink) if (6 <= y < 14 or 24 <= y < 32) else (0, 0, 0),
        )

        ocr_calls = 0

        async def fake_recognize(*args, **kwargs):
            nonlocal ocr_calls
            ocr_calls += 1
            return [("Bottom line", 0.7)]

        syncer._recognize = fake_recognize

        async def run():
            syncer._prev_signature = compute_silhouette_signature(frame_top_active, w, h)[1]
            syncer._known_y_bands = [(5, 15), (23, 33)]
            syncer._prev_active_row = 0
            syncer._coarsely_synced = True
            syncer._last_ocr_mono = time.monotonic() - 3.0
            await syncer._process_frame(w, h, frame_bot_active, lyrics, poll_interval_s=0.05)
            self.assertIsNotNone(syncer._transition_mono)
            self.assertEqual(syncer._prev_active_row, 1)
            syncer._transition_mono = time.monotonic() - 0.1
            await syncer._process_frame(w, h, frame_bot_active, lyrics, poll_interval_s=0.05)

        asyncio.run(run())
        self.assertEqual(ocr_calls, 1)

    def test_split_and_merged_line_matching(self):
        # 1. NetEase splits into 2 lines, LyrikFlow has 1 merged word-by-word line
        merged_words = ParsedLyrics(
            has_words=True,
            lines=[
                LyricLine(
                    10000,
                    duration_ms=4500,
                    text="墨は厳かに 形をなくして",
                    words=[
                        LyricWord(10000, 2000, "墨は厳かに"),
                        LyricWord(12500, 2000, "形をなくして"),
                    ],
                ),
                LyricLine(15000, duration_ms=3000, text="万象を映して消えゆく"),
            ],
        )
        m_first = match_ocr_to_lyrics([("墨は厳かに", 0.5), ("形をなくして", 0.75)], merged_words, 10000, highlighted_half=0)
        self.assertIsNotNone(m_first)
        self.assertEqual(m_first[1], 10000)

        m_second = match_ocr_to_lyrics([("墨は厳かに", 0.5), ("形をなくして", 0.75)], merged_words, 12600, highlighted_half=1)
        self.assertIsNotNone(m_second)
        self.assertEqual(m_second[1], 12500)

        # 2. NetEase splits into 2 lines, LyrikFlow has 1 merged non-word line -> skip 2nd half instead of jumping back
        merged_plain = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(10000, text="墨は厳かに 形をなくして"),
                LyricLine(15000, text="万象を映して消えゆく"),
            ],
        )
        m_plain_second = match_ocr_to_lyrics([("墨は厳かに", 0.5), ("形をなくして", 0.75)], merged_plain, 12600, highlighted_half=1)
        self.assertIsNone(m_plain_second)

        # 3. NetEase merges into 1 line, LyrikFlow has 2 split lines -> match first half (10000), not second (12500)
        split_lyrics = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(10000, text="墨は厳かに"),
                LyricLine(12500, text="形をなくして"),
                LyricLine(15000, text="万象を映して消えゆく"),
            ],
        )
        m_merged_ocr = match_ocr_to_lyrics([("墨は厳かに 形をなくして", 0.5)], split_lyrics, 10200)
        self.assertIsNotNone(m_merged_ocr)
        self.assertEqual(m_merged_ocr[0], 0)
        self.assertEqual(m_merged_ocr[1], 10000)

    def test_short_garbled_ocr_does_not_jump_ahead(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - 10.0
        lyrics = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(10000, text="まだあの日の二人に手を伸ばしてる"),
                LyricLine(14000, text="境界線は自分で引いた"),
                LyricLine(18000, text="「現実は」って見ないフリをしていた"),
            ],
        )
        # Scattered 2-3 garbled chars alone must NOT match the later line
        self.assertIsNone(match_ocr_to_lyrics([("現見", 0.5)], lyrics, 10000))
        self.assertIsNone(match_ocr_to_lyrics([("現して", 0.5)], lyrics, 10000))

        # Concurrent engines: zh garbled short output vs noisy ja output on line 0
        syncer = NetEaseOcrSyncer(listener, enabled=True)

        async def fake_recognize_all(bgra, w, h):
            return [
                ("zh-Hans-CN", [("現していた", 0.5)]),
                ("ja", [("まだあの日の二人に手を伸ばして", 0.5)]),
            ]

        syncer._recognize_all = fake_recognize_all
        matched = asyncio.run(syncer._recognize_and_match(b"", 10, 10, lyrics))
        self.assertIsNotNone(matched)
        self.assertEqual(matched[0], 0)
        self.assertEqual(matched[1], 10000)

    def test_uncolored_interlude_preview_does_not_jump_ahead(self):
        listener = SMTCListener()
        listener._last_title = "ハルジオン"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - 74.0  # Interlude after line 0
        lyrics = ParsedLyrics(
            has_words=True,
            lines=[
                LyricLine(65630, duration_ms=6950, text="まだあの日の二人に手を伸ばしてる"),
                LyricLine(85290, duration_ms=1740, text="境界線は自分で引いた"),
                LyricLine(87030, duration_ms=2680, text="「現実は」って見ないフリをしていた"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        w, h = 120, 180
        white = (255, 255, 255)
        pink = (255, 80, 180)
        frame_preview = _frame(
            w, h,
            lambda x, y: white if (75 <= y < 109 or 120 <= y < 154) else (0, 0, 0),
        )
        frame_row0_lit = _frame(
            w, h,
            lambda x, y: pink if 75 <= y < 109 else (white if 120 <= y < 154 else (0, 0, 0)),
        )

        async def fake_recognize_all(bgra, width, height):
            return [
                ("ja", [
                    ("境界線は自分で引いた", 0.51, 75, 109),
                    ("「現実は」って見ないフリをしていた", 0.76, 120, 154),
                ]),
            ]

        syncer._recognize_all = fake_recognize_all

        async def run():
            # 1. During interlude, both preview lines are white -> MUST return None and not jump!
            m_preview = await syncer._recognize_and_match(frame_preview, w, h, lyrics)
            self.assertIsNone(m_preview)
            self.assertEqual(syncer._known_y_bands, [(75, 109), (120, 154)])
            self.assertIsNone(syncer._prev_active_row)
            self.assertLess(listener.get_raw_elapsed_ms(), 76000)

            # 2. When interlude ends and row 0 lights up pink -> MUST detect None -> 0 transition and calibrate!
            syncer._prev_signature = compute_silhouette_signature(frame_preview, w, h)[1]
            syncer._coarsely_synced = True
            syncer._transition_locked = True
            syncer._last_ocr_mono = time.monotonic() - 5.0
            syncer._last_cal_mono = time.monotonic() - 5.0
            await syncer._process_frame(w, h, frame_row0_lit, lyrics, poll_interval_s=0.2)
            self.assertIsNotNone(syncer._transition_mono)
            self.assertEqual(syncer._prev_active_row, 0)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(w, h, frame_row0_lit, lyrics, poll_interval_s=0.2)
            self.assertGreaterEqual(listener.get_raw_elapsed_ms(), 85000)

        asyncio.run(run())

    def test_single_line_uncolored_preview_waits_for_color(self):
        listener = SMTCListener()
        listener._last_title = "ハルジオン"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - 74.0
        lyrics = ParsedLyrics(
            has_words=True,
            lines=[
                LyricLine(65630, duration_ms=6950, text="まだあの日の二人に手を伸ばしてる"),
                LyricLine(85290, duration_ms=1740, text="境界線は自分で引いた"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        w, h = 120, 180
        white = (255, 255, 255)
        pink = (255, 80, 180)
        frame_preview = _frame(
            w, h,
            lambda x, y: white if 75 <= y < 109 else (0, 0, 0),
        )
        frame_row0_lit = _frame(
            w, h,
            lambda x, y: pink if 75 <= y < 109 else (0, 0, 0),
        )

        async def fake_recognize_all(bgra, width, height):
            return [("ja", [("境界線は自分で引いた", 0.51, 75, 109)])]

        syncer._recognize_all = fake_recognize_all

        async def run():
            m_preview = await syncer._recognize_and_match(frame_preview, w, h, lyrics)
            self.assertIsNone(m_preview)
            self.assertEqual(syncer._known_y_bands, [(75, 109)])
            self.assertIsNone(syncer._prev_active_row)
            self.assertLess(listener.get_raw_elapsed_ms(), 76000)

            syncer._prev_signature = compute_silhouette_signature(frame_preview, w, h)[1]
            syncer._coarsely_synced = True
            syncer._transition_locked = True
            syncer._last_ocr_mono = time.monotonic() - 5.0
            syncer._last_cal_mono = time.monotonic() - 5.0
            await syncer._process_frame(w, h, frame_row0_lit, lyrics, poll_interval_s=0.2)
            self.assertIsNotNone(syncer._transition_mono)
            self.assertEqual(syncer._prev_active_row, 0)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(w, h, frame_row0_lit, lyrics, poll_interval_s=0.2)
            self.assertGreaterEqual(listener.get_raw_elapsed_ms(), 85000)

        asyncio.run(run())

    def test_dual_line_ambiguous_highlight_stays_closest_to_clock(self):
        lyrics = ParsedLyrics(
            lines=[
                LyricLine(1000, text="Current lyric line"),
                LyricLine(5000, text="Upcoming preview line"),
            ]
        )
        res = match_ocr_to_lyrics(
            [("Current lyric line", 0.4), ("Upcoming preview line", 0.7)],
            lyrics,
            current_elapsed_ms=2200,
            highlighted_half=None,
            prev_matched_idx=0,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res[0], 0)

    def test_locked_steady_state_blocks_early_adjacent_next_line(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        lyrics = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(1000, text="Line one"),
                LyricLine(5000, text="Line two"),
                LyricLine(10000, text="Line three"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        frame_a = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + y // 3) % 3 == 0 else (0, 0, 0))
        frame_b = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + (y // 3 + 1)) % 3 == 0 else (0, 0, 0))
        target_line = ["Line two"]

        async def fake_recognize(*args, **kwargs):
            return [(target_line[0], 0.5)]

        syncer._recognize = fake_recognize

        async def run():
            listener._play_start_wall = time.monotonic() - 3.0
            syncer._prev_signature = compute_silhouette_signature(frame_a, 60, 30)[1]
            syncer._prev_matched_idx = 0
            syncer._coarsely_synced = True
            syncer._transition_locked = True
            syncer._last_ocr_mono = time.monotonic() - 5.0
            syncer._last_cal_mono = time.monotonic() - 5.0

            # Adjacent next line appears ~2s early -> MUST NOT pull clock forward
            await syncer._process_frame(60, 30, frame_b, lyrics, poll_interval_s=0.2)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(60, 30, frame_b, lyrics, poll_interval_s=0.2)
            self.assertLess(listener.get_raw_elapsed_ms(), 3500)

            # Real forward seek across multiple lines (>3.5s ahead) -> MUST calibrate
            target_line[0] = "Line three"
            syncer._last_ocr_mono = time.monotonic() - 5.0
            syncer._last_cal_mono = time.monotonic() - 5.0
            await syncer._process_frame(60, 30, frame_a, lyrics, poll_interval_s=0.2)
            syncer._transition_mono = time.monotonic() - 0.2
            await syncer._process_frame(60, 30, frame_a, lyrics, poll_interval_s=0.2)
            self.assertGreaterEqual(listener.get_raw_elapsed_ms(), 9800)

        asyncio.run(run())

    def test_same_line_inactive_row_change_does_not_recalibrate(self):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        lyrics = ParsedLyrics(
            has_words=False,
            lines=[
                LyricLine(1000, text="Line zero"),
                LyricLine(5000, text="Line one"),
                LyricLine(10000, text="Line two"),
            ],
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)

        frame_a = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + y // 3) % 3 == 0 else (0, 0, 0))
        frame_b = _frame(60, 30, lambda x, y: (255, 255, 255) if (x // 6 + (y // 3 + 1)) % 3 == 0 else (0, 0, 0))

        ocr_calls = 0

        async def fake_recognize(*args, **kwargs):
            nonlocal ocr_calls
            ocr_calls += 1
            return [("Line one", 0.5)]

        syncer._recognize = fake_recognize

        async def run():
            for locked, prev_frame, next_frame, poll_s in (
                (True, frame_a, frame_b, 0.2),
                (False, frame_b, frame_a, 0.05),
            ):
                listener._play_start_wall = time.monotonic() - 7.5
                syncer._prev_signature = compute_silhouette_signature(prev_frame, 60, 30)[1]
                syncer._prev_matched_idx = 1
                syncer._prev_matched_target_ms = 5000
                syncer._coarsely_synced = True
                syncer._transition_locked = locked
                syncer._transition_mono = None
                syncer._last_ocr_mono = time.monotonic() - 5.0
                syncer._last_cal_mono = time.monotonic() - 5.0

                await syncer._process_frame(60, 30, next_frame, lyrics, poll_interval_s=poll_s)
                self.assertIsNotNone(syncer._transition_mono)
                syncer._transition_mono = time.monotonic() - 0.2
                await syncer._process_frame(60, 30, next_frame, lyrics, poll_interval_s=poll_s)
                self.assertGreaterEqual(listener.get_raw_elapsed_ms(), 7300)
                self.assertEqual(syncer._transition_locked, locked)

        asyncio.run(run())
        self.assertEqual(ocr_calls, 2)


class RedesignedSyncRegressionTests(unittest.TestCase):
    @staticmethod
    def _listener(elapsed_s=1.2):
        listener = SMTCListener()
        listener._last_title = "Song"
        listener._is_playing = True
        listener._play_start_wall = time.monotonic() - elapsed_s
        return listener

    @staticmethod
    def _two_row_frame(active):
        white, pink = (255, 255, 255), (255, 80, 180)
        return _frame(120, 80, lambda x, y: (
            pink if (active == 0 and 12 <= y < 28) or (active == 1 and 48 <= y < 64)
            else white if 12 <= y < 28 or 48 <= y < 64 else (0, 0, 0)
        ))

    def test_premature_netease_first_line_with_ref_lrc_does_not_rush_qq_qrc(self):
        listener = self._listener(1.2)
        lyrics = ParsedLyrics(
            provider="qqmusic", has_words=True,
            lines=[LyricLine(18500, 3500, "第一句歌词"), LyricLine(22000, 4000, "第二句歌词"), LyricLine(26000, 4000, "第三句歌词")],
            netease_ref_lrc="[00:00.50]第一句歌词\n[00:22.00]第二句歌词\n[00:26.00]第三句歌词",
        )
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)
        rows = [("第一句歌词", 0.3, 12, 28), ("第二句歌词", 0.7, 48, 64)]
        async def recognize_all(bgra, w, h): return [("ja", list(rows))]
        syncer._recognize_all = recognize_all
        frame = self._two_row_frame(0)
        asyncio.run(syncer._process_frame(120, 80, frame, lyrics))
        self.assertLess(listener.get_raw_elapsed_ms(), 3500)
        listener._play_start_wall = time.monotonic() - 22.0
        rows[:] = [("第一句歌词", 0.3, 12, 28), ("第二句歌词", 0.7, 48, 64)]
        asyncio.run(syncer._process_frame(120, 80, self._two_row_frame(1), lyrics))
        syncer._transition_mono = time.monotonic() - 0.3
        syncer._last_ocr_mono = time.monotonic() - 3.0
        asyncio.run(syncer._process_frame(120, 80, self._two_row_frame(1), lyrics))
        self.assertLess(abs(listener.get_raw_elapsed_ms() - 22000), 1200)

    def test_fresh_song_start_early_line0_without_ref_lrc_does_not_rush_but_allows_seek_to_later_line(self):
        listener = self._listener(1.0)
        listener._fresh_song_start_mono = time.monotonic()
        lyrics = ParsedLyrics(provider="qqmusic", has_words=True, lines=[
            LyricLine(20000, 5000, "第一句歌词"), LyricLine(25000, 5000, "第二句歌词"), LyricLine(30000, 5000, "第三句歌词")])
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)
        rows = [("第一句歌词", 0.3, 12, 28)]
        async def recognize(*args, **kwargs): return rows
        syncer._recognize = recognize
        asyncio.run(syncer._process_frame(120, 80, self._two_row_frame(0), lyrics))
        self.assertLess(listener.get_raw_elapsed_ms(), 3000)
        listener._play_start_wall = time.monotonic() - 10.0
        rows[:] = [("第三句歌词", 0.3, 12, 28)]
        syncer._prev_signature = None
        syncer._coarsely_synced = False
        asyncio.run(syncer._process_frame(120, 80, self._two_row_frame(0), lyrics))
        self.assertGreaterEqual(listener.get_raw_elapsed_ms(), 29800)

    def test_intro_title_artist_banner_and_credits_do_not_match_chorus_or_preview(self):
        listener = self._listener()
        lyrics = ParsedLyrics(provider="qqmusic", has_words=True, title="Don't let you down", artist="長尾ちえみ", lines=[
            LyricLine(29664, 3420, "色めき立つ人の群れに"), LyricLine(33084, 4000, "いつも自分を重ね合わせ"),
            *[LyricLine(40000 + i * 3000, 3000, f"歌詞{i}" ) for i in range(13)],
            LyricLine(85374, 3126, "Don't let you down"), LyricLine(88500, 3000, "今すぐ駆け出して")])
        syncer = NetEaseOcrSyncer(listener, enabled=True)
        syncer.set_lyrics(lyrics)
        rows = [("Don't let you down (原曲: デザイアドライブ) - 長尾ちえみ", 0.3, 12, 28), ("色めき立つ人の群れに", 0.7, 48, 64)]
        async def recognize_all(bgra, w, h): return [("ja", list(rows))]
        syncer._recognize_all = recognize_all
        self.assertIsNone(asyncio.run(syncer._recognize_and_match(self._two_row_frame(0), 120, 80, lyrics)))
        rows[:] = [("Don't let you down", 0.3, 12, 28), ("今すぐ駆け出して", 0.7, 48, 64)]
        match = asyncio.run(syncer._recognize_and_match(self._two_row_frame(0), 120, 80, lyrics))
        self.assertIsNotNone(match)
        self.assertEqual(match[0], 15)
        self.assertEqual(match[1], 85374)

    def test_early_karaoke_first_char_sweep_detects_active_row(self):
        w, h = 200, 120
        pink, white = (255, 80, 180), (255, 255, 255)
        frame = _frame(w, h, lambda x, y: (
            pink if 15 <= y < 40 and x < 30 else white if 15 <= y < 40 or 75 <= y < 100 else (0, 0, 0)
        ))
        row, _ = detect_active_ocr_line(frame, w, h, [(12, 43), (72, 103)])
        self.assertEqual(row, 0)

    def test_chorus_context_disambiguates_identical_active_line_no_score_clamping(self):
        lyrics = ParsedLyrics(lines=[
            LyricLine(10000, text="夜空に咲く"), LyricLine(14000, text="春の風"), LyricLine(30000, text="中間の歌"),
            LyricLine(40000, text="別の歌"), LyricLine(45000, text="別の次句"), LyricLine(50000, text="夜空に咲く"), LyricLine(54000, text="冬の雪")])
        res = match_ocr_spans([("夜空に咲く", 0.3), ("冬の雪", 0.7)], lyrics, 10500, highlighted_half=0)
        self.assertIsNotNone(res)
        self.assertEqual(res.span.start_idx, 5)
        self.assertEqual(res.resolved_ms, 50000)

    def test_abab_chorus_ordered_next_vs_prev_and_same_line_reocr_no_jump(self):
        lyrics = ParsedLyrics(lines=[LyricLine(t, text=s) for t, s in zip(
            [10000, 14000, 18000, 22000, 26000, 90000, 94000, 98000, 102000, 106000],
            ["A歌詞", "B歌詞", "A歌詞", "B歌詞", "C歌詞"] * 2)])
        same = match_ocr_spans([("A歌詞", 0.5)], lyrics, 11500, prev_matched_idx=0)
        self.assertIsNotNone(same)
        self.assertEqual(same.span.start_idx, 0)
        ordered = match_ocr_spans([("B歌詞", 0.3), ("A歌詞", 0.7)], lyrics, 14100, highlighted_half=0, prev_matched_idx=0)
        self.assertIsNotNone(ordered)
        self.assertEqual(ordered.span.start_idx, 1)
        locked = match_ocr_spans([("B歌詞", 0.3), ("A歌詞", 0.7)], lyrics, 94100, highlighted_half=0, clock_locked=True)
        self.assertIsNotNone(locked)
        self.assertEqual(locked.span.start_idx, 6)

    def test_bidirectional_split_merge_span_context_and_intra_span_fill(self):
        merged = ParsedLyrics(has_words=True, lines=[
            LyricLine(17232, 1855, "それでも人は", [LyricWord(17232, 1855, "それでも人は")]),
            LyricLine(19087, 4428, "醜くも生きようとする", [LyricWord(19087, 4428, "醜くも生きようとする")]),
            LyricLine(23515, 2948, "それを私は", [LyricWord(23515, 2948, "それを私は")]),
            LyricLine(26463, 11637, "とても美しいと思う", [LyricWord(26463, 11637, "とても美しいと思う")])])
        rows = [("それでも人は、醜くも生きようとする", .35), ("それを私は、とても美しいと思う", .75)]
        first = match_ocr_spans(rows, merged, 17232, highlighted_half=0)
        second = match_ocr_spans(rows, merged, 23515, highlighted_half=1)
        self.assertEqual(first.span.start_idx, 0)
        self.assertEqual(second.span.start_idx, 2)
        self.assertGreater(estimate_span_time_ms(merged, first.span, .65), 19500)

        split = ParsedLyrics(has_words=True, lines=[LyricLine(22202, 3049, "僅か数メートルが遥かに思えた", [
            LyricWord(22202, 1490, "僅か数メートルが"), LyricWord(23692, 1559, "遥かに思えた")])])
        halves = [("僅か数メートルが", .35), ("遥かに思えた", .75)]
        upper = match_ocr_spans(halves, split, 22202, highlighted_half=0)
        lower = match_ocr_spans(halves, split, 23692, highlighted_half=1)
        self.assertEqual(upper.resolved_ms, 22202)
        self.assertEqual(lower.resolved_ms, 23692)
        self.assertGreater(estimate_span_time_ms(split, lower.span, .5), 24100)

        staggered = ParsedLyrics(has_words=True, lines=[
            LyricLine(10000, 3000, "君の声を聞かせて", [LyricWord(10000, 1500, "君の声を"), LyricWord(11500, 1500, "聞かせて")]),
            LyricLine(13000, 2000, "今すぐに", [LyricWord(13000, 2000, "今すぐに")])])
        cross = match_ocr_spans([("聞かせて 今すぐに", .5)], staggered, 11500)
        self.assertIsNotNone(cross)
        self.assertEqual(cross.resolved_ms, 11500)


if __name__ == "__main__":
    unittest.main()

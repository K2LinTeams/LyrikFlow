import os
import tempfile
import unittest
from unittest.mock import patch

from core import db_cache, lyrics_fetcher, settings
from core.lyrics_parser import (
    LyricLine,
    LyricWord,
    ParsedLyrics,
    apply_translation,
    estimate_timeline_offset_ms,
    parse_lrc,
    parse_yrc,
)
from core.providers import RawLyricResult, SearchSongItem


class TranslationSourceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir_patcher = patch.object(db_cache, "DATA_DIR", self.temp_dir.name)
        self.db_path_patcher = patch.object(
            db_cache, "DB_PATH", os.path.join(self.temp_dir.name, "test_cache.db")
        )
        self.data_dir_patcher.start()
        self.db_path_patcher.start()
        db_cache.init_db()

    def tearDown(self):
        lyrics_fetcher._mem_cache.clear()
        self.db_path_patcher.stop()
        self.data_dir_patcher.stop()
        self.temp_dir.cleanup()

    @staticmethod
    def _word_lyrics(provider="netease"):
        return ParsedLyrics(
            provider=provider,
            has_words=True,
            trans_provider="old-source",
            lines=[
                LyricLine(1000, 1000, "夜空に咲く", [LyricWord(1000, 500, "夜空"), LyricWord(1500, 500, "に咲く")], "旧译一"),
                LyricLine(3000, 1000, "星が流れる", [LyricWord(3000, 500, "星が"), LyricWord(3500, 500, "流れる")], "旧译二"),
                LyricLine(5000, 1000, "夢を見て", [LyricWord(5000, 500, "夢を"), LyricWord(5500, 500, "見て")], "旧译三"),
                LyricLine(7000, 1000, "朝が来る", [LyricWord(7000, 500, "朝が"), LyricWord(7500, 500, "来る")], "旧译四"),
            ],
        )

    def test_estimate_offset_with_ref_lrc(self):
        parsed = self._word_lyrics()
        for line in parsed.lines:
            line.time_ms += 2400
            for word in line.words:
                word.time_ms += 2400
        ref_lrc = "[00:01.00]夜空に咲く\n[00:03.00]星が流れる\n[00:05.00]夢を見て\n[00:07.00]朝が来る"
        translated = "[00:01.00]Flowers in the night sky\n[00:03.00]Stars are falling\n[00:05.00]Dreaming a dream\n[00:07.00]Morning comes"
        entries = [(1000, "Flowers"), (3000, "Stars"), (5000, "Dreaming"), (7000, "Morning")]
        self.assertLessEqual(abs(estimate_timeline_offset_ms(parsed.lines, entries, ref_lrc) - 2400), 50)

        words_before = [[word.to_dict() for word in line.words] for line in parsed.lines]
        applied, ratio = apply_translation(
            parsed, translated, trans_provider="qqmusic", cross_source=True, ref_lrc_text=ref_lrc
        )
        self.assertTrue(applied)
        self.assertEqual(ratio, 1.0)
        self.assertEqual([line.translation for line in parsed.lines], [
            "Flowers in the night sky", "Stars are falling", "Dreaming a dream", "Morning comes"
        ])
        self.assertEqual([[word.to_dict() for word in line.words] for line in parsed.lines], words_before)
        self.assertEqual(parsed.trans_provider, "qqmusic")

    def test_estimate_offset_without_ref_lrc(self):
        parsed = self._word_lyrics()
        for line in parsed.lines:
            line.time_ms += 1800
            for word in line.words:
                word.time_ms += 1800
        translated = "[00:01.00]Flowers in the night sky\n[00:03.00]Stars are falling\n[00:05.00]Dreaming a dream\n[00:07.00]Morning comes"
        entries = [(1000, "Flowers"), (3000, "Stars"), (5000, "Dreaming"), (7000, "Morning")]
        self.assertLessEqual(abs(estimate_timeline_offset_ms(parsed.lines, entries) - 1800), 50)
        applied, ratio = apply_translation(parsed, translated, "qqmusic", cross_source=True)
        self.assertTrue(applied)
        self.assertEqual(ratio, 1.0)
        self.assertEqual([line.translation for line in parsed.lines], [
            "Flowers in the night sky", "Stars are falling", "Dreaming a dream", "Morning comes"
        ])

    def test_apply_translation_rejects_mismatched_timeline(self):
        parsed = self._word_lyrics()
        original = [line.translation for line in parsed.lines]
        translated = "[10:00.00]Wrong timing one\n[10:02.00]Wrong timing two\n[10:04.00]Wrong timing three\n[10:06.00]Wrong timing four"
        applied, ratio = apply_translation(
            parsed, translated, "qqmusic", cross_source=True, min_match_ratio=0.35
        )
        self.assertFalse(applied)
        self.assertLess(ratio, 0.35)
        self.assertEqual([line.translation for line in parsed.lines], original)
        self.assertEqual(parsed.trans_provider, "old-source")

    def test_db_cache_translations_and_prefs(self):
        db_cache.save_song_cache("Song", "Artist", self._word_lyrics())
        db_cache.save_song_translations("Song", "Artist", {
            "netease": ("网易译文", "[00:01.00]夜空に咲く"),
            "qqmusic": ("QQ译文", "[00:01.10]夜空に咲く"),
        })
        found = db_cache.get_song_translations("Song", "Artist")
        self.assertEqual(set(found), {"netease", "qqmusic"})
        self.assertEqual(found["netease"]["tlyric"], "网易译文")
        self.assertEqual(found["qqmusic"]["ref_lrc"], "[00:01.10]夜空に咲く")
        db_cache.save_song_translations("Song", "Artist", {"qqmusic": ("更新的QQ译文", "参考")})
        self.assertEqual(db_cache.get_song_translations("Song", "Artist")["qqmusic"], {
            "tlyric": "更新的QQ译文", "ref_lrc": "参考"
        })

        db_cache.set_song_trans_pref("Song", "Artist", "qqmusic")
        self.assertEqual(db_cache.get_song_trans_pref("Song", "Artist"), "qqmusic")
        db_cache.set_song_trans_pref("Song", "Artist", "")
        self.assertEqual(db_cache.get_song_trans_pref("Song", "Artist"), "")

    def test_switch_song_translation_cached_and_mem_cache(self):
        parsed = self._word_lyrics()
        db_cache.save_song_cache("Song", "Artist", parsed, sub_name="subtitle")
        db_cache.save_song_translations("Song", "Artist", {
            "netease": ("[00:01.00]网易一\n[00:03.00]网易二\n[00:05.00]网易三\n[00:07.00]网易四", ""),
            "qqmusic": ("[00:01.00]QQ one\n[00:03.00]QQ two\n[00:05.00]QQ three\n[00:07.00]QQ four", ""),
        })
        key = "song|||artist"
        lyrics_fetcher._mem_cache[key] = (parsed, None, "subtitle")

        result, error = lyrics_fetcher.switch_song_translation("Song", "Artist", "qqmusic")
        self.assertEqual(error, "")
        self.assertIsNotNone(result)
        self.assertEqual([line.translation for line in result.lines], ["QQ one", "QQ two", "QQ three", "QQ four"])
        self.assertTrue(all(line.words for line in result.lines))
        self.assertEqual(db_cache.get_song_trans_pref("Song", "Artist"), "qqmusic")
        self.assertEqual([line.translation for line in lyrics_fetcher._mem_cache[key][0].lines], [
            "QQ one", "QQ two", "QQ three", "QQ four"
        ])
        cached = db_cache.get_song_cache("Song", "Artist")
        self.assertEqual([line.translation for line in cached["parsed"].lines], [
            "QQ one", "QQ two", "QQ three", "QQ four"
        ])
        self.assertEqual(cached["parsed"].trans_provider, "qqmusic")

    def test_fetch_and_apply_translation_override_merges_without_losing_words(self):
        title, artist = "Song", "Artist"
        translation = (
            "[00:01.00]New one\n[00:03.00]New two\n"
            "[00:05.00]New three\n[00:07.00]New four"
        )
        cases = (
            ("netease", "new-netease-version"),
            ("qqmusic", "qq-version"),
        )
        for provider, song_id in cases:
            with self.subTest(provider=provider):
                parsed = self._word_lyrics("netease")
                parsed.song_id = "main-song-id"
                original_words = [[word.to_dict() for word in line.words] for line in parsed.lines]
                cover = bytes([1] * 600)
                db_cache.save_song_cache(
                    title, artist, parsed, hd_cover=cover, sub_name="main subtitle",
                    provider="netease", song_id="main-song-id",
                )
                key = "song|||artist"
                lyrics_fetcher._mem_cache[key] = (parsed, cover, "main subtitle")
                item = SearchSongItem(song_id, title, artist, provider=provider)
                raw = RawLyricResult(
                    provider=provider, song_id=song_id, title=title, artist=artist,
                    tlyric=translation, lrc=translation,
                )
                provider_obj = getattr(lyrics_fetcher, f"{provider.upper()}_PROVIDER")
                with patch.object(provider_obj, "get_lyrics", return_value=raw):
                    result, error = lyrics_fetcher.fetch_and_apply_translation_override(
                        title, artist, item
                    )

                self.assertEqual(error, "")
                self.assertIsNotNone(result)
                self.assertEqual([line.translation for line in result.lines], [
                    "New one", "New two", "New three", "New four"
                ])
                self.assertEqual([[word.to_dict() for word in line.words] for line in result.lines], original_words)
                self.assertEqual(result.provider, "netease")
                self.assertEqual(result.song_id, "main-song-id")
                self.assertEqual(result.trans_provider, provider)
                self.assertEqual(db_cache.get_song_trans_pref(title, artist), provider)
                self.assertEqual(db_cache.get_song_translations(title, artist)[provider]["tlyric"], translation)
                cached = db_cache.get_song_cache(title, artist)
                self.assertEqual(cached["parsed"].provider, "netease")
                self.assertEqual(cached["parsed"].song_id, "main-song-id")
                self.assertEqual(cached["parsed"].trans_provider, provider)
                self.assertEqual(cached["hd_cover"], cover)
                self.assertEqual(cached["sub_name"], "main subtitle")
                self.assertEqual(lyrics_fetcher._mem_cache[key][0].trans_provider, provider)
                self.assertEqual(lyrics_fetcher._mem_cache[key][1:], (cover, "main subtitle"))
                lyrics_fetcher._mem_cache.clear()

    def test_fetch_and_apply_translation_override_no_tlyric_does_not_mutate(self):
        title, artist = "Song", "Artist"
        parsed = self._word_lyrics("netease")
        parsed.song_id = "main-song-id"
        db_cache.save_song_cache(title, artist, parsed, provider="netease", song_id="main-song-id")
        before = db_cache.get_song_cache(title, artist)["parsed"].to_dict()
        db_cache.save_song_translations(title, artist, {"netease": ("旧缓存译文", "")})
        db_cache.set_song_trans_pref(title, artist, "netease")
        item = SearchSongItem("missing-translation", title, artist, provider="qqmusic")
        raw = RawLyricResult(provider="qqmusic", song_id=item.song_id, title=title, artist=artist)
        with patch.object(lyrics_fetcher.QQMUSIC_PROVIDER, "get_lyrics", return_value=raw):
            result, error = lyrics_fetcher.fetch_and_apply_translation_override(title, artist, item)

        self.assertIsNone(result)
        self.assertEqual(error, "该版本未提供译文歌词")
        after = db_cache.get_song_cache(title, artist)["parsed"].to_dict()
        self.assertEqual(after, before)
        self.assertEqual(db_cache.get_song_translations(title, artist)["netease"]["tlyric"], "旧缓存译文")
        self.assertEqual(db_cache.get_song_trans_pref(title, artist), "netease")

    def test_fetch_lyrics_multi_respects_preferred_trans_provider(self):
        title, artist = "Song", "Artist"
        netease_item = SearchSongItem("n1", title, artist, provider="netease")
        qq_item = SearchSongItem("q1", title, artist, provider="qqmusic")
        netease_raw = RawLyricResult(
            provider="netease", song_id="n1", title=title, artist=artist,
            yrc="[1000,1000](1000,500,0)夜空(1500,500,0)に咲く\n"
                "[3000,1000](3000,500,0)星が(3500,500,0)流れる\n"
                "[5000,1000](5000,500,0)夢を(5500,500,0)見て",
            tlyric="[00:01.00]网易一\n[00:03.00]网易二\n[00:05.00]网易三",
        )
        qq_raw = RawLyricResult(
            provider="qqmusic", song_id="q1", title=title, artist=artist,
            qrc="[1000,1000]夜空(1000,500)に咲く(1500,500)\n"
                "[3000,1000]星が(3000,500)流れる(3500,500)\n"
                "[5000,1000]夢を(5000,500)見て(5500,500)",
            lrc="[00:01.00]夜空に咲く\n[00:03.00]星が流れる\n[00:05.00]夢を見て",
            tlyric="[00:01.00]QQ one\n[00:03.00]QQ two\n[00:05.00]QQ three",
        )
        with (
            patch.object(lyrics_fetcher.db_cache, "get_song_cache", return_value=None),
            patch.object(lyrics_fetcher.NETEASE_PROVIDER, "search_song", return_value=netease_item),
            patch.object(lyrics_fetcher.NETEASE_PROVIDER, "get_lyrics", return_value=netease_raw),
            patch.object(lyrics_fetcher.QQMUSIC_PROVIDER, "search_song_with_lyrics", return_value=(qq_item, qq_raw)),
            patch.object(lyrics_fetcher.QQMUSIC_PROVIDER, "download_cover", return_value=None),
            patch.object(lyrics_fetcher.NETEASE_PROVIDER, "download_cover", return_value=None),
            patch.object(settings, "get_preferred_trans_provider", return_value="qqmusic"),
        ):
            parsed, _, _ = lyrics_fetcher.fetch_lyrics_multi(title, artist)

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.provider, "netease")
        self.assertTrue(parsed.has_words)
        self.assertEqual([line.translation for line in parsed.lines], ["QQ one", "QQ two", "QQ three"])
        self.assertEqual(parsed.trans_provider, "qqmusic")
        found = db_cache.get_song_translations(title, artist)
        self.assertEqual(set(found), {"netease", "qqmusic"})


if __name__ == "__main__":
    unittest.main()

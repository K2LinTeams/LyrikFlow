import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from core import ai_assistant, db_cache, lyrics_fetcher, settings
from core.providers import RawLyricResult, SearchSongItem


class AIAssistantTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir_patcher = patch.object(db_cache, "DATA_DIR", self.temp_dir.name)
        self.db_path_patcher = patch.object(
            db_cache, "DB_PATH", os.path.join(self.temp_dir.name, "test_cache.db")
        )
        self.config_path_patcher = patch.object(
            settings, "get_config_path", return_value=os.path.join(self.temp_dir.name, "config.yaml")
        )
        self.data_dir_patcher.start()
        self.db_path_patcher.start()
        self.config_path_patcher.start()
        settings._CACHE = None
        lyrics_fetcher._mem_cache.clear()
        db_cache.init_db()

    def tearDown(self):
        lyrics_fetcher._mem_cache.clear()
        settings._CACHE = None
        self.config_path_patcher.stop()
        self.db_path_patcher.stop()
        self.data_dir_patcher.stop()
        self.temp_dir.cleanup()

    @staticmethod
    def _ai_response(content):
        response = Mock()
        response.json.return_value = {"choices": [{"message": {"content": content}}]}
        return response

    @staticmethod
    def _enable_ai():
        settings.set_ai_enabled(True)
        settings.set_ai_base_url("http://localhost:1234/v1/")
        settings.set_ai_api_key("")
        settings.set_ai_model("local-model")

    @staticmethod
    def _items(provider):
        return [
            SearchSongItem(f"{provider}-old", "Song (Live)", "Artist", provider=provider),
            SearchSongItem(f"{provider}-studio", "Song", "Artist", provider=provider),
        ]

    @staticmethod
    def _raw(provider, song_id, *, translation=True):
        lyrics = "[00:01.00]Hello world\n[00:03.00]Stars are falling\n[00:05.00]Morning comes"
        translated = (
            "[00:01.00]你好世界\n[00:03.00]星星落下\n[00:05.00]清晨到来"
            if translation else ""
        )
        return RawLyricResult(
            provider=provider, song_id=song_id, title="Song", artist="Artist",
            lrc=lyrics, tlyric=translated,
        )

    def _patch_fetch_providers(self, *, netease_items=None, qq_items=None, translations=True):
        netease_items = netease_items or [SearchSongItem("n1", "Song", "Artist", provider="netease")]
        qq_items = qq_items or [SearchSongItem("q1", "Song", "Artist", provider="qqmusic")]
        netease = lyrics_fetcher.NETEASE_PROVIDER
        qq = lyrics_fetcher.QQMUSIC_PROVIDER
        lrclib = lyrics_fetcher.LRCLIB_PROVIDER
        return (
            patch.object(netease, "search_songs", return_value=netease_items),
            patch.object(netease, "search_song", return_value=netease_items[0] if netease_items else None),
            patch.object(netease, "get_lyrics", side_effect=lambda item: self._raw("netease", item.song_id, translation=translations)),
            patch.object(netease, "download_cover", return_value=None),
            patch.object(qq, "search_songs", return_value=qq_items),
            patch.object(qq, "search_song_with_lyrics", side_effect=lambda title, artist: (
                (qq_items[0], None) if qq_items else (None, None)
            )),
            patch.object(qq, "get_lyrics", side_effect=lambda item: self._raw("qqmusic", item.song_id, translation=translations)),
            patch.object(qq, "download_cover", return_value=None),
            patch.object(lrclib, "search_song", return_value=None),
        )

    def test_ai_settings_read_write_validation_and_readiness(self):
        settings.set_ai_enabled(True)
        settings.set_ai_base_url(" http://localhost:8080/v1/// ")
        settings.set_ai_api_key(" token ")
        settings.set_ai_model(" model ")
        settings.set_ai_timeout_sec(2)
        settings.set_ai_auto_match_version(False)
        settings.set_ai_auto_select_translation(False)
        settings.set_ai_fallback_translate(True)
        settings.set_ai_translation_style_preset("poetic")
        settings.set_ai_translation_style_custom(" keep the rhyme ")

        self.assertTrue(settings.get_ai_enabled())
        self.assertEqual(settings.get_ai_base_url(), "http://localhost:8080/v1")
        self.assertEqual(settings.get_ai_api_key(), "token")
        self.assertEqual(settings.get_ai_model(), "model")
        self.assertEqual(settings.get_ai_timeout_sec(), 3)
        self.assertFalse(settings.get_ai_auto_match_version())
        self.assertFalse(settings.get_ai_auto_select_translation())
        self.assertTrue(settings.get_ai_fallback_translate())
        self.assertEqual(settings.get_ai_translation_style_preset(), "poetic")
        self.assertEqual(settings.get_ai_translation_style_custom(), " keep the rhyme ")
        self.assertEqual(settings.get_ai_config()["model"], "model")
        self.assertTrue(settings.is_ai_ready())  # 本地接口允许空 API key。

        settings.set_ai_timeout_sec(99)
        self.assertEqual(settings.get_ai_timeout_sec(), 60)
        settings.set_ai_timeout_sec("invalid")
        self.assertEqual(settings.get_ai_timeout_sec(), 8)
        settings.set_ai_translation_style_preset("unknown")
        self.assertEqual(settings.get_ai_translation_style_preset(), "balanced")
        settings.set_ai_base_url(" ")
        self.assertFalse(settings.is_ai_ready())
        settings.set_ai_base_url("http://localhost/v1")
        settings.set_ai_model("")
        self.assertFalse(settings.is_ai_ready())
        settings.set_ai_model("model")
        settings.set_ai_enabled(False)
        self.assertFalse(settings.is_ai_ready())

    def test_url_normalization_and_json_extraction(self):
        self.assertEqual(
            ai_assistant._normalize_chat_url(" https://example.test/v1/// "),
            "https://example.test/v1/chat/completions",
        )
        self.assertEqual(
            ai_assistant._normalize_chat_url("https://example.test/v1/chat/completions/"),
            "https://example.test/v1/chat/completions",
        )
        cases = (
            ('{"index": 1}', {"index": 1}),
            ('```json\n{"index": 2}\n```', {"index": 2}),
            ('<think>reasoning</think>\n{"provider":"qqmusic"}', {"provider": "qqmusic"}),
            ("not json {{{", None),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(ai_assistant._extract_json_object(text), expected)

    def test_choose_best_version_success_and_no_candidate_request(self):
        self._enable_ai()
        candidates = self._items("netease")
        with patch("core.ai_assistant.requests.post", return_value=self._ai_response('{"index":1}')) as post:
            chosen = ai_assistant.choose_best_version("Song", "Artist", candidates, provider="netease")
            self.assertIs(chosen, candidates[1])
            self.assertIsNone(ai_assistant.choose_best_version("Song", "Artist", candidates[:1]))
            self.assertEqual(post.call_count, 1)

    def test_choose_best_version_handles_http_json_and_index_errors(self):
        self._enable_ai()
        candidates = self._items("netease")
        for side_effect, content in ((requests.ConnectionError("offline"), None), (None, "bad response"), (None, '{"index":9}')):
            with self.subTest(side_effect=side_effect, content=content):
                if side_effect:
                    mocked = patch("core.ai_assistant.requests.post", side_effect=side_effect)
                else:
                    mocked = patch("core.ai_assistant.requests.post", return_value=self._ai_response(content))
                with mocked:
                    self.assertIsNone(ai_assistant.choose_best_version("Song", "Artist", candidates))

    def test_choose_preferred_translation_validates_candidates_and_result(self):
        self._enable_ai()
        samples = {
            "netease": [("hello", "你好")],
            "qqmusic": [("hello", "哈喽")],
        }
        for answer, expected in (( '{"provider":"qqmusic"}', "qqmusic"), ('{"provider":"netease"}', "netease")):
            with self.subTest(answer=answer):
                with patch("core.ai_assistant.requests.post", return_value=self._ai_response(answer)) as post:
                    self.assertEqual(
                        ai_assistant.choose_preferred_translation("Song", "Artist", samples, "balanced"),
                        expected,
                    )
                    self.assertIsNone(ai_assistant.choose_preferred_translation(
                        "Song", "Artist", {"netease": [("hello", "你好")], "qqmusic": [("", " ")]}, "balanced"
                    ))
                    self.assertEqual(post.call_count, 1)

    def test_translate_lines_skips_chinese_deduplicates_restores_and_handles_errors(self):
        self._enable_ai()
        with patch("core.ai_assistant.requests.post") as post:
            self.assertIsNone(ai_assistant.translate_lyrics_lines("Song", "Artist", ["你好世界"], "balanced"))
            post.assert_not_called()

        response = self._ai_response('{"translations":{"0":"你好","1":"再见"}}')
        with patch("core.ai_assistant.requests.post", return_value=response) as post:
            translated = ai_assistant.translate_lyrics_lines(
                "Song", "Artist", ["Hello", "", "Goodbye", "Hello"], "balanced", style_preset="literal"
            )
        self.assertEqual(translated, ["你好", "", "再见", "你好"])
        self.assertEqual(post.call_count, 1)
        sent_messages = post.call_args.kwargs["json"]["messages"]
        self.assertEqual([m["role"] for m in sent_messages], ["system", "user"])
        self.assertEqual(post.call_args.kwargs["json"]["temperature"], 0.0)
        user_payload = json.loads(sent_messages[1]["content"])
        self.assertEqual(list(user_payload["lines"].values()), ["Hello", "Goodbye"])
        self.assertEqual(user_payload["full_lyrics_context"], "Hello\n\nGoodbye\nHello")

        with patch("core.ai_assistant.requests.post", return_value=response) as post:
            ai_assistant.translate_lyrics_lines(
                "Song", "Artist", ["Hello"], ai_assistant.TRANSLATION_STYLE_PRESETS["poetic"][1], style_preset="poetic"
            )
        self.assertEqual(post.call_args.kwargs["json"]["temperature"], 0.35)
        self.assertIn("月轮悬沉湖面 流光映入眼帘", post.call_args.kwargs["json"]["messages"][0]["content"])

        with patch("core.ai_assistant.requests.post", side_effect=RuntimeError("offline")):
            self.assertIsNone(ai_assistant.translate_lyrics_lines("Song", "Artist", ["Hello"], "balanced"))

        lines_60 = [f"Line {i}" for i in range(60)]
        payload_60 = {"translations": {str(i): f"第{i}句" for i in range(60)}}
        with patch(
            "core.ai_assistant.requests.post",
            return_value=self._ai_response(json.dumps(payload_60, ensure_ascii=False)),
        ) as post:
            translated_60 = ai_assistant.translate_lyrics_lines("Song", "Artist", lines_60, "balanced")
        self.assertEqual(post.call_count, 1)
        self.assertNotIn("max_tokens", post.call_args.kwargs["json"])
        self.assertEqual(translated_60, [f"第{i}句" for i in range(60)])

    def test_fetch_multi_ai_selects_version_and_cache_avoids_repeat_request(self):
        self._enable_ai()
        settings.set_ai_auto_match_version(True)
        settings.set_ai_auto_select_translation(False)
        netease_items = self._items("netease")
        qq_items = self._items("qqmusic")
        patches = self._patch_fetch_providers(netease_items=netease_items, qq_items=qq_items)
        with patches[0], patches[1], patches[2] as get_netease, patches[3], patches[4], patches[5], patches[6] as get_qq, patches[7], patches[8], patch(
            "core.ai_assistant.requests.post", return_value=self._ai_response('{"netease":1,"qqmusic":1}')
        ) as post:
            first, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
            self.assertIsNotNone(first)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(get_netease.call_args.args[0].song_id, "netease-studio")
            self.assertEqual(get_qq.call_args.args[0].song_id, "qqmusic-studio")
            second, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
            self.assertEqual(post.call_count, 1)
        self.assertEqual(first.to_dict(), second.to_dict())

    def test_fetch_multi_ai_selects_translation_and_persists_song_preference(self):
        self._enable_ai()
        settings.set_ai_auto_match_version(False)
        settings.set_ai_auto_select_translation(True)
        patches = self._patch_fetch_providers()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patch(
            "core.ai_assistant.requests.post", return_value=self._ai_response('{"provider":"qqmusic"}')
        ) as post:
            parsed, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.trans_provider, "qqmusic")
        self.assertEqual(db_cache.get_song_trans_pref("Song", "Artist"), "qqmusic")
        self.assertEqual(post.call_count, 1)

    def test_fetch_multi_ai_fallback_translation_and_disabled_setting(self):
        self._enable_ai()
        settings.set_ai_auto_match_version(False)
        settings.set_ai_auto_select_translation(False)
        settings.set_ai_fallback_translate(True)
        patches = self._patch_fetch_providers(translations=False)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patch(
            "core.ai_assistant.requests.post",
            return_value=self._ai_response('{"translations":{"0":"你好","1":"星辰落下","2":"清晨来临"}}'),
        ) as post:
            parsed, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.trans_provider, "ai")
        self.assertEqual([line.translation for line in parsed.lines], ["你好", "星辰落下", "清晨来临"])
        self.assertEqual(set(db_cache.get_song_translations("Song", "Artist")), {"ai"})
        self.assertEqual(post.call_count, 1)

        lyrics_fetcher._mem_cache.clear()
        settings.set_ai_fallback_translate(False)
        disabled_patches = self._patch_fetch_providers(translations=False)
        with disabled_patches[0], disabled_patches[1], disabled_patches[2], disabled_patches[3], disabled_patches[4], disabled_patches[5], disabled_patches[6], disabled_patches[7], disabled_patches[8], patch(
            "core.ai_assistant.requests.post"
        ) as post:
            with patch.object(db_cache, "get_song_cache", return_value=None):
                parsed_disabled, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertIsNotNone(parsed_disabled)
        self.assertFalse(any(line.translation for line in parsed_disabled.lines))
        post.assert_not_called()

    def test_cached_song_without_translation_triggers_ai_fallback_once(self):
        self._enable_ai()
        settings.set_ai_auto_match_version(False)
        settings.set_ai_auto_select_translation(False)
        settings.set_ai_fallback_translate(False)
        patches = self._patch_fetch_providers(translations=False)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            untranslated, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertIsNotNone(untranslated)
        self.assertFalse(any(line.translation for line in untranslated.lines))

        settings.set_ai_fallback_translate(True)
        lyrics_fetcher._mem_cache.clear()
        with patch(
            "core.ai_assistant.requests.post",
            return_value=self._ai_response('{"translations":{"0":"你好","1":"星辰落下","2":"清晨来临"}}'),
        ) as post:
            translated_from_db, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
            again_from_mem, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(translated_from_db.trans_provider, "ai")
        self.assertEqual([line.translation for line in translated_from_db.lines], ["你好", "星辰落下", "清晨来临"])
        self.assertEqual([line.translation for line in again_from_mem.lines], ["你好", "星辰落下", "清晨来临"])

    def test_override_version_without_translation_triggers_ai_fallback(self):
        self._enable_ai()
        settings.set_ai_fallback_translate(True)
        item = SearchSongItem(provider="netease", song_id="override-1", title="千之缘", artist="himmel")
        raw = RawLyricResult(
            provider="netease",
            song_id="override-1",
            title="千之缘",
            artist="himmel",
            lrc="[00:01.00]空に向かう\n[00:03.00]爛漫たる夜桜\n",
            tlyric="",
        )
        with patch.object(lyrics_fetcher.NETEASE_PROVIDER, "get_lyrics", return_value=raw), patch(
            "core.ai_assistant.requests.post",
            return_value=self._ai_response('{"translations":{"0":"向着天空","1":"烂漫夜樱"}}'),
        ) as post:
            parsed, _, _ = lyrics_fetcher.fetch_and_apply_override("千之缘", "himmel", item)
        self.assertIsNotNone(parsed)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(parsed.trans_provider, "ai")
        self.assertEqual([line.translation for line in parsed.lines], ["向着天空", "烂漫夜樱"])

    def test_unambiguous_top_candidate_skips_ai_version_match(self):
        self._enable_ai()
        settings.set_ai_auto_match_version(True)
        settings.set_ai_auto_select_translation(False)
        netease_items = [
            SearchSongItem("netease-exact", "Song", "Artist", provider="netease"),
            SearchSongItem("netease-live", "Song (Live)", "Artist", provider="netease"),
        ]
        qq_items = [
            SearchSongItem("qq-exact", "Song", "Artist", provider="qqmusic"),
            SearchSongItem("qq-remix", "Song (Remix)", "Artist", provider="qqmusic"),
        ]
        patches = self._patch_fetch_providers(netease_items=netease_items, qq_items=qq_items)
        with patches[0], patches[1], patches[2] as get_netease, patches[3], patches[4], patches[5], patches[6] as get_qq, patches[7], patches[8], patch(
            "core.ai_assistant.requests.post"
        ) as post:
            parsed, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertIsNotNone(parsed)
        post.assert_not_called()
        self.assertEqual(get_netease.call_args.args[0].song_id, "netease-exact")
        self.assertEqual(get_qq.call_args.args[0].song_id, "qq-exact")

    def test_dynamic_lyrics_probing_upgrades_lrc_to_yrc_preserving_translation(self):
        self._enable_ai()
        settings.set_ai_auto_match_version(True)
        settings.set_ai_auto_select_translation(False)
        netease_items = [
            SearchSongItem("netease-lrc", "Song", "Artist", provider="netease"),
            SearchSongItem("netease-yrc", "Song", "Artist", provider="netease"),
        ]
        raw_lrc = RawLyricResult(
            provider="netease",
            song_id="netease-lrc",
            title="Song",
            artist="Artist",
            lrc="[00:01.00]Hello world\n[00:03.00]Stars fall\n",
            tlyric="[00:01.00]你好世界\n[00:03.00]星辰落下\n",
        )
        raw_yrc = RawLyricResult(
            provider="netease",
            song_id="netease-yrc",
            title="Song",
            artist="Artist",
            yrc="[1000,1000](1000,500,0)Hello (1500,500,0)world\n[3000,1000](3000,500,0)Stars (3500,500,0)fall\n",
            tlyric="",
        )
        patches = self._patch_fetch_providers(netease_items=netease_items, translations=False)
        with patches[0], patches[1], patch.object(
            lyrics_fetcher.NETEASE_PROVIDER,
            "get_lyrics",
            side_effect=lambda item: raw_yrc if item.song_id == "netease-yrc" else raw_lrc,
        ), patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patch(
            "core.ai_assistant.requests.post"
        ) as post:
            parsed, _, _ = lyrics_fetcher.fetch_lyrics_multi("Song", "Artist")
        self.assertIsNotNone(parsed)
        post.assert_not_called()
        self.assertTrue(parsed.has_words)
        self.assertEqual(parsed.song_id, "netease-yrc")
        self.assertEqual([line.translation for line in parsed.lines], ["你好世界", "星辰落下"])


if __name__ == "__main__":
    unittest.main()

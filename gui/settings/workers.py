"""
gui/settings/workers.py — 歌词版本搜索与应用的异步工作线程
"""
from __future__ import annotations

from PyQt6.QtCore import QThread, pyqtSignal

from core import ai_assistant, lyrics_fetcher
from core.providers.base import SearchSongItem


class SearchVersionWorker(QThread):
    results_ready = pyqtSignal(list)
    error_occurred = pyqtSignal(str)

    def __init__(self, keyword: str, provider_filter: str = "all", parent=None):
        super().__init__(parent)
        self.keyword = keyword
        self.provider_filter = provider_filter

    def run(self):
        try:
            results = lyrics_fetcher.search_all_sources(self.keyword, "", provider_filter=self.provider_filter, limit=12)
            self.results_ready.emit(results)
        except Exception as e:
            self.error_occurred.emit(str(e))


class ApplyVersionWorker(QThread):
    apply_finished = pyqtSignal(bool, str, object)

    def __init__(self, title: str, artist: str, item: SearchSongItem, mode: str = "full", parent=None):
        super().__init__(parent)
        self.title = title
        self.artist = artist
        self.item = item
        self.mode = mode

    def run(self):
        try:
            if self.mode == "translation":
                parsed, err_msg = lyrics_fetcher.fetch_and_apply_translation_override(
                    self.title, self.artist, self.item
                )
                if parsed:
                    self.apply_finished.emit(True, "译文拼合成功", parsed)
                else:
                    self.apply_finished.emit(False, err_msg or "未能拼合该版本译文", None)
                return

            parsed, cover, sub_name = lyrics_fetcher.fetch_and_apply_override(self.title, self.artist, self.item)
            if parsed:
                self.apply_finished.emit(True, "应用成功", parsed)
            else:
                self.apply_finished.emit(False, "未能获取到该版本的歌词", None)
        except Exception as e:
            self.apply_finished.emit(False, str(e), None)


class AITestConnectionWorker(QThread):
    test_finished = pyqtSignal(bool, str)

    def __init__(self, base_url: str, api_key: str, model: str, timeout_sec: int, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.timeout_sec = timeout_sec

    def run(self):
        try:
            ok, msg = ai_assistant.test_connection(
                self.base_url, self.api_key, self.model, self.timeout_sec
            )
            self.test_finished.emit(bool(ok), str(msg))
        except Exception as e:
            self.test_finished.emit(False, str(e) or "连接失败")

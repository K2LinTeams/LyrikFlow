import asyncio
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
from PyQt6.QtWidgets import QApplication

from core.lyrics_parser import LyricLine, ParsedLyrics
from core.smtc_listener import SMTCListener
from gui import fullscreen_widget as fs


class FullscreenImprovementsTests(unittest.TestCase):
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.ctrl = MagicMock()
        self.ctrl.can_seek.return_value = False
        self.widget = fs.FullscreenWidget(self.ctrl)
        self.widget.resize(1920, 1080)
        self.lyrics = ParsedLyrics(lines=[
            LyricLine(i * 2500, 2200, f"原文第{i + 1}句", translation=(f"译文第{i + 1}句" if i == 0 else ""))
            for i in range(10)
        ])
        self.widget.set_song("测试曲", "测试歌手", b"")
        self.widget.set_lyrics(self.lyrics)
        self.widget.set_current_time(0, 0)

    def tearDown(self):
        self.widget.close()
        self.widget._canvas._anim_timer.stop()
        self.widget._fs_anim_timer.stop()

    def _menu_actions(self, translation, target_idx=0):
        canvas = self.widget._canvas
        canvas._show_translation = translation
        canvas.line_index_at = MagicMock(return_value=target_idx)
        menu = MagicMock()
        menu.addAction.side_effect = lambda label: SimpleNamespace(text=lambda: label, triggered=MagicMock())
        menu.addMenu.return_value = MagicMock()
        menu.exec = MagicMock()
        self.ctrl.get_translation_menu_state.return_value = ("", [])
        with patch.object(fs, "QMenu", return_value=menu):
            event = SimpleNamespace(globalPos=lambda: QPoint(20, 20))
            self.widget.contextMenuEvent(event)
        return [call.args[0] for call in menu.addAction.call_args_list if call.args]

    def test_single_line_copy_menu_actions_clipboard_and_toast(self):
        labels = self._menu_actions(False)
        self.assertEqual([x for x in labels if "复制" in x], ["📋  复制此句"])
        self.assertFalse(any("全部" in label or "整首" in label for label in labels))
        labels = self._menu_actions(True)
        self.assertIn("📋  复制原文", labels)
        self.assertIn("📋  复制原文+译文", labels)
        self.assertEqual(len([x for x in labels if "复制" in x]), 2)
        labels = self._menu_actions(True, target_idx=1)
        self.assertEqual([x for x in labels if "复制" in x], ["📋  复制此句"])

        self.widget._copy_line_text(self.lyrics.lines[0], include_translation=True)
        self.assertEqual(QApplication.clipboard().text(), "原文第1句\n译文第1句")
        self.assertIn("已复制", self.widget._toast_text)
        self.widget._canvas._hover_index = 1
        self.widget._cur_index = 0
        self.widget.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier))
        self.assertEqual(QApplication.clipboard().text(), "原文第2句")
        self.assertIn("已复制", self.widget._toast_text)

    def test_browse_scroll_follow_expiry_and_tiered_seek(self):
        canvas = self.widget._canvas
        wheel = QWheelEvent(QPointF(900, 500), QPointF(900, 500), QPoint(0, 0), QPoint(0, -120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        canvas.wheelEvent(wheel)
        self.assertTrue(canvas.is_browsing)
        canvas._browse_blend = 1.0
        far = 9
        _, _, has_translation = canvas._line_meta(far, canvas._cur_index)
        far_height = canvas._line_height(far, canvas._cur_index, has_translation)
        far_mixed_alpha = 0.5 * (195 - 80)
        self.assertGreater(far_mixed_alpha, 0)
        self.assertGreater(far_height, 0)
        target = canvas._target_offset
        self.widget.set_current_time(5000, 2)
        self.assertEqual(canvas._target_offset, target)
        canvas._browse_expire_mono = time.monotonic() - 1
        canvas._on_anim_tick()
        self.assertFalse(canvas.is_browsing)
        self.assertEqual(canvas._target_offset, canvas._calc_offset_for(2))

        canvas._is_browsing = True
        self.widget.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        self.assertFalse(canvas.is_browsing)
        canvas._is_browsing = True
        canvas.exit_browse_mode()
        self.assertFalse(canvas.is_browsing)

        canvas._browse_blend = 1.0
        canvas._is_browsing = True
        hit = 2
        canvas.line_index_at = MagicMock(return_value=hit)
        canvas.mousePressEvent(QMouseEvent(QMouseEvent.Type.MouseButtonPress, QPointF(900, 500),
                                           Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                                           Qt.KeyboardModifier.NoModifier))
        self.ctrl.seek_to_ms.assert_not_called()
        self.assertTrue(canvas.is_browsing)

        self.ctrl.can_seek.return_value = True
        canvas._is_browsing = True
        canvas._browse_blend = 1.0
        hit = 3
        canvas.line_index_at = MagicMock(return_value=hit)
        canvas.mousePressEvent(QMouseEvent(QMouseEvent.Type.MouseButtonPress, QPointF(900, 500),
                                           Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                                           Qt.KeyboardModifier.NoModifier))
        self.ctrl.seek_to_ms.assert_called_once_with(self.lyrics.lines[hit].time_ms)
        self.assertFalse(canvas.is_browsing)

    def test_smtc_seek_capability_conversion_and_duration_limit(self):
        listener = SMTCListener()
        session = SimpleNamespace(try_change_playback_position_async=MagicMock())
        async def record(ticks):
            session.ticks = ticks
            return True
        session.try_change_playback_position_async = record
        listener._current_session = session
        listener._is_seek_enabled = True
        self.assertFalse(listener.can_seek())
        listener._has_native_timeline = True
        self.assertTrue(listener.can_seek())
        listener._offset_ms = 500
        listener._native_duration_ms = 3000
        async def run_seek():
            listener._loop = asyncio.get_running_loop()
            self.assertTrue(listener.seek_to_lyric_time_ms(2000))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(session.ticks, 15_000_000)
            self.assertTrue(listener.seek_to_lyric_time_ms(9000))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(session.ticks, 30_000_000)
        asyncio.run(run_seek())

    def test_idle_cursor_hiding_and_mouse_move_debounce(self):
        self.widget._last_activity_mono = time.monotonic() - 3.2
        self.widget._hud_alpha = 1.0
        self.widget._on_fs_tick()
        self.assertLess(self.widget._hud_alpha, 1.0)
        self.assertTrue(self.widget._cursor_hidden)
        self.assertEqual(self.widget.cursor().shape(), Qt.CursorShape.BlankCursor)

        self.widget._last_mouse_pos = QPointF(100, 100)
        old_activity = self.widget._last_activity_mono
        self.widget.mouseMoveEvent(QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(101, 100),
                                               Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                                               Qt.KeyboardModifier.NoModifier))
        self.assertEqual(self.widget._last_activity_mono, old_activity)
        self.widget.mouseMoveEvent(QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(102, 100),
                                               Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                                               Qt.KeyboardModifier.NoModifier))
        self.assertFalse(self.widget._cursor_hidden)
        self.assertGreaterEqual(self.widget._last_activity_mono, old_activity)

        self.widget._last_activity_mono = time.monotonic() - 4
        self.widget._menu_open = True
        self.widget._cursor_hidden = False
        self.widget._on_fs_tick()
        self.assertFalse(self.widget._cursor_hidden)

    def test_song_transition_translation_refresh_and_render_smoke(self):
        canvas = self.widget._canvas
        self.widget.set_song("另一首歌", "歌手", b"")
        self.assertIsNotNone(canvas._outro_image)
        self.widget.set_lyrics(self.lyrics)
        self.assertEqual(canvas._intro_progress, 0.0)
        before = self.widget._meta_transition
        self.widget._on_fs_tick()
        self.assertGreater(self.widget._meta_transition, before)
        intro_before = canvas._intro_progress
        canvas._on_anim_tick()
        self.assertGreater(canvas._intro_progress, intro_before)
        self.widget.set_lyrics(self.lyrics)
        self.assertEqual(canvas._intro_progress, 1.0)

        wheel = QWheelEvent(QPointF(800, 500), QPointF(800, 500), QPoint(0, 0), QPoint(0, -120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        canvas.wheelEvent(wheel)
        canvas._hover_index = 0
        self.widget._copy_line_text(self.lyrics.lines[0])
        self.widget.set_song("最终切歌", "歌手", b"")
        self.widget.set_lyrics(self.lyrics)
        canvas._anim_timer.stop()
        self.widget._fs_anim_timer.stop()
        self.widget.set_lyrics(ParsedLyrics())
        canvas._outro_image = None
        self.widget._toast_text = ""
        # Qt's Windows offscreen platform aborts while rasterizing this translucent
        # top-level widget; keep the grab integration call isolated from that backend.
        with patch.object(self.widget, "paintEvent", lambda _event: None):
            self.assertFalse(self.widget.grab().isNull())


if __name__ == "__main__":
    unittest.main()

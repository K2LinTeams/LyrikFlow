import os
import struct
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication

from core import settings
from core.smtc_listener import SMTCListener
from gui.app_icon import ICO_SIZES, save_multi_size_ico
from scripts.build_nuitka import collect_winrt_nuitka_args


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _assert_valid_ico_frames(test_case: unittest.TestCase, ico_path: str) -> None:
    with open(ico_path, "rb") as f:
        data = f.read()

    reserved, ico_type, count = struct.unpack("<HHH", data[:6])
    test_case.assertEqual(reserved, 0)
    test_case.assertEqual(ico_type, 1)
    test_case.assertEqual(count, len(ICO_SIZES))

    for idx, expected_size in enumerate(ICO_SIZES):
        entry_off = 6 + idx * 16
        w, h, _cc, _res, planes, bpp, byte_size, offset = struct.unpack(
            "<BBBBHHII", data[entry_off : entry_off + 16]
        )
        expected_wh = 0 if expected_size >= 256 else expected_size
        test_case.assertEqual(w, expected_wh)
        test_case.assertEqual(h, expected_wh)
        test_case.assertEqual(planes, 1)
        test_case.assertEqual(bpp, 32)

        payload = data[offset : offset + byte_size]
        test_case.assertEqual(len(payload), byte_size)
        if expected_size < 256:
            bi_size, bi_w, bi_h, bi_planes, bi_bpp = struct.unpack("<IiiHH", payload[:16])
            test_case.assertEqual(bi_size, 40)
            test_case.assertEqual(bi_w, expected_size)
            test_case.assertEqual(bi_h, expected_size * 2)
            test_case.assertEqual(bi_planes, 1)
            test_case.assertEqual(bi_bpp, 32)
        else:
            test_case.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"))

    icon = QIcon(ico_path)
    test_case.assertFalse(icon.isNull())


class BuildAndIconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_save_multi_size_ico_writes_dib_and_png_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ico_path = os.path.join(tmpdir, "test_icon.ico")
            save_multi_size_ico(ico_path)
            _assert_valid_ico_frames(self, ico_path)

    def test_repo_assets_icon_ico_is_valid(self) -> None:
        repo_ico = os.path.join(PROJECT_ROOT, "assets", "icon.ico")
        self.assertTrue(os.path.isfile(repo_ico))
        _assert_valid_ico_frames(self, repo_ico)

    def test_collect_winrt_nuitka_args_includes_packages_and_tables(self) -> None:
        args = collect_winrt_nuitka_args()
        expected_packages = [
            "winrt",
            "winrt.runtime",
            "winrt.system",
            "winrt.windows.foundation",
            "winrt.windows.foundation.collections",
            "winrt.windows.globalization",
            "winrt.windows.graphics.imaging",
            "winrt.windows.media",
            "winrt.windows.media.control",
            "winrt.windows.media.ocr",
            "winrt.windows.storage.streams",
        ]
        for pkg in expected_packages:
            self.assertIn(f"--include-package={pkg}", args)

        # PyWinRT 4.x distributes _table.pywinrt beside each projection __init__.py
        import winrt.windows.media.control as media_control

        table_path = os.path.join(os.path.dirname(media_control.__file__), "_table.pywinrt")
        if os.path.isfile(table_path):
            expected_suffix = "=winrt/windows/media/control/_table.pywinrt"
            self.assertTrue(
                any(a.startswith("--include-data-file=") and a.endswith(expected_suffix) for a in args),
                f"Missing _table.pywinrt data-file flag in {args}",
            )

    def test_smtc_listener_run_logs_exception_to_file(self) -> None:
        listener = SMTCListener()
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(settings, "DATA_DIR", tmpdir), mock.patch.object(
                listener, "_main_loop", side_effect=RuntimeError("boom-smtc")
            ):
                listener.run()
            log_path = os.path.join(tmpdir, "lyrikflow.log")
            self.assertTrue(os.path.isfile(log_path))
            with open(log_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("SMTCListener.run", content)
            self.assertIn("boom-smtc", content)


if __name__ == "__main__":
    unittest.main()

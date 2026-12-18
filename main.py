import sys
import os
import traceback

# 确保项目根目录位于 sys.path 首位
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# 捕获全局未处理异常，避免 PyQt 隐式静默退出
def handle_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    print("\n[CRITICAL ERROR] 未捕获异常发生:", file=sys.stderr)
    traceback.print_exception(exc_type, exc_value, exc_traceback, file=sys.stderr)

sys.excepthook = handle_exception

os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont, QFontDatabase

from core import font_manager
from gui import LyricsWindow
from gui.app_icon import create_app_icon


def _set_windows_app_user_model_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LyrikFlow.DesktopLyrics")
    except Exception:
        pass


def main():
    print("[LyrikFlow] 正在初始化应用...")
    _set_windows_app_user_model_id()
    app = QApplication(sys.argv)
    app.setApplicationName("LyrikFlow")
    app.setOrganizationName("LyrikFlow")
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(create_app_icon())

    # 扫描并加载本地字体
    font_manager.scan_fonts()
    app.setFont(font_manager.make_app_font(10))

    window = LyricsWindow()
    app.aboutToQuit.connect(window.cleanup)

    print("[LyrikFlow] 应用启动成功，主事件循环已就绪。")
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

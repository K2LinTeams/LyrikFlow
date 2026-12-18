import sys
import os
import traceback
from datetime import datetime

# 确保项目根目录位于 sys.path 首位
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

def _append_crash_log(context: str, tb_text: str) -> None:
    try:
        from core import settings as _settings
        data_dir = getattr(_settings, "DATA_DIR", "") or os.path.join(ROOT_DIR, "data")
    except Exception:
        data_dir = os.path.join(ROOT_DIR, "data")
    try:
        os.makedirs(data_dir, exist_ok=True)
        log_path = os.path.join(data_dir, "lyrikflow.log")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {context}\n{tb_text}\n")
    except Exception:
        pass

# 捕获全局未处理异常，避免 PyQt 隐式静默退出
def handle_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    print("\n[CRITICAL ERROR] 未捕获异常发生:", file=sys.stderr)
    traceback.print_exception(exc_type, exc_value, exc_traceback, file=sys.stderr)
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    _append_crash_log("Unhandled exception in main thread", tb_text)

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

"""
scripts/build_nuitka.py — Nuitka Build
"""
from __future__ import annotations

import argparse
import importlib.metadata
import io
import os
import shutil
import subprocess
import sys
import traceback
import zipfile

# Ensure UTF-8 output streams on Windows to prevent charmap encoding errors
if sys.platform == "win32":
    if sys.stdout and hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if sys.stderr and hasattr(sys.stderr, "buffer"):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ensure_icon(force: bool = False) -> str:
    assets_dir = os.path.join(PROJECT_ROOT, "assets")
    os.makedirs(assets_dir, exist_ok=True)
    icon_path = os.path.join(assets_dir, "icon.ico")
    if not force and os.path.exists(icon_path) and os.path.getsize(icon_path) > 0:
        return icon_path

    print("[Build] Generating application icon assets/icon.ico...")
    try:
        if PROJECT_ROOT not in sys.path:
            sys.path.insert(0, PROJECT_ROOT)
        from PyQt6.QtWidgets import QApplication
        from gui.app_icon import save_multi_size_ico

        app = QApplication.instance() or QApplication(sys.argv)
        save_multi_size_ico(icon_path)
        print(f"[Build] Icon generated successfully: {icon_path}")
    except Exception as e:
        print(f"[Build Warning] Could not generate icon: {e}, proceeding without icon.")
        return ""
    return icon_path


def collect_winrt_nuitka_args() -> list[str]:
    """Collect Nuitka package and data-file flags for PyWinRT 3.x/4.x."""
    packages = {"winrt", "winrt.runtime", "winrt.system"}
    data_files: dict[str, str] = {}

    for dist in importlib.metadata.distributions():
        for file in dist.files or []:
            rel_posix = str(file).replace("\\", "/")
            if not rel_posix.startswith("winrt/"):
                continue
            pkg_dir, _, filename = rel_posix.rpartition("/")
            if not pkg_dir:
                continue
            if filename == "_table.pywinrt":
                packages.add(pkg_dir.replace("/", "."))
                data_files[rel_posix] = os.path.abspath(str(dist.locate_file(file)))
            elif filename.lower().endswith(".dll"):
                data_files[rel_posix] = os.path.abspath(str(dist.locate_file(file)))

    try:
        import winrt

        for root_path in getattr(winrt, "__path__", []):
            if not os.path.isdir(root_path):
                continue
            for dirpath, _, filenames in os.walk(root_path):
                if "__pycache__" in dirpath:
                    continue
                if "__init__.py" in filenames:
                    rel_dir = os.path.relpath(dirpath, root_path)
                    dotted = "winrt" if rel_dir == "." else "winrt." + rel_dir.replace(os.sep, ".")
                    packages.add(dotted)
    except Exception as e:
        print(f"[Build Warning] Could not scan winrt package tree: {e}")

    args = [f"--include-package={pkg}" for pkg in sorted(packages)]
    for rel_posix in sorted(data_files):
        args.append(f"--include-data-file={data_files[rel_posix]}={rel_posix}")
    return args


def run_nuitka(clean: bool = False) -> str:
    dist_dir = os.path.join(PROJECT_ROOT, "dist")
    build_dir = os.path.join(PROJECT_ROOT, "build")

    if clean:
        print("[Build] Cleaning previous build artifacts...")
        for p in [dist_dir, build_dir]:
            if os.path.exists(p):
                shutil.rmtree(p, ignore_errors=True)

    os.makedirs(dist_dir, exist_ok=True)
    icon_path = ensure_icon()
    main_script = os.path.join(PROJECT_ROOT, "main.py")

    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--onefile",
        "--windows-console-mode=disable",
        "--enable-plugin=pyqt6",
        f"--output-dir={dist_dir}",
        "--output-filename=LyrikFlow.exe",
        "--assume-yes-for-downloads",
        "--windows-company-name=LyrikFlow",
        "--windows-product-name=LyrikFlow",
        "--windows-file-version=1.0.0.0",
        "--windows-product-version=1.0.0",
        "--windows-file-description=LyrikFlow - Desktop Floating Lyrics",
        "--include-package=core",
        "--include-package=gui",
        "--include-package=yaml",
        "--nofollow-import-to=PyQt6.QtPdf",
        "--nofollow-import-to=PyQt6.QtNetwork",
        "--nofollow-import-to=PyQt6.QtSvg",
        "--nofollow-import-to=PyQt6.QtQml",
        "--nofollow-import-to=PyQt6.QtQuick",
        "--nofollow-import-to=PyQt6.QtSql",
        "--nofollow-import-to=PyQt6.QtPrintSupport",
        "--noinclude-qt-translations",
    ]

    # Include config example file
    cfg_example = os.path.join(PROJECT_ROOT, "config.example.yaml")
    if os.path.exists(cfg_example):
        cmd.append(f"--include-data-file={cfg_example}=data/config.example.yaml")

    if icon_path and os.path.exists(icon_path):
        cmd.append(f"--windows-icon-from-ico={icon_path}")

    cmd.extend(collect_winrt_nuitka_args())

    cmd.append(main_script)

    print("\n" + "=" * 60)
    print("[Build] Running Nuitka:")
    print(" ".join(cmd))
    print("=" * 60 + "\n")

    subprocess.check_call(cmd, cwd=PROJECT_ROOT)

    exe_path = os.path.join(dist_dir, "LyrikFlow.exe")
    if not os.path.exists(exe_path):
        raise RuntimeError(f"Expected binary not found: {exe_path}")

    return exe_path


def create_zip(exe_path: str, zip_path: str) -> None:
    print(f"[Build] Creating ZIP package: {zip_path} ...")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(exe_path, "LyrikFlow.exe")
        cfg_example = os.path.join(PROJECT_ROOT, "config.example.yaml")
        if os.path.exists(cfg_example):
            zf.write(cfg_example, "data/config.example.yaml")
        readme = os.path.join(PROJECT_ROOT, "README.md")
        if os.path.exists(readme):
            zf.write(readme, "README.md")

    size_mb = os.path.getsize(zip_path) / (1024 * 1024)
    print(f"[Build] ZIP created successfully! Size: {size_mb:.2f} MB")


def main():
    parser = argparse.ArgumentParser(description="LyrikFlow Nuitka Onefile Build Tool")
    parser.add_argument("--clean", action="store_true", help="Clean previous build artifacts before compilation")
    parser.add_argument("--zip", action="store_true", default=True, help="Create ZIP package after compilation (default: True)")
    parser.add_argument("--no-zip", dest="zip", action="store_false", help="Do not create ZIP package")
    args = parser.parse_args()

    try:
        exe_path = run_nuitka(clean=args.clean)
        exe_size_mb = os.path.getsize(exe_path) / (1024 * 1024)

        zip_dest = ""
        if args.zip:
            zip_dest = os.path.join(PROJECT_ROOT, "dist", "LyrikFlow-Windows-x64.zip")
            create_zip(exe_path, zip_dest)

        print("\n" + "=" * 60)
        print("LyrikFlow Nuitka Single-File Build Succeeded!")
        print(f"Portable Executable: {exe_path} ({exe_size_mb:.2f} MB)")
        if args.zip and zip_dest:
            print(f"ZIP Package: {zip_dest}")
        print("=" * 60 + "\n")

    except subprocess.CalledProcessError as e:
        print(f"\n[Build Error] Command returned non-zero exit code: {e.returncode}", file=sys.stderr)
        sys.exit(e.returncode)
    except Exception as e:
        print(f"\n[Build Error] Exception during build: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()

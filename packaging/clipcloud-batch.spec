# Build the standalone app:  pyinstaller packaging/clipcloud-batch.spec
# Windows: dist/ClipCloud-Batch.exe   macOS: dist/ClipCloud Batch.app   Linux: dist/clipcloud-batch
import re
import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent
SRC = ROOT / "src"
VERSION = re.search(r'__version__ = "([^"]+)"', (SRC / "clipcloud_batch/__init__.py").read_text()).group(1)
ICON = str(ROOT / "packaging" / "icon.png")        # PyInstaller makes .ico and .icns from it with Pillow
MAC, WIN = sys.platform == "darwin", sys.platform == "win32"

a = Analysis(
    [str(ROOT / "packaging" / "app.py")],
    pathex=[str(SRC)],
    datas=[(str(SRC / "clipcloud_batch" / "web"), "clipcloud_batch/web")],
    excludes=["tkinter", "numpy", "pandas", "lxml", "matplotlib", "IPython", "pytest", "setuptools", "pip",
              "PyQt5", "PyQt6", "PySide2", "PySide6", "gi"] + ([] if MAC or WIN else ["webview"]),
)
pyz = PYZ(a.pure)

if MAC:
    exe = EXE(pyz, a.scripts, exclude_binaries=True, name="ClipCloud Batch", console=False, icon=ICON)
    coll = COLLECT(exe, a.binaries, a.datas, name="ClipCloud Batch")
    app = BUNDLE(coll, name="ClipCloud Batch.app", icon=ICON, bundle_identifier="top.cliplabs.clipcloud-batch",
                 version=VERSION,
                 info_plist={"NSHighResolutionCapable": True, "LSMinimumSystemVersion": "11.0",
                             "CFBundleShortVersionString": VERSION, "CFBundleVersion": VERSION,
                             "LSApplicationCategoryType": "public.app-category.graphics-design",
                             "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True}})
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="ClipCloud-Batch" if WIN else "clipcloud-batch",
              console=not WIN, icon=ICON if WIN else None, upx=False)

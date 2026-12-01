# PyInstaller build for narezalka. Build with:  powershell -ExecutionPolicy Bypass -File build_exe.ps1
# onedir is used on purpose: faster-whisper, sherpa-onnx, ctranslate2 and av ship native libraries, and onefile
# would unpack hundreds of megabytes to a temp folder on every start (and is more often blocked by antivirus).
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH)
datas = [(str(ROOT / "web"), "web"), (str(ROOT / "studio" / "fonts"), "studio/fonts")]
binaries = []
hiddenimports = [
    "uvicorn.logging", "uvicorn.loops.auto", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on",
    "sqlalchemy.dialects.sqlite", "psycopg", "psycopg_binary",
]

for package in ("studio", "webview", "clr_loader", "faster_whisper", "ctranslate2", "sherpa_onnx", "av",
                "soundfile", "yt_dlp", "PIL", "numpy"):
    try:
        d, b, h = collect_all(package)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception as e:  # noqa: BLE001 - a package that is not installed simply isn't collected
        print(f"  not collecting {package}: {e}")
hiddenimports += collect_submodules("studio")
hiddenimports += ["clr"]

a = Analysis(
    ["desktop.py"],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "torch", "tensorflow", "IPython", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="narezalka",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="narezalka",
)

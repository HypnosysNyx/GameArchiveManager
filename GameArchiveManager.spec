# -*- mode: python ; coding: utf-8 -*-
"""Build the PySide6 desktop and console entry points as one onedir package."""

from pathlib import Path
from runpy import run_path

from PyInstaller.utils.hooks.qt import pyside6_library_info
from PyInstaller.utils.hooks.tcl_tk import tcltk_info


source = Path(SPECPATH)
version = run_path(str(source / "version.py"))
if version["BUILD_TYPE"] not in ("Release", "Release Candidate"):
    raise RuntimeError("Official build requires a release or release candidate")
if not pyside6_library_info.version or not tcltk_info.available:
    raise RuntimeError("Building the desktop app requires both PySide6 and Tcl/Tk")
if not (source / "pan_machine.py").is_file():
    raise RuntimeError("Machine CLI source is missing")

app_name = version["APP_NAME"]
release_directory = globals().get("release_directory", f"{app_name}-{version['APP_VERSION']}")
gui_entry = source / "gui_launcher.py"
if not gui_entry.is_file():
    gui_entry = source / "gui" / "qt_app.py"

# PyInstaller's Qt hooks collect runtime libraries and platform plugins for the
# imported PySide6 modules. External archive programs stay outside the bundle.
gui = Analysis([str(gui_entry)], pathex=[str(source)], binaries=[], datas=[], hiddenimports=[])
cli = Analysis([str(source / "main.py")], pathex=[str(source)], binaries=[], datas=[], hiddenimports=[])
gui_exe = EXE(PYZ(gui.pure), gui.scripts, [], exclude_binaries=True,
              name=app_name, console=False, debug=False, strip=False, upx=False)
cli_exe = EXE(PYZ(cli.pure), cli.scripts, [], exclude_binaries=True,
              name=f"{app_name}-CLI", console=True, debug=False, strip=False, upx=False)
COLLECT(gui_exe, cli_exe, gui.binaries, cli.binaries, gui.datas, cli.datas,
        name=release_directory, strip=False, upx=False)

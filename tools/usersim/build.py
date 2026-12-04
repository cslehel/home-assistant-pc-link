"""Build the portable ``pclink-usersim.exe`` (one file, Windows) with PyInstaller.

    venv\\Scripts\\python.exe tools\\usersim\\build.py

Result: ``dist\\usersim\\pclink-usersim.exe``.  The simulator uses the standard library only,
so any Python 3.9+ with PyInstaller builds it.  No UPX and a version resource, which keeps
antivirus false positives down (see docs/ANTIVIRUS.md); the stand-in programs it starts are
copies of this file under other names, so a Defender exclusion for its folder
(``%LOCALAPPDATA%\\pclink-usersim``) may be needed on a test PC.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
NAME = "pclink-usersim"


def version() -> str:
    with open(os.path.join(HERE, "usersim.py"), encoding="utf-8") as fh:
        return re.search(r'^VERSION = "([^"]+)"', fh.read(), re.M).group(1)


def version_file(path: str, ver: str) -> None:
    nums = tuple(([int(n) for n in re.findall(r"\d+", ver)] + [0, 0, 0, 0])[:4])
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'home-assistant-pc-link (github.com/cslehel/home-assistant-pc-link)'),
      StringStruct('FileDescription', 'PC Link user simulator - a test tool'),
      StringStruct('FileVersion', '{ver}'),
      StringStruct('InternalName', '{NAME}'),
      StringStruct('LegalCopyright', 'MIT License'),
      StringStruct('OriginalFilename', '{NAME}.exe'),
      StringStruct('ProductName', 'Home Assistant PC Link'),
      StringStruct('ProductVersion', '{ver}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""")


def main() -> int:
    if sys.platform != "win32":
        print("build on Windows", file=sys.stderr)
        return 2
    ver = version()
    dist = os.path.join(ROOT, "dist", "usersim")
    work = os.path.join(ROOT, "build", "usersim")
    os.makedirs(work, exist_ok=True)
    vfile = os.path.join(work, "version.txt")
    version_file(vfile, ver)
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
           "--name", NAME, "--distpath", dist, "--workpath", work, "--specpath", work, "--version-file", vfile,
           "--noupx", "--exclude-module", "tkinter", "--exclude-module", "unittest", "--exclude-module", "pydoc",
           "--hidden-import", "winsound", os.path.join(HERE, "usersim.py")]
    icon = os.path.join(ROOT, "packaging", "pclink.ico")
    if os.path.isfile(icon):
        cmd[-1:-1] = ["--icon", icon]
    print(" ".join(cmd))
    subprocess.check_call(cmd, cwd=ROOT)
    exe = os.path.join(dist, f"{NAME}.exe")
    out = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=120)
    if out.stdout.strip() != ver:
        print(f"the built program says {out.stdout!r} {out.stderr!r}, expected {ver}", file=sys.stderr)
        return 1
    print(f"\nbuilt {exe} ({os.path.getsize(exe) / 1e6:.1f} MB), version {ver}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

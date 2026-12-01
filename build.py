#!/usr/bin/env python3
"""
Build distributable copies of Miyoo Card Tool into dist/.

  python build.py            # standalone binary for THIS OS (needs: pip install pyinstaller)
                             #   Windows -> dist/MiyooCardTool.exe
                             #   Linux   -> dist/MiyooCardTool-linux-x86_64 (or -aarch64)
  python build.py --pyz      # also build dist/miyoo-card-tool-linux.tar.gz: a single executable
                             # zipapp for any Linux/macOS that has python3 (can be built on any OS)

PyInstaller can't cross-compile: the standalone Linux binary must be built on Linux
(or by the GitHub Actions workflow in .github/workflows/build.yml).
"""
from __future__ import annotations

import argparse
import io
import platform
import shutil
import subprocess
import sys
import tarfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "miyoo_card_tool.py"
DIST = ROOT / "dist"
BUILD = ROOT / "build"


def tool_version() -> str:
    for line in SRC.read_text(encoding="utf-8").splitlines():
        if line.startswith("TOOL_VERSION"):
            return line.split("=", 1)[1].strip().strip('"')
    return "0"


def build_pyinstaller() -> Path:
    try:
        import PyInstaller.__main__ as pyi
    except ImportError:
        sys.exit("PyInstaller is not installed: python -m pip install pyinstaller")
    system = platform.system()
    if system == "Windows":
        name = "MiyooCardTool"
    else:
        arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(platform.machine().lower(), platform.machine())
        name = f"MiyooCardTool-{system.lower()}-{arch}"
    args = [
        str(SRC), "--onefile", "--name", name, "--clean", "--noconfirm",
        "--distpath", str(DIST), "--workpath", str(BUILD), "--specpath", str(BUILD),
        # Keep the binary small: the tool only needs the standard library + Tk.
        "--exclude-module", "unittest", "--exclude-module", "pydoc",
        "--exclude-module", "test", "--exclude-module", "lib2to3",
    ]
    if system == "Windows":
        args += ["--windowed", "--version-file", str(_windows_version_file())]
    pyi.run(args)
    out = DIST / (name + (".exe" if system == "Windows" else ""))
    print(f"\nBuilt {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return out


def _windows_version_file() -> Path:
    v = tool_version()
    nums = (v.split(".") + ["0"] * 4)[:4]
    tup = ", ".join(str(int(n)) if n.isdigit() else "0" for n in nums)
    BUILD.mkdir(exist_ok=True)
    f = BUILD / "version_info.txt"
    f.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers=({tup}), prodvers=({tup})),
  kids=[StringFileInfo([StringTable('040904B0', [
    StringStruct('FileDescription', 'Miyoo Card Tool'),
    StringStruct('ProductName', 'Miyoo Card Tool'),
    StringStruct('FileVersion', '{v}'),
    StringStruct('ProductVersion', '{v}'),
    StringStruct('OriginalFilename', 'MiyooCardTool.exe')])]),
  VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
""", encoding="utf-8")
    return f


def build_pyz() -> Path:
    """Single-file executable zipapp, wrapped in a tar.gz so the +x bit survives
    being built on Windows."""
    stage = BUILD / "pyz"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    shutil.copy2(SRC, stage / "miyoo_card_tool.py")
    (stage / "__main__.py").write_text(
        "import sys\nimport miyoo_card_tool\nsys.exit(miyoo_card_tool.main())\n", encoding="utf-8")
    DIST.mkdir(exist_ok=True)
    pyz = BUILD / "miyoo-card-tool"
    zipapp.create_archive(stage, pyz, interpreter="/usr/bin/env python3", compressed=True)

    readme = (
        "Miyoo Card Tool for Linux\n\n"
        "Run:  ./miyoo-card-tool          (opens the window)\n"
        "      ./miyoo-card-tool --help   (command line)\n\n"
        "Needs Python 3.8+ (preinstalled on most distros). The window also needs Tk:\n"
        "  Debian/Ubuntu: sudo apt install python3-tk\n"
        "  Fedora:        sudo dnf install python3-tkinter\n"
        "  Arch:          sudo pacman -S tk\n"
    ).encode()
    out = DIST / "miyoo-card-tool-linux.tar.gz"
    with tarfile.open(out, "w:gz") as tar:
        ti = tar.gettarinfo(str(pyz), arcname="miyoo-card-tool/miyoo-card-tool")
        ti.mode = 0o755
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        with open(pyz, "rb") as f:
            tar.addfile(ti, f)
        ti = tarfile.TarInfo("miyoo-card-tool/README.txt")
        ti.size, ti.mode = len(readme), 0o644
        tar.addfile(ti, io.BytesIO(readme))
    print(f"Built {out}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pyz", action="store_true", help="also build the Linux zipapp tarball")
    ap.add_argument("--pyz-only", action="store_true", help="only build the Linux zipapp tarball")
    a = ap.parse_args()
    if not a.pyz_only:
        build_pyinstaller()
    if a.pyz or a.pyz_only:
        build_pyz()


if __name__ == "__main__":
    main()

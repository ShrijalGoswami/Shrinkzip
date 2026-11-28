"""
Makes the download zip for GitHub Releases: release/ShrinkZip-<version>.zip with

    ShrinkZip/ShrinkZip.exe            (build it first: build_exe.bat)
    ShrinkZip/UnRAR.exe                (RARLAB freeware, unmodified; for PCs without WinRAR)
    ShrinkZip/READ ME FIRST.txt
    ShrinkZip/LICENSE
    ShrinkZip/THIRD-PARTY-NOTICES.txt

    python tools/make_release.py [path\\to\\UnRAR.exe]
"""
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import shrinkzip  # noqa: E402

FILES = ["ShrinkZip.exe", os.path.join("packaging", "READ ME FIRST.txt"), "LICENSE",
         "THIRD-PARTY-NOTICES.txt"]


def find_unrar():
    if len(sys.argv) > 1:
        return sys.argv[1]
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramW6432", ""),
                 os.environ.get("ProgramFiles(x86)", "")):
        p = os.path.join(base, "WinRAR", "UnRAR.exe")
        if base and os.path.isfile(p):
            return p
    sys.exit("UnRAR.exe not found: install WinRAR, or pass the path to UnRAR.exe "
             "(free from https://www.rarlab.com).")


def main():
    for f in FILES:
        if not os.path.isfile(os.path.join(ROOT, f)):
            sys.exit(f"missing {f} - run build_exe.bat first")
    unrar = find_unrar()
    out_dir = os.path.join(ROOT, "release")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"ShrinkZip-{shrinkzip.VERSION}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in FILES:
            zf.write(os.path.join(ROOT, f), "ShrinkZip/" + os.path.basename(f))
        zf.write(unrar, "ShrinkZip/UnRAR.exe")
    print(f"wrote {out} ({os.path.getsize(out) / 2**20:.1f} MB)")


if __name__ == "__main__":
    main()

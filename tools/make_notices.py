"""
Writes THIRD-PARTY-NOTICES.txt: ShrinkZip's own licence plus the licences of
everything bundled into ShrinkZip.exe (and UnRAR.exe, shipped next to it).

Run it with the same Python that builds the exe (build_exe.bat does this), so
the versions and texts always match what is really inside.

    python tools/make_notices.py [OUTPUT]
"""
import importlib.metadata as md
import os
import platform
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "THIRD-PARTY-NOTICES.txt")
PY = sys.base_prefix                       # the real Python install (also inside a venv)

PACKAGES = [  # (pip name, what it does in ShrinkZip, source / homepage)
    ("rapidgzip", "decompresses huge deflate files in pieces with resume points",
     "https://github.com/mxmlnkn/rapidgzip"),
    ("inflate64", "Deflate64 support (zip files made by Windows for big files)",
     "https://pypi.org/project/inflate64/"),
    ("sv-ttk", "the Windows 11 style theme of the window",
     "https://github.com/rdbende/Sun-Valley-ttk-theme"),
    ("pyinstaller", "packs everything into ShrinkZip.exe (its small start-up program "
     "is inside the exe)", "https://pyinstaller.org"),
]

UNRAR = """\
UnRAR.exe is freeware by Alexander L. Roshal; the licensor is win.rar GmbH,
Marienstr. 12, 10117 Berlin, Germany (https://www.rarlab.com). It is shipped
UNMODIFIED next to ShrinkZip.exe so that .rar files can be opened on computers
without WinRAR. ShrinkZip only uses it to EXTRACT; it never creates RAR archives.

The relevant terms of the RAR/WinRAR licence agreement are:

  3a. Nobody may distribute separate parts of the package, with the exception
      of the UnRAR components, without written permission.

   5. The software is distributed "as is". No warranty of any kind is expressed
      or implied. You use at your own risk. Neither the author, the licensor
      nor the agents of the licensor will be liable for data loss, damages,
      loss of profits or any other kind of loss while using or misusing
      this software.

  10. [...] Neither RAR binary code, WinRAR binary code, UnRAR source
      or UnRAR binary code may be used or reverse engineered to re-create
      the RAR compression algorithm, which is proprietary, without written
      permission.

RAR and WinRAR are trademarks of their respective owners. ShrinkZip is not
affiliated with or endorsed by RARLAB or win.rar GmbH.
"""

LGPL_NOTE = """\
inflate64 is used unmodified, under the GNU LGPL 2.1 (or later). As the LGPL
requires, you may use ShrinkZip with a modified version of inflate64: the
complete source code of ShrinkZip is public (see README.md), so install your
version of inflate64 into the build environment and run build_exe.bat.
The source code of inflate64 itself: https://pypi.org/project/inflate64/
"""


def read(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read().strip()


def licence_files(dist):
    out = []
    for f in dist.files or []:
        name = os.path.basename(str(f)).upper()
        if name.startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE")):
            out.append((str(f), read(dist.locate_file(f))))
    return out


def section(title):
    return f"\n\n{'=' * 78}\n{title}\n{'=' * 78}\n\n"


def main():
    parts = []
    parts.append("ShrinkZip - licence and third-party notices\n"
                 + "=" * 43 + "\n\n"
                 "ShrinkZip is free and open-source software under the MIT licence (below).\n"
                 "ShrinkZip.exe also contains other people's software, all of it free to\n"
                 "redistribute; their licences follow. Thank you to all of them.\n\n"
                 "Summary\n-------\n")
    rows = [("ShrinkZip", "", "MIT", "this project")]
    rows.append(("Python", platform.python_version(), "PSF License (+ bundled libraries)",
                 "https://www.python.org"))
    rows.append(("Tcl/Tk", "8.6", "Tcl/Tk License (BSD-style)", "https://www.tcl.tk"))
    dists = []
    for name, what, url in PACKAGES:
        try:
            d = md.distribution(name)
        except md.PackageNotFoundError:
            continue
        lic = d.metadata.get("License-Expression") or d.metadata.get("License") or ""
        if name == "pyinstaller":
            lic = "GPL-2.0-or-later WITH Bootloader exception"
        elif name == "rapidgzip":
            lic = "MIT OR Apache-2.0"
        rows.append((d.metadata["Name"], d.version, lic.splitlines()[0][:46], url))
        dists.append((d, what, url, lic))
    rows.append(("UnRAR.exe", "", "RARLAB freeware (see below)", "https://www.rarlab.com"))
    for n, v, lic, url in rows:
        parts.append(f"  {n:<11} {v:<8} {lic:<46} {url}\n")

    parts.append(section("ShrinkZip - MIT License"))
    parts.append(read(os.path.join(HERE, "LICENSE")))

    for d, what, url, lic in dists:
        parts.append(section(f"{d.metadata['Name']} {d.version}  ({lic.splitlines()[0]})"))
        parts.append(f"Used for: {what}.\nSource: {url}\n")
        if d.metadata["Name"].lower() == "inflate64":
            parts.append("\n" + LGPL_NOTE)
        if d.metadata["Name"].lower() == "pyinstaller":
            parts.append("\nThe PyInstaller licence explicitly allows distributing programs "
                         "built with it\nunder any licence (the 'Bootloader exception' in the "
                         "text below).\n")
        for fname, text in licence_files(d):
            parts.append(f"\n--- {os.path.basename(fname)} ---\n\n{text}\n")

    parts.append(section(f"Python {platform.python_version()}  (PSF License and the licences "
                         f"of the libraries it includes)"))
    parts.append(read(os.path.join(PY, "LICENSE.txt")))
    tk_terms = os.path.join(PY, "tcl", "tk8.6", "license.terms")
    if os.path.exists(tk_terms):
        parts.append(section("Tcl/Tk 8.6  (Tcl/Tk License)"))
        parts.append(read(tk_terms))

    parts.append(section("UnRAR.exe  (RARLAB freeware)"))
    parts.append(UNRAR)

    with open(OUT, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write("".join(parts).rstrip() + "\n")
    print(f"wrote {OUT} ({len(dists)} bundled packages + Python, Tcl/Tk, UnRAR)")


if __name__ == "__main__":
    main()

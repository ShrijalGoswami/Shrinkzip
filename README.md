# ShrinkZip

Extract **.zip and .rar** files (including RARs split into parts, like
`game.part01.rar`, `game.part02.rar`, ...) and make zips, **without needing double
the disk space**. ShrinkZip **picks up where it left off** if anything stops it
(closing the window, a crash, a power cut).

A normal unzip of a 100 GB game needs room for the archive **and** the extracted
files. Turn on **Save space** and ShrinkZip hands the archive's space back *while*
it extracts, so the game fits on a drive that couldn't hold both. (Leave it off and
it extracts normally, keeping the archive.)

![ShrinkZip extracting a 1.5 GB zip: 67% done, and only 512 MB of the zip is left](docs/running-light.png)

## Screenshots

<table>
  <tr>
    <td align="center"><b>Ready</b>: turn on <i>Save space</i> to use up the archive while extracting</td>
    <td align="center"><b>Dark mode</b> follows your Windows setting</td>
  </tr>
  <tr>
    <td><img src="docs/screenshot-light.png" alt="ShrinkZip window, ready, with the Save space switch" width="420"></td>
    <td><img src="docs/running-dark.png" alt="ShrinkZip extracting, dark mode" width="420"></td>
  </tr>
</table>

## Download

Get **`ShrinkZip-1.1.zip`** from the
[Releases page](https://github.com/ShrijalGoswami/Shrinkzip/releases), extract it
anywhere, and run `ShrinkZip.exe`. You don't need to install Python or anything
else (Windows 10/11, 64-bit).

Windows may show "Windows protected your PC" the first time, because the exe is
not code-signed yet. Click **More info → Run anyway**.

## Using it

- In the window, click **Choose archive...** (Extract) or **Choose folder...**
  (Compress). ShrinkZip shows what it will do and how much space it needs, right
  in the window, then starts when you click **Start**. Until then you can still
  change any option (Save space, where to extract, ...) or choose another
  archive, and the details update.
- **Extracting keeps the archive**, like any unzip program. **Low on disk space, or
  don't need the archive afterwards?** Turn on **Save space** (next to *Choose
  archive...*): the archive then shrinks while your files come out and is deleted
  at the end, so you don't need room for both. Your choice is remembered.
- **Compressing** removes each original once it's safely in the zip, unless you
  tick **Keep the originals** (next to *Choose folder...*). Then nothing is
  removed, but it needs the full disk space. Your choice is remembered.
- When it's finished, a **"Unzipping complete" / "Zipping complete"** message
  appears and ShrinkZip closes. If something goes wrong, it stays open and says
  what happened.

  ![Unzipping complete](docs/complete.png)
- **Right-click menu:** in *Settings*, turn on **Show ShrinkZip in the right-click
  menu**. This needs no admin rights. ShrinkZip is copied to your user folder and
  added to the Start menu and to *Apps & features*. You then get:

  | right-click on | entry | what it does |
  |---|---|---|
  | a `.zip` or `.rar` file | **ShrinkZip: Extract here** | normal extract; the archive is kept |
  | a `.zip` or `.rar` file | **ShrinkZip: Extract to...** | the same, into a folder you choose |
  | a `.zip` or `.rar` file | **ShrinkZip: Extract here and delete the zip/archive (saves space)** | the archive shrinks as files come out and is gone at the end |
  | a folder | **ShrinkZip: Compress to .zip (saves space)** | makes `Folder.zip`, deleting each original once it's safely inside |
  | a folder | **ShrinkZip: Compress to .zip, keep the originals** | normal compress (needs the full space) |

  Each entry opens the ShrinkZip window with that archive or folder ready and its
  options filled in. Check them, then click **Start**.

  For a RAR split into parts, right-click **any** part (all parts must be in the
  same folder). On Windows 11 these entries are under **Show more options**.
- **Where files go:** *Settings → Extract to* lets you choose **Same folder as the
  archive** or **This folder**. If the archive holds one top folder, you get that
  folder; otherwise a folder named after the archive, so files are never scattered.
  A folder on the **same drive** as the archive saves the most space.
- **Stopping and resuming:** press **Pause** or close the window. Nothing is lost.
  The job continues the next time you open ShrinkZip, and **by itself the next time
  Windows starts** (switch that off in *Settings*). After a crash or power cut the
  same happens.
- **Changed your mind halfway?** While nothing is running, unfinished jobs are
  listed in the *Progress* card. Select one and click **Stop and restore the
  archive...**: the files still inside become a normal archive again, and the files
  already extracted stay where they are.
- Selecting several archives at once is fine: they queue up in one window.

> **With Save space on, extracting uses up the archive.** When it's done, the
> .zip/.rar is gone and only the extracted files remain; that's how it saves space.
> Leave Save space off (the default) to keep the archive. **Compressing removes the
> originals by default**; tick **Keep the originals**, or use the *keep the
> originals* entry in the right-click menu, to keep them.

## How it works

A zip stores its files one after another, with its table of contents at the
**end**. A file can be shortened from the end instantly, but not from the front.

```
start:     [ f1 | f2 | f3 | f4 | index ]     index saved to a side file first
step 1:    [ f1 | f2 | f3 ]                  + f4 extracted, checked, on disk
step 2:    [ f1 | f2 ]                       + f3, f4
...
done:                                        f1 f2 f3 f4, zip gone
```

The zip is only cut **after** a file is fully written, its CRC checked and flushed
to disk, so the zip's current length is always an exact progress marker.

**RAR works the same way.** For a RAR split into parts, the last part is deleted
as soon as nothing in it is needed any more, and the part before it is cut short.
The RAR compression method is proprietary, so the actual decompression is done by
RARLAB's free `UnRAR.exe`. It is included in the download, and an installed WinRAR
works too. ShrinkZip reads the archive layout itself, checks every file's CRC
itself, and alone decides what is safe to cut. If an archive turns out to be
damaged, ShrinkZip stops *before* cutting away the damaged part.

**Compressing** works in reverse: each original file is deleted only after it is
safely in the zip and recorded in a journal.

### Huge single files (games)

Many games keep almost everything in **one giant file** (often 40 GB or more). A
file can only be cut off the end of an archive once it is completely out, so
ShrinkZip writes huge files **in pieces** instead. It gives the archive's space back
**while** the file is being written, using NTFS "hole punching", which frees space
from the middle of a file.

- It works for zips (stored or deflate, which is almost all of them) and for stored
  RARs. It is crash-safe: before anything is freed, ShrinkZip saves resume points,
  and it only frees data that lies before the last saved point.
- For a **compressed RAR split into parts**, only UnRAR can unpack the file, and only
  in one go. If that's the only way to fit, ShrinkZip **asks first**, then frees each
  part as soon as UnRAR has finished with it. That one file can't be paused, and an
  interruption (power cut) means it can't be finished. Everything else stays safe
  and is reported clearly.
- Measured with a 5 GB file in a zip: **0.68 GB** of extra space (a normal unzip
  needs 5 GB). With a 3 GB file in a stored RAR: 0.20 GB. With a compressed split
  RAR on a drive with only 1.2 GB really free: 0.53 GB.

## How much space is still needed

- **Extracting:** a little working space (about 1 GB at most), plus how much bigger
  the files are than their compressed form. For games, photos and videos (already
  compressed) that difference is small. ShrinkZip shows the worst case before it
  starts. If it won't fit, it explains **why**, for example the archive being on
  another drive, or the files simply not fitting on the drive at all.
- **Compressing:** about the size of the largest single file.
- The archive and its destination must be on the **same drive** to save space.

## Limits

- ZIP and RAR only so far (RAR 1.5 to RAR5: normal, solid and split). No 7z or tar yet.
- Huge single files come out in pieces only on **NTFS** drives (normal Windows
  drives), not on exFAT/FAT32 USB sticks. A huge compressed file in a *single*
  `.rar`, or in a zip compressed with bzip2/lzma (rare), still needs its full size.
- Password-protected archives are refused before anything is touched. So are RARs
  that use BLAKE2 checksums instead of CRC32 (a rarely used WinRAR option).
- **Solid RARs** compress files together. If one doesn't fit in one go, ShrinkZip
  extracts it in pieces and tells you how much longer that takes.
- If a part of a split RAR is missing or only half downloaded, ShrinkZip refuses and
  says which part.
- Files come out last-to-first. That's normal.

## For developers

Run from source (Python 3.11 on Windows):

```
pip install rapidgzip inflate64 sv-ttk
python shrinkzip_gui.py                     # the window
python shrinkzip.py unzip BIG.zip           # or .rar; also: zip OUT.zip FOLDER, restore BIG.zip
```

| file | what it is |
|---|---|
| `shrinkzip.py` | the engine and command line: zip extraction/creation, huge-file streaming |
| `shrinkrar.py` | RAR support: reads RAR 1.5-5 layouts, split parts, solid groups; drives UnRAR.exe |
| `shrinkzip_gui.py` | the window, installer and right-click menu |
| `build_exe.bat` | builds `ShrinkZip.exe` (PyInstaller, in a private venv under `.build`) |
| `tools/make_release.py` | makes `release/ShrinkZip-<version>.zip` for GitHub Releases |
| `tools/make_notices.py` | regenerates `THIRD-PARTY-NOTICES.txt` (run by `build_exe.bat`) |
| `test_shrinkzip.py`, `test_shrinkrar.py` | tests (`python -m unittest test_shrinkzip test_shrinkrar`) |

The tests kill the program at **every** checkpoint (like a power cut), resume it,
and check that every file comes out byte-identical. The RAR tests need WinRAR
installed (to create test archives), and the huge-file tests need `rapidgzip`.
Set `SHRINKZIP_BIG_TEST=1` to add a real >4 GB test.

**Making a release:** run `build_exe.bat`, then `python tools\make_release.py`, and
upload `release\ShrinkZip-<version>.zip` to a new GitHub Release.

## Licence

ShrinkZip is free and open-source software under the [MIT licence](LICENSE),
© 2026 Shrijal Goswami. It comes with **no warranty**: you use it at your own risk.

`ShrinkZip.exe` also contains other free software (Python, Tcl/Tk, rapidgzip,
inflate64, sv-ttk, PyInstaller's start-up code), and the download includes
RARLAB's free `UnRAR.exe`. Their licences are in
[THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt), which is also reachable from
the app's **Licences** link.

RAR and WinRAR are trademarks of their respective owners. ShrinkZip is not
affiliated with or endorsed by RARLAB, win.rar GmbH or any game publisher.

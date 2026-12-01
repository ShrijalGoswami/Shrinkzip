#!/usr/bin/env python3
"""
shrinkzip - unzip and zip without needing double the disk space. Resumable.

UNZIP  Files are extracted starting from the END of the archive. As soon as a
       file is completely written and its CRC checks out, the archive is cut
       shorter (truncated) right where that file began, which hands the space
       straight back to the disk. When the last file is out, the (now empty)
       archive is deleted.

ZIP    Files are added one at a time. As soon as a file is safely inside the
       archive, the original is deleted.

Both can be stopped at any moment (Ctrl+C, a crash, a power cut). Running the
same command again continues where it stopped.

    python shrinkzip.py unzip BIG.zip [DEST_FOLDER]
    python shrinkzip.py zip OUT.zip FOLDER_OR_FILE [MORE ...]
    python shrinkzip.py BIG.zip        (same as: unzip BIG.zip)
    python shrinkzip.py FOLDER         (same as: zip FOLDER.zip FOLDER)
"""

import argparse
import bz2
import json
import lzma
import os
import shutil
import stat
import struct
import sys
import time
import zipfile
import zlib

try:                    # optional: Deflate64 (Windows uses it for some big zips)
    import inflate64    # pip install inflate64
except ImportError:
    inflate64 = None

VERSION = "1.1"

READ_CHUNK = 1 << 20            # bytes read from disk per step
OUT_CHUNK = 8 << 20             # max bytes a decompressor may produce per step
BATCH_BYTES = 64 << 20          # zip: sync + delete originals at least this often
BATCH_FILES = int(os.environ.get("SHRINKZIP_TEST_BATCH_FILES", "0") or 0) or 500
BATCH_SECONDS = 2.0

PART_NAME = ".shrinkzip-part"            # temp name of the file being extracted
UNZIP_STATE_SUFFIX = ".shrinkzip-unzip"  # BIG.zip.shrinkzip-unzip  (saved index)
ZIP_JOURNAL_SUFFIX = ".shrinkzip-zip"    # OUT.zip.shrinkzip-zip    (journal)
LOCK_SUFFIX = ".shrinkzip-lock"          # stops two copies working on one job

SIG_LOCAL, SIG_CENTRAL = 0x04034B50, 0x02014B50
SIG_EOCD, SIG_EOCD64, SIG_EOCD64_LOC = 0x06054B50, 0x06064B50, 0x07064B50
LFH = struct.Struct("<IHHHHHIIIHH")          # local file header (30 bytes)
CDH = struct.Struct("<IHHHHHHIIIHHHHHII")    # central directory header (46)
EOCD = struct.Struct("<IHHHHIIH")            # end of central directory (22)
EOCD64 = struct.Struct("<IQHHIIQQQQ")        # zip64 end of central dir (56)
EOCD64_LOC = struct.Struct("<IIQI")          # zip64 locator (20)
U16, U32 = 0xFFFF, 0xFFFFFFFF

METHOD_NAMES = {0: "stored", 8: "deflate", 9: "deflate64", 12: "bzip2", 14: "lzma"}
CREATE_SYSTEM = 0 if os.name == "nt" else 3

# --- test hooks (never set these in normal use) -----------------------------
FORCE_ZIP64 = os.environ.get("SHRINKZIP_FORCE_ZIP64") == "1"
_DIE_AFTER = int(os.environ.get("SHRINKZIP_TEST_DIE_AFTER", "0") or 0)
_steps = 0


def checkpoint():
    """Simulate a hard crash at the N-th checkpoint (used by the tests)."""
    global _steps
    if _DIE_AFTER:
        _steps += 1
        if _steps == _DIE_AFTER:
            os._exit(99)


class Abort(Exception):
    """A problem we can explain. Nothing already finished has been damaged."""


# --- small helpers ------------------------------------------------------------

def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fsync(f):
    f.flush()
    os.fsync(f.fileno())


def fsync_dir(path):
    """Make a create/rename inside `path` durable. NTFS journals this itself."""
    if os.name == "nt":
        return
    fd = os.open(path or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fsync(fh)
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(path))


def lp(path):
    """Long-path-safe form of a path on Windows (paths over ~260 chars)."""
    if os.name == "nt" and len(path) >= 240 and not path.startswith("\\\\?\\"):
        path = os.path.abspath(path)
        return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
    return path


def norm(path):
    return os.path.normcase(os.path.abspath(path))


def volume_info(path):
    """(free bytes, volume id) for the drive that holds `path`."""
    p = os.path.abspath(path)
    while not os.path.exists(p) and os.path.dirname(p) != p:
        p = os.path.dirname(p)
    free = shutil.disk_usage(p).free
    if os.environ.get("SHRINKZIP_TEST_FREE_BYTES"):      # tests: pretend the disk is tight
        free = int(os.environ["SHRINKZIP_TEST_FREE_BYTES"])
    return free, os.stat(p).st_dev


def remove_file(path):
    try:
        os.remove(path)
    except PermissionError:          # read-only file on Windows
        os.chmod(path, stat.S_IWRITE)
        os.remove(path)


def replace_file(src, dst):
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.path.exists(dst) and not os.access(dst, os.W_OK):
                os.chmod(dst, stat.S_IWRITE)     # existing read-only target
            elif attempt == 9:
                raise
            else:
                time.sleep(0.3)                  # antivirus scanning the new file
    os.replace(src, dst)


class JobLock:
    """An OS lock, released automatically if the process dies, so a crashed job
    can always be resumed, but two copies can never run the same job at once."""

    def __init__(self, archive):
        self.path = os.path.abspath(archive) + LOCK_SUFFIX
        self.fh = None

    def __enter__(self):
        if not os.path.isdir(os.path.dirname(self.path)):
            raise Abort(f"Folder not found: {os.path.dirname(self.path)}")
        self.fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            raise Abort("Another shrinkzip is already working on this archive. "
                        "Let it finish (or close it) first.")
        return self

    def __exit__(self, *exc):
        if os.name == "nt":
            import msvcrt
            try:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        self.fh.close()
        try:
            os.remove(self.path)
        except OSError:
            pass


# --- user interface hooks --------------------------------------------------------
#  ConsoleUI is the default. The ShrinkZip window (shrinkzip_gui.py) replaces
#  `ui` with its own object that has the same methods.

class Stopped(BaseException):
    """The user pressed Pause. Everything finished so far is kept."""


class ConsoleUI:
    confirm_keep = False        # True: also ask before a job that keeps the archive/originals

    def __init__(self):
        self.tty = bool(sys.stdout) and sys.stdout.isatty()
        self.progress_interval = 0.2 if self.tty else 10
        self.shown = False

    def _width(self):
        return max(20, shutil.get_terminal_size((100, 20)).columns - 1)

    def message(self, text):
        if self.shown:
            sys.stdout.write("\r" + " " * self._width() + "\r")
            self.shown = False
        print(text, flush=True)

    def confirm(self, lines, question):
        for line in lines:
            self.message(line)
        try:
            return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    def progress(self, p):
        line = f"{p.percent:5.1f}%  {p.done}/{p.files} files  {human(p.rate)}/s"
        if p.note:
            line += f"  {p.note}"
        if not self.tty:
            print(line, flush=True)
            return
        width = self._width()
        room = width - len(line) - 2
        name = p.name
        if name and room >= 12:
            if len(name) > room:
                name = "..." + name[-(room - 3):]
            line = f"{line}  {name}"
        sys.stdout.write("\r" + line[:width].ljust(width))
        sys.stdout.flush()
        self.shown = True

    def progress_done(self):
        if self.shown:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.shown = False

    def should_stop(self):
        return False

    def critical(self, on):
        """A file is being unpacked in one go: stopping now would lose it."""
        if on:
            self.message("(A huge file is being unpacked in one go - please don't stop "
                         "ShrinkZip until it's done.)")


ui = ConsoleUI()


def say(msg=""):
    ui.message(msg)


def warn(msg):
    ui.message(f"warning: {msg}")


class Progress:
    def __init__(self, total_bytes, total_files):
        self.total = max(total_bytes, 1)
        self.files = total_files
        self.bytes = 0
        self.done = 0
        self.name = ""
        self.note = ""
        self.t0 = time.monotonic()
        self.last = 0.0

    @property
    def percent(self):
        return min(100.0, 100.0 * self.bytes / self.total)

    @property
    def rate(self):
        return self.bytes / max(time.monotonic() - self.t0, 1e-6)

    def add(self, n):
        self.bytes += n
        self.show()

    def show(self, name=None, force=False):
        if ui.should_stop():
            raise Stopped()
        if name is not None:
            self.name = name
        now = time.monotonic()
        if not force and now - self.last < ui.progress_interval:
            return
        self.last = now
        ui.progress(self)

    def finish(self):
        ui.progress(self)
        ui.progress_done()


# --- decompression --------------------------------------------------------------

class _ZipLZMA:
    """LZMA as stored in ZIP: 2-byte version, 2-byte props size, props, raw LZMA1."""

    def __init__(self):
        self._head = b""
        self._d = None

    @property
    def eof(self):
        return self._d is not None and self._d.eof

    @property
    def needs_input(self):
        return self._d is None or self._d.needs_input

    def decompress(self, data, max_length=-1):
        if self._d is None:
            self._head += data
            if len(self._head) < 4:
                return b""
            psize = struct.unpack("<H", self._head[2:4])[0]
            if len(self._head) < 4 + psize:
                return b""
            props = self._head[4:4 + psize]
            if len(props) < 5:
                raise lzma.LZMAError("bad LZMA properties")
            v = props[0]
            filt = {"id": lzma.FILTER_LZMA1, "lc": v % 9, "lp": (v // 9) % 5,
                    "pb": v // 45, "dict_size": struct.unpack("<I", props[1:5])[0]}
            self._d = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[filt])
            data, self._head = self._head[4 + psize:], b""
        return self._d.decompress(data, max_length)


class Inflater:
    """Streams decompressed output with bounded memory (safe against zip bombs)."""

    def __init__(self, method):
        self.method = method
        self.d = {8: lambda: zlib.decompressobj(-15),
                  12: bz2.BZ2Decompressor,
                  14: _ZipLZMA,
                  9: lambda: inflate64.Inflater()}.get(method, lambda: None)()

    def feed(self, data):
        d, m = self.d, self.method
        if m == 0:
            yield data
        elif m == 8:
            yield d.decompress(data, OUT_CHUNK)
            while d.unconsumed_tail:
                yield d.decompress(d.unconsumed_tail, OUT_CHUNK)
        elif m in (12, 14):
            if d.eof:               # padding after the end of the stream
                return
            yield d.decompress(data, OUT_CHUNK)
            while not d.eof and not d.needs_input:
                yield d.decompress(b"", OUT_CHUNK)
        else:
            yield d.inflate(data)

    def finish(self):
        if self.method == 8:
            yield self.d.flush()


# --- archive member names -> safe paths -------------------------------------------

_WIN_BAD = set('<>:"|?*')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_parts(name):
    """Path components that cannot escape the destination folder."""
    parts = []
    for p in name.replace("\\", "/").split("/"):
        if p in ("", ".", ".."):
            continue
        if os.name == "nt":
            p = "".join("_" if (c in _WIN_BAD or ord(c) < 32) else c for c in p)
            p = p.rstrip(". ") or "_"
            if p.split(".")[0].upper() in _WIN_RESERVED:
                p = "_" + p
        parts.append(p)
    return parts


# ================================================================================
#  UNZIP
#
#  Invariant: every entry whose local header starts at or beyond the archive's
#  current length is finished (extracted, CRC-checked, flushed to disk). The
#  archive is only ever truncated AFTER the entry is safely on disk, so the
#  archive's length is the progress marker and resuming needs nothing else
#  (the index itself was saved up front in BIG.zip.shrinkzip-unzip).
# ================================================================================

# --- huge files: extract in pieces, freeing the archive as we go -----------------------
#
#  A file can only be cut off the END of the archive once it is completely out.
#  For one huge file (games often keep almost everything in one 40+ GB file)
#  that would need its full size free. Instead, such a file is written in pieces
#  while the part of the archive already read is given back with NTFS "hole
#  punching" (space freed from the middle of a file).
#  Crash safety: for a compressed file, an index of resume points (decompressor
#  states every few MB) is built and saved BEFORE anything is freed. Each
#  checkpoint then makes the written output durable, records it, and only then
#  frees archive data lying before the resume point at or below that output
#  position. A crash at any moment resumes from the last checkpoint without
#  needing the freed data.

try:
    import rapidgzip                        # deflate with exportable resume points
except ImportError:
    rapidgzip = None

STREAM_MIN = int(os.environ.get("SHRINKZIP_TEST_STREAM_MIN", "0") or 0) or (512 << 20)
_TEST_CKPT = int(os.environ.get("SHRINKZIP_TEST_CHECKPOINT", "0") or 0)
STREAM_MARGIN = 1 << 20


def _stream_checkpoint(us):
    return _TEST_CKPT or max(64 << 20, min(256 << 20, us // 16))


def _stream_spacing(us):
    """Distance between resume points in the compressed data."""
    return (_TEST_CKPT // 2) if _TEST_CKPT else min(64 << 20, max(4 << 20, us // 256))


def stream_lag(e):
    """Archive data not yet freed at worst while streaming entry e."""
    ck = _stream_checkpoint(e["us"])
    return ck + (0 if e["m"] == 0 else _stream_spacing(e["us"]) + STREAM_MARGIN)


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetCompressedFileSizeW.restype = wintypes.DWORD
    _k32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    _k32.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD),
                                           ctypes.POINTER(wintypes.DWORD),
                                           ctypes.POINTER(wintypes.DWORD),
                                           wintypes.LPWSTR, wintypes.DWORD]


def volume_kind(path):
    """(file system name, supports punching holes) for the drive holding `path`."""
    if os.name != "nt":
        return "", False
    root = ctypes.create_unicode_buffer(260)
    if not _k32.GetVolumePathNameW(os.path.abspath(path), root, 260):
        return "", False
    flags, fsname = wintypes.DWORD(), ctypes.create_unicode_buffer(64)
    if not _k32.GetVolumeInformationW(root.value, None, 0, None, None, ctypes.byref(flags),
                                      fsname, 64):
        return "", False
    return fsname.value, bool(flags.value & 0x40)        # FILE_SUPPORTS_SPARSE_FILES


def _ioctl(f, code, inbuf=None):
    n = wintypes.DWORD()
    buf = ctypes.create_string_buffer(inbuf) if inbuf else None
    if not _k32.DeviceIoControl(msvcrt.get_osfhandle(f.fileno()), code, buf,
                                len(inbuf) if inbuf else 0, None, 0, ctypes.byref(n), None):
        raise ctypes.WinError(ctypes.get_last_error())


def punch_hole(f, start, end):
    """Give the disk space of bytes [start, end) of open file f back (reads as zeros)."""
    if end > start:
        _ioctl(f, 0x000900C4)                                      # FSCTL_SET_SPARSE
        _ioctl(f, 0x000980C8, struct.pack("<qq", start, end))      # FSCTL_SET_ZERO_DATA


def space_on_disk(path):
    if os.name != "nt":
        return os.path.getsize(path)
    hi = wintypes.DWORD()
    lo = _k32.GetCompressedFileSizeW(os.path.abspath(path), ctypes.byref(hi))
    return (hi.value << 32) | lo


class _DeflateAsGzip:
    """A zip entry's raw deflate data presented as a .gz file, so rapidgzip can
    decompress it and save/restore resume points."""
    HEAD = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"

    def __init__(self, path, start, csize, crc, usize):
        self.f = open(lp(path), "rb")
        self.start, self.csize = start, csize
        self.tail = struct.pack("<II", crc, usize & 0xFFFFFFFF)
        self.size, self.pos = 10 + csize + 8, 0

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        out = bytearray()
        while n > 0 and self.pos < self.size:
            if self.pos < 10:
                piece = self.HEAD[self.pos:self.pos + n]
            elif self.pos < 10 + self.csize:
                self.f.seek(self.start + self.pos - 10)
                piece = self.f.read(min(n, 10 + self.csize - self.pos))
                if not piece:
                    break
            else:
                o = self.pos - 10 - self.csize
                piece = self.tail[o:o + n]
            out += piece
            self.pos += len(piece)
            n -= len(piece)
        return bytes(out)

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else (self.pos + off if whence == 1 else self.size + off)
        return self.pos

    def tell(self):
        return self.pos

    def seekable(self):
        return True

    def readable(self):
        return True

    def writable(self):
        return False

    def write(self, data):
        raise OSError("read-only")

    def flush(self):
        pass

    def close(self):
        self.f.close()


def stream_entry(f, zpath, spath, e, target, prog):
    """Extract one huge entry in pieces, freeing the archive behind us (see above).
    `f` is the archive opened r+b. Resumes from the last checkpoint if there is one."""
    sp, ip = spath + ".stream", spath + ".idx"
    try:
        with open(sp, encoding="utf-8") as fh:
            st = json.load(fh)
        if st.get("o") != e["o"]:
            st = None
    except (OSError, ValueError):
        st = None
    parent = os.path.dirname(target)
    os.makedirs(lp(parent), exist_ok=True)
    part = os.path.join(parent, PART_NAME)
    if st and st["out"] == e["us"] and not os.path.exists(lp(part)) \
            and os.path.isfile(lp(target)) and os.path.getsize(lp(target)) == e["us"]:
        return                                   # finished just before a crash
    pos, crc = (st["out"], st["crc"]) if st else (0, 0)
    if pos == 0:
        open(lp(part), "wb").close()
    elif not os.path.exists(lp(part)) or os.path.getsize(lp(part)) < pos:
        raise Abort(f"The half-extracted '{e['p']}' went missing; cannot continue safely.")
    ratio = e["cs"] / max(e["us"], 1)
    gz = src = None
    resume = []                                  # (output offset, archive offset) pairs
    if e["m"] == 8:
        src = _DeflateAsGzip(zpath, e["s"], e["cs"], e["crc"], e["us"])
        try:
            gz = rapidgzip.RapidgzipFile(src, parallelization=2,
                                         chunk_size=_stream_spacing(e["us"]))
            if st is None or not os.path.exists(ip):
                if pos:
                    raise Abort(f"The resume data for '{e['p']}' went missing; cannot "
                                f"continue safely.")
                # Build the index of resume points for the WHOLE file and save it,
                # before a single byte is freed.
                prog.note = "preparing resume points for this big file..."
                prog.show(force=True)
                gz.seek(0, 2)
                gz.seek(0)
                with open(ip + ".tmp", "wb") as fh:
                    pass
                gz.export_index(ip + ".tmp")
                with open(ip + ".tmp", "r+b") as fh:
                    fsync(fh)
                os.replace(ip + ".tmp", ip)
                checkpoint()
            else:
                gz.import_index(ip)
                gz.seek(pos)
            for cbit, u in sorted(gz.block_offsets().items(), key=lambda kv: kv[1]):
                resume.append((u, e["s"] + max(0, cbit // 8 - 10)))
        except Abort:
            raise
        except Exception as ex:
            if gz is not None:
                gz.close()
            src.close()
            raise Abort(f"'{e['p']}' could not be read for extraction in pieces ({ex}); the "
                        f"archive may be damaged.")
    ckpt = _stream_checkpoint(e["us"])
    try:
        with open(lp(part), "r+b") as out:
            out.truncate(pos)
            out.seek(pos)
            nxt = pos + ckpt
            while pos < e["us"]:
                n = min(READ_CHUNK, e["us"] - pos)
                if gz is None:                   # stored: archive bytes == file bytes
                    f.seek(e["s"] + pos)
                    buf = f.read(n)
                else:
                    try:
                        buf = gz.read(n)
                    except Exception as ex:
                        raise Abort(f"'{e['p']}' could not be decompressed ({ex}); the "
                                    f"archive is damaged.")
                if not buf:
                    raise Abort(f"'{e['p']}' ended early; the archive is damaged.")
                out.write(buf)
                crc = zlib.crc32(buf, crc)
                pos += len(buf)
                prog.add(int(len(buf) * ratio))
                if pos >= nxt or pos == e["us"]:
                    fsync(out)                   # 1. output durable
                    checkpoint()
                    if gz is None:               # stored: everything copied can go
                        free_to = e["s"] + pos
                    else:                        # deflate: up to the resume point <= pos
                        usable = [a for u, a in resume if u <= pos]
                        free_to = max(e["s"], max(usable, default=e["s"]) - STREAM_MARGIN)
                    write_atomic(sp, json.dumps({"o": e["o"], "out": pos, "crc": crc,
                                                 "free": free_to}))      # 2. progress
                    checkpoint()
                    punch_hole(f, e["s"], free_to)                       # 3. free it
                    prog.note = f"freed so far: {human(free_to - e['s'])} of this file's data"
                    checkpoint()
                    nxt = pos + ckpt
    except (RuntimeError, ValueError) as ex:          # rapidgzip: damaged data
        raise Abort(f"'{e['p']}' could not be decompressed ({ex}); the archive is damaged.")
    finally:
        if gz is not None:
            gz.close()
            src.close()
    if pos != e["us"] or crc != e["crc"]:
        raise Abort(f"'{e['p']}' is damaged inside the archive (its CRC doesn't match). "
                    f"The archive itself is broken (for example a bad download).")
    replace_file(lp(part), lp(target))
    try:
        t = time.mktime(tuple(e["t"]) + (0, 0, -1))
        os.utime(lp(target), (t, t))
    except (OverflowError, ValueError, OSError):
        pass
    fsync_dir(parent)


def plan_unzip(zpath, dest, keep, into=None):
    try:
        with zipfile.ZipFile(zpath) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as ex:
        raise Abort(f"'{zpath}' is not a readable zip file ({ex}).")
    size = os.path.getsize(zpath)

    entries = []
    with open(zpath, "rb") as f:
        for zi in infos:
            name = zi.filename
            if zi.flag_bits & 0x1:
                raise Abort(f"'{name}' is password-protected. Encrypted archives are not supported.")
            m = zi.compress_type
            if m not in METHOD_NAMES or (m == 9 and inflate64 is None):
                hint = "  (for Deflate64 run:  pip install inflate64)" if m == 9 else ""
                raise Abort(f"'{name}' uses compression '{METHOD_NAMES.get(m, m)}', "
                            f"which is not supported.{hint}")
            f.seek(zi.header_offset)
            h = f.read(LFH.size)
            if len(h) < LFH.size or LFH.unpack(h)[0] != SIG_LOCAL:
                raise Abort(f"The archive is damaged (bad header for '{name}').")
            nlen, xlen = LFH.unpack(h)[9:]
            parts = safe_parts(name)
            entries.append({
                "o": zi.header_offset,                          # local header offset
                "s": zi.header_offset + LFH.size + nlen + xlen,  # data start
                "cs": zi.compress_size, "us": zi.file_size,
                "m": m, "crc": zi.CRC,
                "p": "/".join(parts),
                "dir": name.replace("\\", "/").endswith("/"),
                "t": list(zi.date_time),
                "x": (zi.external_attr >> 16) & 0o777 if zi.create_system == 3 else 0,
                "skip": not parts,
                # kept so `restore` can rebuild an exact central directory
                "f": zi.flag_bits, "a": zi.external_attr,
                "vm": (zi.create_system << 8) | zi.create_version,
                "xh": strip_zip64_extra(zi.extra).hex(),
            })

    # Entries must not overlap, otherwise cutting the file could destroy data
    # that a later (lower) entry still needs.
    by_offset = sorted(entries, key=lambda e: e["o"])
    for a, b in zip(by_offset, by_offset[1:]):
        if a["s"] + a["cs"] > b["o"]:
            raise Abort("The archive has overlapping entries; refusing to cut it.")
    if by_offset and by_offset[-1]["s"] + by_offset[-1]["cs"] > size:
        raise Abort("The archive is truncated or damaged.")

    # Same name twice: the later entry wins (like other unzip tools).
    key = (lambda p: p.casefold()) if os.name == "nt" else (lambda p: p)
    owner = {}
    for i, e in enumerate(entries):
        if e["skip"] or e["dir"]:
            continue
        k = key(e["p"])
        if k in owner:
            entries[owner[k]]["skip"] = True
        owner[k] = i
    folders = set()
    for e in entries:
        if not e["skip"]:
            parts = e["p"].split("/")
            for j in range(1, len(parts) + (1 if e["dir"] else 0)):
                folders.add(key("/".join(parts[:j])))
    for e in entries:
        if not e["skip"] and not e["dir"] and key(e["p"]) in folders:
            raise Abort(f"'{e['p']}' is both a file and a folder in this archive.")

    if dest is None:
        dest = default_dest(zpath, entries, into)

    # Huge files are extracted in pieces (freeing the archive as they go) when the
    # drive supports it; otherwise they need their full size at once.
    free, dest_dev = volume_info(dest)
    same_volume = os.stat(zpath).st_dev == dest_dev
    fs_name, can_punch = volume_kind(zpath)
    big_whole = None                              # the biggest file that can't be streamed
    for e in entries:
        if e["skip"] or e["dir"] or e["us"] < STREAM_MIN:
            continue
        why = None
        if keep:
            why = "the archive is being kept"
        elif not same_volume:
            why = "the archive is on another drive"
        elif not can_punch:
            why = f"the drive is {fs_name or 'not NTFS'} (pieces need NTFS)"
        elif e["m"] == 8 and rapidgzip is None:
            why = "the 'rapidgzip' module is missing (pip install rapidgzip)"
        elif e["m"] not in (0, 8):
            why = f"it is compressed with {METHOD_NAMES.get(e['m'], e['m'])}"
        e["stream"] = why is None
        if why and (big_whole is None or e["us"] > big_whole[1]):
            big_whole = (e["p"], e["us"], why)

    # Worst-case extra disk space needed at any moment during the job.
    written, peak, cur = 0, 0, size
    for e in sorted(entries, key=lambda e: e["o"], reverse=True):
        freed = size - cur if (same_volume and not keep) else 0
        if e.get("stream"):
            # while streaming: output grows by up to (us - cs) more than the archive
            # shrinks, plus the archive data waiting for the next checkpoint
            peak = max(peak, written - freed + max(0, e["us"] - e["cs"]) + stream_lag(e) + 4096)
            written += e["us"] + 4096
        else:
            if not e["skip"] and not e["dir"]:
                written += e["us"] + 4096
            peak = max(peak, written - freed)
        cur = e["o"]
    files = [e for e in entries if not e["skip"] and not e["dir"]]
    total = sum(e["us"] for e in files)
    info = {
        "size": size, "files": len(files), "total": total,
        "biggest": max((e["us"] for e in files), default=0),
        "peak": peak + (32 << 20), "free": free, "same_volume": same_volume,
        "big_whole": big_whole, "streamed": [(e["p"], e["us"]) for e in entries if e.get("stream")],
        # space the drive has for the result: free space + what the archive gives back
        "room": free + (size if (same_volume and not keep) else 0),
    }
    state = {"tool": "shrinkzip", "version": 1, "archive": zpath, "size": size,
             "dest": dest, "keep": keep, "entries": entries}
    return state, info


def default_dest(zpath, entries, into=None):
    """Where to extract inside `into` (default: the zip's own folder). If
    everything is inside one top folder, extract straight into `into` (so
    FOLDER.zip gives back FOLDER, not FOLDER/FOLDER). Otherwise make a folder
    named after the zip, so files never end up scattered loose."""
    into = into or os.path.dirname(zpath)
    live = [e for e in entries if not e["skip"]]
    tops = {e["p"].split("/")[0] for e in live}
    if len(tops) == 1 and all("/" in e["p"] or e["dir"] for e in live):
        return into
    base, ext = os.path.splitext(os.path.basename(zpath))
    return os.path.join(into, base if ext else base + "_files")


def extract_entry(f, e, target, prog):
    f.seek(e["o"])
    h = f.read(LFH.size)
    if len(h) != LFH.size or LFH.unpack(h)[0] != SIG_LOCAL \
            or e["o"] + LFH.size + sum(LFH.unpack(h)[9:]) != e["s"]:
        raise Abort(f"The archive is damaged at '{e['p']}'. Stopped; nothing finished was lost.")
    parent = os.path.dirname(target)
    os.makedirs(lp(parent), exist_ok=True)
    part = os.path.join(parent, PART_NAME)
    inf = Inflater(e["m"])
    crc = n = 0
    left = e["cs"]
    f.seek(e["s"])
    try:
        with open(lp(part), "wb") as out:
            def emit(pieces):
                nonlocal crc, n
                for piece in pieces:
                    n += len(piece)
                    if n > e["us"]:
                        raise Abort(f"'{e['p']}' is larger than the archive claims; it is damaged.")
                    crc = zlib.crc32(piece, crc)
                    out.write(piece)
            try:
                while left > 0:
                    chunk = f.read(min(READ_CHUNK, left))
                    if not chunk:
                        raise Abort("The archive ended unexpectedly.")
                    left -= len(chunk)
                    emit(inf.feed(chunk))
                    prog.add(len(chunk))
                emit(inf.finish())
            except (zlib.error, lzma.LZMAError, EOFError, ValueError) as ex:
                raise Abort(f"'{e['p']}' could not be decompressed ({ex}); the archive is damaged.")
            if n != e["us"] or crc != e["crc"]:
                raise Abort(f"CRC check failed for '{e['p']}': the archive is damaged. "
                            f"Stopped before touching the data of this file.")
            fsync(out)          # the data must be on disk BEFORE the archive is cut
    except BaseException:
        try:
            os.remove(lp(part))
        except OSError:
            pass
        raise
    replace_file(lp(part), lp(target))
    try:
        t = time.mktime(tuple(e["t"]) + (0, 0, -1))
        os.utime(lp(target), (t, t))
    except (OverflowError, ValueError, OSError):
        pass
    if os.name != "nt" and e["x"]:
        os.chmod(target, e["x"])
    fsync_dir(parent)


def run_unzip(zpath, spath, state):
    entries, dest, keep = state["entries"], state["dest"], state["keep"]
    ppath = spath + ".progress"                  # only used with --keep
    if not os.path.exists(zpath):
        if keep:
            raise Abort(f"The archive '{zpath}' is missing.")
        cleanup_unzip(spath, ppath)              # finished earlier; only cleanup left
        say("Nothing left to do: the job had already finished.")
        return
    undo_partial_restore(zpath, spath, state)

    valid = {state["size"]} | {e["o"] for e in entries}
    with open(zpath, "rb" if keep else "r+b", buffering=0) as f:
        cur = os.fstat(f.fileno()).st_size
        if keep:
            if cur != state["size"]:
                raise Abort("The archive changed since the job started; cannot resume safely.")
            try:
                with open(ppath, encoding="utf-8") as fh:
                    cur = int(fh.read().strip())
            except (FileNotFoundError, ValueError):
                pass
        if cur not in valid:
            raise Abort("The archive changed since the job started; cannot resume safely.")

        todo = [e for e in sorted(entries, key=lambda e: e["o"], reverse=True) if e["o"] < cur]
        prog = Progress(sum(e["cs"] for e in todo),
                        sum(1 for e in todo if not e["dir"] and not e["skip"]))
        os.makedirs(lp(dest), exist_ok=True)
        saved_at = time.monotonic()
        try:
            for e in todo:
                if not keep:
                    prog.note = f"zip left: {human(cur)}"
                prog.show(e["p"])
                if e["skip"]:
                    prog.add(e["cs"])
                elif e["dir"]:
                    os.makedirs(lp(os.path.join(dest, *e["p"].split("/"))), exist_ok=True)
                elif e.get("stream") and not keep:
                    # huge file: in pieces, giving the archive's space back as it goes
                    stream_entry(f, zpath, spath, e, os.path.join(dest, *e["p"].split("/")),
                                 prog)
                    prog.done += 1
                else:
                    extract_entry(f, e, os.path.join(dest, *e["p"].split("/")), prog)
                    prog.done += 1
                checkpoint()
                cur = e["o"]
                if keep:
                    if time.monotonic() - saved_at > 2:
                        write_atomic(ppath, str(cur))
                        saved_at = time.monotonic()
                else:
                    f.truncate(cur)          # give the space back to the disk
                    checkpoint()
                    for p in (spath + ".stream", spath + ".idx"):   # its resume data
                        if os.path.exists(p):
                            os.remove(p)
        finally:
            if keep and cur != state["size"]:
                write_atomic(ppath, str(cur))
        prog.note = ""
        prog.finish()

    if not keep:
        os.remove(zpath)
        checkpoint()
    cleanup_unzip(spath, ppath)


def cleanup_unzip(spath, ppath):
    for p in (spath, ppath, spath + ".tmp", ppath + ".tmp", spath + ".stream",
              spath + ".stream.tmp", spath + ".idx", spath + ".idx.tmp"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def space_problem(info, dest):
    """Explain WHY the space isn't enough, and what would help."""
    msg = [f"Not enough free space: needs up to {human(info['peak'])} while working, but "
           f"only {human(info['free'])} is free."]
    if info["total"] > info["room"]:
        msg.append(f"The extracted files take {human(info['total'])}, more than this drive "
                   f"can hold even after the archive is gone ({human(info['room'])}), so no "
                   f"tool can extract it here. Extract to a bigger drive.")
    elif not info["same_volume"]:
        msg.append("The archive is on a different drive than the destination, so using the "
                   "archive up doesn't free space where the files go. Choose 'Same folder as "
                   "the zip' (or a folder on the archive's drive).")
    elif info.get("big_whole"):
        name, size_, why = info["big_whole"]
        msg.append(f"The biggest file inside, '{name}' ({human(size_)}), has to be written in "
                   f"one go because {why}.")
    msg.append("Free some space and try again. (Command line: --force tries anyway; it stops "
               "safely if the disk fills up.)")
    return " ".join(msg)


def is_rar_job(path):
    import shrinkrar
    return os.path.exists(shrinkrar.state_path(path)) or shrinkrar.is_rar(path)


def cmd_unzip(args):
    if is_rar_job(args.archive):                 # .rar (also split into parts)
        import shrinkrar
        return shrinkrar.cmd_unrar(args)
    zpath = os.path.abspath(args.archive)
    spath = zpath + UNZIP_STATE_SUFFIX
    if os.path.exists(spath):
        with open(spath, encoding="utf-8") as fh:
            state = json.load(fh)
        say(f"Resuming unfinished job:  {zpath}  ->  {state['dest']}")
        if args.dest and os.path.abspath(args.dest) != state["dest"]:
            say("(ignoring the folder you gave; continuing into the original one)")
    else:
        if not os.path.isfile(zpath):
            raise Abort(f"File not found: {zpath}")
        into = getattr(args, "into", None)
        state, info = plan_unzip(zpath, os.path.abspath(args.dest) if args.dest else None,
                                 args.keep, os.path.abspath(into) if into else None)
        dest = state["dest"]
        if not args.keep:
            open(zpath, "r+b").close()           # fail now if we can't modify it
        if not args.overwrite:
            clash = [e["p"] for e in state["entries"] if not e["skip"] and not e["dir"]
                     and os.path.lexists(lp(os.path.join(dest, *e["p"].split("/"))))]
            if clash:
                if args.yes:
                    raise Abort(f"{len(clash)} file(s) already exist in {dest} (e.g. "
                                f"'{clash[0]}'). Use --overwrite to replace them, or pick "
                                f"another folder.")
                if not ui.confirm([f"{len(clash)} file(s) already exist in {dest}",
                                   f"(for example '{clash[0]}')."],
                                  "Replace them with the files from the zip?"):
                    say("Cancelled. Nothing was changed.")
                    return None

        lines = [f"Archive : {zpath}  ({human(info['size'])}, {info['files']} files)",
                 f"Extract : into {dest}  ({human(info['total'])} when finished)",
                 f"Space   : {human(info['free'])} free, needs up to {human(info['peak'])} "
                 f"extra while working"]
        if not args.keep and not info["same_volume"]:
            lines.append("Note    : the archive and the folder are on different drives, so "
                         "cutting the archive frees space on the other drive.")
        for name, size_ in info["streamed"][:3]:
            lines.append(f"Note    : '{name}' ({human(size_)}) comes out in pieces; the "
                         f"archive's space is given back while it is written.")
        if info["peak"] > info["free"] and not args.force:
            raise Abort(space_problem(info, dest))
        if args.keep:
            lines.append("Mode    : the archive is kept (a normal extraction).")
        else:
            lines.append("Mode    : the archive is CUT DOWN as files come out and deleted "
                         "at the end.")
        if args.yes or (args.keep and not ui.confirm_keep):
            for line in lines:
                say(line)
        elif not ui.confirm(lines, "Continue?"):
            say("Cancelled. Nothing was changed.")
            return None
        write_atomic(spath, json.dumps(state, separators=(",", ":"), ensure_ascii=False))

    run_unzip(zpath, spath, state)
    say(f"Done. Files are in: {state['dest']}")
    if not state["keep"]:
        say("The archive has been used up and removed.")
    return state["dest"]


# --- restore: stop an unfinished extraction and make the rest a normal zip again ---

def strip_zip64_extra(extra):
    """Extra fields minus the zip64 one (it is rebuilt with correct values)."""
    out, i = b"", 0
    while i + 4 <= len(extra):
        hid, size = struct.unpack("<HH", extra[i:i + 4])
        if i + 4 + size > len(extra):
            break
        if hid != 1:
            out += extra[i:i + 4 + size]
        i += 4 + size
    return out


def undo_partial_restore(zpath, spath, state):
    """If a restore was interrupted, remove the half-written index again."""
    at = state.pop("restoring_at", None)
    if at is not None:
        with open(zpath, "r+b") as f:
            f.truncate(at)
            fsync(f)
        write_atomic(spath, json.dumps(state, separators=(",", ":"), ensure_ascii=False))


def cmd_restore(args):
    import shrinkrar
    if os.path.exists(shrinkrar.state_path(args.archive)):
        return shrinkrar.cmd_restore_rar(args)
    zpath = os.path.abspath(args.archive)
    spath = zpath + UNZIP_STATE_SUFFIX
    ppath = spath + ".progress"
    if not os.path.exists(spath):
        raise Abort(f"There is no unfinished extraction for {zpath}.")
    with open(spath, encoding="utf-8") as fh:
        state = json.load(fh)
    if state["keep"]:
        cleanup_unzip(spath, ppath)
        say("The archive was never changed (it was opened with --keep). Job cancelled.")
        return zpath
    if os.path.exists(spath + ".stream"):
        raise Abort("A huge file is half-way out and part of its data has already been freed "
                    "from the archive, so the archive can't be made whole again right now. "
                    "Resume the job to finish that file; after it, you can restore.")
    if not os.path.exists(zpath):
        cleanup_unzip(spath, ppath)
        say("Nothing to restore: everything had already been extracted.")
        return None
    undo_partial_restore(zpath, spath, state)

    with open(zpath, "r+b") as f:
        cur = os.fstat(f.fileno()).st_size
        if cur not in {state["size"]} | {e["o"] for e in state["entries"]}:
            raise Abort("The archive changed since the job started; cannot restore it safely.")
        left = sorted((e for e in state["entries"] if e["o"] < cur), key=lambda e: e["o"])
        if not left:
            f.close()
            os.remove(zpath)
            cleanup_unzip(spath, ppath)
            say("Nothing to restore: everything had already been extracted.")
            return None
        records = []
        for e in left:
            f.seek(e["o"])
            h = f.read(LFH.size)
            if len(h) != LFH.size or LFH.unpack(h)[0] != SIG_LOCAL:
                raise Abort(f"The archive is damaged at '{e['p']}'; cannot restore it.")
            nb = f.read(LFH.unpack(h)[9])            # the name exactly as stored
            y, mo, d, hh, mi, ss = e["t"]
            records.append({
                "nb": nb, "o": e["o"], "us": e["us"], "cs": e["cs"], "c": e["crc"],
                "m": e["m"], "t": (hh << 11) | (mi << 5) | (ss // 2),
                "d": ((y - 1980) << 9) | (mo << 5) | d, "a": e.get("a", 0),
                "f": e.get("f", 0), "z": LFH.unpack(h)[1] >= 45, "vm": e.get("vm"),
                "xh": e.get("xh", ""),
            })
        state["restoring_at"] = cur
        write_atomic(spath, json.dumps(state, separators=(",", ":"), ensure_ascii=False))
        checkpoint()
        write_central_directory(f, cur, records)
        fsync(f)
        checkpoint()
        size = f.tell()
    cleanup_unzip(spath, ppath)
    say(f"Restored: {zpath} is a normal zip again, holding the {len(records)} item(s) not yet "
        f"extracted ({human(size)}).")
    say(f"Files already extracted stay in: {state['dest']}")
    return zpath


# ================================================================================
#  ZIP
#
#  Invariant: the journal (OUT.zip.shrinkzip-zip) lists every entry that is
#  completely written and flushed to the archive. An original file is deleted
#  only after its journal line is flushed. On resume, the archive is cut back to
#  the end of the last journaled entry and the job simply continues; the
#  central directory is written at the very end from the journal.
# ================================================================================

def is_link(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == 0xA0000003  # junction


def scan_sources(sources, exclude):
    """[(kind, path, name_in_archive, size)], each folder before its contents."""
    items = []
    for src in sources:
        if os.path.isfile(src):
            if norm(src) not in exclude:
                items.append(("file", src, os.path.basename(src), os.path.getsize(src)))
            continue
        if not os.path.isdir(src):
            continue
        top = os.path.basename(os.path.normpath(src))
        stack = [(src, top)]
        while stack:
            folder, prefix = stack.pop()
            if prefix:
                items.append(("dir", folder, prefix + "/", 0))
            try:
                children = sorted(os.scandir(lp(folder)), key=lambda d: d.name)
            except OSError as ex:
                warn(f"cannot read folder {folder}: {ex.strerror}")
                continue
            subdirs = []
            for ent in children:
                path = os.path.join(folder, ent.name)
                name = f"{prefix}/{ent.name}" if prefix else ent.name
                try:
                    if ent.is_symlink() or (ent.is_dir(follow_symlinks=False) and is_link(path)):
                        warn(f"skipping link: {path}")
                    elif ent.is_dir(follow_symlinks=False):
                        subdirs.append((path, name))
                    elif norm(path) not in exclude:
                        items.append(("file", path, name, ent.stat(follow_symlinks=False).st_size))
                except OSError as ex:
                    warn(f"skipping {path}: {ex.strerror}")
            stack.extend(reversed(subdirs))
    seen = set()
    for kind, path, name, size in items:
        if name in seen:
            raise Abort(f"Two items would both be stored as '{name}' in the archive.")
        seen.add(name)
    return items


def dos_time(ts):
    try:
        t = time.localtime(ts)
    except (OverflowError, OSError, ValueError):
        return 0, (1 << 5) | 1
    if t.tm_year < 1980:
        return 0, (1 << 5) | 1                       # 1980-01-01 00:00
    if t.tm_year > 2107:
        return (23 << 11) | (59 << 5) | 29, (127 << 9) | (12 << 5) | 31
    return ((t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2),
            ((t.tm_year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday)


def encode_name(name):
    try:
        return name.encode("ascii"), 0
    except UnicodeEncodeError:
        return name.encode("utf-8"), 0x800           # flag: name is UTF-8


def write_entry(af, pos, path, name, is_dir, level, prog):
    """Write one entry at `pos`. Returns its journal record, or None if skipped."""
    try:
        st = os.stat(lp(path))
    except OSError as ex:
        warn(f"skipping {path}: {ex.strerror}")
        return None
    nb, flags = encode_name(name)
    dtime, ddate = dos_time(st.st_mtime)
    attr = (st.st_mode & 0xFFFF) << 16
    if is_dir:
        af.write(LFH.pack(SIG_LOCAL, 20, flags, 0, dtime, ddate, 0, 0, 0, len(nb), 0) + nb)
        return {"n": name, "o": pos, "e": pos + LFH.size + len(nb), "c": 0, "cs": 0, "us": 0,
                "m": 0, "t": dtime, "d": ddate, "a": attr | 0x10, "f": flags, "z": False}
    try:
        src = open(lp(path), "rb")
    except OSError as ex:
        warn(f"skipping {path}: {ex.strerror}")
        return None
    method = 8 if level > 0 else 0
    z64 = FORCE_ZIP64 or st.st_size * 1.05 > U32
    extra = struct.pack("<HHQQ", 1, 16, 0, 0) if z64 else b""
    header = LFH.pack(SIG_LOCAL, 45 if z64 else 20, flags, method, dtime, ddate, 0,
                      U32 if z64 else 0, U32 if z64 else 0, len(nb), len(extra)) + nb + extra
    comp = zlib.compressobj(level, zlib.DEFLATED, -15) if method else None
    crc = usize = csize = 0
    with src:
        af.write(header)
        while True:
            buf = src.read(READ_CHUNK)
            if not buf:
                break
            usize += len(buf)
            crc = zlib.crc32(buf, crc)
            out = comp.compress(buf) if comp else buf
            if out:
                af.write(out)
                csize += len(out)
            prog.add(len(buf))
        if comp:
            out = comp.flush()
            af.write(out)
            csize += len(out)
    if not z64 and (usize > U32 or csize > U32):
        af.seek(pos)
        af.truncate()
        raise Abort(f"'{path}' grew while it was being read. Run again once it stops changing.")
    end = pos + len(header) + csize
    af.seek(pos + 14)                                # fill in crc + sizes
    if z64:
        af.write(struct.pack("<I", crc))
        af.seek(pos + LFH.size + len(nb) + 4)
        af.write(struct.pack("<QQ", usize, csize))
    else:
        af.write(struct.pack("<III", crc, csize, usize))
    af.seek(end)
    return {"n": name, "o": pos, "e": end, "c": crc, "cs": csize, "us": usize, "m": method,
            "t": dtime, "d": ddate, "a": attr, "f": flags, "z": z64,
            "sz": st.st_size, "mt": st.st_mtime_ns}


def write_central_directory(af, pos, records):
    af.seek(pos)
    af.truncate()
    size = 0
    for r in records:
        nb = r["nb"] if "nb" in r else r["n"].encode("utf-8" if r["f"] & 0x800 else "ascii")
        us, cs, off, z = r["us"], r["cs"], r["o"], []
        if us >= U32 or FORCE_ZIP64:
            z.append(us)
            us = U32
        if cs >= U32 or FORCE_ZIP64:
            z.append(cs)
            cs = U32
        if off >= U32 or FORCE_ZIP64:
            z.append(off)
            off = U32
        extra = struct.pack(f"<HH{len(z)}Q", 1, 8 * len(z), *z) if z else b""
        extra += bytes.fromhex(r.get("xh", ""))
        ver = 45 if (z or r["z"]) else 20
        made_by = r.get("vm") or (CREATE_SYSTEM << 8) | ver
        blob = CDH.pack(SIG_CENTRAL, made_by, ver, r["f"], r["m"],
                        r["t"], r["d"], r["c"], cs, us, len(nb), len(extra), 0, 0, 0,
                        r["a"], off) + nb + extra
        af.write(blob)
        size += len(blob)
    n = len(records)
    if FORCE_ZIP64 or n >= U16 or size >= U32 or pos >= U32:
        af.write(EOCD64.pack(SIG_EOCD64, 44, (CREATE_SYSTEM << 8) | 45, 45, 0, 0, n, n, size, pos))
        af.write(EOCD64_LOC.pack(SIG_EOCD64_LOC, 0, pos + size, 1))
        if FORCE_ZIP64:
            af.write(EOCD.pack(SIG_EOCD, 0, 0, U16, U16, U32, U32, 0))
        else:
            af.write(EOCD.pack(SIG_EOCD, 0, 0, min(n, U16), min(n, U16),
                               min(size, U32), min(pos, U32), 0))
    else:
        af.write(EOCD.pack(SIG_EOCD, 0, 0, n, n, size, pos, 0))


def delete_original(path, rec):
    try:
        st = os.stat(lp(path))
    except FileNotFoundError:
        return
    if st.st_size == rec["sz"] == rec["us"] and st.st_mtime_ns == rec["mt"]:
        remove_file(lp(path))
    else:
        warn(f"'{path}' changed after it was archived; leaving the original in place.")


def read_journal(jpath):
    with open(jpath, "rb") as fh:
        data = fh.read()
    cut = data.rfind(b"\n") + 1
    if cut < len(data):                  # a line was half-written when we stopped
        with open(jpath, "r+b") as fh:
            fh.truncate(cut)
            fsync(fh)
    lines = data[:cut].decode("utf-8").splitlines()
    if not lines:
        raise Abort(f"The journal {jpath} is empty or damaged.")
    return json.loads(lines[0]), [json.loads(line) for line in lines[1:]]


def own_files(apath):
    """The archive and its helper files, never to be zipped into itself."""
    j = apath + ZIP_JOURNAL_SUFFIX
    return {norm(apath), norm(j), norm(j + ".tmp"), norm(apath + LOCK_SUFFIX)}


def run_zip(apath, jpath, job, records):
    keep, level = job["keep"], job["level"]
    done = {r["n"]: r for r in records}
    items = scan_sources(job["sources"], own_files(apath))
    todo = [i for i in items if i[2] not in done]
    prog = Progress(sum(i[3] for i in todo), sum(1 for i in todo if i[0] == "file"))
    pos = max((r["e"] for r in records), default=0)
    if records and not os.path.exists(apath):
        raise Abort(f"The archive being built ({apath}) is missing; cannot resume.")

    folders = []
    with open(apath, "r+b" if os.path.exists(apath) else "w+b") as af, \
            open(jpath, "a", encoding="utf-8", newline="\n") as jf:
        if os.fstat(af.fileno()).st_size < pos:
            raise Abort("The archive is shorter than the journal says; it was changed or damaged.")
        if records:
            af.seek(records[-1]["o"])
            if af.read(4) != struct.pack("<I", SIG_LOCAL):
                raise Abort("The archive does not match its journal; it was changed or damaged.")
        af.truncate(pos)                 # drop any half-written entry
        af.seek(pos)

        batch, batch_bytes, batch_t = [], 0, time.monotonic()

        def flush_batch():
            nonlocal batch, batch_bytes, batch_t
            if not batch:
                return
            fsync(af)                    # 1. data is on disk
            checkpoint()
            for rec, _ in batch:         # 2. journal says so
                jf.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
            fsync(jf)
            checkpoint()
            for rec, path in batch:      # 3. only now remove the originals
                records.append(rec)
                done[rec["n"]] = rec
                if path and not keep:
                    delete_original(path, rec)
                    checkpoint()
            batch, batch_bytes, batch_t = [], 0, time.monotonic()

        for kind, path, name, size in items:
            if kind == "dir":
                folders.append(path)
            if name in done:
                if kind == "file" and not keep:
                    delete_original(path, done[name])   # finish an interrupted delete
                continue
            prog.show(name)
            rec = write_entry(af, pos, path, name, kind == "dir", level, prog)
            if rec is None:
                continue
            pos = rec["e"]
            batch.append((rec, path if kind == "file" else None))
            batch_bytes += rec["cs"]
            if kind == "file":
                prog.done += 1
            if (batch_bytes >= BATCH_BYTES or len(batch) >= BATCH_FILES
                    or time.monotonic() - batch_t >= BATCH_SECONDS):
                flush_batch()
        flush_batch()
        prog.finish()
        write_central_directory(af, pos, records)
        fsync(af)
        checkpoint()

    if not keep:
        for folder in reversed(folders):  # deepest first; only removes empty ones
            try:
                os.rmdir(lp(folder))
            except OSError:
                pass
        checkpoint()
    os.remove(jpath)                     # last step: the job is complete


def cmd_zip(args):
    apath = os.path.abspath(args.archive)
    jpath = apath + ZIP_JOURNAL_SUFFIX
    if os.path.exists(jpath):
        job, records = read_journal(jpath)
        say(f"Resuming unfinished job: {len(records)} item(s) already in {apath}")
        if args.sources and [os.path.abspath(s) for s in args.sources] != job["sources"]:
            say("(ignoring the sources you gave; continuing with the original ones)")
    else:
        if not args.sources:
            raise Abort("Nothing to zip: give at least one folder or file.")
        if os.path.exists(apath):
            raise Abort(f"'{apath}' already exists. Pick another name or remove it first.")
        sources = []
        for s in args.sources:
            p = os.path.abspath(s)
            if not os.path.exists(p):
                raise Abort(f"Not found: {s}")
            if p not in sources:
                sources.append(p)
        items = scan_sources(sources, own_files(apath))
        sizes = [i[3] for i in items if i[0] == "file"]
        total, biggest = sum(sizes), max(sizes, default=0)
        free, dev = volume_info(os.path.dirname(apath))
        same = all(volume_info(s)[1] == dev for s in sources)
        if same and not args.keep:
            need = int(biggest * 1.01) + BATCH_BYTES + (32 << 20)
        else:
            need = int(total * 1.01) + (32 << 20)
        lines = [f"Zip     : {len(sizes)} files, {human(total)}",
                 f"Into    : {apath}",
                 f"Space   : {human(free)} free, needs up to {human(need)} while working"]
        if need > free and not args.force:
            raise Abort(f"Not enough free space: needs up to {human(need)}, but only "
                        f"{human(free)} is free. Free some space, or use --force to try "
                        f"anyway (it stops safely if the disk fills up).")
        if args.keep:
            lines.append("Mode    : the original files are kept (a normal zip).")
        else:
            lines.append("Mode    : each ORIGINAL FILE IS DELETED as soon as it is safely "
                         "in the zip.")
        if args.yes or (args.keep and not ui.confirm_keep):
            for line in lines:
                say(line)
        elif not ui.confirm(lines, "Continue?"):
            say("Cancelled. Nothing was changed.")
            return None
        job = {"tool": "shrinkzip", "version": 1, "sources": sources,
               "level": args.level, "keep": args.keep}
        write_atomic(jpath, json.dumps(job, ensure_ascii=False) + "\n")
        records = []

    run_zip(apath, jpath, job, records)
    say(f"Done. Archive: {apath}  ({human(os.path.getsize(apath))})")
    return apath


# --- command line ---------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="shrinkzip",
        description="Unzip / zip without needing double the disk space. "
                    "Stop any time; run the same command again to continue.",
        epilog="shortcuts:  shrinkzip BIG.zip   |   shrinkzip FOLDER   (-> FOLDER.zip)")
    p.add_argument("--version", action="version", version=f"shrinkzip {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    u = sub.add_parser("unzip", aliases=["extract"],
                       help="extract a .zip or .rar, cutting it down as files come out")
    u.add_argument("archive", help="the .zip or .rar file (for a split RAR: any of its parts)")
    u.add_argument("dest", nargs="?", help="folder to extract into (default: next to the zip)")
    u.add_argument("--keep", action="store_true",
                   help="leave the archive untouched (plain resumable unzip, needs full space)")
    u.add_argument("--into", metavar="FOLDER",
                   help="extract somewhere else: the zip's folder (or a folder named after "
                        "the zip) is created inside FOLDER")
    u.add_argument("--overwrite", action="store_true", help="replace files that already exist")
    u.add_argument("--accept-risk", action="store_true",
                   help="RAR: if it's the only way to fit, let a huge compressed file be "
                        "unpacked in one go while finished parts are freed (that file is "
                        "lost if interrupted)")
    u.set_defaults(func=cmd_unzip)

    z = sub.add_parser("zip", help="build an archive, deleting originals as they go in")
    z.add_argument("archive", help="the .zip file to create (or resume)")
    z.add_argument("sources", nargs="*", help="folders and/or files to put in it")
    z.add_argument("--keep", action="store_true", help="do not delete the originals")
    z.add_argument("-l", "--level", type=int, default=6, metavar="0-9",
                   help="compression level, 0 = store only (fastest; good for video/photos), "
                        "default 6")
    z.set_defaults(func=cmd_zip)

    r = sub.add_parser("restore", help="stop an unfinished unzip and turn what is left "
                                       "back into a normal zip")
    r.add_argument("archive", help="the .zip file of the unfinished unzip")
    r.set_defaults(func=cmd_restore)

    for s in (u, z):
        s.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
        s.add_argument("--force", action="store_true", help="start even if space looks too tight")
    r.add_argument("-y", "--yes", action="store_true", help=argparse.SUPPRESS)
    return p


def main(argv=None):
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except AttributeError:
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in ("unzip", "extract", "zip", "restore") \
            and not argv[0].startswith("-"):
        target = os.path.abspath(argv[0])
        if os.path.isdir(target):
            argv = ["zip", os.path.normpath(target) + ".zip", target] + argv[1:]
        elif os.path.exists(target + ZIP_JOURNAL_SUFFIX):
            argv = ["zip"] + argv
        else:
            argv = ["unzip"] + argv
    args = build_parser().parse_args(argv)
    if getattr(args, "level", 6) not in range(10):
        say("error: --level must be between 0 and 9")
        return 2
    try:
        target = args.archive
        if args.cmd in ("unzip", "extract", "restore"):   # a split RAR: one lock for all parts
            import shrinkrar
            target = shrinkrar.canonical(target)
        with JobLock(target):
            args.func(args)
    except Abort as ex:
        say(f"error: {ex}")
        return 2
    except (KeyboardInterrupt, Stopped):
        say("\nStopped. Run the same command again to continue where it left off.")
        return 130
    except OSError as ex:
        say(f"error: {ex}\nNothing that was finished is lost. Fix the problem, then run "
            f"the same command again to continue.")
        return 1
    return 0


if __name__ == "__main__":
    # Run through the module named 'shrinkzip', the same one shrinkrar imports, so
    # there is one copy of everything (Abort, the UI hooks, ...), not two.
    import shrinkzip
    sys.exit(shrinkzip.main())

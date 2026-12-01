"""
RAR support for shrinkzip: extract .rar archives (also split into parts, e.g.
game.part1.rar, game.part2.rar, ...) while giving their space back.

Same idea as for zip: the last file comes out first; once it is fully written,
CRC-checked and flushed to disk, the archive is cut short right where that file
began. For archives split into parts, parts that are no longer needed are
deleted, and the last remaining part is cut short.

The RAR compression method is proprietary, so decompression is done by WinRAR's
UnRAR.exe. ShrinkZip reads the archive layout itself, checks every file's CRC
itself, and alone decides what is safe to cut.

"Solid" archives compress files together; a group of files that depend on each
other is extracted in one go (it then needs that much free space at once).
"""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zlib

import shrinkzip as core
from shrinkzip import Abort, checkpoint, human, lp, say, warn

RAR4_SIG = b"Rar!\x1a\x07\x00"
RAR5_SIG = b"Rar!\x1a\x07\x01\x00"
STATE_SUFFIX = ".shrinkzip-unrar"          # GAME.part1.rar.shrinkzip-unrar
TMP_NAME = ".shrinkzip-rar-tmp"            # in the destination folder
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# --- finding the archive and its parts ------------------------------------------------

def is_rar(path):
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return False
    return head.startswith(RAR4_SIG) or head == RAR5_SIG


_PART = re.compile(r"^(.*\.part)(\d+)(\.rar)$", re.I)
_OLD = re.compile(r"^(.*)\.(rar|[r-z]\d\d)$", re.I)


def volume_paths(path):
    """Paths of every part of the set `path` belongs to, first part first
    (only the ones that exist; the reader checks nothing is missing)."""
    path = os.path.abspath(path)
    folder, name = os.path.split(path)
    m = _PART.match(name)
    if m:
        width, out, i = len(m.group(2)), [], 1
        while True:
            p = os.path.join(folder, f"{m.group(1)}{i:0{width}d}{m.group(3)}")
            if not os.path.exists(p):
                break
            out.append(p)
            i += 1
        return out or [path]
    m = _OLD.match(name)
    if m:                                   # old style: name.rar, name.r00, name.r01 ...
        base, out = m.group(1), []
        first = os.path.join(folder, base + ".rar")
        if os.path.exists(first):
            out.append(first)
            for i in range(900):
                p = os.path.join(folder, f"{base}.{chr(ord('r') + i // 100)}{i % 100:02d}")
                if not os.path.exists(p):
                    break
                out.append(p)
        return out or [path]
    return [path]


def canonical(path):
    """The first part of a RAR set (what jobs, locks and progress files are keyed
    on); any other path is returned unchanged."""
    path = os.path.abspath(path)
    if not path.lower().endswith(".rar") and not _OLD.match(os.path.basename(path)):
        return path
    vols = volume_paths(path)
    if len(vols) > 1 and is_rar(vols[0]):
        return vols[0]
    return path


# --- reading RAR headers --------------------------------------------------------------

def _vint(buf, pos):
    value = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise Abort("The RAR archive is damaged (bad header).")
        b = buf[pos]
        pos += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, pos
        shift += 7


def _plain_name(raw):
    """A RAR4 name without the unicode flag: UTF-8 if it is valid UTF-8 (archives
    made on Linux/Mac), otherwise the DOS code page WinRAR uses."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp437", "replace")


def _rar4_unicode(std, enc):
    """Decode RAR 2.9-4.x 'unicode' file names (stored next to an 8-bit name)."""
    out, pos = [], 0
    if not enc:
        return None
    high = enc[pos]
    pos += 1
    flags = bits = 0
    try:
        while pos < len(enc):
            if bits == 0:
                flags, bits = enc[pos], 8
                pos += 1
            bits -= 2
            kind = (flags >> bits) & 3
            if kind == 0:
                out.append(enc[pos])
                pos += 1
            elif kind == 1:
                out.append(enc[pos] + (high << 8))
                pos += 1
            elif kind == 2:
                out.append(enc[pos] | (enc[pos + 1] << 8))
                pos += 2
            else:
                n = enc[pos]
                pos += 1
                if n & 0x80:
                    corr = enc[pos]
                    pos += 1
                    for _ in range((n & 0x7F) + 2):
                        out.append(((std[len(out)] + corr) & 0xFF) + (high << 8))
                else:
                    for _ in range(n + 2):
                        out.append(std[len(out)])
    except IndexError:
        pass
    units = [c & 0xFFFF for c in out]            # UTF-16 code units (may be surrogate pairs)
    return struct.pack(f"<{len(units)}H", *units).decode("utf-16-le", "replace")


class _Collector:
    """Joins the parts of files that are split across volumes."""

    def __init__(self):
        self.entries = []
        self.open = None

    def part(self, vol, start, end, name, is_dir, size, crc, solid, before, after, flags,
             ds=0, dn=0):
        if before:
            e = self.open
            if e is None or e["n"] != name:
                raise Abort(f"'{name}' continues from a part that is missing or damaged.")
        else:
            if self.open is not None:
                raise Abort(f"'{self.open['n']}' is cut off: a part is missing or damaged.")
            e = {"n": name, "start": [vol, start], "dir": is_dir, "us": size, "crc": None,
                 "solid": solid, "parts": [], **flags}
            self.entries.append(e)
        e["end"] = [vol, end]
        e["parts"].append([vol, ds, dn])        # where this file's data sits in this part
        if after:
            self.open = e
        else:
            self.open = None
            e["crc"] = crc            # the last part holds the whole file's CRC


def _read_rar5(f, size, vol, col):
    info = {"volume": False, "volno": 0, "solid": False, "more": False, "end": None}
    pos = len(RAR5_SIG)
    while pos < size:
        f.seek(pos)
        head = f.read(7)
        if len(head) < 5:
            break
        crc = struct.unpack("<I", head[:4])[0]
        hsize, p = _vint(head, 4)
        f.seek(pos + 4)
        raw = f.read(p - 4 + hsize)
        if len(raw) < p - 4 + hsize or zlib.crc32(raw) != crc:
            raise Abort(f"The RAR archive is damaged (bad header at byte {pos}).")
        q = p - 4
        htype, q = _vint(raw, q)
        hflags, q = _vint(raw, q)
        extra = data = 0
        if hflags & 0x01:
            extra, q = _vint(raw, q)
        if hflags & 0x02:
            data, q = _vint(raw, q)
        end = pos + 4 + len(raw) + data
        if end > size:
            raise Abort("The RAR archive is cut off - it may not have finished downloading.")
        if htype == 1:                                  # main archive header
            aflags, q = _vint(raw, q)
            info["volume"] = bool(aflags & 0x01)
            info["solid"] = bool(aflags & 0x04)
            if aflags & 0x02:
                info["volno"], q = _vint(raw, q)
        elif htype == 4:
            raise Abort("This RAR is password-protected (even its file names are "
                        "encrypted). Password-protected archives are not supported.")
        elif htype == 2:                                # file
            fflags, q = _vint(raw, q)
            usize, q = _vint(raw, q)
            _, q = _vint(raw, q)                        # attributes
            if fflags & 0x02:
                q += 4                                  # mtime
            dcrc = None
            if fflags & 0x04:
                dcrc = struct.unpack("<I", raw[q:q + 4])[0]
                q += 4
            comp, q = _vint(raw, q)
            _, q = _vint(raw, q)                        # host OS
            nlen, q = _vint(raw, q)
            name = raw[q:q + nlen].decode("utf-8", "replace")
            flags = {"enc": False, "blake": False, "link": False,
                     "unknown_size": bool(fflags & 0x08), "method": (comp >> 7) & 7,
                     "old_version": False, "mask": name, "ref": None}
            xa, xend = len(raw) - extra, len(raw)
            while xa < xend:                            # extra records
                rsize, r = _vint(raw, xa)
                rtype, r2 = _vint(raw, r)
                if rtype == 1:
                    flags["enc"] = True
                elif rtype == 2:
                    flags["blake"] = True
                elif rtype == 4:
                    flags["old_version"] = True         # an older stored version
                elif rtype == 5:                        # redirection
                    kind, r3 = _vint(raw, r2)
                    _, r3 = _vint(raw, r3)              # flags
                    tl, r3 = _vint(raw, r3)
                    target = raw[r3:r3 + tl].decode("utf-8", "replace")
                    if kind in (4, 5):                  # hard link / identical-file copy:
                        flags["ref"] = {"kind": kind, "target": target}   # made at the end
                    else:
                        flags["link"] = True            # symlink / junction: skipped
                xa = r + rsize
            col.part(vol, pos, end, name, bool(fflags & 0x01), usize, dcrc,
                     bool(comp & 0x40), bool(hflags & 0x08), bool(hflags & 0x10), flags,
                     ds=pos + 4 + len(raw), dn=data)
        elif htype == 5:                                # end of archive
            eflags, q = _vint(raw, q)
            info["more"] = bool(eflags & 0x01)
            info["end"] = pos
            break
        pos = end
    return info


def _read_rar4(f, size, vol, col):
    info = {"volume": False, "volno": None, "solid": False, "more": False, "end": None,
            "first": False}
    pos = len(RAR4_SIG)
    while pos + 7 <= size:
        f.seek(pos)
        head = f.read(7)
        hcrc, htype, hflags, hsize = struct.unpack("<HBHH", head)
        if hsize < 7:
            raise Abort(f"The RAR archive is damaged (bad header at byte {pos}).")
        f.seek(pos)
        raw = f.read(hsize)
        if len(raw) < hsize:
            raise Abort("The RAR archive is cut off (it may not have finished downloading).")
        if htype in (0x73, 0x74) and zlib.crc32(raw[2:]) & 0xFFFF != hcrc:
            # RAR 1.5-2.x leave an embedded comment out of the header checksum
            if htype == 0x73:
                short = raw[2:13]
            else:
                short = raw[2:32 + struct.unpack("<H", raw[26:28])[0]] if hsize >= 32 else b""
            if zlib.crc32(short) & 0xFFFF != hcrc:
                raise Abort(f"The RAR archive is damaged (bad header at byte {pos}).")
        add = struct.unpack("<I", raw[7:11])[0] if hflags & 0x8000 and hsize >= 11 else 0
        end = pos + hsize + add
        if htype == 0x74 and hflags & 0x0100 and hsize >= 40:     # large file: 64-bit size
            end += struct.unpack("<I", raw[32:36])[0] << 32
        if end > size:
            raise Abort("The RAR archive is cut off - it may not have finished downloading.")
        if htype == 0x73:                               # main header
            if hflags & 0x0080:
                raise Abort("This RAR is password-protected (even its file names are "
                            "encrypted). Password-protected archives are not supported.")
            info["volume"] = bool(hflags & 0x0001)
            info["solid"] = bool(hflags & 0x0008)
            info["first"] = bool(hflags & 0x0100)
        elif htype == 0x74:                             # file
            psize, usize, _host, fcrc, _t, _ver, method, nsize, _attr = \
                struct.unpack("<IIBIIBBHI", raw[7:32])
            q = 32
            if hflags & 0x0100:
                hp, hu = struct.unpack("<II", raw[32:40])
                psize |= hp << 32
                usize |= hu << 32
                q = 40
            nraw = raw[q:q + nsize]
            # what to give UnRAR to select this file: it reads plain (non-unicode)
            # names byte by byte, so any non-ASCII byte becomes a '?' wildcard
            mask = None if hflags & 0x0200 else \
                "".join(chr(b) if b < 128 else "?" for b in nraw)
            if hflags & 0x0200:
                zero = nraw.find(b"\0")
                if zero < 0:
                    name = nraw.decode("utf-8", "replace")
                else:
                    name = _rar4_unicode(nraw[:zero], nraw[zero + 1:]) or \
                        _plain_name(nraw[:zero])
            else:
                name = _plain_name(nraw)
            end = pos + hsize + psize
            unix_link = _host == 3 and (_attr & 0o170000) == 0o120000
            flags = {"enc": bool(hflags & 0x04), "blake": False, "link": unix_link,
                     "unknown_size": False, "method": method - 0x30,
                     "old_version": bool(hflags & 0x0800), "mask": mask or name,
                     "ref": None}
            col.part(vol, pos, end, name, (hflags & 0xE0) == 0xE0, usize, fcrc,
                     bool(hflags & 0x10), bool(hflags & 0x01), bool(hflags & 0x02), flags,
                     ds=pos + hsize, dn=psize)
        elif htype == 0x7B:                             # end of archive
            info["more"] = bool(hflags & 0x0001)
            info["end"] = pos
            break
        pos = end
    return info


def read_archive(path):
    """(volumes, entries, solid, version) for the RAR set that `path` belongs to."""
    paths = volume_paths(path)
    col, volumes, solid, version = _Collector(), [], False, None
    for i, p in enumerate(paths):
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            sig = f.read(8)
            if sig == RAR5_SIG:
                v, info = 5, _read_rar5(f, size, i, col)
            elif sig.startswith(RAR4_SIG):
                v, info = 4, _read_rar4(f, size, i, col)
            else:
                raise Abort(f"'{os.path.basename(p)}' is not a RAR archive.")
        if version is None:
            version = v
        elif v != version:
            raise Abort("The parts of this archive do not belong together.")
        solid = solid or info["solid"]
        volumes.append({"path": p, "size": size})
        if i == 0 and len(paths) > 1 and not info["volume"]:
            paths = paths[:1]                   # a single archive that only looks split
            break
        if not info["more"]:
            if i + 1 < len(paths):
                paths = paths[:i + 1]           # stray extra files with similar names
            break
    else:
        if paths and info["more"]:
            nxt = len(volumes) + 1
            raise Abort(f"Part {nxt} of this archive is missing. Put all parts in the "
                        f"same folder and try again.")
    if col.open is not None:
        raise Abort(f"'{col.open['n']}' is cut off: a part of the archive is missing.")
    return volumes[:len(paths)], col.entries, solid, version


# --- the extractor (WinRAR's UnRAR.exe) -----------------------------------------------

def find_unrar():
    here = os.path.dirname(os.path.abspath(sys.executable or ""))
    cands = [os.path.join(here, "UnRAR.exe"),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "UnRAR.exe"),
             shutil.which("UnRAR") or "", shutil.which("unrar") or ""]
    for env in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            cands.append(os.path.join(base, "WinRAR", "UnRAR.exe"))
    try:
        import winreg
        for key in (r"SOFTWARE\WinRAR", r"SOFTWARE\WOW6432Node\WinRAR"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                    for val in ("exe64", "exe32"):
                        try:
                            exe = winreg.QueryValueEx(k, val)[0]
                            cands.append(os.path.join(os.path.dirname(exe), "UnRAR.exe"))
                        except OSError:
                            pass
            except OSError:
                pass
    except ImportError:
        pass
    for c in cands:
        if c and os.path.isfile(c):
            return c
    raise Abort("Opening .rar files needs WinRAR's UnRAR.exe, which was not found. Install "
                "WinRAR (www.win-rar.com), or put UnRAR.exe (free from www.rarlab.com) next "
                "to ShrinkZip.")


def end_block(version):
    """A minimal, valid 'end of archive' block."""
    if version == 5:
        body = b"\x03\x05\x04\x00"                     # size 3, type 5, flags 4, end flags 0
        return struct.pack("<I", zlib.crc32(body)) + body
    body = b"\x7b\x00\x40\x07\x00"                     # type 0x7b, flags 0x4000, size 7
    return struct.pack("<H", zlib.crc32(body) & 0xFFFF) + body


# --- planning ---------------------------------------------------------------------------

BATCH_BYTES = 512 << 20
_TEST_FILES = int(os.environ.get("SHRINKZIP_TEST_BATCH_FILES", "0") or 0)   # tests only
BATCH_FILES = _TEST_FILES or 2000


def _has_data(e):
    return not e["dir"] and not e["skip"] and not e["ref"]


def make_units(entries, solid, budget=None):
    """Split the archive into contiguous ranges ('units'); each is extracted with
    one UnRAR run and then cut away. Any boundary is safe, because everything
    before a unit always stays in the archive, so units are sized for speed:
      - normal RAR: batches of up to 512 MB / 2000 files (few UnRAR runs, little
        extra space needed);
      - solid RAR: as big as `budget` allows. Each extra unit inside a solid group
        makes UnRAR decompress that group's earlier files again."""
    order = sorted(range(len(entries)), key=lambda i: tuple(entries[i]["start"]))
    limit_bytes = (budget or float("inf")) if solid else BATCH_BYTES
    limit_files = _TEST_FILES or (float("inf") if solid else BATCH_FILES)
    units, cur, nbytes, nfiles, cur_stream = [], None, 0, 0, False
    for i in order:
        e = entries[i]
        size = e["us"] if _has_data(e) else 0
        stream = bool(e.get("stream"))           # a huge file gets a unit of its own
        if cur is None or stream or cur_stream or (
                _has_data(e) and nfiles and
                (nbytes + size > limit_bytes or nfiles >= limit_files)):
            cur = {"start": list(e["start"]), "idx": []}
            units.append(cur)
            nbytes = nfiles = 0
            cur_stream = stream
        cur["idx"].append(i)
        if _has_data(e):
            nbytes += size
            nfiles += 1
    return units


def solid_rereads(entries, units):
    """For a solid archive: (bytes UnRAR decompresses in total, bytes of data).
    A unit that starts inside a solid group first re-decompresses the group's
    earlier files. Marks such units with 'reread'."""
    prefix, before = {}, 0
    for i in sorted(range(len(entries)), key=lambda i: tuple(entries[i]["start"])):
        e = entries[i]
        if e["dir"] or e["ref"] or e["us"] == 0:
            continue
        if not e["solid"]:
            before = 0                          # a new solid group starts here
        prefix[i] = before
        before += e["us"]
    work = data = 0
    for u in units:
        stream = [i for i in u["idx"] if i in prefix]
        own = sum(entries[i]["us"] for i in stream)
        extra = prefix[stream[0]] if stream else 0
        u["reread"] = extra
        work += extra + own
        data += own
    return work, data


def _data_size(e):
    return sum(p[2] for p in e["parts"])


def stream_lag(e):
    """Worst extra space while a huge file streams, beyond its own growth."""
    if e["stream"] == "copy":                 # checkpoints free what was copied
        return core._stream_checkpoint(e["us"])
    # one-go: output written while UnRAR reads one part, before that part is freed
    ratio = max(1.0, e["us"] / max(_data_size(e), 1))
    return int(max(p[2] for p in e["parts"]) * ratio) + (core._TEST_CKPT or (64 << 20))


def plan_unrar(path, dest, keep, into, allow_oneway=False):
    volumes, entries, solid, version = read_archive(path)
    for e in entries:
        if e["enc"]:
            raise Abort(f"'{e['n']}' is password-protected. Password-protected archives are "
                        f"not supported.")
        if e["unknown_size"]:
            raise Abort(f"'{e['n']}' has no recorded size; this archive is not supported.")
        if not e["dir"] and not e["link"] and not e["ref"] and e["crc"] is None:
            raise Abort(f"'{e['n']}' has no CRC32 checksum (it uses BLAKE2), so it can't be "
                        f"verified before cutting. This archive is not supported.")
        if any(c in e["n"] for c in "*?"):
            raise Abort(f"'{e['n']}' has a name UnRAR can't select. Not supported.")
        parts = core.safe_parts(e["n"])
        e["p"] = "/".join(parts)
        e["skip"] = not parts or e["link"] or e.get("old_version", False)
        if e["link"]:
            warn(f"skipping link '{e['n']}' (links are not extracted)")

    # same name twice: the later one wins; file vs folder clash: refuse
    key = (lambda p: p.casefold()) if os.name == "nt" else (lambda p: p)
    owner = {}
    for i, e in enumerate(entries):
        if e["skip"] or e["dir"]:
            continue
        if key(e["p"]) in owner:
            entries[owner[key(e["p"])]]["skip"] = True
        owner[key(e["p"])] = i
    folders = set()
    for e in entries:
        if not e["skip"]:
            ps = e["p"].split("/")
            for j in range(1, len(ps) + (1 if e["dir"] else 0)):
                folders.add(key("/".join(ps[:j])))
    for e in entries:
        if not e["skip"] and not e["dir"] and key(e["p"]) in folders:
            raise Abort(f"'{e['p']}' is both a file and a folder in this archive.")

    first = volumes[0]["path"]
    if dest is None:
        base = re.sub(r"\.part\d+$", "", os.path.splitext(os.path.basename(first))[0], flags=re.I)
        dest = core.default_dest(os.path.join(os.path.dirname(first), base + ".rar"),
                                 entries, into)
    free, dest_dev = core.volume_info(dest)
    same = os.stat(first).st_dev == dest_dev
    total = sum(v["size"] for v in volumes)
    margin = 32 << 20

    def remaining(start):
        v, o = start
        return sum(x["size"] for x in volumes[:v]) + o

    # Huge files: stored ones are copied in pieces by ShrinkZip itself (crash-safe);
    # compressed ones in a split RAR *could* have finished parts freed while UnRAR
    # unpacks them in one go (needs the user's OK, see below).
    fs_name, can_punch = core.volume_kind(first)
    big_whole = None
    for e in entries:
        e.pop("stream", None)
        if not _has_data(e) or e["us"] < core.STREAM_MIN:
            continue
        why = None
        if keep:
            why = "the archive is being kept"
        elif not same:
            why = "the archive is on another drive"
        elif not can_punch:
            why = f"the drive is {fs_name or 'not NTFS'} (pieces need NTFS)"
        elif e["method"] == 0:
            e["stream"] = "copy"
            continue
        else:
            spans = len({p[0] for p in e["parts"]}) > 1
            e["oneway_ok"] = spans and not solid
            why = ("it is compressed and only UnRAR can unpack it, in one go" +
                   ("" if len(volumes) > 1 else " (inside a single .rar file)"))
        if big_whole is None or e["us"] > big_whole[1]:
            big_whole = (e["p"], e["us"], why)

    def replay(units):
        """Worst-case extra space at any moment, replaying the job from the end."""
        written, peak, left, biggest = 0, 0, total, 0
        for u in reversed(units):
            data = [entries[i] for i in u["idx"] if _has_data(entries[i])]
            size = sum(e["us"] + 4096 for e in data)
            freed = (total - left) if (same and not keep) else 0
            if len(data) == 1 and data[0].get("stream"):
                e = data[0]
                peak = max(peak, written - freed + max(0, e["us"] - _data_size(e))
                           + stream_lag(e) + 4096)
            else:
                biggest = max(biggest, size)
                peak = max(peak, written + size - freed)
            written += size
            left = remaining(u["start"])
        copies = sum(e["us"] for e in entries if e["ref"] and e["ref"]["kind"] == 5
                     and not e["skip"])           # identical-file copies are made at the end
        peak = max(peak, written + copies - ((total - left) if (same and not keep) else 0))
        return peak + margin, biggest

    files = [e for e in entries if not e["skip"] and not e["dir"]]
    largest = max((e["us"] for e in files), default=0)
    units = make_units(entries, solid)            # solid: everything in one go (fastest)
    peak, biggest_unit = replay(units)
    oneway, oneway_possible = [], False
    cands = [e for e in entries if e.get("oneway_ok")]
    if peak > free and cands:
        # Only way to fit: free each finished part while UnRAR unpacks a huge file.
        for e in cands:
            e["stream"] = "oneway"
        units2 = make_units(entries, solid)
        peak2, biggest2 = replay(units2)
        if peak2 <= free and allow_oneway:
            units, peak, biggest_unit = units2, peak2, biggest2
            oneway = [(e["p"], e["us"]) for e in cands]
        else:
            oneway_possible = peak2 <= free
            for e in cands:
                e.pop("stream", None)
    if solid and same and not keep and peak > free:
        # doesn't fit in one go: use the biggest pieces that do fit
        budget = max(largest, free - (64 << 20))
        while True:
            units = make_units(entries, solid, budget)
            peak, biggest_unit = replay(units)
            if peak <= free or budget <= largest:
                break
            budget = max(largest, int(budget * 0.85))
    work, data = solid_rereads(entries, units) if solid else (0, 0)
    info = {"size": total, "parts": len(volumes), "files": len(files),
            "total": sum(e["us"] for e in files), "biggest": largest,
            "biggest_unit": biggest_unit, "solid": solid,
            "pieces": len(units), "slowdown": (work / data) if data else 1.0,
            "peak": peak, "free": free, "same_volume": same,
            "room": free + (total if (same and not keep) else 0),
            "big_whole": None if oneway else big_whole,
            "streamed": [(e["p"], e["us"]) for e in entries if e.get("stream") == "copy"],
            "oneway": oneway, "oneway_possible": oneway_possible}
    state = {"tool": "shrinkzip", "format": "rar", "version": 1, "rar": version,
             "volumes": volumes, "dest": dest, "keep": keep, "entries": entries,
             "units": units}
    return state, info


# --- running ----------------------------------------------------------------------------

def _progress_path(spath):
    return spath + ".progress"


def _read_frontier(spath, state):
    try:
        with open(_progress_path(spath), encoding="utf-8") as fh:
            fr = json.load(fh)
        return [int(fr[0]), int(fr[1])]
    except (OSError, ValueError, IndexError, TypeError):
        last = len(state["volumes"]) - 1
        return [last, state["volumes"][last]["size"]]


def _enforce(state, frontier):
    """Make the parts match the frontier: delete later parts, cut the last one.
    Idempotent, so it is safe to repeat after a crash."""
    v, o = frontier
    vols = state["volumes"]
    for later in reversed(vols[v + 1:]):
        try:
            os.remove(later["path"])
        except FileNotFoundError:
            pass
    for x in vols[:v]:
        if not os.path.exists(x["path"]) or os.path.getsize(x["path"]) != x["size"]:
            raise Abort(f"'{os.path.basename(x['path'])}' changed or went missing since the "
                        f"job started; cannot continue safely.")
    p = vols[v]["path"]
    if not os.path.exists(p) or os.path.getsize(p) < o:
        raise Abort(f"'{os.path.basename(p)}' changed or went missing since the job started; "
                    f"cannot continue safely.")
    if os.path.getsize(p) > o:
        with open(p, "r+b") as f:
            f.truncate(o)
            core.fsync(f)


def _drop_locators(state):
    """RAR5 main headers may hold a 'locator' pointing at an index near the END of
    the archive. Once the end is cut away it would point at nothing, so switch it
    off (flag byte -> 0, header CRC recomputed; same size). Safe to repeat."""
    if state["rar"] != 5:
        return
    for x in state["volumes"]:
        p = x["path"]
        if not os.path.exists(p):
            continue
        with open(p, "r+b") as f:
            head = f.read(16)
            if head[:8] != RAR5_SIG:
                continue
            hs, q = _vint(head, 12)
            f.seek(0)
            head = f.read(q + hs)
            hdr_end = q + hs
            ht, q = _vint(head, q)
            hf, q = _vint(head, q)
            if ht != 1 or not hf & 0x01:
                continue
            ex, q = _vint(head, q)
            xa, changed = hdr_end - ex, False
            while xa < hdr_end:
                rsize, r = _vint(head, xa)
                rtype, r2 = _vint(head, r)
                if rtype == 1 and head[r2] != 0:        # locator flags -> none
                    f.seek(r2)
                    f.write(b"\x00")
                    changed = True
                xa = r + rsize
            f.seek(12)
            body = f.read(hdr_end - 12)
            crc = struct.pack("<I", zlib.crc32(body))
            if changed or head[8:12] != crc:
                f.seek(8)
                f.write(crc)
                core.fsync(f)


def _seal(state, frontier):
    """Give a cut archive a proper end, so UnRAR (and WinRAR) see a valid archive."""
    v, o = frontier
    p = state["volumes"][v]["path"]
    if o != state["volumes"][v]["size"] and os.path.getsize(p) == o:
        with open(p, "r+b") as f:
            f.seek(o)
            f.write(end_block(state["rar"]))
            core.fsync(f)


def _dir_size(folder):
    total = 0
    for dp, _, fns in os.walk(folder):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return total


def _find_output(tmp, name):
    raw = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".", "..")]
    for parts in (raw, core.safe_parts(name)):
        p = os.path.join(tmp, *parts)
        if os.path.isfile(lp(p)):
            return p
    return None


def _crc_of(path):
    crc = 0
    with open(lp(path), "rb") as f:
        while True:
            buf = f.read(core.READ_CHUNK)
            if not buf:
                return crc
            crc = zlib.crc32(buf, crc)


def _match_by_content(tmp, e, claimed):
    """Find e's output among UnRAR's files by size and CRC (names can differ when
    UnRAR reads an old archive's name with another code page)."""
    for dp, _, fns in os.walk(tmp):
        for fn in fns:
            p = os.path.join(dp, fn)
            if core.norm(p) in claimed:
                continue
            try:
                if os.path.getsize(lp(p)) == e["us"] and _crc_of(p) == e["crc"]:
                    return p
            except OSError:
                pass
    return None


def _verify_and_flush(path, e):
    """Check size + CRC, then flush the file to disk (UnRAR may have made it
    read-only; flushing needs write access, so lift that for a moment)."""
    if os.path.getsize(lp(path)) != e["us"] or _crc_of(path) != e["crc"]:
        return False
    mode = os.stat(lp(path)).st_mode
    readonly = not os.access(lp(path), os.W_OK)
    if readonly:
        os.chmod(lp(path), mode | 0o200)
    try:
        with open(lp(path), "r+b") as f:
            os.fsync(f.fileno())
    finally:
        if readonly:
            os.chmod(lp(path), mode)
    return True


def _punch_part(state, e, k, upto=None):
    """Free the data of file e that lies in part k (all of it, or its first `upto`
    bytes). The part file keeps its size; only the space is given back."""
    for v, ds, dn in e["parts"]:
        if v == k and dn:
            with open(lp(state["volumes"][k]["path"]), "r+b") as f:
                core.punch_hole(f, ds, ds + (dn if upto is None else min(upto, dn)))


def stream_copy(state, e, prog, spath):
    """A huge STORED file: its bytes in the archive are the file's bytes, so copy
    them ourselves in pieces, freeing what was copied after every checkpoint.
    Crash-safe and resumable, like the zip version."""
    sp = spath + ".stream"
    target = os.path.join(state["dest"], *e["p"].split("/"))
    parent = os.path.dirname(target)
    os.makedirs(lp(parent), exist_ok=True)
    part = os.path.join(parent, core.PART_NAME)
    try:
        with open(sp, encoding="utf-8") as fh:
            st = json.load(fh)
        if st.get("key") != e["start"]:
            st = None
    except (OSError, ValueError):
        st = None
    if st and st["out"] == e["us"] and not os.path.exists(lp(part)) \
            and os.path.isfile(lp(target)) and os.path.getsize(lp(target)) == e["us"]:
        return                                   # finished just before a crash
    pos, crc = (st["out"], st["crc"]) if st else (0, 0)
    if pos == 0:
        open(lp(part), "wb").close()
    elif not os.path.exists(lp(part)) or os.path.getsize(lp(part)) < pos:
        raise Abort(f"The half-extracted '{e['p']}' went missing; cannot continue safely.")
    ckpt = core._stream_checkpoint(e["us"])
    with open(lp(part), "r+b") as out:
        out.truncate(pos)
        out.seek(pos)
        nxt, base = pos + ckpt, 0
        for v, ds, dn in e["parts"]:
            if pos >= base + dn:
                base += dn
                continue
            with open(lp(state["volumes"][v]["path"]), "rb") as src:
                off = pos - base
                while off < dn:
                    src.seek(ds + off)
                    buf = src.read(min(core.READ_CHUNK, dn - off))
                    if not buf:
                        raise Abort(f"'{e['p']}' ended early; the archive is damaged.")
                    out.write(buf)
                    crc = zlib.crc32(buf, crc)
                    pos += len(buf)
                    off += len(buf)
                    prog.add(len(buf))
                    if pos >= nxt or pos == e["us"]:
                        core.fsync(out)                              # 1. output durable
                        checkpoint()
                        core.write_atomic(sp, json.dumps({"key": e["start"], "out": pos,
                                                          "crc": crc}))   # 2. progress
                        checkpoint()
                        done = 0                                     # 3. free what's copied
                        for v2, _, dn2 in e["parts"]:
                            _punch_part(state, e, v2, min(dn2, max(0, pos - done)))
                            done += dn2
                            if done >= pos:
                                break
                        prog.note = f"freed so far: {human(pos)} of this file's data"
                        checkpoint()
                        nxt = pos + ckpt
            base += dn
    if pos != e["us"] or crc != e["crc"]:
        raise Abort(f"'{e['p']}' is damaged inside the archive (its CRC doesn't match). "
                    f"The archive itself is broken (for example a bad download).")
    core.replace_file(lp(part), lp(target))
    core.fsync_dir(parent)
    prog.done += 1


_JOB = None


def _tie_to_us(proc):
    """Make Windows end UnRAR if ShrinkZip itself ends (crash, closed, killed), so an
    orphaned UnRAR can never keep writing after a restart."""
    global _JOB
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        if _JOB is None:
            class Basic(ctypes.Structure):
                _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("c", ctypes.c_size_t),
                            ("d", ctypes.c_size_t), ("e", wintypes.DWORD),
                            ("f", ctypes.c_size_t), ("g", wintypes.DWORD),
                            ("h", wintypes.DWORD)]

            class Extended(ctypes.Structure):
                _fields_ = [("basic", Basic), ("io", ctypes.c_ulonglong * 6),
                            ("i", ctypes.c_size_t), ("j", ctypes.c_size_t),
                            ("k", ctypes.c_size_t), ("l", ctypes.c_size_t)]
            info = Extended()
            info.basic.LimitFlags = 0x2000            # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            job = k32.CreateJobObjectW(None, None)
            if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info),
                                                          ctypes.sizeof(info)):
                return
            _JOB = job
        k32.AssignProcessToJobObject(_JOB, int(proc._handle))
    except Exception:
        pass


def _critical(on):
    """Tell the UI that Pause/close must wait (a file is being unpacked in one go)."""
    getattr(core.ui, "critical", lambda _on: None)(on)


def extract_unit(unrar, state, unit, prog, spath):
    entries, dest = state["entries"], state["dest"]
    todo = [entries[i] for i in unit["idx"]
            if not entries[i]["dir"] and not entries[i]["skip"] and not entries[i]["ref"]]
    for i in unit["idx"]:
        e = entries[i]
        if e["dir"] and not e["skip"]:
            os.makedirs(lp(os.path.join(dest, *e["p"].split("/"))), exist_ok=True)
    if not todo:
        return
    if len(todo) == 1 and todo[0].get("stream") == "copy":
        stream_copy(state, todo[0], prog, spath)
        return
    # 'one go' mode: UnRAR unpacks a huge compressed file of a split RAR; every part
    # it has finished is freed. Can't be paused or resumed half-way (see plan).
    oneway = todo[0] if len(todo) == 1 and todo[0].get("stream") == "oneway" else None
    marker = spath + ".oneway"
    tmp = os.path.join(dest, TMP_NAME)
    shutil.rmtree(lp(tmp), ignore_errors=True)
    os.makedirs(lp(tmp))
    listfile = os.path.join(dest, TMP_NAME + ".list")
    logfile = os.path.join(dest, TMP_NAME + ".log")
    with open(listfile, "w", encoding="utf-8") as fh:
        for e in todo:
            fh.write(e.get("mask", e["n"]).replace("/", "\\") + "\n")
    cmd = [unrar, "x", "-y", "-o+", "-p-", "-idcp" if oneway else "-idq", "-c-", "-scfl",
           state["volumes"][0]["path"], "@" + listfile, tmp + os.sep]
    expect = sum(e["us"] for e in todo)
    done_before = prog.bytes
    punched = set()
    if oneway:
        core.write_atomic(marker, json.dumps({"key": unit["start"], "punched": False}))
        _critical(True)
    try:
        with open(logfile, "wb") as log:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if oneway else log,
                                    stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
            _tie_to_us(proc)
            lines = []
            if oneway:                           # read UnRAR's "Extracting from <part>"
                import threading

                def reader():
                    for raw in iter(proc.stdout.readline, b""):
                        log.write(raw)
                        lines.append(raw.decode("utf-8", "replace").strip())
                reader_thread = threading.Thread(target=reader, daemon=True)
                reader_thread.start()
                names = {os.path.basename(x["path"]).lower(): k
                         for k, x in enumerate(state["volumes"])}
                first_part = oneway["parts"][0][0]
                last_shown = 0.0
            try:
                while proc.poll() is None:
                    time.sleep(0.25)
                    got = min(_dir_size(tmp), expect)
                    prog.bytes = done_before + got
                    if not oneway:
                        prog.show()              # raises Stopped on Pause
                        continue
                    for line in lines[:]:
                        lines.remove(line)
                        if not line.startswith("Extracting from"):
                            continue
                        j = names.get(os.path.basename(line[len("Extracting from"):]
                                                       .strip()).lower())
                        if j is None:
                            continue
                        for k in range(first_part, j):   # UnRAR has moved past these
                            if k in punched:
                                continue
                            if not punched:
                                core.write_atomic(marker, json.dumps(
                                    {"key": unit["start"], "punched": True}))
                            _punch_part(state, oneway, k)
                            punched.add(k)
                            checkpoint()
                    if time.monotonic() - last_shown > core.ui.progress_interval:
                        prog.note = (f"one go: can't be paused until this file is done "
                                     f"({len(punched)} part(s) freed)")
                        core.ui.progress(prog)
                        last_shown = time.monotonic()
                proc.wait()
                if oneway:
                    reader_thread.join(10)
            except BaseException:
                proc.kill()
                proc.wait()
                raise
        prog.bytes = done_before + expect
        outputs, claimed = {}, set()
        for e in todo:
            out = _find_output(tmp, e["n"])
            if out is not None and (core.norm(out) in claimed
                                    or os.path.getsize(lp(out)) != e["us"]):
                out = None
            if out is None:                        # UnRAR spelled the name differently
                out = _match_by_content(tmp, e, claimed)
            if out is not None:
                claimed.add(core.norm(out))
            outputs[id(e)] = out
            if out is None or not _verify_and_flush(out, e):
                with open(logfile, "rb") as fh:
                    msg = fh.read().decode("utf-8", "replace").strip()
                if punched:
                    raise Abort(f"'{e['n']}' did not come out correctly (UnRAR exit code "
                                f"{proc.returncode}){': ' + msg[-500:] if msg else ''}. "
                                f"Parts of it were already freed, so it can't be redone; "
                                f"the rest of the archive is still fine.")
                raise Abort(f"'{e['n']}' did not come out correctly (UnRAR exit code "
                            f"{proc.returncode}){': ' + msg[-500:] if msg else ''}. The "
                            f"archive may be damaged. Stopped before cutting anything for "
                            f"this file.")
        for e in todo:                           # all verified: move into place
            target = os.path.join(dest, *e["p"].split("/"))
            os.makedirs(lp(os.path.dirname(target)), exist_ok=True)
            core.replace_file(lp(outputs[id(e)]), lp(target))
            core.fsync_dir(os.path.dirname(target))
            prog.done += 1
    finally:
        if oneway:
            _critical(False)
        shutil.rmtree(lp(tmp), ignore_errors=True)
        for p in (listfile, logfile):
            try:
                os.remove(p)
            except OSError:
                pass


def _make_references(state):
    """Hard links and 'identical file' copies hold no data of their own; they point
    at an earlier file. Since files come out last-first, make them at the end from
    the (already verified) file they point at. Safe to repeat."""
    entries, dest = state["entries"], state["dest"]
    by_name = {e["n"].replace("\\", "/"): e for e in entries
               if not e["dir"] and not e["ref"] and not e["skip"]}
    for e in entries:
        if not e["ref"] or e["skip"]:
            continue
        src = by_name.get(e["ref"]["target"].replace("\\", "/").lstrip("/"))
        target = os.path.join(dest, *e["p"].split("/"))
        source = os.path.join(dest, *src["p"].split("/")) if src else None
        if source is None or not os.path.isfile(lp(source)):
            warn(f"'{e['n']}' is a copy of '{e['ref']['target']}', which was not extracted; "
                 f"skipped")
            continue
        os.makedirs(lp(os.path.dirname(target)), exist_ok=True)
        if e["ref"]["kind"] == 4:                    # hard link
            try:
                if os.path.lexists(lp(target)):
                    core.remove_file(lp(target))
                os.link(lp(source), lp(target))
                continue
            except OSError:
                pass                                 # e.g. FAT/exFAT: make a copy instead
        part = os.path.join(os.path.dirname(target), core.PART_NAME)
        shutil.copyfile(lp(source), lp(part))
        with open(lp(part), "r+b") as f:
            os.fsync(f.fileno())
        core.replace_file(lp(part), lp(target))


def run_unrar(spath, state):
    keep = state["keep"]
    first = state["volumes"][0]["path"]
    if not os.path.exists(first):
        if keep:
            raise Abort(f"The archive '{first}' is missing.")
        _cleanup(spath)
        say("Nothing left to do: the job had already finished.")
        return
    unrar = find_unrar()
    _after_oneway_crash(spath, state)
    frontier = _read_frontier(spath, state)
    if not keep:
        _drop_locators(state)
        _enforce(state, frontier)
    units = [u for u in state["units"] if tuple(u["start"]) < tuple(frontier)]
    entries = state["entries"]
    prog = core.Progress(sum(entries[i]["us"] for u in units for i in u["idx"]
                             if not entries[i]["dir"] and not entries[i]["skip"]),
                         sum(1 for u in units for i in u["idx"]
                             if not entries[i]["dir"] and not entries[i]["skip"]))
    os.makedirs(lp(state["dest"]), exist_ok=True)

    def left(fr):
        v, o = fr
        return sum(x["size"] for x in state["volumes"][:v]) + o

    for u in reversed(units):
        prog.note = f"archive left: {human(left(frontier))}" if not keep else ""
        if u.get("reread"):
            prog.note = (prog.note + "  " if prog.note else "") + \
                f"(solid: UnRAR first re-reads {human(u['reread'])} of earlier data)"
        if not keep:
            _seal(state, frontier)               # a valid archive for UnRAR
        prog.show(entries[u["idx"][0]]["p"] or entries[u["idx"][0]]["n"])
        extract_unit(unrar, state, u, prog, spath)
        checkpoint()
        frontier = list(u["start"])
        core.write_atomic(_progress_path(spath), json.dumps(frontier))
        checkpoint()
        if not keep:
            _enforce(state, frontier)            # give the space back
            checkpoint()
        for p in (spath + ".stream", spath + ".oneway"):   # that unit's resume data
            if os.path.exists(p):
                os.remove(p)
    prog.note = ""
    prog.finish()
    _make_references(state)
    checkpoint()
    if not keep:
        for x in reversed(state["volumes"]):
            try:
                os.remove(x["path"])
            except FileNotFoundError:
                pass
        checkpoint()
    lost = _read_lost(spath)
    _cleanup(spath)
    return lost


def _read_lost(spath):
    try:
        with open(spath + ".lost", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def _after_oneway_crash(spath, state):
    """The job stopped while a huge file was being unpacked 'in one go'. If parts
    of its data were already freed it can't be redone: note it as lost and go on
    with the rest. (If it actually finished, keep it.)"""
    marker = spath + ".oneway"
    if not os.path.exists(marker):
        return
    try:
        with open(marker, encoding="utf-8") as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        m = {}
    if m.get("punched"):
        unit = next((u for u in state["units"] if u["start"] == m.get("key")), None)
        if unit is not None:
            e = next(state["entries"][i] for i in unit["idx"]
                     if _has_data(state["entries"][i]))
            target = os.path.join(state["dest"], *e["p"].split("/"))
            done = (os.path.isfile(lp(target)) and os.path.getsize(lp(target)) == e["us"]
                    and _crc_of(target) == e["crc"])
            if not done:
                lost = _read_lost(spath) + [e["p"]]
                core.write_atomic(spath + ".lost", json.dumps(lost))
                warn(f"'{e['p']}' could not be finished: the job stopped while it was being "
                     f"unpacked in one go, and parts of it were already freed.")
            core.write_atomic(_progress_path(spath), json.dumps(list(unit["start"])))
    shutil.rmtree(lp(os.path.join(state["dest"], TMP_NAME)), ignore_errors=True)
    os.remove(marker)


def _cleanup(spath):
    for p in (spath, _progress_path(spath), spath + ".tmp", _progress_path(spath) + ".tmp",
              spath + ".stream", spath + ".stream.tmp", spath + ".oneway",
              spath + ".oneway.tmp", spath + ".lost", spath + ".lost.tmp"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def state_path(path):
    return canonical(path) + STATE_SUFFIX


def cmd_unrar(args):
    first = canonical(args.archive)
    spath = first + STATE_SUFFIX
    if os.path.exists(spath):
        with open(spath, encoding="utf-8") as fh:
            state = json.load(fh)
        say(f"Resuming unfinished job:  {first}  ->  {state['dest']}")
        _report(run_unrar(spath, state), state["dest"])
        say(f"Done. Files are in: {state['dest']}")
        return state["dest"]

    into = getattr(args, "into", None)
    allow_oneway = (not args.yes) or getattr(args, "accept_risk", False)
    state, info = plan_unrar(first, os.path.abspath(args.dest) if args.dest else None,
                             args.keep, os.path.abspath(into) if into else None,
                             allow_oneway=allow_oneway)
    dest = state["dest"]
    find_unrar()                                 # fail now, not halfway
    if not args.keep:
        for x in state["volumes"]:
            open(x["path"], "r+b").close()       # fail now if we can't modify them
    if not args.overwrite:
        clash = [e["p"] for e in state["entries"] if not e["skip"] and not e["dir"]
                 and os.path.lexists(lp(os.path.join(dest, *e["p"].split("/"))))]
        if clash:
            if args.yes:
                raise Abort(f"{len(clash)} file(s) already exist in {dest} (e.g. "
                            f"'{clash[0]}'). Use --overwrite to replace them, or pick another "
                            f"folder.")
            if not core.ui.confirm([f"{len(clash)} file(s) already exist in {dest}",
                                    f"(for example '{clash[0]}')."],
                                   "Replace them with the files from the archive?"):
                say("Cancelled. Nothing was changed.")
                return None

    parts = f", {info['parts']} parts" if info["parts"] > 1 else ""
    lines = [f"Archive : {first}  ({human(info['size'])}{parts}, {info['files']} files, "
             f"RAR{state['rar']})",
             f"Extract : into {dest}  ({human(info['total'])} when finished)",
             f"Space   : {human(info['free'])} free, needs up to {human(info['peak'])} "
             f"extra while working"]
    if info["solid"] and info["slowdown"] > 1.05:
        lines.append(f"Note    : this is a 'solid' RAR (its files were compressed together). "
                     f"To fit in the free space it comes out in {info['pieces']} pieces, and "
                     f"UnRAR re-reads earlier data for each piece, so it takes about "
                     f"{info['slowdown']:.1f}x as long as a normal extraction.")
    elif info["solid"]:
        lines.append("Note    : this is a 'solid' RAR (its files were compressed together); "
                     "it comes out in one go.")
    if not args.keep and not info["same_volume"]:
        lines.append("Note    : the archive and the folder are on different drives, so "
                     "cutting the archive frees space on the other drive.")
    for name, size_ in info["streamed"][:3]:
        lines.append(f"Note    : '{name}' ({human(size_)}) comes out in pieces; the "
                     f"archive's space is given back while it is written.")
    for name, size_ in info["oneway"][:3]:
        lines.append(f"WARNING : '{name}' ({human(size_)}) is compressed, and only UnRAR can "
                     f"unpack it, in one go. To fit, each part UnRAR has finished is freed "
                     f"while it works. If this one file gets interrupted (power cut, crash), "
                     f"it can't be finished and you'd need to download the archive again. "
                     f"It can't be paused half-way. Everything else stays safe.")
    if info["peak"] > info["free"] and not args.force:
        msg = core.space_problem(info, dest)
        if info["solid"]:
            msg += (" (This is a 'solid' RAR; even split into the smallest possible pieces "
                    "it doesn't fit.)")
        if info["oneway_possible"]:
            msg += (" It WOULD fit if each finished part is freed while UnRAR unpacks the "
                    "huge file in one go; run without -y to confirm that, or add "
                    "--accept-risk.")
        raise Abort(msg)
    if args.keep:
        lines.append("Mode    : the archive is kept (a normal extraction).")
    else:
        lines.append("Mode    : the archive is CUT DOWN as files come out "
                     + ("(parts are deleted) " if info["parts"] > 1 else "")
                     + "and deleted at the end.")
    if args.yes or (args.keep and not core.ui.confirm_keep):
        for line in lines:
            say(line)
    elif not core.ui.confirm(lines, "Continue?"):
        say("Cancelled. Nothing was changed.")
        return None
    core.write_atomic(spath, json.dumps(state, separators=(",", ":"), ensure_ascii=False))
    lost = run_unrar(spath, state)
    say(f"Done. Files are in: {dest}")
    if not args.keep:
        say("The archive has been used up and removed.")
    _report(lost, dest)
    return dest


def _report(lost, dest):
    if lost:
        raise Abort(f"Finished, but {len(lost)} file(s) could not be completed because the job "
                    f"was interrupted while they were being unpacked in one go: "
                    + ", ".join(f"'{p}'" for p in lost[:5])
                    + f". Everything else is extracted in {dest}.")


def cmd_restore_rar(args):
    first = canonical(args.archive)
    spath = first + STATE_SUFFIX
    with open(spath, encoding="utf-8") as fh:
        state = json.load(fh)
    if state["keep"]:
        _cleanup(spath)
        say("The archive was never changed (it was opened with --keep). Job cancelled.")
        return first
    if not os.path.exists(first):
        _cleanup(spath)
        say("Nothing to restore: everything had already been extracted.")
        return None
    if os.path.exists(spath + ".stream") or os.path.exists(spath + ".oneway"):
        raise Abort("A huge file is half-way out and part of its data has already been freed "
                    "from the archive, so the archive can't be made whole again right now. "
                    "Resume the job to finish that file; after it, you can restore.")
    frontier = _read_frontier(spath, state)
    _enforce(state, frontier)
    v, o = frontier
    if o != state["volumes"][v]["size"]:
        p = state["volumes"][v]["path"]
        with open(p, "r+b") as f:
            f.seek(o)
            f.truncate()
            f.write(end_block(state["rar"]))
            core.fsync(f)
    checkpoint()
    _cleanup(spath)
    left = [x["path"] for x in state["volumes"][:v + 1]]
    say(f"Restored: {os.path.basename(first)}"
        + (f" (+{len(left) - 1} more part(s))" if len(left) > 1 else "")
        + " is a normal RAR again, holding the files not yet extracted.")
    say(f"Files already extracted stay in: {state['dest']}")
    return first

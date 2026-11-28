"""
Tests for shrinkzip.

    python test_shrinkzip.py            # normal tests (~1-2 minutes)
    set SHRINKZIP_BIG_TEST=1            # also run a real >4 GB test (needs ~10 GB free)

The crash tests kill the program (hard exit, like a power cut) at every single
checkpoint, then resume it, and check that every file comes out byte-identical.
"""
import hashlib
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "shrinkzip.py")
TAR = shutil.which("tar")
POWERSHELL = shutil.which("powershell") if os.name == "nt" else None
TEST_VARS = ("SHRINKZIP_TEST_DIE_AFTER", "SHRINKZIP_FORCE_ZIP64", "SHRINKZIP_TEST_BATCH_FILES",
             "SHRINKZIP_TEST_FREE_BYTES", "SHRINKZIP_TEST_STREAM_MIN", "SHRINKZIP_TEST_CHECKPOINT")


def run(*args, env=None):
    e = {k: v for k, v in os.environ.items() if k not in TEST_VARS}
    e.update(env or {})
    e["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, TOOL, *args, "-y"], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env=e,
                          stdin=subprocess.DEVNULL)


def make_tree(root, small=False):
    rnd = random.Random(42)
    files = {
        "a.txt": b"hello world\n",
        "empty.bin": b"",
        "docs/readme.md": b"# readme\nsome text\n" * 3000,
        "docs/deep/nested/data.bin": rnd.randbytes(200_000),
        "media/random.bin": rnd.randbytes(1_500_000 if small else 4_000_000),
        "media/zeros.bin": bytes(3_000_000),
        "unicode/\u092b\u093c\u093e\u0907\u0932 \u0928\u093e\u092e.txt": "नमस्ते दुनिया\n".encode() * 200,
        "unicode/\u65e5\u672c\u8a9e.txt": "こんにちは\n".encode() * 200,
    }
    for i in range(5 if small else 60):
        files[f"many/f{i:03d}.txt"] = f"file number {i}\n".encode() * (i + 1)
    for rel, data in files.items():
        p = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    os.makedirs(os.path.join(root, "emptydir"), exist_ok=True)


def digest(root):
    files, dirs = {}, set()
    for dp, dns, fns in os.walk(root):
        rel = os.path.relpath(dp, root).replace(os.sep, "/")
        if rel != ".":
            dirs.add(rel)
        for fn in fns:
            with open(os.path.join(dp, fn), "rb") as f:
                files[(rel + "/" if rel != "." else "") + fn] = hashlib.sha256(f.read()).hexdigest()
    return files, dirs


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def independent_extract(z, dest):
    """Extract with another program: Windows' own .NET zip reader, else tar.
    (Windows' bundled tar.exe can't extract UTF-8 names, even from zips made by
    Python's own zipfile, so it is only used where PowerShell isn't available.)"""
    os.makedirs(dest, exist_ok=True)
    if POWERSHELL:
        subprocess.run([POWERSHELL, "-NoProfile", "-Command",
                        f"Expand-Archive -LiteralPath '{z}' -DestinationPath '{dest}'"],
                       check=True, capture_output=True)
    else:
        subprocess.run([TAR, "-x", "-f", z, "-C", dest], check=True)


def build_zip(src, zpath, method=zipfile.ZIP_DEFLATED):
    with zipfile.ZipFile(zpath, "w", compression=method) as zf:
        for dp, dns, fns in os.walk(src):
            dns.sort()
            rel = os.path.relpath(dp, src)
            if rel != ".":
                zf.write(dp, rel)
            for fn in sorted(fns):
                zf.write(os.path.join(dp, fn), fn if rel == "." else os.path.join(rel, fn))


class Base(unittest.TestCase):
    SMALL = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shrinkzip-test-")
        self.src = os.path.join(self.tmp, "src")
        make_tree(self.src, small=self.SMALL)
        self.expect = digest(self.src)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assertOk(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def leftovers(self, folder):
        found = []
        for dp, dns, fns in os.walk(folder):
            found += [os.path.join(dp, n) for n in fns + dns if "shrinkzip" in n]
        return found

    def zip_digest(self, z, prefix="src/"):
        files, dirs = {}, set()
        with zipfile.ZipFile(z) as zf:
            self.assertIsNone(zf.testzip())
            for zi in zf.infolist():
                self.assertTrue(zi.filename.startswith(prefix), zi.filename)
                rel = zi.filename[len(prefix):]
                if zi.filename.endswith("/"):
                    if rel.rstrip("/"):
                        dirs.add(rel.rstrip("/"))
                else:
                    files[rel] = hashlib.sha256(zf.read(zi)).hexdigest()
        return files, dirs


class UnzipTests(Base):
    def unzip_and_check(self, zpath, dest, files_only=False):
        p = run("unzip", zpath, dest)
        self.assertOk(p)
        self.assertFalse(os.path.exists(zpath), "archive should be used up")
        self.assertEqual(self.leftovers(self.tmp), [])
        got = digest(dest)
        if files_only:
            self.assertEqual(got[0], self.expect[0])
        else:
            self.assertEqual(got, self.expect)

    def test_every_compression_method(self):
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            with self.subTest(method=method):
                z = os.path.join(self.tmp, f"m{method}.zip")
                build_zip(self.src, z, method)
                self.unzip_and_check(z, os.path.join(self.tmp, f"out{method}"))

    @unittest.skipUnless(TAR, "tar not found")
    def test_zip_made_by_tar(self):
        # ASCII names only: Windows' bundled tar.exe sometimes crashes on UTF-8 names
        shutil.rmtree(os.path.join(self.src, "unicode"))
        self.expect = digest(self.src)
        z = os.path.join(self.tmp, "tar.zip")
        subprocess.run([TAR, "-a", "-c", "-f", z, "-C", self.src, "."], check=True)
        self.unzip_and_check(z, os.path.join(self.tmp, "out"), files_only=True)

    @unittest.skipUnless(POWERSHELL, "Windows PowerShell not found")
    def test_zip_made_by_windows(self):
        z = os.path.join(self.tmp, "ps.zip")
        subprocess.run([POWERSHELL, "-NoProfile", "-Command",
                        f"Compress-Archive -Path '{self.src}\\*' -DestinationPath '{z}'"],
                       check=True, capture_output=True)
        self.unzip_and_check(z, os.path.join(self.tmp, "out"), files_only=True)

    def test_keep_leaves_archive_untouched(self):
        z = os.path.join(self.tmp, "k.zip")
        build_zip(self.src, z)
        before = sha(z)
        p = run("unzip", z, os.path.join(self.tmp, "out"), "--keep")
        self.assertOk(p)
        self.assertEqual(sha(z), before)
        self.assertEqual(digest(os.path.join(self.tmp, "out")), self.expect)
        self.assertEqual(self.leftovers(self.tmp), [])

    def test_archive_shrinks_while_working(self):
        z = os.path.join(self.tmp, "s.zip")
        build_zip(self.src, z, zipfile.ZIP_STORED)
        size0 = os.path.getsize(z)
        out = os.path.join(self.tmp, "out")
        p = run("unzip", z, out, env={"SHRINKZIP_TEST_DIE_AFTER": "40"})   # stop halfway
        self.assertEqual(p.returncode, 99)
        self.assertLess(os.path.getsize(z), size0)
        extracted = sum(os.path.getsize(os.path.join(dp, f))
                        for dp, _, fns in os.walk(out) for f in fns)
        self.assertGreater(extracted, 0)
        # stored zip: archive left + extracted ~= original size (no doubling)
        self.assertLess(os.path.getsize(z) + extracted, size0)
        self.assertOk(run("unzip", z))
        self.assertEqual(digest(out), self.expect)

    def test_corrupt_data_stops_safely(self):
        z = os.path.join(self.tmp, "c.zip")
        with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:
            for name, ch in (("one.txt", b"1"), ("two.txt", b"2"), ("three.txt", b"3")):
                zf.writestr(name, ch * 1000)
        with zipfile.ZipFile(z) as zf:
            off = {i.filename: i.header_offset for i in zf.infolist()}
        with open(z, "r+b") as f:
            f.seek(off["two.txt"] + 30 + len("two.txt") + 500)
            f.write(b"X")
        out = os.path.join(self.tmp, "out")
        p = run("unzip", z, out)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("CRC", p.stdout)
        self.assertEqual(os.path.getsize(z), off["three.txt"])   # damaged file NOT cut away
        self.assertTrue(os.path.exists(os.path.join(out, "three.txt")))
        self.assertFalse(os.path.exists(os.path.join(out, "two.txt")))
        self.assertFalse(os.path.exists(os.path.join(out, ".shrinkzip-part")))

    def test_encrypted_is_refused_untouched(self):
        z = os.path.join(self.tmp, "e.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("secret.txt", b"x" * 100)
        with open(z, "rb") as f:
            data = bytearray(f.read())
        i = data.find(b"PK\x01\x02")
        data[i + 8] |= 1                       # mark as encrypted
        with open(z, "wb") as f:
            f.write(data)
        before = sha(z)
        p = run("unzip", z, os.path.join(self.tmp, "out"))
        self.assertEqual(p.returncode, 2)
        self.assertIn("password", p.stdout)
        self.assertEqual(sha(z), before)
        self.assertEqual(self.leftovers(self.tmp), [])

    def test_unsafe_names_stay_inside(self):
        z = os.path.join(self.tmp, "u.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("../evil.txt", b"1")
            zf.writestr("/abs.txt", b"2")
            zf.writestr("sub/../../evil2.txt", b"3")
            zf.writestr("C:/drive.txt", b"4")
        out = os.path.join(self.tmp, "out")
        self.assertOk(run("unzip", z, out))
        self.assertEqual(sorted(os.listdir(self.tmp)), ["out", "src"])
        drive = "C_" if os.name == "nt" else "C:"
        self.assertEqual(set(digest(out)[0]),
                         {"evil.txt", "abs.txt", "sub/evil2.txt", f"{drive}/drive.txt"})

    def test_into_another_folder(self):
        top = os.path.join(self.tmp, "top.zip")          # one top folder: src/...
        with zipfile.ZipFile(top, "w") as zf:
            for dp, _, fns in os.walk(self.src):
                for fn in fns:
                    p = os.path.join(dp, fn)
                    zf.write(p, os.path.relpath(p, self.tmp))
        loose = os.path.join(self.tmp, "loose.zip")      # files at the top level
        build_zip(self.src, loose)
        into = os.path.join(self.tmp, "chosen", "not yet created")
        self.assertOk(run("unzip", top, "--into", into))
        self.assertEqual(digest(os.path.join(into, "src"))[0], self.expect[0])
        self.assertOk(run("unzip", loose, "--into", into))
        self.assertEqual(digest(os.path.join(into, "loose")), self.expect)
        self.assertFalse(os.path.exists(top) or os.path.exists(loose))

    def test_existing_files_need_overwrite(self):
        z = os.path.join(self.tmp, "o.zip")
        build_zip(self.src, z)
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        with open(os.path.join(out, "a.txt"), "w") as f:
            f.write("old")
        p = run("unzip", z, out)
        self.assertEqual(p.returncode, 2)
        self.assertTrue(os.path.exists(z))
        self.assertOk(run("unzip", z, out, "--overwrite"))
        self.assertEqual(digest(out), self.expect)


    def test_second_copy_is_refused(self):
        z = os.path.join(self.tmp, "l.zip")
        build_zip(self.src, z)
        before = sha(z)
        out = os.path.join(self.tmp, "out")
        lock = open(z + ".shrinkzip-lock", "a+b")       # pretend a copy is running
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            p = run("unzip", z, out)
            self.assertEqual(p.returncode, 2, p.stdout)
            self.assertIn("Another shrinkzip", p.stdout)
            self.assertEqual(sha(z), before)
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            lock.close()
        self.assertOk(run("unzip", z, out))             # a stale lock file is fine
        self.assertEqual(digest(out), self.expect)
        self.assertEqual(self.leftovers(self.tmp), [])


class RestoreTests(Base):
    def stop_halfway(self, z, out, step):
        p = run("unzip", z, out, env={"SHRINKZIP_TEST_DIE_AFTER": str(step)})
        self.assertEqual(p.returncode, 99, p.stdout)

    def check_restored(self, z, out):
        """Restored zip + already-extracted files == the original, nothing twice."""
        files, dirs = self.zip_digest(z, prefix="")
        extracted = digest(out)[0]
        self.assertTrue(files and extracted, "expected a real split")
        self.assertEqual(set(files) & set(extracted), set())
        self.assertEqual({**files, **extracted}, self.expect[0])
        if POWERSHELL or TAR:                  # Windows' own reader accepts it too
            other = os.path.join(self.tmp, "other_out")
            independent_extract(z, other)
            self.assertEqual(digest(other)[0], files)
            shutil.rmtree(other)
        self.assertEqual(self.leftovers(self.tmp), [])

    def test_restore_midway(self):
        z, out = os.path.join(self.tmp, "r.zip"), os.path.join(self.tmp, "out")
        build_zip(self.src, z)
        self.stop_halfway(z, out, 40)
        self.assertOk(run("restore", z))
        self.check_restored(z, out)
        self.assertOk(run("unzip", z, out))    # and the rest still extracts normally
        self.assertEqual(digest(out)[0], self.expect[0])

    @unittest.skipUnless(TAR, "tar not found")
    def test_restore_keeps_extra_fields(self):
        shutil.rmtree(os.path.join(self.src, "unicode"))      # tar.exe + UTF-8 = flaky
        self.expect = digest(self.src)
        z, out = os.path.join(self.tmp, "t.zip"), os.path.join(self.tmp, "out")
        subprocess.run([TAR, "-a", "-c", "-f", z, "-C", self.src, "."], check=True)
        with zipfile.ZipFile(z) as zf:
            had_extra = {i.filename: i.extra for i in zf.infolist()}
        self.assertTrue(any(had_extra.values()), "tar should write extra fields")
        self.stop_halfway(z, out, 30)
        self.assertOk(run("restore", z))
        with zipfile.ZipFile(z) as zf:
            for i in zf.infolist():
                self.assertEqual(i.extra, had_extra[i.filename], i.filename)
        files = self.zip_digest(z, prefix="./")[0]
        self.assertEqual({**files, **digest(out)[0]}, self.expect[0])

    def test_restore_survives_crashes(self):
        z0 = os.path.join(self.tmp, "orig.zip")
        build_zip(self.src, z0)
        for step in (1, 2):                    # crash inside restore, then...
            for then in ("restore", "unzip"):  # ...finish restoring, or keep extracting
                with self.subTest(step=step, then=then):
                    work = os.path.join(self.tmp, f"w{step}{then}")
                    os.makedirs(work)
                    z, out = os.path.join(work, "a.zip"), os.path.join(work, "out")
                    shutil.copy(z0, z)
                    self.stop_halfway(z, out, 40)
                    p = run("restore", z, env={"SHRINKZIP_TEST_DIE_AFTER": str(step)})
                    self.assertEqual(p.returncode, 99, p.stdout)
                    self.assertOk(run(then, z))
                    if then == "restore":
                        files = self.zip_digest(z, prefix="")[0]
                        self.assertEqual({**files, **digest(out)[0]}, self.expect[0])
                    else:
                        self.assertFalse(os.path.exists(z))
                        self.assertEqual(digest(out), self.expect)
                    self.assertEqual(self.leftovers(work), [])

    def test_restore_without_job(self):
        z = os.path.join(self.tmp, "n.zip")
        build_zip(self.src, z)
        p = run("restore", z)
        self.assertEqual(p.returncode, 2)
        self.assertIn("no unfinished", p.stdout)


def gamelike(size, seed=1):
    """Game-like data: random blocks (don't compress) mixed with runs of zeros (do)."""
    rnd = random.Random(seed)
    blocks = [rnd.randbytes(1 << 18) for _ in range(8)]
    out = bytearray()
    while len(out) < size:
        out += blocks[rnd.randrange(8)][:rnd.randrange(1 << 16, 1 << 18)]
        out += bytes(rnd.randrange(0, 1 << 16))
    return bytes(out[:size])


def on_disk(path):
    sys.path.insert(0, HERE)
    import shrinkzip
    return shrinkzip.space_on_disk(path)


try:
    import rapidgzip  # noqa: F401
    HAVE_IGZ = True
except ImportError:
    HAVE_IGZ = False


@unittest.skipUnless(os.name == "nt", "hole punching is tested on Windows/NTFS")
class HugeFileTests(Base):
    """One huge file inside the archive: it must come out in pieces, needing only a
    little free space, and survive a crash at any moment."""
    SMALL = True
    PIECES = {"SHRINKZIP_TEST_STREAM_MIN": str(4 << 20),     # 'huge' = 4 MB+ here
              "SHRINKZIP_TEST_CHECKPOINT": str(1 << 20)}     # checkpoint every 1 MB

    def make(self, method, size=30 << 20):
        data = gamelike(size)
        z = os.path.join(self.tmp, "game.zip")
        with zipfile.ZipFile(z, "w", method) as zf:
            zf.writestr("Game/readme.txt", b"hello" * 100)
            zf.writestr("Game/re_chunk_000.pak", data)
            zf.writestr("Game/zz_last.txt", b"bye" * 100)
        with zipfile.ZipFile(z) as zf:
            cs = zf.getinfo("Game/re_chunk_000.pak").compress_size
        return z, hashlib.sha256(data).hexdigest(), cs

    def tight(self, extra):
        # the tool always keeps a 32 MB safety margin; give it only `extra` beyond that
        return dict(self.PIECES, SHRINKZIP_TEST_FREE_BYTES=str((32 << 20) + extra))

    def check_out(self, out, want):
        with open(os.path.join(out, "Game", "re_chunk_000.pak"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), want)
        self.assertEqual(sorted(os.listdir(os.path.join(out, "Game"))),
                         ["re_chunk_000.pak", "readme.txt", "zz_last.txt"])

    def run_tight(self, method):
        z, want, cs = self.make(method)
        out = os.path.join(self.tmp, "out")
        # 30 MB file, but only 8 MB of working space: impossible without pieces
        p = run("unzip", z, out, env=self.tight(8 << 20))
        self.assertOk(p)
        self.assertIn("comes out in pieces", p.stdout)
        self.assertFalse(os.path.exists(z))
        self.check_out(out, want)
        self.assertEqual(self.leftovers(self.tmp), [])

    @unittest.skipUnless(HAVE_IGZ, "rapidgzip not installed")
    def test_huge_compressed_file_with_little_space(self):
        self.run_tight(zipfile.ZIP_DEFLATED)

    def test_huge_stored_file_with_little_space(self):
        self.run_tight(zipfile.ZIP_STORED)

    @unittest.skipUnless(HAVE_IGZ, "rapidgzip not installed")
    def test_space_really_comes_back_midway(self):
        z, want, cs = self.make(zipfile.ZIP_DEFLATED)
        out = os.path.join(self.tmp, "out")
        p = run("unzip", z, out, env=dict(self.PIECES, SHRINKZIP_TEST_DIE_AFTER="45"))
        self.assertEqual(p.returncode, 99, p.stdout)
        part = os.path.join(out, "Game", ".shrinkzip-part")
        written = os.path.getsize(part)
        self.assertGreater(written, 5 << 20, "should be well into the huge file")
        self.assertLess(on_disk(z), os.path.getsize(z) - (4 << 20),
                        "the zip should already use less disk than its size")
        self.assertLess(on_disk(z) + written, os.path.getsize(z) + (6 << 20), "no doubling")
        p = run("restore", z)
        self.assertEqual(p.returncode, 2)
        self.assertIn("half-way", p.stdout)
        self.assertOk(run("unzip", z, env=self.PIECES))
        self.check_out(out, want)

    def crash_everywhere(self, method):
        z0, want, cs = self.make(method, size=6 << 20)
        k = 1
        while True:
            work = os.path.join(self.tmp, f"w{k}")
            os.makedirs(work)
            z = os.path.join(work, "game.zip")
            shutil.copy(z0, z)
            out = os.path.join(work, "out")
            p = run("unzip", z, out, env=dict(self.PIECES, SHRINKZIP_TEST_DIE_AFTER=str(k)))
            if p.returncode == 0:
                break
            self.assertEqual(p.returncode, 99, p.stdout)
            if k % 3 == 0:                     # crash again while resuming
                p = run("unzip", z, env=dict(self.PIECES,
                                             SHRINKZIP_TEST_DIE_AFTER=str(1 + k % 5)))
                self.assertIn(p.returncode, (0, 99), p.stdout)
            if p.returncode != 0:
                self.assertOk(run("unzip", z, env=self.PIECES))
            self.check_out(out, want)
            self.assertEqual(sorted(os.listdir(work)), ["out"], f"crash at step {k}")
            self.assertEqual(self.leftovers(work), [])
            shutil.rmtree(work)
            k += 1
        self.assertGreater(k, 20)

    @unittest.skipUnless(HAVE_IGZ, "rapidgzip not installed")
    def test_compressed_crash_at_every_step(self):
        self.crash_everywhere(zipfile.ZIP_DEFLATED)

    def test_stored_crash_at_every_step(self):
        self.crash_everywhere(zipfile.ZIP_STORED)

    def test_error_explains_why(self):
        z, want, cs = self.make(zipfile.ZIP_BZIP2)          # bzip2 can't come out in pieces
        p = run("unzip", z, os.path.join(self.tmp, "out"), env=self.tight(8 << 20))
        self.assertEqual(p.returncode, 2)
        self.assertIn("re_chunk_000.pak", p.stdout)
        self.assertIn("bzip2", p.stdout)
        self.assertTrue(os.path.exists(z))


class UnzipCrashTests(Base):
    SMALL = True

    def test_crash_at_every_step(self):
        z0 = os.path.join(self.tmp, "orig.zip")
        build_zip(self.src, z0)
        k = 1
        while True:
            work = os.path.join(self.tmp, f"w{k}")
            os.makedirs(work)
            z, out = os.path.join(work, "a.zip"), os.path.join(work, "out")
            shutil.copy(z0, z)
            p = run("unzip", z, out, env={"SHRINKZIP_TEST_DIE_AFTER": str(k)})
            if p.returncode == 0:
                break                          # finished before step k: all steps covered
            self.assertEqual(p.returncode, 99, p.stdout)
            if k % 3 == 0:                     # and crash once more while resuming
                p = run("unzip", z, env={"SHRINKZIP_TEST_DIE_AFTER": str(1 + k % 4)})
                self.assertIn(p.returncode, (0, 99), p.stdout)
            if p.returncode != 0:              # (not already finished by the line above)
                self.assertOk(run("unzip", z))
            self.assertFalse(os.path.exists(z))
            self.assertEqual(digest(out), self.expect, f"crash at step {k}")
            self.assertEqual(self.leftovers(work), [])
            shutil.rmtree(work)
            k += 1
        self.assertGreater(k, 20)


class ZipTests(Base):
    def test_zip_consumes_originals(self):
        z = os.path.join(self.tmp, "out.zip")
        self.assertOk(run("zip", z, self.src))
        self.assertFalse(os.path.exists(self.src), "originals should be gone")
        self.assertEqual(self.zip_digest(z), self.expect)
        self.assertEqual(self.leftovers(self.tmp), [])
        if POWERSHELL or TAR:                  # an independent reader agrees
            t = os.path.join(self.tmp, "other_out")
            independent_extract(z, t)
            self.assertEqual(digest(os.path.join(t, "src")), self.expect)
        out = os.path.join(self.tmp, "back")   # and the round trip works
        self.assertOk(run("unzip", z, out))
        self.assertEqual(digest(os.path.join(out, "src")), self.expect)

    def test_zip_keep_and_store(self):
        z = os.path.join(self.tmp, "k.zip")
        self.assertOk(run("zip", z, self.src, "--keep", "--level", "0"))
        self.assertEqual(digest(self.src), self.expect)
        self.assertEqual(self.zip_digest(z), self.expect)

    def test_forced_zip64_structures(self):
        z = os.path.join(self.tmp, "z64.zip")
        self.assertOk(run("zip", z, self.src, "--keep", env={"SHRINKZIP_FORCE_ZIP64": "1"}))
        with open(z, "rb") as f:
            self.assertIn(b"PK\x06\x06", f.read())             # zip64 end record present
        self.assertEqual(self.zip_digest(z), self.expect)
        if POWERSHELL or TAR:                  # an independent reader agrees
            t = os.path.join(self.tmp, "other_out")
            independent_extract(z, t)
            self.assertEqual(digest(os.path.join(t, "src")), self.expect)
        out = os.path.join(self.tmp, "back")
        self.assertOk(run("unzip", z, out))
        self.assertEqual(digest(os.path.join(out, "src")), self.expect)

    def test_shortcut_folder_argument(self):
        self.assertOk(run(self.src))
        z = self.src + ".zip"
        self.assertEqual(self.zip_digest(z), self.expect)
        self.assertOk(run(z))                  # and the shortcut for unzip
        self.assertEqual(digest(self.src), self.expect)


class ZipCrashTests(Base):
    SMALL = True

    def test_crash_at_every_step(self):
        for batch in ("1", "0"):               # one file per sync, and default batching
            k = 1
            while True:
                work = os.path.join(self.tmp, f"w{batch}_{k}")
                src, z = os.path.join(work, "src"), os.path.join(work, "out.zip")
                shutil.copytree(self.src, src)
                env = {"SHRINKZIP_TEST_BATCH_FILES": batch}
                p = run("zip", z, src, env=dict(env, SHRINKZIP_TEST_DIE_AFTER=str(k)))
                if p.returncode == 0:
                    break
                self.assertEqual(p.returncode, 99, p.stdout)
                if k % 3 == 0:
                    p = run("zip", z, env=dict(env, SHRINKZIP_TEST_DIE_AFTER=str(1 + k % 4)))
                    self.assertIn(p.returncode, (0, 99), p.stdout)
                if p.returncode != 0:          # (not already finished by the line above)
                    self.assertOk(run("zip", z, env=env))
                self.assertFalse(os.path.exists(src), f"crash at step {k}")
                self.assertEqual(self.zip_digest(z), self.expect, f"crash at step {k}")
                self.assertEqual(self.leftovers(work), [])
                shutil.rmtree(work)
                k += 1
            self.assertGreater(k, 5)


@unittest.skipUnless(os.environ.get("SHRINKZIP_BIG_TEST") == "1",
                     "set SHRINKZIP_BIG_TEST=1 to run (needs ~10 GB free, a few minutes)")
class BigTest(unittest.TestCase):
    def test_bigger_than_4gb(self):
        tmp = tempfile.mkdtemp(prefix="shrinkzip-big-")
        try:
            src = os.path.join(tmp, "big")
            os.makedirs(src)
            block = random.Random(7).randbytes(1 << 20)
            size = (4 << 30) + 12345
            h = hashlib.sha256()
            with open(os.path.join(src, "huge.bin"), "wb") as f:
                left = size
                while left:
                    piece = block[:min(left, len(block))]
                    f.write(piece)
                    h.update(piece)
                    left -= len(piece)
            with open(os.path.join(src, "z_after.txt"), "wb") as f:
                f.write(b"after the huge file")
            z = os.path.join(tmp, "big.zip")
            p = run("zip", z, src, "--level", "0")
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertFalse(os.path.exists(src))
            with zipfile.ZipFile(z) as zf:
                info = {i.filename: i for i in zf.infolist()}
                self.assertEqual(info["big/huge.bin"].file_size, size)
                self.assertGreater(info["big/z_after.txt"].header_offset, 1 << 32)
                self.assertEqual(zf.read("big/z_after.txt"), b"after the huge file")
            out = os.path.join(tmp, "out")
            p = run("unzip", z, out)
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertFalse(os.path.exists(z))
            h2 = hashlib.sha256()
            with open(os.path.join(out, "big", "huge.bin"), "rb") as f:
                for piece in iter(lambda: f.read(1 << 22), b""):
                    h2.update(piece)
            self.assertEqual(h2.hexdigest(), h.hexdigest())
            with open(os.path.join(out, "big", "z_after.txt"), "rb") as f:
                self.assertEqual(f.read(), b"after the huge file")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""
Tests for .rar support. They need WinRAR's Rar.exe (to create test archives)
and UnRAR.exe; they are skipped if WinRAR isn't installed.

    python test_shrinkrar.py
"""
import hashlib
import os
import random
import shutil
import subprocess
import unittest

from test_shrinkzip import Base, digest, run, POWERSHELL, gamelike, on_disk  # noqa: F401

RAR = next((p for p in (os.path.join(os.environ.get(v, ""), "WinRAR", "Rar.exe")
                        for v in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"))
            if os.path.isfile(p)), None)
UNRAR = RAR and os.path.join(os.path.dirname(RAR), "UnRAR.exe")
ONE_BY_ONE = {"SHRINKZIP_TEST_BATCH_FILES": "1"}    # one file per UnRAR run: more steps to test


def make_rar(src, archive, *switches):
    """Create a RAR of the contents of `src` (names relative to src)."""
    r = subprocess.run([RAR, "a", "-ma5", "-ep1", "-r", "-idq", "-y", *switches, archive,
                        os.path.join(src, "*")], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(r.stdout + r.stderr)


def parts_of(folder, stem):
    return sorted(n for n in os.listdir(folder) if n.startswith(stem) and n.endswith(".rar"))


def sha_files(paths):
    h = hashlib.sha256()
    for p in paths:
        with open(p, "rb") as f:
            h.update(f.read())
    return h.hexdigest()


@unittest.skipUnless(RAR and os.path.isfile(UNRAR), "WinRAR (Rar.exe/UnRAR.exe) not installed")
class RarTests(Base):
    def extract_and_check(self, archive, out, *extra):
        p = run("unzip", archive, out, *extra)
        self.assertOk(p)
        self.assertEqual(digest(out), self.expect)
        self.assertEqual(self.leftovers(self.tmp), [])
        return p

    def test_plain_solid_and_compression_levels(self):
        for name, switches in (("plain", ("-m3",)), ("store", ("-m0",)),
                               ("solid", ("-m5", "-s")), ("bigdict", ("-m5", "-md256m"))):
            with self.subTest(name=name):
                arc = os.path.join(self.tmp, f"{name}.rar")
                make_rar(self.src, arc, *switches)
                self.extract_and_check(arc, os.path.join(self.tmp, f"out_{name}"))
                self.assertFalse(os.path.exists(arc), "archive should be used up")

    def test_split_into_parts(self):
        for name, switches in (("split", ("-m3", "-v400k")),
                               ("splitsolid", ("-m3", "-s", "-v400k"))):
            with self.subTest(name=name):
                folder = os.path.join(self.tmp, name)
                os.makedirs(folder)
                make_rar(self.src, os.path.join(folder, "game.rar"), *switches)
                parts = parts_of(folder, "game.part")
                self.assertGreater(len(parts), 5)
                # open it through a part in the middle, like a user might
                self.extract_and_check(os.path.join(folder, parts[len(parts) // 2]),
                                       os.path.join(self.tmp, f"out_{name}"))
                self.assertEqual(os.listdir(folder), [], "all parts should be used up")

    def test_parts_disappear_while_working(self):
        folder = os.path.join(self.tmp, "g")
        os.makedirs(folder)
        make_rar(self.src, os.path.join(folder, "game.rar"), "-m0", "-v400k")
        parts = parts_of(folder, "game.part")
        size0 = sum(os.path.getsize(os.path.join(folder, n)) for n in parts)
        out = os.path.join(self.tmp, "out")
        p = run("unzip", os.path.join(folder, parts[0]), out,
                env=dict(ONE_BY_ONE, SHRINKZIP_TEST_DIE_AFTER="60"))
        self.assertEqual(p.returncode, 99, p.stdout)
        left = parts_of(folder, "game.part")
        self.assertLess(len(left), len(parts), "later parts should be deleted already")
        size1 = sum(os.path.getsize(os.path.join(folder, n)) for n in left)
        extracted = sum(os.path.getsize(os.path.join(dp, f))
                        for dp, _, fns in os.walk(out) for f in fns)
        self.assertLess(size1, size0)
        self.assertLess(size1 + extracted, size0 + 64 * 1024, "no doubling of space")
        self.assertOk(run("unzip", os.path.join(folder, parts[0])))
        self.assertEqual(digest(out), self.expect)

    def test_keep_leaves_parts_untouched(self):
        folder = os.path.join(self.tmp, "k")
        os.makedirs(folder)
        make_rar(self.src, os.path.join(folder, "game.rar"), "-m3", "-v400k")
        paths = [os.path.join(folder, n) for n in parts_of(folder, "game.part")]
        before = sha_files(paths)
        self.extract_and_check(paths[0], os.path.join(self.tmp, "out"), "--keep")
        self.assertEqual(sha_files(paths), before)

    def test_restore_midway(self):
        folder = os.path.join(self.tmp, "r")
        os.makedirs(folder)
        make_rar(self.src, os.path.join(folder, "game.rar"), "-m3", "-v400k")
        first = os.path.join(folder, parts_of(folder, "game.part")[0])
        out = os.path.join(self.tmp, "out")
        p = run("unzip", first, out, env=dict(ONE_BY_ONE, SHRINKZIP_TEST_DIE_AFTER="60"))
        self.assertEqual(p.returncode, 99, p.stdout)
        self.assertOk(run("restore", first))
        t = subprocess.run([UNRAR, "t", "-idq", "-p-", first], capture_output=True)
        self.assertEqual(t.returncode, 0, "restored parts must be a valid RAR: "
                         + t.stdout.decode(errors="replace"))
        rest = os.path.join(self.tmp, "rest")
        subprocess.run([UNRAR, "x", "-idq", "-y", first, rest + os.sep], check=True)
        got = digest(out)[0]
        got.update(digest(rest)[0])
        self.assertEqual(got, self.expect[0])
        self.assertEqual(self.leftovers(self.tmp), [])

    def test_into_and_default_folder_name(self):
        folder = os.path.join(self.tmp, "d")
        os.makedirs(folder)
        make_rar(self.src, os.path.join(folder, "My Game.rar"), "-m3", "-v400k")
        first = os.path.join(folder, parts_of(folder, "My Game.part")[0])
        into = os.path.join(self.tmp, "Games")
        self.assertOk(run("unzip", first, "--into", into))
        self.assertEqual(digest(os.path.join(into, "My Game")), self.expect)

    def test_refusals_leave_archive_untouched(self):
        cases = (("password", ("-pSecret",), "password"),
                 ("headers", ("-hpSecret",), "password"),
                 ("blake2", ("-htb",), "BLAKE2"))
        for name, switches, msg in cases:
            with self.subTest(name=name):
                arc = os.path.join(self.tmp, f"{name}.rar")
                make_rar(self.src, arc, "-m3", *switches)
                before = sha_files([arc])
                p = run("unzip", arc, os.path.join(self.tmp, "x"))
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn(msg, p.stdout)
                self.assertEqual(sha_files([arc]), before)
                self.assertEqual(self.leftovers(self.tmp), [])

    def test_solid_that_does_not_fit_comes_out_in_pieces(self):
        src = os.path.join(self.tmp, "big")             # 40 MB that doesn't compress
        os.makedirs(src)
        want = {}
        for i in range(10):
            data = os.urandom(4_000_000)
            with open(os.path.join(src, f"level{i}.pak"), "wb") as f:
                f.write(data)
            want[f"level{i}.pak"] = hashlib.sha256(data).hexdigest()
        arc = os.path.join(self.tmp, "solid.rar")
        make_rar(src, arc, "-m3", "-s")
        shutil.rmtree(src)
        tight = {"SHRINKZIP_TEST_FREE_BYTES": str(55 << 20)}    # < everything at once
        out = os.path.join(self.tmp, "out")
        p = run("unzip", arc, out, env=tight)
        self.assertOk(p)
        self.assertIn("pieces", p.stdout)
        self.assertFalse(os.path.exists(arc))
        self.assertEqual(digest(out)[0], want)
        # and far too little space is refused up front, archive untouched
        make_rar(os.path.join(self.tmp, "out"), arc, "-m3", "-s")
        before = sha_files([arc])
        p = run("unzip", arc, os.path.join(self.tmp, "out2"),
                env={"SHRINKZIP_TEST_FREE_BYTES": str(20 << 20)})
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("Not enough free space", p.stdout)
        self.assertEqual(sha_files([arc]), before)

    def test_missing_or_unfinished_part_is_refused(self):
        folder = os.path.join(self.tmp, "m")
        os.makedirs(folder)
        make_rar(self.src, os.path.join(folder, "game.rar"), "-m3", "-v400k")
        parts = parts_of(folder, "game.part")
        os.remove(os.path.join(folder, parts[-1]))             # last part never arrived
        p = run("unzip", os.path.join(folder, parts[0]), os.path.join(self.tmp, "x"))
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("missing", p.stdout)
        with open(os.path.join(folder, parts[-2]), "r+b") as f:  # and one only half there
            f.truncate(os.path.getsize(os.path.join(folder, parts[-2])) // 2)
        p = run("unzip", os.path.join(folder, parts[0]), os.path.join(self.tmp, "x"))
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertEqual(self.leftovers(self.tmp), [])


@unittest.skipUnless(RAR and os.path.isfile(UNRAR) and os.name == "nt",
                     "WinRAR not installed / not Windows")
class RarHugeFileTests(Base):
    """A huge file inside a RAR (like a game's one giant data file)."""
    SMALL = True
    PIECES = {"SHRINKZIP_TEST_STREAM_MIN": str(4 << 20),       # 'huge' = 4 MB+ here
              "SHRINKZIP_TEST_CHECKPOINT": str(1 << 20)}

    def make(self, switches, size=30 << 20):
        src = os.path.join(self.tmp, "game_src", "Game")
        os.makedirs(src)
        if "-m0" in switches:
            data = gamelike(size)
        else:                                   # barely compressible, like real game data
            rnd = random.Random(5)
            data = b"".join(rnd.randbytes(1 << 20) + bytes(1 << 15) for _ in range(size >> 20))
        with open(os.path.join(src, "re_chunk_000.pak"), "wb") as f:
            f.write(data)
        with open(os.path.join(src, "readme.txt"), "wb") as f:
            f.write(b"hello" * 200)
        folder = os.path.join(self.tmp, "arc")
        os.makedirs(folder)
        make_rar(os.path.join(self.tmp, "game_src"), os.path.join(folder, "game.rar"), *switches)
        shutil.rmtree(os.path.join(self.tmp, "game_src"))
        return folder, hashlib.sha256(data).hexdigest()

    def first(self, folder):
        return os.path.join(folder, sorted(os.listdir(folder))[0])

    def tight(self, extra):
        return dict(self.PIECES, SHRINKZIP_TEST_FREE_BYTES=str((32 << 20) + extra))

    def check_out(self, out, want):
        with open(os.path.join(out, "Game", "re_chunk_000.pak"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), want)
        with open(os.path.join(out, "Game", "readme.txt"), "rb") as f:
            self.assertEqual(f.read(), b"hello" * 200)

    def test_stored_huge_file_single_rar(self):
        folder, want = self.make(("-m0",))
        p = run("unzip", self.first(folder), os.path.join(self.tmp, "out"),
                env=self.tight(8 << 20))
        self.assertOk(p)
        self.assertIn("comes out in pieces", p.stdout)
        self.check_out(os.path.join(self.tmp, "out"), want)
        self.assertEqual(os.listdir(folder), [])
        self.assertEqual(self.leftovers(self.tmp), [])

    def test_stored_huge_file_split_rar(self):
        folder, want = self.make(("-m0", "-v6m"))
        self.assertGreater(len(os.listdir(folder)), 4)
        p = run("unzip", self.first(folder), os.path.join(self.tmp, "out"),
                env=self.tight(8 << 20))
        self.assertOk(p)
        self.check_out(os.path.join(self.tmp, "out"), want)
        self.assertEqual(os.listdir(folder), [])

    def test_stored_space_comes_back_and_restore_waits(self):
        folder, want = self.make(("-m0", "-v6m"))
        out = os.path.join(self.tmp, "out")
        p = run("unzip", self.first(folder), out, env=dict(self.PIECES,
                                                           SHRINKZIP_TEST_DIE_AFTER="40"))
        self.assertEqual(p.returncode, 99, p.stdout)
        parts = [os.path.join(folder, n) for n in os.listdir(folder)]
        self.assertLess(sum(on_disk(x) for x in parts),
                        sum(os.path.getsize(x) for x in parts) - (5 << 20),
                        "parts should already use less disk than their size")
        p = run("restore", self.first(folder))
        self.assertEqual(p.returncode, 2)
        self.assertIn("half-way", p.stdout)
        self.assertOk(run("unzip", self.first(folder), env=self.PIECES))
        self.check_out(out, want)

    def test_stored_crash_at_every_step(self):
        z0, want = self.make(("-m0", "-v2m"), size=6 << 20)
        k = 1
        while True:
            work = os.path.join(self.tmp, f"w{k}")
            shutil.copytree(z0, work)
            first = self.first(work)
            out = os.path.join(work, "out")
            p = run("unzip", first, out, env=dict(self.PIECES, SHRINKZIP_TEST_DIE_AFTER=str(k)))
            if p.returncode == 0:
                break
            self.assertEqual(p.returncode, 99, p.stdout)
            if k % 3 == 0:
                p = run("unzip", first, env=dict(self.PIECES,
                                                 SHRINKZIP_TEST_DIE_AFTER=str(1 + k % 5)))
                self.assertIn(p.returncode, (0, 99), p.stdout)
            if p.returncode != 0:
                self.assertOk(run("unzip", first, env=self.PIECES))
            self.check_out(out, want)
            self.assertEqual(sorted(os.listdir(work)), ["out"], f"crash at step {k}")
            self.assertEqual(self.leftovers(work), [])
            shutil.rmtree(work)
            k += 1
        self.assertGreater(k, 15)

    def test_compressed_split_needs_ok_then_works(self):
        folder, want = self.make(("-m1", "-v4m"))
        before = sha_files(sorted(os.path.join(folder, n) for n in os.listdir(folder)))
        tight = self.tight(20 << 20)            # fits only if finished parts are freed
        p = run("unzip", self.first(folder), os.path.join(self.tmp, "out"), env=tight)
        self.assertEqual(p.returncode, 2, p.stdout)          # -y without --accept-risk
        self.assertIn("--accept-risk", p.stdout)
        self.assertEqual(sha_files(sorted(os.path.join(folder, n)
                                          for n in os.listdir(folder))), before)
        p = run("unzip", self.first(folder), os.path.join(self.tmp, "out"), "--accept-risk",
                env=tight)
        self.assertOk(p)
        self.assertIn("WARNING", p.stdout)
        self.check_out(os.path.join(self.tmp, "out"), want)
        self.assertEqual(os.listdir(folder), [])
        self.assertEqual(self.leftovers(self.tmp), [])

    def test_compressed_split_crash_at_every_step(self):
        """'One go' mode, killed at every step: each time the job must end either
        complete and correct, or with exactly the big file reported as lost (when
        parts of it were already freed) and everything else fine."""
        z0, want = self.make(("-m1", "-v4m"))
        tight = self.tight(20 << 20)
        k, lost_seen = 1, 0
        while True:
            work = os.path.join(self.tmp, f"w{k}")
            shutil.copytree(z0, work)
            first, out = self.first(work), os.path.join(work, "out")
            p = run("unzip", first, out, "--accept-risk",
                    env=dict(tight, SHRINKZIP_TEST_DIE_AFTER=str(k)))
            if p.returncode == 0:
                break
            self.assertEqual(p.returncode, 99, p.stdout)
            p = run("unzip", first, env=tight)                    # resume
            with open(os.path.join(out, "Game", "readme.txt"), "rb") as f:
                self.assertEqual(f.read(), b"hello" * 200, f"crash at step {k}")
            if p.returncode == 2:
                self.assertIn("could not be completed", p.stdout)
                self.assertIn("re_chunk_000.pak", p.stdout)
                lost_seen += 1
            else:
                self.assertOk(p)
                self.check_out(out, want)
            self.assertEqual(sorted(os.listdir(work)), ["out"], f"crash at step {k}")
            self.assertEqual(self.leftovers(work), [])
            shutil.rmtree(work)
            k += 1
        self.assertGreater(lost_seen, 0, "some crashes should hit the 'one go' file")

    def test_compressed_single_rar_explains(self):
        folder, want = self.make(("-m1",))
        p = run("unzip", self.first(folder), os.path.join(self.tmp, "out"),
                env=self.tight(8 << 20))
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertIn("single .rar file", p.stdout)


@unittest.skipUnless(RAR and os.path.isfile(UNRAR), "WinRAR (Rar.exe/UnRAR.exe) not installed")
class RarCrashTests(Base):
    SMALL = True

    def crash_everywhere(self, switches, env=ONE_BY_ONE):
        z0 = os.path.join(self.tmp, "orig")
        os.makedirs(z0)
        make_rar(self.src, os.path.join(z0, "game.rar"), *switches)
        k = 1
        while True:
            work = os.path.join(self.tmp, f"w{k}")
            shutil.copytree(z0, work)
            first = os.path.join(work, sorted(os.listdir(work))[0])
            out = os.path.join(work, "out")
            p = run("unzip", first, out, env=dict(env, SHRINKZIP_TEST_DIE_AFTER=str(k)))
            if p.returncode == 0:
                break                          # finished before step k: all steps covered
            self.assertEqual(p.returncode, 99, p.stdout)
            if k % 3 == 0:                     # crash once more while resuming
                p = run("unzip", first, env=dict(env, SHRINKZIP_TEST_DIE_AFTER=str(1 + k % 4)))
                self.assertIn(p.returncode, (0, 99), p.stdout)
            if p.returncode != 0:
                self.assertOk(run("unzip", first, env=env))
            self.assertEqual(digest(out), self.expect, f"crash at step {k}")
            self.assertEqual(sorted(os.listdir(work)), ["out"], f"crash at step {k}")
            self.assertEqual(self.leftovers(work), [])
            shutil.rmtree(work)
            k += 1
        return k

    def test_split_crash_at_every_step(self):
        self.assertGreater(self.crash_everywhere(("-m3", "-v200k")), 15)

    def test_solid_crash_at_every_step(self):
        # one file per run inside a solid group: every piece re-reads earlier data
        self.assertGreater(self.crash_everywhere(("-m3", "-s")), 15)


if __name__ == "__main__":
    unittest.main(verbosity=2)

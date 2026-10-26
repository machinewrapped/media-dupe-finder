"""Scanning and duplicate analysis. Run from the repo root: python -m unittest"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import core  # noqa: E402

MB = 1024 * 1024


def mk(root, rel, size, first=b""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(first)
        f.truncate(size)
    return p


def junction(link, target):
    subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True)


def analyse(dirs, collapse=True, containers=False, generic=True):
    gen = re.compile(core.DEFAULT_GENERIC, re.I) if generic else None
    return core.analyse(dirs, {c: MB for c, _ in core.CATS}, gen, collapse, containers)


def summary(groups, root):
    return {(g.cat, g.name, tuple(os.path.relpath(m.path, root) for m in g.members)) for g in groups}


class CoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        core._hashes.clear()
        core._idents.clear()

    def tearDown(self):
        self._tmp.cleanup()


class ScanTests(CoreTest):
    def test_junction_alias_is_scanned_once(self):
        drive, root = os.path.join(self.tmp, "drive"), os.path.join(self.tmp, "root")
        mk(drive, r"A\Show\Season 1\ep1.mkv", 3 * MB)
        mk(root, r"B\x.mkv", 1)
        junction(os.path.join(root, "A"), os.path.join(drive, "A"))
        junction(os.path.join(root, "C"), os.path.join(drive, "A", "Show"))  # points inside A

        top, dirs, errors, aliases = core.scan(root)

        self.assertEqual(errors, [])
        # The junction into the middle of A is the alias, not A's own Show folder.
        self.assertEqual(len(aliases), 1)
        self.assertTrue(aliases[0].startswith(os.path.join(root, "C")))
        self.assertIn(os.path.join(root, "A", "Show"), {d.path for d in dirs})
        # Folders that are or contain a junction can't be moved or deleted as a whole.
        self.assertEqual({os.path.relpath(d.path, root) for d in dirs if d.blocked and d.path}, {".", "A"})
        self.assertEqual(top.nfiles, 2)

    def test_several_folders_are_compared_with_each_other(self):
        d1, d2 = os.path.join(self.tmp, "Disk1"), os.path.join(self.tmp, "Disk2")
        mk(d1, r"Films\Alien (1979)\alien.mkv", 8 * MB)
        mk(d2, r"Old\Alien (1979)\alien.mkv", 8 * MB)
        mk(d2, r"Old\Other\other.mkv", 2 * MB)

        top, dirs, errors, aliases = core.scan([d1, d2])

        self.assertEqual([d.path for d in top.dirs], [d1, d2])
        self.assertEqual(top.path, "")
        got = summary(analyse(dirs), self.tmp)
        self.assertEqual(got, {("same", "Alien (1979)", (r"Disk1\Films\Alien (1979)", r"Disk2\Old\Alien (1979)"))})

    def test_nested_and_repeated_folders_are_dropped(self):
        a, b = os.path.join(self.tmp, "A"), os.path.join(self.tmp, "A", "B")
        os.makedirs(b)
        kept, dropped = core.normalize_roots([b, a, a + "\\"])
        self.assertEqual(kept, [a])
        self.assertEqual(dropped, [b, a])

    def test_scanned_folders_may_themselves_be_duplicates(self):
        d1, d2 = os.path.join(self.tmp, "x", "Movies"), os.path.join(self.tmp, "y", "Movies")
        mk(d1, r"film.mkv", 3 * MB)
        mk(d2, r"film.mkv", 3 * MB)
        _, dirs, _, _ = core.scan([d1, d2])
        self.assertEqual({(g.cat, g.name) for g in analyse(dirs)}, {("same", "Movies")})


class AnalysisTests(CoreTest):
    def test_categories(self):
        r = self.tmp
        mk(r, r"A\Movie1\movie1.mkv", 2 * MB)
        mk(r, r"A\Movie1\movie1.srt", 1000)       # under the size limit: ignored for matching
        mk(r, r"B\Movie1\movie1.mkv", 2 * MB)
        mk(r, r"B\Old\Movie1 Copy\movie1.mkv", 2 * MB)
        mk(r, r"A\Show\Season 1\ep1.mkv", 3 * MB)
        mk(r, r"A\Show\Season 1\ep2.mkv", 3 * MB)
        mk(r, r"B\Show\Season 1\ep1.mkv", 3 * MB)
        mk(r, r"A\Doc\x.mkv", 5 * MB)
        mk(r, r"B\Doc\y.mkv", 5 * MB)
        mk(r, r"A\ShowX\Season 2\a.mkv", 6 * MB)  # generic names under differently named parents
        mk(r, r"B\ShowY\Season 2\b.mkv", 6 * MB)

        _, dirs, _, _ = core.scan(r)
        got = summary(analyse(dirs), r)

        self.assertEqual(got, {
            ("same", "Movie1", (r"A\Movie1", r"B\Movie1")),
            ("renamed", "Movie1 | Movie1 Copy", (r"A\Movie1", r"B\Movie1", r"B\Old\Movie1 Copy")),
            ("subset", "Show", (r"A\Show", r"B\Show")),
            ("subset", "Season 1", (r"A\Show\Season 1", r"B\Show\Season 1")),
            ("other", "Doc", (r"A\Doc", r"B\Doc")),
            ("files", "ep1.mkv", (r"A\Show\Season 1\ep1.mkv", r"B\Show\Season 1\ep1.mkv")),
        })

    def test_identical_subtree_is_listed_once(self):
        r = self.tmp
        mk(r, r"P1\Film\film.mkv", 2 * MB)
        mk(r, r"P2\Film\film.mkv", 2 * MB)
        _, dirs, _, _ = core.scan(r)

        collapsed = summary(analyse(dirs), r)
        self.assertEqual(collapsed, {("renamed", "P1 | P2", ("P1", "P2"))})

        expanded = {(c, n) for c, n, _ in summary(analyse(dirs, collapse=False), r)}
        self.assertIn(("same", "Film"), expanded)
        self.assertIn(("files", "film.mkv"), expanded)

    def test_collection_folders_are_optional_in_other(self):
        r = self.tmp
        mk(r, r"Alt\[Coll]\Criminal Woman\cw.mkv", 8 * MB)
        mk(r, r"Movies\[Coll]\Criminal Woman\cw-1080p.mkv", 58 * MB)
        mk(r, r"New\[Coll]\Mako\mako.mkv", 66 * MB)
        mk(r, r"New\[JAPAN]\[Coll]\Mako\mako.mkv", 66 * MB)
        mk(r, r"New\[Coll]\Ballad\a.mkv", 48 * MB)         # so the two New collections differ
        mk(r, r"New\[JAPAN]\[Coll]\Ballad\b.mkv", 13 * MB)
        _, dirs, _, _ = core.scan(r)

        names = {(g.cat, g.name) for g in analyse(dirs)}
        self.assertIn(("same", "Mako"), names)  # not swallowed by the differing [Coll] folders
        self.assertIn(("other", "Criminal Woman"), names)
        self.assertNotIn(("other", "[Coll]"), names)
        self.assertIn(("other", "[Coll]"), {(g.cat, g.name) for g in analyse(dirs, containers=True)})

    def test_folder_is_not_compared_with_its_own_subfolder(self):
        r = self.tmp
        mk(r, r"4K\Film (2025)\Film (2025)\film.mkv", 3 * MB)
        mk(r, r"4K\Film (2025)\Sequel (2026)\sequel.mkv", 4 * MB)
        mk(r, r"Movies\Film (2025)\film-1080p.mkv", 2 * MB)
        _, dirs, _, _ = core.scan(r)
        self.assertEqual({(g.cat, g.name, tuple(os.path.relpath(m.path, r) for m in g.members))
                          for g in analyse(dirs) if g.name == "Film (2025)"},
                         {("other", "Film (2025)", (r"4K\Film (2025)", r"Movies\Film (2025)"))})

    def test_derivatives_match_anywhere_and_mark_the_original(self):
        r = self.tmp
        mk(r, r"Movies\Film (2010)\Film.2010.mkv", 8 * MB)
        mk(r, r"Encodes\Film.2010.x265.mkv", 3 * MB)
        mk(r, r"Music\Album\01 Song.flac", 30 * MB)
        mk(r, r"Phone\01 Song.mp3", 6 * MB)
        mk(r, r"Movies\Other.mkv", 4 * MB)
        mk(r, r"Movies\x265 Explained.mkv", 2 * MB)  # no separator before the tag: not a derivative
        _, dirs, _, _ = core.scan(r)
        gen = re.compile(core.DEFAULT_GENERIC, re.I)
        groups = [g for g in core.analyse(dirs, {c: MB for c, _ in core.CATS}, gen, True, False,
                                          core.parse_rules(core.DEFAULT_DERIVE)) if g.cat == "derived"]
        self.assertEqual(summary(groups, r), {
            ("derived", "01 Song.flac | 01 Song.mp3", (r"Music\Album\01 Song.flac", r"Phone\01 Song.mp3")),
            ("derived", "Film.2010.mkv | Film.2010.x265.mkv",
             (r"Encodes\Film.2010.x265.mkv", r"Movies\Film (2010)\Film.2010.mkv"))})
        film = next(g for g in groups if g.name.startswith("Film"))
        self.assertEqual([m.name for m in film.originals], ["Film.2010.mkv"])
        self.assertEqual(film.reclaim, 3 * MB)

    def test_derivative_rules_syntax(self):
        rules = core.parse_rules("# comment\n\n  sample  \n" + r"(\d+)p => \1")
        self.assertEqual(core.derive_key("Film.Sample.1080p.mkv", rules), "film..1080.mkv")
        default = core.parse_rules(core.DEFAULT_DERIVE)
        for name, key in [("Film [1080p.x265].mkv", "film [1080p].mkv"), ("Film (2010) [x265].mkv", "film (2010).mkv"),
                          ("Interview x265.mkv", "interview.mkv"), ("Film.H.264-GRP.mkv", "film-grp.mkv"),
                          ("x265 Explained.mkv", "x265 explained.mkv")]:
            self.assertEqual(core.derive_key(name, default), key)
        for bad in ("(", r"a => \2"):
            with self.assertRaisesRegex(ValueError, "line 1"):
                core.parse_rules(bad)

    def test_hard_links_are_not_duplicates(self):
        r = self.tmp
        a = mk(r, r"A\clip.mp4", 4 * MB)
        os.makedirs(os.path.join(r, "B"))
        os.link(a, os.path.join(r, "B", "clip.mp4"))
        _, dirs, _, _ = core.scan(r)
        self.assertEqual([g for g in analyse(dirs) if g.cat == "files"], [])

    def test_first_mb_hash_separates_different_contents(self):
        r = self.tmp
        mk(r, r"X\Same\movie.mkv", 3 * MB)
        mk(r, r"Y\Same\movie.mkv", 3 * MB)
        mk(r, r"X\Retagged\movie.mkv", 3 * MB, b"TAG-v1")
        mk(r, r"Y\Retagged\movie.mkv", 3 * MB, b"TAG-v2")
        mk(r, r"X\Unique\only.mkv", 2 * MB)
        _, dirs, _, _ = core.scan(r)

        self.assertEqual(core.hash_candidates(dirs), 4)  # the unique file is never read
        got = {(g.cat, g.name) for g in analyse(dirs)}
        self.assertIn(("same", "Same"), got)
        self.assertIn(("other", "Retagged"), got)
        self.assertNotIn(("same", "Retagged"), got)


class UniquePathTests(CoreTest):
    def test_collision_adds_parent_name_then_a_number(self):
        d = self.tmp
        os.makedirs(os.path.join(d, "Season 1"))
        taken = set()
        for want in ("Season 1 (Buffy)", "Season 1 (Buffy) (dup 2)"):
            p = core.unique_path(os.path.join(d, "Season 1"), True, "Buffy", taken)
            self.assertEqual(p, os.path.join(d, want))
            taken.add(p.lower())
        self.assertEqual(core.unique_path(os.path.join(d, "ep1.mkv"), False, "Buffy"), os.path.join(d, "ep1.mkv"))
        mk(d, "ep1.mkv", 1)
        self.assertEqual(core.unique_path(os.path.join(d, "ep1.mkv"), False, "Buffy"), os.path.join(d, "ep1 (Buffy).mkv"))
        self.assertEqual(core.unique_path(os.path.join(d, "ep1.mkv"), False), os.path.join(d, "ep1 (dup 2).mkv"))


class SafeMoveTests(CoreTest):
    def cross_drive(self):
        """Make os.rename behave as if dest were on another drive."""
        err = OSError(None, "not the same device", None, core.ERROR_NOT_SAME_DEVICE)
        return mock.patch.object(core.os, "rename", side_effect=err)

    def test_failed_copy_leaves_no_partial_file(self):
        src = mk(self.tmp, r"a\film.mkv", 2 * MB)
        dest = os.path.join(self.tmp, "b", "film.mkv")
        os.makedirs(os.path.dirname(dest))

        def broken_copy(s, d, **kw):
            with open(d, "wb") as f:
                f.write(b"half")
            raise OSError("disk full")
        with self.cross_drive(), mock.patch.object(core.shutil, "copy2", side_effect=broken_copy):
            with self.assertRaises(OSError):
                core.safe_move(src, dest)
        self.assertTrue(os.path.exists(src))
        self.assertFalse(os.path.exists(dest))

    def test_cross_drive_folder_move(self):
        src = os.path.dirname(mk(self.tmp, r"a\Film\film.mkv", 2 * MB))
        dest = os.path.join(self.tmp, "b", "Film")
        os.makedirs(os.path.dirname(dest))
        with self.cross_drive():
            core.safe_move(src, dest)
        self.assertFalse(os.path.exists(src))
        self.assertEqual(os.path.getsize(os.path.join(dest, "film.mkv")), 2 * MB)


if __name__ == "__main__":
    unittest.main()

"""Dupe Finder core: scanning (junction-aware), duplicate analysis and file operations.
Used by dupefinder.py, which provides the UI."""

import ctypes
import hashlib
import heapq
import itertools
import os
import re
import shutil
import stat
from collections import Counter, defaultdict
from ctypes import wintypes

REPARSE_POINT = 0x400
SKIP_DIRS = {"$recycle.bin", "system volume information"}
CATS = [
    ("same", "Identical folders"),
    ("subset", "Same name, one a subset"),
    ("other", "Same name, different contents"),
    ("renamed", "Renamed folders, same contents"),
    ("files", "Files: same name & size"),
    ("derived", "Derivative files"),
]
CAT_SHORT = {"files": "File", "same": "Identical", "subset": "Subset",
             "other": "Differs", "renamed": "Renamed", "derived": "Derived"}
CAT_ORDER = {c: i for i, (c, _) in enumerate(CATS)}
# Folders with names like these are only compared with folders whose parent
# has the same name too, otherwise every "Season 1" matches every other one.
DEFAULT_GENERIC = (r"^(season ?\d+|s\d+|specials?|extras?|featurettes?|subs?|subtitles?|"
                   r"samples?|bonus|trailers?|behind the scenes|deleted scenes|cd ?\d+|"
                   r"dis[ck] ?\d+|artwork|covers?|scans?|other|misc|new folder)$")
# Rewrites that turn a derivative's file name into its original's: "pattern => replacement",
# one per line. Files whose rewritten names match are grouped as derivatives of each other.
DEFAULT_DERIVE = r"""# One rule per line: pattern => replacement. Patterns are regexes (case-insensitive);
# a line without "=>" deletes what it matches. Lines starting with # are ignored.
\s*[._-]?(?<=[\W_])(x26[45]|h\.?26[45]|hevc)\b
# tidy up brackets that are left empty, e.g. "Film [x265].mkv"
\s*(\[\]|\(\))
\.mp3$ => .flac
"""


def parse_rules(text):
    """Derivative rules as [(regex, replacement)]; ValueError names the bad line."""
    rules = []
    for k, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pat, _, repl = (x.strip() for x in line.partition("=>"))
        try:
            rx = re.compile(pat, re.I)
            # The empty alternative always matches, so this checks the replacement's group references.
            re.compile(f"(?:{pat})|", re.I).sub(repl, "")
        except (re.error, IndexError) as e:
            raise ValueError(f"derivative rule on line {k} ({line}): {e}") from None
        rules.append((rx, repl))
    return rules


def derive_key(name, rules):
    for rx, repl in rules:
        name = rx.sub(repl, name)
    return name.lower()


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# ---------------------------------------------------------------- model

class DirNode:
    __slots__ = ("name", "path", "parent", "dirs", "files", "link", "blocked", "size", "nfiles")
    is_dir = True

    def __init__(self, name, path, parent):
        self.name, self.path, self.parent = name, path, parent
        self.dirs, self.files = [], []
        self.link = False      # this folder is a junction/symlink
        self.blocked = False   # is or contains a link/alias/unreadable folder: no whole-folder ops
        self.size = self.nfiles = 0


class FileNode:
    __slots__ = ("name", "size", "parent", "h")
    is_dir = False

    def __init__(self, name, size, parent):
        self.name, self.size, self.parent = name, size, parent
        self.h = None  # hash of the first MB; only set for files that might have a duplicate

    @property
    def path(self):
        return os.path.join(self.parent.path, self.name)


def _block(node):
    while node is not None and not node.blocked:
        node.blocked = True
        node = node.parent


def normalize_roots(roots):
    """Absolute, de-duplicated folders to scan. A folder inside another one on the list
    (after resolving junctions) is dropped, since it's scanned as part of that one.
    Returns (kept, dropped)."""
    real = [(os.path.abspath(r), os.path.realpath(os.path.abspath(r)).lower().rstrip("\\") + "\\") for r in roots]
    kept, dropped = [], []
    for a, ra in real:
        if any(ra != rb and ra.startswith(rb) for _, rb in real) or any(ra == rb for _, rb in kept):
            dropped.append(a)
        else:
            kept.append((a, ra))
    return [a for a, _ in kept], dropped


def scan(roots, progress=None):
    """Walk one or more folders, following junctions. They hang off an invisible top
    folder (name and path ""), so duplicates are found across them. Each physical folder
    is scanned once; a second path to an already-seen folder (junction alias or loop) is
    skipped. Junctions are followed only after all ordinary folders, shortest target
    first, so a junction into the middle of a tree that is also reached some other way
    becomes the alias."""
    if isinstance(roots, str):
        roots = [roots]
    top = DirNode("", "", None)
    ids, visited = {}, set()
    errors, aliases = [], []
    stack, links, count, seq = [], [], 0, itertools.count()
    for root in reversed(roots):  # the stack pops the first folder first
        root = os.path.abspath(root)
        key = os.path.realpath(root).lower()
        if key in visited:
            aliases.append(f"{root}  ->  {key}")
            continue
        visited.add(key)
        node = DirNode(os.path.basename(root.rstrip("\\/")) or root, root, top)
        ids[node] = key
        top.dirs.insert(0, node)
        if os.path.islink(root) or os.path.isjunction(root):
            node.link = True
            _block(node)
        stack.append(node)
    while stack or links:
        if not stack:
            _, key, _, parent, name, path = heapq.heappop(links)
            if key in visited:
                aliases.append(f"{path}  ->  {key}")
                _block(parent)
                continue
            visited.add(key)
            child = DirNode(name, path, parent)
            ids[child] = key
            parent.dirs.append(child)
            child.link = True
            _block(child)
            stack.append(child)
        node = stack.pop()
        count += 1
        if progress and count % 250 == 0:
            progress(count, node.path)
        try:
            entries = list(os.scandir(node.path))
        except OSError as e:
            errors.append(f"{node.path}: {e}")
            _block(node)
            continue
        for e in entries:
            try:
                if e.is_dir():
                    if e.name.lower() in SKIP_DIRS:
                        continue
                    if e.is_symlink() or e.stat(follow_symlinks=False).st_file_attributes & REPARSE_POINT:
                        key = os.path.realpath(e.path).lower()
                        heapq.heappush(links, (len(key), key, next(seq), node, e.name, e.path))
                        continue
                    key = os.path.join(ids[node], e.name.lower())
                    if key in visited:
                        aliases.append(f"{e.path}  ->  {key}")
                        _block(node)
                        continue
                    visited.add(key)
                    child = DirNode(e.name, e.path, node)
                    ids[child] = key
                    node.dirs.append(child)
                    stack.append(child)
                elif e.is_symlink():
                    _block(node)
                else:
                    node.files.append(FileNode(e.name, e.stat().st_size, node))
            except OSError as ex:
                errors.append(f"{e.path}: {ex}")
                _block(node)
    return top, finalize(top), errors, aliases


def finalize(top):
    """Recompute folder totals; returns all folders, parents before children."""
    order, stack = [], [top]
    while stack:
        d = stack.pop()
        order.append(d)
        stack.extend(d.dirs)
    for d in reversed(order):
        d.size = sum(f.size for f in d.files) + sum(c.size for c in d.dirs)
        d.nfiles = len(d.files) + sum(c.nfiles for c in d.dirs)
    return order


def ancestors(n):
    n = n.parent
    while n is not None:
        yield n
        n = n.parent


def detach(n):
    if n.parent is not None:
        siblings = n.parent.dirs if n.is_dir else n.parent.files
        if n in siblings:
            siblings.remove(n)


# ---------------------------------------------------------------- analysis

class Group:
    __slots__ = ("cat", "members", "name", "size", "reclaim", "min_size", "originals")

    def __init__(self, cat, members, min_size, reclaim=None, originals=()):
        # Ordered by path, so a given location is always on the same side across groups.
        members = sorted(members, key=lambda m: m.path.lower())
        self.cat, self.members, self.min_size = cat, members, min_size
        self.originals = set(originals)  # derived groups: the members the rules leave unchanged
        self.name = " | ".join(sorted({m.name for m in members}, key=str.lower))
        # Size is the total across all copies; reclaim defaults to all but the largest.
        sizes = [m.size for m in members]
        self.size = sum(sizes)
        self.reclaim = self.size - max(sizes) if reclaim is None else reclaim


def compute_sigs(all_dirs, t):
    """Merkle-style signature of each folder's contents (relative names + sizes of
    files >= t bytes). None when the folder has no such files."""
    sig = {}
    for d in reversed(all_dirs):
        parts = [("f", f.name.lower(), f.size, f.h) for f in d.files if f.size >= t]
        parts += [("d", c.name.lower(), sig[c]) for c in d.dirs if sig[c]]
        if parts:
            parts.sort()
            sig[d] = hashlib.sha1(repr(parts).encode()).digest()
        else:
            sig[d] = None
    return sig


def fileset(d, t):
    out, stack, base = set(), [d], len(d.path)
    while stack:
        x = stack.pop()
        rel = x.path[base:].lstrip("\\/")
        for f in x.files:
            if f.size >= t:
                out.add((os.path.join(rel, f.name).lower(), f.size, f.h))
        stack.extend(x.dirs)
    return out


HASH_BYTES = 1024 * 1024
_hashes = {}  # (path, size) -> hash, so re-read folders don't re-hash unchanged files


def hash_candidates(all_dirs, progress=None):
    """Hash the first MB of every file whose name and size match at least one other
    file; only those can be duplicates, so the rest of the library is never read."""
    by = defaultdict(list)
    for d in all_dirs:
        for f in d.files:
            by[(f.name.lower(), f.size)].append(f)
    todo = [f for fl in by.values() if len(fl) > 1 for f in fl if f.h is None]
    for k, f in enumerate(todo, 1):
        p = f.path
        if progress and k % 20 == 0:
            progress(k, len(todo), p)
        key = (p.lower(), f.size)
        if key not in _hashes:
            try:
                with open(p, "rb") as fh:
                    _hashes[key] = hashlib.blake2b(fh.read(HASH_BYTES), digest_size=16).digest()
            except OSError:
                _hashes[key] = "unreadable:" + p.lower()  # never equal to anything else
        f.h = _hashes[key]
    return len(todo)


_idents = {}


def file_ident(f):
    """Physical identity, so hard links of one file aren't reported as copies."""
    p = f.path
    if p not in _idents:
        try:
            st = os.stat(p)
            _idents[p] = (st.st_dev, st.st_ino) if st.st_ino else p.lower()
        except OSError:
            _idents[p] = p.lower()
    return _idents[p]


def analyse(all_dirs, mins, generic_re, hide_covered, show_containers=False, derive_rules=()):
    sig_cache = {}

    def sigs(t):
        if t not in sig_cache:
            sig_cache[t] = compute_sigs(all_dirs, t)
        return sig_cache[t]

    def key(d):
        name = d.name.lower()
        if generic_re and d.parent is not None and generic_re.match(name):
            return d.parent.name.lower() + "\\" + name
        return name

    def covered(parents, sig):
        # The parents are identical copies of each other, so their group (Identical or
        # Renamed) already covers these items: only the top of an identical subtree is listed.
        if not hide_covered or any(p is None for p in parents):
            return False
        if len({id(p) for p in parents}) < len(parents):
            return False
        s = {sig[p] for p in parents}
        return len(s) == 1 and None not in s

    groups = []

    t = mins["files"]
    sig = sigs(t)
    by = defaultdict(list)
    for d in all_dirs:
        for f in d.files:
            if f.size >= t:
                by[(f.name.lower(), f.size, f.h)].append(f)
    for fl in by.values():
        if len(fl) < 2 or covered([f.parent for f in fl], sig):
            continue
        uniq = {}
        for f in fl:
            uniq.setdefault(file_ident(f), f)
        if len(uniq) >= 2:
            groups.append(Group("files", list(uniq.values()), t))

    t = mins["same"]
    sig = sigs(t)
    by = defaultdict(list)
    for d in all_dirs:
        if sig[d] and d.parent is not None:
            by[(d.name.lower(), sig[d])].append(d)
    for ms in by.values():
        if len(ms) >= 2 and not covered([m.parent for m in ms], sig):
            groups.append(Group("same", ms, t))

    t = mins["renamed"]
    sig = sigs(t)
    by = defaultdict(list)
    for d in all_dirs:
        if sig[d] and d.parent is not None:
            by[sig[d]].append(d)
    for ms in by.values():
        if len(ms) >= 2 and len({m.name.lower() for m in ms}) >= 2 \
                and not covered([m.parent for m in ms], sig):
            groups.append(Group("renamed", ms, t))

    for cat in ("subset", "other"):
        t = mins[cat]
        sig = sigs(t)
        by = defaultdict(list)
        for d in all_dirs:
            if sig[d] and d.parent is not None:
                by[key(d)].append(d)
        for ms in by.values():
            # A folder nested inside another member (Film\Film) is part of that member,
            # not a separate copy: comparing them would also let Consolidate move a folder into itself.
            ids = {id(m) for m in ms}
            ms = [m for m in ms if not any(id(a) in ids for a in ancestors(m))]
            if len(ms) < 2 or len({sig[m] for m in ms}) < 2 or covered([m.parent for m in ms], sig):
                continue
            # Collection/genre folders (no files of their own) differ in bulk; their
            # contents are compared as groups of their own anyway.
            if cat == "other" and not show_containers and \
                    not any(f.size >= t for m in ms for f in m.files):
                continue
            sets = [fileset(m, t) for m in ms]
            big = max(sets, key=len)
            if all(s <= big for s in sets) == (cat == "subset"):
                # Reclaimable = extra copies of files present at the same relative path.
                counts = Counter(x for s in sets for x in s)
                groups.append(Group(cat, ms, t, sum(size * (c - 1) for (_, size, _), c in counts.items())))

    # Derivatives: files anywhere whose names the rules rewrite to the same thing.
    if derive_rules:
        t = mins["derived"]
        by = defaultdict(list)
        for d in all_dirs:
            for f in d.files:
                if f.size >= t:
                    by[derive_key(f.name, derive_rules)].append((f.name.lower(), f))
        for key, fl in by.items():
            if len({name for name, _ in fl}) < 2:
                continue
            uniq = {}
            for _, f in fl:
                uniq.setdefault(file_ident(f), f)
            ms = list(uniq.values())
            orig = [f for f in ms if f.name.lower() == key]
            # Reclaimable = the derivatives, when there's an original to keep.
            reclaim = sum(f.size for f in ms if f not in orig) if orig else None
            groups.append(Group("derived", ms, t, reclaim, orig))
    return groups


def build_rows(members):
    """Rows of (depth, is_dir, [node or None per member]) aligning the members' trees."""
    if not members[0].is_dir:
        return [(0, False, list(members))]
    rows = []

    def rec(nodes, depth):
        rows.append((depth, True, nodes))
        dmaps = [{c.name.lower(): c for c in n.dirs} if n else {} for n in nodes]
        fmaps = [{f.name.lower(): f for f in n.files} if n else {} for n in nodes]
        for k in sorted(set().union(*dmaps)):
            rec([m.get(k) for m in dmaps], depth + 1)
        for k in sorted(set().union(*fmaps)):
            rows.append((depth + 1, False, [m.get(k) for m in fmaps]))

    rec(list(members), 0)
    return rows


# ---------------------------------------------------------------- file operations

class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def recycle_path(path):
    op = SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = path + "\0"  # double-null terminated list
    # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI | WANTNUKEWARNING (asks if it can't recycle)
    op.fFlags = 0x40 | 0x10 | 0x4 | 0x400 | 0x4000
    r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if r:
        raise OSError(f"SHFileOperation error 0x{r:x}")
    if op.fAnyOperationsAborted:
        raise OSError("cancelled")


def _clear_readonly(func, p, exc):
    os.chmod(p, stat.S_IWRITE)
    func(p)


def remove_path(path):
    if os.path.isdir(path):
        shutil.rmtree(path, onexc=_clear_readonly)
    else:
        try:
            os.remove(path)
        except PermissionError:
            os.chmod(path, stat.S_IWRITE)
            os.remove(path)


ERROR_NOT_SAME_DEVICE = 17


def safe_move(src, dest):
    """Move src to dest, which must not exist yet. On the same drive it's a rename.
    Across drives it copies, and removes the original only once the copy is complete.
    A failed copy is cleaned up, so nothing half-copied is left behind."""
    try:
        os.rename(src, dest)
        return
    except OSError as e:
        if getattr(e, "winerror", None) != ERROR_NOT_SAME_DEVICE:
            raise
    try:
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dest, symlinks=True)
        else:
            shutil.copy2(src, dest)
    except BaseException:
        if os.path.lexists(dest):  # it didn't exist before, so this is our partial copy
            try:
                remove_path(dest)
            except OSError:
                pass
        raise
    try:
        remove_path(src)
    except OSError as e:
        raise OSError(f"copied to {dest}, but the original could not be fully removed ({e}); "
                      "remove what's left of it by hand") from e


def unique_path(p, is_dir, tag="", taken=()):
    """p, or if that's in use, p with " (tag)" added (e.g. the parent folder's name),
    then " (dup N)" as well. taken holds lowercased paths already promised to other items."""
    def free(q):
        return not os.path.lexists(q) and q.lower() not in taken

    if free(p):
        return p
    base, ext = (p, "") if is_dir else os.path.splitext(p)
    if tag:
        base = f"{base} ({tag})"
        if free(base + ext):
            return base + ext
    k = 2
    while not free(f"{base} (dup {k}){ext}"):
        k += 1
    return f"{base} (dup {k}){ext}"



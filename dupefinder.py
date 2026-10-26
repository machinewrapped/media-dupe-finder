"""Dupe Finder: a small native window picks the root, scans and applies
changes with progress; the selection UI is a local web page that opens when the scan is done.
Run: python dupefinder.py [root]"""

import ctypes
import datetime
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import core
from core import (CAT_SHORT, CATS, DEFAULT_DERIVE, DEFAULT_GENERIC, _block, _idents, analyse, build_rows,
                  detach, finalize, hash_candidates, human, normalize_roots, parse_rules, recycle_path, remove_path, safe_move, scan,
                  unique_path)

HERE = os.path.dirname(os.path.abspath(__file__))
MB = 1024 * 1024
OPS = ("move", "delete", "merge")  # merge = move into another copy, set by "Consolidate here"
CONSOLIDATE_CATS = ("subset", "other")
PREFS_PATH = os.path.join(os.environ.get("APPDATA") or HERE, "media-dupe-finder", "prefs.json")


def still_there(path, size):
    try:
        return os.path.getsize(path) == size
    except OSError:
        return False


def result_summary(done, warned, failed):
    return (f"{done} operations done" + (f", {warned} with warnings" if warned else "")
            + f", {failed} failed.")


def load_prefs():
    """Last scanned folder and filter settings, remembered between runs."""
    try:
        with open(PREFS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_prefs(**changes):
    prefs = load_prefs()
    prefs.update(changes)
    try:
        os.makedirs(os.path.dirname(PREFS_PATH), exist_ok=True)
        with open(PREFS_PATH, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2)
    except OSError:
        pass


def remove_empty_dirs(path):
    """Remove folders under and including path that are (now) empty, bottom-up.
    Junctions and symlinks are never entered or removed. Returns the removed paths."""
    removed = []

    def rec(p):
        try:
            entries = list(os.scandir(p))
        except OSError:
            return False
        empty = True
        for e in entries:
            if e.is_dir(follow_symlinks=False) and not e.is_junction() and not e.is_symlink():
                empty = rec(e.path) and empty
            else:
                empty = False
        if empty:
            try:
                os.rmdir(p)
                removed.append(p)
                return True
            except OSError:
                pass
        return False

    if not (os.path.islink(path) or os.path.isjunction(path)):
        rec(path)
    return removed


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------- model shared by window and server

class Model:
    """Scan results, analysis and selections. Server threads and the Tk thread both use
    it, always under self.lock; file operations themselves run outside the lock."""

    def __init__(self):
        self.lock = threading.RLock()
        self.top, self.all_dirs, self.scan_roots, self.groups = None, [], [], []
        self.actions = {}  # node -> "move" | "delete" | "merge" (explicit selections only)
        self.merge_dest = {}  # node -> where a "merge" moves it
        self.keep_ref = {}  # duplicate deleted by consolidation -> the copy it relies on being kept
        self.merges = {}  # consolidation target copy -> {"sources", "nodes", "conflicts"}
        self.ids, self.nodes = {}, {}  # node <-> integer id used by the page
        self.settings = {"min_mb": 1.0, "generic": DEFAULT_GENERIC, "collapse": True, "containers": False,
                         "derive": DEFAULT_DERIVE}
        self.settings.update({k: v for k, v in load_prefs().get("filters", {}).items() if k in self.settings})
        self.version = 0  # bumped whenever the groups change; the page reloads on change
        self.busy = ""    # "", "scan" or "apply"
        self.status = "Choose a folder and press Scan in the Dupe Finder window."
        self.result, self.result_seq = None, 0
        self.on_commit = None

    def nid(self, n):
        i = self.ids.get(n)
        if i is None:
            i = self.ids[n] = len(self.nodes) + 1
            self.nodes[i] = n
        return i

    def set_scan(self, roots, top, all_dirs):
        self.scan_roots, self.top, self.all_dirs = roots, top, all_dirs
        self.actions.clear()
        self.merge_dest.clear()
        self.keep_ref.clear()
        self.merges.clear()
        self.ids.clear()
        self.nodes.clear()
        _idents.clear()
        self.reanalyse()

    def reanalyse(self):
        s = self.settings
        try:
            t = int(float(s["min_mb"] or 0) * MB)
            gen = re.compile(s["generic"], re.I) if s["generic"].strip() else None
            rules = parse_rules(s["derive"])
        except (ValueError, re.error) as e:
            raise ApiError(400, f"Bad setting: {e}")
        if self.top is not None:
            self.groups = analyse(self.all_dirs, {c: t for c, _ in CATS}, gen, s["collapse"], s["containers"], rules)
        self.version += 1

    # ---- selections

    def inherited(self, n):
        p = n.parent
        while p is not None:
            if p in self.actions:
                return self.actions[p]
            p = p.parent
        return None

    def effective(self, n):
        return self.actions.get(n) or self.inherited(n)

    @staticmethod
    def is_under(n, ancestor):
        p = n.parent
        while p is not None:
            if p is ancestor:
                return True
            p = p.parent
        return False

    def planned_ops(self):
        return sorted(((n, op) for n, op in self.actions.items() if not self.inherited(n)),
                      key=lambda x: x[0].path.lower())

    def opcount(self):
        ops = self.planned_ops()
        parts = []
        for op in OPS:
            sel = [n for n, o in ops if o == op]
            if sel:
                parts.append(f"{len(sel)} to {op} ({human(sum(n.size for n in sel))})")
        return ", ".join(parts) or "Nothing selected"

    def marked(self, g):
        if any(m in self.merges for m in g.members):
            return len(g.members)
        return sum(1 for m in g.members if self.effective(m))

    def toggle(self, n, op):
        if op == "merge":  # the Merge button only switches a merge off
            if self.actions.get(n) == "merge":
                del self.actions[n]
            return ""
        if n.is_dir and n.blocked:
            return "That folder is or contains a junction; select the folders and files inside it instead."
        if self.inherited(n):
            return "Already covered by an operation on a parent folder; change it there."
        if self.actions.get(n) == op:
            del self.actions[n]
        else:
            self.actions[n] = op
            if n.is_dir:
                for k in [k for k in self.actions if k is not n and self.is_under(k, n)]:
                    del self.actions[k]
        return ""

    # ---- payloads for the page

    def state(self):
        return {"version": self.version, "busy": self.busy, "status": self.status,
                "scanned": self.top is not None, "settings": self.settings,
                "opcount": self.opcount(), "result": self.result}

    def groups_payload(self):
        out = []
        for i, g in enumerate(self.groups):
            paths = [m.path for m in g.members]
            out.append({"i": i, "cat": g.cat, "key": g.cat + "|" + "|".join(sorted(p.lower() for p in paths)),
                        "name": g.name, "copies": len(g.members), "size": g.size, "sizeH": human(g.size),
                        "reclaim": g.reclaim, "reclaimH": human(g.reclaim), "marked": self.marked(g),
                        "paths": paths})
        return out

    def marked_map(self):
        return {i: self.marked(g) for i, g in enumerate(self.groups)}

    def cell(self, nd):
        blk = ""
        if nd.is_dir and nd.blocked:
            blk = ("This folder is a junction" if nd.link else "This folder contains a junction") + \
                  ": select the folders and files inside it instead"
        size = f"{nd.size:,} bytes" + (f" in {nd.nfiles} files" if nd.is_dir else "")
        return {"id": self.nid(nd), "name": nd.name + (" (junction)" if nd.is_dir and nd.link else ""),
                "h": human(nd.size), "tip": f"{nd.name}\n{nd.path}\n{size}",
                "act": self.actions.get(nd, ""), "inh": self.inherited(nd) or "", "blk": blk}

    def detail(self, i):
        try:
            g = self.groups[i]
        except (IndexError, TypeError):
            raise ApiError(404, "That group no longer exists; the list has been refreshed.")
        rows = []
        for depth, is_dir, nodes in build_rows(g.members):
            present = [nd for nd in nodes if nd is not None]
            # Same size but the first MB differs: not really the same file.
            cdiff = (not is_dir and len(present) > 1 and len({nd.size for nd in present}) == 1
                     and len({nd.h for nd in present}) > 1)
            rows.append({"d": depth, "dir": is_dir,
                         "diff": len(present) < len(nodes) or len({nd.size for nd in present}) > 1 or cdiff,
                         "cdiff": cdiff,
                         "small": not is_dir and all(nd.size < g.min_size for nd in present),
                         "c": [self.cell(nd) if nd is not None else None for nd in nodes]})
        members = [{"where": (os.path.dirname(m.path.rstrip("\\")) or m.path).rstrip("\\") + "\\",
                    "path": m.path, "target": m in self.merges, "orig": m in g.originals} for m in g.members]
        return {"i": i, "members": members, "rows": rows, "consolidate": g.cat in CONSOLIDATE_CATS}

    # ---- consolidation: merge the other copies of a group into one of them

    def consolidate(self, i, k):
        try:
            g = self.groups[i]
            target = g.members[k]
        except (IndexError, TypeError):
            raise ApiError(404, "That group no longer exists; the list has been refreshed.")
        if g.cat not in CONSOLIDATE_CATS or not target.is_dir:
            raise ApiError(400, "Consolidate only works on folder groups.")
        if target in self.merges:
            self._unmerge(target)
            return "Consolidation undone."
        for m in g.members:
            if m in self.merges:
                self._unmerge(m)
        if self.effective(target):
            return "This copy is itself selected to be moved or deleted; clear that first."
        sources = [m for m in g.members if m is not target]
        for s in sources:
            if self.inherited(s):
                return f"A parent folder of {s.path} is already selected; clear that first."
            if self.is_under(s, target) or self.is_under(target, s):
                return "One copy is inside the other; consolidate these by hand."
        for n in [n for n in self.actions if any(n is s or self.is_under(n, s) for s in sources)]:
            del self.actions[n]
        nodes, conflicts = [], []

        def put(n, op, dest=None, keep=None):
            self.actions[n] = op
            nodes.append(n)
            if dest:
                self.merge_dest[n] = dest
            if keep:
                self.keep_ref[n] = keep

        def walk(src, tgt, tpath):
            tf = {f.name.lower(): f for f in tgt.files} if tgt else {}
            td = {d.name.lower(): d for d in tgt.dirs} if tgt else {}
            for f in src.files:
                t, key = tf.get(f.name.lower()), f.name.lower()
                if key in td or (t is not None and (t.size, t.h) != (f.size, f.h)):
                    conflicts.append(f.path)
                elif t is None:
                    put(f, "merge", os.path.join(tpath, f.name))
                else:
                    put(f, "delete", keep=t)
            for d in src.dirs:
                t, key = td.get(d.name.lower()), d.name.lower()
                if key in tf:
                    conflicts.append(d.path + "\\")
                elif t is None and not d.blocked:
                    put(d, "merge", os.path.join(tpath, d.name))
                else:
                    walk(d, t, os.path.join(tpath, d.name))

        for s in sources:
            walk(s, target, target.path)
        self.merges[target] = {"sources": sources, "nodes": nodes, "conflicts": conflicts}
        merging = sum(1 for n in nodes if self.actions[n] == "merge")
        dupes = len(nodes) - merging
        msg = (f"Consolidating into {target.path}: {merging} to merge in, "
               f"{dupes} duplicate{'' if dupes == 1 else 's'} to delete")
        return msg + (f", {len(conflicts)} that differ{'s' if len(conflicts) == 1 else ''} left in place."
                      if conflicts else ".")

    def _unmerge(self, target):
        for n in self.merges.pop(target)["nodes"]:
            if self.actions.get(n) in ("merge", "delete"):
                del self.actions[n]
            self.merge_dest.pop(n, None)
            self.keep_ref.pop(n, None)

    def refresh_subtree(self, node):
        """Re-read a folder from disk after files were merged into or out of it."""
        try:
            vtop, _, _, _ = scan(node.path)
        except OSError:
            return
        if not vtop.dirs:
            return
        sub = vtop.dirs[0]
        node.dirs, node.files = sub.dirs, sub.files
        for c in node.dirs + node.files:
            c.parent = node
        if sub.blocked:
            _block(node)

    # ---- commit

    def move_dest(self, n, mode, folder, taken):
        if mode == "drive":
            drive, rest = os.path.splitdrive(os.path.realpath(n.path))
            return os.path.join(drive + os.sep, "_Duplicates", rest.lstrip("\\/"))
        # Flat: <folder>\X. If that name is taken, by something already there or by another item
        # in this plan, the parent folder's name is added: <folder>\Season 1 (Buffy The Vampire Slayer)
        parent = n.parent.name if n.parent is not None else ""
        dest = unique_path(os.path.join(folder, n.name), n.is_dir, parent, taken)
        taken.add(dest.lower())
        return dest

    def plan(self, opts):
        ops = self.planned_ops()
        mode, folder = opts.get("mode", "drive"), (opts.get("folder") or "").strip()
        recycle = bool(opts.get("recycle", True))
        if not ops:
            raise ApiError(400, "Nothing selected.")
        moves = any(op == "move" for _, op in ops)
        if moves and mode == "folder" and not folder:
            raise ApiError(400, "Choose a folder to move items to.")
        warnings, danger = [], False
        for g in self.groups:
            if all(self.effective(m) == "delete" for m in g.members):
                danger = True
                warnings.append(f"ALL {len(g.members)} copies of '{g.name}' ({CAT_SHORT[g.cat]}) will be deleted:\n"
                                + "\n".join(f"    {m.path}" for m in g.members))
        dest_root = os.path.abspath(folder).lower().rstrip("\\") + "\\"
        if moves and mode == "folder" and any(dest_root.startswith(r.lower().rstrip("\\") + "\\") for r in self.scan_roots):
            warnings.append("The move folder is inside a scanned folder, so moved items will show up in future scans.")
        for target, rec in self.merges.items():
            if rec["conflicts"]:
                shown = rec["conflicts"][:30]
                warnings.append(f"{len(rec['conflicts'])} item(s) differ from what's already in {target.path}\\ "
                                "and will be left where they are:\n" + "\n".join(f"    {p}" for p in shown)
                                + ("\n    …" if len(rec["conflicts"]) > len(shown) else ""))
        plan, rows, totals, taken = [], [], defaultdict(int), set()
        for n, op in ops:
            dest = self.move_dest(n, mode, folder, taken) if op == "move" else self.merge_dest.get(n)
            if op == "merge" and not dest:
                continue
            keep = self.keep_ref.get(n) if op == "delete" else None
            plan.append((n, op, dest, (keep.path, keep.size) if keep else None))
            totals[op] += n.size
            rows.append({"op": op, "size": human(n.size), "path": n.path + ("\\" if n.is_dir else ""),
                         "what": f"folder, {n.nfiles} files" if n.is_dir else "file", "dest": dest})
        cleanup = [s.path for rec in self.merges.values() for s in rec["sources"]]
        head = (f"{len(plan)} operations: " + ", ".join(f"{op} {human(totals[op])}" for op in OPS if op in totals)
                + ". Deletes go " + ("to the Recycle Bin (Windows asks if something can't be recycled)."
                                     if recycle else "nowhere: they are PERMANENT.")
                + (" Afterwards, folders left empty in the consolidated copies are removed." if cleanup else ""))
        return plan, recycle, cleanup, {"head": head, "warnings": warnings, "danger": danger, "ops": rows}

    def finish_apply(self, done, errors, warnings, unselect, logpath):
        for n in done:
            self.actions.pop(n, None)
            self.merge_dest.pop(n, None)
            detach(n)
        for n in unselect:  # skipped for safety: don't leave them selected for next time
            self.actions.pop(n, None)
            self.merge_dest.pop(n, None)
        self.keep_ref.clear()
        for target, rec in self.merges.items():
            self.refresh_subtree(target)
            for s in rec["sources"]:
                if os.path.isdir(s.path):
                    self.refresh_subtree(s)
                elif s.parent is not None and s in s.parent.dirs:
                    detach(s)
        self.merges.clear()
        self.merge_dest = {n: d for n, d in self.merge_dest.items() if n in self.actions}
        self.all_dirs = finalize(self.top)
        hash_candidates(self.all_dirs)  # files re-read from disk, or new name+size matches
        self.reanalyse()
        self.busy = ""
        self.result_seq += 1
        self.result = {"seq": self.result_seq, "done": len(done), "failed": len(errors), "warned": len(warnings),
                       "errors": errors[:50], "warnings": warnings[:50], "log": logpath}
        self.status = result_summary(len(done), len(warnings), len(errors))

    # ---- API dispatch

    def api_get(self, path, q):
        with self.lock:
            if path == "/api/state":
                return self.state()
            if path == "/api/groups":
                return self.groups_payload()
            if path == "/api/group":
                return self.detail(int(q.get("i", ["-1"])[0]))
        raise ApiError(404, "Not found")

    def api_post(self, path, body):
        with self.lock:
            if self.busy:
                raise ApiError(409, "Busy " + ("scanning" if self.busy == "scan" else "applying changes") + "; try again shortly.")
            if self.top is None:
                raise ApiError(409, "Nothing scanned yet.")
            if path == "/api/settings":
                new = {"min_mb": str(body.get("min_mb", 1)), "generic": str(body.get("generic", "")),
                       "collapse": bool(body.get("collapse", True)), "containers": bool(body.get("containers", False)),
                       "derive": str(body.get("derive", self.settings["derive"]))}
                old, self.settings = self.settings, new
                try:
                    self.reanalyse()
                except ApiError:
                    self.settings = old
                    raise
                save_prefs(filters=new)
                return self.state()
            if path == "/api/toggle":
                n = self.nodes.get(body.get("id"))
                if n is None or body.get("op") not in OPS:
                    raise ApiError(404, "Unknown item; reload the page.")
                msg = self.toggle(n, body["op"])
                g = body.get("group")
                return {"msg": msg, "opcount": self.opcount(), "marked": self.marked_map(),
                        "detail": self.detail(g) if g is not None else None}
            if path == "/api/consolidate":
                g = body.get("group")
                msg = self.consolidate(g, body.get("member"))
                return {"msg": msg, "opcount": self.opcount(), "marked": self.marked_map(), "detail": self.detail(g)}
            if path == "/api/clear":
                self.actions.clear()
                self.merge_dest.clear()
                self.keep_ref.clear()
                self.merges.clear()
                return {"opcount": self.opcount(), "marked": self.marked_map()}
            if path == "/api/preview":
                return self.plan(body)[3]
            if path == "/api/commit":
                plan, recycle, cleanup, _ = self.plan(body)
                self.busy, self.status = "apply", f"Applying {len(plan)} operations…"
                self.on_commit(plan, recycle, cleanup)
                return {"ok": True}
            if path == "/api/open":
                n = self.nodes.get(body.get("id"))
                if n is None:
                    raise ApiError(404, "Unknown item")
                if not os.path.lexists(n.path):
                    raise ApiError(404, f"{n.path} no longer exists.")
                try:
                    if n.is_dir:
                        os.startfile(n.path)
                    else:
                        subprocess.Popen(["explorer", "/select,", n.path])
                except OSError as e:
                    raise ApiError(500, f"Couldn't open {n.path}: {e}")
                return {"ok": True}
        raise ApiError(404, "Not found")


# ---------------------------------------------------------------- HTTP server

def make_handler(app):
    model = app.model

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, obj=None, body=None, ctype="application/json"):
            data = body if body is not None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _trusted(self):
            # Localhost only, and a per-run token, so other web pages can't drive the server.
            # The token travels in a custom header, which cross-site requests can't send
            # without a CORS preflight that this server never approves.
            return (self.headers.get("Host") == f"127.0.0.1:{app.port}"
                    and secrets.compare_digest(self.headers.get("X-Token", ""), app.token))

        def _call(self, fn, *args):
            try:
                self._send(200, fn(*args))
            except ApiError as e:
                self._send(e.code, {"error": str(e)})
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                if self.headers.get("Host") != f"127.0.0.1:{app.port}" or \
                        not secrets.compare_digest(parse_qs(u.query).get("t", [""])[0], app.token):
                    return self._send(403, body=b"Forbidden", ctype="text/plain")
                return self._send(200, body=PAGE.replace("__TOKEN__", app.token).encode(), ctype="text/html")
            if not self._trusted():
                return self._send(403, {"error": "Forbidden"})
            self._call(model.api_get, u.path, parse_qs(u.query))

        def do_POST(self):
            origin = self.headers.get("Origin")
            if not self._trusted() or (origin and origin != f"http://127.0.0.1:{app.port}"):
                return self._send(403, {"error": "Forbidden"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "Bad JSON"})
            self._call(model.api_post, urlparse(self.path).path, body)

    return Handler


# ---------------------------------------------------------------- native window

class Launcher(tk.Tk):
    def __init__(self, roots=()):
        super().__init__()
        if isinstance(roots, str):
            roots = [roots]
        self.title("Dupe Finder")
        self.dpi = self.winfo_fpixels("1i") / 96  # fonts scale with the display; pixel sizes don't
        self.geometry(f"{self.px(900)}x{self.px(460)}")
        self.model = Model()
        self.model.on_commit = lambda plan, recycle, cleanup: self.q.put(("apply", plan, recycle, cleanup))
        self.q = queue.Queue()
        self.token = secrets.token_urlsafe(24)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self))
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/?t={self.token}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.opened = False
        self._build(roots)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(100, self._poll)

    def px(self, n):
        return int(n * self.dpi)

    def _build(self, roots):
        f = ttk.Frame(self, padding=self.px(12))
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Folders to scan:").grid(row=0, column=0, sticky="nw", pady=self.px(2))
        lb = ttk.Frame(f)
        lb.grid(row=0, column=1, sticky="we", padx=self.px(6))
        self.roots = tk.Listbox(lb, height=4, selectmode="extended", activestyle="none", exportselection=False)
        rs = ttk.Scrollbar(lb, orient="vertical", command=self.roots.yview)
        self.roots.configure(yscrollcommand=rs.set)
        rs.pack(side="right", fill="y")
        self.roots.pack(fill="both", expand=True)
        for r in roots:
            self.roots.insert("end", os.path.normpath(r))
        self.roots.bind("<Delete>", lambda ev: self._remove_roots())
        bf = ttk.Frame(f)
        bf.grid(row=0, column=2, sticky="n")
        ttk.Button(bf, text="Add…", command=self._add_root).pack(fill="x")
        ttk.Button(bf, text="Remove", command=self._remove_roots).pack(fill="x", pady=(self.px(4), 0))
        self.scan_btn = ttk.Button(f, text="Scan", command=self.start_scan)
        self.scan_btn.grid(row=0, column=3, sticky="n", padx=(self.px(6), 0))
        self.bar = ttk.Progressbar(f, mode="determinate")
        self.bar.grid(row=1, column=0, columnspan=4, sticky="we", pady=(self.px(12), self.px(4)))
        self.status = tk.StringVar(value="Add the folders to search for duplicates (across all of them) and press Scan. "
                                         "The selection page opens in your browser when the scan is done.")
        ttk.Label(f, textvariable=self.status, wraplength=self.px(860)).grid(row=2, column=0, columnspan=4, sticky="w")
        self.open_btn = ttk.Button(f, text="Open selection page", command=self._open_page, state="disabled")
        self.open_btn.grid(row=3, column=0, columnspan=4, sticky="w", pady=self.px(8))
        lf = ttk.Frame(f)
        lf.grid(row=4, column=0, columnspan=4, sticky="nsew")
        f.rowconfigure(4, weight=1)
        self.log = tk.Text(lf, height=8, wrap="none", font=("Consolas", 9), state="disabled")
        ys = ttk.Scrollbar(lf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.log.pack(fill="both", expand=True)

    def _root_list(self):
        return list(self.roots.get(0, "end"))

    def _add_root(self):
        current = self._root_list()
        d = filedialog.askdirectory(initialdir=current[-1] if current else None, mustexist=True)
        if d and os.path.normpath(d).lower() not in (r.lower() for r in current):
            self.roots.insert("end", os.path.normpath(d))

    def _remove_roots(self):
        for i in reversed(self.roots.curselection()):
            self.roots.delete(i)

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _open_page(self):
        webbrowser.open(self.url)

    def _close(self):
        if self.model.busy == "apply" and not messagebox.askyesno(
                "Dupe Finder", "Changes are still being applied. Quit anyway?"):
            return
        self.server.shutdown()
        self.server.server_close()
        for pending in self.tk.call("after", "info"):  # timers would fire into a destroyed window
            self.after_cancel(pending)
        self.destroy()

    def _set_status(self, text):
        self.status.set(text)
        self.model.status = text

    # ---- scan

    def start_scan(self):
        listed = self._root_list()
        if self.model.busy:
            return
        if not listed:
            messagebox.showerror("Dupe Finder", "Add at least one folder to scan.")
            return
        missing = [r for r in listed if not os.path.isdir(r)]
        if missing:
            messagebox.showerror("Dupe Finder", "Not a folder:\n" + "\n".join(missing))
            return
        if self.model.actions and not messagebox.askyesno(
                "Dupe Finder", "Rescanning clears the operations selected on the page. Continue?"):
            return
        save_prefs(roots=listed)
        roots, dropped = normalize_roots(listed)
        for d in dropped:
            self._log(f"Skipping {d}: it's inside (or the same as) another folder on the list.")
        self.model.busy = "scan"
        self.scan_btn.state(["disabled"])
        self.bar.configure(mode="indeterminate")
        self.bar.start(15)
        self._set_status("Scanning…")

        def work():
            try:
                core._hashes.clear()  # files may have changed since the last scan
                res = scan(roots, lambda n, p: self.q.put(("progress", f"Scanning… {n} folders  {p}", None)))
                n = hash_candidates(res[1], lambda k, total, p: self.q.put(
                    ("progress", f"Comparing contents (first MB) of possible duplicates… {k}/{total}  {p}", None)))
                self.q.put(("logline", f"Compared the first MB of {n} files with a name+size match."))
                self.q.put(("scanned", roots, res))
            except Exception as e:
                self.q.put(("scanfail", f"Scan failed: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def _on_scanned(self, roots, res):
        top, all_dirs, errors, aliases = res
        with self.model.lock:
            self.model.set_scan(roots, top, all_dirs)
            self.model.busy = ""
            counts = {c: sum(1 for g in self.model.groups if g.cat == c) for c, _ in CATS}
        self.bar.stop()
        self.bar.configure(mode="determinate", value=100)
        self.scan_btn.state(["!disabled"])
        msg = f"Scanned {len(all_dirs) - 1} folders, {top.nfiles} files, {human(top.size)}."  # minus the invisible top
        self._log(f"{msg}  Groups: " + ", ".join(f"{CAT_SHORT[c]} {n}" for c, n in counts.items()))
        if errors or aliases:
            path = self._write_log("scan", ["UNREADABLE"] + errors + ["", "SKIPPED ALIASES (already reached by another path)"] + aliases)
            self._log(f"{len(errors)} unreadable, {len(aliases)} aliased folders skipped; see {path}")
        self._set_status(msg + "  Make your selections in the browser.")
        self.open_btn.state(["!disabled"])
        if not self.opened:
            self.opened = True
            self._open_page()

    def _write_log(self, kind, lines):
        path = os.path.join(HERE, "logs", f"{kind}-{datetime.datetime.now():%Y%m%d-%H%M%S}.log")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            return f"(log not written: {e})"
        return path

    # ---- apply

    def _activate(self):
        """Bring the window to the front *and* give it focus. Windows refuses
        SetForegroundWindow from a background process, so briefly attach to the input
        of the foreground window's thread (the browser), which lifts that restriction."""
        self.deiconify()
        self.lift()
        try:
            user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
            hwnd = int(self.wm_frame(), 16)
            fg_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
            me = kernel32.GetCurrentThreadId()
            attached = fg_thread and fg_thread != me and user32.AttachThreadInput(me, fg_thread, True)
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(me, fg_thread, False)
        except (AttributeError, OSError, ValueError):
            pass
        # Fallback if Windows still refused: at least show it above the browser.
        self.attributes("-topmost", True)
        self.after(800, lambda: self.attributes("-topmost", False))
        self.focus_force()

    def _apply(self, plan, recycle, cleanup):
        self._activate()
        self.scan_btn.state(["disabled"])
        self.bar.configure(mode="determinate", value=0, maximum=len(plan))
        self._log(f"Applying {len(plan)} operations…")
        logpath = os.path.join(HERE, "logs", f"commit-{datetime.datetime.now():%Y%m%d-%H%M%S}.log")
        threading.Thread(target=self._apply_work, args=(plan, recycle, cleanup, logpath), daemon=True).start()

    def _apply_work(self, plan, recycle, cleanup, logpath):
        """Runs on a worker thread. Each operation is independent: one that fails is
        recorded and the rest carry on. Whatever happens, it reports back at the end so
        the window never stays busy."""
        done, errors, warnings, unselect = [], [], [], []
        log = None
        try:
            os.makedirs(os.path.dirname(logpath), exist_ok=True)
            log = open(logpath, "w", encoding="utf-8")
        except OSError as e:
            self.q.put(("logline", f"WARNING  can't write the log file {logpath} ({e}); carrying on without it"))
            logpath = "(not written)"

        def record(line):
            if log:
                try:
                    log.write(line + "\n")
                    log.flush()
                except OSError:
                    pass
            self.q.put(("logline", line))

        def warn(op, path, why):
            warnings.append(f"{op} {path}: {why}")
            record(f"WARNING {op}  {path}: {why}")

        try:
            for k, (n, op, dest, keep) in enumerate(plan, 1):
                self.q.put(("progress", f"Applying {k}/{len(plan)}: {op} {n.path}", k - 1))
                try:
                    if not os.path.lexists(n.path):
                        # Already gone (removed or moved since the scan): nothing left to do.
                        warn(op, n.path, "no longer exists, skipped")
                        done.append(n)
                        continue
                    if keep and not still_there(*keep):
                        # A consolidation duplicate: only delete it while the kept copy is intact.
                        warn(op, n.path, f"NOT deleted, because the copy being kept ({keep[0]}) "
                                         "is missing or has changed")
                        unselect.append(n)
                        continue
                    if op == "delete":
                        (recycle_path if recycle else remove_path)(n.path)
                        line = f"DELETED{' (recycled)' if recycle else ''}  {n.path}"
                    elif op == "merge":
                        if os.path.lexists(dest):
                            raise FileExistsError(f"{dest} already exists")
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        safe_move(n.path, dest)
                        line = f"MERGED  {n.path}  ->  {dest}"
                    else:
                        dest = unique_path(dest, n.is_dir)
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        safe_move(n.path, dest)
                        line = f"MOVED  {n.path}  ->  {dest}"
                    done.append(n)
                    record(line)
                except Exception as e:
                    errors.append(f"{op} {n.path}: {e}")
                    record(f"FAILED {op}  {n.path}: {e}")
            for root in cleanup:
                try:
                    for p in remove_empty_dirs(root):
                        record(f"REMOVED EMPTY FOLDER  {p}")
                except Exception as e:
                    warn("tidy", root, f"couldn't remove empty folders ({e})")
        except Exception as e:  # a bug, not a filesystem error: report it rather than hang
            errors.append(f"Stopped early after an unexpected error: {e}")
            record(f"FAILED  stopped early after an unexpected error: {e}")
        finally:
            if log:
                try:
                    log.close()
                except OSError:
                    pass
            self.q.put(("applied", done, errors, warnings, unselect, logpath))

    def _on_applied(self, done, errors, warnings, unselect, logpath):
        try:
            with self.model.lock:
                self.model.finish_apply(done, errors, warnings, unselect, logpath)
        except Exception as e:
            errors = errors + [f"The changes were applied, but refreshing the results failed ({e}); please rescan."]
            with self.model.lock:
                self.model.busy = ""
                self.model.result_seq += 1
                self.model.result = {"seq": self.model.result_seq, "done": len(done), "failed": len(errors),
                                     "warned": len(warnings), "errors": errors[-50:],
                                     "warnings": warnings[:50], "log": logpath}
        self.bar.configure(value=self.bar["maximum"])
        self.scan_btn.state(["!disabled"])
        msg = result_summary(len(done), len(warnings), len(errors)) + f" Log: {logpath}"
        self._log(msg)
        self._set_status(msg + ("  Failed items are still selected; a rescan is advisable." if errors else ""))

    # ---- queue

    def _poll(self):
        try:
            while True:
                try:
                    msg = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle(msg)
                except Exception as e:  # never let one bad message stop the window updating
                    self.model.busy = ""
                    self.bar.stop()
                    self.scan_btn.state(["!disabled"])
                    self._log(f"ERROR  while handling '{msg[0]}': {e}")
                    self._set_status(f"Something went wrong ({e}); a rescan is advisable.")
        finally:
            self.after(100, self._poll)

    def _handle(self, msg):
        kind = msg[0]
        if kind == "progress":
            self._set_status(msg[1])
            if msg[2] is not None:
                self.bar.configure(value=msg[2])
        elif kind == "logline":
            self._log(msg[1])
        elif kind == "scanned":
            self._on_scanned(*msg[1:])
        elif kind == "scanfail":
            self.model.busy = ""
            self.bar.stop()
            self.scan_btn.state(["!disabled"])
            self._set_status(msg[1])
            messagebox.showerror("Dupe Finder", msg[1])
        elif kind == "apply":
            self._apply(*msg[1:])
        elif kind == "applied":
            self._on_applied(*msg[1:])


# ---------------------------------------------------------------- the page

with open(os.path.join(HERE, "page.html"), encoding="utf-8") as _f:
    PAGE = _f.read()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    prefs = load_prefs()
    remembered = prefs.get("roots") or ([prefs["root"]] if prefs.get("root") else [])  # "root": older prefs
    Launcher(sys.argv[1:] or remembered).mainloop()

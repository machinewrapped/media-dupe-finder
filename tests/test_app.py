"""The local server and the apply step, driven through the HTTP API with the window hidden.
Run from the repo root: python -m unittest"""

import gc
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dupefinder  # noqa: E402
from tests.test_core import MB, mk  # noqa: E402


class Client:
    def __init__(self, app):
        self.app, self.base = app, f"http://127.0.0.1:{app.port}"

    def request(self, path, body=None, token=True, headers=None):
        h = {"X-Token": self.app.token} if token else {}
        h.update(headers or {})
        data = None
        if body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=h,
                                     method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def get(self, path):
        code, data = self.request(path)
        assert code == 200, (path, code, data)
        return json.loads(data)

    def post(self, path, body):
        code, data = self.request(path, body)
        assert code == 200, (path, code, data)
        return json.loads(data)

    def wait(self, cond, timeout=30):
        end = time.time() + timeout
        while not cond(self.get("/api/state")):
            if time.time() > end:
                raise TimeoutError
            time.sleep(0.1)

    def scan(self):
        self.app.after(0, self.app.start_scan)
        self.wait(lambda s: s["scanned"] and not s["busy"])

    def group(self, name):
        return next(g for g in self.get("/api/groups") if g["name"] == name)


class AppTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)
        # Keep logs and remembered settings out of the real ones, and don't open a browser.
        self.patches = [mock.patch.object(dupefinder, "HERE", self.tmp),
                        mock.patch.object(dupefinder, "PREFS_PATH", os.path.join(self.tmp, "prefs.json")),
                        mock.patch.object(dupefinder.webbrowser, "open", lambda url: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def run_app(self, fn):
        """Run fn(client) on a worker thread while the (hidden) window runs its event loop."""
        app = dupefinder.Launcher(self.root)
        app.withdraw()
        errors = []

        def body():
            try:
                fn(Client(app))
            except BaseException as e:
                errors.append(e)
            finally:
                app.after(0, app._close)
        threading.Thread(target=body, daemon=True).start()
        app.mainloop()
        del app
        gc.collect()  # free Tk objects here, on the main thread, not later on some worker thread
        if errors:
            raise errors[0]

    def path(self, rel):
        return os.path.join(self.root, rel)

    def test_requests_need_the_token_and_same_origin(self):
        def check(c):
            self.assertEqual(c.request("/", token=False)[0], 403)
            self.assertEqual(c.request(f"/?t={c.app.token}", token=False)[0], 200)
            self.assertEqual(c.request("/api/state", token=False)[0], 403)
            self.assertEqual(c.request("/api/clear", {}, headers={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(c.request("/api/clear", {})[0], 409)  # nothing scanned yet
        self.run_app(check)

    def test_select_preview_and_commit(self):
        mk(self.root, r"A\Show\Season 1\ep1.mkv", 3 * MB)
        mk(self.root, r"A\Show\Season 1\ep2.mkv", 3 * MB)
        mk(self.root, r"B\Show\Season 1\ep1.mkv", 3 * MB)
        mk(self.root, r"A\Doc\x.mkv", 5 * MB)
        mk(self.root, r"B\Doc\y.mkv", 5 * MB)
        moved = os.path.join(self.tmp, "moved")

        def flow(c):
            c.scan()
            show = c.group("Show")
            d = c.get(f"/api/group?i={show['i']}")
            b_show = d["rows"][0]["c"][1]
            r = c.post("/api/toggle", {"id": b_show["id"], "op": "delete", "group": show["i"]})
            child = r["detail"]["rows"][2]["c"][1]
            self.assertEqual(child["inh"], "delete")  # selecting a folder covers its contents
            r = c.post("/api/toggle", {"id": child["id"], "op": "move", "group": show["i"]})
            self.assertIn("parent folder", r["msg"])

            doc = c.group("Doc")
            dd = c.get(f"/api/group?i={doc['i']}")
            c.post("/api/toggle", {"id": dd["rows"][1]["c"][0]["id"], "op": "move", "group": doc["i"]})

            code, body = c.request("/api/settings", {"min_mb": 1, "generic": "(", "collapse": True, "containers": False})
            self.assertEqual(code, 400)

            opts = {"mode": "folder", "folder": moved, "recycle": False}
            p = c.post("/api/preview", opts)
            self.assertEqual(sorted(o["op"] for o in p["ops"]), ["delete", "move"])
            c.post("/api/commit", opts)
            c.wait(lambda s: s["result"] is not None)
            self.assertEqual(c.get("/api/state")["result"]["failed"], 0)

        self.run_app(flow)
        self.assertFalse(os.path.exists(self.path(r"B\Show")))
        drive, rest = os.path.splitdrive(self.path(r"A\Doc\x.mkv"))  # moves keep the full path under the drive letter
        self.assertTrue(os.path.exists(os.path.join(moved, drive.rstrip(":"), rest.lstrip("\\"))))
        self.assertFalse(os.path.exists(self.path(r"A\Doc\x.mkv")))

    def test_consolidate_here(self):
        mk(self.root, r"A\Show\Season 1\ep1.mkv", 3 * MB)
        mk(self.root, r"A\Show\Season 1\ep2.mkv", 3 * MB)
        mk(self.root, r"A\Show\notes.mkv", 2 * MB)
        mk(self.root, r"B\Show\Season 1\ep1.mkv", 3 * MB)   # duplicate: deleted
        mk(self.root, r"B\Show\Season 1\ep3.mkv", 3 * MB)   # missing from A: merged in
        mk(self.root, r"B\Show\Season 2\s2e1.mkv", 4 * MB)  # whole folder missing: merged as one
        mk(self.root, r"B\Show\notes.mkv", 5 * MB)          # differs: left in place

        def flow(c):
            c.scan()
            show = c.group("Show")
            r = c.post("/api/consolidate", {"group": show["i"], "member": 0})
            self.assertIn("2 to merge in, 1 duplicate to delete, 1 that differs", r["msg"])
            r = c.post("/api/consolidate", {"group": show["i"], "member": 0})
            self.assertEqual(r["opcount"], "Nothing selected")  # clicking again undoes it
            c.post("/api/consolidate", {"group": show["i"], "member": 0})
            p = c.post("/api/preview", {"mode": "drive", "recycle": False})
            self.assertEqual(sorted(o["op"] for o in p["ops"]), ["delete", "merge", "merge"])
            self.assertTrue(any("left where they are" in w for w in p["warnings"]))
            c.post("/api/commit", {"mode": "drive", "recycle": False})
            c.wait(lambda s: s["result"] is not None)
            self.assertEqual(c.get("/api/state")["result"]["failed"], 0)

        self.run_app(flow)
        files = sorted(os.path.relpath(os.path.join(dp, f), self.root)
                       for dp, _, fs in os.walk(self.root) for f in fs)
        self.assertEqual(files, [r"A\Show\Season 1\ep1.mkv", r"A\Show\Season 1\ep2.mkv", r"A\Show\Season 1\ep3.mkv",
                                 r"A\Show\Season 2\s2e1.mkv", r"A\Show\notes.mkv", r"B\Show\notes.mkv"])
        self.assertFalse(os.path.exists(self.path(r"B\Show\Season 1")))  # emptied folders removed


    def test_items_gone_before_commit_are_warnings_not_failures(self):
        mk(self.root, r"A\Film\film.mkv", 3 * MB)
        mk(self.root, r"B\Film\film.mkv", 3 * MB)
        mk(self.root, r"A\Other\o.mkv", 2 * MB)
        mk(self.root, r"B\Other\o.mkv", 2 * MB)
        mk(self.root, r"A\Only in A\x.mkv", 2 * MB)  # so A and B themselves differ

        def flow(c):
            c.scan()
            for name in ("Film", "Other"):
                g = c.group(name)
                d = c.get(f"/api/group?i={g['i']}")
                c.post("/api/toggle", {"id": d["rows"][0]["c"][1]["id"], "op": "delete", "group": g["i"]})
            os.remove(self.path(r"B\Film\film.mkv"))  # someone else got there first
            os.rmdir(self.path(r"B\Film"))
            c.post("/api/commit", {"mode": "drive", "recycle": False})
            c.wait(lambda s: s["result"] is not None)
            r = c.get("/api/state")["result"]
            self.assertEqual((r["done"], r["warned"], r["failed"]), (2, 1, 0))
            self.assertIn("no longer exists", r["warnings"][0])
            self.assertEqual(c.get("/api/state")["opcount"], "Nothing selected")

        self.run_app(flow)
        self.assertFalse(os.path.exists(self.path(r"B\Other")))  # the rest still went ahead

    def test_consolidate_keeps_duplicate_if_kept_copy_vanished(self):
        mk(self.root, r"A\Show\ep1.mkv", 3 * MB)
        mk(self.root, r"A\Show\ep2.mkv", 3 * MB)
        mk(self.root, r"B\Show\ep1.mkv", 3 * MB)

        def flow(c):
            c.scan()
            g = c.group("Show")
            r = c.post("/api/consolidate", {"group": g["i"], "member": 0})
            self.assertIn("1 duplicate to delete", r["msg"])
            os.remove(self.path(r"A\Show\ep1.mkv"))  # the copy we were going to keep
            c.post("/api/commit", {"mode": "drive", "recycle": False})
            c.wait(lambda s: s["result"] is not None)
            r = c.get("/api/state")["result"]
            self.assertEqual((r["warned"], r["failed"]), (1, 0))
            self.assertIn("NOT deleted", r["warnings"][0])
            self.assertEqual(c.get("/api/state")["opcount"], "Nothing selected")  # not left selected

        self.run_app(flow)
        self.assertTrue(os.path.exists(self.path(r"B\Show\ep1.mkv")))


if __name__ == "__main__":
    unittest.main()

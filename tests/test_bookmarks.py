"""Bookmarks source units (offline, no model): parsers, determinism, read-only.

Covers the opt-in `bookmarks:` flag resolution (shared candidate list, legacy
config name, BIBLIOTHEQUE_CONFIG), the per-vendor parsers, snapshot
write-if-changed determinism, the never-write-empty rule, and the read-only
guarantee on profile files. The end-to-end snapshot() fixture run is skipped on
Windows CI only (it relies on $HOME redirection); the parser units run there.

Run: python tests/test_bookmarks.py   (stdlib only)
"""
import json
import os
import plistlib
import shutil as _shutil  # aliased: the fixture helpers share one import
import sqlite3
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from core import bookmarks as bk  # noqa: E402
from core import config_root as cr  # noqa: E402


def check(name, cond, detail: object = ""):
    if not cond:
        print(f"FAIL {name}: {detail}")
        raise SystemExit(1)
    print(f"PASS {name}")


def skipped(name):
    print(f"SKIP {name}")


# fixture paths must land where the engine looks on THIS runner, so derive
# chromium layouts from the engine's own OS table (macOS: Library/Application
# Support) instead of hardcoding the Linux .config layout
_RUNNER_OS = "mac" if sys.platform == "darwin" else "linux"


def _vendor_root(home, vendor):
    parts = bk._CHROMIUM_DIRS[vendor][_RUNNER_OS]
    return os.path.join(home, *parts[2:].split("/"))  # strip the "~/" prefix


saved_env = {k: os.environ.get(k) for k in
             ("BIBLIOTHEQUE_CONFIG", "PLUGIN_ROOT", "BIBLIOTHEQUE_ROOT", "HOME")}
for k in saved_env:
    os.environ.pop(k, None)

tmp = tempfile.mkdtemp(prefix="bibliotheque-bm-")
try:
    # ---- flag resolution: shared candidate list, truthy only --------------
    pkg = os.path.join(tmp, "pkg")
    os.makedirs(pkg)
    check("flag absent -> off", cr.bookmarks_enabled(pkg) is False)
    with open(os.path.join(pkg, "bibliotheque-config.yaml"), "w") as fh:
        fh.write("root: /corpus\nbookmarks: true\n")
    check("flag true -> on", cr.bookmarks_enabled(pkg) is True)
    for val in ("1", "yes", "on", "TRUE"):
        with open(os.path.join(pkg, "bibliotheque-config.yaml"), "w") as fh:
            fh.write(f"root: /corpus\nbookmarks: {val}\n")
        check(f"flag truthy {val} -> on", cr.bookmarks_enabled(pkg) is True)
    for val in ("false", "0", "no", "off", "", "garbage"):
        with open(os.path.join(pkg, "bibliotheque-config.yaml"), "w") as fh:
            fh.write(f"root: /corpus\nbookmarks: {val}\n")
        check(f"flag {val or '(bare)'} -> off", cr.bookmarks_enabled(pkg) is False)

    # legacy config name and explicit config both resolve the flag
    legacy = os.path.join(tmp, "legacy")
    os.makedirs(legacy)
    with open(os.path.join(legacy, "mediarag-config.yaml"), "w") as fh:
        fh.write("bookmarks: true\n")
    check("legacy config name resolves flag", cr.bookmarks_enabled(legacy) is True)
    explicit = os.path.join(tmp, "explicit.yaml")
    with open(explicit, "w") as fh:
        fh.write("bookmarks: true\n")
    os.environ["BIBLIOTHEQUE_CONFIG"] = explicit
    check("BIBLIOTHEQUE_CONFIG resolves flag", cr.bookmarks_enabled(legacy) is True)
    os.environ.pop("BIBLIOTHEQUE_CONFIG")

    # root still resolves through the shared path
    check("root via new helper", cr.config_root(pkg) == "/corpus")
    with open(os.path.join(pkg, "bibliotheque-config.yaml"), "w") as fh:
        fh.write("root: /corpus\nbookmarks: true\n")

    # ---- firefox fixture: copy-then-open, type=1 only, place: excluded ----
    ff_profile = os.path.join(tmp, "ff", "abc.default")
    os.makedirs(ff_profile)
    db = sqlite3.connect(os.path.join(ff_profile, "places.sqlite"))
    db.executescript("""
        CREATE TABLE moz_bookmarks (id INTEGER PRIMARY KEY, type INTEGER,
            fk INTEGER, parent INTEGER, title TEXT);
        CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, title TEXT);
        INSERT INTO moz_bookmarks VALUES (1, 2, NULL, 0, '');  -- Places root
        INSERT INTO moz_bookmarks VALUES (2, 2, NULL, 1, 'menu________');
        INSERT INTO moz_bookmarks VALUES (3, 2, NULL, 2, 'toolbar_______');
        INSERT INTO moz_bookmarks VALUES (4, 2, NULL, 3, 'Dev');
        INSERT INTO moz_bookmarks VALUES (5, 2, NULL, 4, 'Python');
        INSERT INTO moz_places VALUES (10, 'https://example.com/a', 'A');
        INSERT INTO moz_places VALUES (11, 'https://docs.python.org', 'Python Docs');
        INSERT INTO moz_places VALUES (12, 'place:sort=index', 'history-ish');
        INSERT INTO moz_bookmarks VALUES (6, 1, 10, 3, 'A');
        INSERT INTO moz_bookmarks VALUES (7, 1, 11, 5, 'Python Docs');
        INSERT INTO moz_bookmarks VALUES (8, 3, NULL, 3, '');  -- separator
        INSERT INTO moz_bookmarks VALUES (9, 1, 12, 3, 'sort place');
    """)
    db.commit()
    db.close()
    with open(os.path.join(ff_profile, "places.sqlite-wal"), "wb") as fh:
        fh.write(b"wal-junk")

    before = {n: os.stat(os.path.join(ff_profile, n))
              for n in os.listdir(ff_profile)}
    listing_before = sorted(os.listdir(ff_profile))
    rows, status = bk._firefox_rows([ff_profile])
    check("firefox parse ok", status == "ok", status)
    check("firefox rows exact", sorted(rows) == [
        ("toolbar", "A|https://example.com/a"),
        ("toolbar/Dev/Python", "Python Docs|https://docs.python.org"),
    ], sorted(rows))
    after = {n: os.stat(os.path.join(ff_profile, n))
             for n in os.listdir(ff_profile)}
    check("firefox profile untouched",
          listing_before == sorted(os.listdir(ff_profile))
          and all(before[n].st_mtime_ns == after[n].st_mtime_ns
                  and before[n].st_size == after[n].st_size for n in before))

    # second parse must not read the profile differently and must not write
    rows2, _ = bk._firefox_rows([ff_profile])
    check("firefox parse deterministic", sorted(rows2) == sorted(rows))
    # running-browser lock tolerance: an open connection must not break parsing
    con = sqlite3.connect(os.path.join(ff_profile, "places.sqlite"))
    rows3, st3 = bk._firefox_rows([ff_profile])
    con.close()
    check("firefox parse while connected", st3 == "ok" and len(rows3) == 2, st3)

    # ---- chromium fixture -------------------------------------------------
    chrome_pf = os.path.join(tmp, "chrome", "Default")
    os.makedirs(chrome_pf)
    with open(os.path.join(chrome_pf, "Bookmarks"), "w") as fh:
        json.dump({
            "roots": {
                "bookmark_bar": {"name": "Bookmarks bar", "type": "folder", "children": [
                    {"name": "GH", "type": "url", "url": "https://github.com"},
                    {"name": "Dev", "type": "folder", "children": [
                        {"name": "Py", "type": "url", "url": "https://python.org"}]},
                ]},
                "other": {"name": "Other bookmarks", "type": "folder", "children": [
                    {"name": "Alt", "type": "url", "url": "https://alt.example"}]},
            }}, fh)
    files = bk._chromium_profile_files([os.path.dirname(chrome_pf)])
    check("chromium profile found", [(n, os.path.basename(p)) for n, p in files] ==
          [("Default", "Bookmarks")], files)
    crows = bk._chromium_rows(files)
    check("chromium rows exact", sorted(crows) == sorted([
        ("Default", "GH|https://github.com"),
        ("Default/Dev", "Py|https://python.org"),
        ("Default", "Alt|https://alt.example"),
    ]), sorted(crows))

    # ---- safari fixture: History + ReadingList excluded --------------------
    pl = {"Children": [
        {"Title": "History", "WebBookmarkType": "WebBookmarkTypeList", "Children": [
            {"Title": "", "WebBookmarkType": "WebBookmarkTypeLeaf",
             "URLString": "https://visited.example",
             "URIDictionary": {"title": "Visited"}}]},
        {"Title": "BookmarksBar", "WebBookmarkType": "WebBookmarkTypeList", "Children": [
            {"Title": "", "WebBookmarkType": "WebBookmarkTypeLeaf",
             "URLString": "https://bar.example", "URIDictionary": {"title": "Bar"}},
            {"Title": "Work", "WebBookmarkType": "WebBookmarkTypeList", "Children": [
                {"Title": "", "WebBookmarkType": "WebBookmarkTypeLeaf",
                 "URLString": "https://work.example",
                 "URIDictionary": {"title": "Work site"}}]}]},
        {"Title": "com.apple.ReadingList", "WebBookmarkType": "WebBookmarkTypeList", "Children": [
            {"Title": "", "WebBookmarkType": "WebBookmarkTypeLeaf",
             "URLString": "https://toberead.example",
             "URIDictionary": {"title": "To read"}}]},
    ]}
    safari_path = os.path.join(tmp, "unsafe-safari.plist")
    with open(safari_path, "wb") as fh:
        plistlib.dump(pl, fh)
    srows, sstatus = bk._safari_rows(safari_path)
    check("safari parse ok", sstatus == "ok", sstatus)
    check("safari excludes History and ReadingList", sorted(srows) == sorted([
        ("", "Bar|https://bar.example"),
        ("Work", "Work site|https://work.example"),
    ]), sorted(srows))

    # ---- render: deterministic bytes --------------------------------------
    blob_a = bk._render_md(sorted(rows))
    blob_b = bk._render_md(list(reversed(sorted(rows))))
    check("render deterministic", blob_a == blob_b)
    check("render no volatile fields", b"status" not in blob_a)

    # ---- empty store: no file, ever ----------------------------------------
    out_e = os.path.join(tmp, "out-empty")
    os.makedirs(out_e)
    hit = bk._write_if_changed(os.path.join(out_e, "chrome.md"), blob_a)
    check("write-if-changed honors content", hit is True)
    check("second write skipped", bk._write_if_changed(
        os.path.join(out_e, "chrome.md"), blob_a) is False)

    if sys.platform == "win32":
        skipped("snapshot end-to-end (HOME redirection is POSIX-only)")
    else:
        # ---- snapshot end-to-end against a fake HOME -----------------------
        fake_home = os.path.join(tmp, "home")
        chrome_home = _vendor_root(fake_home, "chrome")
        os.makedirs(os.path.join(chrome_home, "Default"))
        with open(os.path.join(chrome_home, "Default", "Bookmarks"), "w") as fh:
            fh.write(json.dumps({
                "roots": {"bookmark_bar": {"name": "Bookmarks bar",
                                           "type": "folder",
                                           "children": [
                                               {"name": "GH", "type": "url",
                                                "url": "https://github.com"}]}}}))
        os.makedirs(os.path.join(fake_home, ".mozilla", "firefox", "abc.default"))
        _shutil.copy2(os.path.join(ff_profile, "places.sqlite"),
                      os.path.join(fake_home, ".mozilla", "firefox", "abc.default",
                                   "places.sqlite"))
        os.makedirs(os.path.join(fake_home, "Library", "Safari"))
        _shutil.copy2(safari_path,
                      os.path.join(fake_home, "Library", "Safari", "Bookmarks.plist"))
        os.environ["HOME"] = fake_home
        try:
            out1 = os.path.join(tmp, "corpus1", "bookmarks")
            snap1 = bk.snapshot(out1)
            st = snap1["statuses"]
            check("snapshot vendors present",
                  {"chrome", "chromium", "edge", "brave", "vivaldi",
                   "firefox", "safari"} <= set(st), sorted(st))
            check("snapshot chrome ok", st["chrome"]["status"] == "ok" and
                  st["chrome"]["file"] == os.path.join(out1, "chrome.md"), st["chrome"])
            check("snapshot firefox ok", st["firefox"]["status"] == "ok", st["firefox"])
            check("snapshot safari ok", st["safari"]["status"] == "ok", st["safari"])
            check("snapshot edge absent -> not_found",
                  st["edge"]["status"] == "not_found" and st["edge"]["file"] is None)
            check("snapshot three files", len(snap1["written"]) == 3,
                  snap1["written"])
            blob1 = open(os.path.join(out1, "chrome.md"), "rb").read()
            check("chrome md shape",
                  blob1 == "- Default — [GH](https://github.com)\n".encode("utf-8"),
                  blob1)

            # second snapshot: byte-identical, nothing re-written
            out2 = os.path.join(tmp, "corpus2", "bookmarks")
            bk.snapshot(out2)
            blob2 = open(os.path.join(out2, "chrome.md"), "rb").read()
            check("snapshot cross-determinism", blob1 == blob2)
            snap_again = bk.snapshot(out1)
            check("snapshot write-if-changed", snap_again["written"] == [],
                  snap_again["written"])

            # empty chromium store -> 'empty', no file ever
            edge_home = _vendor_root(fake_home, "edge")
            os.makedirs(os.path.join(edge_home, "Empty"))
            with open(os.path.join(edge_home, "Empty", "Bookmarks"), "w") as fh:
                json.dump({"roots": {}}, fh)
            out3 = os.path.join(tmp, "corpus3", "bookmarks")
            snap3 = bk.snapshot(out3)
            check("empty vendor -> empty status",
                  snap3["statuses"]["edge"]["status"] == "empty", snap3["statuses"]["edge"])
            check("empty vendor -> no file",
                  not os.path.exists(os.path.join(out3, "edge.md")))
        finally:
            if saved_env["HOME"] is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved_env["HOME"]

    print("ALL PASS")
finally:
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

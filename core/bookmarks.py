"""Optional browser-bookmark source (opt-in: `bookmarks: true` in config).

Reads bookmarks ONLY from browsers whose profiles live on the machine the
engine runs on, converts them to one markdown file per vendor under
<root>/bookmarks/, and lets normal ingest index them (.md is an indexable
kind). Personal data: nothing is read or written unless the flag is on and
profiles exist; every read is read-only.

Read-only discipline:
- Firefox: the places database (with -wal/-shm siblings) is COPIED to a temp
  dir and the copy is opened with `mode=ro&immutable=1`. Never sqlite3.connect
  the original — connecting a WAL database can create -shm files beside it.
  Copy-then-open also sidesteps advisory locks of running browsers (POSIX) and
  Windows share-mode constraints.
- Chromium family and Safari: plain file reads (json / binary plist).

Scope guards (deliberately NOT read):
- Firefox: only moz_bookmarks rows of type=1 joined to moz_places. Never the
  places table alone — that is history. Separators (type=3) are skipped.
- Safari: only the BookmarksBar/BookmarksMenu trees. History and the
  com.apple.ReadingList subtree are excluded — Reading List is not bookmarks.

Determinism: markdown bodies are sorted rows with fixed separators and no
timestamps or status fields, so unchanged bookmark sets produce byte-identical
files and the ingest fingerprint skips them on every later run.
"""
from __future__ import annotations

import errno
import json
import os
import plistlib
import shutil
import sqlite3
import sys
import tempfile

# Per-OS data directories. Each vendor gets its OWN snapshot file, so sibling
# vendors can never overwrite each other.
_CHROMIUM_DIRS = {
    "chrome": {
        "linux": "~/.config/google-chrome",
        "mac": "~/Library/Application Support/Google/Chrome",
        "win": ("LOCALAPPDATA", ("Google", "Chrome", "User Data")),
    },
    "chromium": {
        "linux": "~/.config/chromium",
        "mac": "~/Library/Application Support/Chromium",
        "win": ("LOCALAPPDATA", ("Chromium", "User Data")),
    },
    "edge": {
        "linux": "~/.config/microsoft-edge",
        "mac": "~/Library/Application Support/Microsoft Edge",
        "win": ("LOCALAPPDATA", ("Microsoft", "Edge", "User Data")),
    },
    "brave": {
        "linux": "~/.config/BraveSoftware/Brave-Browser",
        "mac": "~/Library/Application Support/BraveSoftware/Brave-Browser",
        "win": ("LOCALAPPDATA", ("BraveSoftware", "Brave-Browser", "User Data")),
    },
    "vivaldi": {
        "linux": "~/.config/vivaldi",
        "mac": "~/Library/Application Support/Vivaldi",
        "win": ("LOCALAPPDATA", ("Vivaldi", "User Data")),
    },
}

# Firefox profile roots. Snap/flatpak cover the distributions that are DEFAULT
# on Ubuntu and Fedora.
_FIREFOX_ROOTS = [
    "~/.mozilla/firefox",
    "~/snap/firefox/common/.mozilla/firefox",
    "~/.var/app/org.mozilla.firefox/.mozilla/firefox",
    "~/Library/Application Support/Firefox/Profiles",
]


def _root_key() -> str:
    return "win" if sys.platform == "win32" else ("mac" if sys.platform == "darwin" else "linux")


def _firefox_profile_dirs() -> list[str]:
    """Profile dirs via profiles.ini first, then places.sqlite glob fallback."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        roots = [os.path.join(base, "Mozilla", "Firefox", "Profiles")] if base else []
    else:
        roots = [os.path.expanduser(r) for r in _FIREFOX_ROOTS]
    out: list[str] = []
    for root in roots:
        if not os.path.isdir(root) and not os.path.isfile(os.path.join(root, "profiles.ini")):
            continue
        ini = os.path.join(root, "profiles.ini")
        if os.path.isfile(ini):
            out.extend(_profiles_from_ini(ini, root))
        for dirpath, dirnames, filenames in os.walk(root):
            if "places.sqlite" in filenames and dirpath not in out:
                out.append(dirpath)
                dirnames[:] = []  # do not descend into a chosen profile dir
    return sorted(set(out))


def _profiles_from_ini(ini_path: str, base_dir: str) -> list[str]:
    found: list[str] = []
    defaults: list[str] = []
    rel, is_default, in_profile = "", False, False
    for line in open(ini_path, encoding="utf-8", errors="replace"):
        s = line.strip()
        if s.startswith("["):
            if in_profile and rel:
                (defaults if is_default else found).append(rel)
            rel, is_default, in_profile = "", False, s.lower() == "[profile]"
        elif in_profile and s.lower().startswith("path="):
            rel = s.split("=", 1)[1].strip()
        elif in_profile and s.lower() in ("default=1", "isdefault=1"):
            is_default = True
    if in_profile and rel:
        (defaults if is_default else found).append(rel)
    chosen = defaults or found
    return [os.path.join(base_dir, r) for r in chosen
            if os.path.isdir(os.path.join(base_dir, r))]


def _firefox_rows(profile_dirs: list[str]) -> tuple[list[tuple[str, str]], str]:
    """[(folder_path, title|url), ...] read from temp copies, read-only."""
    rows: list[tuple[str, str]] = []
    for profile in profile_dirs:
        tmp = tempfile.mkdtemp(prefix="bibliotheque-ff-")
        try:
            copied = False
            for name in ("places.sqlite", "places.sqlite-wal", "places.sqlite-shm"):
                src = os.path.join(profile, name)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(tmp, name))  # same basename
                    copied = copied or name == "places.sqlite"
            if not copied:
                continue
            con = sqlite3.connect(
                f"file:{os.path.join(tmp, 'places.sqlite')}?mode=ro&immutable=1",
                uri=True)
            try:
                parents: dict[int, tuple[int | None, str]] = {}
                for bid, par, title in con.execute(
                        "SELECT id, parent, title FROM moz_bookmarks"):
                    parents[bid] = (par, title or "")
                for bid, title, url in con.execute(
                        "SELECT b.id, b.title, p.url FROM moz_bookmarks b "
                        "JOIN moz_places p ON b.fk = p.id WHERE b.type = 1"):
                    if url.startswith("place:"):
                        continue
                    folder_parts: list[str] = []
                    cur = parents.get(bid, (None, ""))[0]
                    seen: set[int] = set()
                    while cur is not None and cur not in seen:
                        seen.add(cur)
                        par, ptitle = parents.get(cur, (None, ""))
                        if ptitle:
                            # rstrip(_) unfolds padded root labels (menu________)
                            folder_parts.append(ptitle.rstrip("_"))
                        cur = par
                    # Drop the outermost root label from the path.
                    parts = folder_parts[:-1] if folder_parts else []
                    rows.append(("/".join(reversed(parts)),
                                 f"{title or url}|{url}"))
            finally:
                con.close()
        except sqlite3.Error:
            return [], "error"
        except OSError as exc:
            return [], ("permission_denied"
                        if exc.errno in (errno.EPERM, errno.EACCES) else "error")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return rows, "ok"


def _chromium_profile_files(cand_dirs: list[str]) -> list[tuple[str, str]]:
    """[(profile_label, Bookmarks json path)] across a vendor's profiles."""
    out: list[tuple[str, str]] = []
    for base in cand_dirs:
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            bm = os.path.join(base, name, "Bookmarks")
            if os.path.isfile(bm):
                out.append((name, bm))
    return out


def _chromium_rows(files: list[tuple[str, str]]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []

    def walk(node: dict, prefix: str, profile: str) -> None:
        if node.get("type") == "url":
            url = node.get("url", "")
            title = node.get("name") or url
            parts = [p for p in (profile, prefix) if p]
            rows.append(("/".join(parts), f"{title}|{url}"))
            return
        label = (node.get("name") or "").replace("/", "-")
        if label in ("Bookmarks bar", "Other bookmarks", "Mobile bookmarks"):
            label = ""  # root containers are not folder labels
        nxt = f"{prefix}/{label}" if label and prefix else (label or prefix)
        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, nxt, profile)

    for profile, path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue  # unreadable profile: skip it, snapshot the others
        roots = data.get("roots", {})
        for root_name in sorted(roots):
            node = roots[root_name]
            if isinstance(node, dict):
                walk(node, "", profile)
    return rows


def _safari_rows(path: str) -> tuple[list[tuple[str, str]], str]:
    rows: list[tuple[str, str]] = []

    def walk(node: dict, prefix: str) -> None:
        ntype = node.get("WebBookmarkType", "")
        if ntype == "WebBookmarkTypeLeaf":
            url = node.get("URLString", "")
            if url:
                title = (node.get("URIDictionary") or {}).get("title") or url
                rows.append((prefix, f"{title}|{url}"))
            return
        title = node.get("Title", "")
        if title in ("History", "com.apple.ReadingList"):
            return  # not bookmarks
        label = "" if title in ("BookmarksBar", "BookmarksMenu") else title.replace("/", "-")
        nxt = f"{prefix}/{label}" if label and prefix else (label or prefix)
        for child in node.get("Children") or []:
            if isinstance(child, dict):
                walk(child, nxt)

    try:
        with open(path, "rb") as fh:
            data = plistlib.load(fh)
    except OSError as exc:
        if exc.errno in (1, 13):  # EPERM/EACCES: TCC Full Disk Access gate
            return [], "permission_denied"
        return [], "error"
    except plistlib.InvalidFileException:
        return [], "error"
    for child in data.get("Children") or []:
        if isinstance(child, dict):
            walk(child, "")
    return rows, "ok"


def _render_md(rows: list[tuple[str, str]]) -> bytes:
    """Sorted, fixed-separator, timestamp-free — stable bytes for the fingerprint."""
    out: list[str] = []
    for folder, body in sorted(rows):
        title, url = body.rsplit("|", 1)
        out.append(f"- {folder or '—'} — [{title}]({url})\n")
    return "".join(out).encode("utf-8")


def _write_if_changed(out_path: str, blob: bytes) -> bool:
    try:
        with open(out_path, "rb") as fh:
            if fh.read() == blob:
                return False
    except OSError:
        pass
    tmp = out_path + ".tmp"
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(tmp, "wb") as fh:
        fh.write(blob)
    os.replace(tmp, out_path)
    return True


def snapshot(out_dir: str) -> dict:
    """Snapshot every readable browser into out_dir; per-vendor status dict."""
    statuses: dict[str, dict] = {}
    written: list[str] = []

    def commit(vendor: str, rows: list[tuple[str, str]], status: str) -> None:
        path = os.path.join(out_dir, f"{vendor}.md")
        hit = False
        if rows and status == "ok":
            hit = _write_if_changed(path, _render_md(rows))
        if status == "ok" and not rows:
            status = "empty"  # readable but nothing bookmarked: no file, ever
        statuses[vendor] = {
            "status": status,
            "bookmarks": len(rows),
            "file": path if os.path.isfile(path) else None,
        }
        if hit:
            written.append(path)

    # Chromium family: one file per vendor.
    key = _root_key()
    for vendor, per_os in sorted(_CHROMIUM_DIRS.items()):
        entry = per_os[key]
        if isinstance(entry, tuple):  # windows: (env var name, path parts)
            env_name, parts = entry
            base = os.environ.get(env_name)
            dirs = [os.path.join(base, *parts)] if base else []
        else:
            dirs = [os.path.expanduser(entry)]
        files = _chromium_profile_files(dirs)
        if not files:
            commit(vendor, [], "not_found")
            continue
        commit(vendor, _chromium_rows(files), "ok")

    # Firefox: copy-then-open, all readable profiles merged into one file.
    profiles = _firefox_profile_dirs()
    if not profiles:
        commit("firefox", [], "not_found")
    else:
        rows, status = _firefox_rows(profiles)
        commit("firefox", rows, status)

    # Safari: macOS only (the path simply won't exist elsewhere).
    sp = os.path.expanduser("~/Library/Safari/Bookmarks.plist")
    if not os.path.isfile(sp):
        commit("safari", [], "not_found")
    else:
        rows, status = _safari_rows(sp)
        commit("safari", rows, status)

    return {"out_dir": out_dir, "statuses": statuses, "written": written}

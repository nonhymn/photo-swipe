"""
Photo Swipe — Tinder-style photo culling for photos on an SMB share.

Run this on any device on the same network as your SMB server (a computer,
an Android phone in Termux, or a NAS), then open the address it prints
in Safari on your iPad.

Uses only Python's built-in web server. Extra packages:
  - smbprotocol  (required for SMB access)
  - Pillow       (optional: shrinks/rotates photos so swiping is fast)
  - pillow-heif  (optional: iPhone HEIC photos)

Configuration is via a .env file next to this script, or environment
variables. See README.md.
"""
import base64
import io
import json
import mimetypes
import os
import posixpath
import re
import secrets
import socket
import sys
import threading
import time
import traceback
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import similar

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None

try:  # Optional HEIC/HEIF (iPhone photo) support
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def load_env_file(path: Path):
    """Minimal .env reader: KEY=value, 'quoted values', and # comments."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, value = (s.strip() for s in line.split("=", 1))
        if value and value[0] in "\"'" and value.find(value[0], 1) != -1:
            value = value[1 : value.index(value[0], 1)]  # quoted: take literally
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()  # strip inline comment
        os.environ.setdefault(key, value)


load_env_file(BASE_DIR / ".env")

if os.getenv("SMB_DEBUG", "").lower() in ("1", "true", "yes"):
    import faulthandler
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    faulthandler.dump_traceback_later(35)  # if still stuck after 35s, show exactly where
    print("SMB debug logging on.")

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}
# Folders that NAS devices/OSes create and that you never want to browse
IGNORED_DIRS = {"@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN", "System Volume Information", ".Trashes",
                "_photo_swipe_trash"}  # the last one is from an older version of this app

# "trash" (default): swipe left renames the photo in place to .trashed-<expiry>-<name>, the same
#   convention Android uses for its own trash, so on Android it shows up in the gallery's
#   "Recently deleted" and can be restored to its original folder. Expired items are deleted
#   permanently (by Android, and by this app at startup as a backup).
# "delete": permanent deletion straight away.
DELETE_MODE = os.getenv("DELETE_MODE", "trash").lower()
if DELETE_MODE not in ("trash", "delete"):
    sys.exit(f"DELETE_MODE must be 'trash' or 'delete' (got '{DELETE_MODE}'). See README.md.")
TRASH_DAYS = float(os.getenv("TRASH_DAYS", "30"))
TRASHED_RE = re.compile(r"^\.trashed-(\d+)-(.+)$")
STATE_FILE = Path(os.getenv("STATE_FILE", BASE_DIR / "kept.json"))
TRASH_FILE = STATE_FILE.with_name("trash.json")  # what this app trashed, and from where
HASH_CACHE_FILE = Path(os.getenv("HASH_CACHE_FILE", STATE_FILE.with_name("hash_cache.json")))
APP_PASSWORD = os.getenv("APP_PASSWORD", "")


# --------------------------------------------------------------------------- storage
Entry = namedtuple("Entry", "name is_dir size mtime")


def _entry(e):
    """Build an Entry from an os/smbclient DirEntry, tolerating unreadable files."""
    try:
        is_dir = e.is_dir()
        if is_dir:
            return Entry(e.name, True, 0, 0.0)
        st = e.stat()
        return Entry(e.name, False, st.st_size, st.st_mtime)
    except OSError:
        return Entry(e.name, False, 0, 0.0)


class SMBStorage:
    """Talks to the SMB share directly (no need to mount it)."""

    def __init__(self):
        try:
            import smbclient
        except ImportError:
            sys.exit("The 'smbprotocol' package is missing. Run:  pip install smbprotocol")
        self.c = smbclient
        self.server = os.environ["SMB_SERVER"]
        self.share = os.environ.get("SMB_SHARE", "").strip("/\\")
        if not self.share:
            sys.exit("Set SMB_SHARE in .env (the share name, e.g. photos).")
        port = int(os.getenv("SMB_PORT", "445"))
        user, pw = os.getenv("SMB_USER"), os.getenv("SMB_PASSWORD")
        # Global defaults so dropped connections reconnect automatically.
        smbclient.ClientConfig(username=user, password=pw)
        # smbclient defaults every call to port 445, so pass the port explicitly each time.
        self.kw = {"port": port, "connection_timeout": 15}
        auth = os.getenv("SMB_AUTH", "").strip().lower()  # "", "ntlm", "kerberos" or "negotiate"
        if auth:
            self.kw["auth_protocol"] = auth
        print(f"Connecting to {self.server}:{port} ...")

        # Run the login in a thread with a hard time limit: smbprotocol's login step has no
        # timeout of its own, so an unresponsive server would otherwise hang here forever.
        result = {}

        def attempt():
            try:
                smbclient.register_session(self.server, username=user, password=pw, **self.kw)
            except BaseException as e:  # noqa: BLE001 - reported below
                result["error"] = e

        t = threading.Thread(target=attempt, daemon=True)
        t.start()
        t.join(40)
        if t.is_alive():
            sys.exit(
                "\nThe SMB server accepted the connection but stopped responding during setup/login.\n\n"
                "Next step: run   SMB_DEBUG=1 python app.py   and paste everything it prints.\n"
                "Also worth trying: add the line  SMB_AUTH=ntlm  to .env."
            )
        if "error" in result:
            msg = str(result["error"])
            if self.server == "192.168.1.50":
                hint = "SMB_SERVER is still the example value from .env.example. Put your server's IP in .env."
            elif "logon" in msg.lower() or "STATUS_LOGON_FAILURE" in msg:
                hint = "The server rejected the login. Check SMB_USER and SMB_PASSWORD in .env."
            elif "timed out" in msg.lower() or "timeout" in msg.lower() or "refused" in msg.lower() or "unreachable" in msg.lower():
                hint = ("Couldn't get an SMB answer from the server. Check SMB_SERVER is the right IP, SMB_PORT is "
                        "the SMB port, this device is on the same Wi-Fi (not a guest network), and SMB is turned on.")
            else:
                hint = "Check the SMB settings in .env. For more detail, run:  SMB_DEBUG=1 python app.py"
            sys.exit(f"\nCouldn't connect to the SMB server.\n  {type(result['error']).__name__}: {msg}\n\n{hint}")
        print("Connected.")
        self.label = f"smb://{self.server}/{self.share}"
        self.hidden_at_root = set()

    def _unc(self, rel: str) -> str:
        base = f"\\\\{self.server}\\{self.share}"
        return base + ("\\" + rel.replace("/", "\\") if rel else "")

    def scandir(self, rel):
        for e in self.c.scandir(self._unc(rel), **self.kw):
            yield _entry(e)

    def read(self, rel) -> bytes:
        with self.c.open_file(self._unc(rel), mode="rb", **self.kw) as f:
            return f.read()

    def exists(self, rel) -> bool:
        return self.c.path.exists(self._unc(rel), **self.kw)

    def remove(self, rel):
        self.c.remove(self._unc(rel), **self.kw)

    def makedirs(self, rel):
        self.c.makedirs(self._unc(rel), exist_ok=True, **self.kw)

    def rename(self, src, dst):
        self.c.rename(self._unc(src), self._unc(dst), **self.kw)


class LocalStorage:
    """Fallback: a folder on this device (e.g. an SMB share you've already mounted)."""

    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.label = str(self.root)
        # On Android shared storage, "Android/" holds app data Termux mostly can't read.
        is_phone = (self.root / "Android").is_dir() and (self.root / "DCIM").is_dir()
        self.hidden_at_root = {"Android"} if is_phone else set()
        if not self.root.is_dir():
            sys.exit(f"LOCAL_ROOT folder not found or not readable: {self.root}")

    def _p(self, rel):
        return self.root / rel if rel else self.root

    def scandir(self, rel):
        with os.scandir(self._p(rel)) as it:
            for e in it:
                yield _entry(e)

    def read(self, rel):
        return self._p(rel).read_bytes()

    def exists(self, rel):
        return self._p(rel).exists()

    def remove(self, rel):
        self._p(rel).unlink()

    def makedirs(self, rel):
        self._p(rel).mkdir(parents=True, exist_ok=True)

    def rename(self, src, dst):
        self._p(src).rename(self._p(dst))


# --------------------------------------------------------------------------- helpers
class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def clean(rel: str) -> str:
    """Normalise a share-relative path and refuse anything that escapes the share."""
    rel = (rel or "").replace("\\", "/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ApiError(400, "Invalid path")
    return "/".join(parts)


def is_image(name: str) -> bool:
    """Visible image files only: hidden files (incl. .trashed-… and .pending-…) are excluded."""
    return posixpath.splitext(name)[1].lower() in IMAGE_EXT and not name.startswith(".")


def trashed_original_name(name: str):
    """'.trashed-1795908041-IMG_1.jpg' -> 'IMG_1.jpg' (None if not a trashed image name)."""
    m = TRASHED_RE.match(name)
    return m.group(2) if m and is_image(m.group(2)) else None


def visible_dir(name: str, parent: str = None) -> bool:
    if name.startswith(".") or name in IGNORED_DIRS:
        return False
    return not (parent == "" and name in storage.hidden_at_root)


def join(a, b):
    return f"{a}/{b}" if a else b


def as_bool(v, default):
    return default if v is None else v.lower() in ("1", "true", "yes", "on")


_lock = threading.Lock()


def load_kept() -> set:
    try:
        return set(json.loads(STATE_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        return set()


def save_kept(kept: set):
    STATE_FILE.write_text(json.dumps(sorted(kept), indent=0))


# --------------------------------------------------------------------------- API
def api_config(q):
    return {"source": storage.label, "delete_mode": DELETE_MODE, "trash_days": TRASH_DAYS}


def api_browse(q):
    path = clean(q.get("path", [""])[0])
    folders, images = [], 0
    for e in storage.scandir(path):
        if e.is_dir and visible_dir(e.name, path):
            folders.append(e.name)
        elif not e.is_dir and is_image(e.name):
            images += 1
    return {"path": path, "folders": sorted(folders, key=str.lower), "image_count": images}


def list_photos(folders, recursive):
    """Walk the chosen folders. Unreadable folders are skipped and reported, not fatal."""
    found, skipped = {}, []

    def walk(rel):
        try:
            entries = list(storage.scandir(rel))
        except OSError as e:
            skipped.append(f"{rel or '(root)'}: {e.strerror or e}")
            return
        for e in entries:
            p = join(rel, e.name)
            if e.is_dir:
                if recursive and visible_dir(e.name, rel):
                    walk(p)
            elif is_image(e.name):
                found[p] = {"path": p, "size": e.size, "mtime": e.mtime}

    for f in dict.fromkeys(clean(f) for f in folders):
        walk(f)
    return sorted(found.values(), key=lambda x: x["path"].lower()), skipped


# ---- fingerprint cache: path -> {size, mtime, sha, dh, w, h}; reused while size+mtime match
_cache_lock = threading.Lock()
try:
    _hash_cache = json.loads(HASH_CACHE_FILE.read_text())
except (FileNotFoundError, ValueError):
    _hash_cache = {}


def save_hash_cache():
    with _cache_lock:
        data = json.dumps(_hash_cache, separators=(",", ":"))
    tmp = HASH_CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(data)
    os.replace(tmp, HASH_CACHE_FILE)


def forget_hash(path):
    with _cache_lock:
        _hash_cache.pop(path, None)


class ScanJob:
    """Background scan: list photos, fingerprint them, group duplicates/similar ones."""

    def __init__(self, folders, recursive, skip_kept, level):
        self.args = (folders, recursive, skip_kept, level)
        self.cancelled = False
        self.state = {"status": "running", "phase": "Finding photos…", "done": 0, "total": 0}
        threading.Thread(target=self._run, daemon=True).start()

    def _progress(self, phase, done, total):
        self.state.update(phase=phase, done=done, total=total)

    def _run(self):
        try:
            self.state.update(status="done", result=self._scan())
        except Exception as e:
            traceback.print_exc()
            self.state.update(status="error", error=f"{type(e).__name__}: {e}")

    def _fingerprint_all(self, photos):
        todo = []
        with _cache_lock:
            for p in photos:
                c = _hash_cache.get(p["path"])
                if (c and c["size"] == p["size"] and c["mtime"] == p["mtime"]
                        and c.get("v") == similar.FINGERPRINT_VERSION):
                    p.update({k: c.get(k) for k in ("sha", "dh", "dh2", "w", "h", "t")})
                else:
                    todo.append(p)
        total, done, last_save = len(photos), len(photos) - len(todo), time.time()
        self._progress("Analysing photos…", done, total)

        def work(p):
            if self.cancelled:
                return p, None
            try:
                return p, similar.fingerprint(storage.read(p["path"]))
            except OSError as e:
                return p, e

        workers = 2 if isinstance(storage, SMBStorage) else min(4, os.cpu_count() or 2)
        with ThreadPoolExecutor(workers) as pool:
            for p, fp in pool.map(work, todo):
                done += 1
                if isinstance(fp, dict):
                    p.update(fp)
                    with _cache_lock:
                        _hash_cache[p["path"]] = {"size": p["size"], "mtime": p["mtime"], **fp}
                else:
                    p["unreadable"] = True
                if time.time() - last_save > 20:  # survive the app being killed mid-scan
                    save_hash_cache()
                    last_save = time.time()
                self._progress("Analysing photos…", done, total)
        if todo:
            save_hash_cache()
        if self.cancelled:
            raise RuntimeError("Scan cancelled")

    def _scan(self):
        folders, recursive, skip_kept, level = self.args
        photos, skipped = list_photos(folders, recursive)
        kept = load_kept() if skip_kept else set()
        groups = []
        if level != "off" and photos:
            self._fingerprint_all(photos)
            photos = [p for p in photos if not p.get("unreadable")]
            self._progress("Comparing photos…", 0, len(photos))
            raw = similar.group(photos, level, lambda d, t: self._progress("Comparing photos…", d, t))
            taken_at = lambda p: (p.get("t") or similar.name_time(p["path"]) or p["mtime"], p["path"])
            for g in raw:
                members = sorted((photos[i] for i in g["members"]), key=taken_at)
                if skip_kept and all(m["path"] in kept for m in members):
                    continue
                groups.append(self._describe(members, kept, g["reasons"]))
            groups.sort(key=lambda g: g["members"][0]["path"].lower())

        # Photos in a group are shown with their group; groups made only of already-kept
        # photos were dropped above, and their members are excluded below via `kept`.
        in_groups = {m["path"] for g in groups for m in g["members"]}
        singles = [{"type": "photo", "path": p["path"]} for p in photos
                   if p["path"] not in in_groups and p["path"] not in kept]
        return {"items": groups + singles, "photo_count": len(photos), "group_count": len(groups),
                "skipped_dirs": skipped}

    @staticmethod
    def _describe(members, kept, reasons):
        # Number the sets of byte-identical files so the UI can label them.
        sha_ids, counts = {}, {}
        for m in members:
            counts[m["sha"]] = counts.get(m["sha"], 0) + 1
        out, seen = [], set()
        for m in members:
            same = counts[m["sha"]] > 1
            if same and m["sha"] not in sha_ids:
                sha_ids[m["sha"]] = len(sha_ids) + 1
            # Suggest deleting extra identical copies; keep the oldest of each set.
            suggest = "delete" if same and m["sha"] in seen else "keep"
            seen.add(m["sha"])
            out.append({"path": m["path"], "size": m["size"], "mtime": m["mtime"], "w": m.get("w"),
                        "h": m.get("h"), "copy_set": sha_ids.get(m["sha"]) if same else None,
                        "kept_before": m["path"] in kept, "suggest": suggest})
        if len(counts) == 1:
            kind = "exact"
        elif "similar" not in reasons:
            kind = "burst"     # grouped only because they were taken seconds apart
        else:
            kind = "similar"
        return {"type": "group", "kind": kind, "members": out}


_job = None


def api_scan_start(body):
    global _job
    if not isinstance(body, dict):
        raise ApiError(400, "Expected JSON body")
    level = body.get("level", "normal")
    if level not in ("off", "exact", *similar.LEVELS):
        raise ApiError(400, f"Unknown grouping level: {level}")
    if _job:
        _job.cancelled = True
    _job = ScanJob(list(body.get("folders") or []), bool(body.get("recursive")),
                   bool(body.get("skip_kept", True)), level)
    return {"ok": True}


def api_scan_status(q):
    if not _job:
        raise ApiError(404, "No scan has been started")
    return _job.state


def api_scan_cancel(body):
    if _job:
        _job.cancelled = True
    return {"ok": True}

def photo_bytes(q):
    """Returns (bytes, content_type)."""
    path = clean(q.get("path", [""])[0])
    try:
        w = int(q.get("w", ["2048"])[0])
    except ValueError:
        w = 2048
    name = posixpath.basename(path)
    if not (is_image(name) or trashed_original_name(name)):
        raise ApiError(400, "Not an image")
    data = storage.read(path)
    if Image is not None and not path.lower().endswith(".gif"):  # keep animated GIFs as-is
        try:
            img = Image.open(io.BytesIO(data))
            img = ImageOps.exif_transpose(img)  # respect camera rotation
            img.thumbnail((min(w, 4096), min(w, 4096)))
            out = io.BytesIO()
            img.convert("RGB").save(out, "JPEG", quality=85)
            return out.getvalue(), "image/jpeg"
        except Exception:
            pass  # fall through and send the original bytes
    return data, mimetypes.guess_type(path)[0] or "application/octet-stream"


def body_path(body):
    if not isinstance(body, dict) or not isinstance(body.get("path"), str):
        raise ApiError(400, "Expected JSON body {\"path\": ...}")
    return clean(body["path"])


def api_keep(body):
    with _lock:
        kept = load_kept()
        kept.add(body_path(body))
        save_kept(kept)
    return {"ok": True}


def api_unkeep(body):
    with _lock:
        kept = load_kept()
        kept.discard(body_path(body))
        save_kept(kept)
    return {"ok": True}


def api_delete(body):
    return delete_one(body_path(body))


def delete_one(path):
    """Trash (default) or permanently delete one photo. Returns {"ok", "trashed": new path?}."""
    if not path or not is_image(posixpath.basename(path)):
        raise ApiError(400, "Refusing to delete a non-image")
    if DELETE_MODE == "trash":
        return {"ok": True, "trashed": trash_one(path)}
    storage.remove(path)
    forget_hash(path)
    return {"ok": True}


# ---- soft delete: rename in place to .trashed-<expiry>-<name> (Android's own convention)
_trash_lock = threading.Lock()


def load_trash() -> dict:
    try:
        return json.loads(TRASH_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_trash(records: dict):
    tmp = TRASH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(records, indent=1))
    os.replace(tmp, TRASH_FILE)


def trash_one(path):
    folder, name = posixpath.split(path)
    expires = int(time.time() + TRASH_DAYS * 86400)
    dest = join(folder, f".trashed-{expires}-{name}")
    while storage.exists(dest):  # practically never: same name trashed in the same second
        expires += 1
        dest = join(folder, f".trashed-{expires}-{name}")
    storage.rename(path, dest)
    forget_hash(path)
    with _trash_lock:
        records = load_trash()
        records[dest] = {"original": path, "trashed_at": int(time.time()), "expires": expires}
        save_trash(records)
    return dest


def restore_one(trashed):
    folder, name = posixpath.split(trashed)
    original = trashed_original_name(name)
    if not original:
        raise ApiError(400, "Not a trashed photo")
    stem, ext = posixpath.splitext(original)
    target, n = join(folder, original), 1
    while storage.exists(target):  # don't overwrite a photo that has the same name now
        target, n = join(folder, f"{stem} ({n}){ext}"), n + 1
    storage.rename(trashed, target)
    with _trash_lock:
        records = load_trash()
        records.pop(trashed, None)
        save_trash(records)
    return target


def api_restore(body):
    return {"ok": True, "restored": restore_one(body_path(body))}


def api_trash(q):
    """Photos this app trashed that are still in the trash (restored/purged ones are dropped)."""
    with _trash_lock:
        records = load_trash()
        live = {p: r for p, r in records.items() if storage.exists(p)}
        if len(live) != len(records):
            save_trash(live)
    items = [{"path": p, **r} for p, r in live.items()]
    items.sort(key=lambda r: r["trashed_at"], reverse=True)
    return {"items": items, "trash_days": TRASH_DAYS}


def api_trash_empty(body):
    """Permanently delete trashed photos: {"paths": [...]} or {"all": true}."""
    if not isinstance(body, dict):
        raise ApiError(400, "Expected JSON body")
    with _trash_lock:
        records = load_trash()
    paths = list(records) if body.get("all") else [clean(p) for p in body.get("paths") or []]
    results = {}
    for p in paths:
        if not trashed_original_name(posixpath.basename(p)):
            results[p] = "error: not a trashed photo"
            continue
        try:
            if storage.exists(p):
                storage.remove(p)
            results[p] = "deleted"
        except Exception as e:
            results[p] = f"error: {type(e).__name__}: {e}"
    with _trash_lock:
        records = load_trash()
        for p, r in results.items():
            if r == "deleted":
                records.pop(p, None)
        save_trash(records)
    return {"results": results}


def purge_expired():
    """Backup for Android's own clean-up (and the only clean-up on SMB): permanently delete
    photos this app trashed once they're past their expiry date."""
    now = time.time()
    with _trash_lock:
        records = load_trash()
    expired = [p for p, r in records.items() if r["expires"] < now]
    if not expired:
        return
    done = 0
    for p in expired:
        try:
            if storage.exists(p):
                storage.remove(p)
                done += 1
        except Exception as e:
            print(f"Couldn't delete expired trash {p}: {e}", file=sys.stderr)
            continue
        with _trash_lock:
            recs = load_trash()
            recs.pop(p, None)
            save_trash(recs)
    if done:
        print(f"Emptied {done} expired photo(s) from the trash.")


def api_decide(body):
    """Apply a group decision: {"keep": [paths], "delete": [paths]}. Reports per-file results."""
    if not isinstance(body, dict):
        raise ApiError(400, "Expected JSON body")
    keep = [clean(p) for p in body.get("keep") or [] if isinstance(p, str)]
    delete = [clean(p) for p in body.get("delete") or [] if isinstance(p, str)]
    if set(keep) & set(delete):
        raise ApiError(400, "A photo can't be both kept and deleted")
    results = {}
    trashed = {}
    for path in delete:
        try:
            r = delete_one(path)
            results[path] = "deleted"
            if r.get("trashed"):
                trashed[path] = r["trashed"]
        except Exception as e:  # report and carry on with the rest
            results[path] = f"error: {type(e).__name__}: {e}"
    with _lock:
        kept = load_kept()
        kept.update(keep)
        save_kept(kept)
    results.update({p: "kept" for p in keep})
    if delete:
        save_hash_cache()
    return {"results": results, "trashed": trashed}


GET_ROUTES = {"/api/config": api_config, "/api/browse": api_browse, "/api/scan": api_scan_status,
              "/api/trash": api_trash}
POST_ROUTES = {
    "/api/keep": api_keep, "/api/unkeep": api_unkeep, "/api/delete": api_delete, "/api/decide": api_decide,
    "/api/scan": api_scan_start, "/api/scan/cancel": api_scan_cancel,
    "/api/restore": api_restore, "/api/trash/empty": api_trash_empty,
}


# --------------------------------------------------------------------------- HTTP server
class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoSwipe"

    def log_message(self, fmt, *args):  # quieter: only log errors
        pass

    def send(self, status, data: bytes, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, status=200):
        self.send(status, json.dumps(obj).encode(), "application/json", {"Cache-Control": "no-store"})

    def authorized(self):
        """Optional password so other people on your Wi-Fi can't delete your photos."""
        if not APP_PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, pw = base64.b64decode(header[6:]).decode().split(":", 1)
                if secrets.compare_digest(pw.encode(), APP_PASSWORD.encode()):
                    return True
            except Exception:
                pass
        self.send(401, b"Password required", "text/plain", {"WWW-Authenticate": 'Basic realm="Photo Swipe"'})
        return False

    def handle_api(self, fn):
        try:
            fn()
        except ApiError as e:
            self.send_json({"detail": str(e)}, e.status)
        except Exception as e:
            print(f"Error on {self.command} {self.path}:", file=sys.stderr)
            traceback.print_exc()
            self.send_json({"detail": f"{type(e).__name__}: {e}"}, 500)

    def do_GET(self):
        if not self.authorized():
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in GET_ROUTES:
            self.handle_api(lambda: self.send_json(GET_ROUTES[url.path](q)))
        elif url.path == "/api/photo":
            def go():
                data, ctype = photo_bytes(q)
                self.send(200, data, ctype, {"Cache-Control": "private, max-age=3600"})
            self.handle_api(go)
        else:
            self.serve_static(url.path)

    def do_POST(self):
        if not self.authorized():
            return
        url = urlparse(self.path)
        if url.path not in POST_ROUTES:
            return self.send_json({"detail": "Not found"}, 404)

        def go():
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"null")
            except ValueError:
                raise ApiError(400, "Invalid JSON")
            self.send_json(POST_ROUTES[url.path](body))
        self.handle_api(go)

    def serve_static(self, path):
        rel = path.lstrip("/") or "index.html"
        target = (STATIC_DIR / rel).resolve()
        if target.is_dir():
            target = target / "index.html"
        if STATIC_DIR not in target.parents or not target.is_file():
            return self.send(404, b"Not found", "text/plain")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self.send(200, target.read_bytes(), ctype, {"Cache-Control": "no-cache"})


def lan_ip():
    """Best guess at this device's address on the local network (sends no packets)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "<this-device's-IP>"


if os.getenv("SMB_SERVER"):
    storage = SMBStorage()
elif os.getenv("LOCAL_ROOT"):
    storage = LocalStorage(os.environ["LOCAL_ROOT"])
else:
    sys.exit("Set SMB_SERVER + SMB_SHARE (+ SMB_USER/SMB_PASSWORD) in .env, or LOCAL_ROOT. See README.md.")

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    host = os.getenv("HOST", "0.0.0.0")
    if Image is None:
        print("Note: Pillow isn't installed, so photos are sent full-size (slower) and may appear sideways.")
    print(f"Photo source: {storage.label}")
    print("Delete mode:  " + (f"trash (kept {TRASH_DAYS:g} days, restorable)" if DELETE_MODE == "trash"
                              else "PERMANENT delete"))
    threading.Thread(target=purge_expired, daemon=True).start()
    print(f"\nOpen this on your iPad:      http://{lan_ip()}:{port}")
    print(f"Or on this device itself:   http://localhost:{port}\n(Ctrl+C to stop)")
    ThreadingHTTPServer.daemon_threads = True
    try:
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass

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
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
IGNORED_DIRS = {"@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN", "System Volume Information", ".Trashes"}

DELETE_MODE = os.getenv("DELETE_MODE", "delete").lower()  # "delete" (permanent) or "trash"
TRASH_DIR = os.getenv("TRASH_DIR", "_photo_swipe_trash").strip("/\\")
STATE_FILE = Path(os.getenv("STATE_FILE", BASE_DIR / "kept.json"))
APP_PASSWORD = os.getenv("APP_PASSWORD", "")


# --------------------------------------------------------------------------- storage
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

    def _unc(self, rel: str) -> str:
        base = f"\\\\{self.server}\\{self.share}"
        return base + ("\\" + rel.replace("/", "\\") if rel else "")

    def scandir(self, rel):
        for e in self.c.scandir(self._unc(rel), **self.kw):
            yield e.name, e.is_dir()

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

    def _p(self, rel):
        return self.root / rel if rel else self.root

    def scandir(self, rel):
        for e in os.scandir(self._p(rel)):
            yield e.name, e.is_dir()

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
    return posixpath.splitext(name)[1].lower() in IMAGE_EXT and not name.startswith("._")


def visible_dir(name: str) -> bool:
    return not name.startswith(".") and name not in IGNORED_DIRS and name != TRASH_DIR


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
    return {"source": storage.label, "delete_mode": DELETE_MODE, "trash_dir": TRASH_DIR}


def api_browse(q):
    path = clean(q.get("path", [""])[0])
    folders, images = [], 0
    for name, is_dir in storage.scandir(path):
        if is_dir and visible_dir(name):
            folders.append(name)
        elif not is_dir and is_image(name):
            images += 1
    return {"path": path, "folders": sorted(folders, key=str.lower), "image_count": images}


def api_photos(q):
    recursive = as_bool(q.get("recursive", [None])[0], False)
    kept = load_kept() if as_bool(q.get("skip_kept", [None])[0], True) else set()
    found = set()

    def walk(rel):
        for name, is_dir in storage.scandir(rel):
            p = join(rel, name)
            if is_dir:
                if recursive and visible_dir(name):
                    walk(p)
            elif is_image(name) and p not in kept:
                found.add(p)

    for f in dict.fromkeys(clean(f) for f in q.get("folder", [])):
        walk(f)
    return {"photos": sorted(found, key=str.lower), "skipped_kept": len(kept)}


def photo_bytes(q):
    """Returns (bytes, content_type)."""
    path = clean(q.get("path", [""])[0])
    try:
        w = int(q.get("w", ["2048"])[0])
    except ValueError:
        w = 2048
    if not is_image(posixpath.basename(path)):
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
    path = body_path(body)
    if not path or not is_image(posixpath.basename(path)):
        raise ApiError(400, "Refusing to delete a non-image")
    if DELETE_MODE == "trash":
        storage.makedirs(TRASH_DIR)
        stem, ext = posixpath.splitext(posixpath.basename(path))
        dest, n = join(TRASH_DIR, stem + ext), 1
        while storage.exists(dest):
            dest, n = join(TRASH_DIR, f"{stem} ({n}){ext}"), n + 1
        storage.rename(path, dest)
        return {"ok": True, "moved_to": dest}
    storage.remove(path)
    return {"ok": True}


GET_ROUTES = {"/api/config": api_config, "/api/browse": api_browse, "/api/photos": api_photos}
POST_ROUTES = {"/api/keep": api_keep, "/api/unkeep": api_unkeep, "/api/delete": api_delete}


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
    print(f"Delete mode:  {DELETE_MODE}")
    print(f"\nOpen this on your iPad:  http://{lan_ip()}:{port}\n(Ctrl+C to stop)")
    ThreadingHTTPServer.daemon_threads = True
    try:
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass

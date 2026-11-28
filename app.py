"""
Photo Swipe — Tinder-style photo culling for photos on an SMB share.

Run this on any computer on the same network as your SMB server, then open
http://<this-computer-ip>:8000 in Safari on your iPad.

Configuration is via environment variables (or a .env file next to this script).
See README.md.
"""
import base64
import io
import json
import mimetypes
import os
import posixpath
import secrets
import threading
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel

try:  # Optional HEIC/HEIF (iPhone photo) support
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}
# Folders that NAS devices/OSes create and that you never want to browse
IGNORED_DIRS = {"@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN", "System Volume Information", ".Trashes"}

DELETE_MODE = os.getenv("DELETE_MODE", "delete").lower()  # "delete" (permanent) or "trash"
TRASH_DIR = os.getenv("TRASH_DIR", "_photo_swipe_trash").strip("/\\")
STATE_FILE = Path(os.getenv("STATE_FILE", BASE_DIR / "kept.json"))
APP_PASSWORD = os.getenv("APP_PASSWORD", "")


# --------------------------------------------------------------------------- storage
class SMBStorage:
    """Talks to the SMB share directly (no need to mount it on this computer)."""

    def __init__(self):
        import smbclient

        self.c = smbclient
        self.server = os.environ["SMB_SERVER"]
        self.share = os.environ["SMB_SHARE"].strip("/\\")
        port = int(os.getenv("SMB_PORT", "445"))
        # Global defaults so dropped connections reconnect automatically.
        smbclient.ClientConfig(username=os.getenv("SMB_USER"), password=os.getenv("SMB_PASSWORD"))
        smbclient.register_session(
            self.server, username=os.getenv("SMB_USER"), password=os.getenv("SMB_PASSWORD"), port=port
        )
        self.label = f"smb://{self.server}/{self.share}"

    def _unc(self, rel: str) -> str:
        base = f"\\\\{self.server}\\{self.share}"
        return base + ("\\" + rel.replace("/", "\\") if rel else "")

    def scandir(self, rel):
        for e in self.c.scandir(self._unc(rel)):
            yield e.name, e.is_dir()

    def read(self, rel) -> bytes:
        with self.c.open_file(self._unc(rel), mode="rb") as f:
            return f.read()

    def exists(self, rel) -> bool:
        return self.c.path.exists(self._unc(rel))

    def remove(self, rel):
        self.c.remove(self._unc(rel))

    def makedirs(self, rel):
        self.c.makedirs(self._unc(rel), exist_ok=True)

    def rename(self, src, dst):
        self.c.rename(self._unc(src), self._unc(dst))


class LocalStorage:
    """Fallback: a folder on this computer (e.g. an SMB share you've already mounted)."""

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


if os.getenv("SMB_SERVER"):
    storage = SMBStorage()
elif os.getenv("LOCAL_ROOT"):
    storage = LocalStorage(os.environ["LOCAL_ROOT"])
else:
    raise SystemExit("Set SMB_SERVER + SMB_SHARE (+ SMB_USER/SMB_PASSWORD), or LOCAL_ROOT. See README.md.")


# --------------------------------------------------------------------------- helpers
def clean(rel: str) -> str:
    """Normalise a share-relative path and refuse anything that escapes the share."""
    rel = (rel or "").replace("\\", "/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise HTTPException(400, "Invalid path")
    return "/".join(parts)


def is_image(name: str) -> bool:
    return posixpath.splitext(name)[1].lower() in IMAGE_EXT and not name.startswith("._")


def visible_dir(name: str) -> bool:
    return not name.startswith(".") and name not in IGNORED_DIRS and name != TRASH_DIR


def join(a, b):
    return f"{a}/{b}" if a else b


_lock = threading.Lock()


def load_kept() -> set:
    try:
        return set(json.loads(STATE_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        return set()


def save_kept(kept: set):
    STATE_FILE.write_text(json.dumps(sorted(kept), indent=0))


# --------------------------------------------------------------------------- app
app = FastAPI(title="Photo Swipe")


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    """Optional password so other people on your Wi-Fi can't delete your photos."""
    if APP_PASSWORD:
        ok = False
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            try:
                _, pw = base64.b64decode(header[6:]).decode().split(":", 1)
                ok = secrets.compare_digest(pw, APP_PASSWORD)
            except Exception:
                pass
        if not ok:
            return Response("Password required", 401, {"WWW-Authenticate": 'Basic realm="Photo Swipe"'})
    return await call_next(request)


@app.exception_handler(Exception)
async def on_error(request, exc):
    return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.get("/api/config")
def config():
    return {"source": storage.label, "delete_mode": DELETE_MODE, "trash_dir": TRASH_DIR}


@app.get("/api/browse")
def browse(path: str = ""):
    path = clean(path)
    folders, images = [], 0
    for name, is_dir in storage.scandir(path):
        if is_dir and visible_dir(name):
            folders.append(name)
        elif not is_dir and is_image(name):
            images += 1
    return {"path": path, "folders": sorted(folders, key=str.lower), "image_count": images}


@app.get("/api/photos")
def photos(folder: list[str] = Query(default=[]), recursive: bool = False, skip_kept: bool = True):
    kept = load_kept() if skip_kept else set()
    found = []

    def walk(rel):
        for name, is_dir in storage.scandir(rel):
            p = join(rel, name)
            if is_dir:
                if recursive and visible_dir(name):
                    walk(p)
            elif is_image(name) and p not in kept:
                found.append(p)

    for f in dict.fromkeys(clean(f) for f in folder):  # de-duplicate, keep order
        walk(f)
    found = sorted(set(found), key=str.lower)
    return {"photos": found, "skipped_kept": len(kept)}


@app.get("/api/photo")
def photo(path: str, w: int = 2048):
    path = clean(path)
    if not is_image(posixpath.basename(path)):
        raise HTTPException(400, "Not an image")
    data = storage.read(path)
    headers = {"Cache-Control": "private, max-age=3600"}
    ext = posixpath.splitext(path)[1].lower()
    if ext != ".gif":  # keep animated GIFs as-is
        try:
            img = Image.open(io.BytesIO(data))
            img = ImageOps.exif_transpose(img)  # respect camera rotation
            img.thumbnail((min(w, 4096), min(w, 4096)))
            out = io.BytesIO()
            img.convert("RGB").save(out, "JPEG", quality=85)
            return Response(out.getvalue(), media_type="image/jpeg", headers=headers)
        except Exception:
            pass  # fall through and send the original bytes
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return Response(data, media_type=mime, headers=headers)


class PathBody(BaseModel):
    path: str


@app.post("/api/keep")
def keep(body: PathBody):
    with _lock:
        kept = load_kept()
        kept.add(clean(body.path))
        save_kept(kept)
    return {"ok": True}


@app.post("/api/unkeep")
def unkeep(body: PathBody):
    with _lock:
        kept = load_kept()
        kept.discard(clean(body.path))
        save_kept(kept)
    return {"ok": True}


@app.post("/api/delete")
def delete(body: PathBody):
    path = clean(body.path)
    if not path or not is_image(posixpath.basename(path)):
        raise HTTPException(400, "Refusing to delete a non-image")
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


app.mount("/", StaticFiles(directory=BASE_DIR / "static", html=True), name="static")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")))

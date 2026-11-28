"""
Finding exact duplicates and visually similar photos.

- Exact duplicates: identical file contents (SHA-256).
- Similar photos: a 64-bit "difference hash" (dHash) of a tiny greyscale version
  of each photo. Light edits (colour, exposure, filters, small crops, resizing)
  barely change it, so photos whose hashes differ in only a few bits are grouped.
- Edited copies that are named after the original (IMG_1234-edited.jpg,
  PXL_...~2.jpg, "IMG_1234 (1).jpg", "IMG_1234 - Copy.jpg") are grouped with
  a looser visual check, since heavier edits change the hash more.
"""
import hashlib
import io
import posixpath
import re

try:
    from PIL import Image, ImageOps
except ImportError:  # grouping by similarity needs Pillow; exact duplicates don't
    Image = None

try:
    import numpy as np
except ImportError:
    np = None

# How many of the 64 hash bits may differ for photos to count as "similar".
LEVELS = {"strict": 6, "normal": 10, "loose": 16}
# Looser limit for files whose names say they're copies/edits of each other.
NAME_MATCH_LIMIT = 20

_EDIT_SUFFIX = re.compile(
    r"(?:[\s_-]*(?:edited|edit|copy|effects|collage|bearbeitet)|~\d+|\s*\(\d+\))+$",
    re.IGNORECASE,
)


def base_stem(path: str) -> str:
    """'DCIM/Camera/IMG_1234-edited (1).jpg' -> 'img_1234'."""
    stem = posixpath.splitext(posixpath.basename(path))[0]
    return _EDIT_SUFFIX.sub("", stem).lower()


def _dhash(img) -> int:
    g = img.convert("L").resize((9, 8), Image.LANCZOS)
    px = g.tobytes()
    bits = 0
    for row in range(8):
        for col in range(8):
            i = row * 9 + col
            bits = (bits << 1) | (px[i] > px[i + 1])
    return bits


def fingerprint(data: bytes) -> dict:
    """SHA-256 of the file, plus dHash and pixel size when the image can be decoded."""
    fp = {"sha": hashlib.sha256(data).hexdigest(), "dh": None, "w": None, "h": None}
    if Image is None:
        return fp
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if img.getexif().get(0x0112) in (5, 6, 7, 8):  # rotated 90° by EXIF
            w, h = h, w
        img.draft("L", (128, 128))  # JPEG: decode at reduced size, much faster
        img = ImageOps.exif_transpose(img)
        fp.update(dh=f"{_dhash(img):016x}", w=w, h=h)
    except Exception:
        pass
    return fp


class _UnionFind:
    def __init__(self, n):
        self.parent = list(range(n))

    def find(self, i):
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _close_pairs(hashes, limit, progress=None):
    """Yield (i, j) for every pair of hashes within `limit` differing bits."""
    idx = [i for i, h in enumerate(hashes) if h is not None]
    vals = [hashes[i] for i in idx]
    n = len(vals)
    if np is not None and hasattr(np, "bitwise_count") and n > 1:
        arr = np.array(vals, dtype=np.uint64)
        for a in range(n - 1):
            d = np.bitwise_count(arr[a + 1 :] ^ arr[a])
            for b in np.nonzero(d <= limit)[0]:
                yield idx[a], idx[a + 1 + int(b)]
            if progress and a % 500 == 0:
                progress(a, n)
        return
    for a in range(n - 1):
        va = vals[a]
        for b in range(a + 1, n):
            if (va ^ vals[b]).bit_count() <= limit:
                yield idx[a], idx[b]
        if progress and a % 200 == 0:
            progress(a, n)


def group(photos, level="normal", progress=None):
    """
    photos: list of dicts with at least 'path', 'sha', 'dh' (hex or None).
    level:  'exact' (identical files only) or one of LEVELS.
    Returns a list of groups: lists of indices into `photos`, each with 2+ members.
    """
    n = len(photos)
    uf = _UnionFind(n)

    by_sha = {}
    for i, p in enumerate(photos):
        by_sha.setdefault(p["sha"], []).append(i)
    for members in by_sha.values():
        for j in members[1:]:
            uf.union(members[0], j)

    if level in LEVELS:
        hashes = [int(p["dh"], 16) if p.get("dh") else None for p in photos]
        for i, j in _close_pairs(hashes, LEVELS[level], progress):
            uf.union(i, j)
        by_name = {}
        for i, p in enumerate(photos):
            if hashes[i] is not None:
                by_name.setdefault(base_stem(p["path"]), []).append(i)
        for members in by_name.values():
            for a in range(len(members)):
                for b in range(a + 1, len(members)):
                    i, j = members[a], members[b]
                    if (hashes[i] ^ hashes[j]).bit_count() <= NAME_MATCH_LIMIT:
                        uf.union(i, j)

    groups = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(i)
    return [g for g in groups.values() if len(g) > 1]

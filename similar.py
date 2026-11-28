"""
Finding exact duplicates, edits, and shots taken together.

- Exact duplicates: identical file contents (SHA-256).
- Edits: "difference hashes" of a tiny greyscale version of each photo. A detailed 256-bit
  hash (dh2) separates unrelated photos well and tolerates colour/exposure edits, re-saves
  and resizing; a coarse 64-bit hash (dh) is more tolerant of light crops. Files named as
  copies/edits of each other (IMG_1234-edited.jpg, PXL_...~2.jpg, "IMG_1234 (1).jpg") get a
  looser check.
- Bursts: photos in the same folder taken within BURST_SECONDS of each other (capture time
  from EXIF, or from a timestamp in the file name), e.g. two shots of the same page.

Groups are built around a "centre" photo (the oldest): a photo joins a group only if it
matches the centre itself, so chains of loosely similar photos can't snowball into one
giant group.
"""
import calendar
import hashlib
import io
import posixpath
import re
from datetime import datetime

try:
    from PIL import Image, ImageOps
except ImportError:  # grouping by similarity needs Pillow; exact duplicates don't
    Image = None

FINGERPRINT_VERSION = 2

# Per level: (max detailed-hash distance, or (max coarse distance AND max detailed distance)).
LEVELS = {
    "strict": (16, None, None),   # re-saves, resizes, near-identical copies
    "normal": (32, 8, 90),        # + colour/exposure edits and light crops
    "loose": (48, 12, 110),       # + bigger crops; may occasionally pull in an unrelated photo
}
# Files whose names say they're copies/edits of each other: coarse-hash limit.
NAME_MATCH_LIMIT = 20
BURST_SECONDS = 10
MAX_BURST = 50   # split extremely long bursts (time-lapses, rapid screenshots)

_EDIT_SUFFIX = re.compile(
    r"(?:[\s_-]*(?:edited|edit|copy|effects|collage|bearbeitet)|~\d+|\s*\(\d+\))+$",
    re.IGNORECASE,
)


def base_stem(path: str) -> str:
    """'DCIM/Camera/IMG_1234-edited (1).jpg' -> 'img_1234'."""
    stem = posixpath.splitext(posixpath.basename(path))[0]
    return _EDIT_SUFFIX.sub("", stem).lower()


def _dhash(img, size=8) -> int:
    g = img.convert("L").resize((size + 1, size), Image.LANCZOS)
    px = g.tobytes()
    bits = 0
    for row in range(size):
        for col in range(size):
            i = row * (size + 1) + col
            bits = (bits << 1) | (px[i] > px[i + 1])
    return bits


_EXIF_IFD, _DATETIME_ORIGINAL, _DATETIME = 0x8769, 0x9003, 0x0132
_NAME_TIME = re.compile(r"(20\d\d)[-_]?(\d\d)[-_]?(\d\d)[-_ T]?(\d\d)[-_:.]?(\d\d)[-_:.]?(\d\d)")


def _to_seconds(y, mo, d, h, mi, s):
    """Seconds since 1970 treating the clock time as UTC: only used for differences."""
    try:
        return calendar.timegm(datetime(int(y), int(mo), int(d), int(h), int(mi), int(s)).timetuple())
    except ValueError:
        return None


def exif_time(img):
    try:
        exif = img.getexif()
        raw = exif.get_ifd(_EXIF_IFD).get(_DATETIME_ORIGINAL) or exif.get(_DATETIME)
        m = re.match(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)", str(raw or ""))
        return _to_seconds(*m.groups()) if m else None
    except Exception:
        return None


def name_time(path):
    m = _NAME_TIME.search(posixpath.basename(path))
    return _to_seconds(*m.groups()) if m else None


def fingerprint(data: bytes) -> dict:
    """SHA-256 of the file, plus hashes, pixel size and capture time when it can be decoded."""
    fp = {"sha": hashlib.sha256(data).hexdigest(), "dh": None, "dh2": None, "w": None, "h": None,
          "t": None, "v": FINGERPRINT_VERSION}
    if Image is None:
        return fp
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if img.getexif().get(0x0112) in (5, 6, 7, 8):  # rotated 90° by EXIF
            w, h = h, w
        fp["t"] = exif_time(img)
        img.draft("L", (256, 256))  # JPEG: decode at reduced size, much faster
        img = ImageOps.exif_transpose(img).convert("L")
        fp.update(dh=f"{_dhash(img, 8):016x}", dh2=f"{_dhash(img, 16):064x}", w=w, h=h)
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


def group(photos, level="normal", progress=None):
    """
    photos: dicts with 'path', 'sha', 'mtime' and (optionally) 'dh', 'dh2', 't'.
    level:  'exact' (identical files only) or one of LEVELS.
    Returns a list of groups: {"members": [indices into photos], "reasons": {"exact"|"burst"|"similar"}}.
    """
    n = len(photos)
    uf = _UnionFind(n)
    reasons = {}   # union-find root -> set of reasons

    def link(i, j, why):
        ri, rj = uf.find(i), uf.find(j)
        merged = reasons.pop(ri, set()) | reasons.pop(rj, set()) | {why}
        uf.union(i, j)
        reasons[uf.find(i)] = merged

    # 1. Identical files.
    by_sha = {}
    for i, p in enumerate(photos):
        by_sha.setdefault(p["sha"], []).append(i)
    for members in by_sha.values():
        for j in members[1:]:
            link(members[0], j, "exact")

    if level in LEVELS:
        # 2. Bursts: same folder, consecutive capture times within BURST_SECONDS.
        times = [p.get("t") or name_time(p["path"]) for p in photos]
        by_folder = {}
        for i, p in enumerate(photos):
            if times[i] is not None:
                by_folder.setdefault(posixpath.dirname(p["path"]), []).append(i)
        for members in by_folder.values():
            members.sort(key=lambda i: times[i])
            run = 1
            for a, b in zip(members, members[1:]):
                if 0 <= times[b] - times[a] <= BURST_SECONDS and run < MAX_BURST:
                    link(a, b, "burst")
                    run += 1
                else:
                    run = 1

        # 3. Edits/copies, clustered around a centre photo (no chaining).
        lim2, lim1, lim2_crop = LEVELS[level]
        units = {}
        for i in range(n):
            units.setdefault(uf.find(i), []).append(i)
        order = lambda i: (times[i] if times[i] is not None else photos[i]["mtime"], photos[i]["path"])
        reps = []   # (unit root, coarse hash, detailed hash, name stem) of each unit's oldest photo
        for root, members in units.items():
            r = min(members, key=order)
            if photos[r].get("dh2"):
                reps.append((order(r), root, int(photos[r]["dh"], 16), int(photos[r]["dh2"], 16), base_stem(photos[r]["path"])))
        reps.sort()
        taken = [False] * len(reps)
        for a in range(len(reps)):
            if taken[a]:
                continue
            _, ra, h1, h2, stem = reps[a]
            for b in range(a + 1, len(reps)):
                if taken[b]:
                    continue
                _, rb, g1, g2, stem_b = reps[b]
                d2 = (h2 ^ g2).bit_count()
                if d2 <= lim2:
                    ok = True
                else:
                    d1 = (h1 ^ g1).bit_count()
                    ok = ((lim1 is not None and d1 <= lim1 and d2 <= lim2_crop)
                          or (stem == stem_b and d1 <= NAME_MATCH_LIMIT))
                if ok:
                    taken[b] = True
                    link(ra, rb, "similar")
            if progress and a % 200 == 0:
                progress(a, len(reps))

    groups = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(i)
    return [{"members": g, "reasons": reasons.get(root, set())} for root, g in groups.items() if len(g) > 1]

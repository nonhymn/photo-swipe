#!/usr/bin/env python3
"""
Experiment: does Android treat a file renamed to ".trashed-<expiry>-<name>" as being in
its system trash (the one with automatic deletion after 30 days and "Restore")?

Uses two generated test images in Pictures/PhotoSwipeTrashTest. Never touches real photos.

Run in Termux (after termux-setup-storage), one step at a time:
    python tools/android_trash_test.py setup     # create 2 test images
    python tools/android_trash_test.py trash     # rename them with the .trashed- prefix
    python tools/android_trash_test.py status    # see what Android did (run again tomorrow)
    python tools/android_trash_test.py cleanup   # remove the test folder afterwards
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

TEST_DIR = Path(os.getenv("TRASH_TEST_DIR", Path.home() / "storage/shared/Pictures/PhotoSwipeTrashTest"))
RELATIVE = "Pictures/PhotoSwipeTrashTest"
STATE = Path(__file__).resolve().parent / "android_trash_test_state.json"
NAMES = {"A": "trash_test_A.jpg", "B": "trash_test_B.jpg"}
# A: normal 30-day expiry, for the restore test. B: expires in 15 minutes, for the auto-delete test.
EXPIRY = {"A": 30 * 24 * 3600, "B": 15 * 60}


def say(*lines):
    print("\n".join(lines))


def device_info():
    out = []
    for prop in ("ro.product.manufacturer", "ro.product.model", "ro.build.version.release"):
        try:
            out.append(subprocess.run(["getprop", prop], capture_output=True, text=True, timeout=5).stdout.strip())
        except Exception:
            out.append("?")
    return f"{out[0]} {out[1]}, Android {out[2]}"


def mediastore_rows():
    """Best effort: ask Android's media database what it thinks of the test files."""
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
    cmd = ["/system/bin/content", "query", "--uri", "content://media/external/file",
           "--projection", "_display_name:is_trashed:date_expires",
           "--where", f"relative_path LIKE '{RELATIVE}%'"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env)
        return (r.stdout + r.stderr).strip() or "(no rows)"
    except Exception as e:
        return f"(couldn't query: {e})"


def load():
    try:
        return json.loads(STATE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def setup():
    from PIL import Image, ImageDraw, ImageFont

    if not TEST_DIR.parent.is_dir():
        sys.exit("Can't see shared storage. Run  termux-setup-storage  and tap Allow first.")
    TEST_DIR.mkdir(parents=True, exist_ok=True)
    for key, name in NAMES.items():
        img = Image.new("RGB", (1200, 900), (200, 40, 40) if key == "A" else (40, 90, 200))
        d = ImageDraw.Draw(img)
        try:
            font = ImageFont.load_default(size=110)
        except TypeError:  # very old Pillow
            font = ImageFont.load_default()
        d.text((80, 330), f"TRASH TEST {key}", fill="white", font=font)
        img.save(TEST_DIR / name, "JPEG", quality=90)
    STATE.write_text(json.dumps({"device": device_info(), "setup_at": time.time()}))
    say(f"Created 2 test images in {RELATIVE}/  ({device_info()})", "",
        "Now, before the next step:",
        "  1. Open your Gallery app (and Google Photos / Files by Google if you use them).",
        "  2. Check that you can see a 'PhotoSwipeTrashTest' album/folder with a red 'A' and a blue 'B' image.",
        "     (If they don't show up, wait a minute and look again.)",
        "Then run:  python tools/android_trash_test.py trash")


def trash():
    st = load()
    now = int(time.time())
    for key, name in NAMES.items():
        src = TEST_DIR / name
        if not src.exists():
            sys.exit(f"{src} not found. Run the 'setup' step first.")
        expires = now + EXPIRY[key]
        dst = TEST_DIR / f".trashed-{expires}-{name}"
        os.rename(src, dst)
        st[key] = {"trashed_name": dst.name, "expires": expires}
    st["trashed_at"] = now
    STATE.write_text(json.dumps(st))
    say("Renamed both test images with the .trashed- prefix:",
        *[f"  {k}: {st[k]['trashed_name']}" for k in NAMES], "",
        "Now check, and note what you see:",
        "  1. Gallery / Google Photos: are the two test images gone from the album?",
        "  2. Trash or 'Recently deleted': look in Files by Google (☰ menu → Trash), your Gallery app's",
        "     trash, and Google Photos → Library → Trash. Does 'TRASH TEST A' or 'B' appear in any of them?",
        "     Which app(s), and does it show 'days left'?",
        "  3. If A appears in a trash: RESTORE image A from there. Leave B alone.",
        "Then run:  python tools/android_trash_test.py status",
        "and run 'status' again tomorrow, after the phone has been charging overnight,",
        "to see whether Android deleted B by itself (it expires 15 minutes from now).")


def status():
    st = load()
    say(f"Device: {st.get('device') or device_info()}", f"Folder: {RELATIVE}/", "")
    if not TEST_DIR.is_dir():
        say("The test folder doesn't exist. Run 'setup' first (or it was cleaned up).")
        return
    files = sorted(p.name for p in TEST_DIR.iterdir())
    say("Files in the folder (including hidden ones):", *[f"  {f}" for f in files] or ["  (empty)"], "")
    now = time.time()
    for key, name in NAMES.items():
        info = st.get(key)
        if name in files:
            verdict = ("RESTORED to its original folder (back to its normal name)" if info
                       else "not trashed yet (run 'trash')")
        elif info and info["trashed_name"] in files:
            left = info["expires"] - now
            when = f"{left / 86400:.1f} days" if left > 86400 else f"{left / 60:.0f} minutes"
            verdict = ("still in trash, " + (f"expires in {when}" if left > 0
                       else f"EXPIRED {-left / 3600:.1f} hours ago but not deleted yet"))
        elif any(f.endswith(name) for f in files):
            verdict = "renamed to: " + next(f for f in files if f.endswith(name))
        else:
            verdict = "GONE (deleted)" if info else "missing"
        say(f"Image {key}: {verdict}")
    say("", "What Android's media database says (is_trashed=1 means Android sees it as trashed):",
        mediastore_rows(), "",
        "Paste this whole output back to Claude, along with what you saw in the Gallery/trash apps.")


def cleanup():
    if TEST_DIR.is_dir():
        shutil.rmtree(TEST_DIR)
    STATE.unlink(missing_ok=True)
    say("Removed the test folder and state.")


if __name__ == "__main__":
    steps = {"setup": setup, "trash": trash, "status": status, "cleanup": cleanup}
    if len(sys.argv) != 2 or sys.argv[1] not in steps:
        sys.exit(__doc__)
    steps[sys.argv[1]]()

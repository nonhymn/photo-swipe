# Photo Swipe

Tinder-style photo culling for an SMB share, used from Safari on an iPad.
Swipe right (or ♥ / → key) to **keep**, swipe left (or ✕ / ← key) to **delete**.

Safari can't connect to SMB itself, so this small server runs on another device on
your network: an Android phone (Termux), a Mac/PC/Raspberry Pi, or a NAS via Docker.
The server reads the share, and the iPad opens the page it serves.

It uses only Python's built-in web server. The only required package is `smbprotocol`
(and not even that when using photos stored on the same device).

## Duplicates and similar photos

Before you swipe, the app can scan the chosen folders and group:

- **Identical copies** (byte-for-byte the same file, e.g. in `DCIM/Camera` and `Download`).
  Extra copies are pre-marked for deletion; the oldest is kept. Nothing is deleted until you tap the red button.
- **Similar photos**: edits of the same shot (brightness, filters, black & white, resized, lightly
  cropped), and files named as copies/edits of each other (`IMG_1234-edited.jpg`, `PXL_…~2.jpg`,
  `IMG_1234 (1).jpg`). Near-identical shots taken a second apart are usually grouped too.

Groups are shown side by side with size, resolution, date and folder. Tap a photo to see it
full-screen (tap again to zoom to full resolution), tap **Keep/Delete** on each, then apply.
Groups come first, then the remaining photos as normal swipe cards.

Pick how aggressive grouping is with the **Group** setting: *near-identical only*, *similar edits*
(default), *looser* (also catches bigger crops), *exact duplicates only*, or *off*.

The first scan reads every photo once, which can take a few minutes for thousands of photos on a
phone. Results are cached in `hash_cache.json`, so later scans only read new or changed photos.
Grouping by similarity needs Pillow; exact duplicates work without it.

## Using photos on the same Android phone

Instead of an SMB server, the app can work directly on the phone's own storage:

```bash
termux-setup-storage          # tap Allow
```

In `.env`, comment out `SMB_SERVER` and set
`LOCAL_ROOT=/data/data/com.termux/files/home/storage/shared`. You can then choose `DCIM`,
`Pictures`, `Download` and any other folder. Android's own `Android/` app-data folder is hidden,
and folders Android won't let Termux read are skipped (the app tells you how many).

You can swipe on the iPad (open the address the app prints) **or on the phone itself**: open
`http://localhost:8000` in the phone's browser.

## Run it on an Android phone (Termux)

Install Termux from F-Droid or Termux's GitHub releases, then:

```bash
pkg update
pkg install -y python python-pillow python-cryptography git
git clone https://github.com/nonhymn/photo-swipe && cd photo-swipe
pip install smbprotocol
cp .env.example .env && nano .env     # fill in your SMB details (see below)
termux-wake-lock                      # stops Android sleeping the server
python app.py
```

It prints the address to open on the iPad, e.g. `http://192.168.1.23:8000`.
Also set Termux's battery usage to "Unrestricted" in Android settings, and keep the phone plugged in for long sessions.

To update later: `cd ~/photo-swipe && git pull`.

## Run it on a Mac / Linux / Windows computer

```bash
cd photo-swipe
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # then edit .env
python app.py
```

## Run it on a NAS with Docker

```bash
docker build -t photo-swipe .
docker run -d --name photo-swipe -p 8000:8000 --env-file .env -v photo-swipe-data:/data photo-swipe
```

## Settings (.env)

```
SMB_SERVER=192.168.1.50
SMB_SHARE=photos
SMB_USER=alex
SMB_PASSWORD='my secret password'
APP_PASSWORD='pick-anything'
DELETE_MODE=delete
```

| Variable | Meaning |
|---|---|
| `SMB_SERVER` | IP address of the SMB server (an IP is more reliable than a `.local` name) |
| `SMB_SHARE` | Share name only, e.g. `photos` for `smb://192.168.1.50/photos/2024`; you pick subfolders in the app |
| `SMB_USER`, `SMB_PASSWORD` | The account you log in to the share with. Put values with spaces or `#` in single quotes |
| `APP_PASSWORD` | Optional (recommended) password Safari asks for. Any username works. Without it, anyone on your Wi-Fi could delete photos |
| `DELETE_MODE` | `delete` (default) = permanent delete; `trash` = move to `_photo_swipe_trash` at the share root |
| `LOCAL_ROOT` | Use a local folder (e.g. phone storage) instead of SMB; comment out `SMB_SERVER` |
| `SMB_PORT` | SMB port if not 445 |
| `SMB_AUTH` | Set to `ntlm` to force NTLM login (some servers need it) |
| `SMB_DEBUG` | `1` logs each SMB step, for troubleshooting connections |
| `STATE_FILE` | Where the "already kept" list is stored (default `kept.json`) |
| `PORT` | Default `8000` |

## Notes

- Kept photos are remembered in `kept.json`, so they're skipped next time (untick "Hide photos I already kept" to see them again).
- The ↶ button undoes a *keep* (or a group where nothing was deleted). Deletes can't be undone in `delete` mode.
- **Skip** (on any photo or group, or the ↓ key) moves on without recording anything; skipped photos come back on the next scan. Skips can be undone with ↶.
- With Pillow installed, photos are downscaled and auto-rotated before sending. Without it, they're sent full-size, which is slower and may show some sideways.
- HEIC needs `pillow-heif`, which may not install on Android.
- Only image files are ever deleted (jpg, jpeg, png, gif, webp, heic, heif, bmp, tif, tiff); videos and other files are ignored.
- Errors are printed in the terminal where `python app.py` runs.

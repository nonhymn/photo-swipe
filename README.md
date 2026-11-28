# Photo Swipe

Tinder-style photo culling for an SMB share, used from Safari on an iPad.
Swipe right (or ♥ / → key) to **keep**, swipe left (or ✕ / ← key) to **delete**.

Safari can't connect to SMB itself, so this small server runs on another device on
your network: an Android phone (Termux), a Mac/PC/Raspberry Pi, or a NAS via Docker.
The server reads the share, and the iPad opens the page it serves.

It uses only Python's built-in web server. The only required package is `smbprotocol`.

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
| `LOCAL_ROOT` | Use a local or already-mounted folder instead of SMB |
| `STATE_FILE` | Where the "already kept" list is stored (default `kept.json`) |
| `PORT` | Default `8000` |

## Notes

- Kept photos are remembered in `kept.json`, so they're skipped next time (untick "Hide photos I already kept" to see them again).
- The ↶ button undoes a *keep*. Deletes can't be undone in `delete` mode.
- With Pillow installed, photos are downscaled and auto-rotated before sending. Without it, they're sent full-size, which is slower and may show some sideways.
- HEIC needs `pillow-heif`, which may not install on Android.
- Only image files are ever deleted (jpg, jpeg, png, gif, webp, heic, heif, bmp, tif, tiff); videos and other files are ignored.
- Errors are printed in the terminal where `python app.py` runs.

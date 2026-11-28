# Photo Swipe

Tinder-style photo culling for an SMB share, used from Safari on an iPad.
Swipe right (or ♥ / → key) to **keep**, swipe left (or ✕ / ← key) to **delete**.

Safari can't connect to SMB itself, so this small server runs on a computer on
your network (Mac, Windows PC, Raspberry Pi, or the NAS via Docker). The server
reads the share, and the iPad opens the page it serves.

## Run it (Mac / Linux / Windows)

```bash
cd photo-swipe
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # then edit .env with your server/share/user/password
python app.py
```

Find that computer's local IP (Mac: System Settings → Wi-Fi → Details; Windows: `ipconfig`),
then open **http://<that-ip>:8000** in Safari on the iPad.
Tip: Share → "Add to Home Screen" makes it open full-screen like an app.

## Run it on a NAS with Docker

```bash
docker build -t photo-swipe .
docker run -d --name photo-swipe -p 8000:8000 --env-file .env -v photo-swipe-data:/data photo-swipe
```

## Settings (.env)

| Variable | Meaning |
|---|---|
| `SMB_SERVER`, `SMB_SHARE`, `SMB_USER`, `SMB_PASSWORD` | Connects to `\\SMB_SERVER\SMB_SHARE` |
| `LOCAL_ROOT` | Use a local or already-mounted folder instead of SMB |
| `DELETE_MODE` | `delete` (default) = permanent delete; `trash` = move to `_photo_swipe_trash` at the share root |
| `APP_PASSWORD` | Optional browser password (recommended: anyone on your Wi-Fi could otherwise delete photos) |
| `STATE_FILE` | Where the "already kept" list is stored (default `kept.json`) |

## Notes

- Kept photos are remembered in `kept.json`, so they're skipped next time (untick "Hide photos I already kept" to see them again).
- The ↶ button undoes a *keep*. Deletes can't be undone in `delete` mode.
- Photos are downscaled and auto-rotated on the server before sending, so swiping stays fast. HEIC is supported through `pillow-heif`.
- Only image files are ever deleted (jpg, jpeg, png, gif, webp, heic, heif, bmp, tif, tiff); videos and other files are ignored.

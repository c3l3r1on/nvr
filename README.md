# nvr
Interactive Linux toolkit for OEM NVRs that expose `/api/*` + websocket `/playback` download.

## What it does
- Login with challenge/sha256 flow.
- Browse channels/days/records in TUI (`htop/mc` style).
- Download recordings without Windows plugin:
  1. direct HTTP file paths,
  2. websocket `/playback` RAW stream (fast path with speed tuning),
  3. RTSP fallback via ffmpeg.
- First-run compatibility probe: auto-detects best websocket `speed` values and saves profile.
- Settings window in TUI (`p`): host/user/pass/ws speeds + optional download test.

## Install
```bash
python3 -m venv .venv
. .venv/bin/activate
pip install requests websockets
```

Optional (RTSP fallback):
```bash
sudo apt install ffmpeg
```

## Run
```bash
python3 nvr_tui.py --host 192.168.9.31
```

### Keys
- `r` refresh days
- `t` cycle file type
- `tab` focus columns
- `enter` load records
- `d` download selected record
- `p` settings window (save + test)
- `?` help
- `q` quit

## Notes
- RAW playback stream may need post-processing depending on codec/firmware.
- Profiles/secrets are stored in `~/.config/nvr-linux-toolkit/`.

## How it was discovered
Short version: capture traffic from Windows web UI/plugin session, find websocket handshake to `/playback`, decode masked client frame, replicate JSON command and session cookie in Python.

Details: `docs/DETAILS.md`.

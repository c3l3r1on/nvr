# Details: reverse path from Windows plugin to Linux downloader

## 1) Starting point
The stock NVR web UI on Linux doesn't provide reliable file download; Windows plugin path worked.
We captured traffic on Windows during a successful download and analyzed packets.

## 2) Capture findings
A successful "download" was not a plain `GET /file` transfer.
Sequence observed:
1. `GET /playback HTTP/1.1`
2. `Upgrade: websocket`
3. server `101 Switching Protocols`
4. client sends masked websocket JSON command
5. server streams binary payload (`RAW`) over websocket.

Decoded client command (from capture):
```json
{"action":"download","data":{"fileType":2,"startTime":"...","endTime":"...","sessionID":"...","channel":0,"streamNo":0,"speed":0,"format":"RAW"}}
```

## 3) Practical breakthrough
The `speed` field materially changes transfer behavior.
Measured on target device:
- `speed=0` near real-time (~44s)
- `speed=1/2/4/...` fast transfer (~3.5s)

So Linux downloader now probes and prioritizes best speeds automatically.

## 4) Implemented logic
In `nvr_tui.py`:
- HTTP direct download attempts (`/record/*`, `/download/*`, ...)
- websocket `/playback` fallback with cookie-auth + speed candidates
- RTSP fallback (`ffmpeg`) if websocket fails
- first-run compatibility probe stores best `ws_speeds`
- TUI settings (`p`) can re-test and save host/user/pass/ws profile.

## 5) Expected compatibility
High probability for NVR web stacks exposing these traits:
- `/api/session/login-capabilities`
- `/api/session/login`
- `/api/record/query-days`
- `/api/record/record-list`
- websocket `/playback` command with `action=download`

## 6) Firmware/OEM family notes
This project is aimed at OEM firmware families with similar web bundle/API patterns often seen across rebranded devices.
In captured UI assets we observed files such as `longseSha256.js`, `hsdk-player.js`, `pluginCallback.js`, and `localPlugin.js`, which indicate an OEM platform with shared codebase and vendor-specific rebrands.

Because OEM brands frequently white-label identical firmware, compatibility is determined by endpoints/behavior, not retail logo.
Use the quick check:
- login capabilities endpoint exists,
- record list endpoints respond,
- `/playback` websocket upgrades and accepts `download` JSON.

## 7) Security notes
- Do not publish captures with live credentials/session tokens.
- Rotate credentials after reverse tests on untrusted hosts.
- Keep secrets out of git.

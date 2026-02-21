#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import base64
import curses
import datetime as dt
import getpass
import hashlib
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
import websockets

TYPE_PRESETS = [
    ("all", 19),
    ("motion", 2),
    ("smart", 45),
    ("timing", 5),
    ("alarm", 46),
]

APP_NAME = "nvr-linux-toolkit"
CONF_DIR = Path.home() / ".config" / APP_NAME
CONF_FILE = CONF_DIR / "config.json"
SECRETS_FILE = CONF_DIR / "secrets.json"
DEFAULT_WS_SPEEDS = [4, 2, 1, 0]


def sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("latin1")).hexdigest()


def hex_to_str(hex_text: str) -> str:
    hex_text = hex_text.strip().lower()
    if hex_text.startswith("0x"):
        hex_text = hex_text[2:]
    return bytes.fromhex(hex_text).decode("latin1")


def now_ts_pair() -> tuple[str, str]:
    now = dt.datetime.now()
    raw = now.strftime("%Y-%m-%dT%H:%M:%S")
    b64 = base64.b64encode(raw.encode("ascii")).decode("ascii")
    return b64, raw


def month_bounds_utc(year: int, month: int) -> tuple[int, int]:
    start = dt.datetime(year, month, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    if month == 12:
        n_year, n_month = year + 1, 1
    else:
        n_year, n_month = year, month + 1
    end = dt.datetime(n_year, n_month, 1, 0, 0, 0, tzinfo=dt.timezone.utc) - dt.timedelta(
        seconds=1
    )
    return int(start.timestamp()), int(end.timestamp())


def sub_months(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = (year * 12 + (month - 1)) - delta
    y = idx // 12
    m = (idx % 12) + 1
    return y, m


def default_download_dir() -> str:
    for name in ("Pobrane", "Downloads"):
        p = Path.home() / name
        if p.exists():
            return str(p)
    return str(Path.home())


def ensure_conf_dir() -> None:
    CONF_DIR.mkdir(parents=True, exist_ok=True)


def ask_yes_no(prompt: str, default_yes: bool = True) -> bool:
    suffix = "[Y/n]" if default_yes else "[y/N]"
    val = input(f"{prompt} {suffix}: ").strip().lower()
    if not val:
        return default_yes
    return val in ("y", "yes", "t", "tak")


def parse_speed_list(raw: str | None) -> list[int]:
    if raw is None:
        return list(DEFAULT_WS_SPEEDS)
    if isinstance(raw, (list, tuple)):
        out_list: list[int] = []
        for item in raw:
            try:
                out_list.append(max(0, int(item)))
            except Exception:
                continue
        if out_list:
            raw = ",".join(str(x) for x in out_list)
        else:
            return list(DEFAULT_WS_SPEEDS)
    out: list[int] = []
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(max(0, int(part)))
        except Exception:
            continue
    if not out:
        return list(DEFAULT_WS_SPEEDS)
    uniq: list[int] = []
    seen = set()
    for x in out:
        if x in seen:
            continue
        seen.add(x)
        uniq.append(x)
    return uniq


class ConfigStore:
    def __init__(self) -> None:
        ensure_conf_dir()
        self.data: dict[str, Any] = {"profiles": {}}
        if CONF_FILE.exists():
            try:
                self.data = json.loads(CONF_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.data = {"profiles": {}}
        self.data.setdefault("profiles", {})

    def get_profile(self, host: str) -> dict[str, Any]:
        return dict(self.data["profiles"].get(host, {}))

    def set_profile(self, host: str, profile: dict[str, Any]) -> None:
        self.data["profiles"][host] = profile
        CONF_FILE.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")


class SecretStore:
    def __init__(self) -> None:
        self.backend = "file"
        self.kr = None
        try:
            import keyring  # type: ignore

            self.kr = keyring
            self.backend = "keyring"
        except Exception:
            self.kr = None
        ensure_conf_dir()
        if not SECRETS_FILE.exists():
            SECRETS_FILE.write_text("{}", encoding="utf-8")
            os.chmod(SECRETS_FILE, 0o600)

    def _file_get(self, key: str) -> str | None:
        try:
            d = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
            return d.get(key)
        except Exception:
            return None

    def _file_set(self, key: str, value: str) -> None:
        try:
            d = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        d[key] = value
        SECRETS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(SECRETS_FILE, 0o600)

    def get(self, host: str, user: str) -> str | None:
        key = f"{host}:{user}"
        if self.kr is not None:
            try:
                v = self.kr.get_password(APP_NAME, key)
                if v:
                    return v
            except Exception:
                pass
        return self._file_get(key)

    def set(self, host: str, user: str, password: str) -> None:
        key = f"{host}:{user}"
        if self.kr is not None:
            try:
                self.kr.set_password(APP_NAME, key, password)
                return
            except Exception:
                pass
        self._file_set(key, password)


@dataclass
class NvrClient:
    host: str
    user: str
    password: str
    timeout: int = 8

    def __post_init__(self) -> None:
        self.base = f"http://{self.host}"
        self.s = requests.Session()
        self.s.headers.update({"Api-Version": "v4.0.0", "Content-Type": "application/json"})
        self.rtsp_port = 554
        self.tcp_port = 34567
        self.ws_speeds = list(DEFAULT_WS_SPEEDS)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        last_err: Exception | None = None
        for attempt in range(3):
            h = {"Timestamp": dt.datetime.now().isoformat(timespec="seconds")}
            try:
                r = self.s.post(self.base + path, data=json.dumps(payload), headers=h, timeout=self.timeout)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                last_err = e
                # Rebuild session/socket pool and retry quickly.
                self._reset_http_session()
                if attempt < 2:
                    time.sleep(0.25)
        assert last_err is not None
        raise last_err

    def _reset_http_session(self) -> None:
        # Some firmware behaves badly after WS playback and may poison keep-alive sockets.
        # Rebuilding requests session avoids BadStatusLine on subsequent API calls.
        old = self.s
        cookies = requests.cookies.RequestsCookieJar()
        for c in old.cookies:
            cookies.set(c.name, c.value, path=c.path or "/", domain=c.domain)
        try:
            old.close()
        except Exception:
            pass
        self.s = requests.Session()
        self.s.headers.update({"Api-Version": "v4.0.0", "Content-Type": "application/json"})
        self.s.cookies.update(cookies)

    def login(self) -> None:
        cap = self._post(
            "/api/session/login-capabilities",
            {"action": "get", "data": {"username": self.user}},
        )
        if int(cap.get("code", -1)) != 0:
            raise RuntimeError(f"login-capabilities code={cap.get('code')}")
        data = cap.get("data") or {}
        param = data.get("param") or {}
        enc = (data.get("encryptionType") or ["sha256-1"])[0]
        sid = data.get("sessionID")
        if not sid:
            raise RuntimeError("Brak sessionID")
        b64_dt, raw_dt = now_ts_pair()
        step1 = sha256_hex(self.user + str(param.get("salt", "")) + b64_dt + self.password)
        step2 = sha256_hex(hex_to_str(step1) + str(param.get("challenge", "")))
        out = step2
        for _ in range(int(param.get("iterations", 0))):
            out = sha256_hex(hex_to_str(out))
        lg = self._post(
            "/api/session/login",
            {
                "action": "set",
                "data": {
                    "username": self.user,
                    "loginEncryptionType": enc,
                    "password": out,
                    "sessionID": sid,
                    "datetime": raw_dt,
                },
            },
        )
        if int(lg.get("code", -1)) != 0:
            raise RuntimeError(f"login code={lg.get('code')}")
        cp = (lg.get("data") or {}).get("cookie")
        if isinstance(cp, str) and "=" in cp:
            k, v = cp.split("=", 1)
            self.s.cookies.set(k.strip(), v.strip(), path="/")
        self.refresh_network_ports()

    def action(self, path: str, data: Any | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": "get"}
        if data is not None:
            payload["data"] = data
        return self._post(path, payload)

    def query_days(self, channel: int, stream: int, file_type: int, start: int, end: int) -> list[int]:
        out = self.action(
            "/api/record/query-days",
            {
                "channel": channel,
                "streamNo": stream,
                "fileType": file_type,
                "startTime": str(start),
                "endTime": str(end),
            },
        )
        if int(out.get("code", -1)) != 0:
            return []
        return list((out.get("data") or {}).get("days") or [])

    def list_records(
        self, channel: int, stream: int, file_type: int, day: dt.date, page_items: int = 4000
    ) -> list[dict[str, Any]]:
        start = int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())
        end = start + 86399
        out = self.action(
            "/api/record/record-list",
            {
                "channel": channel,
                "streamNo": stream,
                "fileType": file_type,
                "pageIndex": 0,
                "pageItems": page_items,
                "startTime": str(start),
                "endTime": str(end),
            },
        )
        if int(out.get("code", -1)) != 0:
            return []
        return list((out.get("data") or {}).get("itemList") or [])

    def refresh_network_ports(self) -> None:
        try:
            out = self.action("/api/network/interfaces")
        except Exception:
            return
        if int(out.get("code", -1)) != 0:
            return
        data = out.get("data") or {}
        try:
            self.rtsp_port = int(data.get("rtspPort") or self.rtsp_port)
        except Exception:
            pass
        try:
            self.tcp_port = int(data.get("tcpPort") or self.tcp_port)
        except Exception:
            pass

    @staticmethod
    def _utc_compact(ts: int) -> str:
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y%m%d%H%M%S")

    def _rtsp_candidates(self, record: dict[str, Any]) -> list[str]:
        st = record.get("startTime")
        en = record.get("endTime")
        ch = int(record.get("channel", 0)) + 1
        stream = int(record.get("streamNo", 0))
        if not (str(st).isdigit() and str(en).isdigit()):
            return []
        b = self._utc_compact(int(st))
        e = self._utc_compact(int(en))
        u = quote(self.user, safe="")
        p = quote(self.password, safe="")
        base = f"rtsp://{u}:{p}@{self.host}:{self.rtsp_port}"
        return [
            f"{base}/playback?channel={ch}&stream={stream}&starttime={b}&endtime={e}",
            f"{base}/cam/playback?channel={ch}&subtype={stream}&starttime={b}&endtime={e}",
            f"{base}/Playback?channel={ch}&subtype={stream}&starttime={b}&endtime={e}",
            f"{base}/playback?channel={ch}&subtype={stream}&start={b}&end={e}",
            f"{base}/Streaming/tracks/{ch}01?starttime={b}&endtime={e}",
        ]

    def _try_download_record_rtsp(self, record: dict[str, Any], out_file: Path) -> tuple[bool, str]:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            return False, "ffmpeg not found"
        st = record.get("startTime")
        en = record.get("endTime")
        if not (str(st).isdigit() and str(en).isdigit()):
            return False, "record does not have numeric start/end time"
        dur = max(1, int(en) - int(st))
        for url in self._rtsp_candidates(record):
            tmp = out_file.with_suffix(out_file.suffix + ".part")
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-rtsp_transport",
                "tcp",
                "-rw_timeout",
                "8000000",
                "-i",
                url,
                "-t",
                str(min(dur, 4 * 3600)),
                "-c",
                "copy",
                str(tmp),
            ]
            try:
                run = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired:
                tmp.unlink(missing_ok=True)
                continue
            if run.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1024:
                tmp.replace(out_file)
                return True, f"rtsp ffmpeg success ({url})"
            tmp.unlink(missing_ok=True)
        return False, "rtsp playback URLs failed"

    def _session_cookie_value(self) -> str | None:
        for c in self.s.cookies:
            name = (c.name or "").lower()
            if name.startswith("sessionid"):
                return c.value
        return None

    def _cookie_header(self) -> str:
        return "; ".join([f"{c.name}={c.value}" for c in self.s.cookies])

    def _ws_speed_candidates(self) -> list[int]:
        env = os.environ.get("NVR_WS_SPEEDS")
        if env:
            return parse_speed_list(env)
        return list(self.ws_speeds or DEFAULT_WS_SPEEDS)

    async def _ws_download_async(self, record: dict[str, Any], out_file: Path) -> tuple[bool, str]:
        st = record.get("startTime")
        en = record.get("endTime")
        if not (str(st).isdigit() and str(en).isdigit()):
            return False, "ws download: missing numeric start/end"

        session_id = self._session_cookie_value()
        if not session_id:
            return False, "ws download: missing session cookie"

        channel = int(record.get("channel", 0))
        stream_no = int(record.get("streamNo", 0))
        file_type = int(record.get("fileType", 2))
        ws_url = f"ws://{self.host}/playback"
        headers = []
        cookies = self._cookie_header()
        if cookies:
            headers.append(("Cookie", cookies))
        last_err = "ws download failed"
        for ws_speed in self._ws_speed_candidates():
            payload = {
                "action": "download",
                "data": {
                    "fileType": file_type,
                    "startTime": str(st),
                    "endTime": str(en),
                    "sessionID": session_id,
                    "channel": channel,
                    "streamNo": stream_no,
                    "speed": ws_speed,
                    "format": "RAW",
                },
            }
            tmp = out_file.with_suffix(out_file.suffix + ".part")
            got_bytes = 0
            idle_after_data_sec = 2.5
            dur = max(1, int(en) - int(st))
            hard_timeout = min(max(20, dur + 20), 3600)
            started = dt.datetime.now().timestamp()

            try:
                async with websockets.connect(
                    ws_url,
                    extra_headers=headers,
                    open_timeout=8,
                    close_timeout=2,
                    max_size=None,
                ) as ws:
                    await ws.send(json.dumps(payload))
                    with tmp.open("wb") as f:
                        while True:
                            now = dt.datetime.now().timestamp()
                            if now - started > hard_timeout:
                                break
                            timeout = idle_after_data_sec if got_bytes > 0 else 8.0
                            try:
                                msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
                            except asyncio.TimeoutError:
                                if got_bytes > 0:
                                    break
                                last_err = "ws download: timeout waiting for stream"
                                break

                            if isinstance(msg, bytes):
                                if msg:
                                    f.write(msg)
                                    got_bytes += len(msg)
                                continue

                            if isinstance(msg, str):
                                try:
                                    obj = json.loads(msg)
                                    code = int(obj.get("code", 0))
                                    if code != 0 and got_bytes == 0:
                                        last_err = f"ws download: code={code} msg={obj.get('msg')}"
                                        break
                                except Exception:
                                    # Some firmware sends plain text status lines; ignore.
                                    pass
                                continue
            except Exception as e:
                last_err = f"ws download failed: {type(e).__name__}"

            if got_bytes >= 1024:
                tmp.replace(out_file)
                self._reset_http_session()
                return True, f"ws /playback RAW stream ({got_bytes} B, speed={ws_speed})"
            tmp.unlink(missing_ok=True)

        self._reset_http_session()
        return False, last_err

    async def _ws_probe_once(
        self,
        record: dict[str, Any],
        ws_speed: int,
        probe_timeout: float = 6.0,
    ) -> tuple[bool, float, int, str]:
        st = record.get("startTime")
        en = record.get("endTime")
        if not (str(st).isdigit() and str(en).isdigit()):
            return False, 0.0, 0, "missing start/end"
        session_id = self._session_cookie_value()
        if not session_id:
            return False, 0.0, 0, "missing session cookie"

        payload = {
            "action": "download",
            "data": {
                "fileType": int(record.get("fileType", 2)),
                "startTime": str(st),
                "endTime": str(en),
                "sessionID": session_id,
                "channel": int(record.get("channel", 0)),
                "streamNo": int(record.get("streamNo", 0)),
                "speed": int(ws_speed),
                "format": "RAW",
            },
        }
        headers = []
        cookies = self._cookie_header()
        if cookies:
            headers.append(("Cookie", cookies))

        ws_url = f"ws://{self.host}/playback"
        started = dt.datetime.now().timestamp()
        got = 0
        try:
            async with websockets.connect(
                ws_url,
                extra_headers=headers,
                open_timeout=8,
                close_timeout=2,
                max_size=None,
            ) as ws:
                await ws.send(json.dumps(payload))
                while True:
                    now = dt.datetime.now().timestamp()
                    if now - started > probe_timeout:
                        break
                    timeout = 2.5 if got > 0 else 4.0
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
                    except asyncio.TimeoutError:
                        break
                    if isinstance(msg, bytes):
                        got += len(msg)
                        continue
                    if isinstance(msg, str):
                        try:
                            obj = json.loads(msg)
                            code = int(obj.get("code", 0))
                            if code != 0 and got == 0:
                                return False, now - started, got, f"code={code}"
                        except Exception:
                            pass
        except Exception as e:
            return False, 0.0, 0, type(e).__name__
        elapsed = max(0.001, dt.datetime.now().timestamp() - started)
        return got >= 1024, elapsed, got, "ok" if got >= 1024 else "too-small"

    def detect_best_ws_speeds(
        self,
        channels_max: int = 4,
        stream_no: int = 0,
        file_type: int = 19,
        probe_timeout: float = 6.0,
    ) -> tuple[list[int], str]:
        now = dt.datetime.now(dt.timezone.utc)
        months = [(now.year, now.month)]
        if now.month == 1:
            months.append((now.year - 1, 12))
        else:
            months.append((now.year, now.month - 1))

        rec = None
        for y, m in months:
            start, end = month_bounds_utc(y, m)
            for ch in range(channels_max):
                days = self.query_days(ch, stream_no, file_type, start, end)
                if not days:
                    continue
                day = dt.date(y, m, int(days[-1]))
                recs = self.list_records(ch, stream_no, file_type, day)
                if recs:
                    rec = recs[0]
                    break
            if rec:
                break
        if not rec:
            self._reset_http_session()
            return list(self.ws_speeds), "compat: brak rekordów do testu"

        tried = self._ws_speed_candidates()
        ok_rows: list[tuple[int, float, int]] = []
        notes: list[str] = []
        for sp in tried:
            ok, elapsed, got, reason = asyncio.run(self._ws_probe_once(rec, sp, probe_timeout))
            notes.append(f"s{sp} {'ok' if ok else 'fail'} {got}B {elapsed:.2f}s {reason}")
            if ok:
                ok_rows.append((sp, elapsed, got))

        if not ok_rows:
            self.ws_speeds = list(DEFAULT_WS_SPEEDS)
            self._reset_http_session()
            return list(self.ws_speeds), "compat: brak działających speed; fallback default | " + " ; ".join(notes)

        ok_rows.sort(key=lambda x: ((x[2] / x[1]) if x[1] > 0 else 0.0, x[0]), reverse=True)
        ordered = [x[0] for x in ok_rows]
        if 0 not in ordered:
            ordered.append(0)
        self.ws_speeds = ordered
        self._reset_http_session()
        return ordered, "compat: " + " ; ".join(notes)

    def try_download_record_binary(self, record: dict[str, Any], out_file: Path) -> tuple[bool, str]:
        # Best-effort only: many firmware builds do not expose direct binary download.
        name = str(record.get("fileName") or "").strip()
        if not name:
            return False, "record has no fileName"
        candidates = [
            f"/record/{name}",
            f"/record/{name}.264",
            f"/record/{name}.avi",
            f"/record/{name}.mp4",
            f"/download/{name}",
            f"/records/{name}",
        ]
        for path in candidates:
            try:
                r = self.s.get(self.base + path, timeout=self.timeout, stream=True)
            except Exception:
                continue
            if r.status_code != 200:
                continue
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                continue
            tmp = out_file.with_suffix(out_file.suffix + ".part")
            try:
                with tmp.open("wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 128):
                        if chunk:
                            f.write(chunk)
                if tmp.stat().st_size < 1024:
                    tmp.unlink(missing_ok=True)
                    continue
                tmp.replace(out_file)
                return True, f"http direct download ({path})"
            except Exception:
                tmp.unlink(missing_ok=True)
                continue
        ok_ws, ws_detail = asyncio.run(self._ws_download_async(record, out_file))
        if ok_ws:
            return ok_ws, ws_detail
        ok_rtsp, rtsp_detail = self._try_download_record_rtsp(record, out_file)
        if ok_rtsp:
            return ok_rtsp, rtsp_detail
        return False, f"{ws_detail}; {rtsp_detail}"


class App:
    def __init__(
        self,
        client: NvrClient,
        host: str,
        user: str,
        download_dir: str,
        cfg: ConfigStore,
        sec: SecretStore,
        channels_max: int = 8,
        stream: int = 0,
    ):
        self.client = client
        self.host = host
        self.user = user
        self.cfg = cfg
        self.sec = sec
        self.channels = list(range(channels_max))
        self.channels_max = channels_max
        self.stream = stream
        self.download_dir = download_dir

        self.type_idx = 0
        self.month_offset = 0
        self.sel_ch = 0
        self.sel_day_idx = 0
        self.sel_rec_idx = 0
        self.focus = "channels"  # channels|days|records
        self.help_on = False
        self.ch_offset = 0
        self.day_offset = 0
        self.rec_offset = 0

        self.days_map: dict[int, list[int]] = {c: [] for c in self.channels}
        self.records: list[dict[str, Any]] = []
        self.status = "r=refresh tab=focus t=type <-/-> month enter=load d=download p=settings ?=help q=quit"

    def current_month(self) -> tuple[int, int]:
        now = dt.datetime.now(dt.timezone.utc)
        return sub_months(now.year, now.month, self.month_offset)

    def refresh_days(self) -> None:
        y, m = self.current_month()
        start, end = month_bounds_utc(y, m)
        ftype = TYPE_PRESETS[self.type_idx][1]
        for ch in self.channels:
            try:
                self.days_map[ch] = self.client.query_days(ch, self.stream, ftype, start, end)
            except Exception as e:
                self.days_map[ch] = []
                self.status = f"ERR query_days ch{ch}: {e}"
        self.sel_day_idx = 0
        self.records = []
        self.sel_rec_idx = 0
        self.day_offset = 0
        self.rec_offset = 0

    def load_records(self) -> None:
        y, m = self.current_month()
        ch = self.channels[self.sel_ch]
        days = self.days_map.get(ch, [])
        if not days:
            self.records = []
            self.status = f"Brak dni dla ch{ch}"
            return
        d = days[min(self.sel_day_idx, len(days) - 1)]
        day = dt.date(y, m, int(d))
        ftype = TYPE_PRESETS[self.type_idx][1]
        try:
            self.records = self.client.list_records(ch, self.stream, ftype, day)
            self.sel_rec_idx = 0
            self.rec_offset = 0
            self.status = f"Załadowano {len(self.records)} rekordów: ch{ch} {day.isoformat()} type={ftype}"
        except Exception as e:
            self.records = []
            self.status = f"ERR list_records: {e}"

    @staticmethod
    def _fit_offset(selected: int, offset: int, visible: int, total: int) -> int:
        if visible <= 0:
            return 0
        max_off = max(0, total - visible)
        offset = max(0, min(offset, max_off))
        if selected < offset:
            offset = selected
        elif selected >= offset + visible:
            offset = selected - visible + 1
        return max(0, min(offset, max_off))

    def prompt_line(self, stdscr: Any, prompt: str, default: str = "", secret: bool = False) -> str:
        h, w = stdscr.getmaxyx()
        stdscr.move(h - 1, 0)
        stdscr.clrtoeol()
        text = f"{prompt} [{default}]: " if default else f"{prompt}: "
        stdscr.addnstr(h - 1, 0, text, w - 1, curses.A_BOLD)
        stdscr.refresh()
        if secret:
            curses.noecho()
        else:
            curses.echo()
        curses.curs_set(1)
        try:
            raw = stdscr.getstr(h - 1, min(len(text), w - 1), max(1, w - len(text) - 1))
            val = raw.decode("utf-8", "ignore").strip()
        finally:
            curses.noecho()
            curses.curs_set(0)
        if not val:
            return default
        return val

    def draw_help(self, stdscr: Any) -> None:
        lines = [
            "NVR TUI - Help",
            "",
            "q/ESC   quit",
            "r       refresh days",
            "t       next file type (all/motion/smart/timing/alarm)",
            "TAB     switch focus (channels/days/records)",
            "ENTER   load records for selected day/channel",
            "d       download selected record to disk",
            "p       settings: host/user/pass/ws speed + test",
            "?       toggle this help",
            "LEFT    older month",
            "RIGHT   newer month",
            "",
            "Download note:",
            "Try order: HTTP direct -> WS /playback -> RTSP ffmpeg -> metadata JSON.",
            "If both fail, only metadata JSON is saved.",
        ]
        h, w = stdscr.getmaxyx()
        box_w = min(86, w - 4)
        box_h = min(len(lines) + 2, h - 4)
        y0 = (h - box_h) // 2
        x0 = (w - box_w) // 2
        win = stdscr.derwin(box_h, box_w, y0, x0)
        win.bkgd(" ", curses.A_REVERSE)
        for yy in range(box_h):
            win.addnstr(yy, 0, " " * max(1, box_w - 1), box_w - 1, curses.A_REVERSE)
        win.box()
        for i, line in enumerate(lines[: box_h - 2]):
            win.addnstr(1 + i, 2, line, box_w - 4)
        win.refresh()

    def draw(self, stdscr: Any) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        y, m = self.current_month()
        tname, tval = TYPE_PRESETS[self.type_idx]
        hdr = (
            f"NVR TUI host={self.host} user={self.user} month={y:04d}-{m:02d} "
            f"type={tname}:{tval} stream={self.stream} ws={','.join(map(str, self.client.ws_speeds))} save={self.download_dir}"
        )
        stdscr.addnstr(0, 0, hdr, w - 1, curses.A_BOLD)
        stdscr.hline(1, 0, "-", max(1, w - 1))

        col1 = 18
        col2 = 16
        col3 = max(20, w - col1 - col2 - 2)
        rows = max(1, h - 5)
        self.ch_offset = self._fit_offset(self.sel_ch, self.ch_offset, rows, len(self.channels))

        stdscr.addnstr(2, 0, "Channels", col1 - 1, curses.A_UNDERLINE)
        stdscr.addnstr(2, col1, "Days", col2 - 1, curses.A_UNDERLINE)
        stdscr.addnstr(2, col1 + col2, "Records", col3 - 1, curses.A_UNDERLINE)

        for i in range(self.ch_offset, min(len(self.channels), self.ch_offset + rows)):
            ch = self.channels[i]
            yrow = 3 + (i - self.ch_offset)
            if yrow >= h - 2:
                break
            days = self.days_map.get(ch, [])
            mark = "*" if days else " "
            line = f"[{mark}] ch{ch:02d}  days={len(days):2d}"
            attr = curses.A_REVERSE if self.focus == "channels" and i == self.sel_ch else curses.A_NORMAL
            stdscr.addnstr(yrow, 0, line, col1 - 1, attr)

        ch = self.channels[self.sel_ch]
        days = self.days_map.get(ch, [])
        self.day_offset = self._fit_offset(self.sel_day_idx, self.day_offset, rows, len(days))
        for i in range(self.day_offset, min(len(days), self.day_offset + rows)):
            d = days[i]
            yrow = 3 + (i - self.day_offset)
            if yrow >= h - 2:
                break
            line = f"{y:04d}-{m:02d}-{int(d):02d}"
            attr = curses.A_REVERSE if self.focus == "days" and i == self.sel_day_idx else curses.A_NORMAL
            stdscr.addnstr(yrow, col1, line, col2 - 1, attr)

        self.rec_offset = self._fit_offset(self.sel_rec_idx, self.rec_offset, rows, len(self.records))
        for i in range(self.rec_offset, min(len(self.records), self.rec_offset + rows)):
            r = self.records[i]
            yrow = 3 + (i - self.rec_offset)
            if yrow >= h - 2:
                break
            st = r.get("startTime")
            en = r.get("endTime")
            ft = r.get("fileType")
            fn = str(r.get("fileName") or "")[:28]
            s = dt.datetime.fromtimestamp(int(st), tz=dt.timezone.utc).strftime("%H:%M:%S") if str(st).isdigit() else str(st)
            e = dt.datetime.fromtimestamp(int(en), tz=dt.timezone.utc).strftime("%H:%M:%S") if str(en).isdigit() else str(en)
            dur = 0
            if str(st).isdigit() and str(en).isdigit():
                dur = max(0, int(en) - int(st))
            line = f"t={dur:4d}s #{i+1:03d} {s}->{e} f={ft} {fn}"
            attr = curses.A_REVERSE if self.focus == "records" and i == self.sel_rec_idx else curses.A_NORMAL
            stdscr.addnstr(yrow, col1 + col2, line, col3 - 1, attr)

        stdscr.hline(h - 2, 0, "-", max(1, w - 1))
        stdscr.addnstr(h - 1, 0, self.status, w - 1)
        if self.help_on:
            self.draw_help(stdscr)
        stdscr.refresh()

    def download_selected(self, stdscr: Any) -> None:
        if not self.records:
            self.status = "Brak rekordów do pobrania"
            return
        if self.focus != "records":
            self.focus = "records"
            self.status = "Przełączono fokus na records. Wciśnij d ponownie."
            return
        rec = self.records[min(self.sel_rec_idx, len(self.records) - 1)]
        base_name = str(rec.get("fileName") or f"record_{self.sel_rec_idx}")
        default_target = str(Path(self.download_dir) / f"{base_name}.bin")
        self.status = "Download: wpisz ścieżkę i Enter (puste = domyślna)"
        self.draw(stdscr)
        target = self.prompt_line(stdscr, "Save file path", default_target)
        if not target:
            self.status = "Anulowano pobieranie"
            return
        target_path = Path(target).expanduser()
        if target_path.exists() and target_path.is_dir():
            target_path = target_path / f"{base_name}.bin"
        target_path.parent.mkdir(parents=True, exist_ok=True)
        self.download_dir = str(target_path.parent)

        ok_bin, detail = self.client.try_download_record_binary(rec, target_path)
        meta_path = target_path.with_suffix(target_path.suffix + ".json")
        meta_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        if ok_bin:
            self.status = f"Pobrano: {target_path} ({detail})"
        else:
            self.status = f"Brak binarki ({detail}). Zapisano metadata: {meta_path}"

    def persist_profile(self) -> None:
        self.cfg.set_profile(
            self.host,
            {
                "user": self.user,
                "download_dir": self.download_dir,
                "ws_speeds": list(self.client.ws_speeds),
                "compat_checked": True,
            },
        )

    def open_settings(self, stdscr: Any) -> None:
        self.status = "Settings: edycja i test..."
        self.draw(stdscr)
        new_host = self.prompt_line(stdscr, "Host", self.host)
        new_user = self.prompt_line(stdscr, "User", self.user)
        pass_in = self.prompt_line(stdscr, "Password (puste=bez zmian)", "", secret=True)
        current_ws = ",".join(str(x) for x in self.client.ws_speeds)
        ws_raw = self.prompt_line(stdscr, "WS speeds (csv)", current_ws)
        new_ws = parse_speed_list(ws_raw)
        test_now = self.prompt_line(stdscr, "Test download now? (y/n)", "y").strip().lower() in ("y", "yes", "t", "tak")

        password = pass_in
        if not password:
            password = self.sec.get(new_host, new_user) or self.client.password

        test_client = NvrClient(host=new_host, user=new_user, password=password, timeout=self.client.timeout)
        test_client.ws_speeds = list(new_ws)
        try:
            test_client.login()
            if test_now:
                best, note = test_client.detect_best_ws_speeds(
                    channels_max=max(2, min(8, self.channels_max)),
                    stream_no=self.stream,
                    file_type=TYPE_PRESETS[self.type_idx][1],
                    probe_timeout=4.0,
                )
                test_client.ws_speeds = list(best)
                self.status = f"Settings OK + test: ws={','.join(map(str, best))} | {note}"
            else:
                self.status = "Settings OK (bez testu)"
        except Exception as e:
            self.status = f"Settings ERR: {type(e).__name__}: {e}"
            return

        self.host = new_host
        self.user = new_user
        self.client = test_client
        self.sec.set(self.host, self.user, password)
        self.persist_profile()
        self.refresh_days()

    def run(self, stdscr: Any) -> None:
        curses.curs_set(0)
        stdscr.keypad(True)
        stdscr.timeout(200)
        self.refresh_days()
        while True:
            self.draw(stdscr)
            key = stdscr.getch()
            if key == -1:
                continue
            if key in (ord("q"), 27):
                return
            if key == ord("?"):
                self.help_on = not self.help_on
                continue
            if key == ord("r"):
                self.refresh_days()
                continue
            if key == ord("t"):
                self.type_idx = (self.type_idx + 1) % len(TYPE_PRESETS)
                self.refresh_days()
                continue
            if key == ord("d"):
                self.download_selected(stdscr)
                continue
            if key == ord("p"):
                self.open_settings(stdscr)
                continue
            if key in (curses.KEY_RIGHT,):
                if self.month_offset > 0:
                    self.month_offset -= 1
                    self.refresh_days()
                continue
            if key in (curses.KEY_LEFT,):
                self.month_offset += 1
                self.refresh_days()
                continue
            if key == 9:  # tab
                self.focus = {"channels": "days", "days": "records", "records": "channels"}[self.focus]
                continue
            if key in (10, 13, curses.KEY_ENTER):
                self.load_records()
                continue

            if self.focus == "channels":
                if key == curses.KEY_UP:
                    self.sel_ch = max(0, self.sel_ch - 1)
                    self.sel_day_idx = 0
                    self.day_offset = 0
                elif key == curses.KEY_DOWN:
                    self.sel_ch = min(len(self.channels) - 1, self.sel_ch + 1)
                    self.sel_day_idx = 0
                    self.day_offset = 0
            elif self.focus == "days":
                days = self.days_map.get(self.channels[self.sel_ch], [])
                if key == curses.KEY_UP:
                    self.sel_day_idx = max(0, self.sel_day_idx - 1)
                elif key == curses.KEY_DOWN:
                    self.sel_day_idx = min(max(0, len(days) - 1), self.sel_day_idx + 1)
            else:
                if key == curses.KEY_UP:
                    self.sel_rec_idx = max(0, self.sel_rec_idx - 1)
                elif key == curses.KEY_DOWN:
                    self.sel_rec_idx = min(max(0, len(self.records) - 1), self.sel_rec_idx + 1)


def get_runtime_identity(args: argparse.Namespace) -> tuple[str, str, str, ConfigStore, SecretStore]:
    cfg = ConfigStore()
    sec = SecretStore()

    host = args.host
    prof = cfg.get_profile(host)

    user = args.user or str(prof.get("user") or "").strip()
    if not user:
        user = input(f"NVR user for {host}: ").strip()
        if not user:
            raise SystemExit("Brak użytkownika")

    password = args.password or sec.get(host, user)
    if not password:
        password = getpass.getpass(f"NVR password for {user}@{host}: ").strip()
        if not password:
            raise SystemExit("Brak hasła")
        if ask_yes_no("Save password in secure store?", default_yes=True):
            sec.set(host, user, password)

    download_dir = str(prof.get("download_dir") or default_download_dir())
    cfg.set_profile(
        host,
        {
            "user": user,
            "download_dir": download_dir,
            "ws_speeds": parse_speed_list(prof.get("ws_speeds")),
            "compat_checked": bool(prof.get("compat_checked", False)),
        },
    )
    return host, user, password, cfg, sec


def main() -> int:
    ap = argparse.ArgumentParser(description="Interactive NVR TUI (htop/mc-like)")
    ap.add_argument("--host", default="192.168.9.31")
    ap.add_argument("-u", "--user")
    ap.add_argument("-p", "--password")
    ap.add_argument("--channels-max", type=int, default=8)
    ap.add_argument("--stream", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=8)
    ap.add_argument("--snapshot", action="store_true", help="One-shot mode (no curses)")
    args = ap.parse_args()

    host, user, password, cfg, sec = get_runtime_identity(args)
    profile = cfg.get_profile(host)
    download_dir = str(profile.get("download_dir") or default_download_dir())

    client = NvrClient(
        host=host,
        user=user,
        password=password,
        timeout=args.timeout,
    )
    client.ws_speeds = parse_speed_list(profile.get("ws_speeds"))
    client.login()

    if not bool(profile.get("compat_checked", False)):
        print("[compat] test zgodnosci parametrow/wykrywanie ustawien nvr ...")
        best, note = client.detect_best_ws_speeds(
            channels_max=max(2, min(8, args.channels_max)),
            stream_no=args.stream,
            file_type=TYPE_PRESETS[0][1],
            probe_timeout=4.0,
        )
        client.ws_speeds = list(best)
        profile["compat_checked"] = True
        profile["ws_speeds"] = list(best)
        profile["user"] = user
        profile["download_dir"] = download_dir
        cfg.set_profile(host, profile)
        print(f"[compat] ws_speeds={best}")
        print(f"[compat] {note}")

    if args.snapshot:
        now = dt.datetime.now(dt.timezone.utc)
        y, m = now.year, now.month
        start, end = month_bounds_utc(y, m)
        tname, tval = TYPE_PRESETS[0]
        print(f"snapshot host={host} month={y:04d}-{m:02d} type={tname}:{tval}")
        for ch in range(args.channels_max):
            days = client.query_days(ch, args.stream, tval, start, end)
            print(f"ch{ch:02d}: days={days}")
        return 0

    app = App(
        client=client,
        host=host,
        user=user,
        download_dir=download_dir,
        cfg=cfg,
        sec=sec,
        channels_max=args.channels_max,
        stream=args.stream,
    )
    curses.wrapper(app.run)
    app.persist_profile()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

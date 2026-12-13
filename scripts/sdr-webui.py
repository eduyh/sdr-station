#!/usr/bin/env python3
"""
sdr-webui.py
Raspberry Pi 3 (APRS / D-PRS iGate: 1本15分切替 & 2本同時運用両対応) 用の超軽量 WebUI サーバ。
外部依存ゼロ (Python3 標準ライブラリのみ) で動作し、稼働監視・接続SDR一覧・ログ確認・
手動切替・設定変更（接続先/キー/コールサイン/現在地/1本or2本モード/デバイス割当等）・
安全な再起動/シャットダウンを提供。
"""

import datetime
import glob
import grp
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CONFIG_FILE = os.environ.get("CONFIG_FILE", "/etc/sdr-station/config.env")
CAPS_FILE = os.environ.get("SDR_CAPS_FILE", "/run/sdr-station-caps/caps.json")
PROBE_SCRIPT = os.environ.get("SDR_PROBE_SCRIPT", "/usr/local/bin/sdr-probe.py")
WEBUI_HOST = os.environ.get("WEBUI_HOST", "0.0.0.0")
WEBUI_PORT = int(os.environ.get("WEBUI_PORT", "8080"))
SERVICE_GROUP = grp.getgrgid(os.getgid()).gr_name

ALLOWED_LOG_UNITS = {
    "aprs": "aprs-igate.service",
    "dprs": "dprs-igate.service",
    "switch": "sdr-switch.service",
    "boot": "sdr-boot-init.service",
}

SWITCH_LOCK = threading.Lock()
SWITCH_STATE = {"in_progress": False, "last_message": ""}
CONFIG_LOCK = threading.Lock()


def load_sdr_caps() -> dict:
    if not os.path.isfile(CAPS_FILE):
        return {}
    try:
        with open(CAPS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def detect_rtlsdr_devices() -> list[dict]:
    """sysfs から接続中の RTL-SDR を非破壊検出し、キャッシュ済みチューナー/ゲイン一覧を統合して返す。"""
    caps = load_sdr_caps()
    cap_devs = caps.get("devices", []) if isinstance(caps, dict) else []
    serial_counts: dict[str, int] = {}
    for c in cap_devs:
        sn = c.get("serial") or ""
        if sn:
            serial_counts[sn] = serial_counts.get(sn, 0) + 1
    cap_by_unique_serial = {
        c["serial"]: c for c in cap_devs if c.get("serial") and serial_counts.get(c["serial"]) == 1
    }
    cap_by_index = {c.get("index"): c for c in cap_devs}

    devs = []
    for p in sorted(glob.glob("/sys/bus/usb/devices/*")):
        vp = os.path.join(p, "idVendor")
        pp = os.path.join(p, "idProduct")
        if not (os.path.isfile(vp) and os.path.isfile(pp)):
            continue
        try:
            vid = open(vp, "r", encoding="utf-8").read().strip().lower()
            pid = open(pp, "r", encoding="utf-8").read().strip().lower()
        except Exception:
            continue
        if vid == "0bda" and pid in ("2832", "2838"):
            def rd(name: str) -> str:
                fp = os.path.join(p, name)
                try:
                    return open(fp, "r", encoding="utf-8").read().strip() if os.path.isfile(fp) else ""
                except Exception:
                    return ""
            idx = len(devs)
            serial = rd("serial")
            cap = cap_by_unique_serial.get(serial) or cap_by_index.get(idx) or {}
            devs.append({
                "index": idx,
                "usb_path": os.path.basename(p),
                "vid_pid": f"{vid}:{pid}",
                "manufacturer": rd("manufacturer"),
                "product": rd("product"),
                "serial": serial,
                "tuner": cap.get("tuner", ""),
                "gains": cap.get("gains", []),
                "max_gain": cap.get("max_gain"),
                "min_gain": cap.get("min_gain"),
            })
    return devs


def read_config_env(include_passcode: bool = False) -> dict:
    cfg = {}
    if not os.path.isfile(CONFIG_FILE):
        return cfg
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                    v = v[1:-1]
                if k == "APRS_PASSCODE" and not include_passcode:
                    cfg["PASSCODE_SET"] = "yes" if v else "no"
                    continue
                cfg[k] = v
    except Exception:
        pass
    # 後方互換デフォルト補完
    cfg.setdefault("SDR_MODE", "single")
    cfg.setdefault("SWITCH_SCHEDULE", "15m")
    cfg.setdefault("APRS_SDR_DEVICE", cfg.get("SDR_DEVICE_INDEX", "0"))
    cfg.setdefault("DPRS_SDR_DEVICE", cfg.get("SDR_DEVICE_INDEX", "0"))
    cfg.setdefault("APRS_PPM_ERROR", cfg.get("PPM_ERROR", "0"))
    cfg.setdefault("DPRS_PPM_ERROR", cfg.get("PPM_ERROR", "0"))
    return cfg


def is_unconfigured(cfg_with_pass: dict) -> bool:
    ac = str(cfg_with_pass.get("APRS_CALLSIGN", "")).strip().upper()
    dc = str(cfg_with_pass.get("DPRS_CALLSIGN", "")).strip().upper()
    pc = str(cfg_with_pass.get("APRS_PASSCODE", "")).strip()
    return (
        not ac or ac.startswith("N0CALL")
        or not dc or dc.startswith("N0CALL")
        or not pc or pc == "00000"
    )


def validate_and_build_config(updates: dict) -> tuple[dict | None, str | None]:
    """受信した設定更新リクエストを検証し、完全な設定辞書を返す。"""
    current = read_config_env(include_passcode=True)
    merged = dict(current)

    def get_str(key: str, default: str = "") -> str:
        val = updates.get(key, merged.get(key, default))
        return str(val).strip() if val is not None else default

    aprs_call = get_str("APRS_CALLSIGN").upper()
    dprs_call = get_str("DPRS_CALLSIGN").upper()
    call_re = re.compile(r"^[A-Z0-9]{3,7}(-[A-Z0-9]{1,2})?$")
    if not call_re.fullmatch(aprs_call):
        return None, "APRS コールサインの形式が不正です（例: N0CALL-10）"
    if not call_re.fullmatch(dprs_call):
        return None, "D-PRS コールサインの形式が不正です（例: N0CALL-I）"
    if aprs_call.startswith("N0CALL") or dprs_call.startswith("N0CALL"):
        return None, "ダミーコールサイン (N0CALL) のまま保存できません。ご自身のコールサインを入力してください"

    new_pass = str(updates.get("APRS_PASSCODE", "")).strip()
    if new_pass:
        if not re.fullmatch(r"(-1|[0-9]{1,6})", new_pass) or new_pass == "00000":
            return None, "有効な APRS-IS パスコード（1〜6桁の数字、00000 以外）を入力してください"
        passcode = new_pass
    else:
        passcode = current.get("APRS_PASSCODE", "")
        if not passcode or passcode == "00000":
            return None, "初回セットアップのため APRS-IS パスコードを入力してください"

    server = get_str("APRS_SERVER", "asia.aprs2.net")
    if not re.fullmatch(r"[A-Za-z0-9.\-]{3,128}", server):
        return None, "APRS-IS サーバ名の形式が不正です"

    port_s = get_str("APRS_PORT", "14580")
    try:
        port = int(port_s)
        if not (1 <= port <= 65535):
            raise ValueError()
    except ValueError:
        return None, "APRS-IS ポートは 1〜65535 の整数で入力してください"

    try:
        lat = float(get_str("STATION_LAT"))
        lon = float(get_str("STATION_LON"))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError()
    except ValueError:
        return None, "緯度（-90〜90）・経度（-180〜180）を数値で入力してください"

    freq_re = re.compile(r"^[0-9]+(\.[0-9]+)?[kKmMgG]?$")
    aprs_freq = get_str("APRS_FREQ", "144.64M")
    dprs_freq = get_str("DPRS_FREQ", "438.01M")
    if not freq_re.fullmatch(aprs_freq) or not freq_re.fullmatch(dprs_freq):
        return None, "周波数の形式が不正です（例: 144.64M / 438.01M）"

    aprs_baud = get_str("APRS_BAUD", "9600")
    if aprs_baud not in ("300", "1200", "9600"):
        return None, "APRS ボーレートは 1200 または 9600 を選択してください"

    sdr_mode = get_str("SDR_MODE", "single").lower()
    if sdr_mode not in ("single", "dual"):
        return None, "SDR 運用モードは single または dual を選択してください"

    switch_sched = get_str("SWITCH_SCHEDULE", "15m").lower()
    if switch_sched not in ("15m", "30m", "60m", "aprs_only", "dprs_only"):
        return None, "切替スケジュールは 15m / 30m / 60m / aprs_only / dprs_only から選択してください"

    dev_re = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
    aprs_dev = get_str("APRS_SDR_DEVICE", "0")
    dprs_dev = get_str("DPRS_SDR_DEVICE", "0" if sdr_mode == "single" else "1")
    if not dev_re.fullmatch(aprs_dev) or not dev_re.fullmatch(dprs_dev):
        return None, "SDR デバイス指定が不正です（インデックス 0/1 またはシリアル番号を入力してください）"

    if sdr_mode == "dual":
        detected = detect_rtlsdr_devices()
        if len(detected) < 2:
            return None, f"2本同時運用 (dual) には RTL-SDR が2本必要です（現在 {len(detected)} 本検出）"
        if aprs_dev == dprs_dev:
            return None, "2本同時運用では APRS と D-PRS に異なるデバイス（例: 0 と 1、または別シリアル）を指定してください"

    def parse_gain(raw_val: str) -> str | None:
        s = raw_val.strip().lower()
        if s == "auto":
            return "auto"
        try:
            g = float(s)
            if not (-20.0 <= g <= 60.0):
                return None
            return f"{g:g}"
        except ValueError:
            return None

    aprs_gain_str = parse_gain(get_str("APRS_GAIN", "19.7"))
    dprs_gain_str = parse_gain(get_str("DPRS_GAIN", "19.7"))
    if aprs_gain_str is None or dprs_gain_str is None:
        return None, "ゲイン値は対応数値または auto（自動AGC）を選択してください"

    try:
        aprs_ppm = int(get_str("APRS_PPM_ERROR", get_str("PPM_ERROR", "0")))
        dprs_ppm = int(get_str("DPRS_PPM_ERROR", get_str("PPM_ERROR", "0")))
        if not (-200 <= aprs_ppm <= 200 and -200 <= dprs_ppm <= 200):
            raise ValueError()
    except ValueError:
        return None, "PPM 補正値は -200〜200 の整数で入力してください"

    req_sync = get_str("REQUIRE_TIME_SYNC", "yes").lower()
    if req_sync not in ("yes", "no"):
        req_sync = "yes"

    def sanitize_comment(s: str) -> str:
        s = re.sub(r'[\r\n"`$\\]', "", s).strip()
        return s[:80]

    aprs_comment = sanitize_comment(get_str("APRS_COMMENT", "Rx-only iGate 144.64/9600bps (SDR-Pi)"))
    dprs_comment = sanitize_comment(get_str("DPRS_COMMENT", "Rx-only D-PRS 438.01/DV-Simplex (SDR-Pi)"))

    merged.update({
        "APRS_CALLSIGN": aprs_call,
        "DPRS_CALLSIGN": dprs_call,
        "APRS_PASSCODE": passcode,
        "APRS_SERVER": server,
        "APRS_PORT": str(port),
        "STATION_LAT": f"{lat:.6f}".rstrip("0").rstrip("."),
        "STATION_LON": f"{lon:.6f}".rstrip("0").rstrip("."),
        "APRS_FREQ": aprs_freq,
        "APRS_BAUD": aprs_baud,
        "DPRS_FREQ": dprs_freq,
        "SDR_MODE": sdr_mode,
        "SWITCH_SCHEDULE": switch_sched,
        "APRS_SDR_DEVICE": aprs_dev,
        "DPRS_SDR_DEVICE": dprs_dev,
        "SDR_DEVICE_INDEX": aprs_dev if aprs_dev.isdigit() else "0",
        "APRS_GAIN": aprs_gain_str,
        "DPRS_GAIN": dprs_gain_str,
        "APRS_PPM_ERROR": str(aprs_ppm),
        "DPRS_PPM_ERROR": str(dprs_ppm),
        "PPM_ERROR": str(aprs_ppm),
        "USB_RELEASE_WAIT": merged.get("USB_RELEASE_WAIT", "3"),
        "REQUIRE_TIME_SYNC": req_sync,
        "APRS_BEACON_INTERVAL": merged.get("APRS_BEACON_INTERVAL", "30"),
        "DPRS_BEACON_INTERVAL": merged.get("DPRS_BEACON_INTERVAL", "30"),
        "APRS_COMMENT": aprs_comment,
        "DPRS_COMMENT": dprs_comment,
        "WEBUI_HOST": merged.get("WEBUI_HOST", "0.0.0.0"),
        "WEBUI_PORT": merged.get("WEBUI_PORT", "8080"),
    })
    return merged, None


def write_config_env(cfg: dict) -> None:
    content = f"""# /etc/sdr-station/config.env
# APRS / D-PRS ステーション 一元設定ファイル
# Last updated via WebUI: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

# === 局情報 ===
APRS_CALLSIGN={cfg['APRS_CALLSIGN']}
DPRS_CALLSIGN={cfg['DPRS_CALLSIGN']}
APRS_PASSCODE={cfg['APRS_PASSCODE']}
APRS_SERVER={cfg['APRS_SERVER']}
APRS_PORT={cfg['APRS_PORT']}

# 設置場所 (WGS84 十進経緯度 -> スクリプト内で APRS/D-PRS の DDMM.mm 形式へ自動変換)
STATION_LAT={cfg['STATION_LAT']}
STATION_LON={cfg['STATION_LON']}

# === 受信周波数・変調設定 ===
APRS_FREQ={cfg['APRS_FREQ']}
APRS_BAUD={cfg['APRS_BAUD']}
DPRS_FREQ={cfg['DPRS_FREQ']}

# === RTL-SDR 構成・パラメータ ===
SDR_MODE={cfg['SDR_MODE']}
SWITCH_SCHEDULE={cfg['SWITCH_SCHEDULE']}
APRS_SDR_DEVICE={cfg['APRS_SDR_DEVICE']}
DPRS_SDR_DEVICE={cfg['DPRS_SDR_DEVICE']}
SDR_DEVICE_INDEX={cfg['SDR_DEVICE_INDEX']}
APRS_GAIN={cfg['APRS_GAIN']}
DPRS_GAIN={cfg['DPRS_GAIN']}
APRS_PPM_ERROR={cfg['APRS_PPM_ERROR']}
DPRS_PPM_ERROR={cfg['DPRS_PPM_ERROR']}
PPM_ERROR={cfg['PPM_ERROR']}

# === 運用・切替設定 ===
USB_RELEASE_WAIT={cfg['USB_RELEASE_WAIT']}
REQUIRE_TIME_SYNC={cfg['REQUIRE_TIME_SYNC']}
APRS_BEACON_INTERVAL={cfg['APRS_BEACON_INTERVAL']}
DPRS_BEACON_INTERVAL={cfg['DPRS_BEACON_INTERVAL']}

# コメント文字列
APRS_COMMENT="{cfg['APRS_COMMENT']}"
DPRS_COMMENT="{cfg['DPRS_COMMENT']}"

# === WebUI 設定 ===
WEBUI_HOST={cfg['WEBUI_HOST']}
WEBUI_PORT={cfg['WEBUI_PORT']}
"""
    with CONFIG_LOCK:
        if os.path.isfile(CONFIG_FILE):
            subprocess.run(["sudo", "/usr/bin/cp", "-a", CONFIG_FILE, CONFIG_FILE + ".bak"], check=False)
        fd, tmp_path = tempfile.mkstemp(prefix="sdr-config-", suffix=".env")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            subprocess.run(
                ["sudo", "/usr/bin/install", "-m", "640", "-o", "root", "-g", SERVICE_GROUP, tmp_path, CONFIG_FILE],
                check=True,
            )
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


def run_cmd(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (res.stdout or "").strip()
    except Exception:
        return ""


# --- 受信局リスト (APRS / D-PRS 統合パース) ---

RE_JOURNAL_ISO = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z))\s+\S+\s+([^\s:]+):\s*(.*)$"
)
RE_DW_RF = re.compile(
    r"^\[0\.[0-9A-Za-z]+\]\s+([A-Z0-9]{3,7}(?:-[A-Z0-9]{1,2})?)>([^:\s]+):(.*)$"
)
RE_DPRS_TX = re.compile(
    r"^\[dprs-uploader\]\s+(?:TX APRS-IS|Duplicate suppressed):\s+([A-Z0-9]{3,7}(?:-[A-Z0-9]{1,2})?)>([^:\s]+):(.*)$"
)
RE_DSTAR_SRC = re.compile(
    r"^\[dprs-uploader\]\s+D-STAR SRC detected:\s+([A-Z0-9]{3,7}(?:-[A-Z0-9]{1,2})?)$"
)
RE_APRS_POS = re.compile(
    r"^[!=/@](?:\d{6}[zh/])?(\d{2})(\d{2}\.\d{2})([NS]).(\d{3})(\d{2}\.\d{2})([EW])"
)
COMPASS_16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def extract_aprs_latlon(payload: str) -> tuple[float, float] | None:
    m = RE_APRS_POS.search(payload)
    if not m:
        return None
    lat = int(m.group(1)) + float(m.group(2)) / 60.0
    if m.group(3) == "S":
        lat = -lat
    lon = int(m.group(4)) + float(m.group(5)) / 60.0
    if m.group(6) == "W":
        lon = -lon
    return lat, lon


def haversine_km_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, str]:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    dist = 2 * r * math.asin(min(1.0, math.sqrt(a)))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    brg = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    compass = COMPASS_16[int((brg + 11.25) / 22.5) % 16]
    return round(dist, 1), compass


def parse_heard_lines(lines: list[str], my_calls: set[str], home_lat: float | None, home_lon: float | None) -> list[dict]:
    events = []
    for raw in lines:
        m = RE_JOURNAL_ISO.match(raw)
        if not m:
            continue
        ts_iso, proc, msg = m.group(1), m.group(2), m.group(3).strip()
        try:
            dt = datetime.datetime.fromisoformat(ts_iso)
            epoch = int(dt.timestamp())
            time_str = dt.strftime("%m/%d %H:%M:%S")
        except Exception:
            epoch = 0
            time_str = ts_iso

        kind = None
        call = ""
        path = ""
        payload = ""

        if "aprs-igate" in proc:
            m_rf = RE_DW_RF.match(msg)
            if m_rf:
                kind = "APRS"
                call = m_rf.group(1).upper()
                path = m_rf.group(2)
                payload = re.sub(r"<0x[0-9a-fA-F]{2}>", "", m_rf.group(3)).strip()
        elif "dprs-igate" in proc:
            m_tx = RE_DPRS_TX.match(msg)
            if m_tx:
                kind = "D-PRS"
                call = m_tx.group(1).upper()
                path = m_tx.group(2)
                payload = m_tx.group(3).strip()
            else:
                m_src = RE_DSTAR_SRC.match(msg)
                if m_src:
                    kind = "D-STAR"
                    call = m_src.group(1).upper()
                    path = "DV Header"
                    payload = "D-STAR 音声/ヘッダ受信"

        if not kind or not call or call in my_calls:
            continue

        dist_km = None
        bearing = None
        if payload and home_lat is not None and home_lon is not None:
            pos = extract_aprs_latlon(payload)
            if pos:
                dist_km, bearing = haversine_km_bearing(home_lat, home_lon, pos[0], pos[1])

        events.append({
            "kind": kind,
            "callsign": call,
            "path": path,
            "payload": payload[:140],
            "time_str": time_str,
            "epoch": epoch,
            "dist_km": dist_km,
            "bearing": bearing,
        })
    return events


def collect_heard(hours: int = 24, kind_filter: str = "all") -> dict:
    hours = max(1, min(168, hours))
    cfg = read_config_env(include_passcode=False)
    my_calls = {
        cfg.get("APRS_CALLSIGN", "").upper(),
        cfg.get("DPRS_CALLSIGN", "").upper(),
    }
    my_calls.discard("")
    try:
        home_lat = float(cfg["STATION_LAT"])
        home_lon = float(cfg["STATION_LON"])
    except Exception:
        home_lat = home_lon = None

    raw_out = run_cmd(
        [
            "journalctl",
            "-u", "aprs-igate.service",
            "-u", "dprs-igate.service",
            "-o", "short-iso",
            "--since", f"{hours} hours ago",
            "--no-pager",
        ],
        timeout=8.0,
    )
    events = parse_heard_lines(raw_out.splitlines(), my_calls, home_lat, home_lon)

    if kind_filter == "aprs":
        events = [e for e in events if e["kind"] == "APRS"]
    elif kind_filter == "dprs":
        events = [e for e in events if e["kind"] in ("D-PRS", "D-STAR")]

    now_epoch = int(time.time())
    # 時系列履歴（最新順・最大100件）
    packets = list(reversed(events[-100:]))
    for p in packets:
        p["ago_sec"] = max(0, now_epoch - p["epoch"]) if p["epoch"] else None

    # 局ごと集約（コールサイン × 種別ごとに最新受信・回数・最新位置情報をまとめる）
    by_station: dict[tuple[str, str], dict] = {}
    for e in events:
        key = (e["callsign"], "D-PRS" if e["kind"] == "D-STAR" else e["kind"])
        cur = by_station.get(key)
        if cur is None:
            by_station[key] = {
                "kind": e["kind"],
                "callsign": e["callsign"],
                "count": 1,
                "last_time": e["time_str"],
                "last_epoch": e["epoch"],
                "ago_sec": max(0, now_epoch - e["epoch"]) if e["epoch"] else None,
                "path": e["path"],
                "payload": e["payload"],
                "dist_km": e["dist_km"],
                "bearing": e["bearing"],
            }
        else:
            cur["count"] += 1
            cur["last_time"] = e["time_str"]
            cur["last_epoch"] = e["epoch"]
            cur["ago_sec"] = max(0, now_epoch - e["epoch"]) if e["epoch"] else None
            # D-PRS (位置あり) が来たら D-STAR ヘッダより優先表示
            if e["kind"] == "D-PRS" or cur["kind"] != "D-PRS":
                cur["kind"] = e["kind"]
                cur["path"] = e["path"]
                cur["payload"] = e["payload"]
            if e["dist_km"] is not None:
                cur["dist_km"] = e["dist_km"]
                cur["bearing"] = e["bearing"]

    stations = sorted(by_station.values(), key=lambda x: x["last_epoch"], reverse=True)
    aprs_cnt = sum(1 for s in stations if s["kind"] == "APRS")
    dprs_cnt = sum(1 for s in stations if s["kind"] in ("D-PRS", "D-STAR"))

    return {
        "hours": hours,
        "summary": {
            "total_stations": len(stations),
            "aprs_stations": aprs_cnt,
            "dprs_stations": dprs_cnt,
            "total_packets": len(events),
        },
        "stations": stations[:100],
        "packets": packets,
    }


def get_service_state(unit: str) -> str:
    res = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=3)
    return (res.stdout or res.stderr or "unknown").strip()


def get_cpu_temp() -> float | None:
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        return None


def get_memory_info() -> dict:
    info = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        used = max(0, total - avail)
        swap_total = info.get("SwapTotal", 0)
        swap_free = info.get("SwapFree", 0)
        swap_used = max(0, swap_total - swap_free)
        return {
            "total_mb": round(total / 1024),
            "used_mb": round(used / 1024),
            "avail_mb": round(avail / 1024),
            "used_pct": round((used / total) * 100, 1) if total else 0.0,
            "swap_total_mb": round(swap_total / 1024),
            "swap_used_mb": round(swap_used / 1024),
        }
    except Exception:
        return {}


def get_uptime_str() -> str:
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            sec = int(float(f.read().split()[0]))
        days, rem = divmod(sec, 86400)
        hrs, rem = divmod(rem, 3600)
        mins, _ = divmod(rem, 60)
        if days > 0:
            return f"{days}日 {hrs}時間 {mins}分"
        if hrs > 0:
            return f"{hrs}時間 {mins}分"
        return f"{mins}分"
    except Exception:
        return "-"


def get_load_avg() -> str:
    try:
        l1, l5, l15 = os.getloadavg()
        return f"{l1:.2f} / {l5:.2f} / {l15:.2f}"
    except Exception:
        return "-"


def get_ip_addresses() -> list[str]:
    out = run_cmd(["hostname", "-I"])
    return [ip for ip in out.split() if ip and not ip.startswith("fe80:")]


def get_next_timer_info(sdr_mode: str = "single", switch_schedule: str = "15m") -> dict:
    if sdr_mode == "dual":
        return {"next_str": "常時同時運用（切替なし）", "left_sec": None, "fixed": True}
    if switch_schedule == "aprs_only":
        return {"next_str": "APRS 固定（切替なし）", "left_sec": None, "fixed": True}
    if switch_schedule == "dprs_only":
        return {"next_str": "D-PRS 固定（切替なし）", "left_sec": None, "fixed": True}

    step_min = {"15m": 15, "30m": 30, "60m": 60}.get(switch_schedule, 15)
    now = datetime.datetime.now()
    base = now.replace(minute=0, second=0, microsecond=0)
    next_slot_min = ((now.minute // step_min) + 1) * step_min
    next_dt = base + datetime.timedelta(minutes=next_slot_min)
    left_sec = max(0, int((next_dt - now).total_seconds()))
    return {
        "next_str": next_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "left_sec": left_sec,
        "fixed": False,
    }


def collect_status() -> dict:
    cfg_full = read_config_env(include_passcode=True)
    needs_setup = is_unconfigured(cfg_full)
    cfg = read_config_env(include_passcode=False)
    aprs_state = get_service_state("aprs-igate.service")
    dprs_state = get_service_state("dprs-igate.service")
    timer_state = get_service_state("sdr-switch.timer")
    boot_state = get_service_state("sdr-boot-init.service")
    ntp_synced = run_cmd(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]) == "yes"

    if aprs_state == "active" and dprs_state == "active":
        active_mode = "dual"
    elif aprs_state == "active":
        active_mode = "aprs"
    elif dprs_state == "active":
        active_mode = "dprs"
    else:
        active_mode = "idle"

    return {
        "hostname": socket.gethostname(),
        "ips": get_ip_addresses(),
        "now": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ntp_synced": ntp_synced,
        "needs_setup": needs_setup,
        "uptime": get_uptime_str(),
        "cpu_temp": get_cpu_temp(),
        "load_avg": get_load_avg(),
        "memory": get_memory_info(),
        "active_mode": active_mode,
        "sdr_devices": detect_rtlsdr_devices(),
        "services": {
            "aprs": aprs_state,
            "dprs": dprs_state,
            "timer": timer_state,
            "boot": boot_state,
        },
        "timer": get_next_timer_info(cfg.get("SDR_MODE", "single"), cfg.get("SWITCH_SCHEDULE", "15m")),
        "switch_state": dict(SWITCH_STATE),
        "config": cfg,
    }


def trigger_switch_async(mode: str) -> bool:
    if not SWITCH_LOCK.acquire(blocking=False):
        return False
    SWITCH_STATE["in_progress"] = True
    SWITCH_STATE["last_message"] = "設定を適用してサービスを再起動中..." if mode == "apply" else f"{mode} へ切替中..."

    def worker():
        try:
            res = subprocess.run(
                ["sudo", "/usr/local/bin/sdr-switch.sh", mode],
                capture_output=True,
                text=True,
                timeout=35,
            )
            if res.returncode == 0:
                SWITCH_STATE["last_message"] = (
                    "設定の反映が完了しました" if mode == "apply" else f"{mode} への切替が完了しました"
                )
            else:
                err = (res.stderr or res.stdout or "").strip()
                SWITCH_STATE["last_message"] = f"切替エラー: {err}"
        except Exception as e:
            SWITCH_STATE["last_message"] = f"切替例外: {e}"
        finally:
            SWITCH_STATE["in_progress"] = False
            SWITCH_LOCK.release()

    threading.Thread(target=worker, daemon=True).start()
    return True


def trigger_power_async(action: str) -> None:
    cmd = ["sudo", "/sbin/reboot"] if action == "reboot" else ["sudo", "/sbin/shutdown", "-h", "now"]

    def worker():
        time.sleep(1.5)
        subprocess.run(cmd, check=False)

    threading.Thread(target=worker, daemon=True).start()


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SDR-Pi iGate Monitor</title>
<style>
  :root {
    --bg: #0f172a;
    --card: #1e293b;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --aprs: #38bdf8;
    --dprs: #a78bfa;
    --ok: #22c55e;
    --warn: #f59e0b;
    --danger: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 16px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Hiragino Sans", "Noto Sans JP", sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5;
  }
  .container { max-width: 980px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 1.35rem; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 12px; border-radius: 999px; font-size: 0.85rem; font-weight: 600;
    background: #334155; color: var(--text);
  }
  .pill.aprs { background: rgba(56,189,248,0.18); color: var(--aprs); border: 1px solid rgba(56,189,248,0.45); }
  .pill.dprs { background: rgba(167,139,250,0.18); color: var(--dprs); border: 1px solid rgba(167,139,250,0.45); }
  .pill.dual { background: rgba(34,197,94,0.18); color: var(--ok); border: 1px solid rgba(34,197,94,0.5); }
  .pill.ok { background: rgba(34,197,94,0.16); color: var(--ok); border: 1px solid rgba(34,197,94,0.4); }
  .pill.warn { background: rgba(245,158,11,0.18); color: var(--warn); border: 1px solid rgba(245,158,11,0.4); }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }

  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 14px; margin-bottom: 14px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px;
  }
  .card h2 {
    margin: 0 0 12px 0; font-size: 0.95rem; color: var(--muted);
    text-transform: uppercase; letter-spacing: 0.05em;
    display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
  }
  .hero-mode { font-size: 1.45rem; font-weight: 700; margin-bottom: 6px; }
  .hero-sub { font-size: 0.9rem; color: var(--muted); margin-bottom: 12px; }
  .kv { display: flex; justify-content: space-between; padding: 5px 0; border-bottom: 1px dashed rgba(148,163,184,0.18); font-size: 0.9rem; gap: 8px; }
  .kv:last-child { border-bottom: none; }
  .kv span:first-child { color: var(--muted); }
  .kv span:last-child { font-weight: 500; text-align: right; }

  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  button, a.btn {
    appearance: none; border: 1px solid var(--border); background: #0f172a; color: var(--text);
    padding: 8px 13px; border-radius: 8px; font-size: 0.88rem; font-weight: 600;
    cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 6px;
    transition: background 0.15s, border-color 0.15s;
  }
  button.xs { padding: 4px 8px; font-size: 0.78rem; }
  button:hover, a.btn:hover { background: #334155; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  button.primary-aprs { border-color: rgba(56,189,248,0.5); color: var(--aprs); }
  button.primary-dprs { border-color: rgba(167,139,250,0.5); color: var(--dprs); }
  button.save { border-color: rgba(34,197,94,0.6); color: var(--ok); background: rgba(34,197,94,0.1); }
  button.save:hover { background: rgba(34,197,94,0.22); }
  button.warn { border-color: rgba(245,158,11,0.5); color: var(--warn); }
  button.danger { border-color: rgba(239,68,68,0.55); color: var(--danger); background: rgba(239,68,68,0.08); }
  button.danger:hover { background: rgba(239,68,68,0.2); }

  .dev-list { display: flex; flex-direction: column; gap: 8px; }
  .dev-item {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px;
    padding: 10px 12px; border-radius: 8px; background: #0f172a; border: 1px solid var(--border);
    font-size: 0.86rem;
  }
  .dev-meta { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--muted); font-size: 0.8rem; }

  .tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; align-items: center; }
  .tab { padding: 6px 12px; font-size: 0.85rem; }
  .tab.active { background: #334155; border-color: var(--aprs); color: #fff; }
  .table-wrap { overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; background: #0f172a; }
  table.heard { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
  table.heard th, table.heard td {
    padding: 8px 10px; text-align: left; border-bottom: 1px solid rgba(51,65,85,0.65); vertical-align: middle;
  }
  table.heard th {
    background: #020617; color: var(--muted); font-size: 0.78rem; text-transform: uppercase; white-space: nowrap;
  }
  table.heard tr:last-child td { border-bottom: none; }
  table.heard tr:hover td { background: rgba(51,65,85,0.28); }
  .call-link { color: #f8fafc; font-weight: 700; text-decoration: none; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .call-link:hover { color: var(--aprs); text-decoration: underline; }
  .kind-badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.74rem; font-weight: 700; white-space: nowrap;
  }
  .kind-APRS { background: rgba(56,189,248,0.18); color: var(--aprs); border: 1px solid rgba(56,189,248,0.45); }
  .kind-D-PRS { background: rgba(167,139,250,0.22); color: var(--dprs); border: 1px solid rgba(167,139,250,0.5); }
  .kind-D-STAR { background: rgba(148,163,184,0.18); color: #cbd5e1; border: 1px solid rgba(148,163,184,0.4); }
  .mono-cell { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.78rem; color: #cbd5e1; max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .sub-meta { font-size: 0.75rem; color: var(--muted); white-space: nowrap; }
  .filter-select {
    padding: 5px 8px; border-radius: 8px; border: 1px solid var(--border);
    background: #0f172a; color: var(--text); font-size: 0.82rem; font-weight: 600;
  }
  pre.logbox {
    margin: 0; padding: 12px; border-radius: 8px; background: #020617; border: 1px solid var(--border);
    color: #cbd5e1; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.78rem; line-height: 1.45; height: 240px; overflow: auto; white-space: pre-wrap; word-break: break-all;
  }

  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; }
  .field { display: flex; flex-direction: column; gap: 4px; }
  .field.full { grid-column: 1 / -1; }
  .field label { font-size: 0.82rem; color: var(--muted); font-weight: 600; }
  .field input, .field select {
    width: 100%; padding: 8px 10px; border-radius: 8px;
    border: 1px solid var(--border); background: #0f172a; color: var(--text);
    font-size: 0.92rem;
  }
  .field input:focus, .field select:focus { outline: none; border-color: var(--aprs); }
  .hint { font-size: 0.78rem; color: var(--muted); }
  .aprs-preview {
    padding: 8px 10px; border-radius: 8px; background: #020617; border: 1px solid var(--border);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.84rem; color: var(--aprs);
  }
  .section-sep {
    grid-column: 1 / -1; border-top: 1px solid var(--border); padding-top: 10px; margin-top: 4px;
    font-size: 0.82rem; font-weight: 700; color: var(--aprs); letter-spacing: 0.04em;
  }

  .banner {
    display: none; padding: 12px 16px; border-radius: 10px; margin-bottom: 14px; font-weight: 600;
    background: rgba(245,158,11,0.16); border: 1px solid rgba(245,158,11,0.45); color: #fde68a;
  }
  .banner.ok { background: rgba(34,197,94,0.16); border-color: rgba(34,197,94,0.45); color: #86efac; }
  .banner.err { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.5); color: #fca5a5; }
  .banner.show { display: block; }

  .modal-bg {
    display: none; position: fixed; inset: 0; background: rgba(2,6,23,0.75);
    align-items: center; justify-content: center; padding: 16px; z-index: 100;
  }
  .modal-bg.show { display: flex; }
  .modal {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    max-width: 420px; width: 100%; padding: 20px;
  }
  .modal.wizard-modal { max-width: 580px; max-height: 92vh; overflow-y: auto; }
  .wiz-steps { display: flex; gap: 6px; margin-bottom: 14px; }
  .wiz-step-dot {
    flex: 1; padding: 5px 6px; border-radius: 6px; text-align: center; font-size: 0.76rem; font-weight: 700;
    background: #0f172a; border: 1px solid var(--border); color: var(--muted);
  }
  .wiz-step-dot.active { border-color: var(--aprs); color: var(--aprs); background: rgba(56,189,248,0.12); }
  .wiz-step-dot.done { border-color: var(--ok); color: var(--ok); background: rgba(34,197,94,0.12); }
  .wiz-pane { display: none; }
  .wiz-pane.active { display: block; }
  .wiz-err {
    display: none; margin-top: 10px; padding: 8px 10px; border-radius: 8px; font-size: 0.84rem; font-weight: 600;
    background: rgba(239,68,68,0.15); border: 1px solid rgba(239,68,68,0.5); color: #fca5a5;
  }
  .wiz-err.show { display: block; }
  .modal h3 { margin: 0 0 10px 0; font-size: 1.1rem; }
  .modal p { margin: 0 0 16px 0; color: var(--muted); font-size: 0.92rem; }
  .modal .btn-row { justify-content: flex-end; }
</style>
</head>
<body>
<div class="container">
  <header>
    <h1>📡 SDR-Pi iGate Monitor <span id="mode-pill" class="pill">読込中...</span></h1>
    <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
      <button class="xs primary-aprs" onclick="openWizard(false)">🪄 セットアップウィザード</button>
      <span id="sdr-count-pill" class="pill">SDR: --</span>
      <span id="ntp-pill" class="pill">NTP: --</span>
      <span id="clock" style="font-variant-numeric:tabular-nums; color:var(--muted); font-size:0.9rem;">--:--:--</span>
    </div>
  </header>

  <div id="notice" class="banner"></div>

  <div class="grid">
    <div class="card">
      <h2>稼働モード・切替制御</h2>
      <div id="hero-mode" class="hero-mode">--</div>
      <div id="hero-sub" class="hero-sub">ステータスを取得しています...</div>
      <div class="kv"><span>運用方式</span><span id="cfg-sdrmode">--</span></div>
      <div class="kv"><span>APRS サービス</span><span id="svc-aprs">--</span></div>
      <div class="kv"><span>D-PRS サービス</span><span id="svc-dprs">--</span></div>
      <div class="kv"><span>次回自動切替</span><span id="next-switch">--</span></div>
      <div class="btn-row">
        <button class="primary-aprs" onclick="switchMode('aprs')" id="btn-aprs">APRS へ切替</button>
        <button class="primary-dprs" onclick="switchMode('dprs')" id="btn-dprs">D-PRS へ切替</button>
        <button onclick="switchMode('auto')" id="btn-auto">スケジュール通り</button>
      </div>
    </div>

    <div class="card">
      <h2>システム状態・局情報</h2>
      <div class="kv"><span>ホスト / IP</span><span id="sys-host">--</span></div>
      <div class="kv"><span>稼働時間</span><span id="sys-uptime">--</span></div>
      <div class="kv"><span>CPU温度 / 負荷</span><span id="sys-cpu">--</span></div>
      <div class="kv"><span>メモリ / Swap</span><span id="sys-mem">--</span></div>
      <div class="kv"><span>APRS 局</span><span id="cfg-aprs">--</span></div>
      <div class="kv"><span>D-PRS 局</span><span id="cfg-dprs">--</span></div>
      <div class="kv"><span>接続先 / 座標</span><span id="cfg-loc">--</span></div>
      <div class="btn-row" id="aprsfi-links"></div>
    </div>
  </div>

  <div class="card" style="margin-bottom: 14px;">
    <h2>
      <span>📻 受信局リスト（APRS / D-PRS 統合）</span>
      <span id="heard-summary" class="hint">読込中...</span>
    </h2>
    <div class="tabs">
      <button class="tab active" data-htype="all" onclick="setHeardType('all')">すべて</button>
      <button class="tab" data-htype="aprs" onclick="setHeardType('aprs')">APRS</button>
      <button class="tab" data-htype="dprs" onclick="setHeardType('dprs')">D-PRS</button>
      <select id="heard-view" class="filter-select" onchange="renderHeard()" style="margin-left:auto;">
        <option value="stations">局ごと一覧（最新順）</option>
        <option value="packets">受信パケット履歴</option>
      </select>
      <select id="heard-hours" class="filter-select" onchange="fetchHeard()">
        <option value="1">過去1時間</option>
        <option value="24" selected>過去24時間</option>
        <option value="168">過去7日間</option>
      </select>
    </div>
    <div class="table-wrap">
      <table class="heard">
        <thead>
          <tr>
            <th>種別</th>
            <th>コールサイン</th>
            <th>受信時刻</th>
            <th id="th-count">回数</th>
            <th>距離 / 方位</th>
            <th>経路 / 内容</th>
          </tr>
        </thead>
        <tbody id="heard-tbody">
          <tr><td colspan="6" class="hint" style="text-align:center; padding:18px;">読み込み中...</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div class="card" style="margin-bottom: 14px;">
    <h2>
      <span>🔌 接続中の RTL-SDR デバイス</span>
      <span style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
        <span id="sdr-hint-badge" class="hint"></span>
        <button type="button" class="xs" id="btn-probe-sdr" onclick="rescanSdr()">🔍 空きSDR再スキャン</button>
      </span>
    </h2>
    <div id="sdr-dev-list" class="dev-list">
      <div class="hint">検出中...</div>
    </div>
  </div>

  <div class="card" style="margin-bottom: 14px;">
    <h2>リアルタイムログ</h2>
    <div class="tabs">
      <button class="tab active" data-unit="aprs" onclick="selectLog('aprs')">APRS</button>
      <button class="tab" data-unit="dprs" onclick="selectLog('dprs')">D-PRS</button>
      <button class="tab" data-unit="switch" onclick="selectLog('switch')">切替履歴</button>
      <button class="tab" data-unit="boot" onclick="selectLog('boot')">起動・NTP待機</button>
      <button class="tab" style="margin-left:auto;" onclick="refreshAll()">今すぐ更新</button>
    </div>
    <pre id="logbox" class="logbox">ログを読み込み中...</pre>
  </div>

  <div class="card" style="margin-bottom: 14px;">
    <h2>
      <span>⚙️ 局設定・SDR割り当て・現在の設定</span>
      <button class="xs" onclick="loadConfigIntoForm(true)">現在値を再読込</button>
    </h2>
    <form id="cfg-form" onsubmit="saveConfig(event)">
      <div class="form-grid">
        <div class="section-sep" style="border-top:none; padding-top:0; margin-top:0;">1. RTL-SDR 本数・切替モード・デバイス割り当て</div>
        <div class="field">
          <label for="f-sdr-mode">SDR 運用モード</label>
          <select id="f-sdr-mode" onchange="onSdrModeChange()">
            <option value="single">1本運用 (single)</option>
            <option value="dual">2本・APRS &amp; D-PRS 同時運用 (dual)</option>
          </select>
          <span class="hint" id="sdr-mode-hint">2本接続すると同時常時運用を選べます</span>
        </div>
        <div class="field">
          <label for="f-switch-sched">自動切替 / 固定モード（1本運用時）</label>
          <select id="f-switch-sched">
            <option value="15m">15分ごとに自動切替（APRS ↔ D-PRS）</option>
            <option value="30m">30分ごとに自動切替（APRS ↔ D-PRS）</option>
            <option value="60m">60分ごとに自動切替（偶数時 APRS / 奇数時 D-PRS）</option>
            <option value="aprs_only">APRS に固定（切替なし）</option>
            <option value="dprs_only">D-PRS に固定（切替なし）</option>
          </select>
          <span class="hint" id="f-switch-sched-hint">2本同時運用 (dual) 時は常時両方稼働します</span>
        </div>
        <div class="field">
          <label for="f-aprs-dev">APRS 担当デバイス (Index / Serial)</label>
          <input id="f-aprs-dev" required placeholder="0" oninput="refreshFormGainSelects(false)">
          <span class="hint">例: 0 または シリアル番号</span>
        </div>
        <div class="field">
          <label for="f-dprs-dev">D-PRS 担当デバイス (Index / Serial)</label>
          <input id="f-dprs-dev" required placeholder="0 (2本時は 1)" oninput="refreshFormGainSelects(false)">
          <span class="hint">dual時は APRS と別デバイスを指定</span>
        </div>

        <div class="field">
          <label for="f-aprs-gain">APRS SDR ゲイン</label>
          <select id="f-aprs-gain" required></select>
          <span class="hint" id="f-aprs-gain-hint">接続SDRの対応ゲイン一覧から選択</span>
        </div>
        <div class="field">
          <label for="f-dprs-gain">D-PRS SDR ゲイン</label>
          <select id="f-dprs-gain" required></select>
          <span class="hint" id="f-dprs-gain-hint">接続SDRの対応ゲイン一覧から選択</span>
        </div>
        <div class="field">
          <label for="f-aprs-ppm">APRS PPM 補正</label>
          <input id="f-aprs-ppm" type="number" step="1" min="-200" max="200" required>
        </div>
        <div class="field">
          <label for="f-dprs-ppm">D-PRS PPM 補正</label>
          <input id="f-dprs-ppm" type="number" step="1" min="-200" max="200" required>
        </div>

        <div class="section-sep">2. コールサイン・APRS-IS 接続先・周波数</div>
        <div class="field">
          <label for="f-aprs-call">APRS コールサイン</label>
          <input id="f-aprs-call" required placeholder="N0CALL-10">
        </div>
        <div class="field">
          <label for="f-dprs-call">D-PRS コールサイン</label>
          <input id="f-dprs-call" required placeholder="N0CALL-I">
        </div>
        <div class="field">
          <label for="f-passcode">APRS-IS パスコード（キー）</label>
          <input id="f-passcode" type="password" autocomplete="new-password" placeholder="変更時のみ入力（空欄で維持）">
          <span class="hint" id="passcode-hint">設定済み（変更時のみ入力）</span>
        </div>

        <div class="field">
          <label for="f-server">APRS-IS 接続先サーバ</label>
          <input id="f-server" required placeholder="asia.aprs2.net">
        </div>
        <div class="field">
          <label for="f-port">APRS-IS ポート</label>
          <input id="f-port" type="number" min="1" max="65535" required placeholder="14580">
        </div>
        <div class="field">
          <label for="f-timesync">起動時の時計校正待機</label>
          <select id="f-timesync">
            <option value="yes">有効（NTP同期後に起動）</option>
            <option value="no">無効（同期を待たずに起動）</option>
          </select>
        </div>

        <div class="field">
          <label for="f-aprs-freq">APRS 周波数</label>
          <input id="f-aprs-freq" required placeholder="144.64M">
        </div>
        <div class="field">
          <label for="f-aprs-baud">APRS ボーレート</label>
          <select id="f-aprs-baud">
            <option value="9600">9600 bps (144.64MHz)</option>
            <option value="1200">1200 bps (144.66MHz)</option>
          </select>
        </div>
        <div class="field">
          <label for="f-dprs-freq">D-PRS 周波数</label>
          <input id="f-dprs-freq" required placeholder="438.01M">
        </div>

        <div class="section-sep">3. 現在地・ビーコンコメント</div>
        <div class="field full">
          <label for="f-gmaps">Googleマップ座標をそのまま貼り付け（自動分割）</label>
          <input id="f-gmaps" placeholder="例: 35.681236, 139.767125（貼り付けると下の緯度・経度に自動入力）" oninput="parseGoogleMapsInput()">
        </div>
        <div class="field">
          <label for="f-lat">現在地 緯度（WGS84 十進度）</label>
          <input id="f-lat" type="number" step="0.000001" min="-90" max="90" required oninput="updateAprsPreview()">
        </div>
        <div class="field">
          <label for="f-lon">現在地 経度（WGS84 十進度）</label>
          <input id="f-lon" type="number" step="0.000001" min="-180" max="180" required oninput="updateAprsPreview()">
        </div>
        <div class="field">
          <label>APRS / D-PRS 変換プレビュー</label>
          <div id="aprs-coord-preview" class="aprs-preview">--</div>
        </div>

        <div class="field full">
          <label for="f-aprs-comment">APRS ビーコンコメント</label>
          <input id="f-aprs-comment" maxlength="80">
        </div>
        <div class="field full">
          <label for="f-dprs-comment">D-PRS ビーコンコメント</label>
          <input id="f-dprs-comment" maxlength="80">
        </div>
      </div>

      <div class="btn-row" style="margin-top: 14px;">
        <button type="submit" class="save" id="btn-save-cfg">💾 設定を保存して即時反映</button>
        <span class="hint" style="align-self:center;">保存すると /etc/sdr-station/config.env と排他制御を更新し、iGate を自動再起動します。</span>
      </div>
    </form>
  </div>

  <div class="card">
    <h2>電源管理（Raspberry Pi 本体）</h2>
    <div style="font-size:0.9rem; color:var(--muted); margin-bottom:10px;">
      SDカード保護のため、電源ケーブルを抜く前に必ず「安全な電源オフ」を実行してください。
    </div>
    <div class="btn-row">
      <button class="warn" onclick="confirmPower('reboot')">🔄 再起動 (Reboot)</button>
      <button class="danger" onclick="confirmPower('shutdown')">⏻ 安全な電源オフ (Shutdown)</button>
    </div>
  </div>
</div>

<div id="modal-bg" class="modal-bg">
  <div class="modal">
    <h3 id="modal-title">確認</h3>
    <p id="modal-desc"></p>
    <div class="btn-row">
      <button onclick="closeModal()">キャンセル</button>
      <button id="modal-ok" class="danger" onclick="executePower()">実行する</button>
    </div>
  </div>
</div>

<div id="wizard-bg" class="modal-bg">
  <div class="modal wizard-modal">
    <h3 id="wiz-title">🪄 対話型セットアップウィザード</h3>
    <p id="wiz-subtitle" style="margin-bottom:12px;">案内に沿って局情報・パスコード・設置場所・SDR構成を入力すると、設定を保存して運用を開始します。</p>
    <div class="wiz-steps">
      <div class="wiz-step-dot active" id="wdot-1">1. 局情報・キー</div>
      <div class="wiz-step-dot" id="wdot-2">2. 現在地</div>
      <div class="wiz-step-dot" id="wdot-3">3. 周波数・SDR</div>
      <div class="wiz-step-dot" id="wdot-4">4. 確認・開始</div>
    </div>

    <div class="wiz-pane active" id="wpane-1">
      <div class="form-grid">
        <div class="field">
          <label for="w-aprs-call">APRS コールサイン *</label>
          <input id="w-aprs-call" placeholder="例: JA1XXX-10">
          <span class="hint">Rx-only iGate は -10 等が一般的です</span>
        </div>
        <div class="field">
          <label for="w-dprs-call">D-PRS コールサイン *</label>
          <input id="w-dprs-call" placeholder="例: JA1XXX-I">
          <span class="hint">D-PRS ゲートウェイは -I 等（APRSと別SSID）</span>
        </div>
        <div class="field full">
          <label for="w-passcode">APRS-IS パスコード（キー） *</label>
          <div style="display:flex; gap:6px;">
            <input id="w-passcode" type="password" autocomplete="new-password" placeholder="5桁の数字（変更時・初回設定時は必須）">
            <button type="button" class="xs" onclick="toggleWizPass()" id="w-pass-toggle">表示</button>
          </div>
          <span class="hint" id="w-pass-hint">※ 秘密情報のため /etc/sdr-station/config.env のみに保存され、Git リポジトリには含まれません。</span>
        </div>
        <div class="field">
          <label for="w-server">APRS-IS 接続先サーバ</label>
          <input id="w-server" placeholder="asia.aprs2.net">
        </div>
        <div class="field">
          <label for="w-port">APRS-IS ポート</label>
          <input id="w-port" type="number" min="1" max="65535" placeholder="14580">
        </div>
      </div>
    </div>

    <div class="wiz-pane" id="wpane-2">
      <div class="form-grid">
        <div class="field full">
          <label for="w-gmaps">Googleマップの座標をそのまま貼り付け</label>
          <input id="w-gmaps" placeholder="例: 35.681236, 139.767125" oninput="parseWizGoogleMaps()">
          <span class="hint">Googleマップ上で右クリック → 座標をクリックしてコピーした値をそのまま貼れます。</span>
        </div>
        <div class="field">
          <label for="w-lat">緯度（WGS84 十進度） *</label>
          <input id="w-lat" type="number" step="0.000001" min="-90" max="90" oninput="updateWizPreview()">
        </div>
        <div class="field">
          <label for="w-lon">経度（WGS84 十進度） *</label>
          <input id="w-lon" type="number" step="0.000001" min="-180" max="180" oninput="updateWizPreview()">
        </div>
        <div class="field full">
          <label>APRS / D-PRS 送信座標プレビュー（自動変換）</label>
          <div id="w-coord-preview" class="aprs-preview">--</div>
        </div>
      </div>
    </div>

    <div class="wiz-pane" id="wpane-3">
      <div class="form-grid">
        <div class="field full">
          <label>APRS 周波数プリセット（日本）</label>
          <div class="btn-row" style="margin-top:0;">
            <button type="button" class="xs primary-aprs" onclick="applyWizAprsPreset('144.64M','9600')">144.64MHz / 9600bps</button>
            <button type="button" class="xs primary-aprs" onclick="applyWizAprsPreset('144.66M','1200')">144.66MHz / 1200bps</button>
          </div>
        </div>
        <div class="field">
          <label for="w-aprs-freq">APRS 周波数</label>
          <input id="w-aprs-freq" placeholder="144.64M">
        </div>
        <div class="field">
          <label for="w-aprs-baud">APRS ボーレート</label>
          <select id="w-aprs-baud">
            <option value="9600">9600 bps</option>
            <option value="1200">1200 bps</option>
          </select>
        </div>
        <div class="field">
          <label for="w-dprs-freq">D-PRS 周波数</label>
          <input id="w-dprs-freq" placeholder="438.01M">
        </div>
        <div class="field">
          <label for="w-sdr-mode">RTL-SDR 運用モード</label>
          <select id="w-sdr-mode" onchange="onWizModeChange()">
            <option value="single">1本運用 (single)</option>
            <option value="dual">2本・同時常時運用 (dual)</option>
          </select>
          <span class="hint" id="w-sdr-detected">検出中...</span>
        </div>
        <div class="field">
          <label for="w-switch-sched">自動切替 / 固定モード</label>
          <select id="w-switch-sched">
            <option value="15m">15分ごとに自動切替</option>
            <option value="30m">30分ごとに自動切替</option>
            <option value="60m">60分ごとに自動切替</option>
            <option value="aprs_only">APRS に固定</option>
            <option value="dprs_only">D-PRS に固定</option>
          </select>
        </div>
        <div class="field">
          <label for="w-aprs-dev">APRS 担当デバイス</label>
          <input id="w-aprs-dev" placeholder="0" oninput="refreshWizGainSelects(true)">
        </div>
        <div class="field">
          <label for="w-dprs-dev">D-PRS 担当デバイス</label>
          <input id="w-dprs-dev" placeholder="0" oninput="refreshWizGainSelects(true)">
        </div>
        <div class="field">
          <label for="w-aprs-gain">APRS ゲイン</label>
          <select id="w-aprs-gain"></select>
          <span class="hint" id="w-aprs-gain-hint">初期値: チューナー最大値</span>
        </div>
        <div class="field">
          <label for="w-dprs-gain">D-PRS ゲイン</label>
          <select id="w-dprs-gain"></select>
          <span class="hint" id="w-dprs-gain-hint">初期値: チューナー最大値</span>
        </div>
      </div>
    </div>

    <div class="wiz-pane" id="wpane-4">
      <div class="kv"><span>APRS コールサイン</span><span id="wc-aprs-call">--</span></div>
      <div class="kv"><span>D-PRS コールサイン</span><span id="wc-dprs-call">--</span></div>
      <div class="kv"><span>APRS-IS パスコード</span><span id="wc-passcode">--</span></div>
      <div class="kv"><span>APRS-IS 接続先</span><span id="wc-server">--</span></div>
      <div class="kv"><span>設置場所（変換後）</span><span id="wc-loc">--</span></div>
      <div class="kv"><span>APRS 受信設定</span><span id="wc-aprs-rf">--</span></div>
      <div class="kv"><span>D-PRS 受信設定</span><span id="wc-dprs-rf">--</span></div>
      <div class="kv"><span>RTL-SDR 運用モード</span><span id="wc-sdr">--</span></div>
    </div>

    <div id="wiz-err" class="wiz-err"></div>

    <div class="btn-row" style="justify-content: space-between; margin-top: 16px;">
      <button type="button" onclick="closeWizard()" id="wiz-cancel">閉じる</button>
      <div style="display:flex; gap:8px;">
        <button type="button" onclick="wizPrev()" id="wiz-prev" style="display:none;">← 戻る</button>
        <button type="button" class="primary-aprs" onclick="wizNext()" id="wiz-next">次へ →</button>
        <button type="button" class="save" onclick="wizSubmit()" id="wiz-save" style="display:none;">💾 保存して運用を開始</button>
      </div>
    </div>
  </div>
</div>

<script>
let currentLogUnit = 'aprs';
let logUnitInitialized = false;
let formInitialized = false;
let latestConfig = {};
let latestDevices = [];
let latestHeard = null;
let heardTypeFilter = 'all';
let pendingPowerAction = null;
let wizardStep = 1;
let wizardAutoOpened = false;
let needsSetupFlag = false;

const SCHED_LABELS = {
  '15m': '15分自動切替',
  '30m': '30分自動切替',
  '60m': '60分自動切替',
  'aprs_only': 'APRS 固定',
  'dprs_only': 'D-PRS 固定',
};

function fmtGain(v) {
  if (!v) return '-';
  return String(v).toLowerCase() === 'auto' ? '自動 (AGC)' : `${v} dB`;
}

function findDeviceBySelector(sel) {
  const s = String(sel ?? '').trim();
  if (!latestDevices.length) return null;
  if (/^\d+$/.test(s)) {
    const idx = parseInt(s, 10);
    const byIdx = latestDevices.find(d => d.index === idx);
    if (byIdx) return byIdx;
  }
  const bySerial = latestDevices.find(d => d.serial && (d.serial === s || d.serial.endsWith(s)));
  return bySerial || latestDevices[0];
}

function populateGainSelect(selectEl, devSelector, desiredGain, hintEl, preferMaxIfMismatch = false) {
  const dev = findDeviceBySelector(devSelector);
  const gains = (dev && Array.isArray(dev.gains) && dev.gains.length > 0) ? dev.gains : [];
  const desired = String(desiredGain ?? '').trim();
  const desiredLower = desired.toLowerCase();
  const options = [];

  if (gains.length > 0) {
    // 降順（最大値 → 最小値）で並べ、末尾に 自動 (AGC) を追加
    const desc = [...gains].sort((a, b) => b - a);
    const maxVal = desc[0];
    desc.forEach((g, i) => {
      const valStr = String(g);
      const label = (i === 0) ? `${g.toFixed(1)} dB（最大・推奨）` : `${g.toFixed(1)} dB`;
      options.push({ value: valStr, label });
    });
    options.push({ value: 'auto', label: '自動 (AGC)' });

    let selected = String(maxVal);
    if (desiredLower === 'auto') {
      selected = 'auto';
    } else if (desired !== '' && !isNaN(parseFloat(desired))) {
      const num = parseFloat(desired);
      const exact = desc.find(g => Math.abs(g - num) < 0.05);
      if (exact !== undefined) {
        selected = String(exact);
      } else if (!preferMaxIfMismatch) {
        options.unshift({ value: desired, label: `${desired} dB（現在設定値・要見直し）` });
        selected = desired;
      }
    }

    selectEl.innerHTML = options.map(o => `<option value="${escHtml(o.value)}">${escHtml(o.label)}</option>`).join('');
    selectEl.value = selected;
    if (hintEl) {
      hintEl.textContent = `${dev.tuner || 'RTL-SDR'}: ${dev.min_gain}〜${dev.max_gain} dB（${gains.length}段階）`;
    }
  } else {
    // キャッシュ未取得時のフォールバック（現在値 + 汎用候補 + 自動AGC）
    const fallbackVals = ['49.6', '44.5', '42.1', '40.2', '36.4', '29.7', '19.7', '18.6', '17.9', '7.1'];
    if (desired && desiredLower !== 'auto' && !fallbackVals.includes(desired)) {
      fallbackVals.unshift(desired);
    }
    const opts = fallbackVals.map(v => ({ value: v, label: `${v} dB` }));
    opts.push({ value: 'auto', label: '自動 (AGC)' });
    selectEl.innerHTML = opts.map(o => `<option value="${escHtml(o.value)}">${escHtml(o.label)}</option>`).join('');
    selectEl.value = (desiredLower === 'auto') ? 'auto' : (desired || '19.7');
    if (hintEl) {
      hintEl.textContent = '※ 次回切替・再起動・再スキャンで接続SDR固有のゲイン一覧が自動反映されます';
    }
  }
}

function refreshFormGainSelects(preferMaxIfMismatch = false) {
  const aprsSel = document.getElementById('f-aprs-gain');
  const dprsSel = document.getElementById('f-dprs-gain');
  const curAprs = aprsSel.value || (latestConfig.APRS_GAIN || '');
  const curDprs = dprsSel.value || (latestConfig.DPRS_GAIN || '');
  populateGainSelect(aprsSel, document.getElementById('f-aprs-dev').value, curAprs, document.getElementById('f-aprs-gain-hint'), preferMaxIfMismatch);
  populateGainSelect(dprsSel, document.getElementById('f-dprs-dev').value, curDprs, document.getElementById('f-dprs-gain-hint'), preferMaxIfMismatch);
}

function refreshWizGainSelects(preferMaxIfMismatch = false) {
  const aprsSel = document.getElementById('w-aprs-gain');
  const dprsSel = document.getElementById('w-dprs-gain');
  const curAprs = aprsSel.value || '';
  const curDprs = dprsSel.value || '';
  populateGainSelect(aprsSel, document.getElementById('w-aprs-dev').value, curAprs, document.getElementById('w-aprs-gain-hint'), preferMaxIfMismatch);
  populateGainSelect(dprsSel, document.getElementById('w-dprs-dev').value, curDprs, document.getElementById('w-dprs-gain-hint'), preferMaxIfMismatch);
}

async function rescanSdr() {
  const btn = document.getElementById('btn-probe-sdr');
  btn.disabled = true;
  showNotice('空いている RTL-SDR デバイスのチューナー・対応ゲインを再スキャンしています...');
  try {
    const r = await fetch('/api/probe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'SDR-WebUI' },
      body: JSON.stringify({}),
    });
    const d = await r.json();
    if (r.ok && d.ok) {
      latestDevices = d.sdr_devices || [];
      renderSdrDevices(latestDevices);
      refreshFormGainSelects(false);
      showNotice(d.message || '再スキャンが完了しました', 'ok');
    } else {
      showNotice(d.error || '再スキャンに失敗しました', 'err');
    }
  } catch (e) {
    showNotice('再スキャンリクエストに失敗しました', 'err');
  } finally {
    btn.disabled = false;
  }
}

function openWizard(isAuto = false) {
  const c = latestConfig || {};
  wizardStep = 1;
  document.getElementById('w-aprs-call').value = (c.APRS_CALLSIGN && !c.APRS_CALLSIGN.startsWith('N0CALL')) ? c.APRS_CALLSIGN : '';
  document.getElementById('w-dprs-call').value = (c.DPRS_CALLSIGN && !c.DPRS_CALLSIGN.startsWith('N0CALL')) ? c.DPRS_CALLSIGN : '';
  document.getElementById('w-passcode').value = '';
  document.getElementById('w-passcode').type = 'password';
  document.getElementById('w-pass-toggle').textContent = '表示';
  document.getElementById('w-pass-hint').textContent = needsSetupFlag
    ? '初回セットアップのため APRS-IS パスコードの入力が必須です（/etc/sdr-station/config.env のみに保存）。'
    : '空欄のまま進むと現在のパスコードを維持します。変更したい場合のみ入力してください。';
  document.getElementById('w-server').value = c.APRS_SERVER || 'asia.aprs2.net';
  document.getElementById('w-port').value = c.APRS_PORT || '14580';
  document.getElementById('w-gmaps').value = '';
  document.getElementById('w-lat').value = c.STATION_LAT || '35.681236';
  document.getElementById('w-lon').value = c.STATION_LON || '139.767125';
  updateWizPreview();
  document.getElementById('w-aprs-freq').value = c.APRS_FREQ || '144.64M';
  document.getElementById('w-aprs-baud').value = c.APRS_BAUD || '9600';
  document.getElementById('w-dprs-freq').value = c.DPRS_FREQ || '438.01M';
  const defMode = (latestDevices.length >= 2 && c.SDR_MODE === 'dual') ? 'dual' : 'single';
  document.getElementById('w-sdr-mode').value = defMode;
  document.getElementById('w-switch-sched').value = c.SWITCH_SCHEDULE || '15m';
  document.getElementById('w-switch-sched').disabled = (defMode === 'dual');
  document.getElementById('w-aprs-dev').value = c.APRS_SDR_DEVICE || '0';
  document.getElementById('w-dprs-dev').value = c.DPRS_SDR_DEVICE || (defMode === 'dual' ? '1' : '0');
  // 初回未設定時はチューナー最大値を初期選択、設定済み時は現在値を維持
  populateGainSelect(
    document.getElementById('w-aprs-gain'),
    document.getElementById('w-aprs-dev').value,
    needsSetupFlag ? '' : (c.APRS_GAIN || ''),
    document.getElementById('w-aprs-gain-hint'),
    true
  );
  populateGainSelect(
    document.getElementById('w-dprs-gain'),
    document.getElementById('w-dprs-dev').value,
    needsSetupFlag ? '' : (c.DPRS_GAIN || ''),
    document.getElementById('w-dprs-gain-hint'),
    true
  );
  document.getElementById('w-sdr-detected').textContent = `現在検出中の RTL-SDR: ${latestDevices.length}本`;
  document.getElementById('wiz-title').textContent = isAuto ? '🚀 初回セットアップウィザード' : '🪄 対話型セットアップウィザード';
  showWizErr('');
  renderWizardStep();
  document.getElementById('wizard-bg').classList.add('show');
}

function closeWizard() {
  document.getElementById('wizard-bg').classList.remove('show');
}

function showWizErr(msg) {
  const el = document.getElementById('wiz-err');
  if (!msg) { el.classList.remove('show'); el.textContent = ''; return; }
  el.textContent = msg;
  el.classList.add('show');
}

function toggleWizPass() {
  const inp = document.getElementById('w-passcode');
  const btn = document.getElementById('w-pass-toggle');
  if (inp.type === 'password') { inp.type = 'text'; btn.textContent = '隠す'; }
  else { inp.type = 'password'; btn.textContent = '表示'; }
}

function parseWizGoogleMaps() {
  const raw = document.getElementById('w-gmaps').value.trim();
  const m = raw.match(/(-?\d+(?:\.\d+)?)\s*[,、\s]+\s*(-?\d+(?:\.\d+)?)/);
  if (m) {
    document.getElementById('w-lat').value = m[1];
    document.getElementById('w-lon').value = m[2];
    updateWizPreview();
  }
}

function updateWizPreview() {
  const lat = parseFloat(document.getElementById('w-lat').value);
  const lon = parseFloat(document.getElementById('w-lon').value);
  document.getElementById('w-coord-preview').textContent =
    (isNaN(lat) || isNaN(lon)) ? '--' : `${toAprsLat(lat)} / ${toAprsLon(lon)}`;
}

function applyWizAprsPreset(freq, baud) {
  document.getElementById('w-aprs-freq').value = freq;
  document.getElementById('w-aprs-baud').value = baud;
}

function onWizModeChange() {
  const m = document.getElementById('w-sdr-mode').value;
  document.getElementById('w-switch-sched').disabled = (m === 'dual');
  if (m === 'dual' && document.getElementById('w-aprs-dev').value === document.getElementById('w-dprs-dev').value) {
    document.getElementById('w-dprs-dev').value = (document.getElementById('w-aprs-dev').value === '0') ? '1' : '0';
  }
  refreshWizGainSelects(true);
}

function renderWizardStep() {
  for (let i = 1; i <= 4; i++) {
    document.getElementById(`wpane-${i}`).classList.toggle('active', i === wizardStep);
    const dot = document.getElementById(`wdot-${i}`);
    dot.className = 'wiz-step-dot' + (i === wizardStep ? ' active' : (i < wizardStep ? ' done' : ''));
  }
  document.getElementById('wiz-prev').style.display = wizardStep > 1 ? '' : 'none';
  document.getElementById('wiz-next').style.display = wizardStep < 4 ? '' : 'none';
  document.getElementById('wiz-save').style.display = wizardStep === 4 ? '' : 'none';

  if (wizardStep === 4) {
    const lat = parseFloat(document.getElementById('w-lat').value);
    const lon = parseFloat(document.getElementById('w-lon').value);
    const pass = document.getElementById('w-passcode').value.trim();
    document.getElementById('wc-aprs-call').textContent = document.getElementById('w-aprs-call').value.trim().toUpperCase();
    document.getElementById('wc-dprs-call').textContent = document.getElementById('w-dprs-call').value.trim().toUpperCase();
    document.getElementById('wc-passcode').textContent = pass ? '新しいキーを設定（非表示）' : '現在のキーを維持';
    document.getElementById('wc-server').textContent = `${document.getElementById('w-server').value.trim()}:${document.getElementById('w-port').value.trim()}`;
    document.getElementById('wc-loc').textContent = `${lat}, ${lon} (${toAprsLat(lat)} / ${toAprsLon(lon)})`;
    document.getElementById('wc-aprs-rf').textContent = `${document.getElementById('w-aprs-freq').value.trim()} / ${document.getElementById('w-aprs-baud').value}bps / Gain ${fmtGain(document.getElementById('w-aprs-gain').value)}`;
    document.getElementById('wc-dprs-rf').textContent = `${document.getElementById('w-dprs-freq').value.trim()} / Gain ${fmtGain(document.getElementById('w-dprs-gain').value)}`;
    const sm = document.getElementById('w-sdr-mode').value;
    const sc = document.getElementById('w-switch-sched').value;
    const smText = (sm === 'dual') ? '2本同時運用 (dual)' : `1本・${SCHED_LABELS[sc] || sc}`;
    document.getElementById('wc-sdr').textContent = `${smText} (APRS: dev ${document.getElementById('w-aprs-dev').value.trim()} / D-PRS: dev ${document.getElementById('w-dprs-dev').value.trim()})`;
  }
}

function validateWizStep(step) {
  const callRe = /^[A-Za-z0-9]{3,7}(-[A-Za-z0-9]{1,2})?$/;
  if (step === 1) {
    const ac = document.getElementById('w-aprs-call').value.trim().toUpperCase();
    const dc = document.getElementById('w-dprs-call').value.trim().toUpperCase();
    const pc = document.getElementById('w-passcode').value.trim();
    if (!callRe.test(ac) || ac.startsWith('N0CALL')) return 'APRS コールサインに有効なご自身のコールサインを入力してください。';
    if (!callRe.test(dc) || dc.startsWith('N0CALL')) return 'D-PRS コールサインに有効なご自身のコールサインを入力してください。';
    if (needsSetupFlag && (!pc || pc === '00000')) return '初回セットアップのため、有効な APRS-IS パスコードを入力してください。';
    if (pc && (!/^(-1|[0-9]{1,6})$/.test(pc) || pc === '00000')) return 'APRS-IS パスコードは 1〜6桁の数字（00000以外）で入力してください。';
  } else if (step === 2) {
    const lat = parseFloat(document.getElementById('w-lat').value);
    const lon = parseFloat(document.getElementById('w-lon').value);
    if (isNaN(lat) || lat < -90 || lat > 90 || isNaN(lon) || lon < -180 || lon > 180) {
      return '有効な緯度（-90〜90）と経度（-180〜180）を入力してください。';
    }
  } else if (step === 3) {
    const sm = document.getElementById('w-sdr-mode').value;
    const ad = document.getElementById('w-aprs-dev').value.trim();
    const dd = document.getElementById('w-dprs-dev').value.trim();
    if (sm === 'dual' && latestDevices.length < 2) return `2本同時運用 (dual) には RTL-SDR が2本必要です（現在 ${latestDevices.length} 本検出）。`;
    if (sm === 'dual' && ad === dd) return '2本同時運用では APRS と D-PRS に異なるデバイスを指定してください。';
  }
  return '';
}

function wizNext() {
  const err = validateWizStep(wizardStep);
  if (err) { showWizErr(err); return; }
  showWizErr('');
  wizardStep = Math.min(4, wizardStep + 1);
  renderWizardStep();
}

function wizPrev() {
  showWizErr('');
  wizardStep = Math.max(1, wizardStep - 1);
  renderWizardStep();
}

async function wizSubmit() {
  const btn = document.getElementById('wiz-save');
  btn.disabled = true;
  showWizErr('');
  const c = latestConfig || {};
  const af = document.getElementById('w-aprs-freq').value.trim();
  const ab = document.getElementById('w-aprs-baud').value;
  const df = document.getElementById('w-dprs-freq').value.trim();
  const payload = {
    APRS_CALLSIGN: document.getElementById('w-aprs-call').value.trim(),
    DPRS_CALLSIGN: document.getElementById('w-dprs-call').value.trim(),
    APRS_PASSCODE: document.getElementById('w-passcode').value.trim(),
    APRS_SERVER: document.getElementById('w-server').value.trim(),
    APRS_PORT: document.getElementById('w-port').value.trim(),
    STATION_LAT: document.getElementById('w-lat').value.trim(),
    STATION_LON: document.getElementById('w-lon').value.trim(),
    APRS_FREQ: af,
    APRS_BAUD: ab,
    DPRS_FREQ: df,
    SDR_MODE: document.getElementById('w-sdr-mode').value,
    SWITCH_SCHEDULE: document.getElementById('w-switch-sched').value,
    APRS_SDR_DEVICE: document.getElementById('w-aprs-dev').value.trim(),
    DPRS_SDR_DEVICE: document.getElementById('w-dprs-dev').value.trim(),
    APRS_GAIN: document.getElementById('w-aprs-gain').value.trim(),
    DPRS_GAIN: document.getElementById('w-dprs-gain').value.trim(),
    APRS_PPM_ERROR: c.APRS_PPM_ERROR || '0',
    DPRS_PPM_ERROR: c.DPRS_PPM_ERROR || '0',
    REQUIRE_TIME_SYNC: c.REQUIRE_TIME_SYNC || 'yes',
    APRS_COMMENT: c.APRS_COMMENT || `Rx-only iGate ${af.replace(/M$/i,'')}/${ab}bps (SDR-Pi)`,
    DPRS_COMMENT: c.DPRS_COMMENT || `Rx-only D-PRS ${df.replace(/M$/i,'')}/DV-Simplex (SDR-Pi)`,
  };
  try {
    const r = await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'SDR-WebUI' },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (r.ok && d.ok) {
      closeWizard();
      needsSetupFlag = false;
      formInitialized = false;
      showNotice(d.message, 'ok');
      setTimeout(() => refreshAll(), 4500);
    } else {
      showWizErr(d.error || '設定の保存に失敗しました');
    }
  } catch (e) {
    showWizErr('保存リクエストに失敗しました');
  } finally {
    btn.disabled = false;
  }
}

function escHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function fmtAgo(sec) {
  if (sec === null || sec === undefined) return '';
  if (sec < 60) return `${sec}秒前`;
  if (sec < 3600) return `${Math.floor(sec / 60)}分前`;
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return h < 24 ? `${h}時間${m}分前` : `${Math.floor(h / 24)}日前`;
}

function setHeardType(t) {
  heardTypeFilter = t;
  document.querySelectorAll('.tab[data-htype]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.htype === t);
  });
  fetchHeard();
}

async function fetchHeard() {
  try {
    const hours = document.getElementById('heard-hours').value || '24';
    const r = await fetch(`/api/heard?hours=${encodeURIComponent(hours)}&type=${encodeURIComponent(heardTypeFilter)}`, { cache: 'no-store' });
    latestHeard = await r.json();
    renderHeard();
  } catch (e) {}
}

function renderHeard() {
  if (!latestHeard) return;
  const view = document.getElementById('heard-view').value;
  const sum = latestHeard.summary || {};
  document.getElementById('heard-summary').textContent =
    `計 ${sum.total_stations || 0}局（APRS: ${sum.aprs_stations || 0} / D-PRS: ${sum.dprs_stations || 0}）・${sum.total_packets || 0}パケット`;

  const thCount = document.getElementById('th-count');
  thCount.style.display = (view === 'stations') ? '' : 'none';

  const rows = (view === 'stations') ? (latestHeard.stations || []) : (latestHeard.packets || []);
  const tbody = document.getElementById('heard-tbody');
  if (!rows.length) {
    const cols = (view === 'stations') ? 6 : 5;
    tbody.innerHTML = `<tr><td colspan="${cols}" class="hint" style="text-align:center; padding:18px;">この期間に受信した局はまだありません</td></tr>`;
    return;
  }

  tbody.innerHTML = rows.map(item => {
    const kind = item.kind || 'APRS';
    const call = item.callsign || '';
    const timeStr = (view === 'stations') ? item.last_time : item.time_str;
    const ago = fmtAgo(item.ago_sec);
    const dist = (item.dist_km !== null && item.dist_km !== undefined)
      ? `${item.dist_km} km <span class="sub-meta">(${escHtml(item.bearing || '')})</span>`
      : '<span class="sub-meta">-</span>';
    const countCell = (view === 'stations') ? `<td style="white-space:nowrap;">${item.count}回</td>` : '';
    const detail = `${item.path ? '[' + item.path + '] ' : ''}${item.payload || ''}`;
    return `
      <tr>
        <td><span class="kind-badge kind-${escHtml(kind)}">${escHtml(kind)}</span></td>
        <td style="white-space:nowrap;">
          <a class="call-link" href="https://aprs.fi/info/a/${encodeURIComponent(call)}" target="_blank" rel="noopener">${escHtml(call)}</a>
        </td>
        <td style="white-space:nowrap;">${escHtml(timeStr)} <span class="sub-meta">(${escHtml(ago)})</span></td>
        ${countCell}
        <td style="white-space:nowrap;">${dist}</td>
        <td class="mono-cell" title="${escHtml(detail)}">${escHtml(detail)}</td>
      </tr>
    `;
  }).join('');
}

function fmtLeft(sec) {
  if (sec === null || sec === undefined) return '--';
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}分 ${String(s).padStart(2, '0')}秒後`;
}

function showNotice(msg, kind = '') {
  const el = document.getElementById('notice');
  if (!msg) { el.className = 'banner'; return; }
  el.textContent = msg;
  el.className = 'banner show' + (kind ? ' ' + kind : '');
}

function toAprsLat(v) {
  if (isNaN(v)) return '--';
  const hemi = v >= 0 ? 'N' : 'S';
  const a = Math.abs(v);
  const d = Math.floor(a);
  const m = ((a - d) * 60).toFixed(2).padStart(5, '0');
  return `${String(d).padStart(2, '0')}${m}${hemi}`;
}
function toAprsLon(v) {
  if (isNaN(v)) return '--';
  const hemi = v >= 0 ? 'E' : 'W';
  const a = Math.abs(v);
  const d = Math.floor(a);
  const m = ((a - d) * 60).toFixed(2).padStart(5, '0');
  return `${String(d).padStart(3, '0')}${m}${hemi}`;
}
function updateAprsPreview() {
  const lat = parseFloat(document.getElementById('f-lat').value);
  const lon = parseFloat(document.getElementById('f-lon').value);
  document.getElementById('aprs-coord-preview').textContent =
    (isNaN(lat) || isNaN(lon)) ? '--' : `${toAprsLat(lat)} / ${toAprsLon(lon)}`;
}
function parseGoogleMapsInput() {
  const raw = document.getElementById('f-gmaps').value.trim();
  const m = raw.match(/(-?\d+(?:\.\d+)?)\s*[,、\s]+\s*(-?\d+(?:\.\d+)?)/);
  if (m) {
    document.getElementById('f-lat').value = m[1];
    document.getElementById('f-lon').value = m[2];
    updateAprsPreview();
  }
}

function onSdrModeChange() {
  const mode = document.getElementById('f-sdr-mode').value;
  document.getElementById('f-switch-sched').disabled = (mode === 'dual');
  const aprsDev = document.getElementById('f-aprs-dev');
  const dprsDev = document.getElementById('f-dprs-dev');
  if (mode === 'dual' && aprsDev.value === dprsDev.value) {
    dprsDev.value = (aprsDev.value === '0') ? '1' : '0';
  } else if (mode === 'single' && latestDevices.length < 2) {
    aprsDev.value = '0';
    dprsDev.value = '0';
  }
  refreshFormGainSelects(true);
}

function assignDevice(role, value) {
  const id = role === 'aprs' ? 'f-aprs-dev' : 'f-dprs-dev';
  document.getElementById(id).value = value;
  refreshFormGainSelects(true);
  showNotice(`${role.toUpperCase()} 担当デバイス入力欄に「${value}」をセットし、対応ゲイン一覧を更新しました（「設定を保存して即時反映」で適用されます）`, 'ok');
}

function renderSdrDevices(devs) {
  const box = document.getElementById('sdr-dev-list');
  const badge = document.getElementById('sdr-hint-badge');
  const pill = document.getElementById('sdr-count-pill');

  pill.textContent = `SDR: ${devs.length}本`;
  pill.className = 'pill ' + (devs.length >= 2 ? 'ok' : (devs.length === 1 ? 'aprs' : 'warn'));

  if (devs.length >= 2) {
    badge.textContent = '2本以上検出済み → 同時運用 (dual) が利用できます';
    badge.style.color = 'var(--ok)';
  } else if (devs.length === 1) {
    badge.textContent = '現在1本接続中（2本目を挿すと dual モードが利用可能になります）';
    badge.style.color = 'var(--muted)';
  } else {
    badge.textContent = 'RTL-SDR が検出されていません';
    badge.style.color = 'var(--danger)';
  }

  if (!devs.length) {
    box.innerHTML = '<div class="hint">USB に RTL-SDR ドングルが見つかりません。</div>';
    return;
  }

  // シリアル重複チェック
  const serialCounts = {};
  devs.forEach(d => { if (d.serial) serialCounts[d.serial] = (serialCounts[d.serial] || 0) + 1; });

  box.innerHTML = devs.map(d => {
    const dupSerial = d.serial && serialCounts[d.serial] > 1;
    const preferVal = (d.serial && !dupSerial) ? d.serial : String(d.index);
    const snLabel = d.serial ? `SN: ${d.serial}${dupSerial ? ' (重複あり→Index指定推奨)' : ''}` : 'SN: なし';
    const tunerInfo = d.tuner
      ? ` / ${escHtml(d.tuner)} (${d.min_gain}〜${d.max_gain} dB)`
      : ' / チューナー未取得（切替・再起動時に自動取得）';
    return `
      <div class="dev-item">
        <div>
          <strong>#${d.index}</strong> ${escHtml(d.manufacturer || 'Generic')} ${escHtml(d.product || 'RTL2832U')}
          <div class="dev-meta">USB ${escHtml(d.usb_path)} / ${escHtml(d.vid_pid)} / ${escHtml(snLabel)}${tunerInfo}</div>
        </div>
        <div class="btn-row" style="margin-top:0;">
          <button type="button" class="xs primary-aprs" onclick="assignDevice('aprs', '${escHtml(preferVal)}')">APRSに割当 (${escHtml(preferVal)})</button>
          <button type="button" class="xs primary-dprs" onclick="assignDevice('dprs', '${escHtml(preferVal)}')">D-PRSに割当 (${escHtml(preferVal)})</button>
        </div>
      </div>
    `;
  }).join('');
}

function loadConfigIntoForm(force = false) {
  if (!force && formInitialized) return;
  const c = latestConfig || {};
  if (!c.APRS_CALLSIGN) return;
  document.getElementById('f-sdr-mode').value = c.SDR_MODE || 'single';
  document.getElementById('f-switch-sched').value = c.SWITCH_SCHEDULE || '15m';
  document.getElementById('f-switch-sched').disabled = ((c.SDR_MODE || 'single') === 'dual');
  document.getElementById('f-aprs-dev').value = c.APRS_SDR_DEVICE || '0';
  document.getElementById('f-dprs-dev').value = c.DPRS_SDR_DEVICE || '0';
  populateGainSelect(
    document.getElementById('f-aprs-gain'),
    document.getElementById('f-aprs-dev').value,
    c.APRS_GAIN || '',
    document.getElementById('f-aprs-gain-hint'),
    false
  );
  populateGainSelect(
    document.getElementById('f-dprs-gain'),
    document.getElementById('f-dprs-dev').value,
    c.DPRS_GAIN || '',
    document.getElementById('f-dprs-gain-hint'),
    false
  );
  document.getElementById('f-aprs-ppm').value = c.APRS_PPM_ERROR || c.PPM_ERROR || '0';
  document.getElementById('f-dprs-ppm').value = c.DPRS_PPM_ERROR || c.PPM_ERROR || '0';

  document.getElementById('f-aprs-call').value = c.APRS_CALLSIGN || '';
  document.getElementById('f-dprs-call').value = c.DPRS_CALLSIGN || '';
  document.getElementById('f-passcode').value = '';
  document.getElementById('passcode-hint').textContent =
    c.PASSCODE_SET === 'yes' ? '設定済み（変更する場合のみ入力）' : '未設定（入力必須）';
  document.getElementById('f-server').value = c.APRS_SERVER || 'asia.aprs2.net';
  document.getElementById('f-port').value = c.APRS_PORT || '14580';
  document.getElementById('f-timesync').value = c.REQUIRE_TIME_SYNC || 'yes';
  document.getElementById('f-lat').value = c.STATION_LAT || '';
  document.getElementById('f-lon').value = c.STATION_LON || '';
  document.getElementById('f-gmaps').value = '';
  document.getElementById('f-aprs-freq').value = c.APRS_FREQ || '144.64M';
  document.getElementById('f-aprs-baud').value = c.APRS_BAUD || '9600';
  document.getElementById('f-dprs-freq').value = c.DPRS_FREQ || '438.01M';
  document.getElementById('f-aprs-comment').value = c.APRS_COMMENT || '';
  document.getElementById('f-dprs-comment').value = c.DPRS_COMMENT || '';
  updateAprsPreview();
  formInitialized = true;
}

async function saveConfig(ev) {
  ev.preventDefault();
  const btn = document.getElementById('btn-save-cfg');
  btn.disabled = true;
  const payload = {
    SDR_MODE: document.getElementById('f-sdr-mode').value,
    SWITCH_SCHEDULE: document.getElementById('f-switch-sched').value,
    APRS_SDR_DEVICE: document.getElementById('f-aprs-dev').value.trim(),
    DPRS_SDR_DEVICE: document.getElementById('f-dprs-dev').value.trim(),
    APRS_GAIN: document.getElementById('f-aprs-gain').value.trim(),
    DPRS_GAIN: document.getElementById('f-dprs-gain').value.trim(),
    APRS_PPM_ERROR: document.getElementById('f-aprs-ppm').value.trim(),
    DPRS_PPM_ERROR: document.getElementById('f-dprs-ppm').value.trim(),
    APRS_CALLSIGN: document.getElementById('f-aprs-call').value.trim(),
    DPRS_CALLSIGN: document.getElementById('f-dprs-call').value.trim(),
    APRS_PASSCODE: document.getElementById('f-passcode').value.trim(),
    APRS_SERVER: document.getElementById('f-server').value.trim(),
    APRS_PORT: document.getElementById('f-port').value.trim(),
    REQUIRE_TIME_SYNC: document.getElementById('f-timesync').value,
    STATION_LAT: document.getElementById('f-lat').value.trim(),
    STATION_LON: document.getElementById('f-lon').value.trim(),
    APRS_FREQ: document.getElementById('f-aprs-freq').value.trim(),
    APRS_BAUD: document.getElementById('f-aprs-baud').value,
    DPRS_FREQ: document.getElementById('f-dprs-freq').value.trim(),
    APRS_COMMENT: document.getElementById('f-aprs-comment').value.trim(),
    DPRS_COMMENT: document.getElementById('f-dprs-comment').value.trim(),
  };
  try {
    const r = await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'SDR-WebUI' },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (r.ok && d.ok) {
      showNotice(d.message, 'ok');
      document.getElementById('f-passcode').value = '';
      formInitialized = false;
      setTimeout(() => refreshAll(), 4500);
    } else {
      showNotice(d.error || '設定の保存に失敗しました', 'err');
    }
  } catch (e) {
    showNotice('設定の保存リクエストに失敗しました', 'err');
  } finally {
    btn.disabled = false;
  }
}

async function fetchStatus() {
  try {
    const r = await fetch('/api/status', { cache: 'no-store' });
    const d = await r.json();
    latestConfig = d.config || {};
    latestDevices = d.sdr_devices || [];
    needsSetupFlag = !!d.needs_setup;
    renderSdrDevices(latestDevices);
    loadConfigIntoForm(false);
    if (needsSetupFlag && !wizardAutoOpened) {
      wizardAutoOpened = true;
      openWizard(true);
    }

    document.getElementById('clock').textContent = d.now;

    const ntpPill = document.getElementById('ntp-pill');
    ntpPill.textContent = d.ntp_synced ? 'NTP: 同期済み' : 'NTP: 未同期';
    ntpPill.className = 'pill ' + (d.ntp_synced ? 'ok' : 'warn');

    const modePill = document.getElementById('mode-pill');
    const heroMode = document.getElementById('hero-mode');
    const heroSub = document.getElementById('hero-sub');
    const cfg = latestConfig;
    const isDualCfg = cfg.SDR_MODE === 'dual';
    const sched = cfg.SWITCH_SCHEDULE || '15m';

    document.getElementById('cfg-sdrmode').textContent = isDualCfg
      ? '2本同時運用 (dual)'
      : `1本・${SCHED_LABELS[sched] || sched}`;

    const btnAprs = document.getElementById('btn-aprs');
    const btnDprs = document.getElementById('btn-dprs');
    const btnAuto = document.getElementById('btn-auto');
    if (isDualCfg) {
      btnAprs.textContent = 'APRS 再起動';
      btnDprs.textContent = 'D-PRS 再起動';
      btnAuto.textContent = '両方起動確認';
    } else {
      btnAprs.textContent = 'APRS へ切替';
      btnDprs.textContent = 'D-PRS へ切替';
      btnAuto.textContent = 'スケジュール通り';
    }

    if (d.active_mode === 'dual') {
      modePill.innerHTML = '<span class="dot"></span>APRS &amp; D-PRS 同時稼働中';
      modePill.className = 'pill dual';
      heroMode.textContent = `${cfg.APRS_CALLSIGN || ''} + ${cfg.DPRS_CALLSIGN || ''}`;
      heroMode.style.color = 'var(--ok)';
      heroSub.textContent = `APRS [dev:${cfg.APRS_SDR_DEVICE}] ${cfg.APRS_FREQ} / D-PRS [dev:${cfg.DPRS_SDR_DEVICE}] ${cfg.DPRS_FREQ}`;
      if (!logUnitInitialized) { selectLog('aprs', false); logUnitInitialized = true; }
    } else if (d.active_mode === 'aprs') {
      modePill.innerHTML = '<span class="dot"></span>APRS 稼働中';
      modePill.className = 'pill aprs';
      heroMode.textContent = `APRS iGate (${cfg.APRS_CALLSIGN || ''})`;
      heroMode.style.color = 'var(--aprs)';
      heroSub.textContent = `dev:${cfg.APRS_SDR_DEVICE || '0'} / ${cfg.APRS_FREQ || ''} / ${cfg.APRS_BAUD || ''}bps / Gain ${fmtGain(cfg.APRS_GAIN)}`;
      if (!logUnitInitialized) { selectLog('aprs', false); logUnitInitialized = true; }
    } else if (d.active_mode === 'dprs') {
      modePill.innerHTML = '<span class="dot"></span>D-PRS 稼働中';
      modePill.className = 'pill dprs';
      heroMode.textContent = `D-PRS iGate (${cfg.DPRS_CALLSIGN || ''})`;
      heroMode.style.color = 'var(--dprs)';
      heroSub.textContent = `dev:${cfg.DPRS_SDR_DEVICE || '0'} / ${cfg.DPRS_FREQ || ''} DV-Simplex / Gain ${fmtGain(cfg.DPRS_GAIN)}`;
      if (!logUnitInitialized) { selectLog('dprs', false); logUnitInitialized = true; }
    } else {
      modePill.innerHTML = '<span class="dot"></span>待機中';
      modePill.className = 'pill warn';
      heroMode.textContent = '待機中（または切替処理中）';
      heroMode.style.color = 'var(--warn)';
      heroSub.textContent = 'NTP同期またはサービス切替を待機しています';
    }

    document.getElementById('svc-aprs').textContent = d.services.aprs;
    document.getElementById('svc-dprs').textContent = d.services.dprs;
    document.getElementById('next-switch').textContent = (d.timer && d.timer.left_sec !== null && d.timer.left_sec !== undefined)
      ? `${fmtLeft(d.timer.left_sec)} (${String(d.timer.next_str).slice(-8)})`
      : (d.timer ? d.timer.next_str : '--');

    document.getElementById('sys-host').textContent = `${d.hostname} (${(d.ips || [])[0] || '-'})`;
    document.getElementById('sys-uptime').textContent = d.uptime;
    document.getElementById('sys-cpu').textContent = `${d.cpu_temp !== null ? d.cpu_temp + '℃' : '-'} / ${d.load_avg}`;
    const mem = d.memory || {};
    document.getElementById('sys-mem').textContent =
      `${mem.used_mb || 0}/${mem.total_mb || 0}MB (${mem.used_pct || 0}%) / Swap ${mem.swap_used_mb || 0}MB`;

    document.getElementById('cfg-aprs').textContent = `${cfg.APRS_CALLSIGN || '-'} [dev:${cfg.APRS_SDR_DEVICE}] (${cfg.APRS_FREQ} ${cfg.APRS_BAUD}bps)`;
    document.getElementById('cfg-dprs').textContent = `${cfg.DPRS_CALLSIGN || '-'} [dev:${cfg.DPRS_SDR_DEVICE}] (${cfg.DPRS_FREQ})`;
    document.getElementById('cfg-loc').textContent = `${cfg.APRS_SERVER || '-'}:${cfg.APRS_PORT || '-'} / ${cfg.STATION_LAT || '-'}, ${cfg.STATION_LON || '-'}`;

    const links = document.getElementById('aprsfi-links');
    links.innerHTML = '';
    if (cfg.APRS_CALLSIGN) {
      links.innerHTML += `<a class="btn" href="https://aprs.fi/info/a/${encodeURIComponent(cfg.APRS_CALLSIGN)}" target="_blank" rel="noopener">🗺️ aprs.fi (${cfg.APRS_CALLSIGN})</a>`;
    }
    if (cfg.DPRS_CALLSIGN) {
      links.innerHTML += `<a class="btn" href="https://aprs.fi/info/a/${encodeURIComponent(cfg.DPRS_CALLSIGN)}" target="_blank" rel="noopener">🗺️ aprs.fi (${cfg.DPRS_CALLSIGN})</a>`;
    }

    const busy = !!(d.switch_state && d.switch_state.in_progress);
    ['btn-aprs', 'btn-dprs', 'btn-auto'].forEach(id => {
      document.getElementById(id).disabled = busy;
    });
    if (busy) showNotice(d.switch_state.last_message || '切替処理中です...');
  } catch (e) {
    showNotice('Pi と通信できません（再起動中または電源オフの可能性があります）');
  }
}

async function fetchLogs() {
  try {
    const r = await fetch(`/api/logs?unit=${encodeURIComponent(currentLogUnit)}&lines=80`, { cache: 'no-store' });
    const d = await r.json();
    const box = document.getElementById('logbox');
    const atBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 40;
    box.textContent = d.logs || '(ログなし)';
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (e) {}
}

function selectLog(unit, doFetch = true) {
  currentLogUnit = unit;
  document.querySelectorAll('.tab[data-unit]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.unit === unit);
  });
  if (doFetch) fetchLogs();
}

async function switchMode(mode) {
  showNotice(`${mode} を実行中（USB解放待ちのため約3〜5秒かかります）...`);
  try {
    const r = await fetch('/api/switch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'SDR-WebUI' },
      body: JSON.stringify({ mode })
    });
    const d = await r.json();
    showNotice(d.message || '切替を開始しました', 'ok');
    setTimeout(() => { showNotice(''); refreshAll(); }, 5000);
  } catch (e) {
    showNotice('切替リクエストに失敗しました', 'err');
  }
}

function confirmPower(action) {
  pendingPowerAction = action;
  const title = document.getElementById('modal-title');
  const desc = document.getElementById('modal-desc');
  const okBtn = document.getElementById('modal-ok');
  if (action === 'reboot') {
    title.textContent = 'Raspberry Pi を再起動しますか？';
    desc.textContent = '再起動後、NTP 時刻同期が完了すると自動的に設定どおり iGate が再開します（約1分程度）。';
    okBtn.textContent = '再起動を実行';
    okBtn.className = 'warn';
  } else {
    title.textContent = 'Raspberry Pi を安全に電源オフしますか？';
    desc.textContent = '実行後、本体の緑LEDの点滅が完全に消灯してから電源ケーブルを抜いてください。';
    okBtn.textContent = '電源オフを実行';
    okBtn.className = 'danger';
  }
  document.getElementById('modal-bg').classList.add('show');
}

function closeModal() {
  pendingPowerAction = null;
  document.getElementById('modal-bg').classList.remove('show');
}

async function executePower() {
  if (!pendingPowerAction) return;
  const action = pendingPowerAction;
  closeModal();
  try {
    const r = await fetch('/api/power', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'SDR-WebUI' },
      body: JSON.stringify({ action })
    });
    const d = await r.json();
    showNotice(d.message, 'ok');
  } catch (e) {
    showNotice('電源コマンドの送信に失敗しました', 'err');
  }
}

async function refreshAll() {
  await Promise.all([fetchStatus(), fetchHeard(), fetchLogs()]);
}

refreshAll();
setInterval(refreshAll, 5000);
</script>
</body>
</html>
"""


class WebUIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        if self.command != "GET":
            super().log_message(format, *args)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 8192:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send_html(HTML_PAGE)
            return
        if parsed.path == "/api/status":
            self._send_json(collect_status())
            return
        if parsed.path == "/api/heard":
            qs = parse_qs(parsed.query)
            try:
                hours = int(qs.get("hours", ["24"])[0])
            except ValueError:
                hours = 24
            kind_filter = (qs.get("type", ["all"])[0] or "all").strip().lower()
            if kind_filter not in ("all", "aprs", "dprs"):
                kind_filter = "all"
            self._send_json(collect_heard(hours=hours, kind_filter=kind_filter))
            return
        if parsed.path == "/api/logs":
            qs = parse_qs(parsed.query)
            unit_key = (qs.get("unit", ["aprs"])[0] or "aprs").strip()
            try:
                lines = max(10, min(200, int(qs.get("lines", ["80"])[0])))
            except ValueError:
                lines = 80
            unit = ALLOWED_LOG_UNITS.get(unit_key)
            if not unit:
                self._send_json({"error": "invalid unit"}, status=HTTPStatus.BAD_REQUEST)
                return
            logs = run_cmd(["journalctl", "-u", unit, "-n", str(lines), "--no-pager"], timeout=5.0)
            self._send_json({"unit": unit, "logs": logs})
            return
        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if self.headers.get("X-Requested-With") != "SDR-WebUI":
            self._send_json({"error": "missing header"}, status=HTTPStatus.FORBIDDEN)
            return

        parsed = urlparse(self.path)
        body = self._read_json_body()

        if parsed.path == "/api/probe":
            if not os.path.isfile(PROBE_SCRIPT):
                self._send_json({"ok": False, "error": "sdr-probe.py が見つかりません"}, status=HTTPStatus.NOT_FOUND)
                return
            try:
                res = subprocess.run(
                    ["/usr/bin/python3", PROBE_SCRIPT, "--output", CAPS_FILE],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                devs = detect_rtlsdr_devices()
                probed_cnt = sum(1 for d in devs if d.get("gains"))
                msg = f"再スキャン完了（検出 {len(devs)} 本 / ゲイン一覧取得済み {probed_cnt} 本。稼働中デバイスは次回切替または再起動時に自動取得されます）"
                if res.returncode != 0:
                    err_txt = (res.stderr or res.stdout or "").strip()
                    self._send_json({"ok": False, "error": f"プローブ失敗: {err_txt}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json({"ok": True, "message": msg, "sdr_devices": devs})
            except Exception as e:
                self._send_json({"ok": False, "error": f"プローブ例外: {e}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/config":
            merged, err = validate_and_build_config(body)
            if err or merged is None:
                self._send_json({"ok": False, "error": err or "invalid config"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                write_config_env(merged)
                started = trigger_switch_async("apply")
                msg = (
                    "設定を保存し、サービスへの適用を開始しました（数秒で反映されます）"
                    if started
                    else "設定を保存しました（別の切替処理が完了後に反映してください）"
                )
                self._send_json({"ok": True, "message": msg})
            except Exception as e:
                self._send_json({"ok": False, "error": f"設定書き込みエラー: {e}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/switch":
            mode = body.get("mode", "")
            if mode not in ("aprs", "dprs", "auto"):
                self._send_json({"error": "invalid mode"}, status=HTTPStatus.BAD_REQUEST)
                return
            started = trigger_switch_async(mode)
            if not started:
                self._send_json({"ok": False, "message": "現在ほかの切替処理が実行中です"}, status=HTTPStatus.CONFLICT)
                return
            self._send_json({"ok": True, "message": f"{mode} を実行しました（約3〜5秒で完了します）"})
            return

        if parsed.path == "/api/power":
            action = body.get("action", "")
            if action not in ("reboot", "shutdown"):
                self._send_json({"error": "invalid action"}, status=HTTPStatus.BAD_REQUEST)
                return
            trigger_power_async(action)
            msg = (
                "再起動を開始しました。約1分後に再度アクセスしてください。"
                if action == "reboot"
                else "シャットダウンを開始しました。本体の緑LEDの点滅が止まってから電源を抜いてください。"
            )
            self._send_json({"ok": True, "message": msg})
            return

        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)


def main() -> int:
    server = ThreadingHTTPServer((WEBUI_HOST, WEBUI_PORT), WebUIHandler)
    print(f"[sdr-webui] Listening on http://{WEBUI_HOST}:{WEBUI_PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

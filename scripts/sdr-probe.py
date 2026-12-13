#!/usr/bin/env python3
"""
sdr-probe.py
接続中の RTL-SDR デバイスからチューナー種別と対応ゲイン一覧を librtlsdr (ctypes) で高速取得し、
キャッシュファイル (/run/sdr-station-caps/caps.json) へ保存する。
すでに rtl_fm 等が使用中 (busy) のデバイスは干渉せず既存キャッシュを維持する。
"""

import argparse
import ctypes
import ctypes.util
import datetime
import json
import os
import sys
import tempfile

DEFAULT_CAPS_FILE = "/run/sdr-station-caps/caps.json"

TUNER_NAMES = {
    0: "Unknown",
    1: "Elonics E4000",
    2: "Fitipower FC0012",
    3: "Fitipower FC0013",
    4: "FCI FC2580",
    5: "Rafael Micro R820T/R820T2",
    6: "Rafael Micro R828D",
}


def load_librtlsdr():
    candidates = [
        ctypes.util.find_library("rtlsdr"),
        "librtlsdr.so.0",
        "librtlsdr.so",
    ]
    for name in candidates:
        if not name:
            continue
        try:
            lib = ctypes.CDLL(name)
            lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
            lib.rtlsdr_get_device_usb_strings.argtypes = [
                ctypes.c_uint32,
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.c_char_p,
            ]
            lib.rtlsdr_get_device_usb_strings.restype = ctypes.c_int
            lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
            lib.rtlsdr_open.restype = ctypes.c_int
            lib.rtlsdr_close.argtypes = [ctypes.c_void_p]
            lib.rtlsdr_close.restype = ctypes.c_int
            lib.rtlsdr_get_tuner_type.argtypes = [ctypes.c_void_p]
            lib.rtlsdr_get_tuner_type.restype = ctypes.c_int
            lib.rtlsdr_get_tuner_gains.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
            lib.rtlsdr_get_tuner_gains.restype = ctypes.c_int
            return lib
        except OSError:
            continue
    return None


def load_existing_caps(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def probe_devices(existing: dict) -> dict:
    lib = load_librtlsdr()
    prev_list = existing.get("devices", []) if isinstance(existing, dict) else []
    prev_by_serial = {d.get("serial"): d for d in prev_list if d.get("serial") and d.get("gains")}
    prev_by_index = {d.get("index"): d for d in prev_list if d.get("gains")}

    if lib is None:
        return {
            "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "error": "librtlsdr not found",
            "devices": prev_list,
        }

    count = int(lib.rtlsdr_get_device_count())
    devices = []

    for idx in range(count):
        m_buf = ctypes.create_string_buffer(256)
        p_buf = ctypes.create_string_buffer(256)
        s_buf = ctypes.create_string_buffer(256)
        lib.rtlsdr_get_device_usb_strings(idx, m_buf, p_buf, s_buf)
        manufacturer = m_buf.value.decode("utf-8", errors="replace").strip()
        product = p_buf.value.decode("utf-8", errors="replace").strip()
        serial = s_buf.value.decode("utf-8", errors="replace").strip()

        dev_ptr = ctypes.c_void_p()
        rc = lib.rtlsdr_open(ctypes.byref(dev_ptr), idx)
        if rc == 0 and dev_ptr:
            try:
                tuner_id = int(lib.rtlsdr_get_tuner_type(dev_ptr))
                tuner_name = TUNER_NAMES.get(tuner_id, f"Unknown ({tuner_id})")
                n_gains = int(lib.rtlsdr_get_tuner_gains(dev_ptr, None))
                gains: list[float] = []
                if n_gains > 0:
                    arr = (ctypes.c_int * n_gains)()
                    got = int(lib.rtlsdr_get_tuner_gains(dev_ptr, arr))
                    if got > 0:
                        gains = sorted({round(arr[i] / 10.0, 1) for i in range(got)})
                devices.append({
                    "index": idx,
                    "manufacturer": manufacturer,
                    "product": product,
                    "serial": serial,
                    "tuner": tuner_name,
                    "gains": gains,
                    "max_gain": gains[-1] if gains else None,
                    "min_gain": gains[0] if gains else None,
                    "probed": True,
                })
            finally:
                lib.rtlsdr_close(dev_ptr)
        else:
            # 稼働中 (busy) の場合は既存キャッシュを引き継ぐ
            cached = prev_by_serial.get(serial) or prev_by_index.get(idx)
            if cached:
                entry = dict(cached)
                entry.update({
                    "index": idx,
                    "manufacturer": manufacturer or entry.get("manufacturer", ""),
                    "product": product or entry.get("product", ""),
                    "serial": serial or entry.get("serial", ""),
                    "probed": False,
                    "busy": True,
                })
                devices.append(entry)
            else:
                devices.append({
                    "index": idx,
                    "manufacturer": manufacturer,
                    "product": product,
                    "serial": serial,
                    "tuner": "",
                    "gains": [],
                    "max_gain": None,
                    "min_gain": None,
                    "probed": False,
                    "busy": True,
                })

    return {
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "devices": devices,
    }


def save_caps_atomic(path: str, data: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="sdr-caps-", suffix=".json", dir=parent or "/tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe connected RTL-SDR tuners and supported gains")
    ap.add_argument("--output", default=DEFAULT_CAPS_FILE, help="Cache JSON output path")
    ap.add_argument("--quiet", action="store_true", help="Suppress stdout summary")
    args = ap.parse_args()

    existing = load_existing_caps(args.output)
    result = probe_devices(existing)
    try:
        save_caps_atomic(args.output, result)
    except PermissionError as e:
        print(f"[sdr-probe] Permission error writing {args.output}: {e}", file=sys.stderr)
        return 1

    if not args.quiet:
        for d in result.get("devices", []):
            state = "probed" if d.get("probed") else "cached/busy"
            g_cnt = len(d.get("gains") or [])
            print(
                f"[sdr-probe] #{d['index']} {d.get('product','RTL-SDR')} "
                f"SN={d.get('serial','-')} tuner={d.get('tuner') or 'unknown'} "
                f"gains={g_cnt} (max={d.get('max_gain')}) [{state}]"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

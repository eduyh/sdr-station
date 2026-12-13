#!/usr/bin/env python3
"""
dprs-uploader.py
dsd-fme (-fd -Z) の出力から D-STAR ヘッダ (SRC:) および生 Slow Data (SD: [XX]...) を解析し、
複数スーパーフレームにまたがる D-PRS (GPS-A / NMEA) データを再構成して APRS-IS へアップロードする。
"""

import os
import re
import signal
import socket
import sys
import threading
import time
from typing import Optional, Tuple


# --- ユーティリティ ---

def deg_to_aprs_lat(lat: float) -> str:
    hemi = "N" if lat >= 0 else "S"
    lat = abs(lat)
    d = int(lat)
    m = (lat - d) * 60.0
    return f"{d:02d}{m:05.2f}{hemi}"


def deg_to_aprs_lon(lon: float) -> str:
    hemi = "E" if lon >= 0 else "W"
    lon = abs(lon)
    d = int(lon)
    m = (lon - d) * 60.0
    return f"{d:03d}{m:05.2f}{hemi}"


def crc16_dprs(data: bytes) -> int:
    """D-PRS GPS-A CRC-16 (CCITT / X.25 reflected: poly 0x8408, init 0xFFFF, xorout 0xFFFF)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return (~crc) & 0xFFFF


def verify_gps_a_crc(crc_hex: str, body: str) -> bool:
    """
    GPS-A CRC検証。仕様上は末尾CR(\\r)を含めて計算されるが、
    実装差を考慮しCRあり/なし両方を許容する。
    """
    try:
        expected = int(crc_hex, 16)
    except ValueError:
        return False
    raw = body.encode("ascii", errors="ignore")
    return crc16_dprs(raw + b"\r") == expected or crc16_dprs(raw) == expected


def verify_nmea_checksum(sentence: str) -> bool:
    """NMEA 0183 センテンス ($...*XX) の XOR チェックサム検証。"""
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, chk = sentence[1:].split("*", 1)
    if len(chk) < 2:
        return False
    try:
        expected = int(chk[:2], 16)
    except ValueError:
        return False
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    return calc == expected


def sanitize_callsign(raw: str) -> Optional[str]:
    """D-STAR SRCフィールド (8文字コール+4文字サフィックス) からコールサインを抽出・正規化。"""
    # 先頭8文字が MYCALL1
    s = raw[:8].strip().upper()
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    parts = s.split()
    if not parts:
        return None
    call = parts[0]
    if re.fullmatch(r"[A-Z0-9]{3,7}(-[0-9A-Z]{1,2})?", call):
        return call
    return None


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


# --- APRS-IS クライアント ---

class AprsIsClient:
    def __init__(
        self,
        server: str,
        port: int,
        callsign: str,
        passcode: str,
        lat: float,
        lon: float,
        comment: str,
        beacon_interval_min: int = 30,
    ):
        self.server = server
        self.port = port
        self.callsign = callsign
        self.passcode = passcode
        self.lat = lat
        self.lon = lon
        self.comment = comment
        self.beacon_interval = max(10, beacon_interval_min) * 60
        self.sock: Optional[socket.socket] = None
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.last_keepalive = 0.0
        self.seen_packets: dict[str, float] = {}
        self.dedup_window = 30.0

    def connect(self) -> bool:
        with self.lock:
            self._close_locked()
            try:
                s = socket.create_connection((self.server, self.port), timeout=15)
                s.settimeout(10)
                banner = s.recv(512).decode("ascii", errors="replace").strip()
                login = (
                    f"user {self.callsign} pass {self.passcode} "
                    f"vers sdr-dprs-igate 1.0\r\n"
                )
                s.sendall(login.encode("ascii"))
                resp = s.recv(512).decode("ascii", errors="replace").strip()
                print(f"[dprs-uploader] Connected to {self.server}:{self.port} | {banner} | {resp}", flush=True)
                s.settimeout(2.0)
                self.sock = s
                self.last_keepalive = time.monotonic()
                return True
            except Exception as e:
                print(f"[dprs-uploader] APRS-IS connect failed: {e}", flush=True)
                self._close_locked()
                return False

    def _close_locked(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def send_line(self, line: str) -> bool:
        with self.lock:
            if self.sock is None:
                return False
            try:
                self.sock.sendall((line.rstrip("\r\n") + "\r\n").encode("ascii", errors="ignore"))
                self.last_keepalive = time.monotonic()
                return True
            except Exception as e:
                print(f"[dprs-uploader] Send error (will reconnect): {e}", flush=True)
                self._close_locked()
                return False

    def send_packet(self, packet: str) -> bool:
        now = time.monotonic()
        self.seen_packets = {k: t for k, t in self.seen_packets.items() if now - t < self.dedup_window}
        if packet in self.seen_packets:
            print(f"[dprs-uploader] Duplicate suppressed: {packet}", flush=True)
            return False
        if self.sock is None:
            self.connect()
        ok = self.send_line(packet)
        if ok:
            self.seen_packets[packet] = now
            print(f"[dprs-uploader] TX APRS-IS: {packet}", flush=True)
        return ok

    def build_beacon(self) -> str:
        lat_str = deg_to_aprs_lat(self.lat)
        lon_str = deg_to_aprs_lon(self.lon)
        # Overlay 'D' + '&' = D-STAR / D-PRS Gateway (Dマーク)
        return f"{self.callsign}>APDPRS,TCPIP*:!{lat_str}D{lon_str}&{self.comment}"

    def maintenance_loop(self) -> None:
        backoff = 5
        next_beacon = time.monotonic() + 30.0
        while not self.stop_event.is_set():
            if self.sock is None:
                if self.connect():
                    backoff = 5
                else:
                    self.stop_event.wait(backoff)
                    backoff = min(60, backoff * 2)
                    continue

            with self.lock:
                s = self.sock
            if s is not None:
                try:
                    data = s.recv(1024)
                    if data == b"":
                        print("[dprs-uploader] APRS-IS server closed connection.", flush=True)
                        with self.lock:
                            self._close_locked()
                        continue
                except socket.timeout:
                    pass
                except Exception as e:
                    print(f"[dprs-uploader] APRS-IS read error: {e}", flush=True)
                    with self.lock:
                        self._close_locked()
                    continue

            now = time.monotonic()
            if now >= next_beacon:
                beacon = self.build_beacon()
                if self.send_line(beacon):
                    print(f"[dprs-uploader] Beacon sent: {beacon}", flush=True)
                    next_beacon = now + self.beacon_interval
            elif now - self.last_keepalive >= 120.0:
                self.send_line("# keepalive")

            self.stop_event.wait(1.0)

    def stop(self) -> None:
        self.stop_event.set()
        with self.lock:
            self._close_locked()


# --- D-STAR / D-PRS パーサ ---

class DprsParser:
    # dsd-fme D-STAR ヘッダ出力: " RPT 2: ... RPT 1: ... DST: ... SRC: JQ3XYZ  ID51"
    RE_SRC = re.compile(r"\bSRC:\s*([A-Za-z0-9 /\-]{3,12})")
    # dsd-fme -Z の生 Slow Data 行: "SD: [35][24]..." および 2行目 "    [35][...]"
    RE_HEX_BYTE = re.compile(r"\[([0-9A-Fa-f]{2})\]")
    # GPS-A (CR終端あり)
    RE_GPS_A_STREAM = re.compile(r"\$\$CRC([0-9A-Fa-f]{4}),([A-Z0-9\-]{3,9}>[^\r\n]+)\r")
    # フォールバック: 1行直接出力された GPS-A
    RE_GPS_A_INLINE = re.compile(r"\$\$CRC([0-9A-Fa-f]{4}),([A-Z0-9\-]{3,9}>[^\r\n]+)")
    # NMEA ($GPGGA / $GPRMC / $GNGGA / $GNRMC)
    RE_NMEA = re.compile(r"(\$G[PN](?:GGA|RMC),[^\r\n*]+\*[0-9A-Fa-f]{2})")

    def __init__(self, igate_call: str):
        self.igate_call = igate_call
        self.current_mycall: Optional[str] = None
        self.current_mycall_ts: float = 0.0
        self._sd_collecting: bool = False
        self._sd_raw_bytes: list[int] = []
        self.sd_stream: str = ""
        self.sd_stream_ts: float = 0.0

    def _get_recent_mycall(self) -> Optional[str]:
        if self.current_mycall and (time.monotonic() - self.current_mycall_ts) < 120.0:
            return self.current_mycall
        return None

    def feed_line(self, raw_line: str) -> list[str]:
        line = strip_ansi(raw_line).rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            return []

        packets: list[str] = []

        # 1. D-STAR ヘッダ SRC フィールドから送信局コールサインを抽出
        m_src = self.RE_SRC.search(line)
        if m_src:
            call = sanitize_callsign(m_src.group(1))
            if call:
                self.current_mycall = call
                self.current_mycall_ts = time.monotonic()
                print(f"[dprs-uploader] D-STAR SRC detected: {call}", flush=True)

        # 2. dsd-fme -Z の生 Slow Data (SD: [XX]... / 継続行 [XX]...) を収集
        if stripped.startswith("SD:"):
            self._sd_raw_bytes = [int(h, 16) for h in self.RE_HEX_BYTE.findall(stripped)]
            self._sd_collecting = True
            if len(self._sd_raw_bytes) >= 60:
                packets.extend(self._process_sd_block(self._sd_raw_bytes[:60]))
                self._sd_collecting = False
                self._sd_raw_bytes = []
            return packets

        if self._sd_collecting:
            hex_vals = self.RE_HEX_BYTE.findall(stripped)
            if hex_vals:
                self._sd_raw_bytes.extend(int(h, 16) for h in hex_vals)
                if len(self._sd_raw_bytes) >= 60:
                    packets.extend(self._process_sd_block(self._sd_raw_bytes[:60]))
                    self._sd_collecting = False
                    self._sd_raw_bytes = []
                return packets
            else:
                self._sd_collecting = False
                self._sd_raw_bytes = []

        # 3. フォールバック: dsd-fme の通常テキスト出力行に直接 GPS-A / NMEA が含まれる場合
        if "DATA:" in stripped and "$$CRC" in stripped:
            for m in self.RE_GPS_A_INLINE.finditer(stripped):
                crc_hex, body = m.group(1), m.group(2).strip()
                if verify_gps_a_crc(crc_hex, body):
                    pkt = self._format_gps_a(body)
                    if pkt:
                        packets.append(pkt)

        return packets

    def _process_sd_block(self, raw60: list[int]) -> list[str]:
        """
        60バイトの D-STAR Slow Data (10 x 6バイトミニパケット) から Type 3 (0x31..0x35) の
        GPS/D-PRS バイト列を取り出して連続ストリームに追記し、完成したパケットを抽出する。
        """
        now = time.monotonic()
        # 15秒以上空いたら古い未完ストリームをクリア
        if now - self.sd_stream_ts > 15.0:
            self.sd_stream = ""

        extracted = bytearray()
        for off in range(0, 60, 6):
            hdr = raw60[off]
            if (hdr & 0xF0) == 0x30:
                n = hdr & 0x0F
                if 1 <= n <= 5:
                    extracted.extend(raw60[off + 1 : off + 1 + n])

        if not extracted:
            return []

        self.sd_stream_ts = now
        # ASCII 可視文字と CR/LF のみ残す
        chunk = "".join(chr(b) for b in extracted if b in (0x0A, 0x0D) or 0x20 <= b <= 0x7E)
        self.sd_stream += chunk
        if len(self.sd_stream) > 1024:
            self.sd_stream = self.sd_stream[-1024:]

        return self._extract_from_stream()

    def _extract_from_stream(self) -> list[str]:
        packets: list[str] = []

        # GPS-A: $$CRCxxxx,SRC>DST...:PAYLOAD\r
        while True:
            m = self.RE_GPS_A_STREAM.search(self.sd_stream)
            if not m:
                break
            crc_hex = m.group(1)
            body = m.group(2).strip()
            self.sd_stream = self.sd_stream[m.end():]
            if verify_gps_a_crc(crc_hex, body):
                pkt = self._format_gps_a(body)
                if pkt:
                    packets.append(pkt)
            else:
                print(f"[dprs-uploader] GPS-A CRC mismatch (ignored): $$CRC{crc_hex},{body}", flush=True)

        # NMEA: $GPGGA,...*XX / $GPRMC,...*XX
        while True:
            m = self.RE_NMEA.search(self.sd_stream)
            if not m:
                break
            sentence = m.group(1)
            self.sd_stream = self.sd_stream[m.end():]
            if verify_nmea_checksum(sentence):
                pkt = self._format_nmea(sentence)
                if pkt:
                    packets.append(pkt)
            else:
                print(f"[dprs-uploader] NMEA checksum mismatch (ignored): {sentence}", flush=True)

        return packets

    def _format_gps_a(self, body: str) -> Optional[str]:
        if ":" not in body:
            return None
        header, payload = body.split(":", 1)
        if ">" not in header or not payload:
            return None
        src, rest = header.split(">", 1)
        src = src.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{3,7}(-[0-9A-Z]{1,2})?", src):
            return None
        if ",qA" in rest:
            return f"{src}>{rest}:{payload}"
        return f"{src}>{rest},qAR,{self.igate_call}:{payload}"

    def _format_nmea(self, sentence: str) -> Optional[str]:
        call = self._get_recent_mycall()
        if not call:
            print(f"[dprs-uploader] NMEA received without SRC callsign (ignored): {sentence}", flush=True)
            return None
        fields = sentence.split("*")[0].split(",")
        talker = fields[0]
        try:
            if talker.endswith("GGA") and len(fields) >= 10:
                if fields[6] in ("", "0"):
                    return None
                aprs_pos = self._nmea_latlon_to_aprs(fields[2], fields[3], fields[4], fields[5])
                if not aprs_pos:
                    return None
                alt_str = ""
                if fields[9]:
                    alt_ft = int(round(float(fields[9]) * 3.28084))
                    alt_str = f"/A={alt_ft:06d}"
                return f"{call}>APDPRS,DSTAR*,qAR,{self.igate_call}:!{aprs_pos[0]}/{aprs_pos[1]}>{alt_str} D-PRS"
            elif talker.endswith("RMC") and len(fields) >= 9:
                if fields[2] != "A":
                    return None
                aprs_pos = self._nmea_latlon_to_aprs(fields[3], fields[4], fields[5], fields[6])
                if not aprs_pos:
                    return None
                cse_spd = ""
                if fields[8] and fields[7]:
                    cse = int(round(float(fields[8]))) % 360
                    spd = int(round(float(fields[7])))
                    cse_spd = f"{cse:03d}/{spd:03d}"
                return f"{call}>APDPRS,DSTAR*,qAR,{self.igate_call}:!{aprs_pos[0]}/{aprs_pos[1]}>{cse_spd} D-PRS"
        except (ValueError, IndexError):
            return None
        return None

    @staticmethod
    def _nmea_latlon_to_aprs(
        lat_raw: str, lat_ns: str, lon_raw: str, lon_ew: str
    ) -> Optional[Tuple[str, str]]:
        if not (lat_raw and lon_raw and lat_ns in ("N", "S") and lon_ew in ("E", "W")):
            return None
        if len(lat_raw) < 7 or len(lon_raw) < 8:
            return None
        lat_d = int(lat_raw[:2])
        lat_m = float(lat_raw[2:])
        lon_d = int(lon_raw[:3])
        lon_m = float(lon_raw[3:])
        return f"{lat_d:02d}{lat_m:05.2f}{lat_ns}", f"{lon_d:03d}{lon_m:05.2f}{lon_ew}"


def main() -> int:
    callsign = os.environ.get("DPRS_CALLSIGN")
    passcode = os.environ.get("APRS_PASSCODE")
    server = os.environ.get("APRS_SERVER", "asia.aprs2.net")
    port = int(os.environ.get("APRS_PORT", "14580"))
    lat = float(os.environ.get("STATION_LAT", "0"))
    lon = float(os.environ.get("STATION_LON", "0"))
    comment = os.environ.get("DPRS_COMMENT", "Rx-only D-PRS iGate")
    beacon_min = int(os.environ.get("DPRS_BEACON_INTERVAL", "30"))

    if not callsign or not passcode:
        print("[dprs-uploader] ERROR: DPRS_CALLSIGN and APRS_PASSCODE are required.", file=sys.stderr)
        return 1

    client = AprsIsClient(
        server=server,
        port=port,
        callsign=callsign,
        passcode=passcode,
        lat=lat,
        lon=lon,
        comment=comment,
        beacon_interval_min=beacon_min,
    )
    parser = DprsParser(igate_call=callsign)

    def handle_sig(signum, _frame):
        print(f"[dprs-uploader] Received signal {signum}, shutting down...", flush=True)
        client.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    t = threading.Thread(target=client.maintenance_loop, daemon=True)
    t.start()

    print(f"[dprs-uploader] Started for {callsign} -> {server}:{port}", flush=True)
    try:
        for line in sys.stdin:
            packets = parser.feed_line(line)
            for pkt in packets:
                client.send_packet(pkt)
    except KeyboardInterrupt:
        pass
    finally:
        client.stop()
        t.join(timeout=3)
    return 0


if __name__ == "__main__":
    sys.exit(main())

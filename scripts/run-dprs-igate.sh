#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="${CONFIG_FILE:-/etc/sdr-station/config.env}"
if [[ -f "$CONFIG_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi

DPRS_CALLSIGN="${DPRS_CALLSIGN:?DPRS_CALLSIGN is required}"
APRS_PASSCODE="${APRS_PASSCODE:?APRS_PASSCODE is required}"
APRS_SERVER="${APRS_SERVER:-asia.aprs2.net}"
APRS_PORT="${APRS_PORT:-14580}"
STATION_LAT="${STATION_LAT:?STATION_LAT is required}"
STATION_LON="${STATION_LON:?STATION_LON is required}"
DPRS_FREQ="${DPRS_FREQ:-438.01M}"
DPRS_GAIN="${DPRS_GAIN:-19.7}"
DPRS_PPM_ERROR="${DPRS_PPM_ERROR:-${PPM_ERROR:-0}}"
DPRS_SDR_DEVICE="${DPRS_SDR_DEVICE:-${SDR_DEVICE_INDEX:-0}}"
DPRS_BEACON_INTERVAL="${DPRS_BEACON_INTERVAL:-30}"
DPRS_COMMENT="${DPRS_COMMENT:-Rx-only D-PRS iGate ${DPRS_FREQ}}"

export DPRS_CALLSIGN APRS_PASSCODE APRS_SERVER APRS_PORT
export STATION_LAT STATION_LON DPRS_BEACON_INTERVAL DPRS_COMMENT

echo "[dprs-igate] Starting: call=${DPRS_CALLSIGN} dev=${DPRS_SDR_DEVICE} freq=${DPRS_FREQ} gain=${DPRS_GAIN} ppm=${DPRS_PPM_ERROR}"

# D-STAR (4.8kbps GMSK) を rtl_fm 48kHz 出力 -> dsd-fme (-fd -Z) -> dprs-uploader.py へパイプ
# -Z で生 Slow Data バイト列 (SD: [XX]...) を出力させ、複数スーパーフレームにまたがる GPS-A / NMEA を完全再構成する
# DPRS_GAIN=auto の場合は -g を省略して AGC (自動ゲイン) で動作させる
RTL_GAIN_ARGS=()
if [[ "${DPRS_GAIN,,}" != "auto" ]]; then
  RTL_GAIN_ARGS=(-g "$DPRS_GAIN")
fi

rtl_fm -d "$DPRS_SDR_DEVICE" -M fm -f "$DPRS_FREQ" -s 48000 "${RTL_GAIN_ARGS[@]}" -p "$DPRS_PPM_ERROR" -l 0 -E dc - \
  | dsd-fme -fd -i - -s 48000 -o null -Z 2>&1 \
  | python3 -u /usr/local/bin/dprs-uploader.py

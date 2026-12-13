#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SDR_USER:-${SUDO_USER:-$USER}}"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
RECONFIGURE=0
NON_INTERACTIVE=0

for arg in "$@"; do
  case "$arg" in
    --reconfigure) RECONFIGURE=1 ;;
    --non-interactive) NON_INTERACTIVE=1 ;;
    -h|--help)
      echo "Usage: $0 [--reconfigure] [--non-interactive]"
      exit 0
      ;;
  esac
done

prompt_interactive_config() {
  echo ""
  echo "=== 初回局設定（対話入力）==="
  echo "※ 入力内容は /etc/sdr-station/config.env (root:${TARGET_GROUP}, 640) にのみ保存されます。"
  echo ""

  local aprs_call dprs_call passcode server port gmaps lat lon aprs_freq aprs_baud dprs_freq sdr_mode aprs_dev dprs_dev

  while true; do
    read -r -p "APRS コールサイン (例: JA1XXX-10): " aprs_call
    aprs_call="${aprs_call^^}"
    if [[ "$aprs_call" =~ ^[A-Z0-9]{3,7}(-[A-Z0-9]{1,2})?$ && "$aprs_call" != N0CALL* ]]; then
      break
    fi
    echo "  -> 有効なコールサインを入力してください。"
  done

  while true; do
    read -r -p "D-PRS コールサイン (例: JA1XXX-I): " dprs_call
    dprs_call="${dprs_call^^}"
    if [[ "$dprs_call" =~ ^[A-Z0-9]{3,7}(-[A-Z0-9]{1,2})?$ && "$dprs_call" != N0CALL* ]]; then
      break
    fi
    echo "  -> 有効なコールサインを入力してください。"
  done

  while true; do
    read -r -s -p "APRS-IS パスコード (非表示入力): " passcode
    echo ""
    if [[ "$passcode" =~ ^(-1|[0-9]{1,6})$ && "$passcode" != "00000" ]]; then
      break
    fi
    echo "  -> 有効な数字のパスコード（00000 以外）を入力してください。"
  done

  read -r -p "APRS-IS 接続先サーバ [asia.aprs2.net]: " server
  server="${server:-asia.aprs2.net}"
  read -r -p "APRS-IS ポート [14580]: " port
  port="${port:-14580}"

  while true; do
    read -r -p "設置場所の座標 (Googleマップ形式 '緯度, 経度' 例: 35.681236, 139.767125): " gmaps
    if read -r lat lon < <(python3 - "$gmaps" <<'PY'
import re, sys
m = re.search(r"(-?\d+(?:\.\d+)?)\s*[,、\s]+\s*(-?\d+(?:\.\d+)?)", sys.argv[1])
if m:
    la, lo = float(m.group(1)), float(m.group(2))
    if -90 <= la <= 90 and -180 <= lo <= 180:
        print(f"{la:.6f}".rstrip("0").rstrip("."), f"{lo:.6f}".rstrip("0").rstrip("."))
PY
    ) && [[ -n "${lat:-}" && -n "${lon:-}" ]]; then
      break
    fi
    echo "  -> '35.681236, 139.767125' の形式で緯度・経度を入力してください。"
  done

  read -r -p "APRS 周波数 [144.64M] (1200bpsなら 144.66M): " aprs_freq
  aprs_freq="${aprs_freq:-144.64M}"
  local def_baud="9600"
  [[ "$aprs_freq" == "144.66M" ]] && def_baud="1200"
  read -r -p "APRS ボーレート [${def_baud}]: " aprs_baud
  aprs_baud="${aprs_baud:-$def_baud}"

  read -r -p "D-PRS 周波数 [438.01M]: " dprs_freq
  dprs_freq="${dprs_freq:-438.01M}"

  read -r -p "RTL-SDR 運用モード (single=1本 / dual=2本同時) [single]: " sdr_mode
  sdr_mode="${sdr_mode:-single}"
  local switch_sched="15m"
  if [[ "$sdr_mode" == "dual" ]]; then
    aprs_dev="0"; dprs_dev="1"
  else
    sdr_mode="single"; aprs_dev="0"; dprs_dev="0"
    read -r -p "切替モード (15m / 30m / 60m / aprs_only / dprs_only) [15m]: " switch_sched
    case "${switch_sched:-15m}" in
      15m|30m|60m|aprs_only|dprs_only) switch_sched="${switch_sched:-15m}" ;;
      *) switch_sched="15m" ;;
    esac
  fi

  local tmp_cfg
  tmp_cfg="$(mktemp)"
  cat > "$tmp_cfg" <<EOF
# /etc/sdr-station/config.env
# Generated interactively by install.sh

APRS_CALLSIGN=${aprs_call}
DPRS_CALLSIGN=${dprs_call}
APRS_PASSCODE=${passcode}
APRS_SERVER=${server}
APRS_PORT=${port}

STATION_LAT=${lat}
STATION_LON=${lon}

APRS_FREQ=${aprs_freq}
APRS_BAUD=${aprs_baud}
DPRS_FREQ=${dprs_freq}

SDR_MODE=${sdr_mode}
SWITCH_SCHEDULE=${switch_sched}
APRS_SDR_DEVICE=${aprs_dev}
DPRS_SDR_DEVICE=${dprs_dev}
SDR_DEVICE_INDEX=0
APRS_GAIN=19.7
DPRS_GAIN=19.7
APRS_PPM_ERROR=0
DPRS_PPM_ERROR=0
PPM_ERROR=0

USB_RELEASE_WAIT=3
REQUIRE_TIME_SYNC=yes
APRS_BEACON_INTERVAL=30
DPRS_BEACON_INTERVAL=30

APRS_COMMENT="Rx-only iGate ${aprs_freq%M}/${aprs_baud}bps (SDR-Pi)"
DPRS_COMMENT="Rx-only D-PRS ${dprs_freq%M}/DV-Simplex (SDR-Pi)"

WEBUI_HOST=0.0.0.0
WEBUI_PORT=8080
EOF
  sudo install -m 640 -o root -g "${TARGET_GROUP}" "$tmp_cfg" /etc/sdr-station/config.env
  rm -f "$tmp_cfg"
  echo "Created /etc/sdr-station/config.env from interactive input."
}

echo "=== Installing sdr-station files (user=${TARGET_USER}, group=${TARGET_GROUP}) ==="

# 1. RTL-SDR blacklist
sudo install -m 644 "${BASE_DIR}/config/blacklist-rtlsdr.conf" /etc/modprobe.d/blacklist-rtlsdr.conf

# 2. Centralized config (/etc/sdr-station/config.env)
sudo install -d -m 755 /etc/sdr-station
if [[ ! -f /etc/sdr-station/config.env || "$RECONFIGURE" -eq 1 ]]; then
  if [[ "$NON_INTERACTIVE" -eq 0 && -t 0 ]]; then
    echo ""
    echo "初期設定の方法を選択してください:"
    echo "  1) WebUI の対話セットアップウィザードで設定する（おすすめ）"
    echo "  2) 今すぐターミナルで対話入力する"
    read -r -p "選択 [1]: " choice
    choice="${choice:-1}"
    if [[ "$choice" == "2" ]]; then
      prompt_interactive_config
    else
      sudo install -m 640 -o root -g "${TARGET_GROUP}" "${BASE_DIR}/config/config.env.template" /etc/sdr-station/config.env
      echo "Created /etc/sdr-station/config.env (template). Open WebUI to complete initial setup."
    fi
  else
    sudo install -m 640 -o root -g "${TARGET_GROUP}" "${BASE_DIR}/config/config.env.template" /etc/sdr-station/config.env
    echo "Created /etc/sdr-station/config.env from template."
  fi
else
  sudo chown "root:${TARGET_GROUP}" /etc/sdr-station/config.env
  sudo chmod 640 /etc/sdr-station/config.env
  echo "Keeping existing /etc/sdr-station/config.env (use --reconfigure or WebUI to change)."
fi

# 3. Executable scripts
sudo install -m 755 "${BASE_DIR}/scripts/run-aprs-igate.sh" /usr/local/bin/run-aprs-igate.sh
sudo install -m 755 "${BASE_DIR}/scripts/run-dprs-igate.sh" /usr/local/bin/run-dprs-igate.sh
sudo install -m 755 "${BASE_DIR}/scripts/dprs-uploader.py" /usr/local/bin/dprs-uploader.py
sudo install -m 755 "${BASE_DIR}/scripts/sdr-probe.py" /usr/local/bin/sdr-probe.py
sudo install -m 755 "${BASE_DIR}/scripts/sdr-switch.sh" /usr/local/bin/sdr-switch.sh
sudo install -m 755 "${BASE_DIR}/scripts/sdr-webui.py" /usr/local/bin/sdr-webui.py

# 3.2. tmpfiles.d for SDR tuner/gain cache (/run/sdr-station-caps)
TMP_TMPFILES="$(mktemp)"
sed "s|@SDR_USER@|${TARGET_USER}|g; s|@SDR_GROUP@|${TARGET_GROUP}|g" "${BASE_DIR}/config/tmpfiles-sdr-station.conf" > "$TMP_TMPFILES"
sudo install -m 644 -o root -g root "$TMP_TMPFILES" /etc/tmpfiles.d/sdr-station.conf
rm -f "$TMP_TMPFILES"
sudo systemd-tmpfiles --create /etc/tmpfiles.d/sdr-station.conf || true

# 3.5. sudoers for WebUI (expand @SDR_USER@ / @SDR_GROUP@ without modifying repo files)
TMP_SUDOERS="$(mktemp)"
sed "s|@SDR_USER@|${TARGET_USER}|g; s|@SDR_GROUP@|${TARGET_GROUP}|g" "${BASE_DIR}/config/sudoers-sdr-webui" > "$TMP_SUDOERS"
sudo install -m 440 -o root -g root "$TMP_SUDOERS" /etc/sudoers.d/020_sdr-webui
rm -f "$TMP_SUDOERS"
sudo visudo -cf /etc/sudoers.d/020_sdr-webui

# 4. systemd units (expand User/Group on destination copy so repo stays clean)
for unit in aprs-igate.service dprs-igate.service sdr-switch.service sdr-switch.timer sdr-boot-init.service sdr-webui.service; do
  TMP_UNIT="$(mktemp)"
  sed "s|^User=pi$|User=${TARGET_USER}|; s|^Group=pi$|Group=${TARGET_GROUP}|" "${BASE_DIR}/systemd/${unit}" > "$TMP_UNIT"
  sudo install -m 644 "$TMP_UNIT" "/etc/systemd/system/${unit}"
  rm -f "$TMP_UNIT"
done

# single モード時の Conflicts= drop-in を config.env に合わせて同期
SDR_MODE_CUR="$(sudo grep -E '^SDR_MODE=' /etc/sdr-station/config.env 2>/dev/null | tail -n1 | cut -d= -f2 | tr -d ' "' || echo single)"
if [[ "${SDR_MODE_CUR}" == "dual" ]]; then
  sudo rm -f /etc/systemd/system/aprs-igate.service.d/conflicts.conf /etc/systemd/system/dprs-igate.service.d/conflicts.conf
else
  sudo install -d -m 755 /etc/systemd/system/aprs-igate.service.d /etc/systemd/system/dprs-igate.service.d
  printf '[Unit]\nConflicts=dprs-igate.service\n' | sudo tee /etc/systemd/system/aprs-igate.service.d/conflicts.conf >/dev/null
  printf '[Unit]\nConflicts=aprs-igate.service\n' | sudo tee /etc/systemd/system/dprs-igate.service.d/conflicts.conf >/dev/null
fi

sudo systemctl daemon-reload

# 排他制御のため個別サービスは直接 enable せず、タイマー・起動時振分・WebUI を enable
sudo systemctl disable aprs-igate.service dprs-igate.service 2>/dev/null || true
sudo systemctl enable sdr-switch.timer sdr-boot-init.service sdr-webui.service

echo "=== Install complete ==="

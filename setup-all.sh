#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# setup-all.sh
# 新しい Raspberry Pi (Raspberry Pi OS Lite 64-bit 推奨) に
# APRS / D-PRS ステーション＋WebUI と関連アプリ一式をゼロから自動導入するスクリプト
#
# 使い方:
#   cd ~/sdr-station
#   ./setup-all.sh
# ==============================================================================

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SDR_USER:-${SUDO_USER:-$USER}}"
TARGET_GROUP="$(id -gn "$TARGET_USER")"

echo "=========================================="
echo " SDR-Station Full Setup"
echo " Target User : ${TARGET_USER}:${TARGET_GROUP}"
echo " Source Dir  : ${BASE_DIR}"
echo "=========================================="

# メモリ容量に応じて make 並列数を自動調整 (1GB Pi 3 での OOM 防止)
MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)"
if (( MEM_MB < 1500 )); then
  MAKE_JOBS=1
else
  MAKE_JOBS="$(nproc)"
fi
echo "[1/5] Detected RAM: ${MEM_MB} MiB -> build jobs: -j${MAKE_JOBS}"

# 1. 必要パッケージのインストール
echo "[2/5] Installing apt packages (rtl-sdr, direwolf, build dependencies)..."
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  rtl-sdr direwolf git cmake build-essential pkg-config \
  libsndfile1-dev libncurses-dev libpulse-dev libitpp-dev librtlsdr-dev libusb-1.0-0-dev

# 2. mbelib & dsd-fme のビルド・インストール
echo "[3/5] Building and installing mbelib & dsd-fme..."
sudo mkdir -p /usr/local/src
sudo chown "${TARGET_USER}:${TARGET_GROUP}" /usr/local/src

if ! ldconfig -p | grep -q 'libmbe\.so'; then
  if [[ ! -d /usr/local/src/mbelib ]]; then
    git clone --depth 1 -b ambe_tones https://github.com/lwvmobile/mbelib.git /usr/local/src/mbelib
  fi
  mkdir -p /usr/local/src/mbelib/build
  (
    cd /usr/local/src/mbelib/build
    cmake ..
    make -j"${MAKE_JOBS}"
    sudo make install
    sudo ldconfig
  )
else
  echo "  mbelib is already installed; skipping build."
fi

if ! command -v dsd-fme >/dev/null 2>&1; then
  if [[ ! -d /usr/local/src/dsd-fme ]]; then
    git clone --depth 1 https://github.com/lwvmobile/dsd-fme.git /usr/local/src/dsd-fme
  fi
  mkdir -p /usr/local/src/dsd-fme/build
  (
    cd /usr/local/src/dsd-fme/build
    cmake -DCOLORS=OFF -DCOLORSLOGS=OFF ..
    make -j"${MAKE_JOBS}"
    sudo make install
    sudo ldconfig
  )
else
  echo "  dsd-fme is already installed; skipping build."
fi

# 3. 実行ユーザーに plugdev / adm グループを付与 (RTL-SDR と journald 閲覧権限)
echo "[4/5] Configuring user groups, scripts, sudoers, and systemd units..."
sudo usermod -aG plugdev,adm "${TARGET_USER}" 2>/dev/null || true

chmod +x "${BASE_DIR}/install.sh" "${BASE_DIR}/scripts/"*.sh "${BASE_DIR}/scripts/"*.py
SDR_USER="${TARGET_USER}" "${BASE_DIR}/install.sh" "$@"

# ロード済みの DVB-T ドライバがあれば解放
for dev in /sys/bus/usb/drivers/dvb_usb_rtl28xxu/*:*; do
  [[ -e "$dev" ]] && basename "$dev" | sudo tee /sys/bus/usb/drivers/dvb_usb_rtl28xxu/unbind >/dev/null || true
done
sudo modprobe -r dvb_usb_rtl28xxu rtl2832_sdr rtl2832 fc0013 r820t 2>/dev/null || true
sudo udevadm control --reload-rules
sudo udevadm trigger -s usb

# 4. サービス起動
echo "[5/5] Starting timer, WebUI, and boot-init..."
sudo systemctl restart sdr-switch.timer sdr-webui.service
sudo systemctl start sdr-boot-init.service

HOST_NAME="$(hostname)"
FIRST_IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "=========================================="
echo " Setup Complete!"
echo " WebUI: http://${HOST_NAME}.local:8080/"
[[ -n "$FIRST_IP" ]] && echo "        http://${FIRST_IP}:8080/"
echo " Open the WebUI to run the Setup Wizard or monitor station status."
echo " (A reboot is recommended to verify clean boot & driver blacklist.)"
echo "=========================================="

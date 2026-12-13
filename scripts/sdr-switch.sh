#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="${CONFIG_FILE:-/etc/sdr-station/config.env}"
if [[ -f "$CONFIG_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi

SDR_MODE="${SDR_MODE:-single}"
SWITCH_SCHEDULE="${SWITCH_SCHEDULE:-15m}"
USB_RELEASE_WAIT="${USB_RELEASE_WAIT:-3}"
REQUIRE_TIME_SYNC="${REQUIRE_TIME_SYNC:-yes}"
LOCK_FILE="/run/sdr-station-switch.lock"

APRS_DROPIN="/etc/systemd/system/aprs-igate.service.d/conflicts.conf"
DPRS_DROPIN="/etc/systemd/system/dprs-igate.service.d/conflicts.conf"
CAPS_FILE="/run/sdr-station-caps/caps.json"

probe_sdr_caps() {
  if [[ -x /usr/local/bin/sdr-probe.py ]]; then
    mkdir -p "$(dirname "$CAPS_FILE")"
    /usr/local/bin/sdr-probe.py --output "$CAPS_FILE" || true
    # WebUI 実行ユーザーからも再スキャン書き換えできるようグループ/所有権を維持
    if [[ -f /etc/sdr-station/config.env ]]; then
      local grp
      grp="$(stat -c '%G' /etc/sdr-station/config.env 2>/dev/null || true)"
      if [[ -n "$grp" && "$grp" != "root" ]]; then
        chgrp -R "$grp" "$(dirname "$CAPS_FILE")" 2>/dev/null || true
        chmod 775 "$(dirname "$CAPS_FILE")" 2>/dev/null || true
        chmod 664 "$CAPS_FILE" 2>/dev/null || true
      fi
    fi
  fi
}

caps_missing_gains() {
  [[ ! -f "$CAPS_FILE" ]] && return 0
  python3 - "$CAPS_FILE" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    devs = d.get("devices") or []
    # デバイス0件またはゲイン未取得デバイスが残っていれば 0 (missing) を返す
    sys.exit(0 if (not devs or any(not x.get("gains") for x in devs)) else 1)
except Exception:
    sys.exit(0)
PY
}

is_time_synced() {
  local synced
  synced="$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo "no")"
  [[ "$synced" == "yes" ]]
}

is_unconfigured() {
  local ac="${APRS_CALLSIGN:-}"
  local dc="${DPRS_CALLSIGN:-}"
  local pc="${APRS_PASSCODE:-}"
  [[ -z "$ac" || "$ac" == N0CALL* || -z "$dc" || "$dc" == N0CALL* || -z "$pc" || "$pc" == "00000" ]]
}

sync_conflicts_dropin() {
  local changed=0
  if [[ "$SDR_MODE" == "dual" ]]; then
    if [[ -f "$APRS_DROPIN" || -f "$DPRS_DROPIN" ]]; then
      rm -f "$APRS_DROPIN" "$DPRS_DROPIN"
      changed=1
    fi
  else
    if [[ ! -f "$APRS_DROPIN" ]]; then
      mkdir -p "$(dirname "$APRS_DROPIN")"
      printf '[Unit]\nConflicts=dprs-igate.service\n' > "$APRS_DROPIN"
      changed=1
    fi
    if [[ ! -f "$DPRS_DROPIN" ]]; then
      mkdir -p "$(dirname "$DPRS_DROPIN")"
      printf '[Unit]\nConflicts=aprs-igate.service\n' > "$DPRS_DROPIN"
      changed=1
    fi
  fi
  if (( changed == 1 )); then
    systemctl daemon-reload
  fi
}

current_slot_mode() {
  local sched="${SWITCH_SCHEDULE:-15m}"
  local hr=$((10#$(date +%H)))
  local min=$((10#$(date +%M)))
  case "$sched" in
    aprs_only)
      echo "aprs"
      ;;
    dprs_only)
      echo "dprs"
      ;;
    30m)
      if (( min < 30 )); then echo "aprs"; else echo "dprs"; fi
      ;;
    60m)
      if (( hr % 2 == 0 )); then echo "aprs"; else echo "dprs"; fi
      ;;
    15m|*)
      if (( (min >= 0 && min < 15) || (min >= 30 && min < 45) )); then
        echo "aprs"
      else
        echo "dprs"
      fi
      ;;
  esac
}

MODE="${1:-auto}"

# 起動時モード: iGate 起動前に SDR チューナー・対応ゲイン一覧をキャッシュしておく
# (初回未設定時でも WebUI ウィザードに正確なゲインプルダウンを表示できる)
if [[ "$MODE" == "boot" ]]; then
  echo "[sdr-switch] Probing connected RTL-SDR tuner/gain capabilities..."
  probe_sdr_caps
fi

# 未設定 (N0CALL / 00000) のまま APRS-IS へ接続しないよう保護
if is_unconfigured; then
  echo "[sdr-switch] Initial setup is not completed yet (placeholder callsign/passcode detected)."
  echo "[sdr-switch] Please open WebUI http://$(hostname).local:${WEBUI_PORT:-8080}/ to complete setup."
  exit 0
fi

# 起動時モード: 時刻同期が確認できるまでロックを取らずに待機してから切替を行う
if [[ "$MODE" == "boot" ]]; then
  if [[ "$REQUIRE_TIME_SYNC" == "yes" ]]; then
    waited=0
    while ! is_time_synced; do
      if (( waited == 0 || waited % 30 == 0 )); then
        echo "[sdr-switch] Waiting for NTP time synchronization (waited=${waited}s)..."
      fi
      sleep 2
      waited=$((waited + 2))
    done
    echo "[sdr-switch] NTP time synchronized ($(date '+%Y-%m-%d %H:%M:%S'))."
  fi
  MODE="auto"
fi

# 自動切替モード (タイマー発火等): 時刻未同期なら仮時刻での誤起動を防ぐためスキップ
if [[ "$MODE" == "auto" && "$REQUIRE_TIME_SYNC" == "yes" ]]; then
  if ! is_time_synced; then
    echo "[sdr-switch] System clock is not synchronized yet; skipping auto switch."
    exit 0
  fi
fi

exec 200>"$LOCK_FILE"
flock -x 200

sync_conflicts_dropin

# 設定反映モード (WebUI 保存後に呼ばれる)
if [[ "$MODE" == "apply" ]]; then
  echo "[sdr-switch] $(date '+%Y-%m-%d %H:%M:%S') Applying config (SDR_MODE=${SDR_MODE})"
  if [[ "$SDR_MODE" == "dual" ]]; then
    systemctl stop aprs-igate.service dprs-igate.service 2>/dev/null || true
    sleep "$USB_RELEASE_WAIT"
    probe_sdr_caps
    systemctl start aprs-igate.service
    sleep 1
    systemctl start dprs-igate.service
  else
    SLOT="$(current_slot_mode)"
    if [[ "$SLOT" == "aprs" ]]; then
      TARGET="aprs-igate.service"; OTHER="dprs-igate.service"
    else
      TARGET="dprs-igate.service"; OTHER="aprs-igate.service"
    fi
    systemctl stop "$OTHER" "$TARGET" 2>/dev/null || true
    sleep "$USB_RELEASE_WAIT"
    probe_sdr_caps
    systemctl start "$TARGET"
  fi
  exit 0
fi

# Dual-SDR モード: APRS / D-PRS 両方を常時同時稼働
if [[ "$SDR_MODE" == "dual" ]]; then
  case "$MODE" in
    auto)
      echo "[sdr-switch] $(date '+%Y-%m-%d %H:%M:%S') mode=dual(auto) ensuring both services are active"
      if ! systemctl is-active --quiet aprs-igate.service; then
        systemctl start aprs-igate.service
        sleep 1
      fi
      if ! systemctl is-active --quiet dprs-igate.service; then
        systemctl start dprs-igate.service
      fi
      ;;
    aprs)
      echo "[sdr-switch] $(date '+%Y-%m-%d %H:%M:%S') mode=dual restarting aprs-igate.service"
      systemctl restart aprs-igate.service
      ;;
    dprs)
      echo "[sdr-switch] $(date '+%Y-%m-%d %H:%M:%S') mode=dual restarting dprs-igate.service"
      systemctl restart dprs-igate.service
      ;;
    *)
      echo "[sdr-switch] Unknown mode: $MODE (use boot|auto|apply|aprs|dprs)" >&2
      exit 1
      ;;
  esac
  exit 0
fi

# Single-SDR モード: 1本を 15分間隔で排他切替
if [[ "$MODE" == "auto" ]]; then
  MODE="$(current_slot_mode)"
fi

case "$MODE" in
  aprs)
    TARGET="aprs-igate.service"
    OTHER="dprs-igate.service"
    ;;
  dprs)
    TARGET="dprs-igate.service"
    OTHER="aprs-igate.service"
    ;;
  *)
    echo "[sdr-switch] Unknown mode: $MODE (use boot|auto|apply|aprs|dprs)" >&2
    exit 1
    ;;
esac

echo "[sdr-switch] $(date '+%Y-%m-%d %H:%M:%S') mode=single(${MODE}) target=${TARGET} other=${OTHER}"

if systemctl is-active --quiet "$OTHER" || systemctl is-activating --quiet "$OTHER" 2>/dev/null; then
  echo "[sdr-switch] Stopping ${OTHER}..."
  systemctl stop "$OTHER"
  echo "[sdr-switch] Waiting ${USB_RELEASE_WAIT}s for RTL-SDR USB release..."
  sleep "$USB_RELEASE_WAIT"
  # キャッシュ未取得デバイスがあれば USB 解放直後のこのタイミングで補完プローブ
  if caps_missing_gains; then
    probe_sdr_caps
  fi
fi

if systemctl is-active --quiet "$TARGET"; then
  echo "[sdr-switch] ${TARGET} is already running."
else
  echo "[sdr-switch] Starting ${TARGET}..."
  systemctl start "$TARGET"
fi

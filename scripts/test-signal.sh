#!/usr/bin/env bash
set -euo pipefail

# RTL-SDR 初期疎通・ゲイン一覧・438.01MHz / 144.64MHz 信号測定スクリプト

echo "=== 1. RTL-SDR デバイス・対応ゲイン確認 (rtl_test -t) ==="
timeout 5 rtl_test -t 2>&1 || true
echo ""

echo "=== 2. 144.640MHz (APRS 9600bps) 周辺の電力測定 (5秒間) ==="
rtl_power -f 144.60M:144.70M:5k -g 19.7 -i 5 -1 - 2>/dev/null || echo "rtl_power failed on 144.64M"
echo ""

echo "=== 3. 438.010MHz (D-STAR DV シンプレックス) 周辺の電力測定 (5秒間) ==="
rtl_power -f 437.96M:438.06M:5k -g 19.7 -i 5 -1 - 2>/dev/null || echo "rtl_power failed on 438.01M"
echo ""

echo "=== 完了 ==="

# SDR-Station (APRS / D-PRS iGate + WebUI)

Raspberry Pi（Pi 3 / Pi 4 / Pi 5 / Pi Zero 2 W・64-bit Raspberry Pi OS Lite）と **RTL-SDR 1本または2本** を使い、APRS Rx-only iGate（`rtl_fm` + `direwolf`）と D-PRS Rx-only iGate（`rtl_fm` + `dsd-fme` + `dprs-uploader.py`）を自動運用・監視できるシステムです。

## 主な機能

- **1本運用（`single` モード：自動切替 15/30/60分 または固定運用）**:
  - WebUI から **15分・30分・60分間隔の自動切替**、または **APRS 固定 / D-PRS 固定** を選択可能（切替時は USB 解放待ち 3 秒＋`Conflicts=` 排他制御）。
- **2本・同時常時運用（`dual` モード）**:
  - RTL-SDR を2本接続すると、WebUI から `dual` モードへ切り替えて APRS・D-PRS を同時に常時受信可能。
- **起動時の NTP 時刻同期待機**:
  - RTC を持たない Pi でも、`timedatectl` で NTP 同期完了（`NTPSynchronized=yes`）を確認してから起動するため、仮時刻での誤動作を防止。
- **超軽量 WebUI（Python 3 標準ライブラリのみ・追加依存なし）**:
  - **初回セットアップウィザード**: ブラウザ上からステップ形式でコールサイン・APRS-IS パスコード・現在地・周波数・SDR 構成を対話設定可能。
  - **統合受信局リスト**: APRS / D-PRS / D-STAR の受信局を最新順で混在表示（自局からの距離・方位を自動計算、`aprs.fi` へ直接リンク）。
  - **運用操作**: 接続中 RTL-SDR 一覧（チューナー自動判別・対応ゲインのプルダウン連動＋自動 AGC 選択・空き SDR 再スキャン）、リアルタイムログ、手動切替、安全な再起動 / シャットダウン。
- **個人情報をリポジトリに含めない設計**:
  - リポジトリ内にはダミー値（`N0CALL-10` / `N0CALL-I` / `00000` / 東京駅座標）のみを含み、実設定はローカルの `/etc/sdr-station/config.env`（`chmod 640`）にのみ保存されます。未設定のままでは APRS-IS へ接続しない安全ガード付きです。

---

## 動作環境

- Raspberry Pi 3 / 4 / 5 / Zero 2 W（Raspberry Pi OS Lite 64-bit / Debian 12・13 系）
- RTL-SDR USB ドングル 1本 または 2本（2本同時運用時は 5V/2.5A〜3A の安定した電源またはセルフパワー USB ハブ推奨）
- インターネット接続（NTP 時刻同期および APRS-IS 接続用）
- `sudo` 権限を持つログインユーザー

---

## クイックスタート（新規導入）

### 1. リポジトリを取得してセットアップを実行

```bash
git clone https://github.com/<your-account>/sdr-station.git ~/sdr-station
cd ~/sdr-station
./setup-all.sh
```

`setup-all.sh` は以下を自動実行します：
1. `rtl-sdr`・`direwolf`・ビルド依存パッケージの `apt` 導入
2. `mbelib` と `dsd-fme` の自動ビルド（メモリ 1.5GB 未満では OOM 防止のため自動で `make -j1`）＆インストール
3. DVB-T ドライバのブラックリスト化（`/etc/modprobe.d/blacklist-rtlsdr.conf`）とアンロード
4. 実行ユーザーへの `plugdev` / `adm` グループ付与と、WebUI 用最小権限 `sudoers` の設定
5. 初回設定方式の選択（WebUI ウィザード or ターミナル対話入力）と `systemd` ユニットの有効化・起動

### 2. WebUI の対話型ウィザードで初期設定（おすすめ）

1. ブラウザで `http://<Piのホスト名>.local:8080/` を開きます。
2. 未設定状態（`N0CALL` / `00000`）を検知して **「🚀 初回セットアップウィザード」** が自動で開きます。
3. 以下の 4 ステップを入力して **「💾 保存して運用を開始」** を押します：
   - **Step 1**: APRS / D-PRS コールサイン、**APRS-IS パスコード**、接続先サーバ（既定 `asia.aprs2.net:14580`）
   - **Step 2**: 設置場所（Google マップの `緯度, 経度` をそのまま貼り付け可能）
   - **Step 3**: 周波数（`144.64M / 9600bps` または `144.66M / 1200bps` プリセットあり）、D-PRS 周波数（既定 `438.01M`）、SDR 本数・ゲイン
   - **Step 4**: 確認して保存（即座に `/etc/sdr-station/config.env` へ書き込まれ、iGate が起動します）
4. 最後に WebUI から一度 **「🔄 再起動 (Reboot)」** を行い、通電後の自動起動を確認してください。

※ ターミナルから対話形式で再設定したい場合は `./install.sh --reconfigure` を実行してください。

---

## `sudo` 設定とセキュリティについて

### 1. セットアップ時の `sudo` 権限
`./setup-all.sh` および `./install.sh` は、パッケージ導入・`/etc/sdr-station/config.env` 作成・`/etc/systemd/system/` 配置・`/etc/sudoers.d/` 設定のために `sudo` を使用します。実行するユーザーは `sudo` グループに所属している必要があります。

### 2. WebUI 用の最小権限 `sudoers`（`/etc/sudoers.d/020_sdr-webui`）
WebUI（`sdr-webui.service`）は非 root ユーザー（既定 `pi`、またはセットアップ実行ユーザー）で動作します。再起動後や長時間運用後もブラウザから「設定保存」「手動切替」「再起動 / シャットダウン」をパスワード入力なしで行えるよう、`install.sh` が [config/sudoers-sdr-webui](config/sudoers-sdr-webui) をもとに `/etc/sudoers.d/020_sdr-webui`（`chmod 440`）を自動配置し、`visudo -cf` で構文検証します。

許可されるコマンドは以下の必要最小限のみです（`<USER>` / `<GROUP>` は導入時に自動展開）：

```sudoers
<USER> ALL=(root) NOPASSWD: /usr/local/bin/sdr-switch.sh aprs
<USER> ALL=(root) NOPASSWD: /usr/local/bin/sdr-switch.sh dprs
<USER> ALL=(root) NOPASSWD: /usr/local/bin/sdr-switch.sh auto
<USER> ALL=(root) NOPASSWD: /usr/local/bin/sdr-switch.sh apply
<USER> ALL=(root) NOPASSWD: /usr/bin/install -m 640 -o root -g <GROUP> /tmp/sdr-config-*.env /etc/sdr-station/config.env
<USER> ALL=(root) NOPASSWD: /usr/bin/cp -a /etc/sdr-station/config.env /etc/sdr-station/config.env.bak
<USER> ALL=(root) NOPASSWD: /sbin/reboot
<USER> ALL=(root) NOPASSWD: /sbin/shutdown -h now
```

- **手動で確認する場合**: `sudo cat /etc/sudoers.d/020_sdr-webui`
- **WebUI からの管理操作を無効化したい場合**: `sudo rm /etc/sudoers.d/020_sdr-webui`（監視・ログ閲覧・受信局リスト表示のみ引き続き利用できます）

### 3. 秘密情報とネットワーク公開に関する注意
- **APRS-IS パスコード保護**: パスコードは `/etc/sdr-station/config.env`（`root:<GROUP>`, `chmod 640`）にのみ保存されます。WebUI の API レスポンスにも平文のパスコードは出力しません。
- **LAN 内限定での利用**: WebUI（ポート `8080`）は家庭内 LAN からの管理を前提としています。ルーターのポート開放等でインターネットへ直接公開しないでください（外部からアクセスしたい場合は Tailscale や WireGuard 等の VPN 経由を推奨します）。

---

## ファイル構成

```text
sdr-station/
├── LICENSE                        # MIT License
├── README.md                      # 本ドキュメント
├── .gitignore                     # 実設定・キャッシュの誤コミット防止
├── setup-all.sh                   # パッケージ導入〜ビルド〜初期設定の全自動スクリプト
├── install.sh                     # スクリプト・systemd・sudoers 配置スクリプト
├── config/
│   ├── config.env.template        # 設定テンプレート（ダミー値のみ）
│   ├── blacklist-rtlsdr.conf      # DVB-T ドライバ無効化設定
│   ├── sudoers-sdr-webui          # WebUI 用最小権限 sudoers テンプレート
│   └── tmpfiles-sdr-station.conf  # SDR ゲインキャッシュ用 /run ディレクトリ定義
├── scripts/
│   ├── run-aprs-igate.sh          # rtl_fm + direwolf 起動ラッパ
│   ├── run-dprs-igate.sh          # rtl_fm + dsd-fme + dprs-uploader 起動ラッパ
│   ├── dprs-uploader.py           # D-STAR Slow Data 再構成 & APRS-IS アップローダ
│   ├── sdr-probe.py               # RTL-SDR チューナー種別・対応ゲイン自動取得ツール
│   ├── sdr-switch.sh              # NTP同期待機・single/dual切替・Conflicts管理
│   ├── sdr-webui.py               # 監視・受信局リスト・設定・電源操作 WebUI
│   └── test-signal.sh             # RTL-SDR 受信・ノイズフロア測定ツール
└── systemd/
    ├── aprs-igate.service
    ├── dprs-igate.service
    ├── sdr-switch.service
    ├── sdr-switch.timer
    ├── sdr-boot-init.service
    └── sdr-webui.service
```

---

## よく使う運用コマンド

```bash
# 稼働状態・タイマー確認
systemctl status aprs-igate.service dprs-igate.service sdr-switch.timer sdr-webui.service --no-pager
systemctl list-timers sdr-switch.timer

# ログ確認
journalctl -u aprs-igate.service -f
journalctl -u dprs-igate.service -f
journalctl -u sdr-switch.service -n 20

# 2本運用時に同型ドングルのシリアル番号を書き換えて固定する場合（サービス停止後に実行）
# rtl_eeprom -d 1 -s DPRS0001
```

## License

[MIT License](LICENSE)

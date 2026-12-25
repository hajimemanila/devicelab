# Fleet・ヘルス運用ランブック（`docs/ops/fleet-and-health-runbook.md`）

## 1. 端末体制（ロール基準構成）

| 区分 | 端末ロール（シリアル末尾プレースホルダ） | OS | 役割・接続 |
| --- | --- | --- | --- |
| **ホスト常時接続** | iOS スマートフォン (`<ios-phone-tail>`) | iOS | ローカルホスト常時 USB 接続（WDA） |
| **ホスト常時接続** | iPadOS タブレット (`<ipados-tablet-tail>`) | iPadOS | ローカルホスト常時 USB 接続（WDA） |
| **ホスト常時接続** | Android スマートフォン (`<android-phone-tail>`) | Android | ローカルホスト常時 USB 接続（ADB） |
| **リモート観測用** | ポータブル Android スマートフォン | Android | リモート実戦観測・ドッグフーディング |
| **リモート観測用** | ポータブル Android タブレット | Android | リモート実戦観測・ドッグフーディング |

## 2. 正常台数基準と差分切り分け
- **ホスト常時接続フリートの正常オンライン数**: `GET /api/health` / `GET /api/devices` で **構成済み常時接続台数（例: `N` 台）** がすべて `idle` であること。
- **一時的な台数差分**: リモート観測用端末の着脱に伴う台数増減は想定内の差分であり、障害ではありません。
- **構成済み常時接続台数を下回った場合の Read-Only 一次切り分け**:
  1. `GET http://127.0.0.1:8801/api/health` と `GET http://127.0.0.1:8801/api/devices` で欠落端末を特定。
  2. **Android（`<android-phone-tail>` 等）**: `adb devices -l` で `device` / `unauthorized` / `offline` を確認。
  3. **iOS / iPadOS**: WDA 応答状態（不通時はワイヤ `ErrorCode` `driver_wda_unavailable` に対応する障害分類 `DRIVER_WDA_UNAVAILABLE` か）と `/tmp/devicelab_wda_map.json` を確認。
     - **再起動後の LaunchAgent 依存前提**: `com.devicelab.wda` / `com.devicelab.iwdp` / `com.devicelab.server` / `com.devicelab.ws-scrcpy` が `launchctl list` に載り、`/tmp/devicelab_wda_map.json` の `wda_url`（例: `http://127.0.0.1:8100/status`, `8101/status`）が応答することを確認する。
     - **`wda_missing_tails` 発生時の確認ポイント**: `/tmp/devicelab-wda.err.log` で `Unhealthy WDA child detected` の再起動ループがないか、および `/tmp/devicelab-wda.log` に `Developer App Certificate is not trusted` / `invalid code signature`（無料証明書の再信頼・再署名切れ）が出ていないか確認する。該当時は実機側 **設定 → 一般 → VPNとデバイス管理** でデベロッパ App 証明書を信頼する。

## 3. 禁止操作（無断実行の禁止・安全ガード）
以下は **無断実行の禁止** 事項です。復旧が必要な場合は必ず **Section 4（障害分類別リカバリ手順）** の承認済み手順に従ってください。
- `uhubctl` による電源操作（`-a off/on/cycle` 等）の無断実行禁止（特に `<ganged-hub-id>` のような `ganged` ハブ配下は全端末道連れ切断になる）。
- `adb kill-server`・無断のサービス再起動（`restart_service.sh` / `launchctl kickstart`）禁止。
- `com.devicelab.wda` / `ws-scrcpy` の巻き込み再起動禁止。
- ログ・レポートへの生シリアル（末尾 4 桁超）・ホスト絶対パス・トークン・LAN/Tailscale IP の出力禁止。

## 4. 障害分類別リカバリ手順

> **運用分類ラベルとワイヤ `ErrorCode` の区別**:
> - **手動オペレーション分類ラベル（ログ／API ペイロードの `error_code` には出現しない）**: `AUTH_TRUST_REQUIRED`（§4.1）、`ENUM_LOST`（§4.3）、`API_DOWN`（§4.4）は、インシデント切り分け用の手動分類タグです。
> - **ワイヤ `ErrorCode`（小文字 snake_case）**: §4.2 の `DRIVER_WDA_UNAVAILABLE` は、バックエンド（`backend/core/errors.py`）が返す小文字ワイヤ値 `driver_wda_unavailable` に対応します。
> - 全 20 種のワイヤ `ErrorCode`・既定 `retryable`・リカバリ指針の正本は [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](../CURRENT_ARCHITECTURE_AND_MCP.md) §2.5 を参照してください（本書では重複定義しません）。

### 4.1 `AUTH_TRUST_REQUIRED`（手動運用分類ラベル：iOS 証明書未信頼）
- **検知条件（手動分類 `ENUM_LOST` との分離）**:
  - `/tmp/devicelab-wda.log` 上に `Developer App Certificate is not trusted` / `invalid code signature` / `SBMainWorkspace Security` が出力されていること。
  - `IOUSB` / `idevice_id -l` には対象端末（`<ios-phone-tail>` / `<ipados-tablet-tail>`）が存在していること。
- **Kickstart 抑止（サーキットブレーカ）**:
  - 検知時は `com.devicelab.wda` の自動再起動および手動 `launchctl kickstart` を抑止する（ログ上書き・他端末セッション巻き込み防止）。
- **ログ採取・縮退運用**:
  - WDA ログ末尾・`idevice_id` 列挙・`/api/health`・WDA マップを Read-Only で 1 回のみ抽出（シリアルは末尾 4 桁のみ）。
  - 対象 iOS の LiveTouch / WDA 依存 Automation は即フェイルクローズし、フリート全体は `DEGRADED`（Android 端末 `<android-phone-tail>` の ADB 系統と台帳読み書きは継続）。
- **実機信頼後の単発再起動・完了判定**:
  1. 現地で **設定 → 一般 → VPNとデバイス管理** からデベロッパ App 証明書を信頼する。
  2. 信頼完了後に初めて、承認のもと `com.devicelab.wda` を **1 回のみ** 再起動する（`launchctl kickstart -k gui/<uid>/com.devicelab.wda`）。
  3. `/tmp/devicelab_wda_map.json` の各 `wda_url`（`/status`）が HTTP `200` を返し、`wda_missing_tails` が空になった時点で復旧完了とする。

### 4.2 `DRIVER_WDA_UNAVAILABLE`（ワイヤ `error_code`: `driver_wda_unavailable`／証明書以外での WDA 不通）
- **検知条件**:
  - `IOUSB` / `idevice_id -l` に対象端末は存在するが、`/status` が `200` 以外／接続拒否で、かつログに `AUTH_TRUST_REQUIRED` シグナルが無いこと（MCP / Fleet 応答では小文字 `error_code: "driver_wda_unavailable"` として返却）。
- **1 回限りの再起動手順**:
  1. `/tmp/devicelab-wda.err.log` と `/tmp/devicelab-wda.log` 末尾を確認し、再起動ループの停止根拠を記録する。
  2. 明示承認後、`com.devicelab.wda` のみを **1 回限り** 再起動する（`com.devicelab.server` / `ws-scrcpy` は触らない）。
- **他端末非巻き込み確認**:
  - 他の稼働中 iOS 端末の `wda_url/status` および Android 端末（`<android-phone-tail>`）の `/api/devices` 状態（`idle`）が維持されていることを確認する。

### 4.3 `ENUM_LOST`（手動運用分類ラベル：物理断・USB 未列挙）
- **切り分け手順**:
  1. `ioreg -p IOUSB -w0 -l`、`idevice_id -l`、`adb devices -l` で OS 層からの消失を確認する。
  2. `uhubctl`（引数なし・Read-Only）で上流ハブの `ppps` / `ganged` 属性を確認する。
- **`ganged` ハブ除外・対象ポート限定 VBUS サイクル条件**:
  - `<ganged-hub-id>` のような **`ganged`** ハブに対する電源操作は全端末道連れ切断となるため **厳禁**。
  - 対象ポートが **`ppps`**（例: `<ppps-hub-id>`）で他端末への影響がないと確定し、かつ明示承認がある場合のみ、対象ポート限定の VBUS サイクル（`uhubctl -l <hub> -p <port> -a cycle`）を 1 回だけ検討する。
  - 非対応（`ganged` / ルート直結ポート / ケーブル物理断疑い）の場合はリモート操作を止め、**要現地介入**（ケーブル／ポート交換・端末再起動）へエスカレーションする。

### 4.4 `API_DOWN`（手動運用分類ラベル：`:8801` 不通）
- **ログ確認と単発復旧**:
  1. `launchctl list` で `com.devicelab.server` の生存・終了コードを確認し、`~/Library/Logs/devicelab.err.log` の末尾を確認する（シリアル・トークン・絶対パスはマスク）。
  2. 明示承認後、`./scripts/restart_service.sh` で `com.devicelab.server` のみを **1 回限り** 再起動する。
     - `./scripts/restart_service.sh` は `com.devicelab.server` がロード済みなら `launchctl kickstart -k` を実行し、未ロード時のみ `launchctl bootstrap` にフォールバックする。LaunchAgent plist の環境変数を編集した場合は `kickstart -k` では反映されないため、`plutil -lint` 検証後に `launchctl bootout` → `launchctl bootstrap` を実行すること。
- **復帰後のヘルス再確認**:
  - `GET http://127.0.0.1:8801/api/health` が HTTP `200` を返し、`GET http://127.0.0.1:8801/api/devices` で構成済みの期待台数が列挙されることを確認する。

## 5. iOS / WDA ホットプラグ運用契約（`scripts/start_wda.sh`）

複数台の iOS / iPadOS 実機を常時接続で運用するための `scripts/start_wda.sh --foreground` の正本契約です（**原則非接触ファイル**であり、明示承認および実機検証なしに改変しないこと）。

- **macOS 標準 Bash 3.2 互換**: `/bin/bash`（Bash 3.2）互換を維持し、`declare -A` 等の Bash 4+ 構文を使用しない。
- **USB ホットプラグ監視（5 秒間隔）**: `idevice_id -l` を 5 秒間隔で定期監視し、新規接続は自動起動、切断は対象端末のみ停止する。接続 `0` 台時も終了せず `{}` マップを出力して待機継続する。
- **端末別 DerivedData 分離**: `xcodebuild` に `-derivedDataPath "/tmp/devicelab-wda-dd/<udid>"` を付与し、複数 iOS 端末同時起動時の DerivedData ロック競合を回避する。
- **端末独立の状態管理・ポート割当・単体自己修復**: `/tmp/devicelab-wda-state/<udid>/` で PID とポートスロットを独立管理し、未使用の最小スロット（`8100+idx` / `9100+idx`）を割当てる。1 台の子プロセス異常終了時も正常稼働中の他端末を道連れにせず、対象端末のみ `stop_device` → `start_device` で自己修復する。
- **無再起動ホットリロード**: `/tmp/devicelab_wda_map.json` を一時ファイル（`${WDA_MAP_FILE}.tmp.$$`）経由の `mv -f` アトミック置換で更新し、`backend/wda_proxy.py` が `os.stat()`（`path` / `st_mtime_ns` / `st_size`）変化を検知して即時リロードする。通常の USB 抜き差し・ポート移動で `com.devicelab.wda` / `com.devicelab.server` の手動再起動は不要。
- **再起動後の確認ポイント**: `com.devicelab.wda` が起動しているにもかかわらず `wda_missing_tails` や `Empty reply from server` が続く場合は、Section 4.1（`AUTH_TRUST_REQUIRED`）に従い `/tmp/devicelab-wda.log` で証明書未信頼を確認し、実機側 **設定 → 一般 → VPNとデバイス管理** で再信頼を行う。

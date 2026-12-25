# Fleet・ヘルス運用ランブック（`docs/ops/fleet-and-health-runbook.md`）

## 1. 端末体制（2026-12-27〜2027-01-02 郊外滞在基準）

| 区分 | 端末名 | OS | 役割・接続 |
| --- | --- | --- | --- |
| **留守番（3台）** | iPhone 12 Pro (`...003A`) | iOS | M4 Mac mini 常時 USB 接続（WDA） |
| **留守番（3台）** | M1 iPad (`...A01E`) | iPadOS | M4 Mac mini 常時 USB 接続（WDA） |
| **留守番（3台）** | Xiaomi 15 (`...5d00`) | Android | M4 Mac mini 常時 USB 接続（ADB） |
| **持ち出し（2台）** | Redmi Note 17 Pro Max | Android | 郊外リモート実戦検証 |
| **持ち出し（2台）** | Xiaomi Pad mini | Android | 郊外リモート実戦検証 |

## 2. 正常台数基準と差分切り分け
- **留守番期間の正常オンライン数**: `GET /api/health` / `GET /api/devices` で **`3` 台**（留守番 3 台がすべて `idle`）。
- **過去の `4` 台表示との差分**: 持ち出し 2 台の離脱に伴う正常な減算であり、障害ではありません。
- **`3` 台未満になった場合の Read-Only 一次切り分け**:
  1. `GET http://127.0.0.1:8801/api/health` と `GET http://127.0.0.1:8801/api/devices` で欠落端末を特定。
  2. **Android（Xiaomi 15）**: `adb devices -l` で `device` / `unauthorized` / `offline` を確認。
  3. **iOS / iPadOS**: WDA 応答状態（不通時は `DRIVER_WDA_UNAVAILABLE` 分類か）と `/tmp/devicelab_wda_map.json` を確認。

## 3. 禁止操作（安全ガード）
- `uhubctl` による電源操作（`-a off/on/cycle` 等）の無断実行禁止（特に `2-1` 配下ハブは `ganged` のため全端末道連れ切断になる）。
- `adb kill-server`・無断のサービス再起動（`restart_service.sh` / `launchctl kickstart`）禁止。
- `com.devicelab.wda` / `ws-scrcpy` の巻き込み再起動禁止。
- ログ・レポートへの生シリアル（末尾 4 桁超）・ホスト絶対パス・トークン・LAN/Tailscale IP の出力禁止。

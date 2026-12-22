# DeviceLab

**モバイル実機向けのハイブリッド Computer-Use ハーネス（Physical Device Execution Harness）** です。LLM / エージェントと物理端末（Android・iOS・iPadOS）の間に位置し、**俯瞰・即応 HITL コックピット（Core 1：`Overview`）** と **異 OS・多台数 Callable MCP / Fleet 基盤（Core 2）** を両立します（`Web QA` / `Notify` / `Native` / `Vision` / `Automation` / `Hardware` は明示起動モジュール、Phase 1–9 Batch 1・USB ホットプラグ基盤実装済み）。

> 「AI に毎回スクリーンショットを見せて座標を叩かせる」のではなく、観測の圧縮・決定論的ツール呼び出し・機密隔離・物理層ライフサイクル管理をハーネス側で肩代わりします。

## Why Callable MCP Harness over Raw Computer-Use

生画像ベースの GUI 推論（Computer-Use）は、多段操作の往復遅延・トークン爆発・描画揺れ・OTP 露出・接続断に弱い構造を持ちます。DeviceLab は以下 4 層でこれらの弱点を解消します。

| 層 | Raw Computer-Use の弱点 | DeviceLab ハーネスのアプローチ |
| --- | --- | --- |
| **Observation（観測の正規化）** | 毎ステップ生画像を LLM へ送信しトークン消費・誤認識が増大 | 構造化 UI ツリー・dHash 差分（`get_screen_delta`）・Apple Vision OCR 座標 JSON（`get_semantic_view`）で変化量のみを軽量取得 |
| **Action（操作の決定論化）** | ホーム復帰→起動→探索→タップの多段スクショ往復と遅延、ソフトキーボード誤タップ | `open_deep_link` / `batch_actions`（全 11 アクション）/ `run_native_workflow`（全 13 アクション）/ `tap_ocr_text`・`scroll_to_ocr_anchor`（`observe_delta` 対応）/ `input_text_safe` により 1 コール化・OS 差異吸収 |
| **Guardrails（安全境界・機密隔離）** | OTP や破壊的操作・危険入力の境界が曖昧 | `{{otp}}` のローカル展開による AI 非露出、`Authorization: Bearer <token>`、`DEVICELAB_ALLOW_WRITE` / `DEVICELAB_ALLOW_SHELL` ゲート、失敗時の単一 HITL 発火 |
| **Lifecycle（物理層の隠蔽）** | ケーブル瞬断・WDA 競合・再起動を AI が対処不能 | `scripts/start_wda.sh` の 5 秒 USB ホットプラグ監視、端末別 DerivedData 分離、WDA マップのアトミック更新と無再起動ホットリロード |

## Self-Evolving Loop (Dogfooding -> Tests-Only PR -> Surgical Fix)

実機ドッグフーディングと自動トリアージで弱点を切り分け、**Tests-Only PR で潜在欠陥を顕在化させてから最小差分の外科的修正へ繋ぐ** 自己進化サイクルで品質を維持しています。

```mermaid
flowchart TB
  subgraph CYCLE["自己進化ループ（Dogfooding x Stitch Loop x CI）"]
    direction LR
    S1["1. 実機ドッグフーディング<br/>& Read-Only 監査"]
    S2["2. 直列トリアージ<br/>(同一ファイル衝突を排除)"]
    S3["3. Tests-Only PR<br/>(Stitch Loop 自動生成)"]
    S4["4. 潜在欠陥の顕在化<br/>(テストが実バグを検知)"]
    S5["5. 外科的 Hotfix<br/>(最小差分・非接触保護)"]
    S6["6. CI / 本番反映<br/>& 次ループ基準更新"]

    S1 --> S2 --> S3 --> S4 --> S5 --> S6
    S6 -->|"新ベースラインで再監査"| S1
  end

  subgraph TH["Phase 11-12 実証ログ（TH-01 ~ TH-08）"]
    direction TB
    T1["Tests-Only PR #174 ~ #181<br/>TH-04 #174: ActionHistoryStore<br/>TH-03 #175: Native Workflow (+395 lines)<br/>TH-02 #176: WDA Proxy<br/>TH-01 #177: Fleet Batch v2<br/>TH-06 #178: Dogfood API<br/>TH-05 #179: Dogfood Capture<br/>TH-07 #180: Android Alert<br/>TH-08 #181: ActionPulseStore"]
    T2["顕在化した実欠陥 10 件の修正（Batch 1-4）<br/>Batch 1 (f692d96 / 270e973): Store 2件<br/>Batch 2 (b7dcd0c): WDA Proxy 3件<br/>Batch 3 (2b96130): Fleet 2件<br/>Batch 4 (e9d8f46): API Server 3件"]
    T1 --> T2
  end

  S3 -.-> T1
  S5 -.-> T2
  T2 -->|"Loop 3 へ接続<br/>PR #182 (LP-04) / PR #183 (LP-01)"| S6
```

| ID | 対象（弱点仮説） | 状態 | Tests-Only PR | 顕在化・関連修正 |
| --- | --- | --- | --- | --- |
| TH-01 | Fleet batch actions v2 failure tests | Merged (P1) | PR #177 | Batch 3 (`2b96130`): fleet 欠陥 2 件修正 |
| TH-02 | WDA proxy alert / snapshot paths | Merged (P1) | PR #176 | Batch 2 (`b7dcd0c`): wda_proxy 欠陥 3 件修正 |
| TH-03 | Native workflow validation & contracts | Merged (P1) | PR #175 | +3 テスト関数 / +395 行（Tests Only 遵守） |
| TH-04 | ActionHistoryStore edge-case coverage | Merged (P1) | PR #174 | Batch 1 (`f692d96` / `270e973`): store 欠陥 2 件修正 |
| TH-05 | Dogfood capture corrupt state handling | Merged (P2) | PR #179 | `tests/test_dogfood_capture.py` 決定論契約追加 |
| TH-06 | Dogfood API security & malformed inputs | Merged (P2) | PR #178 | Batch 4 (`e9d8f46`): api_server 欠陥 3 件修正 |
| TH-07 | Android alert handler edge cases | Merged | PR #180 | `tests/test_system_alert_guard.py` 境界テスト追加 |
| TH-08 | ActionPulseStore edge cases & deletion | Merged | PR #181 | Batch 1 (`f692d96` / `270e973`) 済＋単体テスト拡充 |

## Quickstart (Mock Mode / No Physical Device Required)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Start API + Dashboard UI on http://127.0.0.1:8801 (port 8799 is never used)
DEVICELAB_DRIVER=mock uvicorn backend.api_server:app --host 127.0.0.1 --port 8801
```

## Cockpit Modes, Notifications UI & Stream Deck / Hotkey Focus

- **デフォルトモード**: 初回ロード時は `overview`（Core 1 俯瞰グリッド＋Live Touch HITL）で起動し、`Web QA` ツールバーや通知モーダルはコア画面へ常駐しません。
- **モード切替**:
  - URL クエリ: `?mode=overview` / `?mode=qa` / `?mode=fleet`
  - グローバルホットキー: `Ctrl+Alt+Shift+O`（`overview`）、`Ctrl+Alt+Shift+Q`（`qa`）、`Ctrl+Alt+Shift+D`（`fleet`）
- **明示起動 Notifications トリアージ UI**:
  - 右側 Inspector の `Live Touch` パネル内 `Notifications` ボタン（または Live Touch モーダルのショートカットポップオーバー内 `Notifications (OTP / トリアージ)`）から開いた場合のみ `GET /api/devices/{serial}/notifications` を取得し、検索・`OTP only` 絞り込み・OTP バッジクリックコピーを提供します。
- **外部フォーカス API（Stream Deck / AutoHotkey 連携）**:
  - `POST /api/cockpit/focus`（`Authorization: Bearer <token>` 必須）へ `{ "action": "live_touch" | "close_live_touch" | "select" | "mode" | "layout", "serial"?, "slot"?, "mode"?, "layout"? }` を送信すると、`WS /ws/events` 経由で `cockpit_focus` がブロードキャストされ、UI フォーカス・Live Touch・モード／レイアウトが即時切り替わります。
- **Phase 4 通知・ネイティブ巡回 API**:
  - `GET /api/devices/{serial}/notifications`（`package` / `query` / `regex` / `otp_only` / `limit`）
  - `POST /api/devices/{serial}/notifications/wait`（`Authorization: Bearer <token>` 必須）
  - `POST /api/devices/{serial}/native-workflow`（`Authorization: Bearer <token>` 必須、`{{otp}}` 展開・全 **9 アクション**［`open_app`, `wait_for_element`, `tap_element`, `input_text`, `wait_for_notification`, `keyevent`, `wait_for_settled`, `tap_ocr`, `scroll_to_ocr`］・失敗時単一 HITL 発火）
- **Phase 5–7 Vision Assist, Delta Observation, Dynamic Watchers & Automation 基盤**:
  - ローカル Apple Vision OCR v2（`backend/automations/ocr_vision.py`：`~/.devicelab/bin/devicelab-vision-ocr-v2`、`--json` 指定時 `["ja-JP", "en-US"]` 座標付き JSON、`DEVICELAB_DRIVER=mock` では決定論的ダミー `OcrBox`）と、Pillow + 標準ライブラリのみの純粋画像解析ヘルパー（`backend/automations/vision_assist.py`）。
  - dHash + UI 要素差分による軽量状態変化検知（`get_screen_delta`、`update_baseline` 制御対応）と、操作後の差分観測統合（`observe_delta`）。
  - プラグイン式 Automation Runner / Registry（`backend/automations/`、同梱例 `the_tower_watch` の Wave ラベル OCR ＆ Gem 発光枠独立カウント判定）。
  - **Phase 7 動的ウォッチャー＆共有イベント Inbox**: JSON 宣言による 5 トリガー（`ui_element` Accessibility-First ＋ `ocr_match` / `ocr_absent` / `stagnant` / `notification`）・5 アクション・ReDoS 検証（`validate_safe_regex`）・ROI 逆写像・TTL / `one_shot` / `debounce_hits` を備えた `watchers.py`、SQLite WAL 共有イベント Inbox（`event_store.py`、SEP-3415 互換 `poll_automation_events`・OTP スクラブ）、非干渉ガード（`skipped_locked` / `skipped_hitl` / `skipped_human_active`）、シリアル単位の並列実行、および `automations_state.json` の `os.stat()` ホットリロード（Active `api_server.py` / Passive `mcp_server.py` 分離）。
  - **Phase 7.5 Watchers & Events コックピット UI**: Inspector の `Automation` アコーディオン内 `#btnOpenWatchersModal` から明示起動する `#watchersModal`（閉時は `/api/automations/events` 非ポーリング）、Overview タイル軽量バッジ（`.watcher-tile-badge` / 直近スキップ理由）、単体／端末単位の緊急 Disarm（Bearer 認証必須）、および最小メタデータ WS `automation_updated` によるリアルタイム同期。
  - **Phase 8 iOS WDA ネイティブ完全配線・汎用プリミティブ・Stall Circuit Breaker**: `IosWebKitDriver` を WDA レジストリへ完全配線（`open_app` / `get_ui_tree` WDA XML パース / `tap_element` / `tap_coordinates` / `swipe` / `input_text_safe`、再入可能 `tree_snapshot_scope()` による `snapshotMaxDepth` 動的切替＆要素系 404 セッション誤爆防止）、`Fleet` での `unsupported_*` サイレント No-Op 根絶（Fail-Loud）、汎用 `set_picker_value` 3 段階ハイブリッド収束（iOS `XCUIElementTypePickerWheel` / Android `NumberPicker` / `run_native_workflow` `set_picker` 含む 10 アクション）、および `Fleet` 汎用 Stall Circuit Breaker（連続無変化／同一操作無変化 3 回で遮断）。
  - **Phase 8.1 汎用ピッカーフォーマット正規化（`e839020`）**: `set_picker_value` へ数値ゼロ埋め／接辞フォーマット正規化候補トライ・距離別初期オフセット（オーバーシュート時反転縮小）・`current_value` / `format_hint` 応答返却を追加（特定アプリ・ロケール非依存）。
  - **Phase 8.2 リアルタイム視覚フィードバック `action_pulse`（`39c0b68` / `af8b187`）**: 自動操作の正規化座標（`0..100`）とスワイプ軌跡を SQLite WAL クロスプロセス中継（`action_pulses.db`）および `WS /ws/events` 経由で配信し、Overview / Fleet タイルと iOS Live Touch へ独立 `.action-pulse-layer`（ネオングロー／リップル・上限 6 件・自動破棄・生テキスト非含有）として描画。
  - Android Overview `F5` リロードは Chrome / Firefox 共通の `KEYCODE_REFRESH` へ一本化（非ゼロ終了時のみ `KEYCODE_F5` フォールバック、`com.discord` の `skipped_push_app` 維持）。
- **初期 URL ディープリンク**:
  - `/?focus=<serial>&live_touch=1` または `/?slot=<1-9>&live_touch=1` で起動直後に該当端末の Live Touch を 1 回のみ自動オープンします。

## MCP Server (`8802`)

```bash
# stdio mode (Core + QA + Fleet)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags qa,fleet

# Explicit Phase 4–8 modules (notify / native / vision / automation)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags notify
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags native
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags vision
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags automation

# Streamable HTTP mode on 127.0.0.1:8802
DEVICELAB_DRIVER=mock python -m backend.mcp_server --transport streamable-http --host 127.0.0.1 --port 8802
```

登録済み MCP ツール（計 32 ツール / 8 タグ / `--include-tags` 対応）:
- `core` (1): `list_devices`
- `fleet` (12): `batch_actions`, `get_screenshot`, `get_ui_tree`, `wait_for_element`, `tap_element`, `input_text_safe`, `set_picker_value`, `dismiss_keyboard`, `list_apps`, `open_app`, `get_notifications`, `dispatch_fleet_jobs`
- `qa` (3): `web_sync_and_inspect`, `run_visual_qa`, `export_audit_bundle`
- `hardware` (1): `hardware_vbus_cycle`
- `notify` (2): `triage_notifications`, `wait_for_notification`
- `native` (2): `run_native_workflow`, `open_deep_link`
- `vision` (5): `get_semantic_view`, `get_screen_delta`, `wait_for_screen_settled`, `tap_ocr_text`（`observe_delta` 対応）, `scroll_to_ocr_anchor`（`observe_delta` 対応）
- `automation` (6): `list_automations`, `set_automation_enabled`, `run_automation_once`, `arm_watcher`, `disarm_watcher`, `poll_automation_events`

## iOS / USB Hardware Harness (`scripts/start_wda.sh`)

複数台の iOS / iPadOS 実機を常時接続で運用するため、`scripts/start_wda.sh --foreground` が端末単位のライフサイクル管理を行います（macOS 標準 Bash 3.2 互換）。

- **USB ホットプラグ監視（5 秒間隔）**: `idevice_id -l` を定期監視し、新規接続は自動起動、切断は対象端末のみ停止（接続 0 台時もプロセス終了せず待機）。
- **端末別 DerivedData 分離**: `xcodebuild` に `-derivedDataPath "/tmp/devicelab-wda-dd/<udid>"` を付与し、複数 iOS 端末同時起動時のロック競合を回避。
- **端末独立の状態管理・ポート割当**: `/tmp/devicelab-wda-state/<udid>/` で PID とポートスロットを管理し、未使用の最小スロット（`8100+idx` / `9100+idx`）を割当。1 台の子プロセス異常終了時も正常稼働中の他端末を道連れにせず単体再起動。
- **無再起動ホットリロード**: マップファイル（`/tmp/devicelab_wda_map.json`）をアトミック置換で更新し、`backend/wda_proxy.py` が `os.stat()` で変化を検知して即時リロード（API サーバー再起動不要）。

## Checks

```bash
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"             # 現行 750 件パス（261 deselected）
DEVICELAB_DRIVER=mock pytest -q tests/test_vision_and_workflow.py

# 2-tier parallel UI smoke tests (ui_core / ui_qa)
./scripts/run_ui_smoke.sh core 3
./scripts/run_ui_smoke.sh qa 3
```

## Security & Hardware Gates

- Mutating `/api/*` endpoints (including `POST /api/cockpit/focus`, `POST /api/devices/{serial}/notifications/wait`, and `POST /api/devices/{serial}/native-workflow`) require the startup `Authorization: Bearer <token>` (`DEVICELAB_API_TOKEN` or auto-generated at startup).
- Hardware power/VBUS operations are disabled by default and require `DEVICELAB_ALLOW_WRITE=1`.
- Shell execution gates (`DEVICELAB_ALLOW_SHELL`) default to `0`.
- Physical device drivers live exclusively under `backend/core/drivers/` and are isolated from core fleet, audit bundle, MCP, and API layers.

## Documentation

- [現行構成・MCP・接続設定リファレンス（トラブルシュート早見表含む）](docs/CURRENT_ARCHITECTURE_AND_MCP.md)

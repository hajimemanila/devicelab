# DeviceLab

**モバイル実機向けのハイブリッド Computer-Use ハーネス（Physical Device Execution Harness）** です。LLM / エージェントと物理端末（Android・iOS・iPadOS）の間に位置し、**俯瞰・即応 HITL コックピット（Core 1：`Overview`）** と **異 OS・多台数 Callable MCP / Fleet 基盤（Core 2）** を両立します（`Web QA` / `Notify` / `Native` / `Vision` / `Automation` / `Hardware` は明示起動モジュール、Phase 1–9 Batch 1・USB ホットプラグ基盤実装済み）。

> 「AI に毎回スクリーンショットを見せて座標を叩かせる」のではなく、観測の圧縮・決定論的ツール呼び出し・機密隔離・物理層ライフサイクル管理をハーネス側で肩代わりします。

## Why Callable MCP Harness over Raw Computer-Use

生画像ベースの GUI 推論（Computer-Use）は、多段操作の往復遅延・トークン爆発・描画揺れ・OTP 露出・接続断に弱い構造を持ちます。DeviceLab は以下 4 層でこれらの弱点を解消します。

| 層 | Raw Computer-Use の弱点 | DeviceLab ハーネスのアプローチ |
| --- | --- | --- |
| **Observation（観測の正規化）** | 毎ステップ生画像を LLM へ送信しトークン消費・誤認識が増大 | 構造化 UI ツリー・dHash 差分（`get_screen_delta`）・Apple Vision OCR 座標 JSON（`get_semantic_view`）で変化量のみを軽量取得 |
| **Action（操作の決定論化）** | ホーム復帰→起動→探索→タップの多段スクショ往復と遅延、ソフトキーボード誤タップ | `open_deep_link` / `batch_actions`（全 11 アクション）/ `run_native_workflow`（全 13 アクション）/ `tap_ocr_text`・`scroll_to_ocr_anchor`（`observe_delta` 対応）/ `input_text_safe` により 1 コール化・OS 差異吸収 |
| **Guardrails（安全境界・機密隔離）** | OTP や破壊的操作・危険入力の境界が曖昧 | `{{otp}}` のローカル展開による AI 非露出、`Authorization: Bearer <token>`、`DEVICELAB_ALLOW_WRITE` ゲート（`DEVICELAB_ALLOW_SHELL` は既定 `0` の予約済み環境変数・ホストシェル実行ツールなし）、失敗時の単一 HITL 発火 |
| **Lifecycle（物理層の隠蔽）** | ケーブル瞬断・WDA 競合・再起動を AI が対処不能 | `scripts/start_wda.sh` の 5 秒 USB ホットプラグ監視、端末別 DerivedData 分離、WDA マップのアトミック更新と無再起動ホットリロード |

## Self-Evolving Loop (Dogfooding -> Tests-Only PR -> Surgical Fix)

実機ドッグフーディングと自動トリアージで弱点を切り分け、**Tests-Only PR で潜在欠陥を顕在化させてから最小差分の外科的修正へ繋ぐ** 自己進化サイクルで品質を維持しています。詳細な記録・トリアージ手順は [`docs/ops/dogfooding-and-triage-guide.md`](docs/ops/dogfooding-and-triage-guide.md)、個別の変更履歴は `git log` を参照してください。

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
  - `POST /api/devices/{serial}/native-workflow`（`Authorization: Bearer <token>` 必須、`{{otp}}` 展開・全 **13 アクション**［`open_app`, `wait_for_element`, `tap_element`, `input_text`, `wait_for_notification`, `keyevent`, `wait_for_settled`, `tap_ocr`, `scroll_to_ocr`, `set_picker`, `dismiss_keyboard`, `swipe_row`, `handle_alert`］・失敗時単一 HITL 発火）
- **Phase 5–7 Vision Assist, Delta Observation, Dynamic Watchers & Automation 基盤**:
  - ローカル Apple Vision OCR v2（`backend/automations/ocr_vision.py`：`~/.devicelab/bin/devicelab-vision-ocr-v2`、`--json` 指定時 `["ja-JP", "en-US"]` 座標付き JSON、`DEVICELAB_DRIVER=mock` では決定論的ダミー `OcrBox`）と、Pillow + 標準ライブラリのみの純粋画像解析ヘルパー（`backend/automations/vision_assist.py`）。
  - dHash + UI 要素差分による軽量状態変化検知（`get_screen_delta`、`update_baseline` 制御対応）と、操作後の差分観測統合（`observe_delta`）。
  - プラグイン式 Automation Runner / Registry（`backend/automations/`、同梱例 `the_tower_watch` の Wave ラベル OCR ＆ Gem 発光枠独立カウント判定）。
  - **Phase 7 動的ウォッチャー＆共有イベント Inbox**: JSON 宣言による 5 トリガー（`ui_element` Accessibility-First ＋ `ocr_match` / `ocr_absent` / `stagnant` / `notification`）・5 アクション・ReDoS 検証（`validate_safe_regex`）・ROI 逆写像・TTL / `one_shot` / `debounce_hits` を備えた `watchers.py`、SQLite WAL 共有イベント Inbox（`event_store.py`、SEP-3415 互換 `poll_automation_events`・OTP スクラブ）、非干渉ガード（`skipped_locked` / `skipped_hitl` / `skipped_human_active`）、シリアル単位の並列実行、および `automations_state.json` の `os.stat()` ホットリロード（Active `api_server.py` / Passive `mcp_server.py` 分離）。
  - **Phase 7.5 Watchers & Events コックピット UI**: Inspector の `Automation` アコーディオン内 `#btnOpenWatchersModal` から明示起動する `#watchersModal`（閉時は `/api/automations/events` 非ポーリング）、Overview タイル軽量バッジ（`.watcher-tile-badge` / 直近スキップ理由）、単体／端末単位の緊急 Disarm（Bearer 認証必須）、および最小メタデータ WS `automation_updated` によるリアルタイム同期。
  - **Phase 8 iOS WDA ネイティブ完全配線・汎用プリミティブ・Stall Circuit Breaker**: `IosWebKitDriver` を WDA レジストリへ完全配線（`open_app` / `get_ui_tree` WDA XML パース / `tap_element` / `tap_coordinates` / `swipe` / `input_text_safe`、再入可能 `tree_snapshot_scope()` による `snapshotMaxDepth` 動的切替＆要素系 404 セッション誤爆防止）、`Fleet` での `unsupported_*` サイレント No-Op 根絶（Fail-Loud）、汎用 `set_picker_value` 3 段階ハイブリッド収束（iOS `XCUIElementTypePickerWheel` / Android `NumberPicker`、`run_native_workflow` は全 13 アクション対応）、および `Fleet` 汎用 Stall Circuit Breaker（連続無変化／同一操作無変化 3 回で遮断）。
  - **Phase 8.1 汎用ピッカーフォーマット正規化**: `set_picker_value` へ数値ゼロ埋め／接辞フォーマット正規化候補トライ・距離別初期オフセット（オーバーシュート時反転縮小）・`current_value` / `format_hint` 応答返却を追加（特定アプリ・ロケール非依存）。
  - **Phase 8.2 リアルタイム視覚フィードバック `action_pulse`**: 自動操作の正規化座標（`0..100`）とスワイプ軌跡を SQLite WAL クロスプロセス中継（`action_pulses.db`）および `WS /ws/events` 経由で配信し、Overview / Fleet タイルと iOS Live Touch へ独立 `.action-pulse-layer`（ネオングロー／リップル・上限 6 件・自動破棄・生テキスト非含有）として描画。
  - Android / HyperOS 4 / SDK 37 固有のドライバ規約（ロック解除・文字入力・Overview `F5` リロード等）は [`AGENTS.md`](AGENTS.md) §3.2 を正本とします。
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

MCP サーバーは **全 32 ツール / 8 タグ**（`--include-tags` 対応、`vision` 5 ツール含む）を公開します。全 32 ツールの正本カタログは [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](docs/CURRENT_ARCHITECTURE_AND_MCP.md) §2.2 を参照してください。

## iOS / USB Hardware Harness (`scripts/start_wda.sh`)

複数台の iOS / iPadOS 実機の常時接続・USB ホットプラグ監視・端末別 DerivedData 分離・無再起動ホットリロード・証明書未信頼時の切り分け契約（正本）は [`docs/ops/fleet-and-health-runbook.md`](docs/ops/fleet-and-health-runbook.md) §5 を参照してください。

## Checks

```bash
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"
DEVICELAB_DRIVER=mock pytest -q tests/test_vision_and_workflow.py

# 2-tier parallel UI smoke tests (ui_core / ui_qa)
./scripts/run_ui_smoke.sh core 3
./scripts/run_ui_smoke.sh qa 3
```

## Security & Hardware Gates

- Mutating `/api/*` endpoints (including `POST /api/cockpit/focus`, `POST /api/devices/{serial}/notifications/wait`, and `POST /api/devices/{serial}/native-workflow`) require the startup `Authorization: Bearer <token>` (`DEVICELAB_API_TOKEN` or auto-generated at startup).
- Hardware power/VBUS operations are disabled by default and require `DEVICELAB_ALLOW_WRITE=1`.
- `DEVICELAB_ALLOW_SHELL` is a reserved environment variable (default `0`; `allow_shell()` in `backend/core/security.py` has zero callers and no host shell execution tool exists).
- Physical device drivers live exclusively under `backend/core/drivers/` and are isolated from core fleet, audit bundle, MCP, and API layers.

## Documentation

- [基準仕様・MCP 契約・ロードマップ](docs/SPEC.md)
- [Fleet・ヘルス運用ランブック（端末体制・切り分け）](docs/ops/fleet-and-health-runbook.md)
- [Dogfooding ＆ トリアージ運用ガイド](docs/ops/dogfooding-and-triage-guide.md)
- [リリース・セキュリティチェックリスト](docs/ops/release-and-security-checklist.md)
- [現行構成・MCP・接続設定リファレンス（トラブルシュート早見表含む）](docs/CURRENT_ARCHITECTURE_AND_MCP.md)

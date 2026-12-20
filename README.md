# DeviceLab

ローカル実機向けの **俯瞰・即応 HITL コックピット（Core 1：`Overview`）** と **異 OS・多台数 MCP / Fleet 基盤（Core 2）** を両立し、`Web QA` / `Notify` / `Native` / `Vision` / `Automation` / `Hardware` を明示起動モジュールとして備えた検証基盤です（Phase 1–6・Automation 基盤実装済み）。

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
- **Phase 5 Vision Assist & Automation プラグイン基盤**:
  - ローカル Apple Vision OCR v2（`backend/automations/ocr_vision.py`：`~/.devicelab/bin/devicelab-vision-ocr-v2`、`--json` 指定時 `["ja-JP", "en-US"]` 座標付き JSON、`DEVICELAB_DRIVER=mock` では決定論的ダミー `OcrBox`）と、Pillow + 標準ライブラリのみの純粋画像解析ヘルパー（`backend/automations/vision_assist.py`）。
  - プラグイン式 Automation Runner / Registry（`backend/automations/`、同梱例 `the_tower_watch` の Wave ラベル OCR ＆ Gem 発光枠独立カウント判定）。
  - Android Overview `F5` リロードは Chrome / Firefox 共通の `KEYCODE_REFRESH` へ一本化（非ゼロ終了時のみ `KEYCODE_F5` フォールバック、`com.discord` の `skipped_push_app` 維持）。
- **初期 URL ディープリンク**:
  - `/?focus=<serial>&live_touch=1` または `/?slot=<1-9>&live_touch=1` で起動直後に該当端末の Live Touch を 1 回のみ自動オープンします。

## MCP Server (`8802`)

```bash
# stdio mode (Core + QA + Fleet)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags qa,fleet

# Explicit Phase 4 / 5 / 6 modules (notify / native / vision / automation)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags notify
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags native
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags vision
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags automation

# Streamable HTTP mode on 127.0.0.1:8802
DEVICELAB_DRIVER=mock python -m backend.mcp_server --transport streamable-http --host 127.0.0.1 --port 8802
```

登録済み MCP ツール（計 27 ツール / 8 タグ / `--include-tags` 対応）:
- `core` (1): `list_devices`
- `fleet` (10): `batch_actions`, `get_screenshot`, `get_ui_tree`, `wait_for_element`, `tap_element`, `input_text_safe`, `list_apps`, `open_app`, `get_notifications`, `dispatch_fleet_jobs`
- `qa` (3): `web_sync_and_inspect`, `run_visual_qa`, `export_audit_bundle`
- `hardware` (1): `hardware_vbus_cycle`
- `notify` (2): `triage_notifications`, `wait_for_notification`
- `native` (2): `run_native_workflow`, `open_deep_link`
- `vision` (5): `get_semantic_view`, `get_screen_delta`, `wait_for_screen_settled`, `tap_ocr_text`（`observe_delta` 対応）, `scroll_to_ocr_anchor`（`observe_delta` 対応）
- `automation` (3): `list_automations`, `set_automation_enabled`, `run_automation_once`

## Checks

```bash
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"             # 現行 513 件パス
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

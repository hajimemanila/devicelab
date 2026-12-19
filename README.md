# DeviceLab

ローカル実機向けの **俯瞰・即応 HITL コックピット（Core 1：`Overview`）** と **異 OS・多台数 MCP / Fleet 基盤（Core 2）** を両立し、`Web QA` / `Notify` / `Native` / `Hardware` を明示起動モジュールとして備えた検証基盤です（Phase 1–4 実装済み）。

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
  - `POST /api/devices/{serial}/native-workflow`（`Authorization: Bearer <token>` 必須、`{{otp}}` 展開・失敗時 HITL 自動発火）
- **初期 URL ディープリンク**:
  - `/?focus=<serial>&live_touch=1` または `/?slot=<1-9>&live_touch=1` で起動直後に該当端末の Live Touch を 1 回のみ自動オープンします。

## MCP Server (`8802`)

```bash
# stdio mode (Core + QA + Fleet)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags qa,fleet

# Explicit Phase 4 modules (notify / native)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags notify
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags native

# Streamable HTTP mode on 127.0.0.1:8802
DEVICELAB_DRIVER=mock python -m backend.mcp_server --transport streamable-http --host 127.0.0.1 --port 8802
```

登録済み MCP ツール（計 18 ツール / `--include-tags` 対応）:
- `core` (1): `list_devices`
- `fleet` (10): `batch_actions`, `get_screenshot`, `get_ui_tree`, `wait_for_element`, `tap_element`, `input_text_safe`, `list_apps`, `open_app`, `get_notifications`, `dispatch_fleet_jobs`
- `qa` (3): `web_sync_and_inspect`, `run_visual_qa`, `export_audit_bundle`
- `hardware` (1): `hardware_vbus_cycle`
- `notify` (2): `triage_notifications`, `wait_for_notification`
- `native` (1): `run_native_workflow`

## Checks

```bash
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"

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

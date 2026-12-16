# DeviceLab

ローカル実機向けの **俯瞰・即応 HITL コックピット（Core 1：`Overview`）** と **異 OS・多台数 MCP / Fleet 基盤（Core 2）** を両立し、`Web QA` / `Hardware` を明示起動モジュールとして備えた検証基盤です（Phase 1–3 実装済み）。

## Quickstart (Mock Mode / No Physical Device Required)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Start API + Dashboard UI on http://127.0.0.1:8801 (port 8799 is never used)
DEVICELAB_DRIVER=mock uvicorn backend.api_server:app --host 127.0.0.1 --port 8801
```

## Cockpit Modes & Stream Deck / Hotkey Focus

- **デフォルトモード**: 初回ロード時は `overview`（Core 1 俯瞰グリッド＋Live Touch HITL）で起動し、`Web QA` ツールバーはコア画面へ常駐しません。
- **モード切替**:
  - URL クエリ: `?mode=overview` / `?mode=qa` / `?mode=fleet`
  - グローバルホットキー: `Ctrl+Alt+Shift+O`（`overview`）、`Ctrl+Alt+Shift+Q`（`qa`）、`Ctrl+Alt+Shift+D`（`fleet`）
- **外部フォーカス API（Stream Deck / AutoHotkey 連携）**:
  - `POST /api/cockpit/focus`（`Authorization: Bearer <token>` 必須）へ `{ "action": "live_touch" | "close_live_touch" | "select" | "mode" | "layout", "serial"?, "slot"?, "mode"?, "layout"? }` を送信すると、`WS /ws/events` 経由で `cockpit_focus` がブロードキャストされ、UI フォーカス・Live Touch・モード／レイアウトが即時切り替わります。
- **初期 URL ディープリンク**:
  - `/?focus=<serial>&live_touch=1` または `/?slot=<1-9>&live_touch=1` で起動直後に該当端末の Live Touch を 1 回のみ自動オープンします。

## MCP Server (`8802`)

```bash
# stdio mode (for local AI coding clients)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags qa,fleet

# Streamable HTTP mode on 127.0.0.1:8802
DEVICELAB_DRIVER=mock python -m backend.mcp_server --transport streamable-http --host 127.0.0.1 --port 8802
```

登録済み MCP ツール（計 15 ツール / `--include-tags` 対応）:
- `core` (1): `list_devices`
- `fleet` (10): `batch_actions`, `get_screenshot`, `get_ui_tree`, `wait_for_element`, `tap_element`, `input_text_safe`, `list_apps`, `open_app`, `get_notifications`, `dispatch_fleet_jobs`
- `qa` (3): `web_sync_and_inspect`, `run_visual_qa`, `export_audit_bundle`
- `hardware` (1): `hardware_vbus_cycle`

## Checks

```bash
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"

# 2-tier parallel UI smoke tests (ui_core: 83 tests / ui_qa: 53 tests)
./scripts/run_ui_smoke.sh core 3
./scripts/run_ui_smoke.sh qa 3
```

## Security & Hardware Gates

- Mutating `/api/*` endpoints (including `POST /api/cockpit/focus`) require the startup `Authorization: Bearer <token>` (`DEVICELAB_API_TOKEN` or auto-generated at startup).
- Hardware power/VBUS operations are disabled by default and require `DEVICELAB_ALLOW_WRITE=1`.
- Shell execution gates (`DEVICELAB_ALLOW_SHELL`) default to `0`.
- Physical device drivers live exclusively under `backend/core/drivers/` and are isolated from core fleet, audit bundle, MCP, and API layers.

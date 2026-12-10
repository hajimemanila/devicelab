# DeviceLab

ローカル実機検証コックピット（`Web QA`）＆ 並列デバイスフリート基盤（`Fleet Dispatch`）の Phase 1 MVP リポジトリです。

## Quickstart (Mock Mode / No Physical Device Required)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Start API + Dashboard UI on http://127.0.0.1:8801 (port 8799 is never used)
DEVICELAB_DRIVER=mock uvicorn backend.api_server:app --host 127.0.0.1 --port 8801
```

## MCP Server (`8802`)

```bash
# stdio mode (for local AI coding clients)
DEVICELAB_DRIVER=mock python -m backend.mcp_server --include-tags qa,fleet

# Streamable HTTP mode on 127.0.0.1:8802
DEVICELAB_DRIVER=mock python -m backend.mcp_server --transport streamable-http --host 127.0.0.1 --port 8802
```

## Checks

```bash
ruff check backend tests
pytest -q
```

## Security & Hardware Gates

- Mutating `/api/*` endpoints require the startup `Authorization: Bearer <token>` (`DEVICELAB_API_TOKEN` or auto-generated at startup).
- Hardware power/VBUS operations are disabled by default and require `DEVICELAB_ALLOW_WRITE=1`.
- Shell execution gates (`DEVICELAB_ALLOW_SHELL`) default to `0`.
- Physical device drivers live exclusively under `backend/core/drivers/` and are isolated from core fleet, audit bundle, MCP, and API layers.

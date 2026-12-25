# リリース・セキュリティチェックリスト（`docs/ops/release-and-security-checklist.md`）

## 1. Push 前 3 大安全ゲート
1. **保護スコープ非接触の確認**:
   - `git diff --name-only origin/main..HEAD` を確認し、許可対象外（`backend/`、`frontend/`、`tests/`、`scripts/`、`.github/` 等）に意図しない変更が混入していないこと。
2. **機密情報・赤化スキャン**:
   - 差分追加行に生シリアル（末尾 4 桁超）、ホスト絶対パス（`/Users/...`）、`127.0.0.1` 以外の IP、Bearer トークン、JWT、URL クエリ／フラグメント秘密情報が 0 件であること。
3. **未追跡ファイル隔離と台帳整合**:
   - 運用上の未追跡ファイル（`docs/dogfood_backlog.jsonl`、`scripts/manage_dogfood_backlog.py`）を誤って `git add -A` でステージしないこと。
   - `scripts/manage_dogfood_backlog.py validate --path docs/dogfood_backlog.jsonl --json` が `ok: true` であること。

## 2. テスト・品質確認（コード変更時）
- `ruff check backend tests` がエラー 0 件で通過すること。
- `DEVICELAB_DRIVER=mock pytest -q -m "not ui"` が実機なしで全件パスすること。
- MCP ツール総数 `len(TOOL_TAGS) == 32`・`ToolAnnotations` 32/32・ポート `8799` 非使用制約を維持していること。
- 既定 `--auth-mode bearer`（`WWW-Authenticate: Bearer`）を維持し、OAuth モード（`SingleOwnerOAuthProvider`）で `DEVICELAB_API_TOKEN` を直接 `/mcp` Bearer として通すハイブリッドバイパスが存在しないこと。

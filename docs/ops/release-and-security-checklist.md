# リリース・セキュリティチェックリスト（`docs/ops/release-and-security-checklist.md`）

> 本書は、クリーンなクローン環境からコード変更・ドキュメント変更の双方を検証するための **リリース・Push 前ゲートの正本（SSOT）** です。

---

## 1. 保護スコープ非接触の確認（恒久不変境界 vs 一時凍結スコープ）

恒久的に改変禁止とする保護機構と、リリースフェーズ単位の一時的な凍結スコープを明確に分離して確認します。

1. **恒久非接触インバリアント（全リリース共通で改変禁止）**:
   - `backend/wda_proxy.py`: MJPEG ストリーミング経路（ブラウザ `<img>` は `Authorization` ヘッダを送信できないため、クローズドな Tailscale ネットワーク内の MJPEG エンドポイントへ Bearer 認証を強制しない）。
   - `scripts/start_wda.sh`: macOS LaunchAgent ライフサイクルおよび USB ホットプラグ監視ハーネス。
   - `backend/core/drivers/ios_webkit.py`: 物理 iOS ハードウェア保護用のグローバル `asyncio.Semaphore(2)` 同時実行制限。
2. **一時凍結スコープ（Phase 1 / Stage 1 等の docs-only 凍結期間のみ適用）**:
   - docs-only 凍結期間中は、`backend/`、`frontend/`、`tests/`、`scripts/`、`.github/` へ意図しない変更が混入していないことを以下で確認する。
   ```bash
   git diff --name-only origin/main..HEAD
   ```

---

## 2. 実行可能な機密情報・赤化スキャン

目視のみのレビューでは `scripts/run_ui_smoke.sh` 内のハードコードされた `/Users/<username>/devicelab/.venv/bin/python` パスを見落とした経緯があるため、Push 前に必ず実行可能コマンドで追加差分をスキャンします。

- **検査対象**: ホスト絶対パス（`/Users/<username>`）、生シリアル / iOS UDID、ループバック（`127.0.0.1`）以外の LAN / Tailscale IP、Bearer トークン、JWT、URL クエリ／フラグメント秘密情報。
- **差分スキャン（追加行に違反 0 件で exit 0）**:
  ```bash
  REDACT_RE='(/Users/[A-Za-z0-9_][A-Za-z0-9._-]*|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9a-f]{40}|(^|[^0-9])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3})([^0-9]|$)|\.ts\.net|Bearer [A-Za-z0-9._~+/=-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|[?&#](token|api_key|apikey|secret|password|access_token|auth)=[A-Za-z0-9._~%+-]{8,})'
  if git diff -U0 origin/main..HEAD | grep -E '^\+[^+]' | grep -nE "$REDACT_RE"; then
    echo "REDACTION VIOLATION DETECTED" >&2
    exit 1
  fi
  ```
- **リポジトリ全体監査（任意・定期確認用）**:
  ```bash
  git grep -nE '(/Users/[A-Za-z0-9_][A-Za-z0-9._-]*|Bearer [A-Za-z0-9._~+/=-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})'
  ```
  ※ 既存コードの `scripts/run_ui_smoke.sh` には既知の `/Users/<username>` パスが含まれるため、新規追加行での再発を上記差分スキャンで確実に遮断すること。

---

## 3. 未追跡ローカル運用ファイルの隔離（任意・クリーン環境スキップ）

- `scripts/manage_dogfood_backlog.py` および `docs/dogfood_backlog.jsonl` は、リポジトリに追跡されない **任意のローカル運用者向け未追跡ファイル** です（クリーンなクローンには存在しません）。
- ローカル運用環境でこれらが存在する場合、誤って `git add -A` 等でステージしないこと。
- 台帳整合チェックはファイル存在時のみ実行する（クリーンなクローンでは正常スキップし失敗させない）:
  ```bash
  if [ -f scripts/manage_dogfood_backlog.py ] && [ -f docs/dogfood_backlog.jsonl ]; then
    python3 scripts/manage_dogfood_backlog.py validate --path docs/dogfood_backlog.jsonl --json
  fi
  ```

---

## 4. Docs-Only PR ローカル検証ゲート（CI `paths-ignore` 盲点対策）

`.github/workflows/ci.yml` は `push`・`pull_request` の双方で `paths-ignore: ["**.md", "docs/**"]` を設定しているため、**Markdown / `docs/**` のみを変更する PR では GitHub Actions CI が 0 件（完全スキップ）** となります。docs-only PR では Push 前に以下を必ずローカルで実行します。

1. **変更スコープ確認**: `git diff --name-only origin/main..HEAD` で許可対象ドキュメント以外の変更が 0 件であること。
2. **Markdown 相対リンク検証**: 変更したドキュメント内の相対リンク先ファイルがすべて実在すること。
3. **機密情報・赤化スキャン**: 上記 §2 の差分スキャンコマンドが違反 0 件（exit 0）で通過すること。

---

## 5. CI パリティ検証（コード変更時：全 7 ジョブ＋フロントエンド構文／PWA 契約）

`.github/workflows/ci.yml` の **全 7 ジョブ**（`backend` 1 ジョブ + `ui-core-smoke` 3 シャード + `ui-qa-smoke` 3 シャード）およびフロントエンド静的・PWA 契約チェックを実機なし（`DEVICELAB_DRIVER=mock`）で確認します。

```bash
# 1. CI job: backend (1/7) — Lint + 非 UI バックエンド全テスト
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"

# 2. CI jobs: ui-core-smoke (shard 1..3/3, 計 3 ジョブ) — Playwright UI Core スモーク
bash scripts/run_ui_smoke.sh core 3

# 3. CI jobs: ui-qa-smoke (shard 1..3/3, 計 3 ジョブ) — Playwright UI QA スモーク
bash scripts/run_ui_smoke.sh qa 3

# 4. フロントエンド構文 & PWA / レイアウト契約チェック
node --check frontend/app.js
DEVICELAB_DRIVER=mock pytest -q tests/test_pwa.py
```

---

## 6. セキュリティ不変条件・MCP／認証契約ゲート

コード変更時は以下のセキュリティ不変条件が維持されていることを確認します。

- **Strict CSP（`backend/api_server.py`）**: 既定の `Content-Security-Policy` に `script-src 'self'`、`object-src 'none'`、`base-uri 'none'`（および `frame-ancestors 'none'`）が維持されていること。`frontend/index.html` やテンプレートへインライン `<script>` や `onclick` 等のインラインイベント属性を追加せず、すべて `frontend/app.js` の `addEventListener` で結線すること。
- **OAuth 承認フォーム Strict-CSP（`/oauth/approve`）**: `OAUTH_APPROVAL_CSP`（`default-src 'none'; style-src 'none'; script-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`）、`X-Frame-Options: DENY`、`Cache-Control: no-store`、`Referrer-Policy: no-referrer` の全レスポンス付与、単回利用 `csrf_nonce` の不正／再利用拒否（`403`）、および 5 回失敗/60 秒ロックアウト（`429`）が維持されていること（`tests/test_mcp_oauth.py` で検証）。
- **サブプロセス安全性（`shell=False`）**: `adb` / `uhubctl` / `scrcpy` 等の外部コマンド呼び出しで `shell=True` や文字列結合を行わず、必ず引数リスト（`shell=False`）を使用すること。
- **既定権限ゲート（`backend/core/security.py`）**: 破壊的・物理電源操作ゲート `DEVICELAB_ALLOW_WRITE=0` および予約済み環境変数 `DEVICELAB_ALLOW_SHELL=0` の既定無効（fail-closed）を維持すること。
- **MCP 契約・ポート制約**: MCP ツール総数 `len(TOOL_TAGS) == 32`・`ToolAnnotations` 32/32・ポート `8799` 非使用制約を維持していること。
- **認証モード境界・HTTPS Issuer 強制**: 既定 `--auth-mode bearer`（`WWW-Authenticate: Bearer`）を維持し、OAuth モード（`SingleOwnerOAuthProvider`）で `DEVICELAB_API_TOKEN` を直接 `/mcp` Bearer として通すハイブリッドバイパスが存在しないこと。また `validate_oauth_issuer_url` の fail-closed な `https://` 強制（`DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK=1` かつループバック `127.0.0.1` / `localhost` / `::1` のみ `http://` 許可、それ以外は `ValueError`）が維持されていること（`tests/test_mcp_oauth.py` で検証）。
- **FastMCP DNS リバインディング保護・`--public-url` ホスト検証**: `--transport streamable-http`（`--auth-mode oauth` および `--public-url` 指定時の `--auth-mode bearer`）で `build_transport_security_settings` による `enable_dns_rebinding_protection=True`、ループバック既定許可リスト（`127.0.0.1:*` / `localhost:*` / `[::1]:*`）、`--public-url` のホスト／オリジン展開（ポート有無・IPv6 ブラケット対応）、および不正 URL・非 `http(s)` スキーム（例: `ftp://`）の `ValueError` 拒否が維持されていること（`tests/test_mcp_oauth.py` の `test_build_transport_security_settings_hosts` で回帰検証）。

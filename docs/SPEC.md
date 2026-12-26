# DeviceLab 基準仕様（`docs/SPEC.md`）

> 本書は、DeviceLab の公開契約・安全境界・ロードマップの **公開契約 SSOT** です（全体アーキテクチャ・内部設計詳細はルート [`SPEC.md`](../SPEC.md)、運用手順書は `docs/ops/` を参照）。

---

## 1. 目的・対象ユースケース・対応 OS

**DeviceLab** は、AI エージェント（LLM）と手元の実機スマートフォン／タブレット（Android・iOS・iPadOS）の間に入る **ハイブリッド実行ハーネス（操作の安全装置・中継基盤）** です。

- **解決する課題**: 画面スクリーンショットを毎回 AI に読ませて座標タップさせる方式（Raw Computer-Use）は、遅延・トークン消費・誤認識・OTP（ワンタイムパスワード）露出・USB 瞬断に弱い。DeviceLab は「観測の圧縮」「決定論的ツール呼び出し」「機密隔離」「物理接続の自動復旧」の 4 層でこれを吸収します。
- **主なユースケース**:
  1. **ローカル実機コックピット（Web QA / Overview）**: 複数端末の画面を 1 画面で俯瞰し、必要時だけ人間が即座に介入（HITL: Human-in-the-Loop）する。
  2. **AI エージェント向け並列デバイス操作（MCP / Fleet Dispatch）**: 自然言語指示から複数端末を安全に並列制御する。
  3. **実戦ドッグフーディング**: 操作動画（MP4）と構造化アクション履歴・エージェントトレースを 1 パックに記録し、品質改善へ循環させる。
- **対応 OS**:
  - **Android**（ADB / `uiautomator2` / `scrcpy` 経由）
  - **iOS / iPadOS**（WebDriverAgent [WDA] / `pymobiledevice3` 経由）

---

## 2. 公開 MCP ツール契約（32 ツール / 8 タグ）と安全・エラー境界

MCP（Model Context Protocol）サーバーは **32 ツール / 8 タグ**（`core`, `fleet`, `qa`, `hardware`, `notify`, `native`, `vision`, `automation`）を固定維持し、`--include-tags` で用途別に露出を絞り込めます。

- **端末エイリアス解決（`Fleet.resolve_serial`）**:
  - 6 ツール横断で端末名・エイリアス・4 文字以上プレフィックスを一貫解決します。
  - 曖昧一致（`ambiguous_device`）や未発見（`device_not_found`）時は、上限付き候補（`device_candidates`）を返して誤操作を防ぎます。重複割当・ゼロ件ジョブは実行前に拒否されます。
- **エラー分類とリカバリ契約**:
  - Android ADB 呼び出しは `_adb_checked` で統一検証され、iOS WDA 例外は MRO ベースで小文字ワイヤ値 `driver_wda_unavailable` 等へ構造化分類されます（全 20 `ErrorCode`・既定 `retryable`・リカバリ指針の正本は [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](CURRENT_ARCHITECTURE_AND_MCP.md) §2.5 を参照）。
  - 失敗応答には `ok: false`・`error_code`（小文字 snake_case）・`retryable`・`recovery_hint` を付与し、AI が安全にリトライまたは中断判断できるようにします。
- **機密情報の赤化（マスク）境界**:
  - `backend/core/errors.py`（`_redact_sensitive_text`、`DeviceNotFoundError`・`normalize_mcp_result`・`open_app` 失敗辞書等で利用）は、ホスト絶対パス（POSIX / Windows / `file://`）を `[redacted-path]` へ、URL ユーザー情報（userinfo）・機密 URL クエリキー・Bearer トークン・生 JWT を `[redacted-secret]` へ、ハードウェアシリアル（iOS UDID / Android mDNS / Android ハードウェアシリアル）を `[redacted-serial]` へ完全置換します（末尾 4 桁は残しません）。IP アドレス用の正規表現は持たないため、裸の LAN / Tailscale IPv4 アドレスは自動マスクしません。
  - `scripts/dogfood_capture.py` は Wi-Fi ADB ターゲット（`IP:port` 形式、`_WIFI_ADB_SERIAL_RE`）・シリアル・各種トークンをマスクしますが、ポート無しの裸の IPv4 アドレスは自動マスクしません。
  - 裸の LAN / Tailscale IP やシリアル末尾の露出確認など、公開・共有前の手動差分スキャンは [`docs/ops/release-and-security-checklist.md`](ops/release-and-security-checklist.md) に従います。
  - 変更系 API は起動時 Bearer トークン認証を必須とし、物理電源操作（`DEVICELAB_ALLOW_WRITE`）は既定で無効（`0`）です。なお `DEVICELAB_ALLOW_SHELL` は予約済み環境変数（既定 `0`、`backend/core/security.py` の `allow_shell()` は呼び出し元 0 件）であり、現行実装にホストシェル実行ツールは存在しません。
- **Phase 13: `ToolAnnotations` ＆ 認証契約（MCP HTTP）**:
  - **`ToolAnnotations`（32/32 完全付与）**: Read-Only 13 / Destructive 3（`hardware_vbus_cycle`, `disarm_watcher`, `dispatch_fleet_jobs`）/ Standard 16（`open_deep_link`・`web_sync_and_inspect` は `openWorldHint=True`）。
  - **既定認証モード**: `--auth-mode bearer`（`WWW-Authenticate: Bearer`）を維持。
  - **Opt-in OAuth 2.1（`--auth-mode oauth`, `SingleOwnerOAuthProvider`）**: `--public-url` は `https://` スキームを必須とし（`validate_oauth_issuer_url`）、未指定時の `http://<host>:<port>` フォールバックを含め `http://` は起動時に `ValueError` で Fail-Fast する（ループバック `127.0.0.1` / `localhost` / `::1` に限り `DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK=1` 指定時のみ許可）。必須環境変数 4 件（`DEVICELAB_OAUTH_CLIENT_ID`、`DEVICELAB_OAUTH_CLIENT_SECRET`、`DEVICELAB_OAUTH_REDIRECT_URIS`、`DEVICELAB_API_TOKEN`）の欠落時は Fail-Fast。DCR 無効化、`redirect_uri` 厳格許可リスト、`hmac.compare_digest` 検証、単回利用 PKCE S256、5回失敗/60秒ロックアウト、既定 TTL（auth code `120s` / access token `3600s` / refresh token `7d`）、refresh token ローテーション（上限 32）、および `DEVICELAB_API_TOKEN` の `/mcp` 直接バイパス禁止。
    - **承認フォーム（`GET` / `POST /oauth/approve`）**: 全レスポンス（`GET` `200`/`400`、`POST` `302`/`403`/`429`）へ Strict-CSP（`OAUTH_APPROVAL_CSP`: `default-src 'none'; style-src 'none'; script-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`）、`X-Frame-Options: DENY`、`Cache-Control: no-store`、`Referrer-Policy: no-referrer` を付与する。承認チャレンジは TTL `180s`（`DEFAULT_APPROVAL_TTL_SEC`）・保留上限 `32` 件（`MAX_PENDING_APPROVALS`）・単回利用 `csrf_nonce`（不正／期限切れ／再利用時は `403`）・定数時間 `operator_token` 検証（`DEVICELAB_API_TOKEN` 照合）・5 回連続失敗 / `60s` ロックアウト（`429`）を強制する。
  - **Transport Security / DNS リバインディング保護（`TransportSecuritySettings`）**: `--transport streamable-http` では `--auth-mode oauth` 時に常に、`--auth-mode bearer` 時には `--public-url` 指定時のみ `build_transport_security_settings` を `create_mcp_server` 経由で `FastMCP` へ渡す（`bearer` で `--public-url` 未指定時はカスタム `transport_security` を渡さない）。`build_transport_security_settings` は `enable_dns_rebinding_protection=True` を設定し、既定でループバックホスト（`127.0.0.1:*` / `localhost:*` / `[::1]:*`）と HTTP ループバックオリジン（`http://127.0.0.1:*` / `http://localhost:*` / `http://[::1]:*`）を許可した上で、`--public-url`（`http` または `https` かつ非空ホスト、IPv6 は `[...]` 表記）の `host`・`host:*`・`<scheme>://<host>`・`<scheme>://<host>:*` を追加する（非 `http(s)` やホスト欠落時は `ValueError` で Fail-Fast）。

---

## 3. 既知の軽微なドリフト・保留項目

- **`list_apps` の `webapk_metadata` 記述差分（低重要度）**:
  - Android 実機では `org.chromium.webapk.*`（Chrome PWA）に対して任意キー `webapk_metadata`（ホスト名等）をベストエフォート付与する実装が入っていますが、`backend/mcp_server.py` のツール説明文（docstring）には未追記です。
- **`INS-05`（Hold / P3）**: 次回評価フェーズまで据え置き。
- **`hermes-pilot-three-node-graph`**: 凍結・参照テンプレート扱い（未反映）。

---

## 4. ロードマップとステージ別受け入れ基準（Exit Criteria）

```mermaid
flowchart LR
  S1["Stage 1: ベースライン凍結<br/>観測前ゲート"]
  S2["Stage 2: リモート実地観測<br/>非破壊ドッグフーディング"]
  S3["Stage 3: INS-05 再評価<br/>観測完了後"]
  S4["Stage 4: 次期ループ着手<br/>core 蓄積後"]
  S1 --> S2 --> S3 --> S4
```

- **Stage 1（観測前ベースライン凍結）**:
  - `origin/main` とローカル整合、保護スコープ（`backend/`, `frontend/`, `tests/`, `scripts/`, `.github/`）非接触。
  - `/api/health` / `/api/devices` でホスト常時接続フリート（iOS / iPadOS / Android 各ロール）の構成済み `online_count` 維持。
  - 回復契約・エイリアス解決テスト（`test_recovery_contract.py`, `test_fleet_device_alias_resolution.py`）全 pass。
  - （任意・未追跡ローカル運用ファイル配置時のみ）`scripts/manage_dogfood_backlog.py` と `docs/dogfood_backlog.jsonl` がローカルに存在する場合、`validate` が OK であること（クリーンなクローンではスキップ；詳細ゲートは [`docs/ops/release-and-security-checklist.md`](ops/release-and-security-checklist.md) を参照）。
- **Stage 2（リモート実地観測）**:
  - ポータブル観測端末（Android スマートフォン／タブレット等）で非破壊観測を実施。
  - `dogfood-jsonl-emitter` 経由で `DF-YYYYMMDD-NNN` の 1 行 JSONL を記録し、機密マスク（末尾 4 桁・相対パス・トークン除外）を徹底。
  - 事象を `core` / `docs` / 端末・環境（または `skill` / `recipe`）へタグ付けして蓄積する。
- **Stage 3（観測後 `INS-05` 再評価）**:
  - **昇格トリガー**: 観測フェーズ中に `list_apps`（`webapk_metadata`）の誤認・障害が発生したか、一括スキーマ変更を実施するタイミングのみ昇格。
  - **非昇格基準**: 上記トリガーに該当しなければ `Hold (P3)` 据え置きを維持。
  - **修正時の完了条件**: `len(TOOL_TAGS) == 32` を厳守し、既存契約テスト全 pass。
- **Stage 4（次期カスタム Stitch Loop 着手ゲート）**:
  - `status: "open", target: "core"` レコードが一定件数蓄積し、再現手順が明文化されていること。
  - 非接触スコープを明確に分離し、`hermes-pilot-three-node-graph` の凍結を維持すること。
  - PR 審査・還元は `Stitch_PR_Triage` フローへ統合すること。

---

## 5. 関連ドキュメント索引
- 端末体制・ヘルス切り分け: [docs/ops/fleet-and-health-runbook.md](ops/fleet-and-health-runbook.md)
- ドッグフーディング・台帳トリアージ: [docs/ops/dogfooding-and-triage-guide.md](ops/dogfooding-and-triage-guide.md)
- リリース前セキュリティ・push ゲート: [docs/ops/release-and-security-checklist.md](ops/release-and-security-checklist.md)
- 詳細アーキテクチャ・接続リファレンス: [docs/CURRENT_ARCHITECTURE_AND_MCP.md](CURRENT_ARCHITECTURE_AND_MCP.md)

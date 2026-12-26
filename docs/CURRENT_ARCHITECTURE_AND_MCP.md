# DeviceLab 現行構成・MCP・接続設定リファレンス

> 本ドキュメントは `main`（MCP **32 ツール / 8 タグ**、`batch_actions` 11 アクション、`run_native_workflow` 13 アクション、Action History SQLite WAL、`ToolAnnotations` 32/32、および現行稼働構成）に基づく実運用リファレンスであり、**全 32 MCP ツールカタログ・標準 20 `ErrorCode` リファレンス・非接触／再起動基準の正本**です。
> 秘匿情報（Bearer トークン・API キー・実シリアル・実 LAN / Tailscale IP）は一切含みません。

---

## 1. システム概要・稼働サービス一覧

DeviceLab は、複数の実機（Android / iPhone / iPad）を 1 画面で俯瞰監視し、即応 HITL（Live Touch）介入と並列 MCP / Fleet 実行を両立させる **モバイル実機向けハイブリッド Computer-Use ハーネス（Physical Device Execution Harness）** です。Raw Computer-Use が抱える画像トークン消費・多段往復遅延・OTP 露出・ソフトキーボード誤タップ・接続断といった弱点を、Callable MCP の 4 層（`Observation` / `Action` / `Guardrails` / `Lifecycle`）で吸収します。

### 1.1 稼働サービス・ポート構成

| LaunchAgent / サービス | 主なポート | 役割 | ドライバ / 実装 |
| --- | --- | --- | --- |
| `com.devicelab.server` | `127.0.0.1:8801` | FastAPI REST API / WebSocket / PWA UI 配信 | `backend/api_server.py`（`DEVICELAB_DRIVER=hybrid`） |
| DeviceLab MCP Server | `127.0.0.1:8802`（既定） | FastMCP（`stdio` / `streamable-http` / `sse`） | `backend/mcp_server.py` |
| `com.devicelab.ws-scrcpy` | `8805` | Android Live Touch 埋め込みストリーム（`ws-scrcpy-web`） | 外部サービス連携 |
| `com.devicelab.wda` | `8100+i` / MJPEG `9100+i` | iOS / iPadOS WebDriverAgent（Bash 3.2 互換 5 秒 USB ホットプラグ監視・端末別 DerivedData 分離・単体自己修復） | `scripts/start_wda.sh` / `/tmp/devicelab_wda_map.json` |
| `com.devicelab.wda.resign` | — | WDA 署名更新用ジョブ | LaunchAgent |
| `com.devicelab.iwdp` | `9221`（プロキシ範囲 `9222-9232`） | `ios_webkit_debug_proxy` | LaunchAgent |

> **ポート予約ガード**：`127.0.0.1:8799` は別サービス（`ffp.devserver`）占有のため使用禁止。DeviceLab は `8801` 以降のみ使用します。

### 1.2 ドライバ構成

- `hybrid` モード：`CompositeDeviceDriver` が `AndroidAdbDriver`（`backend/core/drivers/android_adb.py`）と `IosWebKitDriver`（`backend/core/drivers/ios_webkit.py`）を並列集約し、単一ドライバ障害を他 OS へ波及させません。
- `mock` モード：`MockFleetDriver` により物理端末ゼロ環境で CI・自動テストを 100% 実行できます。
- 共有 `WdaProxyRegistry`（`backend/wda_proxy.py`）：
  1. 環境変数 `DEVICELAB_WDA_ENDPOINTS`（JSON）
  2. `DEVICELAB_WDA_MAP_FILE`（既定 `/tmp/devicelab_wda_map.json`、`os.stat()` の `path` / `st_mtime_ns` / `st_size` 変化検知による無再起動ホットリロード）
  3. いずれかが有効で対象 UDID が欠落している場合は **Fail-Closed**（HTTP `503`、デフォルト `8100` へのフォールバック禁止）。
  4. 両方未設定時のみ `DEVICELAB_WDA_URL`（`http://127.0.0.1:8100`）/`DEVICELAB_WDA_MJPEG_URL`（`http://127.0.0.1:9100`）へフォールバック。
- **`scripts/start_wda.sh --foreground` のホットプラグ運用契約**：正本は [`docs/ops/fleet-and-health-runbook.md`](ops/fleet-and-health-runbook.md) §5 を参照してください。

### 1.3 非接触対象・保護境界および再起動基準（正本）

以下のファイル・サービス・契約は原則変更禁止です（必要な場合は明示承認・実機検証を必須化）：

- `backend/core/drivers/ios_webkit.py`（`asyncio.Semaphore(2)` および 10s per-serial QA キャッシュ含む）
- `backend/wda_proxy.py`、`scripts/start_wda.sh`、および WDA / iOS 関連 LaunchAgent（`com.devicelab.wda.plist`、`com.devicelab.wda.resign.plist`、`com.devicelab.iwdp.plist`）
- `com.devicelab.ws-scrcpy.plist` および `ws-scrcpy-web` 連携
- `.github/workflows/ci.yml`、`tests/conftest.py`
- `~/.devicelab/wifi_targets.json`（Git 追跡外のローカル状態ファイル、コミット禁止）およびポート `8799`（アクセス・バインド禁止）

変更範囲ごとの `com.devicelab.server` 再起動要否は以下の表を正本とします：

| 変更範囲 | `com.devicelab.server` 再起動 | 反映確認方法 |
| --- | --- | --- |
| `frontend/*`（HTML / CSS / JS）のみ | **不要**（`sw.js` はパススルー配信） | `curl http://127.0.0.1:8801/` 確認＋ブラウザ再読込（`#btnPwaReload`） |
| `docs/*`、`tests/*`、`README.md`、`SPEC.md` | **不要** | `git status` / 該当テスト実行 |
| `backend/*`（Python コード） | **必要**（明示承認後に `./scripts/restart_service.sh`：ロード済み時は `launchctl kickstart -k`、未ロード時は `launchctl bootstrap`） | `/api/health` 200＋対象エンドポイント確認 |
| `~/Library/LaunchAgents/com.devicelab.server.plist`（環境変数・設定変更） | **必要**（`plutil -lint` 後に `launchctl bootout` → `launchctl bootstrap` ※ `./scripts/restart_service.sh` の `kickstart -k` は変更済み plist の環境変数を再読込しない） | `/api/health` 200＋`/api/devices` 確認 |
| WDA / `ws-scrcpy` / `iwdp` 関連 plist・スクリプト | 対象サービスのみ明示承認の上で再起動（**通常の USB 抜き差し・ポート移動は `com.devicelab.wda` / `com.devicelab.server` ともに再起動不要**） | `/tmp/devicelab_wda_map.json` と `/api/devices/<udid>/wda/status` を Read-Only 確認し、`com.devicelab.server` は原則巻き込まない |

---

## 2. MCP サーバー・ツール一覧と役割

### 2.1 起動方法・認証・タグ絞り込み

`backend/mcp_server.py` は FastMCP ベースで **32 ツール**（8 タグ）を提供します。

```bash
# stdio モード（ローカルエージェント直接接続）
DEVICELAB_DRIVER=hybrid .venv/bin/python -m backend.mcp_server --transport stdio

# HTTP / SSE モード（既定 127.0.0.1:8802、既定 --auth-mode bearer / opt-in --auth-mode oauth）
DEVICELAB_DRIVER=hybrid .venv/bin/python -m backend.mcp_server \
  --transport streamable-http --host 127.0.0.1 --port 8802 \
  --auth-mode bearer \
  --include-tags qa,fleet,notify,native,vision,automation
```

- `--auth-mode` は既定 `bearer`（`WWW-Authenticate: Bearer`）。OAuth 2.1 を有効化する場合は `--auth-mode oauth` を使用し、`https://` の `--public-url` を指定する（`validate_oauth_issuer_url` により、ループバック `127.0.0.1` / `localhost` / `::1` での検証時のみ `DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK=1` で `http://` を許可、それ以外は起動時に `ValueError` で Fail-Fast）。
- `--public-url`（例: `https://mcp.example.com`）は `--transport streamable-http` 時に `--auth-mode oauth` と `--auth-mode bearer` の双方で有効であり、`build_transport_security_settings` を通じて FastMCP の DNS リバインディング保護を維持したままリバースプロキシ経由の外部ホストおよびオリジンを許可リストへ追加する（`http` / `https` かつ非空ホストを受理し、IPv6 ホストは `[...]` で囲む。非 `http(s)` スキームやホスト欠落時は `ValueError` で起動時 Fail-Fast）。なお `--auth-mode bearer` で `--public-url` を省略した場合はカスタム `transport_security` オブジェクトを渡さない（`backend/mcp_server.py`）。

- `--include-tags` 指定時も `core` タグ（`list_devices`）は常時公開されます。
- `vision` / `automation` / `native` タグは完全分離されており、`--include-tags qa,fleet` 指定時には混入しません。
- `mcp_server.py:main()` は `.start()` を呼ばないパッシブな `AutomationRunner` を注入するため、`api_server.py` と二重のバックグラウンド監視ループは発生しません。
- HTTP / SSE トランスポートは `--auth-mode bearer` 時に `BearerAuthMiddleware` でラップし、定数時間比較の Bearer トークン検証を必須化（未認証・不正トークンは HTTP `401` / WS `1008`）。一方、`--auth-mode oauth` 時は `BearerAuthMiddleware` を経由せず FastMCP の OAuth 2.1 アプリを直接起動する（`backend/mcp_server.py`）。
- 破壊的・電源系操作は `DEVICELAB_ALLOW_WRITE`（既定 `0`）の環境変数ゲートで保護されます。なお `DEVICELAB_ALLOW_SHELL` は予約済み環境変数（既定 `0`、`backend/core/security.py` の `allow_shell()` は呼び出し元 0 件）であり、現行実装にホストシェル実行ツールは存在しません。

### 2.2 登録ツール一覧（全 32 ツール / 8 タグ）

| タグ | ツール名 | 主な用途 | 注意点 |
| --- | --- | --- | --- |
| `core` | `list_devices` | 接続中端末一覧・状態取得 | 2.0s TTL キャッシュ利用、`--include-tags` に関わらず常時有効 |
| `fleet` | `batch_actions` | 複数操作のバッチ実行（11 アクション） | 排他ロックは `Fleet.session(serial)` 経由。`tap`（`near_text`/`include_post_hint`）・`dismiss_keyboard`・`set_picker`・`tap_ocr`・`swipe_row`・`handle_alert` を含み、失敗時は `failed_step` で中断 |
| `fleet` | `get_screenshot` | スクショ取得（Base64 任意） | 黒画面時は `flag_secure_suspected: true` |
| `fleet` | `get_ui_tree` | 圧縮 UI ツリー取得 | 空 `EditText` / `Switch` / `RadioButton` を保持 |
| `fleet` | `wait_for_element` | 要素出現待機 | ポーリング間隔でロック解放 |
| `fleet` | `tap_element` | 要素指定タップ | 対象端末の `asyncio.Lock` 内で直列化 |
| `fleet` | `input_text_safe` | 安全なテキスト入力 | `clear_by_keys()`（5 回分割）＋ `set_text()` / iOS WDA `/wda/keys` |
| `fleet` | `set_picker_value` | 汎用ピッカー値設定（3 段階収束） | iOS `XCUIElementTypePickerWheel`（汎用数値フォーマット正規化候補 Direct→距離別初期オフセット＋オーバーシュート反転縮小→打ち切り、`current_value` / `format_hint` 返却）/ Android `NumberPicker`、`observe_delta` 対応 |
| `fleet` | `dismiss_keyboard` | ソフトキーボード非表示化 | iOS（WDA `/wda/keyboard/dismiss`）・Android（`mInputShown` 確認時のみ `KEYCODE_BACK`）共通 |
| `fleet` | `list_apps` | インストール済みアプリ一覧 | iOS は明示的に非対応レスポンス |
| `fleet` | `open_app` | アプリ起動 | パッケージ / Bundle ID 厳格バリデーション |
| `fleet` | `get_notifications` | 通知一覧取得 | Android `dumpsys notification --noredact` パース |
| `fleet` | `dispatch_fleet_jobs` | 複数端末への並列タスク投入 | 非同期ジョブ管理 |
| `qa` | `web_sync_and_inspect` | 指定 URL の並列同期＋検査 | Chrome 前面化＋`context.new_page()` 厳守 |
| `qa` | `run_visual_qa` | レイアウト崩れ・tap 領域検査 | 黒画面検知時は即座に `hitl_required` |
| `qa` | `export_audit_bundle` | 監査バンドル 3 点セット生成 | コンタクトシート PNG / JSON / `fix-plan.md` |
| `hardware` | `hardware_vbus_cycle` | USB ハブ VBUS リセット | 環境変数ゲート必須（破壊的操作） |
| `notify` | `triage_notifications` | 通知トリアージ・OTP 抽出 | 純粋関数ベース、誤検知抑制 |
| `notify` | `wait_for_notification` | 通知待機（OTP 等） | 待機中は端末ロックを解放 |
| `native` | `run_native_workflow` | 最大 20 ステップのネイティブ巡回（13 アクション） | `{{otp}}` 展開・OTP リダクション、`set_picker`・`dismiss_keyboard`・`swipe_row`・`handle_alert`・`tap_element` の `near_text` 対応、Stall Circuit Breaker 即打ち切り、失敗時は `_fail_workflow` から単一回の `cockpit_focus` HITL 引継 |
| `native` | `open_deep_link` | 安全な Deep Link / URI 起動 | `validate_deep_link` で危険スキーム・メタ文字拒否。Android `am start -W -a VIEW -d <quoted>` / iOS WDA `POST /session/{sid}/url` |
| `vision` | `get_semantic_view` | OCR 意味解析・座標・`dhash` 取得 | `0.0..100.0` パーセント座標・`orientation`・中央クロップ 64bit `dhash`。軽量スナップショット更新、既定 `include_som_image=False` |
| `vision` | `get_screen_delta` | セマンティック差分取得（Phase 6A） | `dhash` ハミング距離＋OCR `Counter` 多重集合差分（`added` / `removed` / `screen_changed`）。`update_baseline=False` 可 |
| `vision` | `wait_for_screen_settled` | 64×64 差分による描画収束待機 | スリープ中は `Fleet.session(serial)` ロック非保持、タイムアウト時は例外を投げず best-effort（`timed_out: True`） |
| `vision` | `tap_ocr_text` | OCR 正規表現マッチ要素タップ | `occurrence` 負インデックス対応、`observe_delta=True` で事後 `get_screen_delta` 同梱 |
| `vision` | `scroll_to_ocr_anchor` | OCR アンカー探索スクロール | 縦 `(74→26)` / 横 `(68→32)`・`duration_ms=650` 慣性抑制スワイプ、`observe_delta=True` で事後 `get_screen_delta` 同梱 |
| `automation` | `list_automations` | Automation プラグイン一覧・状態取得 | パッシブ `AutomationRunner.snapshot()` 返却（`watchers` / `active_watcher_count` / `latest_event_seq` / `skip_by_serial` 含む） |
| `automation` | `set_automation_enabled` | 端末別 Automation ON/OFF 切替 | `automations_state.json` 永続化 |
| `automation` | `run_automation_once` | 端末別 Automation 即時 1 回実行 | `KeyError` / `ValueError` / 未設定時は `ok: False, error` 返却 |
| `automation` | `arm_watcher` | 宣言的動的ウォッチャー登録 | 5 トリガー / 5 アクション、ReDoS 検証・上限・TTL / `one_shot` 対応、`automations_state.json` へ永続保存 |
| `automation` | `disarm_watcher` | 動的ウォッチャー解除・端末切離し | `watcher_id` 指定で削除、`serial` 指定で切離し／単一端末時は削除（`validate_serial` 検証） |
| `automation` | `poll_automation_events` | 共有イベント Inbox ポーリング | SQLite WAL 経由の SEP-3415 互換返却（`events`, `cursor`, `latest_seq`, `truncated`, `has_more`, `next_poll_ms`, `timed_out`） |

### 2.3 主な環境変数（名前のみ）

| 環境変数 | 用途 |
| --- | --- |
| `DEVICELAB_DRIVER` | `mock` / `android` / `ios` / `hybrid` |
| `DEVICELAB_API_TOKEN` | REST API / HTTP MCP 用 Bearer トークン（`--auth-mode oauth` 時はオペレータ承認トークンとして必須、`/mcp` 直接バイパス不可） |
| `DEVICELAB_OAUTH_CLIENT_ID` / `DEVICELAB_OAUTH_CLIENT_SECRET` / `DEVICELAB_OAUTH_REDIRECT_URIS` | `--auth-mode oauth`（`SingleOwnerOAuthProvider`）有効化時の必須 OAuth 2.1 クライアント設定（欠落時は Fail-Fast） |
| `DEVICELAB_OAUTH_ALLOW_HTTP_LOOPBACK` | 既定 `0`。`1` 設定時のみ `--auth-mode oauth` の `http://` issuer URL をループバック（`127.0.0.1` / `localhost` / `::1`）限定で許可（非ループバックは常に `https://` 必須） |
| `DEVICELAB_ALLOW_WRITE` | 書き込み・物理電源操作ゲート（既定 `0`） |
| `DEVICELAB_ALLOW_SHELL` | 予約済み環境変数（既定 `0`、`backend/core/security.py` の `allow_shell()` は呼び出し元 0 件・ホストシェル実行ツールなし） |
| `DEVICELAB_OUTPUT_DIR` / `DEVICELAB_MAX_AUDIT_BUNDLES` / `DEVICELAB_MAX_AUDIT_BYTES` | 監査バンドル出力先・保持上限 |
| `DEVICELAB_SCREENSHOT_CONCURRENCY` / `DEVICELAB_IOS_SCREENSHOT_CONCURRENCY` | スクショ同時取得数上限 |
| `DEVICELAB_SCRCPY_EMBED_BASE_URL` | `ws-scrcpy-web` 埋め込みベース URL |
| `DEVICELAB_WIFI_STORE_PATH` | Wi-Fi ADB JSON ストアパス（既定 `~/.devicelab/wifi_targets.json`） |
| `DEVICELAB_ADB_WIFI_TARGETS` | 後方互換用の環境変数ターゲット（カンマ区切り `host:port`） |
| `DEVICELAB_WDA_ENDPOINTS` / `DEVICELAB_WDA_MAP_FILE` / `DEVICELAB_WDA_URL` / `DEVICELAB_WDA_MJPEG_URL` | iOS WDA ルーティング設定 |
| `DEVICELAB_AUTOMATION_STATE_PATH` | 任意：`automations_state.json` および隣接 SQLite WAL `automations_events.db` の明示パス指定 |

### 2.4 Phase 5 Vision Assist / Automation レイヤー構成・Workflow 契約

- **レイヤー構成（`backend/automations/`）**:
  - `ocr_vision.py`: キャッシュバイナリ `~/.devicelab/bin/devicelab-vision-ocr-v2`。`--json` 指定時は `["ja-JP", "en-US"]` かつ左上原点 Y 軸反転済み JSON を出力、引数なし呼び出しは従来互換プレーンテキストを維持。`DEVICELAB_DRIVER=mock` では `swiftc` を呼ばず決定論的ダミー `OcrBox` を返却。
  - `vision_assist.py`: `Pillow` と標準ライブラリのみの純粋同期ヘルパー（`decode_png_image`, `compute_dhash`, `hamming_distance`, `frame_diff_ratio`, `render_som_png_b64`, `analyze_frame_semantics`, `match_ocr_pattern`）。`Fleet` からは常に `asyncio.to_thread` 経由で呼び出し。
  - `base.py` / `registry.py` / `runner.py` / `scripts/the_tower_watch.py`: プラグイン式 Automation 基盤（Wave ラベル必須 ROI OCR および Gem シアン・白の独立カウント検知）。
- **`run_native_workflow` 全 13 アクション契約（`backend/modules/native_workflow.py`）**:
  - 既存 6 種：`open_app`, `wait_for_element`, `tap_element`（Phase 12 でオプション `near_text` 追加）, `input_text`, `wait_for_notification`, `keyevent`
  - Phase 5 追加 3 種：`wait_for_settled`（`fail_on_timeout` 既定 `False`）, `tap_ocr`, `scroll_to_ocr`
  - Phase 8 追加 1 種：`set_picker`（`target_value`, `wheel_index`, `max_steps`, `order`）
  - Phase 12 追加 3 種：`dismiss_keyboard`, `swipe_row`（`anchor_text`, `direction`, `duration_ms`）, `handle_alert`（`alert_action`, `optional`）
  - 入力検証（正規表現コンパイル・`direction`・`max_swipes` 等）はセッションロック取得前に完結。
- **`FLAG_SECURE` / 単一 HITL 発火フロー**:
  - 黒画面検知時は OCR をスキップし `DeviceStatus.HITL_REQUIRED` をマーク。
  - `tap_ocr_text` / `scroll_to_ocr_anchor` の単体 MCP 呼び出しは既定 `hitl_on_not_found=True` で `_trigger_vision_hitl` を発火。
  - `run_native_workflow` 経由では `hitl_on_not_found=False`（`_capture_ocr_frame(..., trigger_hitl=False)` およびスワイプ後 `FLAG_SECURE` 分岐含む）で呼び出し、失敗時は `_fail_workflow` のみから単一回の `cockpit_focus` をブロードキャスト（`redact_otp_payload` で OTP リダクションを保証）。
- **Phase 7 永続・IPC・非干渉契約（`backend/automations/`）**:
  - **状態共有とホットリロード**: `api_server.py`（Active 単一オーナー）と `mcp_server.py`（Passive、`.start()` 非呼出）は `DEVICELAB_AUTOMATION_STATE_PATH`（未指定時は `output_root/automations_state.json`）で同一パスを解決し、`os.stat()`（`st_mtime_ns`, `st_size`）変化検知で無再起動ホットリロードします。ウォッチャー空時は `"watchers"` キーを省略して既存スキーマ互換を維持。
  - **クロスプロセスイベント Inbox（`event_store.py`）**: 隣接 SQLite WAL `automations_events.db` により単調増加 `seq`・通知 OTP / 長文サニタイズ・SEP-3415 互換ポーリング（`wait_timeout_sec` 待機対応）をプロセス間共有。
  - **非干渉 3 条件と並列巡回**: `run_due_once()` は `asyncio.Semaphore` で端末単位並列実行しつつ、ロック保持中（`skipped_locked`）・`HITL_REQUIRED`（`skipped_hitl`）・人間操作クールダウン中（`skipped_human_active`）の端末を即スキップ（破壊的アクション直前にも再確認）。WDA 経由の人間操作記録は `backend/wda_proxy.py` 非接触のまま `api_server.py` の `WdaHumanInteractionMiddleware` で記録。
  - **Phase 7.5 REST API / WS 同期（`api_server.py` / `runner.py`）**:
    - `GET /api/automations/events`（認証不要、`serial` / `source_id` / `since_seq` / `limit` / `order=desc|asc`、SEP-3415 互換非ブロッキング取得）
    - `DELETE /api/automations/watchers/{watcher_id}`（Bearer 必須・単体緊急 Disarm、不在時は HTTP `404`）
    - `DELETE /api/automations/watchers?serial=<serial>`（Bearer 必須・端末単位一括 Disarm）
    - `WS /ws/events` へ `automation_updated`（最小メタデータ 6 キー：`reason`, `serial`, `source_id`, `event_type`, `latest_event_seq`, `active_watcher_count`、生テキスト非含有）を配信。
  - **Phase 8 iOS WDA / 安全機構契約（`wda_proxy.py` / `ios_webkit.py` / `fleet.py`）**:
    - 再入可能 `tree_snapshot_scope()`：Live Touch 低レイテンシ既定（`snapshotMaxDepth=1`）を常時解除せず、ツリー／要素操作スコープ中のみ `50` へ一時昇格して `finally` で復元（ネスト時は最外殻入退室のみ送信）。
    - 要素系 HTTP `404`（`no such element` / `stale element reference` 等）では `_is_invalid_session()` が `False` を返し、セッション再生成による UUID 消失を抑止（`status == 27`・空／非 JSON 404 も `False` 化し、`_is_no_such_alert_payload()` は無条件 404=`True` を廃止、`tree_snapshot_scope()` 入場時例外/`CancelledError` は同期デクリメントでロールバック）。
  - **Phase 11–12 Hardening 関連契約**：
    - Dogfood API（`api_server.py`）: `/api/dogfood/bundles/{id}/files/{filename}` の JSON（`meta.json`, `action_history.json`）はサニタイズ済み `JSONResponse`（`Content-Disposition: attachment`・上限 `16 MiB`・`404`/`413`/`422`、生 `FileResponse` フォールバックなし）、循環 symlink は `(OSError, RuntimeError)` 捕捉で安全スキップ、`_MAX_SANITIZE_DEPTH = 32` 超過は `"<max_depth>"` 置換（`recording.mp4` は `FileResponse` / Range `206` 維持）。
    - Dogfood CLI（`scripts/dogfood_capture.py`）: 破損・非 `dict`・必須キー欠損の `.active_capture.json` は削除して固着を防止し、`bool` / 非 `int` PID は `_parse_state_pid` で `0` 化（有効 `dict`＋`bool`/非 `int` PID 単体破損時は `_stop_pid` をスキップして削除）。
    - Android アラート（`android_adb.py`）: `_read_foreground_package()` は既定 `raise_on_error=False`（`KEYCODE_F5` 互換）、`handle_system_alert()` のみ `raise_on_error=True`（全 `dumpsys` 失敗時 `RuntimeError`・例外文言にシリアル非含有）とし、テキストフォールバックは `clickable` 必須＋完全一致のみ。
    - `Fleet` 汎用 Stall Circuit Breaker：連続無変化または同一操作無変化が `3` 回に達した時点で遮断（`escalate_on_stall=True` 時は `HITL_REQUIRED`＋`cockpit_focus` 発火、`open_app` / `open_deep_link` 成功や `screen_changed=True` でリセット）。
  - **Phase 8.2 `action_pulse` 視覚フィードバック契約（`action_pulse_store.py` / `fleet.py` / `api_server.py` / `frontend/`）**:
    - `WS /ws/events` へ固定 12 キー（`type`, `seq`, `serial`, `kind`, `source`, `x_pct`, `y_pct`, `x2_pct`, `y2_pct`, `duration_ms`, `ok`, `ts`、生テキスト・OCR 文言・OTP 非含有、`0..100` 座標）を配信。
    - `com.devicelab.server` 内操作は `"direct"`（即時 `broadcast`）、スタンドアロン `stdio` MCP 操作は `action_pulses.db`（WAL）経由 `"ipc"` → `0.15s` 間隔中継、`DEVICELAB_DRIVER=mock` かつ DB パス未設定時は `"off"`。
    - `ContextVar` で二重発火を抑止。Android `tap_element` は `bounds` 取得成功時はパルス発火（`el.info` 取得失敗時はスキップ、`tap_coordinates` / `tap_ocr_text` / `swipe` は発火）。
    - 描画層は `.card-tap-overlay` と分離した兄弟レイヤー `.action-pulse-layer`（Overview / Fleet タイルおよび iOS Live Touch `.live-touch-wda__viewport`、Android `#liveTouchIframe` 非接触、1 レイヤー上限 6 件、自動破棄）。
- **Android / HyperOS 4 / SDK 37 ドライバ規約**：ロック解除・文字入力・UI ツリー圧縮・Chrome CDP・Overview `F5` リロード等の正本は [`AGENTS.md`](../AGENTS.md) §3.2 を参照してください。

### 2.5 標準 `ErrorCode` リファレンス（全 20 コード・正本）

Fleet・ドライバ・MCP 失敗応答（`ok: false`）が返す小文字 snake_case のワイヤ `error_code`（正本実装：`backend/core/errors.py` の `ErrorCode` / `_DEFAULT_RETRYABLE` / `_DEFAULT_HINTS`）の全 20 コード一覧です。ハードウェア・WDA 障害の手動切り分けラベル（`AUTH_TRUST_REQUIRED` / `ENUM_LOST` / `API_DOWN`）との対応および実機復旧手順は [`docs/ops/fleet-and-health-runbook.md`](ops/fleet-and-health-runbook.md) §4 を参照してください。

| `error_code`（ワイヤ値） | 既定 `retryable` | リカバリ指針（`_DEFAULT_HINTS` 準拠） |
| --- | --- | --- |
| `invalid_argument` | `false` | スキーマに従って不正または欠落したツール引数を修正し、再実行する。 |
| `permission_denied` | `false` | 書き込み系・ハードウェア電源ツールを呼び出す前に、サーバー側で `DEVICELAB_ALLOW_WRITE=1` を設定する。 |
| `automation_not_configured` | `false` | Automation ツール呼び出し前に `AutomationRunner` を構成してサーバーを起動する。 |
| `unsupported_operation` | `false` | 対象プラットフォームでサポートされる代替手段（OCR タップ・Deep Link・既知 Bundle ID 等）を使用する。 |
| `element_not_found` | `true` | `visible_candidates` を確認し、スクロールして対象を表示するかセレクタを絞り込んで再試行する。 |
| `anchor_not_found` | `true` | `visible_candidates` で表示中のアンカーラベルを確認するか、スクロール後に `near_text` を再試行する。 |
| `ocr_target_not_found` | `true` | `visible_candidates` を確認し、OCR 正規表現や `min_confidence` を緩和するかスクロールして再試行する。 |
| `scroll_end_reached` | `false` | スクロール末端まで対象が見つからなかったため、画面状態を確認するか逆方向へ探索する。 |
| `wait_timeout` | `true` | `visible_candidates` またはスクショで画面状態を確認し、タイムアウト延長またはセレクタ更新で再試行する。 |
| `screen_settle_timeout` | `true` | タイムアウト後も画面アニメーションが継続しているため、best-effort で続行するか `timeout_sec` / `diff_threshold` を引き上げて再試行する。 |
| `flag_secure_blocked` | `false` | アプリが `FLAG_SECURE` 保護画面を表示中のため、HITL（Live Touch）で人間へ引き継ぐ。 |
| `stall_circuit_breaker` | `false` | 反復操作で画面変化がないため、`open_app` / `open_deep_link` / `dismiss_keyboard` / `handle_alert` で回復するか、`reset_stall=True` で別戦略を再試行する（または HITL へエスカレーション）。 |
| `workflow_step_failed` | `true` | `failed_step_index`・`failed_step_number`・`remaining_steps` を確認してワークフローを修正または再開する。 |
| `batch_step_failed` | `true` | `failed_step_index`・`failed_step_number`・`remaining_steps` を確認して残りのバッチ操作を修正または再開する。 |
| `driver_screenshot_failed` | `true` | USB／端末接続およびスクショ取得ツールを確認したうえでスクショ取得を再試行する。 |
| `driver_wda_unavailable` | `true` | 対象 iOS 端末の WebDriverAgent 稼働・疎通を確認して再試行する（手順は [`docs/ops/fleet-and-health-runbook.md`](ops/fleet-and-health-runbook.md) §4.2）。 |
| `driver_action_failed` | `true` | 端末接続と画面状態を確認し、操作を再試行するか OCR へフォールバックする。 |
| `device_not_found` | `true` | `device_candidates` を確認するか `list_devices` で接続中シリアルを確認し、有効なシリアルで再試行する。 |
| `ambiguous_device` | `true` | 複数の接続中端末に一致したため、`device_candidates` から正規シリアルを 1 台選んで再試行する。 |
| `internal_error` | `false` | エラーメッセージとサーバーログを確認し、根本原因を修正してから再試行する。 |

---

## 3. 接続・ネットワーク構成

### 3.1 USB / Wi-Fi ADB 自動統合と永続ストア

- **永続ストア（`backend/core/wifi_store.py`）**：
  - 既定パス `~/.devicelab/wifi_targets.json`（`DEVICELAB_WIFI_STORE_PATH` で上書き可）。
  - 一時ファイル＋`os.fsync`＋`os.replace` によるアトミック更新。
  - スキーマ：`{"targets": [{"target": "100.x.y.z:5555", "hardware_serial": "<HW_SERIAL>", "updated_at": "<ISO8601>"}]}`
  - 入力検証：先頭ハイフン禁止・ポート `1..65535`・`shell=False` 厳守。
- **`DEVICELAB_ADB_WIFI_TARGETS` 廃止後の運用**：
  - `com.devicelab.server.plist` の暫定環境変数は撤去済み。UI の **Hardware アコーディオン**（`Wi-Fi化` / `Wi-Fi解除`）または認証付き REST API で JSON ストアを管理します（コード上は環境変数との重複排除マージとして後方互換を維持）。
- **`ro.serialno` 重複排除（USB 優先・自動フォールバック）**：
  - `AndroidAdbDriver` が `ro.serialno` をシリアル別にキャッシュし、`list_devices()` で同一ハードウェアシリアルの USB 端末と Wi-Fi 端末（`host:port`）を統合。
  - 両方オンライン時：USB を優先して 1 台に統合（`connection_type: "usb"`, `wifi_target: "100.x.y.z:5555"`）。
  - USB 抜去時：Wi-Fi 端末が `connection_type: "wifi"` として自動的に表示継続。
- **自動再接続ガード**：
  - 起動時（`android` / `hybrid`）および `list_devices()` 時に未接続ターゲットを並列 `adb connect`（1 ターゲット `2.0s` タイムアウト、失敗時 `20.0s` クールダウン、`asyncio.Lock` 保護）。
  - 新規接続成功時のみ `devices_changed` をブロードキャスト。
- **Wi-Fi 化 / 解除 API（`Depends(require_auth)` 必須）**：
  - `POST /api/devices/{serial}/wifi/enable`：任意 `host` / `port`（既定 `5555`）。`host` 未指定時は `ip -o -4 addr show` から **Tailscale 帯 `100.64.0.0/10` → `wlan*` プライベート → その他プライベート** の優先順で自動選択し、`tcpip` ＋ `connect` ＋ JSON ストア保存＋`devices_changed` 通知。
  - `POST /api/devices/{serial}/wifi/disable`：JSON ストア削除＋`adb disconnect`＋USB 接続中は `adb -s <usb_serial> usb` 復帰＋`devices_changed` 通知。

### 3.2 Tailscale 経由アクセス・キャッシュ・`HITL_REQUIRED` ガード

- **Tailscale 優先**：macOS ローカルネットワーク権限プロンプトを回避するため、Wi-Fi ADB の自動 IP 選択は `100.64.0.0/10` を最優先します。
- **キャッシュ TTL 設計**：
  - `Fleet.list_devices()`：`DEFAULT_DISCOVERY_CACHE_TTL_SEC = 2.0s`（`devices_changed` で世代無効化）。
  - `GET /api/devices/{serial}/screenshot`：`PREVIEW_CACHE_TTL_SEC = 0.8s`（`(serial, max_edge, format)` キー、`ETag` / `If-None-Match` 304 対応）。キャッシュミス時の存在確認は `Fleet.is_device_in_discovery_cache(serial)` を先に参照し、不要な 6 コマンド `_inspect_device()` 連打を抑止。
  - 排他制御：`_preview_lock(clean)` で端末別直列化し、`get_screenshot_semaphore()` は WebP / JPEG / PNG エンコード前に解放。
- **異常系・`HITL_REQUIRED` 誤汚染防止**：
  - `AndroidAdbDriver.take_screenshot()` は `returncode != 0` / 空バイト / PNG マジックバイト（`b"\x89PNG\r\n\x1a\n"`）不一致で `RuntimeError`、タイムアウト（15.0s）で `TimeoutError` を送出。
  - `DeviceSession.take_screenshot()` は有効な PNG のときのみ `is_black_screen()` を評価するため、通信失敗・空バイト・破損データで `HITL_REQUIRED` に誤汚染されません。
  - `device_screenshot()` はタイムアウトを HTTP `504`、取得失敗・不正 PNG を HTTP `502` として返却。

### 3.3 リモート作業前提

- 状態変更系 REST API および HTTP MCP は Bearer トークン認証が必須です。
- PWA の UI 操作（`#btnPwaReload`、`Wi-Fi化` / `Wi-Fi解除`、`#liveIntervalSelect`、Live Touch `Enter` / `Backspace` / `IME 切替`）により、外出先や別ウィンドウからのターミナル操作を最小限に抑えます。

---

## 4. UI / PWA 仕様メモ

- **モード分離（Core 1 デフォルト）**：
  - 既定モードは `overview`（`?mode=overview|qa|fleet` 対応）。
  - `#viewModeSwitcher`（`Grid` / `Compare` 切替）は `state.mode === 'qa'` のみ表示し、Overview / Fleet ではトグル枠ごと非表示（初期 `hidden` で CLS 防止、`state.view = 'grid'` 維持）。
- **PWA 手動リロード**：
  - `#topBarSecondary` 密度を維持するため、`#gridToolbar` 内にコンパクトな `#btnPwaReload`（`再読込`、`aria-label="画面を再読込"`）を配置。モバイルタッチ環境では `min-height: var(--touch-target-compact)` ＋ `::after` 44×44px ヒット領域を確保。
- **ポーリング間隔永続化**：
  - `localStorage` キー：`devicelab.liveMonitorIntervalMs`（許可値：`1000` / `1500` / `2000` / `5000`、不正・未保存時は既定 `1500`）。`try / catch` 保護付き。
- **Service Worker（`frontend/sw.js`）**：
  - Cache Storage を持たないネットワークパススルー構成のため、静的ファイル更新はリロードで即反映されます。
- **Strict CSP**：
  - HTML 内のインラインスクリプト／インラインイベントハンドラ（`onclick` 等）禁止。全イベントは `frontend/app.js` の `addEventListener` で配線。
- **オンデマンド単一端末プレビュー更新**：
  - `refreshDevicePreview()` により `clearPreviewEtags([serial])` ＋ `fresh=1&t=<ts>` ＋ 旧 Blob URL 解放（`URL.revokeObjectURL`）を単一端末限定で実行。
- **Live Touch ソフトキーボード制御**：
  - `#liveTouchTextForm` 内に **Enter (`KEYCODE_ENTER`)** / **Backspace (`KEYCODE_DEL`)** / **IME 切替** を配置（ポップオーバーは閉じず連続操作可能、`Escape` でフォーカス復帰）。Android 側は `dumpsys input_method` の `mInputShown` を確認し、表示中のみ `KEYCODE_BACK` で安全に非表示化。
- **Watchers & Events モーダル（Phase 7.5 / キャッシュバスト `?v=20261221-watchers`）**：
  - Inspector の `Automation` アコーディオン内 `#btnOpenWatchersModal` から明示起動する `#watchersModal` を追加（閉時は `GET /api/automations/events` を非ポーリング、`shouldBlockGlobalStreamDeckShortcut` で開放中のショートカット誤爆を抑止）。
  - Overview タイルにはアクティブ Watcher 存在時または直近スキップ中のみ軽量バッジ（`.watcher-tile-badge` / `.watcher-skip-badge`）を表示。WS `automation_updated` 受信時は 350ms デバウンスでスナップショット（モーダル開放時はイベントも）を自動再取得。

### 4.1 StreamDeck / グローバルショートカット対応表

すべて修飾キー **`Ctrl + Alt + Shift`** 併用（`Meta` 非併用）。監査／通知モーダル表示中・Live Touch ポップオーバー展開中・入力欄フォーカス中は抑止されます。

| キー | 動作 | 呼び出し処理 |
| --- | --- | --- |
| `Digit1`〜`Digit9` | 該当スロット端末の Live Touch を開く／切替 | `switchLiveTouchDevice(dev)` |
| `Digit0` | Live Touch モーダルを閉じる | `closeLiveTouchModal()` |
| `KeyL` | グリッドレイアウトを循環切替（`fit-all` → `grid-2x2` → `row-scroll`） | `setGridLayout()` |
| `KeyF` | 俯瞰（`fit-all`）へ切替 | `setGridLayout('fit-all')` |
| `KeyG` | 2×2（`grid-2x2`）へ切替 | `setGridLayout('grid-2x2')` |
| `KeyR` | 横 1 列（`row-scroll`）へ切替 | `setGridLayout('row-scroll')` |
| `KeyM` | `grid` ↔ `compare` 切替（`compare` 突入時は自動で `qa` モードへ遷移） | `setCockpitMode('qa')` / `setViewMode()` |
| `KeyO` / `KeyQ` / `KeyD` | `overview` / `qa` / `fleet` モード切替 | `setCockpitMode()` |

---

## 5. Stitch Loop / PR 運用メモ

### 5.1 役割分担と `Stitch_PR_Triage` 記録ルール

- **Stitch Loop（クラウド）**：`MockFleetDriver` と `pytest` / Playwright で完結する UI・テスト・リファクタ・監査バンドル・MCP スキーマ改善を PR 化。実機ドライバ固有ワークアラウンド（`AGENTS.md` §3）の推測変更は禁止。
- **Antigravity（ローカル Mac mini）**：実機検証が必要なドライバ・USB/Wi-Fi 統合・LaunchAgent 反映、および PR のドッグフーディング・マージ。
- **`Stitch_PR_Triage` 記録原則**：
  - 影響ファイルが非接触スコープに触れていないか、秘匿情報・`8799` 参照が混入していないかを先に確認。
  - CI（`backend` / `ui-core-smoke` 3 shards / `ui-qa-smoke` 3 shards）の全通過を確認し、既存テストの意図しない緩和・削除がないことを検証して判定を記録。

### 5.2 サーバー再起動不要の判定基準

非接触境界および変更範囲ごとの `com.devicelab.server` 再起動要否は、本書 **§1.3（非接触対象・保護境界および再起動基準）** を参照してください。

### 5.3 標準検証コマンド

```bash
# 静的解析・構文チェック
.venv/bin/ruff check backend tests
node --check frontend/app.js

# 非 UI テスト（実機不要 / MockFleetDriver）
DEVICELAB_DRIVER=mock .venv/bin/python -m pytest -q -m "not ui"
DEVICELAB_DRIVER=mock .venv/bin/python -m pytest -q tests/test_vision_and_workflow.py

# UI 2 層スモーク（ローカル並列）
./scripts/run_ui_smoke.sh core 3
./scripts/run_ui_smoke.sh qa 3
```

---

## 6. 実運用トラブルシュート早見表

### 6.1 症状別早見表

| 症状 | 疑わしい原因 | 一次切り分け（Read-Only 確認） | 復旧アクション |
| --- | --- | --- | --- |
| **ADB 切断 / Wi-Fi ターゲット未復帰** | ① `~/.devicelab/wifi_targets.json` に未登録<br>② 接続失敗後の `20.0s` クールダウン中<br>③ 充電専用ケーブルにより `adb tcpip 5555` 不可<br>④ 端末のワイヤレスデバッグ／Tailscale 切断<br>⑤ USB / Wi-Fi 同時接続時の USB 優先重複排除（正常動作） | `adb devices -l` で `device` / `offline` 状態を確認。`cat ~/.devicelab/wifi_targets.json` で登録有無を確認（生値を共有・コミットしない）。`curl -sS http://127.0.0.1:8801/api/devices` で `connection_type`（`"usb"` / `"wifi"`）と `wifi_target` を確認。 | 20 秒以上待って自動再接続を確認。端末側で Tailscale / ワイヤレスデバッグを有効化し、必要ならデータ通信対応 USB ケーブル接続後に UI の Hardware アコーディオン（`Wi-Fi化`）で再登録。USB 復帰時に Wi-Fi 側が消えて USB のみ表示されるのは正常（`ro.serialno` 統合）。 |
| **スクショ HTTP `502` / `504`** | `504`：バックエンド `screencap -p` タイムアウト（`15.0s`）、またはフロント `PREVIEW_REQUEST_TIMEOUT_MS`（`5000ms`）超過。<br>`502`：`returncode != 0`・空バイト・PNG マジックバイト（`b"\x89PNG\r\n\x1a\n"`）不一致（`FLAG_SECURE` とは別経路）。 | `curl -sS -o /dev/null -w "%{http_code} %{time_total}s\n" "http://127.0.0.1:8801/api/devices/<serial>/screenshot?max_edge=480&format=webp"` を実行。端末の画面状態・ADB 疎通（`adb -s <serial> get-state`）を確認。 | 一時的な回線揺らぎはインスペクタの `プレビュー更新`（`#btnRefreshTouchShot`）で単一端末再取得。`502` 継続時は **変更系（Mutating）復旧アクション** として `adb reconnect offline`（[`docs/ops/fleet-and-health-runbook.md`](ops/fleet-and-health-runbook.md) §3 で禁止の `adb kill-server` とは別操作で、オフライン状態の接続のみ再接続）または対象端末の `Wi-Fi化` / `Wi-Fi解除` 再設定を実施。`HITL_REQUIRED` に誤遷移していないことも併せて確認。 |
| **Tailscale 経由の遅延・初回タイムアウト** | ① 高解像度端末（例：`3008x1880`）の `screencap -p` 転送＋WebP エンコード負荷<br>② プレビューキャッシュミス（`PREVIEW_CACHE_TTL_SEC = 0.8s` 切れ）<br>③ `Fleet.list_devices()`（`2.0s` TTL）未ヒット時のフル `_inspect_device()`<br>④ 同時取得数上限（`DEVICELAB_SCREENSHOT_CONCURRENCY`、既定 `4`）での待ち行列 | 上記 `curl` を初回・2 回目で連続計測（初回が数秒でも 2 回目が数 ms ならキャッシュ正常）。`#liveIntervalSelect` の現在値を確認。 | 広域・Tailscale 運用では `#liveIntervalSelect` を `2s` または `5s` に引き上げ（`localStorage` 永続化で再起動後も保持）。必要時のみ `DEVICELAB_SCREENSHOT_CONCURRENCY` を調整（`1..12`）。 |
| **PWA キャッシュ・表示ズレ** | ① ブラウザが古い HTML / JS を保持している（`sw.js` はパススルーだがブラウザメモリ・`ETag` 304 は残る）<br>② ポーリング間隔（`devicelab.liveMonitorIntervalMs`）の意図しない値<br>③ Overview / Fleet モードで `#viewModeSwitcher`（`Grid` / `Compare`）が非表示（仕様） | `curl -sS http://127.0.0.1:8801/` で最新 HTML 配信を確認。DevTools Application / Console で `localStorage.getItem('devicelab.liveMonitorIntervalMs')` と `document.body.dataset.cockpitMode` を確認。 | 画面内の **`再読込`（`#btnPwaReload`）** を押下。ハードリロード相当が必要な場合はブラウザ再読込を実施。`Grid` / `Compare` 切替を使う場合は上部モードを `Web QA`（または `Ctrl+Alt+Shift+M`）へ切り替える。 |
| **`HITL_REQUIRED` 誤判定の切り分け** | 真正の `FLAG_SECURE` / 黒画面（輝度平均 `< 6.0` かつ標準偏差 `< 4.0`）、または Visual QA / `run_native_workflow` 失敗時の遷移。なお通信失敗・空バイト・非 PNG・タイムアウトは Batch B-1 以降 `HITL_REQUIRED` をセットしない設計。 | `/api/devices` の `status` と `/api/devices/<serial>/screenshot` の HTTP ステータスを対比確認：`502`/`504` なら通信／取得エラー、`200` で真っ黒 PNG が返るなら真正の黒画面／`FLAG_SECURE` または端末スリープ。 | 端末ロック解除・保護画面（銀行／認証アプリ等）からの離脱後、画面更新または再検査を実行。コード変更なしで `HITL` が残る場合は対象アプリ表示を確認し、再取得しても再現するか切り分ける。 |
| **iOS / WDA 切断・未復帰（USB 抜線・ポート移動後）** | ① 5 秒ホットプラグ監視の次回サイクル待ち（`idevice_id -l`）<br>② ケーブル／ハブ／前面ポート給電停止など物理層での切断<br>③ 初回 `DerivedData` ビルド中または子プロセス単体異常 | まず 5 秒以上待機して自動復帰を確認。未復帰なら `/tmp/devicelab_wda_map.json`、`/tmp/devicelab-wda-state/<udid>/`、`/tmp/devicelab-wda-dd/<udid>`、`ioreg -p IOUSB`、`pymobiledevice3 usbmux list` を Read-Only 確認。 | 通常の抜き差しでは `com.devicelab.wda` / `com.devicelab.server` の手動再起動は不要。USB 層に居ない場合はケーブル・ハブ・ポート（給電余裕）を切り分け。USB 層に居るのに WDA が上がらない場合のみ、`com.devicelab.wda` ログ確認の上で明示承認により単体再起動。 |

### 6.2 エスカレーション境界・非接触基準

非接触対象・再起動要否・WDA 単体エスカレーション基準は本書 **§1.3（非接触対象・保護境界および再起動基準）** および [`docs/ops/fleet-and-health-runbook.md`](ops/fleet-and-health-runbook.md) を参照してください。


## 7. 基準仕様・運用ランブックへの導線（2026-12-25 時点）

- **公開契約 SSOT・ロードマップ**: [docs/SPEC.md](SPEC.md)（全体アーキテクチャ詳細はルート [SPEC.md](../SPEC.md)）
  - Phase 13 確定契約: `ToolAnnotations` 32/32（Read-Only 13 / Destructive 3 / Standard 16、`open_deep_link`・`web_sync_and_inspect` は `openWorldHint=True`）、既定 `--auth-mode bearer`（`WWW-Authenticate: Bearer`）、opt-in `--auth-mode oauth`（`SingleOwnerOAuthProvider`: HTTPS issuer 強制・`/oauth/approve` Strict-CSP 承認フロー・DCR 無効・`redirect_uri` 厳格許可リスト・`hmac.compare_digest`・単回利用 PKCE S256・5回失敗/60秒ロックアウト・refresh rotation 上限 32・`DEVICELAB_API_TOKEN` 直接バイパス禁止；詳細な契約仕様は [docs/SPEC.md](SPEC.md) §2 を参照）。
- **端末体制・ヘルス切り分け**: [docs/ops/fleet-and-health-runbook.md](ops/fleet-and-health-runbook.md)
- **Dogfooding・台帳トリアージ**: [docs/ops/dogfooding-and-triage-guide.md](ops/dogfooding-and-triage-guide.md)（および滞在向け補足 [docs/dogfooding_guide.md](dogfooding_guide.md)）
- **リリース・セキュリティゲート**: [docs/ops/release-and-security-checklist.md](ops/release-and-security-checklist.md)

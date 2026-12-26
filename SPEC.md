# DeviceLab 技術仕様書（v2.1 / 俯瞰・即応 HITL コックピット ＆ 異 OS・多台数 MCP / Fleet 基盤）

- **初版作成日**: 2026-12-10
- **ステータス**: Phase 1–13 完了（USB/Wi-Fi ADB 統合・スクショ安定化・PWA リロード・MCP **32 ツール / 8 タグ**・`run_native_workflow` **13 アクション**・`ToolAnnotations` 32/32）→ 運用・継続改善フェーズ（詳細な変更履歴は `git log` を参照）
- **ベース知見**: `phone_farm_specification_v1.md`（旧名称・リポジトリ外資料、実機 PoC 完了知見）＋ 2026-12-10 Deep Research ＋ 実機運用フィードバック
- **公開契約 SSOT**: [`docs/SPEC.md`](docs/SPEC.md)（MCP 32 ツール契約・`ToolAnnotations` 32/32・`--auth-mode bearer` / opt-in OAuth 2.1・赤化境界・Stage 1〜4 ロードマップ。本書 `SPEC.md` は全体アーキテクチャ・内部設計詳細を担当）
- **実運用リファレンス**: [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](docs/CURRENT_ARCHITECTURE_AND_MCP.md)（稼働サービス・MCP 32 ツール・接続設定・トラブルシュート早見表）
- **対象リポジトリ**: `devicelab`（公開 GitHub リポジトリ・MIT / Apache-2.0 準拠構成）

---

## 1. Positioning & Core Value（優位性の再定義）

### 1.1 DeviceLab が解く課題と固有の価値
DeviceLab は「単体 Android の軽量 MCP ラッパー」を目指さない。単体端末の簡易操作であれば既存ツールと差別化できず、実運用でボトルネックとなる「複数端末の同時把握」と「自動化の例外・認証・決済等に対する人間の即時介入（HITL）」を解決できない。

DeviceLab 固有の優位性は、**モバイル実機向けハイブリッド Computer-Use ハーネス（Physical Device Execution Harness）** として、Callable MCP の 4 層（`Observation` / `Action` / `Guardrails` / `Lifecycle`）で Raw Computer-Use の弱点（画像トークン消費・多段往復遅延・OTP 露出・ソフトキーボード誤タップ・接続断）を吸収しつつ、以下の **2 つの柱を単一のローカル基盤上で両立すること** にある。

1. **俯瞰 & 即応 HITL Web UI（人間の操作・監視コックピット）**
   - 複数台・異 OS（Android / iOS / iPadOS）の物理スマホ・タブレットを **1 画面で俯瞰監視** し、異常・認証要求・確認が必要な瞬間に **Stream Deck / ホットキー起点で Live Touch の HITL 介入へ 0 遅延で切り込める Web UI**。
2. **並列・堅牢な異 OS・多台数 MCP / Fleet 実行基盤（AI エージェントの実行面）**
   - 複数端末・異 OS に対して、排他ロック・ライフサイクル保護・部分失敗隔離を備えた並列操作を提供する **エージェントファーストな MCP / Fleet 実行基盤**。

### 1.2 設計原則（Anti-Drift SSOT）
1. **決定論的制御の徹底（主軸）**:
   - Android は `adbutils` + `uiautomator2 v3.x (u2.jar)` + `Playwright (CDP)`、iOS/iPadOS は `pymobiledevice3` + `ios-webkit-debug-proxy` / WDA ブリッジにより、ミリ秒単位・API コストゼロ・高再現性で制御する。
2. **コア非汚染（Core Purity）**:
   - コアの俯瞰 Web UI と MCP / Fleet 基盤をシンプルかつ高応答に保ち、Web QA / Visual QA・ネイティブ自動化・物理電源制御といった専門機能は **明示的に起動・選択する Modules** として分離する。
3. **Cloud-Sandbox Testability（Stitch Loop 対応境界）**:
   - 物理端末・USB ハブ・OS 固有プロトコルへ依存する処理はすべて `DeviceDriver` / `PowerDriver` インターフェース配下（`backend/core/drivers/`）へ隔離し、**実機ゼロのクラウドサンドボックスでも `MockFleetDriver` により全自動テスト（`pytest` / `ruff`）が 100% パスする構成** を維持する。

---

## 2. 2 層アーキテクチャ（Core ＋ Modules）

DeviceLab は **2 本柱の Core** と、その上でコア画面・コア状態を汚染せず明示的に呼び出される **Modules** の 2 層で構成する。

```text
+-----------------------------------------------------------------------+
|  Modules（専門ツール・MCP セット / コア非汚染・明示的起動）             |
|  - Web QA / Visual QA モジュール (URL同期, 5-check QA, Compare, Bundle)|
|  - ネイティブ自動化 / 通知処理モジュール (Phase 4: notify / native)    |
|  - Vision Assist / Automation プラグイン (Phase 5: vision / ocr_v2)    |
|  - ハードウェア / 電源制御モジュール (PPPS USBハブ, VBUS, 80%充電制御)  |
+-----------------------------------+-----------------------------------+
                                    | 明示的起動・タグ絞込 (--include-tags)
+-----------------------------------v-----------------------------------+
|  Core 1: 俯瞰 & 即応 HITL Web UI   |  Core 2: 異OS・多台数 MCP / Fleet  |
|  - 多台数・異OS 俯瞰グリッド       |  - Fleet.session(serial) 排他ロック |
|  - Stream Deck / ホットキー連携    |  - 並列ディスパッチ・部分失敗隔離   |
|  - Live Touch 即時介入・安全ロック |  - エージェント基礎 MCP ツール群    |
|  - 介入終了後のクリーンな状態復帰  |  - DeviceDriver / MockFleetDriver  |
+-----------------------------------+-----------------------------------+
                                    |
+-----------------------------------v-----------------------------------+
|  Drivers & Local Bridges (Android ADB/CDP/scrcpy, iOS WebKit/WDA, USB)|
+-----------------------------------------------------------------------+
```

### 2.1 Core 1：俯瞰 & 即応 HITL Web UI
- **デフォルト `overview` モードと 2 層モジュール分離（PR #92 ＋ `#viewModeSwitcher` 限定表示）**:
  - 初期ロード時のデフォルトモードは **`overview`**（Core 1：俯瞰グリッド `#gridView`・Live Touch モーダル導線）とし、`Web QA` ツールバー（`#urlForm` / `#qaBar` / Compare View）・ヘッダーの **`#viewModeSwitcher`（`Grid` / `Compare` 切替枠ごと初期 `hidden`）**・`Fleet` バー（`#fleetBar`）は非表示とする（Overview / Fleet では `state.view = 'grid'` を維持し、単独 `Grid` ボタンの無反応ノイズを排除）。
  - モジュール切替は `?mode=overview|qa|fleet` の URL クエリ、トップバーのモードボタン、または決定論的グローバルホットキー **`Ctrl+Alt+Shift+O`**（`overview`）・**`Ctrl+Alt+Shift+Q`**（`qa`）・**`Ctrl+Alt+Shift+D`**（`fleet`）で明示的に行う。
- **PWA / プレビュー運用仕様（Batch A / B-1）**:
  - **手動リロード導線**: `#topBarSecondary` 密度を維持するため、`#gridToolbar` 内にコンパクトな **`#btnPwaReload`（`再読込`）** を配置（モバイルタッチ環境では `min-height: var(--touch-target-compact)` ＋ `::after` 44×44px ヒット領域）。
  - **ポーリング間隔永続化**: `#liveIntervalSelect` の選択値を `localStorage`（`devicelab.liveMonitorIntervalMs`、許可値：`1000` / `1500` / `2000` / `5000`、既定 `1500`）へ `try / catch` 保護付きで永続化。
  - **Service Worker & Strict CSP**: `frontend/sw.js` は Cache Storage を持たないネットワークパススルー構成。HTML へのインラインイベントハンドラ追加を禁止し、全イベントを `frontend/app.js` の `addEventListener` で配線。
  - **単一端末オンデマンド更新 & ソフトキーボード制御**: `refreshDevicePreview()` で `clearPreviewEtags([serial])` ＋ `fresh=1&t=<ts>` ＋ 旧 Blob URL 解放を単一端末限定で実行。Live Touch `#liveTouchTextForm` 内に **Enter (`KEYCODE_ENTER`) / Backspace (`KEYCODE_DEL`) / IME 切替** を配置（ポップオーバーは閉じず連続操作可能、`Escape` でフォーカス復帰）。
- **Stream Deck / ホットキー / 外部フォーカス API 起点の即応 HITL 介入（PR #94・#97）**:
  - グローバルホットキー（`Ctrl+Alt+Shift+` 修飾、`Meta` 非併用）: `Digit1`〜`Digit9`（端末別 Live Touch）、`Digit0`（閉じる）、`KeyL`（`fit-all` → `grid-2x2` → `row-scroll` 循環）、`KeyF` / `KeyG` / `KeyR`（個別レイアウト）、`KeyM`（`grid` ↔ `compare`、`compare` 突入時は自動で `qa` モードへ遷移）、`KeyO` / `KeyQ` / `KeyD`（モード切替）。
  - **外部フォーカス API（`POST /api/cockpit/focus`）**: Bearer トークン認証付きで `action`（`live_touch` | `close_live_touch` | `select` | `mode` | `layout`）、`serial`、`slot`（1〜9）、`mode`、`layout` を受け付け、`WS /ws/events` へ `cockpit_focus` を即時ブロードキャストしてブラウザ側の端末フォーカス・Live Touch・モード／レイアウトを制御する（`serial` + `slot` 競合や `bool` 型は 422 拒否）。
  - **初期 URL ディープリンク**: `/?focus=<serial>&live_touch=1` または `/?slot=<1-9>&live_touch=1` での初回ロード時に、該当端末の Live Touch モーダルを 1 回のみ自動起動する。
- **安全なロック制御と状態復帰**:
  - HITL 介入時は `Fleet.session(serial)` の排他境界と整合させ、AI エージェントの自動操作と人間のタッチ入力が競合しないように保護する。
  - 介入終了時・モード切替時（特に `qa` から `overview` / `fleet` への離脱時）は Compare View を `grid` へ戻し、`clearVisualQaOverlays` により一時オーバーレイや介入状態を残留させず確実に通常俯瞰状態へ復帰する（PR #87・#92・#97）。
- **UI 投資の厳格な限定（非汚染ルール）**:
  - コア UI への投資は **「俯瞰性」「Live Touch 応答性」「ホットキー / Stream Deck 連携」** の 3 点に限定する。
  - コア俯瞰画面を汚染する装飾 UI や常駐オーバーレイを増やさない。

### 2.2 Core 2：異 OS・多台数 MCP / Fleet 基盤
- **排他制御・堅牢化（実装済み・PR #83〜#86・#95〜#97）**:
  - すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 経由で実行し、「同一 `serial` は直列化、異なる `serial` は非ブロック並列実行」を保証する。
  - **PR #83**: `Fleet` および `FleetOrchestrator` への事前入力検証・境界チェック（pre-lock input & bound validation）。
  - **PR #84**: 全退出経路でのアイドル状態 per-serial セッションロックの自動回収（idle lock eviction）。
  - **PR #85**: `FleetOrchestrator` の明示的ライフサイクル状態遷移・所有権ガード（lifecycle transition & ownership guards）。
  - **PR #86**: 並列 Fleet 操作における per-serial 部分失敗隔離（1 端末の失敗が他端末の並列実行を巻き込まない設計）。
  - **PR #95〜#97**: `wait_for_element` におけるスリープ中のロック非保持＋`timeout_sec` デッドライン遵守、ADB パーサ／タイムアウト隔離、iOS 非対応レスポンス契約と WDA フォールバック。
- **発見キャッシュ & プレビュー安定化（PR #136・Batch B-1）**:
  - `Fleet.list_devices()` は `2.0s` TTL キャッシュ（`DEFAULT_DISCOVERY_CACHE_TTL_SEC = 2.0`）を保持し、`devices_changed` ブロードキャストで世代無効化する。
  - `GET /api/devices/{serial}/screenshot` は `PREVIEW_CACHE_TTL_SEC = 0.8s`（`ETag` / `If-None-Match` 304 対応）、`_preview_lock(clean)` による端末別直列化、WebP / JPEG / PNG エンコード前の `get_screenshot_semaphore()` 解放を維持しつつ、キャッシュミス時の存在確認を `Fleet.is_device_in_discovery_cache(serial)` 優先として不要なフル `_inspect_device()` 連打を抑止する。
  - `AndroidAdbDriver.take_screenshot()` は `returncode != 0` / 空バイト / PNG マジックバイト（`b"\x89PNG\r\n\x1a\n"`）不一致で `RuntimeError`、タイムアウト（`15.0s`）で `TimeoutError` を送出し、`DeviceSession.take_screenshot()` は有効な PNG のときのみ `is_black_screen()` を評価して `HITL_REQUIRED` 誤汚染を防止する（REST 応答はタイムアウト `HTTP 504` / 取得失敗・不正 PNG `HTTP 502`）。
- **エージェントファーストな基礎 MCP ツール群（全 32 ツール・8 タグ実装済み）**:
  - `core`（1）、`fleet`（12）、`qa`（3）、`hardware`（1）、`notify`（2）、`native`（2）、`vision`（5）、`automation`（6）の計 **32 ツール**を提供（詳細は §5 および `docs/CURRENT_ARCHITECTURE_AND_MCP.md`）。
- **ドライバ抽象化**:
  - `DeviceDriver` / `PowerDriver` プロトコル、`CompositeDriver`（Android + iOS 混在統合）、`MockFleetDriver` により、コア基盤が OS 固有詳細へ直接依存しない構造を維持する。

### 2.3 Modules：専門ツール・MCP セット（コア非汚染・明示的起動）
モジュールはすべて **明示的なユーザー操作・タブ/ビュー選択・MCP タグ指定（`--include-tags`）** によってのみ起動し、コア俯瞰画面へ常駐させない。

1. **Web QA / Visual QA モジュール（タグ: `qa`）**:
   - URL 同期・ブラウザメトリクス収集（`web_sync_and_inspect`）、5-check Visual QA（`run_visual_qa`）、Compare View（横並び比較・同期スクロール）、Audit Bundle 出力（`export_audit_bundle` / `devicelab.audit_bundle.v1`）。
   - Visual QA オーバーレイは QA 実行・確認セッション中のみ表示し、URL 同期・Fleet モード切替・Live Touch 介入時には適切にクリア・隔離する（PR #87 実装済み）。
2. **通知トリアージ＆待機モジュール（タグ: `notify` / Phase 4 完了）**:
   - `backend/modules/notifications.py`（`extract_otp_codes`, `triage_notifications`）および `Fleet.wait_for_notification`（ポーリング間隔中はセッションロック解放＋`timeout_s` 厳守）を提供。
   - HTTP API：`GET /api/devices/{serial}/notifications`、`POST /api/devices/{serial}/notifications/wait`（Bearer 認証必須）。
   - 明示的起動 UI：Core 1 の通常俯瞰画面（`overview`）には常駐させず、Live Touch インスペクタ／ショートカットポップオーバーの `Notifications` ボタンから `#notifyModal` を開いたときのみ取得・表示（`OTP only` フィルタ・検索・OTP クリックコピー対応）。
3. **ネイティブ巡回ワークフロー＋HITL 自動引き渡しモジュール（タグ: `native` / Phase 4 完了・Phase 5 拡張済み）**:
   - `backend/modules/native_workflow.py` の宣言的ステップ（最大 20 ステップ、**計 13 アクション**：`open_app`, `wait_for_element`, `tap_element`［オプション `near_text`］, `input_text`, `wait_for_notification`, `keyevent`, `wait_for_settled`, `tap_ocr`, `scroll_to_ocr`, `set_picker`, `dismiss_keyboard`, `swipe_row`, `handle_alert`）を `Fleet.run_native_workflow` で実行し、`{{otp}}` テンプレート展開・OTP 秘匿リダクションに対応。
   - `wait_for_settled` の `fail_on_timeout` は既定 `False`（best-effort）。`tap_ocr` / `scroll_to_ocr` は `hitl_on_not_found=False`（`FLAG_SECURE` 経路含む）で呼び出し、失敗・タイムアウト時は `_fail_workflow` へ一元化して `cockpit_focus`（`mode: "live_touch"`）を**単一回のみ**発火し人間の HITL 介入へ引き渡す。HTTP API：`POST /api/devices/{serial}/native-workflow`（Bearer 認証必須）。
4. **Vision Assist（タグ: `vision` / Phase 5 完了）**:
   - ローカル Apple Vision OCR v2（`backend/automations/ocr_vision.py`：`~/.devicelab/bin/devicelab-vision-ocr-v2`、`--json` 指定時 `["ja-JP", "en-US"]` かつ左上原点 Y 軸反転済み JSON、引数なしは従来互換プレーンテキスト、`DEVICELAB_DRIVER=mock` では `swiftc` 非呼び出しで決定論的ダミー `OcrBox` 返却）。
   - 純粋同期ヘルパー `backend/automations/vision_assist.py`（`Pillow` + 標準ライブラリのみ、`Fleet` からは常に `asyncio.to_thread` 経由で呼び出し）。
   - MCP 5 ツール（`get_semantic_view`, `get_screen_delta`, `wait_for_screen_settled`, `tap_ocr_text`, `scroll_to_ocr_anchor`）を独立タグ `"vision"` で公開し、既存 `--include-tags qa,fleet` の公開セットには一切混入させない。
   - 座標は左上原点 `0.0..100.0` パーセント座標（`bbox_pct` / `center_pct`）に統一し、`include_som_image` は既定 `False`。`wait_for_screen_settled` のスリープ中はロック非保持、タイムアウト時は例外を送出せず best-effort 続行。`scroll_to_ocr_anchor` は縦持ち `(74→26)` / 横持ち `(68→32)`・`duration_ms=650` の慣性抑制スワイプ＋`wait_for_screen_settled` で探索し、中央クロップ（`(0.15, 0.85)`）`dhash` ハミング距離 `<= 2` かつ OCR テキスト集合一致で末端即時停止。`FLAG_SECURE` 黒画面時は OCR をスキップし即座に `DeviceStatus.HITL_REQUIRED` をマーク。
5. **Automation プラグイン＆動的ウォッチャー基盤（`backend/automations/` / Phase 7 完了）**:
   - `base.py` / `registry.py` / `runner.py` によるプラグイン式実行基盤。同梱スクリプト `scripts/the_tower_watch.py` は `Wave` ラベル必須の ROI OCR および Gem ボタン発光枠（シアン・白の独立カウント、`GEM_CYAN_RATIO_THRESHOLD = 0.04` / `GEM_WHITE_RATIO_THRESHOLD = 0.03`）の縦方向スロット探索を実装。
   - **Phase 7 動的ウォッチャー＆イベント Inbox**: `watchers.py`（5 トリガー：`ui_element` / `ocr_match` / `ocr_absent` / `stagnant` / `notification`、5 アクション：`emit_only` / `tap_matched` / `tap_norm` / `keyevent` / `escalate_hitl`、ReDoS 検証 `validate_safe_regex`、ROI 逆写像、TTL / `one_shot` / `debounce_hits`）、`event_store.py`（隣接 SQLite WAL `automations_events.db`、SEP-3415 互換 `poll_automation_events`、通知 OTP サニタイズ）、非干渉 3 条件（`skipped_locked` / `skipped_hitl` / `skipped_human_active`、WDA 人間操作は `api_server.py` ミドルウェア記録）と並列実行、`automations_state.json` の `os.stat()` ホットリロード（ウォッチャー空時は `"watchers"` キー省略）。
   - **Phase 7.5 UI / API / WS 可視化**: `GET /api/automations/events`（認証不要・SEP-3415 互換非ブロッキング）、`DELETE /api/automations/watchers/{watcher_id}` および `DELETE /api/automations/watchers?serial=<serial>`（いずれも Bearer 必須・緊急 Disarm）、`WS /ws/events` の軽量通知 `automation_updated`（最小メタデータ 6 キー）、および明示起動 `#watchersModal`（閉時非ポーリング・Overview タイル `.watcher-tile-badge`）。
6. **ハードウェア / 電源制御モジュール（タグ: `hardware`）**:
   - PPPS 対応 USB ハブによる VBUS 物理電源サイクル（`hardware_vbus_cycle`）、80% 充電カットオフ制御、熱ヘッドルーム監視（`thermalservice headroom`）および Shizuku 状態診断。

---

## 3. ホスト環境・ポート規約・リポジトリ構成

### 3.1 ホスト環境（Mac mini / Apple Silicon 基準）
| レイヤー | 推奨構成 | 役割・備考 |
| :--- | :--- | :--- |
| **ホスト OS / ADB** | macOS (Apple Silicon) / `adb 37.0.1` | 端末接続管理・`adb reverse` |
| **Python 実行環境（`.venv`）** | Python 3.12+（リポジトリ標準 `.venv`、`pyproject.toml` 準拠） | Core 自動化（`adbutils 2.12+`, `uiautomator2 3.10+`, `playwright 1.50+`, `Pillow`）および MCP / API サーバー（`mcp<2`, `fastapi`, `uvicorn`, `websockets`）を統合管理 |
| **物理電源復旧** | `uhubctl` (`brew install uhubctl`) | **macOS 26+ では `libusb >= 1.0.30` 必須** |
| **Android ライブ配信ブリッジ** | `ws-scrcpy-web`（ポート `8805`） | 俯瞰グリッド・Live Touch 向け低遅延映像/タッチ中継 |
| **iOS / iPadOS ブリッジ** | `pymobiledevice3` / `ios-webkit-debug-proxy`（`9221`） / WDA（`8100`） | 非脱獄 iOS 実機の Safari 検証・スクショ・Live Touch 操作 |

### 3.2 ポート・セキュリティ制約（厳守）
- **`127.0.0.1:8799` は使用禁止**（既存サービス `ffp.devserver` が占有）。
- **DeviceLab 標準ポート**:
  - **`127.0.0.1:8801`**: ダッシュボード UI ＋ WebSocket ＋ REST API
  - **`127.0.0.1:8802`**: MCP Streamable HTTP / SSE
  - 補助ローカルブリッジ（参考・非干渉運用）: `ws-scrcpy-web` (`8805`), WDA (`8100+i` / MJPEG `9100+i`, `/tmp/devicelab_wda_map.json`, `scripts/start_wda.sh` ホットプラグ管理・DerivedData 分離), `ios_webkit_debug_proxy` (`9221`, プロキシ `9222-9232`)
- **ローカル API 保護**: 変更系 REST API および破壊的・電源系ツールには起動時生成の **Bearer トークン認証** と環境変数ゲート（`DEVICELAB_ALLOW_WRITE=1`、既定 `0`）を必須とする。なお `DEVICELAB_ALLOW_SHELL` は予約済み環境変数（既定 `0`、`backend/core/security.py` の `allow_shell()` は呼び出し元 0 件）であり、現行実装にホストシェル実行ツールは存在しない。
- **コマンドインジェクション防止**: `adb` / `uhubctl` / `scrcpy` の呼び出しに `shell=True` や文字列結合を使用せず、必ず引数リスト（`shell=False`）と入力バリデーションを通す。
- **公開リポジトリ衛生**: `~/.android/adbkey`、`adbkey.pub`、端末の実シリアル、実機スクショ、ローカル LAN IP、`.env` は `.gitignore` で完全除外し、テストでは常にダミーシリアル（`mock-android-01`, `mock-ios-01` 等）を用いる。

### 3.3 ディレクトリ構成（実装済み基準）
```text
devicelab/
├── SPEC.md                          # 本仕様書（SSOT）
├── AGENTS.md                        # AI コーディングエージェント憲法・ガードレール
├── docs/
│   ├── CURRENT_ARCHITECTURE_AND_MCP.md # 現行構成・MCP・接続設定・トラブルシュート早見表
│   ├── SPEC.md                      # 公開契約 SSOT（MCP 32 ツール契約・認証/赤化境界・ロードマップ）
│   ├── dogfooding_guide.md          # Dogfooding 運用ガイド（関連 SSOT への導線ポインタ）
│   └── ops/
│       ├── dogfooding-and-triage-guide.md    # Dogfooding 収録・トリアージ・台帳運用ガイド
│       ├── fleet-and-health-runbook.md       # Fleet 端末体制・ヘルス切り分け・WDA 運用ランブック
│       └── release-and-security-checklist.md # リリース・Push 前セキュリティチェックリスト
├── pyproject.toml                   # Python 3.12 パッケージ・pytest・ruff 設定
├── backend/
│   ├── core/
│   │   ├── fleet.py                 # Fleet.session(serial) 排他ロック・2.0s 発見キャッシュ・eviction・失敗隔離
│   │   ├── orchestrator.py          # 並列ジョブ実行・ライフサイクル遷移/所有権ガード
│   │   ├── action_history_store.py  # クロスプロセス SQLite WAL アクション履歴リングストア
│   │   ├── action_pulse_store.py    # クロスプロセス UI action_pulse 中継用 SQLite WAL ストア
│   │   ├── app_aliases.py           # OS 別キュレーション済みアプリエイリアスカタログ
│   │   ├── audit_bundle.py          # コンタクトシート PNG 生成(Pillow)・MD/JSON 出力
│   │   ├── errors.py                # Fleet・ドライバ・MCP 共通の構造化エラー／リカバリ契約
│   │   ├── mcp_oauth.py             # Streamable HTTP MCP 向け単一オーナー Opt-in OAuth 2.1 プロバイダ
│   │   ├── models.py                # 共通データモデル（connection_type / wifi_target 含む）
│   │   ├── runtime.py               # ランタイム設定・ドライバ初期化・Wi-Fi ADB 起動時再接続
│   │   ├── security.py              # Bearer 認証・環境変数ゲート・入力検証
│   │   ├── validation.py            # 標準ライブラリのみの共通入力バリデーションヘルパー
│   │   ├── wifi_store.py            # ~/.devicelab/wifi_targets.json アトミック永続ストア・Tailscale IP 優先選択
│   │   └── drivers/
│   │       ├── base.py              # DeviceDriver / PowerDriver 抽象プロトコル・PNG_MAGIC
│   │       ├── composite.py         # Android / iOS 異 OS 統合ドライバ
│   │       ├── mock_driver.py       # クラウド CI / Stitch Loop 用モックドライバ
│   │       ├── android_adb.py       # adbutils + u2 v3.x + Playwright CDP + USB/Wi-Fi 統合 + IME/スクショ保護
│   │       ├── ios_webkit.py        # pymobiledevice3 + WebKit Inspector / WDA 連携
│   │       └── uhubctl_power.py     # PPPS ハブ VBUS リセット・80% 充電制御
│   ├── automations/                 # Automation プラグイン基盤 & Vision OCR v2 ヘルパー
│   │   ├── base.py                  # Automation 基底・コンテキスト／結果型
│   │   ├── registry.py              # scripts/ 自動ディスカバリ登録
│   │   ├── runner.py                # 並列周期実行ランナー・os.stat() ホットリロード・非干渉ガード
│   │   ├── event_store.py           # SQLite WAL 共有イベント Inbox・SEP-3415 互換・OTP サニタイズ
│   │   ├── watchers.py              # 宣言的動的ウォッチャー (5 トリガー / 5 アクション / ReDoS 検証)
│   │   ├── ocr_vision.py            # Vision OCR v2 (--json 座標付き / プレーンテキスト後方互換 / mock 対応)
│   │   ├── vision_assist.py         # Pillow 純粋画像解析ヘルパー (dHash, 差分, SoM, regex match)
│   │   └── scripts/
│   │       └── the_tower_watch.py   # 同梱監視スクリプト (Wave OCR / Gem 独立カウント判定)
│   ├── modules/                     # Phase 4 明示的拡張モジュール（notify / native）
│   │   ├── notifications.py         # OTP 抽出・通知トリアージ純粋関数群
│   │   └── native_workflow.py       # 宣言的ネイティブ巡回ステップ検証（13 アクション）・OTP 展開
│   ├── wda_proxy.py                 # 共有 WdaProxyRegistry（複数 UDID 別ポート分離・Fail-Closed 503）
│   ├── mcp_server.py                # FastMCP サーバー（8 タグ絞込・32 ツール・パッシブ AutomationRunner 注入）
│   └── api_server.py                # FastAPI + WebSocket（ポート 8801 配信・UI ホスト・Wi-Fi API）
├── frontend/                        # コア俯瞰/HITL UI ＋ モジュールパネル（QA / Fleet / Hardware / Automation）
├── scripts/
│   ├── dogfood_capture.py           # Dogfooding 画面収録・アクション履歴バンドル生成スクリプト
│   ├── restart_service.sh           # com.devicelab.server LaunchAgent 再起動スクリプト
│   ├── start_wda.sh                 # iOS / WDA ホットプラグ監視・端末別 DerivedData 分離（Bash 3.2 互換）
│   └── run_ui_smoke.sh              # 2 層 UI スモークランナー（ui_core / ui_qa マーカー並列実行）
└── tests/                           # MockFleetDriver による全自動テスト群（test_vision_and_workflow.py 含む）
```

---

## 4. 実機制御ガードレール（Android / HyperOS 4 / iOS / ハードウェア）

実機 PoC（Xiaomi 15 / `<device-serial>` / HyperOS `OS4.0.5.0.XOCCNXM` / Android SDK 37）および実機運用で確定した以下の制約は `backend/core/drivers/` に隔離し、実機検証なしに変更してはならない。

### 4.1 Android / HyperOS 4 / SDK 37 実装規約（`android_adb.py`）
- ロック解除・テキスト入力・UI ツリー圧縮（空 `EditText`/`Switch`/`RadioButton` 保持）・Chrome CDP 接続規約・権限 Verify-after-Write・`ShizukuPlus`/`Shizuku-Next` 互換・`FLAG_SECURE` 黒画面判定・Overview `F5` リロード（`KEYCODE_REFRESH` 統一）の正本ガードレールは [`AGENTS.md`](AGENTS.md) §3.2 を参照すること。
- USB / Wi-Fi ADB 統合ストア（`~/.devicelab/wifi_targets.json`・`ro.serialno` 重複排除・自動再接続・`/wifi/enable`・`/wifi/disable` API）および非 root ソフトキーボード制御の運用詳細は [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](docs/CURRENT_ARCHITECTURE_AND_MCP.md) §3.1 / §4 を参照すること。

### 4.2 UHID・物理電源モジュール規約
- **UHID 補助入力**: `INJECT_EVENTS` をブロックするアプリや IME 入力の補助として `scrcpy --no-video --no-audio -KM`（`/dev/uhid`）をオプション対応する。
- **物理 Watchdog ＆ 80% 充電制御（ハードウェアモジュール）**: `uhubctl`（`libusb >= 1.0.30`）＋ PPPS 対応 USB ハブ（例: Plugable `USB3-HUB7BC` 等）により、バッテリー残量 >= 80% で VBUS 遮断・<= 50% で再給電、ADB 心拍途絶時に `uhubctl -l <ppps-hub> -p <port> -a cycle -d 3` による対象ポート限定復旧、および `adb shell cmd thermalservice headroom 10` による熱監視を行う（PPPS 事前確認・`ganged` ハブ除外・明示承認ルールは [`docs/ops/fleet-and-health-runbook.md`](docs/ops/fleet-and-health-runbook.md) §3・§4.3 を参照）。

### 4.3 iOS / iPadOS（異 OS 統合制御）
- `pymobiledevice3`（トンネル・スクショ）＋ `ios-webkit-debug-proxy`（WebKit Inspector・ポート `9221`、プロキシ `9222-9232`）および複数 UDID 別ポート分離 WDA（`8100+i` / MJPEG `9100+i`、`/tmp/devicelab_wda_map.json`、`WdaProxyRegistry` の Fail-Closed HTTP `503` ガード）を `IosWebKitDriver` で抽象化し、`CompositeDriver` 経由で Android と共通のインターフェース（俯瞰監視・Live Touch・URL 検証・スクショ）としてコア UI および MCP へ提供する。
- **`scripts/start_wda.sh --foreground` のホットプラグ運用契約**：正本は [`docs/ops/fleet-and-health-runbook.md`](docs/ops/fleet-and-health-runbook.md) §5 を参照すること。

---

## 5. FastMCP サーバー仕様（`backend/mcp_server.py`）

ツールスキーマ肥大化を防ぐため、高シグナルな少数ツール＋`batch_actions`＋タグ絞込（`--include-tags`）を維持する。すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 内で実行する。

### 5.1 現行実装ツール（全 32 ツール / 8 タグ）
- 全 32 ツール（`core` 1 / `fleet` 12 / `qa` 3 / `hardware` 1 / `notify` 2 / `native` 2 / `vision` 5 / `automation` 6）の詳細カタログは [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](docs/CURRENT_ARCHITECTURE_AND_MCP.md) §2.2 を正本とする。
- 公開契約・`ToolAnnotations`（32/32）・認証モード（既定 `--auth-mode bearer` / opt-in `--auth-mode oauth`）・赤化境界は [`docs/SPEC.md`](docs/SPEC.md) §2 を正本とする。

### 5.2 タグ分離と公開衛生
- `TOOL_TAGS` は単一タグ構成を維持し、全 **32 ツール / 8 タグ**を `--include-tags` で独立分離可能としている（`core` は常時公開、`vision` / `automation` / `native` は `qa,fleet` に混入させない）。

---

## 6. Web QA / Visual QA モジュール ＆ 監査バンドル仕様

Web QA / Visual QA は DeviceLab コアに常駐させず、Web 実機検証を行う際に明示的に使用する **1 モジュール** として提供する。

### 6.1 モジュール機能とライフサイクル規約
- **URL 同期 ＆ 5-check Visual QA**: 指定 URL の並列オープン、コンソール／ネットワーク異常収集、5 観点のレイアウト検証。
- **Compare View**: 任意 3 台までの横並び比較・同期スクロール・監査バンドル化。
- **オーバーレイ非汚染ライフサイクル（PR #87 確定仕様）**: Visual QA の崩れ枠オーバーレイは QA 確認文脈に閉じ、URL 再同期・Fleet モード切替・Live Touch 介入時には自動クリア・非表示としてコア俯瞰画面やタッチ操作を妨げない。

### 6.2 監査バンドル（Audit Bundle / `devicelab.audit_bundle.v1`）
AI エージェントへの MCP 直接返却と、チャットアプリへの手動貼り付け運用の双方を 1 クリックで満たす 3 点セットを維持する。

| ファイル名 | 形式 | 内容・用途 |
| :--- | :--- | :--- |
| `contact-sheet-all.png`（または `sheet-<device>.png`） | PNG 画像 | 対象端末の実機スクショに端末名・ブラウザ・ビューポート・LCP・崩れバウンディングボックスを焼き込んだコンタクトシート。 |
| `audit-bundle.json` | JSON | `devicelab.audit_bundle.v1` 準拠の機械可読データ（MCP 直送・CI 保存・回帰比較用）。 |
| `fix-plan.md` | Markdown | チャットアプリ貼り付け用の圧縮修正レポート（サマリー表＋検知セレクタ＋Console Error＋修正方針）。 |

```json
{
  "schema": "devicelab.audit_bundle.v1",
  "generatedAt": "2026-12-10T11:52:00Z",
  "targetUrl": "http://localhost:3000/checkout",
  "route": "/checkout",
  "sheetMode": "single",
  "contactSheetFiles": ["contact-sheet-all.png"],
  "devices": [
    {
      "device": "iPhone 15 Pro",
      "serial": "mock-ios-01",
      "os": "iOS 18.4",
      "browser": "Safari 18",
      "viewport": "393x852 · 3x",
      "protocol": "WebKit Inspector",
      "latencyMs": 84,
      "lcpSec": 1.1,
      "qaIssues": [
        {
          "id": "ios-safe-area",
          "label": "QA-01",
          "severity": "warn",
          "title": "fixed footer が safe-area-inset-bottom と干渉し 14px 見切れ",
          "selector": "footer.checkout-sticky-bar",
          "bbox": {"left": 4, "top": 82, "width": 92, "height": 15},
          "confidence": 0.96,
          "suggestion": "padding-bottom: max(16px, env(safe-area-inset-bottom)) と 100dvh 基準へ変更"
        }
      ],
      "consoleErrors": [],
      "failedRequests": []
    }
  ]
}
```

---

## 7. Non-Goals / 凍結・削減項目（旧 Phase 3 の整理）

開発リソースを **Core 2 本柱（俯瞰・即応 HITL Web UI ＆ 異 OS・多台数 MCP / Fleet 基盤）** に集中するため、旧仕様の Phase 3 に含まれていた以下は **当面凍結・スコープ外（Non-Goals）** とする。

- **`mobilerun-portal` 連携**: 端末側追加エージェント依存・保守負荷を避けるため凍結。
- **11 台以上前提の自動サムネイルフォールバック（11〜60 台向け大規模ファーム自動切替）**: 現行ターゲットは自宅デスク上の 1〜10 台ホームフリートであり、大規模ファーム向け動的品質縮退はスコープ外とする。
- **`OmniParser v3` ローカル SoM 統合**: ローカル推論モデルの常駐コスト・複雑性を避け、決定論的 UI ツリー＋必要時の即時 HITL 介入を優先するため凍結。

---

## 8. 開発ワークフローと改訂ロードマップ

### 8.1 役割分担（Local Mac mini vs Cloud Sandbox）
| 担当 | 実行環境 | 担当領域 |
| :--- | :--- | :--- |
| **Antigravity（ローカル実機検証・主導）** | ローカル Mac mini（実機 USB 接続） | 実機ドライバ（`android_adb.py` / `ios_webkit.py` / `uhubctl_power.py`）とブリッジ連携の実測検証、Stream Deck / HITL 体験の実機ドッグフーディング、PR 最終マージ。 |
| **Stitch Loop（自律改善）** | クラウドサンドボックス（GitHub PR 自動生成） | `MockFleetDriver`＋`pytest` / `ruff` で自動検証可能な範囲の堅牢化・セキュリティ監査・UI/UX・契約テスト改善（実機ドライバの OS 固有ワークアラウンドは実機検証なしに改変しない）。 |

### 8.2 ローカル検証コマンド（2 層 UI スモーク対応）
```bash
# バックエンド静的解析・フロントエンド構文チェック・非 UI テスト（実機不要 / MockFleetDriver）
ruff check backend tests
node --check frontend/app.js
DEVICELAB_DRIVER=mock pytest -q -m "not ui"
DEVICELAB_DRIVER=mock pytest -q tests/test_vision_and_workflow.py

# 2 層 UI スモークテスト（3 シャード並列）
./scripts/run_ui_smoke.sh core 3
./scripts/run_ui_smoke.sh qa 3
```

### 8.3 開発マイルストーン概要（Phase 1–13 完了）
個別のコミット履歴・PR 差分・各時点のテストスナップショットは `git log` を正本とし、本書では主要な完了マイルストーンのみを記録する。運用スケジュール（Stage 1〜4）は [`docs/SPEC.md`](docs/SPEC.md) §4 を参照。

- **Phase 1–3**: MVP コックピット構築、Android / iOS 異 OS 統合、Fleet 排他・失敗隔離基盤、Core 1 UI 2 層化（`overview` デフォルト・Stream Deck / ホットキー連携）、基礎 MCP ツール整備。
- **Phase 4–6**: 通知トリアージ／ネイティブ巡回ワークフロー、Apple Vision OCR v2・デルタ知覚（`vision` 5 ツール）、Deep Link・Automation プラグイン基盤、USB/Wi-Fi ADB 統合・WDA ホットプラグ監視を整備。
- **Phase 7–9**: 動的ウォッチャー・SQLite WAL 共有イベント Inbox・`#watchersModal` UI、iOS WDA ネイティブ完全配線・`set_picker_value`・`action_pulse` 視覚フィードバック・Stall Circuit Breaker、および `dismiss_keyboard`（計 32 MCP ツール / 8 タグ到達）。
- **Phase 10–13**: 空間アンカー（`near_text`）・Safe-Area クランプ、Action History SQLite WAL ＆ UI タブ、Zero-Tool-Bloat Batch v2（`batch_actions` 11 アクション / `run_native_workflow` 13 アクション）・システムアラート処理、Hardening 堅牢化、および `ToolAnnotations` 32/32・Bearer / opt-in OAuth 2.1 認証契約を完了。

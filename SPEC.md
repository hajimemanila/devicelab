# DeviceLab 技術仕様書（v2.1 / 俯瞰・即応 HITL コックピット ＆ 異 OS・多台数 MCP / Fleet 基盤）

- **初版作成日**: 2026-12-10
- **改訂日**: 2026-12-22（PR #181 `d9f49d8` 反映・非 UI テスト `750` 件パス／Phase 11–12 Hardening Batch 1–7 完了：`a9c0fb7`、CI run `51069581354` 全 7 ジョブ `success`／Phase 9 Batch 1 `e413212`／Phase 8.3 `817cead`／Phase 8.2 `39c0b68` / `af8b187` / `8266e19`／Phase 8 / 8.1 `ad3b5fc` / `ecb0178` / `1f08c3b` / `e839020`）
- **ステータス**: Phase 1–12 ＋ Hardening Batch 1–7 ＋ Batch A / B ＋ Automation 基盤完了（USB/Wi-Fi ADB 統合・スクショ安定化・PWA リロード・MCP **32 ツール / 8 タグ**・非 UI テスト 750 件パス）→ 運用・継続改善フェーズ
- **ベース知見**: `phone_farm_specification_v1.md`（実機 PoC 完了知見）＋ 2026-12-10 Deep Research ＋ 実機運用フィードバック
- **公開契約 SSOT**: [`docs/SPEC.md`](docs/SPEC.md)（MCP 32 ツール契約・`ToolAnnotations` 32/32・`--auth-mode bearer` / opt-in OAuth 2.1・赤化境界・Phase 1〜4 ロードマップ。本書 `SPEC.md` は全体アーキテクチャ・内部設計詳細を担当）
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
   - MCP 4 ツール（`get_semantic_view`, `wait_for_screen_settled`, `tap_ocr_text`, `scroll_to_ocr_anchor`）を独立タグ `"vision"` で公開し、既存 `--include-tags qa,fleet` の公開セットには一切混入させない。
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
| **Core 自動化 venv** | Python 3.9+ (`~/.venvs/android-auto`) | `adbutils 2.12+`, `uiautomator2 3.10+`, `playwright 1.60+`, `Pillow` |
| **MCP / API サーバー venv** | Python 3.12 (`~/.venvs/phone-farm-mcp`) | `mcp<2` (FastMCP), `fastapi`, `uvicorn`, `websockets` |
| **物理電源復旧** | `uhubctl` (`brew install uhubctl`) | **macOS 26+ では `libusb >= 1.0.30` 必須** |
| **Android ライブ配信ブリッジ** | `ws-scrcpy-web`（ポート `8805`） | 俯瞰グリッド・Live Touch 向け低遅延映像/タッチ中継 |
| **iOS / iPadOS ブリッジ** | `pymobiledevice3` / `ios-webkit-debug-proxy`（`9221`） / WDA（`8100`） | 非脱獄 iOS 実機の Safari 検証・スクショ・Live Touch 操作 |

### 3.2 ポート・セキュリティ制約（厳守）
- **`127.0.0.1:8799` は使用禁止**（既存サービス `ffp.devserver` が占有）。
- **DeviceLab 標準ポート**:
  - **`127.0.0.1:8801`**: ダッシュボード UI ＋ WebSocket ＋ REST API
  - **`127.0.0.1:8802`**: MCP Streamable HTTP / SSE
  - 補助ローカルブリッジ（参考・非干渉運用）: `ws-scrcpy-web` (`8805`), WDA (`8100+i` / MJPEG `9100+i`, `/tmp/devicelab_wda_map.json`, `scripts/start_wda.sh` ホットプラグ管理・DerivedData 分離), `ios_webkit_debug_proxy` (`9221`, プロキシ `9222-9232`)
- **ローカル API 保護**: 変更系 REST API および破壊的・電源・シェル系ツールには起動時生成の **Bearer トークン認証** と環境変数ゲート（`DEVICELAB_ALLOW_WRITE=1`, `DEVICELAB_ALLOW_SHELL=0` デフォルト無効）を必須とする。
- **コマンドインジェクション防止**: `adb` / `uhubctl` / `scrcpy` の呼び出しに `shell=True` や文字列結合を使用せず、必ず引数リスト（`shell=False`）と入力バリデーションを通す。
- **公開リポジトリ衛生**: `~/.android/adbkey`、`adbkey.pub`、端末の実シリアル、実機スクショ、ローカル LAN IP、`.env` は `.gitignore` で完全除外し、テストでは常にダミーシリアル（`mock-android-01`, `mock-ios-01` 等）を用いる。

### 3.3 ディレクトリ構成（実装済み基準）
```text
devicelab/
├── SPEC.md                          # 本仕様書（SSOT）
├── AGENTS.md                        # AI コーディングエージェント憲法・ガードレール
├── docs/
│   └── CURRENT_ARCHITECTURE_AND_MCP.md # 現行構成・MCP・接続設定・トラブルシュート早見表
├── pyproject.toml                   # Python 3.12 パッケージ・pytest・ruff 設定
├── backend/
│   ├── core/
│   │   ├── fleet.py                 # Fleet.session(serial) 排他ロック・2.0s 発見キャッシュ・eviction・失敗隔離
│   │   ├── orchestrator.py          # 並列ジョブ実行・ライフサイクル遷移/所有権ガード
│   │   ├── audit_bundle.py          # コンタクトシート PNG 生成(Pillow)・MD/JSON 出力
│   │   ├── models.py                # 共通データモデル（connection_type / wifi_target 含む）
│   │   ├── runtime.py               # ランタイム設定・ドライバ初期化・Wi-Fi ADB 起動時再接続
│   │   ├── security.py              # Bearer 認証・環境変数ゲート・入力検証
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
│   │   └── native_workflow.py       # 宣言的ネイティブ巡回ステップ検証（9 アクション）・OTP 展開
│   ├── wda_proxy.py                 # 共有 WdaProxyRegistry（複数 UDID 別ポート分離・Fail-Closed 503）
│   ├── mcp_server.py                # FastMCP サーバー（8 タグ絞込・30 ツール・パッシブ AutomationRunner 注入）
│   └── api_server.py                # FastAPI + WebSocket（ポート 8801 配信・UI ホスト・Wi-Fi API）
├── frontend/                        # コア俯瞰/HITL UI ＋ モジュールパネル（QA / Fleet / Hardware / Automation）
├── scripts/
│   ├── start_wda.sh                 # iOS / WDA ホットプラグ監視・端末別 DerivedData 分離（Bash 3.2 互換）
│   └── run_ui_smoke.sh              # 2 層 UI スモークランナー（core: 83件 / qa: 53件）
└── tests/                           # MockFleetDriver による全自動テスト群（test_vision_and_workflow.py 含む）
```

---

## 4. 実機制御ガードレール（Android / HyperOS 4 / iOS / ハードウェア）

実機 PoC（Xiaomi 15 / `<device-serial>` / HyperOS `OS4.0.5.0.XOCCNXM` / Android SDK 37）および実機運用で確定した以下の制約は `backend/core/drivers/` に隔離し、実機検証なしに変更してはならない。

### 4.1 Android 決定論制御の絶対ルール（`android_adb.py`）
1. **ロック解除**: `u2` 標準の `d.unlock()` は禁止（HyperOS で成功率 0/5）。`KEYCODE_WAKEUP` + 縦スワイプ 2 回（実測 2.4s・5/5）を使用する。
2. **テキスト入力・消去**: `d.send_keys()` は禁止（IME 導入で 26 秒ハング）。要素指定の `el.set_text()` を使用し、消去は `clear_text()` ではなく `keyevent 67` を 5 回ごとに分割送信する `clear_by_keys()` を使う。
3. **UI ツリー圧縮と Flutter/HyperOS 欠落対策**: `d.dump_hierarchy()`（50–62KB）をそのまま LLM へ渡さず、フラット JSON（`ref`, `class`, `text`, `desc`, `resource_id`, `bounds`, `clickable`, `editable`）＋任意 XPath フィルタで **2〜5KB** に圧縮する。ただし `uiautomator dump` が `hintText` を落とす既知バグ対策として、**`text`/`content-desc` が空でも `android.widget.EditText`・`Switch`・`RadioButton` は必ずホワイトリスト保持する**。
4. **Chrome CDP 接続規約**:
   - 接続前に必ず `am start -n com.android.chrome/com.google.android.apps.chrome.Main` で前面化する（バックグラウンドでは `:9222/json` が 0 バイトハング）。
   - タブ作成は `browser.new_page()` ではなく必ず **`context.new_page()`** を使う。
   - 操作前に `page.evaluate("!!document.querySelector(...)")`（1–4ms）で存在確認し、30 秒タイムアウトを防止する。
5. **`FLAG_SECURE` 黒画面の即時 HITL 遷移と誤汚染防止**: 有効な PNG バイト列（`PNG_MAGIC` 一致）を取得できた場合のみ平均輝度・分散で黒画面（決済/認証/CAPTCHA 等）を判定し、`hitl_required` 状態へ遷移させる。`returncode != 0`・空バイト・破損データ・タイムアウトは `HITL_REQUIRED` をセットせず、REST API は `HTTP 502` / `504` を返却する。
6. **USB / Wi-Fi ADB システマチック統合（Batch A-1 / B-2）**:
   - 永続ストアは `backend/core/wifi_store.py`（既定 `~/.devicelab/wifi_targets.json`、`DEVICELAB_WIFI_STORE_PATH` 上書き可、一時ファイル＋`os.replace` アトミック更新）。`com.devicelab.server.plist` の暫定 `DEVICELAB_ADB_WIFI_TARGETS` は撤去済み（コード上は重複排除マージの後方互換を維持）。
   - `ro.serialno` をシリアル別にキャッシュし、同一端末が USB と Wi-Fi で同時接続された場合は **USB 優先で 1 台に統合**（`connection_type: "usb"`, `wifi_target` 付与）、USB 抜去時のみ Wi-Fi（`connection_type: "wifi"`）へ自動フォールバックする。
   - 起動時および `list_devices()` 時の自動再接続は 1 ターゲット `2.0s` タイムアウト・並列実行・失敗時 `20.0s` クールダウンで保護。
   - 認証付き REST API：`POST /api/devices/{serial}/wifi/enable`（Tailscale `100.64.0.0/10` → `wlan*` プライベート → その他プライベート優先で IPv4 自動選択、`tcpip` ＋ `connect` ＋ ストア保存＋`devices_changed`）、`POST /api/devices/{serial}/wifi/disable`（ストア削除＋`adb disconnect`＋USB 接続中の `adb usb` 復帰＋`devices_changed`）。Inspector の Hardware アコーディオンに `Wi-Fi化` / `Wi-Fi解除`（`#btnEnableWifiAdb` / `#btnDisableWifiAdb`）を提供。
7. **非 root ソフトキーボード制御（Batch A-2）**: `AndroidAdbDriver.set_soft_keyboard()` は `dumpsys input_method` の `mInputShown` を読み取り、表示中のみ `KEYCODE_BACK` で非表示化＋読み戻し検証を行う（非表示からの表示要求は `action="show_requested"` を誠実に返却）。
8. **Overview `F5` リロードの `KEYCODE_REFRESH` 統一（`0b8d57e`）**: `AndroidAdbDriver.keyevent()` で `KEYCODE_F5` 要求を Chrome / Firefox 共通の `adb shell input keyevent KEYCODE_REFRESH` へ一本化し、非ゼロ終了時のみ `KEYCODE_F5` へフォールバックする（`com.discord` の `skipped_push_app` ガードは維持）。

### 4.2 Android 17 (SDK 37) Shizuku・権限・UHID・物理電源規約
- **Shizuku 移行**: 本家 `RikkaApps/Shizuku` は Android 17 (SDK 37) で破損するため、**`ShizukuPlus`** または **`Shizuku-Next`** 互換を前提とする。権限付与（`pm grant` / `cmd appops set`）はサイレント失敗を前提に `cmd appops get` による **Verify-after-Write（読み戻し検証）** を必須とする。
- **UHID 補助入力**: `INJECT_EVENTS` をブロックするアプリや IME 入力の補助として `scrcpy --no-video --no-audio -KM`（`/dev/uhid`）をオプション対応する。
- **物理 Watchdog ＆ 80% 充電制御（ハードウェアモジュール）**: `uhubctl`（`libusb >= 1.0.30`）＋ PPPS 対応 USB ハブ（例: Plugable `USB3-HUB7BC` 等）により、バッテリー残量 >= 80% で VBUS 遮断・<= 50% で再給電、ADB 心拍途絶時に `uhubctl -a cycle -d 3` による復旧、および `adb shell cmd thermalservice headroom 10` による熱監視を行う。

### 4.3 iOS / iPadOS（異 OS 統合制御）
- `pymobiledevice3`（トンネル・スクショ）＋ `ios-webkit-debug-proxy`（WebKit Inspector・ポート `9221`、プロキシ `9222-9232`）および複数 UDID 別ポート分離 WDA（`8100+i` / MJPEG `9100+i`、`/tmp/devicelab_wda_map.json`、`WdaProxyRegistry` の Fail-Closed HTTP `503` ガード）を `IosWebKitDriver` で抽象化し、`CompositeDriver` 経由で Android と共通のインターフェース（俯瞰監視・Live Touch・URL 検証・スクショ）としてコア UI および MCP へ提供する。
- **`scripts/start_wda.sh --foreground` のホットプラグ運用契約（`2877a5d`）**:
  - Bash 3.2 互換（`declare -A` 非使用）で `5` 秒間隔の `idevice_id -l` ホットプラグ監視を行い、接続 `0` 台時も終了せず `{}` マップを出力して待機継続する。
  - 端末別 DerivedData 分離（`-derivedDataPath "/tmp/devicelab-wda-dd/<udid>"`）と状態ディレクトリ（`/tmp/devicelab-wda-state/<udid>/`）・最小空きスロット割当（`8100+idx` / `9100+idx`）によりロック競合とポートずれを回避する。
  - 単体子プロセス異常終了時は稼働中の他端末を道連れにせず対象端末のみ個別自己修復（`stop_device` → `start_device`）する。
  - `/tmp/devicelab_wda_map.json` を `${WDA_MAP_FILE}.tmp.$$` → `mv -f` でアトミック置換し、`WdaProxyRegistry` の `os.stat()`（`path` / `st_mtime_ns` / `st_size`）変化検知で無再起動ホットリロードする（通常の USB 抜き差し・ポート移動で `com.devicelab.wda` / `com.devicelab.server` の手動再起動は不要）。

---

## 5. FastMCP サーバー仕様（`backend/mcp_server.py`）

ツールスキーマ肥大化を防ぐため、高シグナルな少数ツール＋`batch_actions`＋タグ絞込（`--include-tags`）を維持する。すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 内で実行する。

### 5.1 現行実装ツール（全 32 ツール / Core・Module 分類）
| ツール名 | レイヤー / タグ | 機能概要 |
| :--- | :--- | :--- |
| `list_devices()` | Core (`core`) | 接続端末一覧・OS/ブラウザ・ポート・バッテリー・熱予兆・現在ジョブ状態を取得。 |
| `batch_actions(serial, steps, return_ui_tree=True)` | Core (`fleet`) | 1 回のロック取得内で複数の決定論操作（全 11 アクション：`tap`［`near_text`/`include_post_hint` 対応］, `input_text`, `open_url`, `wait`, `reload`, `scroll`, `dismiss_keyboard`, `set_picker`, `tap_ocr`, `swipe_row`, `handle_alert`）を直列実行し LLM 往復を削減。失敗時は `failed_step` で中断。 |
| `get_screenshot(serial, include_base64=True)` | Core (`fleet`) | PNG スクリーンショット・解像度・バイト長・`FLAG_SECURE` 黒画面検知フラグを取得（PR #95）。 |
| `get_ui_tree(serial, xpath=None)` | Core (`fleet`) | 圧縮フラット JSON 形式で UI ツリーを取得（空 `EditText` / `Switch` / `RadioButton` 保持）。 |
| `wait_for_element(serial, text=None, resource_id=None, desc=None, xpath=None, timeout_sec=10.0, poll_interval_sec=0.5)` | Core (`fleet`) | ポーリング間隔中は `Fleet.session` ロックを解放したまま `timeout_sec` 上限内で指定要素を待機（PR #95・#97）。 |
| `tap_element(serial, text=None, resource_id=None, desc=None)` | Core (`fleet`) | 決定論タップ。未検出時は `{status:"not_found", screenshot_path, black_screen_detected}` を返却。 |
| `input_text_safe(serial, text, resource_id=None, clear_first=True)` | Core (`fleet`) | Android `clear_by_keys()` + `set_text()` / iOS WDA `/wda/keys` による安全テキスト入力。 |
| `set_picker_value(serial, target_value, wheel_index=0, max_steps=15, order="auto", observe_delta=False)` | Core (`fleet`) | iOS `XCUIElementTypePickerWheel`（Stage 1 数値ゼロ埋め／接辞正規化候補 Direct→Stage 2 距離別初期オフセット＋オーバーシュート時反転縮小→Stage 3 打ち切り、`current_value` / `format_hint` 返却）/ Android `NumberPicker` 向けの汎用 3 段階ハイブリッド収束。 |
| `dismiss_keyboard(serial)` | Core (`fleet`) | `Fleet.set_soft_keyboard(serial, visible=False)` 経由で iOS（WDA `/wda/keyboard/dismiss`）および Android（`mInputShown` 確認時のみ `KEYCODE_BACK`）のソフトキーボードを安全に非表示化。 |
| `list_apps(serial, include_system=False)` | Core (`fleet`) | Android 端末のインストール済みパッケージ一覧を取得（iOS は明示的に `supported: False` を返却）（PR #96）。 |
| `open_app(serial, package_or_bundle_id)` | Core (`fleet`) | Android パッケージ名（`monkey`）または iOS Bundle ID（WDA `launch_app` / `activate_app`）でアプリ起動（PR #96・#97）。 |
| `get_notifications(serial, limit=20)` | Core (`fleet`) | Android の通知レコード（`dumpsys notification --noredact`）を取得（iOS は明示的に `supported: False` を返却）（PR #96）。 |
| `dispatch_fleet_jobs(instruction, assignments)` | Core (`fleet`) | 自然言語または構造化割り当てに基づき、複数端末へ異なるジョブを部分失敗隔離付きで並列投入。 |
| `web_sync_and_inspect(serials, url, clear_cache=False)` | Module (`qa`) | 指定端末（または全端末）で URL を開き、Console Error・Network 4xx/5xx・LCP・スクショを並列収集。 |
| `run_visual_qa(serials, url)` | Module (`qa`) | 全端末スクショから 5-check Visual QA（レイアウト崩れ・オーバーフロー・safe-area 干渉等）を構造化検知。 |
| `export_audit_bundle(scope="issues", sheet_mode="single")` | Module (`qa`) | コンタクトシート PNG・`audit-bundle.json`・`fix-plan.md` の 3 点セットを生成。 |
| `hardware_vbus_cycle(serial, delay_sec=3)` | Module (`hardware`) | `DEVICELAB_ALLOW_WRITE=1` 時のみ、`uhubctl` で対象ポートの VBUS を物理サイクル。 |
| `triage_notifications(serial, package=None, query=None, regex=None, otp_only=False, limit=50)` | Module (`notify`) | `package` / `query` / `regex` / `otp_only` で通知を絞り込み、4–8 桁の OTP コードを抽出。 |
| `wait_for_notification(serial, package=None, query=None, regex=None, otp_only=False, timeout_s=10.0, poll_interval_s=0.5)` | Module (`notify`) | ポーリング間隔中は `Fleet.session` を解放し、`timeout_s` 厳守で一致通知・OTP を待機。 |
| `run_native_workflow(serial, steps, hitl_on_failure=True, workflow_name=None)` | Module (`native`) | 最大 20 ステップの宣言的ネイティブ操作（13 アクション［`set_picker`, `dismiss_keyboard`, `swipe_row`, `handle_alert` 含む・`tap_element` の `near_text` 対応］・`{{otp}}` 展開・Stall Circuit Breaker 即打ち切り）を実行し、失敗・タイムアウト時は `_fail_workflow` から単一回の `cockpit_focus` HITL を発火。 |
| `open_deep_link(serial, uri)` | Module (`native`) | `validate_deep_link` で検証した `http(s)` / カスタムスキーム URI を起動（Android `am start -W -a VIEW -d <quoted>` / iOS WDA `POST /session/{sid}/url`）。 |
| `get_semantic_view(serial, min_confidence=0.3, settle_first=False, settle_timeout_sec=3.0, include_som_image=False, som_max_edge=960)` | Module (`vision`) | Apple Vision OCR v2 による `0.0..100.0` パーセント座標・`orientation`・中央クロップ 64bit `dhash` を返却し、軽量スナップショットを更新（既定 `include_som_image=False`）。 |
| `get_screen_delta(serial, min_confidence=0.3, settle_first=False, settle_timeout_sec=3.0, update_baseline=True, dhash_threshold=2)` | Module (`vision`) | 軽量スナップショットと現フレームの `dhash` ハミング距離＋OCR `Counter` 多重集合差分（`added` / `removed` / `screen_changed`）を返却。 |
| `wait_for_screen_settled(serial, timeout_sec=6.0, poll_interval_sec=0.45, diff_threshold=0.012)` | Module (`vision`) | 64×64 グレースケール差分による描画収束待機。スリープ中はロック非保持、タイムアウト時は例外を送出せず `timed_out: True` を返却。 |
| `tap_ocr_text(serial, pattern, min_confidence=0.3, occurrence=0, settle_first=False, hitl_on_not_found=True, observe_delta=False, delta_settle_timeout_sec=2.0)` | Module (`vision`) | 正規表現＋`occurrence`（負インデックス対応）で OCR 要素をタップ。`observe_delta=True` 時はロック外で事後 `get_screen_delta` を同梱。 |
| `scroll_to_ocr_anchor(serial, pattern, direction="down", max_swipes=8, min_confidence=0.3, occurrence=0, tap_on_match=False, hitl_on_not_found=True, observe_delta=False, delta_settle_timeout_sec=2.0)` | Module (`vision`) | 縦 `(74→26)` / 横 `(68→32)`・`duration_ms=650` の慣性抑制スワイプで探索。`observe_delta=True` 時はロック外で事後 `get_screen_delta` を同梱。 |
| `list_automations()` | Module (`automation`) | 登録済み Automation プラグインと端末別ランタイム状態（`watchers` / `active_watcher_count` / `latest_event_seq` / `skip_by_serial` 含む）を返却。 |
| `set_automation_enabled(serial, script_id, enabled)` | Module (`automation`) | 指定端末の Automation プラグイン ON/OFF を永続更新。 |
| `run_automation_once(serial, script_id)` | Module (`automation`) | 指定端末の Automation プラグインを即時 1 回実行（`mcp_server.py:main()` では `.start()` しないパッシブ `AutomationRunner` を注入）。 |
| `arm_watcher(serials, trigger, action=None, name=None, watcher_id=None, interval_sec=5.0, ttl_sec=1800.0, one_shot=True, max_fires=1, cooldown_sec=10.0)` | Module (`automation`) | 宣言的動的ウォッチャー（5 トリガー / 5 アクション、ReDoS 検証・TTL / `one_shot` 対応）を `automations_state.json` へ永続登録。 |
| `disarm_watcher(watcher_id=None, serial=None)` | Module (`automation`) | `watcher_id` 指定で削除、または `serial` 指定で端末切離し（残り 0 台時は完全削除）。 |
| `poll_automation_events(serials=None, source_id=None, since_seq=0, limit=50, wait_timeout_sec=0.0)` | Module (`automation`) | SQLite WAL 共有イベント Inbox から SEP-3415 互換（`events`, `cursor`, `latest_seq`, `truncated`, `has_more`, `next_poll_ms`, `timed_out`）でイベントを取得。 |

### 5.2 タグ分離と公開衛生
- `TOOL_TAGS` は単一タグ構成を維持し、`core`（1）、`fleet`（12）、`qa`（3）、`hardware`（1）、`notify`（2）、`native`（2：`run_native_workflow`, `open_deep_link`）、`vision`（5：`get_semantic_view`, `get_screen_delta`, `wait_for_screen_settled`, `tap_ocr_text`, `scroll_to_ocr_anchor`）、`automation`（6：`list_automations`, `set_automation_enabled`, `run_automation_once`, `arm_watcher`, `disarm_watcher`, `poll_automation_events`）の計 **32 ツール / 8 タグ**として `--include-tags` で独立分離可能としている。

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
DEVICELAB_DRIVER=mock pytest -q -m "not ui"          # 現行 750 件パス（261 deselected）
DEVICELAB_DRIVER=mock pytest -q tests/test_vision_and_workflow.py

# 2 層 UI スモークテスト（3 シャード並列）
./scripts/run_ui_smoke.sh core 3   # Core 1 UI (ui_core: 83 tests)
./scripts/run_ui_smoke.sh qa 3     # Web QA Module UI (ui_qa: 53 tests)
```

### 8.3 改訂ロードマップ
- **Phase 1–2（完了）**:
  - MVP コックピット構築（`backend/` + `frontend/` + `MockFleetDriver` + `pytest` / `ruff` CI）。
  - Android / iOS 実機対応（`CompositeDriver`, `ios_webkit.py`, `ws-scrcpy-web` / WDA / `ios_webkit_debug_proxy` 連携）。
  - Fleet 基盤の堅牢化（PR #83〜#86）および Visual QA オーバーレイライフサイクル修正（PR #87）。
- **Phase 3（完了・PR #92〜#97）**:
  1. **Core 1 UI 2 層化 & CI 分離（PR #92・#93）**: `overview` デフォルト化、`Web QA` / `Fleet` 明示起動（`?mode=overview|qa|fleet`、`Ctrl+Alt+Shift+O/Q/D`）、および `ui_core`（83 件）/ `ui_qa`（53 件）2 層スモーク化。
  2. **Stream Deck / 外部ホットキー即応フォーカス（PR #94・#97）**: `POST /api/cockpit/focus` → `WS /ws/events`（`cockpit_focus`）および `/?focus=<serial>&live_touch=1` / `/?slot=<1-9>&live_touch=1` ディープリンク実装。
  3. **エージェント向け基礎 MCP ツール拡充（PR #95〜#97）**: `get_screenshot`, `wait_for_element`, `list_apps`, `open_app`, `get_notifications`（すべて `fleet` タグ）を追加し計 15 ツール化＋エッジケース堅牢化。
- **Phase 4（完了）**:
  1. **Batch 4-1 通知トリアージ＆待機モジュール（`notify` タグ）**: `extract_otp_codes` / `triage_notifications` / `Fleet.wait_for_notification`、`GET /api/devices/{serial}/notifications`・`POST /api/devices/{serial}/notifications/wait`、および MCP 2 ツールを追加。
  2. **Batch 4-2 ネイティブ巡回ワークフロー＋HITL 自動引き渡し（`native` タグ）**: 6 種の宣言的ステップ、`{{otp}}` テンプレート展開、失敗・タイムアウト時のロック解放後 `cockpit_focus` 自動発火、`POST /api/devices/{serial}/native-workflow`、および MCP `run_native_workflow`（計 18 ツール体制）を追加。
  3. **Batch 4-3 コア非汚染 通知トリアージ UI & ドキュメント同期**: Live Touch インスペクタ／ショートカットからの明示起動型 `#notifyModal`（`OTP only`・検索・OTP クリックコピー）を追加し、`SPEC.md` / `README.md` を同期。
- **運用安定化・Batch A / B（完了・PR #146〜#161・`717c3f8` / `767785a` / `3980394`）**:
  1. **Batch A（PR #146）**: `DEVICELAB_ADB_WIFI_TARGETS` 自動再接続基盤、Android `set_soft_keyboard()` ＋ Live Touch `Enter` / `Backspace` / `IME 切替`、単一端末オンデマンド `refreshDevicePreview()`、および `previewRequestPool` の `state.auditGenerationInFlight` 停止ガードを追加。
  2. **Batch B-1 / B-2（`740bb31` → `717c3f8`）**: `take_screenshot()` 異常系ガードと `HITL_REQUIRED` 誤汚染防止（`502` / `504`）、`Fleet.is_device_in_discovery_cache()` 利用、`localStorage` ポーリング間隔永続化、`#btnPwaReload`、`~/.devicelab/wifi_targets.json` アトミック永続ストア、`ro.serialno` USB/Wi-Fi 統合、`/wifi/enable`・`/disable` 認証付き API、Hardware アコーディオン切替 UI を実装。
  3. **UI 整理・リファクタ・リファレンス同期（`767785a` / PR #161 / `3980394`）**: `#viewModeSwitcher`（`Grid` / `Compare`）を Web QA モード限定表示化、プレビュー enqueue / stale-request ガード整理、および [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](docs/CURRENT_ARCHITECTURE_AND_MCP.md) を追加。
- **Automation 基盤・Android リロード統一（完了・`bb526fa` / `0b8d57e`）**:
  1. **Automation プラグイン基盤（`a390cf6` / `bb526fa`）**: `backend/automations/`（`base.py`, `registry.py`, `runner.py`, `ocr_vision.py`, `scripts/the_tower_watch.py`）と Inspector の `Automation` パネルを追加。`the_tower_watch` の Wave ラベル厳格 OCR およびシアン／白独立カウントによる Gem 検知を実装。
  2. **Android `F5` リロード統一（`0b8d57e`）**: Overview `F5`（`KEYCODE_F5`）を Chrome / Firefox 共通の `KEYCODE_REFRESH` へ一本化（非ゼロ終了時のみ `KEYCODE_F5` フォールバック、`com.discord` の `skipped_push_app` 維持）。
- **Phase 5: Vision OCR & Deterministic Agent Assist（完了・`fe62cd6`）**:
  1. **Vision OCR v2 & 純粋画像解析ヘルパー**: `ocr_vision.py`（`devicelab-vision-ocr-v2`、`--json` 座標付き出力＋プレーンテキスト後方互換＋`mock` 対応）および `vision_assist.py`（`Pillow` + 標準ライブラリのみ）を追加。
  2. **MCP `vision` タグ追加（18 → 22 ツール / 7 タグ）**: `get_semantic_view`, `wait_for_screen_settled`, `tap_ocr_text`, `scroll_to_ocr_anchor` を独立タグ `"vision"` で公開（`--include-tags qa,fleet` 非汚染）。
  3. **Native Workflow 9 アクション化 & 単一 HITL 保証**: `wait_for_settled`, `tap_ocr`, `scroll_to_ocr` を追加し、`hitl_on_not_found=False`（`FLAG_SECURE` 経路含む）で `_fail_workflow` の単一 `cockpit_focus` 発火と OTP リダクションを保証。`tests/test_vision_and_workflow.py` 追加（非 UI テスト 487 件パス）。
- **Phase 6: デルタ知覚・Deep Link・Automation MCP（完了・`63d12aa` / `8666eb4`）**:
  1. **Phase 6A デルタ知覚（`63d12aa`）**: `compute_semantic_delta`（`Counter` 多重集合差分＋`dhash` 距離）、軽量 `Fleet._vision_snapshots` キャッシュ（`som_image_b64` 非保存）、`get_screen_delta`（`vision` タグ 4 → 5）、および `tap_ocr_text` / `scroll_to_ocr_anchor` の `observe_delta=True` を追加。
  2. **Phase 6B Deep Link & Automation MCP（`8666eb4`＋パッシブ配線 `9c621fd`）**: `validate_deep_link`＋全ドライバー／`Fleet`／MCP `open_deep_link`（`native` タグ 1 → 2）、`automation` タグ 3 ツール（`list_automations`, `set_automation_enabled`, `run_automation_once`、計 **27 ツール / 8 タグ**）、および `mcp_server.py:main()` へのパッシブ `AutomationRunner`（`.start()` 呼び出しなし）注入を完了。
- **WDA ホットプラグ自動化・ハーネス文書同期（完了・`2877a5d` / `a9d459b` / `cf8d1e0`）**:
  1. **iOS / WDA ホットプラグ監視・DerivedData 分離（`2877a5d`）**: `scripts/start_wda.sh` を Bash 3.2 互換の `5` 秒間隔ホットプラグ監視・端末別 DerivedData（`/tmp/devicelab-wda-dd/<udid>`）・状態ディレクトリ（`/tmp/devicelab-wda-state/<udid>/`）・最小空きスロット割当・単体自己修復・アトミックマップ更新（`os.stat()` 無再起動ホットリロード）へ改修。
  2. **Physical Device Execution Harness ドキュメント同期（`a9d459b` / `cf8d1e0`）**: `README.md`・`docs/CURRENT_ARCHITECTURE_AND_MCP.md`・`AGENTS.md`・`SPEC.md` を Callable MCP 4 層位置づけと現行 WDA ホットプラグ契約へ同期。
- **Phase 7: 動的ウォッチャー・SQLite WAL 共有イベント Inbox・非干渉並列巡回・MCP 30 ツール（完了・`d469735` / `a54f085` / `0c0da55`）**:
  1. **Batch 1（`d469735`）**: `event_store.py`（SQLite WAL 共有イベント Inbox・SEP-3415 互換・OTP / 長文サニタイズ）、端末別人間操作クールダウン（`WdaHumanInteractionMiddleware` で `wda_proxy.py` 非接触）、非干渉 3 条件ガード、シリアル並列実行、および `os.stat()` ホットリロードを追加。
  2. **Batch 2（`a54f085`）**: `watchers.py`（5 トリガー / 5 アクション・ReDoS 検証・ROI 逆写像・TTL / `one_shot` / `debounce_hits`・Accessibility-First）を `AutomationRunner` へ統合（ウォッチャー空時は `"watchers"` キー省略）。
  3. **Batch 3（`0c0da55`）**: `automation` タグへ `arm_watcher` / `disarm_watcher` / `poll_automation_events` を公開（計 **30 ツール / 8 タグ**）、`mcp_server.py:main()` の `DEVICELAB_AUTOMATION_STATE_PATH` 解決統一とパッシブ構成（`.start()` 禁止）を維持した Active/Passive 連携を完了（非 UI テスト **541 件パス**）。
- **Phase 7.5: Watchers & Events コックピット UI 可視化・緊急 Disarm・WS リアルタイム同期（完了・`3a3bfb4` / `b2153fe`）**:
  1. **Batch 1 API / WS（`3a3bfb4`）**: `GET /api/automations/events`（認証不要・`order=desc|asc`・非ブロッキング）、`DELETE /api/automations/watchers/{watcher_id}` および `DELETE /api/automations/watchers?serial=<serial>`（Bearer 必須）、ならびに最小メタデータ 6 キーの `automation_updated` WS ブロードキャストを追加。
  2. **Batch 2 コックピット UI（`b2153fe`）**: 明示起動 `#watchersModal`（`Automation` アコーディオン内 `#btnOpenWatchersModal` 起動、閉時非ポーリング、単体／端末単位緊急 Disarm、ショートカット誤爆防止）、Overview タイル軽量バッジ（`.watcher-tile-badge` / `.watcher-skip-badge`）、および `tests/test_watchers_modal_ui.py` を追加（`ui_core` 126 件・非 UI **545 件パス**）。
- **Phase 8: iOS WDA ネイティブ完全配線・汎用 `set_picker_value`・Stall Circuit Breaker・MCP 31 ツール（完了・`ad3b5fc` / `ecb0178` / `1f08c3b`）**:
  1. **Batch 1（`ad3b5fc`）**: `IosWebKitDriver.open_app` のレジストリ解決修正、WDA `/source` XML パース（`parse_wda_source_xml`）、`tap_coordinates` / `swipe` / `tap_element` / `input_text_safe` の WDA 委譲、および `Fleet`（`tap_ocr_text` / `scroll_to_ocr_anchor`）のサイレント No-Op 根絶（Fail-Loud）。
  2. **Batch 2（`ecb0178`）**: WDA 要素・ピッカー API、汎用 `set_picker_value`（3 段階ハイブリッド収束・`fleet` タグ計 **31 ツール / 8 タグ**・`run_native_workflow` `set_picker` 含む 10 アクション）、および `Fleet` 汎用 Stall Circuit Breaker（連続無変化／同一操作無変化 3 回遮断）を追加。
  3. **Batch 3.5–3.6（`1f08c3b`）**: `_is_invalid_session()` の要素系 HTTP `404` 誤爆修正と再入可能 `tree_snapshot_scope()`（`snapshotMaxDepth` `1 ↔ 50` 動的切替・復元）を実装し、実機 iOS クリーンルーム検証完走・非 UI テスト **557 件パス**。
  4. **Phase 8.1（`e839020`）**: `set_picker_value` へ汎用数値トークン抽出・ゼロ埋め／接辞フォーマット正規化候補トライ（最大 3 候補）、距離別初期オフセット（`0.18` / `0.14` / `0.12`・オーバーシュート時反転縮小）、および `current_value` / `format_hint` 応答返却を追加し、非 UI テスト **561 件パス**。
- **Phase 8.2: タッチ座標ネオングロー `action_pulse` ＆ SQLite WAL クロスプロセス中継（完了・`39c0b68` / `af8b187`）**:
  1. **Batch 1（`39c0b68`）**: `backend/core/action_pulse_store.py`（WAL・固定 12 キー・`max_rows=200`・期限切れ除外）、`Fleet` 送信モード切替（`direct` / `ipc` / `off`）＋ `ContextVar` 二重発火抑止、`ios_webkit.py` の `set_picker_value` 任意 `x_pct` / `y_pct` 付与、`api_server.py` リレーループを実装（非 UI **568 件パス**）。
  2. **Batch 2（`af8b187`）**: Overview / Fleet タイルと iOS Live Touch `.live-touch-wda__viewport` へ独立 `.action-pulse-layer` を追加し、種別別ネオングロー（`tap` / `picker` / `swipe` / `is-error`）・レターボックス補正・上限 6 件・自動破棄・`prefers-reduced-motion` 対応と `tests/test_action_pulse_ui.py` を整備。
  3. **契約サマリ（`action_pulse`）**: `WS /ws/events` へ固定 12 キー（`type`, `seq`, `serial`, `kind`, `source`, `x_pct`, `y_pct`, `x2_pct`, `y2_pct`, `duration_ms`, `ok`, `ts`、生テキスト・OCR 文言・OTP 非含有、`0..100` 座標）で配信。`api_server.py` 内実行は `"direct"`（即時 `broadcast`）、スタンドアロン `stdio` MCP 実行は `action_pulses.db`（WAL）経由 `"ipc"`（0.15s 間隔中継）、`DEVICELAB_DRIVER=mock` かつ DB パス未設定時は `"off"`。`ContextVar` で二重発火を抑止し、Android `tap_element` は `bounds` 取得成功時はパルス発火（`el.info` 取得失敗時はスキップ、`tap_coordinates` / `tap_ocr_text` / `swipe` は発火）。UI は既存 `[data-card-tap-overlay]` および `#liveTouchIframe` を破壊しない独立 `.action-pulse-layer`（`pointer-events: none`、1 レイヤー上限 6 件、自動破棄、`prefers-reduced-motion` 対応）へ描画。
- **Phase 8.3: Quick Wins（完了・`817cead`）**: スタンドアロン MCP `list_devices` への `WDA_IOS_CAPABILITIES` 共通反映（`enrich_ios_wda_capabilities`）と、`set_picker_value` Stage 1 候補順の数値単体先頭化（ゼロ埋め版 → 非埋め版 → 接辞付き → 原文）を実装し、非 UI テスト **570 件パス**。
- **Phase 9 Batch 1: Self-Attesting Return（完了・`e413212`）**: `set_picker_value` の戻り値へ全ピッカー列値 `all_wheels` を同梱し、`tap_element` へオプトイン `include_post_hint`（操作後の軽量 `post_hint` 返却）を追加（再実測 `50.32s`・非 UI テスト **575 件パス**）。
- **Phase 9 Batch 8–10: dHash・キーボード帯・空セレクタ防御（完了・`2e0b945`＋`55002e2`）**: `compute_dhash` 単色クロップ帯のフルフレームフォールバック、`scroll_to_ocr_anchor` の上部スワイプ帯変更、および `Fleet.tap_element` 空セレクタ拒否を実装し、クロスアプリ検証（Safari フォーム送信＋メモアプリ記録）を完走（非 UI テスト **579 件パス**）。
- **Phase 9 Batch 12–13: キーボード退避・MCP `dismiss_keyboard`（完了）**: `WdaProxyClient.dismiss_keyboard()` と `IosWebKitDriver.set_soft_keyboard` で `Phase2InteractionDriver` 準拠を完結させ、MCP `dismiss_keyboard`（`fleet` タグ・計 **32 ツール / 8 タグ**）と `scroll_to_ocr_anchor` オプトイン `dismiss_keyboard_on_stall` を追加（非 UI テスト **583 件パス**）。
- **Phase 10: 幾何プリミティブ・`active_app` 修正（完了・`ca49ff9` / `55088a9`）**: `tap_element` / `tap_ocr_text` の `near_text` 空間アンカー（Y 重なり優先・最短距離・自己一致許容・最小面積優先・`post_hint` 透過）、`Fleet.swipe` の Safe-Area クランプ（既定有効・`safe_area=False` で解除）、および iOS `_build_ios_tap_post_hint` の `_request_no_session` 経由 `active_app` 取得（`post_nodes[0].text` フォールバック付き）を実装・実機検証完了（非 UI テスト **591 件パス**）。
- **Phase 11: クロスプロセス Action History ＆ UI タブ（完了・`de12df8` / `ed84d7c` / `73dd5dd`）**: SQLite WAL リングバッファ（`action_history.db`・機密／base64／入力平文除外）、`Fleet` 共通フック（`ContextVar` 再入防止＋caller 識別）、`GET /api/action-history`、`#watchersModal` 内 `Action History` サブタブ（既定閉・ゼロポーリング）、および `73dd5dd`（`serial` 非破壊・モバイル折り返し修正）を実装（非 UI テスト **597 件パス**）。
- **Phase 12: Zero-Tool-Bloat Batch v2・`swipe_row`・Zero-RTT System Alert ＆ `handle_alert`（完了・`e3bad50` / `22a691b` / `94b1fc3`）**: ロック非取得 `DeviceSession` ヘルパー共通化により MCP **32 ツール**不変のまま `batch_actions`（11 アクション：`dismiss_keyboard` / `set_picker` / `tap_ocr` / `swipe_row` / `handle_alert` 追加＋`tap` の `near_text`・`include_post_hint`）および `run_native_workflow`（13 アクション：`dismiss_keyboard` / `swipe_row` / `handle_alert` 追加＋`tap_element` の `near_text`）を拡張。さらに iOS `post_hint.system_alert`（`XCUIElementTypeAlert`/`Sheet` の Zero-RTT 露出）と WDA `/alert/*`・Android `permissioncontroller` 対応 `handle_alert` を実装。
- **Phase 11–12 Hardening Batch 1–7（完了・PR #174〜#180 / `f692d96`〜`a9c0fb7`・CI run `51069581354` 全 7 ジョブ `success`）**: `ActionHistoryStore` / `ActionPulseStore` の `(st_dev, st_ino)`＋`sqlite_master` チェックによる DB inode 再利用復旧・`since_seq` int64 上限ガード（`f692d96` / `270e973`）、`wda_proxy.py` の `tree_snapshot_scope()` 入場時 refcount ロールバック・`_is_no_such_alert_payload` / `_is_invalid_session` 厳格化（`b7dcd0c`）、`fleet.py` の `CancelledError` `ok=False` 記録・`dismiss_keyboard` ソフト失敗時非ブロードキャスト（`2b96130`）、`api_server.py` の Dogfood `/files/*.json` サニタイズ済み `JSONResponse`（`attachment`・`16 MiB`・`404`/`413`/`422`）・循環 symlink 防御・`_MAX_SANITIZE_DEPTH=32`（`e9d8f46`）、`dogfood_capture.py` の破損 state 削除・`bool`/非 `int` PID 除外（`579f37d`）、および `android_adb.py` の `handle_system_alert()` `raise_on_error=True`・例外シリアル非含有・テキストフォールバック `clickable` 完全一致化（`a91a8f9` / `050aae6` / `a9c0fb7`）、ならびに PR #181（`d9f49d8`：`ActionPulseStore` エッジケーステスト `+5` 関数）を完了（非 UI テスト **750 件パス**・`261 deselected`）。

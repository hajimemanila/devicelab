# DeviceLab 技術仕様書（v2.1 / 俯瞰・即応 HITL コックピット ＆ 異 OS・多台数 MCP / Fleet 基盤）

- **初版作成日**: 2026-12-10
- **改訂日**: 2026-12-20（Batch A / B-1 / B-2・`#viewModeSwitcher` Web QA 限定表示・PR #161・`docs/CURRENT_ARCHITECTURE_AND_MCP.md` 同期）
- **ステータス**: Phase 1–4 ＋ Batch A / B 完了（USB/Wi-Fi ADB 統合・スクショ安定化・PWA リロード・MCP 18 ツール稼働中）→ 運用・継続改善フェーズ
- **ベース知見**: `phone_farm_specification_v1.md`（実機 PoC 完了知見）＋ 2026-12-10 Deep Research ＋ 実機運用フィードバック
- **実運用リファレンス**: [`docs/CURRENT_ARCHITECTURE_AND_MCP.md`](docs/CURRENT_ARCHITECTURE_AND_MCP.md)（稼働サービス・MCP 18 ツール・接続設定・トラブルシュート早見表）
- **対象リポジトリ**: `devicelab`（公開 GitHub リポジトリ・MIT / Apache-2.0 準拠構成）

---

## 1. Positioning & Core Value（優位性の再定義）

### 1.1 DeviceLab が解く課題と固有の価値
DeviceLab は「単体 Android の軽量 MCP ラッパー」を目指さない。単体端末の簡易操作であれば既存ツールと差別化できず、実運用でボトルネックとなる「複数端末の同時把握」と「自動化の例外・認証・決済等に対する人間の即時介入（HITL）」を解決できない。

DeviceLab 固有の優位性は、以下の **2 つの柱を単一のローカル基盤上で両立すること** にある。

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
|  - ネイティブ自動化 / 通知処理モジュール (Phase 4 拡張領域)             |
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
- **エージェントファーストな基礎 MCP ツール群（全 18 ツール・6 タグ実装済み）**:
  - `core`（1）、`fleet`（10）、`qa`（3）、`hardware`（1）、`notify`（2）、`native`（1）の計 18 ツールを提供（詳細は §5 および `docs/CURRENT_ARCHITECTURE_AND_MCP.md`）。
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
3. **ネイティブ巡回ワークフロー＋HITL 自動引き渡しモジュール（タグ: `native` / Phase 4 完了）**:
   - `backend/modules/native_workflow.py` の宣言的ステップ（最大 20 ステップ：`open_app`, `wait_for_element`, `tap_element`, `input_text`, `wait_for_notification`, `keyevent`）を `Fleet.run_native_workflow` で実行し、`{{otp}}` テンプレート展開に対応。
   - 失敗・タイムアウト時はすべてのセッションロックを解放した上で `WS /ws/events` へ `cockpit_focus`（`mode: "live_touch"`）を自動発火し人間の HITL 介入へ引き渡す。HTTP API：`POST /api/devices/{serial}/native-workflow`（Bearer 認証必須）。
4. **ハードウェア / 電源制御モジュール（タグ: `hardware`）**:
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
  - 補助ローカルブリッジ（参考・非干渉運用）: `ws-scrcpy-web` (`8805`), WDA (`8100+i` / MJPEG `9100+i`, `/tmp/devicelab_wda_map.json`), `ios_webkit_debug_proxy` (`9221`, プロキシ `9222-9232`)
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
│   ├── modules/                     # Phase 4 明示的拡張モジュール（notify / native）
│   │   ├── notifications.py         # OTP 抽出・通知トリアージ純粋関数群
│   │   └── native_workflow.py       # 宣言的ネイティブ巡回ステップ検証・OTP 展開
│   ├── wda_proxy.py                 # 共有 WdaProxyRegistry（複数 UDID 別ポート分離・Fail-Closed 503）
│   ├── mcp_server.py                # FastMCP サーバー（タグ絞込・18ツール・batch_actions 対応）
│   └── api_server.py                # FastAPI + WebSocket（ポート 8801 配信・UI ホスト・Wi-Fi API）
├── frontend/                        # コア俯瞰/HITL UI ＋ モジュールパネル（QA / Fleet / Hardware）
├── scripts/
│   └── run_ui_smoke.sh              # 2 層 UI スモークランナー（core: 83件 / qa: 53件）
└── tests/                           # MockFleetDriver による全自動テスト群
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

### 4.2 Android 17 (SDK 37) Shizuku・権限・UHID・物理電源規約
- **Shizuku 移行**: 本家 `RikkaApps/Shizuku` は Android 17 (SDK 37) で破損するため、**`ShizukuPlus`** または **`Shizuku-Next`** 互換を前提とする。権限付与（`pm grant` / `cmd appops set`）はサイレント失敗を前提に `cmd appops get` による **Verify-after-Write（読み戻し検証）** を必須とする。
- **UHID 補助入力**: `INJECT_EVENTS` をブロックするアプリや IME 入力の補助として `scrcpy --no-video --no-audio -KM`（`/dev/uhid`）をオプション対応する。
- **物理 Watchdog ＆ 80% 充電制御（ハードウェアモジュール）**: `uhubctl`（`libusb >= 1.0.30`）＋ PPPS 対応 USB ハブ（例: Plugable `USB3-HUB7BC` 等）により、バッテリー残量 >= 80% で VBUS 遮断・<= 50% で再給電、ADB 心拍途絶時に `uhubctl -a cycle -d 3` による復旧、および `adb shell cmd thermalservice headroom 10` による熱監視を行う。

### 4.3 iOS / iPadOS（異 OS 統合制御）
- `pymobiledevice3`（トンネル・スクショ）＋ `ios-webkit-debug-proxy`（WebKit Inspector・ポート `9221`、プロキシ `9222-9232`）および複数 UDID 別ポート分離 WDA（`8100+i` / MJPEG `9100+i`、`/tmp/devicelab_wda_map.json`、`WdaProxyRegistry` の Fail-Closed HTTP `503` ガード）を `IosWebKitDriver` で抽象化し、`CompositeDriver` 経由で Android と共通のインターフェース（俯瞰監視・Live Touch・URL 検証・スクショ）としてコア UI および MCP へ提供する。

---

## 5. FastMCP サーバー仕様（`backend/mcp_server.py`）

ツールスキーマ肥大化を防ぐため、高シグナルな少数ツール＋`batch_actions`＋タグ絞込（`--include-tags`）を維持する。すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 内で実行する。

### 5.1 現行実装ツール（全 18 ツール / Core・Module 分類）
| ツール名 | レイヤー / タグ | 機能概要 |
| :--- | :--- | :--- |
| `list_devices()` | Core (`core`) | 接続端末一覧・OS/ブラウザ・ポート・バッテリー・熱予兆・現在ジョブ状態を取得。 |
| `batch_actions(serial, steps, return_ui_tree=True)` | Core (`fleet`) | 1 回のロック取得内で複数の決定論操作（タップ・安全入力・待機・遷移）を直列実行し LLM 往復を削減。 |
| `get_screenshot(serial, include_base64=True)` | Core (`fleet`) | PNG スクリーンショット・解像度・バイト長・`FLAG_SECURE` 黒画面検知フラグを取得（PR #95）。 |
| `get_ui_tree(serial, xpath=None)` | Core (`fleet`) | 圧縮フラット JSON 形式で UI ツリーを取得（空 `EditText` / `Switch` / `RadioButton` 保持）。 |
| `wait_for_element(serial, text=None, resource_id=None, desc=None, xpath=None, timeout_sec=10.0, poll_interval_sec=0.5)` | Core (`fleet`) | ポーリング間隔中は `Fleet.session` ロックを解放したまま `timeout_sec` 上限内で指定要素を待機（PR #95・#97）。 |
| `tap_element(serial, text=None, resource_id=None, desc=None)` | Core (`fleet`) | 決定論タップ。未検出時は `{status:"not_found", screenshot_path, black_screen_detected}` を返却。 |
| `input_text_safe(serial, text, resource_id=None, clear_first=True)` | Core (`fleet`) | `clear_by_keys()` + `set_text()` による安全テキスト入力。 |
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
| `run_native_workflow(serial, steps, hitl_on_failure=True, workflow_name=None)` | Module (`native`) | 最大 20 ステップの宣言的ネイティブ操作（`{{otp}}` 展開対応）を実行し、失敗・タイムアウト時は `cockpit_focus` HITL を自動発火。 |

### 5.2 タグ分離と公開衛生
- `TOOL_TAGS` は単一タグ構成を維持し、`core`（1 ツール：`list_devices`）、`fleet`（10 ツール）、`qa`（3 ツール）、`hardware`（1 ツール）、`notify`（2 ツール：`triage_notifications`, `wait_for_notification`）、`native`（1 ツール：`run_native_workflow`）として `--include-tags` で独立分離可能としている。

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

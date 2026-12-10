# DeviceLab 技術仕様書（v2.0 / Home Device Fleet ＆ Web実機検証コックピット）

- **作成日**: 2026-12-10
- **ステータス**: MVP実装準備完了（Antigravity スクラッチ開発 → 公開GitHub → Stitch Loop 継続改善対応）
- **ベース知見**: `phone_farm_specification_v1.md`（実機PoC完了知見）＋ 2026-12-10 Deep Research 検証結果
- **対象リポジトリ（予定）**: `devicelab`（公開GitHubリポジトリ・MIT / Apache-2.0 準拠構成）

---

## 1. プロダクトコンセプトと設計思想

### 1.1 ポジショニング：「羊の皮をかぶった狼」アーキテクチャ
- **表の顔（初期ターゲット・1〜10台）**: 引き出しに眠る旧スマホ・タブレット（Android / iPhone / iPad）を自宅Macの市販USBハブに繋ぐだけで、AIコーディングと並走して `localhost` の実機検証・監査バンドル生成を行う **ローカル実機検証コックピット（Web QA Mode）**。
- **裏の基盤（汎用フリート・〜60台拡張可能）**: 自然言語の指示から複数端末へ異なるジョブ（Web検証・アプリ巡回・データ収集・通知監視）を並列割り当てできる **3層ハイブリッド・デバイスフリート基盤（Fleet Dispatch Mode）**。

### 1.2 コア設計原則（Anti-Drift SSOT）
1. **Layer A：決定論的制御層（主軸・90%）**
   - Androidは `adbutils` + `uiautomator2 v3.x (u2.jar)` + `Playwright (CDP)`、iOS/iPadOSは `pymobiledevice3` + WebKit Inspector ラッパーにより、ミリ秒単位・APIコストゼロ・100%再現性で操作・データ収集を行う。
2. **Layer B：VLMフォールバック ＆ Visual QA層（例外・視覚監査・10%）**
   - ネイティブ操作の例外突破だけでなく、Web検証時は実機スクショからレイアウト崩れ・`safe-area`干渉・文字切れを検出する **Visual QAレビュアー** として機能する。ローカルSoM前処理に `microsoft/OmniParser`（v3 MIT YOLOv9-E）を任意採用可能。
3. **Layer C：端末エッジ ＆ 物理復旧層（Device Edge）**
   - 非rootのまま動作する Android 17 (SDK 37) 対応 Shizuku フォーク（`ShizukuPlus` / `Shizuku-Next`）、`scrcpy-server v5.0.1`、および `uhubctl` + PPPS対応USBハブによる物理VBUS電源リセット・80%充電制御を組み合わせる。
4. **Cloud-Sandbox Testability（Stitch Loop 対応境界）**
   - 物理端末・USBハブへ依存する処理をすべて `DeviceDriver` / `PowerDriver` インターフェース配下へ隔離し、**実機ゼロのクラウドサンドボックスでも全UI・MCP・監査バンドル生成・並列ロック試験が完走する `MockFleetDriver`** をMVP段階から同梱する。

---

## 2. ホスト環境・ポート規約・リポジトリ構成

### 2.1 ホスト環境（Mac mini / Apple Silicon 基準）
| レイヤー | 推奨構成 | 役割・備考 |
| :--- | :--- | :--- |
| **ホストOS / ADB** | macOS (Apple Silicon) / `adb 37.0.1` | 端末接続管理・`adb reverse` |
| **Core 自動化 venv** | Python 3.9+ (`~/.venvs/android-auto`) | `adbutils 2.12+`, `uiautomator2 3.10+`, `playwright 1.60+`, `Pillow` |
| **MCP / API サーバー venv** | Python 3.12 (`~/.venvs/phone-farm-mcp`) | `mcp<2` (FastMCP), `fastapi`, `uvicorn`, `websockets` |
| **物理電源復旧** | `uhubctl` (`brew install uhubctl`) | **macOS 26+ では `libusb >= 1.0.30` 必須** |
| **iOS/iPadOS ブリッジ（Tier 2）** | `pymobiledevice3` / `ios-webkit-debug-proxy` | 非脱獄iOS実機のSafari検証・スクショ取得 |

### 2.2 ポート・セキュリティ制約（厳守）
- **`127.0.0.1:8799` は使用禁止**（既存サービス `ffp.devserver` が占有）。
- **DeviceLab サーバーポート**: **`8801` 以降**を使用（デフォルト: `127.0.0.1:8801` にダッシュボード＋WebSocket＋REST API、`8802` に MCP Streamable HTTP / SSE）。
- **ローカルAPI保護**: 公開リポジトリ基準として、変更系APIおよびシェル実行系ツールには起動時生成の **Bearerトークン認証** と環境変数ゲート（`DEVICELAB_ALLOW_WRITE=1`, `DEVICELAB_ALLOW_SHELL=0` デフォルト無効）を必須とする。
- **公開リポジトリ衛生**: `~/.android/adbkey`、端末固有シリアル、実機スクショ、ローカルIP、`.env` は `.gitignore` で完全除外する。

### 2.3 推奨ディレクトリ構成（Antigravity MVP ＆ Stitch Loop 最適化）
```text
devicelab/
├── SPEC.md                          # 本仕様書（SSOT）
├── pyproject.toml                   # Python 3.12 パッケージ・pytest・ruff設定
├── backend/
│   ├── core/
│   │   ├── fleet.py                 # Fleet.session(serial) asyncio.Lock 排他管理
│   │   ├── orchestrator.py          # 自然言語タスク分解・混在並列ジョブ実行
│   │   ├── audit_bundle.py          # コンタクトシートPNG生成(Pillow)・MD/JSON出力
│   │   └── drivers/
│   │       ├── base.py              # DeviceDriver / PowerDriver 抽象プロトコル
│   │       ├── mock_driver.py       # クラウドCI / Stitch Loop 用モックドライバ
│   │       ├── android_adb.py       # adbutils + u2 v3.x + Playwright CDP + HyperOS規約
│   │       ├── ios_webkit.py        # pymobiledevice3 + Safari WebKit Inspector
│   │       └── uhubctl_power.py     # PPPSハブ VBUSリセット・80%充電制御
│   ├── mcp_server.py                # FastMCP サーバー（タグ絞込・batch_actions対応）
│   └── api_server.py                # FastAPI + WebSocket（ポート8801+ 配信・UIホスト）
├── frontend/                        # ダッシュボードUI（Web QA / Fleet Dispatch / 監査バンドル）
└── tests/
    ├── test_fleet_locking.py        # 同一serial直列化・異serial並列化テスト
    ├── test_audit_bundle.py         # コンタクトシートPNG・JSONスキーマ検証
    └── test_mcp_tools.py            # MockFleetDriver によるMCP契約テスト
```

---

## 3. 実機制御・HyperOS 4 ガードレール・Layer C 技術規約

PoC（Xiaomi 15 / `<device-serial>` / HyperOS `OS4.0.5.0.XOCCNXM` / Android SDK 37）および Deep Research で確定した必須規約を `android_adb.py` へ組み込む。

### 3.1 Android 決定論制御の絶対ルール
1. **ロック解除**: `u2` 標準の `d.unlock()` は禁止（HyperOSで成功率0/5）。`KEYCODE_WAKEUP` + 縦スワイプ2回（実測2.4s・5/5）を使用する。
2. **テキスト入力・消去**: `d.send_keys()` は禁止（IME導入で26秒ハング）。要素指定の `el.set_text()` を使用し、消去は `clear_text()` ではなく `keyevent 67` を5回ごとに分割送信する `clear_by_keys()` を使う。
3. **UIツリー圧縮とFlutter/HyperOS欠落対策**: `d.dump_hierarchy()`（50–62KB）をそのままLLMへ渡さず、フラットJSON（`ref`, `class`, `text`, `desc`, `resource_id`, `bounds`, `clickable`, `editable`）＋任意XPathフィルタで **2〜5KB** に圧縮する。ただし `uiautomator dump` が `hintText` を落とす既知バグ（`mobile-mcp#340`）対策として、**`text`/`content-desc` が空でも `android.widget.EditText`・`Switch`・`RadioButton` は必ずホワイトリスト保持する**。
4. **Chrome CDP 接続規約**:
   - 接続前に必ず `am start -n com.android.chrome/com.google.android.apps.chrome.Main` で前面化する（バックグラウンドでは `:9222/json` が0バイトハング）。
   - タブ作成は `browser.new_page()` ではなく必ず **`context.new_page()`** を使う。
   - 操作前に `page.evaluate("!!document.querySelector(...)")`（1–4ms）で存在確認し、30秒タイムアウトを防止する。
   - 検証済みCSS/XPathセレクタは `(domain, intent)` キーでローカルキャッシュ（`.cache.yaml` 発想）し、失効時のみVLMへフォールバックする。
5. **`FLAG_SECURE` 黒画面の即時HITL遷移**: スクショ取得後に平均輝度・分散で黒画面（決済/認証/CAPTCHA等）を判定し、9.87秒のVLM推論を空振りせず即座に `hitl_required` 状態へ遷移させる。

### 3.2 Android 17 (SDK 37) Shizuku・権限・UHID・物理電源規約
- **Shizuku移行**: 本家 `RikkaApps/Shizuku` は Android 17 (SDK 37) でアプリ管理が破損するため、**`ShizukuPlus`** または **`Shizuku-Next`** を推奨標準とする。権限付与は `cmd appops get` による **Verify-after-Write（読み戻し検証）** を必須とする。
- **UHID補助入力**: `INJECT_EVENTS` をブロックするアプリやIME入力の補助として `scrcpy --no-video --no-audio -KM`（`/dev/uhid`）をオプション対応する（※HyperOS 4実機での `/dev/uhid` SELinux許可は起動診断で自動チェック）。
- **物理Watchdog ＆ 80%充電制御**: 非rootでは `dumpsys battery unplug` が物理充電を止められないため、`uhubctl`（`libusb >= 1.0.30`）＋ PPPS対応USBハブ（10台規模: **Plugable `USB3-HUB7BC`**、拡張時: Coolgear `CG-16PU3MGD` 等）で以下を自動実行する。
  - バッテリー残量 >= 80% で対象ポートのVBUS遮断（膨張防止）、<= 50% で再給電。
  - ADB心拍途絶時に `uhubctl -a cycle -d 3`（Apple Silicon IOKit遅延対策で3〜5秒待機＋USB3.0ハブはUSB2/USB3両仮想ハブを切替）。
  - 熱監視は Android 15+ 標準の `adb shell cmd thermalservice headroom 10` を定期収集。

### 3.3 iOS / iPadOS（Tier 2：Web実機検証スコープ）
- 7日ごとの再署名負担を避けるため、v1のiOS/iPadOS対応は **Web実機検証（Safari）** に特化する。
- `pymobiledevice3`（トンネル・スクショ）＋ `ios-webkit-debug-proxy`（WebKit Inspector プロトコル）を `IosWebKitDriver` で抽象化し、Androidの `Playwright CDP` と共通のインターフェース（URL遷移・リロード・Console/Networkログ取得・スクショ）でフロントエンドおよびMCPへ提供する。

---

## 4. 監査バンドル（Audit Bundle）仕様

開発作業中のAIエージェントへ直接MCP送信する運用と、**エージェント利用枠（トークン/回数）を節約するためにチャットアプリ（Gemini / Claude / ChatGPT等）へ手動投入する運用**の双方を1クリックで満たすポータブル出力仕様。

### 4.1 バンドル構成物
| ファイル名 | 形式 | 内容・用途 |
| :--- | :--- | :--- |
| `contact-sheet-all.png`（または `sheet-<device>.png`） | PNG画像 | 対象端末（異常端末のみ／全端末）の実機スクショに、端末名・ブラウザ・ビューポート・LCP・VLM崩れバウンディングボックス（`QA-01`等）を焼き込んだ1枚または複数枚のコンタクトシート。 |
| `audit-bundle.json` | JSON | 機械可読な完全監査データ（MCP直送・CI保存・回帰比較用）。 |
| `fix-plan.md` | Markdown | チャットアプリ貼り付け用の圧縮レポート（実機サマリー表＋検知セレクタ＋Console Error＋最小修正方針＋指示プロンプト）。 |

### 4.2 `audit-bundle.json` スキーマ（v1）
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

## 5. FastMCP サーバー仕様（`backend/mcp_server.py`）

ツールスキーマ肥大化を防ぐため、高シグナルなツール群に絞り、タグによるフィルタリング（`--include-tags qa,fleet,hardware`）に対応する。すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 内で実行する。

| ツール名 | タグ | 機能概要 |
| :--- | :--- | :--- |
| `list_devices()` | `core` | 接続端末一覧・OS/ブラウザ・ポート・バッテリー・熱予兆・現在ジョブ状態を取得。 |
| `batch_actions(serial, steps, return_ui_tree=True)` | `fleet` | 1回のロック取得内で複数の決定論操作（タップ・安全入力・待機・遷移）を直列実行しLLM往復を削減。 |
| `get_ui_tree(serial, xpath=None)` | `fleet` | 圧縮フラットJSON形式でUIツリーを取得（空 `EditText` / `Switch` / `RadioButton` 保持）。 |
| `tap_element(serial, text=None, resource_id=None, desc=None)` | `fleet` | 決定論タップ。未検出時は `{status:"not_found", screenshot_path, black_screen_detected}` を返却。 |
| `input_text_safe(serial, text, resource_id=None, clear_first=True)` | `fleet` | `clear_by_keys()` + `set_text()` による安全テキスト入力。 |
| `web_sync_and_inspect(serials, url, clear_cache=False)` | `qa` | 指定端末（または全端末）でURLを開き、Console Error・Network 4xx/5xx・LCP・スクショを並列収集。 |
| `run_visual_qa(serials, url)` | `qa` | 全端末スクショからレイアウト崩れ・オーバーフロー・safe-area干渉を構造化検知。 |
| `export_audit_bundle(scope="issues", sheet_mode="single")` | `qa` | コンタクトシートPNG・`audit-bundle.json`・`fix-plan.md` を生成しパスとMarkdownを返却。 |
| `dispatch_fleet_jobs(instruction, assignments)` | `fleet` | 自然言語または構造化割り当てに基づき、複数端末へ異なるジョブを非ブロック並列投入。 |
| `hardware_vbus_cycle(serial, delay_sec=3)` | `hardware` | `DEVICELAB_ALLOW_WRITE=1` 時のみ、`uhubctl` で対象ポートのVBUSを物理サイクル。 |

---

## 6. フロントエンドUI ＆ 画面配信仕様（ポート `8801+`）

### 6.1 ワークスペース構成（プロトタイプ準拠）
- **トップコマンドバー**: `Web QA` / `Fleet Dispatch` モード切替、検証対象URL＋ルートプリセット、`全端末リロード`、`Visual QA`、`監査バンドル`、`Grid` / `Compare` 切替、リアルタイムサマリー（`PASS / QA / ERR` または `RUN / VLM / ERR`）。
- **Grid View**: 端末カード一覧（ライブ画面＋VLM崩れ枠オーバーレイ＋主要4メトリクスまたは実行中ジョブ表示）。スマホ縦長・タブレット横長の比率差を崩さず収容。
- **Compare View**: 任意3台までの横並び実機比較＋**同期スクロールスライダー**＋「この比較を監査バンドル化」。
- **Fleet Dispatch バー**: 自然言語プロンプト入力＋プリセットから、全端末または指定端末へ混在ジョブを並列振り分け。
- **下部インスペクタードロワー（5タブ）**:
  1. `Visual QA`: 崩れ一覧・枠強調・監査バンドル出力・修正再検証
  2. `Fleet Job`: 割り当てジョブ・実行層（決定論Python / VLM）・`Fleet.session(serial)` ロック状態・実行ログ・個別停止/切替
  3. `Console & Net`: 実機ブラウザのConsoleログ（Errorフィルタ付）＋Network ステータス一覧
  4. `Live Touch`: 実機解像度マッピング付きクリック操作・`WebCodecs (WS)` / `WebRTC (外部HITL)` 切替・ソフトキーボード表示テスト
  5. `Hardware`: USBハブポート・`adb reverse`・Shizuku状態・80%充電カットオフ切替・VBUS 3秒リセット

### 6.2 スケール適応型・画面配信エンジン
- **1〜10台（ホーム・デバイス・フリート標準）**: 全タイル低負荷ライブ表示（`scrcpy-server v5.0.1` → 自前WSリレー → `@yume-chan/scrcpy-decoder-webcodecs`）または外部HITL向け軽量WebRTC。
- **11〜60台（ファーム拡張時・自動切替）**: 俯瞰グリッドは0.5〜1fpsのWebPサムネイル、フォーカス拡大・HITL操作中の1〜4台のみオンデマンドでWebCodecsストリームを接続。

---

## 7. 開発ワークフロー（Antigravity → 公開GitHub → Stitch Loop）とロードマップ

### 7.1 役割分担と境界設計
| 担当 | 実行環境 | 担当領域 |
| :--- | :--- | :--- |
| **Antigravity（初期MVP＋実機検証）** | ローカル Mac mini（実機USB接続） | ① MVPスクラッチ実装（`backend/` + `frontend/` + `MockFleetDriver` + `pytest` CI）、② 実機ドライバ（`android_adb.py` / `ios_webkit.py` / `uhubctl_power.py`）のハードウェア実測検証、③ 公開GitHubプッシュとPR最終マージ判断。 |
| **Stitch Loop（24/7 自律改善）** | クラウドサンドボックス（GitHub PR自動生成） | ① セキュリティ自動監査（CodeMenderによるローカルAPI認証・コマンド注入対策）、② UI/UX・アクセシビリティ・レイテンシ改善、③ `MockFleetDriver`＋契約テストに基づく監査バンドル機能やFleet UIの継続強化。 |

### 7.2 段階的実装ロードマップ
- **Phase 1：Antigravity による MVP 構築 ＆ 公開GitHubプッシュ**
  1. `Fleet.session(serial)` の並列排他検証（`mock-android-01` + `emulator-5554`）と `MockFleetDriver` の同時実装。
  2. `android_adb.py`（v1.0実測知見＋`ShizukuPlus`対応）と `audit_bundle.py`（Pillow製コンタクトシートPNG＋JSON＋MD生成）の実装。
  3. `mcp_server.py`（FastMCP）と `api_server.py`（ポート8801+）＋確定プロトタイプUIの結線。
  4. GitHub Actions（`pytest` / `ruff` / フロントエンドビルド）を通し、秘密情報除外を確認して公開リポジトリへプッシュ。
- **Phase 2：Stitch Loop 接続 ＆ 仕様駆動の継続進化**
  1. 公開GitHubリポジトリを Stitch Loop へ接続し、Built-in Loops（Cybersecurity / Latency / Accessibility）およびカスタムゴール（例：監査バンドル生成速度・Compare View UX改善）を設定。
  2. 必要に応じ `.stitch/SITE.md` / `.stitch/DESIGN.md` をリポジトリへ配置し、UI反復ループも併用。
  3. Stitch Loopが生成したPRをローカルMac miniへ引き、Antigravity＋実機で最終確認してマージ。
- **Phase 3：Tier 2（iOS Safari）＆ 物理Watchdog・拡張対応**
  1. `ios_webkit.py`（`pymobiledevice3` + WebKit Inspector）の実装とAndroid/iOS混在のCompare View実機検証。
  2. `uhubctl_power.py`（PPPSハブ80%充電制御・VBUS自動復旧）および `OmniParser v3` ローカルSoMオプションの統合。
  3. 11台以上接続時の自動サムネイル配信フォールバックと、端末側 `mobilerun-portal`（MIT）連携の追加。

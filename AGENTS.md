# AGENTS.md — DeviceLab 開発・自律改善エージェント憲法

本リポジトリ（`devicelab`）で作業するすべてのAIコーディングエージェント（**Google Antigravity**、**Stitch Loop**、Claude Code、Gemini CLI 等）は、変更を加える前に必ず本ファイルおよび `SPEC.md` を参照し、以下の規約を厳守すること。

---

## 1. プロジェクト概要とSSOT

- **プロダクト**: **DeviceLab** — 自宅の1〜10台の余剰スマホ・タブレット（Android / iPhone / iPad）をAIコーディングと並走するローカル実機検証コックピット（`Web QA`）兼、自然言語指示で複数端末へ並列タスクを振り分けるデバイスフリート基盤（`Fleet Dispatch`）。**モバイル実機向けハイブリッド Computer-Use ハーネス（Physical Device Execution Harness）** として、`Observation` / `Action` / `Guardrails` / `Lifecycle` の 4 層で Raw Computer-Use の弱点を吸収する。
- **技術仕様SSOT**: `SPEC.md`（`devicelab_specification_v2.md`）
- **UIデザインSSOT**: `.stitch/DESIGN.md`

---

## 2. 実行環境の境界（Local Mac mini vs Cloud Sandbox / Stitch Loop）

本リポジトリは **ローカル実機環境（Antigravity）** と **クラウドサンドボックス（Stitch Loop / GitHub Actions）** の双方でテスト・PR生成される。

1. **ハードウェア抽象化の厳守**:
   - 物理端末・ADB・WebKit Inspector・USBハブへ直接依存するコードは、必ず `backend/core/drivers/` 配下の具象ドライバ（`android_adb.py`, `ios_webkit.py`, `uhubctl_power.py`）に隔離すること。
   - `backend/core/fleet.py`、`orchestrator.py`、`audit_bundle.py`、`mcp_server.py`、`api_server.py`、`frontend/` は `DeviceDriver` / `PowerDriver` 抽象プロトコルのみに依存し、**`MockFleetDriver` を使って物理端末ゼロの環境で全自動テストが100%パスすること**を維持せよ。
2. **Stitch Loop（クラウドエージェント）の担当範囲**:
   - `MockFleetDriver` と `pytest` / フロントエンド検証で自動確認できる領域（UI/UX、アクセシビリティ、監査バンドル生成、MCPスキーマ、セキュリティ・レイテンシ改善、ユニット／契約テスト）を自律的にPR化する。
   - 実機ドライバ内部のOS固有ワークアラウンド（下記 §3）を、実機検証なしに推測で書き換えてはならない。
3. **Antigravity（ローカル Mac mini）の担当範囲**:
   - 実機（Android / iOS / PPPS USBハブ）を用いた具象ドライバの実装・検証、および Stitch Loop が作成したPRの実機ドッグフーディング・最終マージ。

---

## 3. 絶対禁止事項・実機ガードレール（改変禁止）

実機PoC（Xiaomi 15 / HyperOS 4 / Android SDK 37）および調査で確定した以下の制約を破るコードを書いてはならない。

### 3.1 ポート・セキュリティ制約
- **`127.0.0.1:8799` の使用禁止**: 既存サービス `ffp.devserver` が占有しているため干渉禁止。DeviceLab は **`8801` 以降**（API/UI: `8801`、MCP: `8802`）を使用する。
- **公開リポジトリへの秘匿情報コミット禁止**: `~/.android/adbkey`、`adbkey.pub`、端末の実シリアル（例: `<device-serial>`）、ローカルLAN IP、実機スクリーンショット、`.env` を絶対にコミットしないこと。テストでは常にダミーシリアル（`mock-android-01` 等）を用いる。
- **コマンドインジェクション防止**: `adb` / `uhubctl` / `scrcpy` の呼び出しに `shell=True` や文字列結合を使ってはならない。必ず引数リスト（`subprocess.run([...], shell=False)`）と入力バリデーションを通すこと。
- **変更系・シェル系の権限ゲート**: 変更系REST APIは起動時生成の Bearer トークン認証を必須とし、破壊的操作・物理電源操作・シェル実行ツールは `DEVICELAB_ALLOW_WRITE` / `DEVICELAB_ALLOW_SHELL`（デフォルト `0`）の環境変数ゲートで保護すること。

### 3.2 Android / HyperOS 4 / SDK 37 実装規約（`android_adb.py`）
- `d.unlock()` は使用禁止（HyperOSで0/5失敗）。`KEYCODE_WAKEUP` + 縦スワイプ2回を使用する。
- `d.send_keys()` は使用禁止（IME導入で26秒ハング）。要素指定の `el.set_text()` を使用し、消去は `keyevent 67` を5回ごとに分割送信する `clear_by_keys()` を使用する。
- `get_ui_tree()` でXMLを圧縮する際、`text` / `content-desc` が空であっても `android.widget.EditText`・`android.widget.Switch`・`android.widget.RadioButton` は必ずホワイトリスト保持する（Flutter `hintText` 欠落バグ対策）。
- Chrome CDP 接続前は必ず `am start -n com.android.chrome/com.google.android.apps.chrome.Main` で前面化し、タブ作成は `browser.new_page()` ではなく必ず **`context.new_page()`** を使用する。操作前に `page.evaluate("!!document.querySelector(...)")` で事前存在確認を行う。
- 権限付与（`pm grant` / `cmd appops set`）はサイレント失敗（exit 0 の no-op）を前提とし、必ず `cmd appops get` で読み戻し検証（Verify-after-Write）を行う。
- Android 17 (SDK 37) では本家 `RikkaApps/Shizuku` が破損するため、`ShizukuPlus` / `Shizuku-Next` 互換の起動・ヘルスチェックを前提とする。
- スクショ取得後は黒画面（`FLAG_SECURE`）判定を行い、該当時はVLMを呼ばず即座に `hitl_required` へ遷移する。
- Overview `F5`（`KEYCODE_F5`）リロードは Chrome / Firefox 共通の `KEYCODE_REFRESH` へ一本化し、非ゼロ終了時のみ `KEYCODE_F5` へフォールバックする（`com.discord` の `skipped_push_app` 維持）。

---

## 4. 並列制御・MCP・監査バンドルの設計契約

- **排他ロック**: すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 経由で実行し、「同一 `serial` は直列化、異なる `serial` は非ブロック並列実行」をテストで保証すること。
- **監査バンドル（`audit_bundle.py`）**: 常に3点セット（① 1枚または複数枚のコンタクトシートPNG、② `devicelab.audit_bundle.v1` 準拠JSON、③ チャットアプリ貼り付け用の圧縮 `fix-plan.md`）を生成可能に保つこと。
- **ツールスキーマ衛生**: MCP公開ツールは高シグナルな少数ツール＋`batch_actions`＋タグ絞込（`--include-tags`）を維持し、無秩序にツール数を増やさないこと（現行 **32 ツール / 8 タグ**：`core`, `fleet`, `qa`, `hardware`, `notify`, `native`, `vision`, `automation`）。

### 4.1 Phase 5–7（Vision Assist / Delta Perception / Dynamic Watchers）不変条件・変更境界
`backend/automations/`、`backend/core/fleet.py`、`backend/mcp_server.py`、`backend/modules/native_workflow.py` を変更する際は、以下の原則を必ず維持すること。

1. **`vision` タグ分離**: `vision` 5 ツール（`get_semantic_view`, `get_screen_delta`, `wait_for_screen_settled`, `tap_ocr_text`, `scroll_to_ocr_anchor`）は独立タグ `"vision"` の下に配置し、`--include-tags qa,fleet` など既存タグの公開ツールセットに混入させない。
   - **Phase 6A（デルタ知覚）**: `Fleet._vision_snapshots` には軽量メタデータ＋`boxes` のみ保持し、`som_image_b64` や画像バイナリを保存しない。`observe_delta=True` 待機中もロックを保持しない。
   - **Phase 6B（Deep Link / Automation MCP）**: `open_deep_link`（`native` タグ）は `validate_deep_link` で危険スキーム・シェルメタ文字を拒否する。`mcp_server.py:main()` 内の `AutomationRunner` はパッシブ構成（`.start()` 呼び出し禁止）とし、`api_server.py` との二重監視を防ぐ。
2. **スリープ中ロック非保持**: `wait_for_screen_settled` および `scroll_to_ocr_anchor` のポーリング待機（`asyncio.sleep`）中に `Fleet.session(serial)` ロックを保持しっぱなしにしない（1 フレーム取得・1 スワイプごとに取得・即解放）。タイムアウト時は例外を送出せず best-effort（`timed_out: True`）で続行可能にする。
3. **非ブロッキング実行**: `ocr_vision.py` / `vision_assist.py` の同期処理（Pillow・OCR CLI 呼び出し・黒画面判定）は、`Fleet` から常に `asyncio.to_thread` 経由で呼び出す。
4. **`0.0..100.0` パーセント座標統一**: OCR ボックスの座標表現は左上原点 `0.0..100.0` の `bbox_pct` / `center_pct` に統一し、`include_som_image` は既定 `False`（コンテキスト肥大化防止）を維持する。
5. **単一 HITL 発火保証**: `run_native_workflow` 経由の `tap_ocr` / `scroll_to_ocr` は `hitl_on_not_found=False`（`_capture_ocr_frame(..., trigger_hitl=False)` およびスワイプ後 `FLAG_SECURE` 分岐含む）で呼び出し、`_fail_workflow` からのみ単一回の `cockpit_focus` 通知・OTP リダクションを実行する。
6. **`FLAG_SECURE` 即時検知**: 黒画面検知時は OCR をスキップし、`DeviceStatus.HITL_REQUIRED` を即座にマークする。
7. **Mock 完全対応 ＆ `ocr_vision` 後方互換**: `DEVICELAB_DRIVER=mock` では `swiftc` を呼ばず決定論的ダミー `OcrBox` を返す。`backend/automations/ocr_vision.py` のバイナリキャッシュは `~/.devicelab/bin/devicelab-vision-ocr-v2` を用い、`--json` 指定時のみ `["ja-JP", "en-US"]`・左上原点 Y 軸反転済み JSON を出力し、引数なし呼び出しは従来互換プレーンテキストを維持する。
8. **Phase 7（Dynamic Watchers / Shared Event Inbox / Non-Interference）**:
   - `api_server.py`（Active）単一オーナー＋`mcp_server.py`（Passive、`.start()` 禁止）を維持し、状態は `automations_state.json`（`os.stat()` ホットリロード、`DEVICELAB_AUTOMATION_STATE_PATH` でパス統一）、イベント Inbox は隣接 SQLite WAL `automations_events.db` で共有する。
   - `run_due_once()` はロック保持中・`HITL_REQUIRED`・人間操作クールダウン中の端末を即スキップし、WDA 人間操作記録は `backend/wda_proxy.py` 非接触のまま `api_server.py` ミドルウェア側で行う。
   - 動的ウォッチャーの正規表現は `validate_safe_regex` を必須通過させ、通知由来イベントは格納前に OTP・トークン・長文サニタイズを強制する。
   - `automations_state.json` はウォッチャー空時に `"watchers"` キーを省略して既存スキーマ互換を保つ。
   - **Phase 7.5（WS ＆ UI 境界）**: `WS /ws/events` の `automation_updated` ペイロードには最小メタデータのみを含め、OCR 全文・通知本文・OTP 等の生テキストを絶対に含めない。
   - `#watchersModal` は明示起動原則を守り（閉時は `/api/automations/events` をポーリングしない）、Live Touch アコーディオンの既存 4 ボタン契約を侵食しない。
9. **Phase 8（iOS WDA Native Wiring / `tree_snapshot_scope` / Fail-Loud / Circuit Breaker）**:
   - WDA セッション既定の低レイテンシ設定（`snapshotMaxDepth=1`）は常時解除せず、ツリー／要素操作は必ず再入可能な `tree_snapshot_scope()` 経由で実行し離脱時に `1` へ戻すこと。
   - `_is_invalid_session()` は要素系 HTTP `404`（`no such element` / `stale element reference` 等）でセッションを再生成しないこと。
   - ドライバ層が `ok: False` や `unsupported_*` を返した場合、上位 `Fleet`（`tap_ocr_text` / `scroll_to_ocr_anchor` 等）は握りつぶさず明示失敗（Fail-Loud）を返すこと。
   - **Phase 8.1（`e839020`）**: `set_picker_value` はアプリ・ロケール固有のハードコードではなく、汎用数値フォーマット正規化候補トライと `current_value` / `format_hint` 返却で収束させること。
10. **Phase 8.2（`action_pulse` 視覚パルス＆オーバーレイ隔離）**:
    - `action_pulse` ペイロードは固定 12 キー（`0..100` 座標）のみとし、生テキスト・OCR 文言・OTP を絶対に含めないこと。配信失敗は best-effort で握りつぶし、実機操作結果（`ok` / 戻り値）を壊さないこと。
    - UI オーバーレイ描画は既存の `[data-card-tap-overlay]` や Android `#liveTouchIframe` を破壊せず、独立 `.action-pulse-layer`（`pointer-events: none`、上限 6 件、自動破棄）へ隔離すること。
11. **Phase 11–12 Hardening 不変条件（`f692d96`〜`a9c0fb7`）**:
    - `ActionHistoryStore` / `ActionPulseStore`: `(st_dev, st_ino)` 追跡に加え `sqlite_master` で主テーブル存在を確認し（Linux `ext4` inode 再利用対策）、`list_actions(since_seq=...)` は `(1 << 63) - 1` 超で `OverflowError` 前に `latest_seq` 保持の空結果を返すこと。
    - `wda_proxy.py` / `fleet.py`: `tree_snapshot_scope()` 入場時例外/`CancelledError` は同期デクリメントで refcount をロールバックし、`_is_no_such_alert_payload()` は無条件 HTTP `404=True` としないこと。`_run_with_action_history()` は `CancelledError` を `ok=False` / `error='cancelled'` 単一行記録し、`dismiss_keyboard` ソフト失敗時は `soft_keyboard_changed` を送信しないこと。
    - `api_server.py` / `android_adb.py`: Dogfood `/files/*.json`（`meta.json`, `action_history.json`）はサニタイズ済み `JSONResponse`（`attachment`・`16 MiB` 上限・`404`/`413`/`422`）のみ返し生フォールバック禁止・循環 symlink `(OSError, RuntimeError)` 防御・`_MAX_SANITIZE_DEPTH = 32` を維持すること。`android_adb.py` の `_read_foreground_package()` は既定 `raise_on_error=False`（`KEYCODE_F5` 互換）で `handle_system_alert()` のみ `raise_on_error=True`・例外文言にシリアル非含有、テキストフォールバックは `clickable` 必須＋完全一致（`node.enabled` 非参照、OEM 権限ダイアログは現行仕様通り `no_alert`）を維持すること。
12. **PR #197–#200 Hardening ＆ Dogfood 台帳運用契約（`42ebd81` / `1751377` / `460230e`）**:
    - **PR #197 (`SUG-NEW-01`)**: コアエラー赤化・`DeviceNotFoundError` 硬化・`normalize_mcp_result` 失敗ペイロードサニタイズを維持すること。
    - **PR #198 (`SUG-NEW-02`, `42ebd81`)**: `scripts/dogfood_capture.py` の赤化拡張・孤児レコーダ回収・`O_NOFOLLOW` 状態読込を維持すること。
    - **PR #199 (`SUG-NEW-04`, `1751377`)**: 6 ツール横断の `Fleet.resolve_serial` 統一・重複割当ゼロジョブ拒否・`len(TOOL_TAGS) == 32` を維持すること。
    - **PR #200 (`SUG-NEW-03`, `460230e`)**: `_adb_checked`・MRO ベース WDA エラー分類（`DRIVER_WDA_UNAVAILABLE`）・iOS WDA 例外ガードを維持すること。
    - **Dogfood 台帳運用**: `dogfood-jsonl-emitter` → `scripts/manage_dogfood_backlog.py`（`validate` / `append` / `set-status`）で `docs/dogfood_backlog.jsonl` の既存行・スキーマ整合を保護すること。`INS-05` は `Hold`（P3）、`hermes-pilot-three-node-graph` は凍結・参照テンプレ（未反映）。

### 4.2 iOS / WDA ホットプラグハーネス不変条件（`scripts/start_wda.sh`）
- macOS 標準 `/bin/bash`（**Bash 3.2 互換**）を維持し、`declare -A` 等の Bash 4+ 構文を使用しない。
- `--foreground` は `5` 秒間隔で `idevice_id -l` を監視し、接続 `0` 台時も終了せず `{}` マップを出力して待機継続する。
- `xcodebuild` は端末別に `-derivedDataPath "/tmp/devicelab-wda-dd/<udid>"` へ分離する（デフォルト DerivedData 共有によるロック競合防止）。
- 状態・PID・最小空きポートスロット（`8100+idx` / `9100+idx`）は `/tmp/devicelab-wda-state/<udid>/` で独立管理し、単体異常終了時も稼働中の他端末を道連れ停止せず対象端末のみ再起動する。
- `/tmp/devicelab_wda_map.json` は一時ファイル（`${WDA_MAP_FILE}.tmp.$$`）経由の `mv -f` アトミック置換で更新し、`backend/wda_proxy.py` が `os.stat()`（`path` / `st_mtime_ns` / `st_size`）で無再起動ホットリロードする。通常の USB 抜き差し・ポート移動では `com.devicelab.wda` / `com.devicelab.server` の手動再起動を要求しない。

---

## 5. 標準コマンド・PR受入基準

```bash
# バックエンド依存・静的解析・テスト（実機不要 / MockFleetDriver）
ruff check backend tests
DEVICELAB_DRIVER=mock pytest -q -m "not ui"   # 現行 750 件パス（261 deselected）
pytest -q tests/test_vision_and_workflow.py   # Phase 5 Vision / Workflow 契約検証

# ローカルサーバー起動（ポート 8801、モックモード例）
DEVICELAB_DRIVER=mock uvicorn backend.api_server:app --host 127.0.0.1 --port 8801
```

### PR マージ前チェックリスト
- [ ] `ruff check` と `pytest` がクラウドサンドボックス（実機なし）で全件パスしている。
- [ ] `8799` ポートへの参照や、実機シリアル・秘密鍵のハードコードが含まれていない。
- [ ] UI変更がある場合、`.stitch/DESIGN.md` のカラートークン・タイポグラフィ・シングルラインヘッダー規約を満たしている。
- [ ] 変更系API / ツールに認証または環境変数ゲートが維持されている。

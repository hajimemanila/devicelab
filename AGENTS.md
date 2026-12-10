# AGENTS.md — DeviceLab 開発・自律改善エージェント憲法

本リポジトリ（`devicelab`）で作業するすべてのAIコーディングエージェント（**Google Antigravity**、**Stitch Loop**、Claude Code、Gemini CLI 等）は、変更を加える前に必ず本ファイルおよび `SPEC.md` を参照し、以下の規約を厳守すること。

---

## 1. プロジェクト概要とSSOT

- **プロダクト**: **DeviceLab** — 自宅の1〜10台の余剰スマホ・タブレット（Android / iPhone / iPad）をAIコーディングと並走するローカル実機検証コックピット（`Web QA`）兼、自然言語指示で複数端末へ並列タスクを振り分けるデバイスフリート基盤（`Fleet Dispatch`）。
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

---

## 4. 並列制御・MCP・監査バンドルの設計契約

- **排他ロック**: すべての端末操作は `Fleet.session(serial)` の `asyncio.Lock` 経由で実行し、「同一 `serial` は直列化、異なる `serial` は非ブロック並列実行」をテストで保証すること。
- **監査バンドル（`audit_bundle.py`）**: 常に3点セット（① 1枚または複数枚のコンタクトシートPNG、② `devicelab.audit_bundle.v1` 準拠JSON、③ チャットアプリ貼り付け用の圧縮 `fix-plan.md`）を生成可能に保つこと。
- **ツールスキーマ衛生**: MCP公開ツールは高シグナルな少数ツール＋`batch_actions`＋タグ絞込（`--include-tags`）を維持し、無秩序にツール数を増やさないこと。

---

## 5. 標準コマンド・PR受入基準

```bash
# バックエンド依存・静的解析・テスト（実機不要 / MockFleetDriver）
ruff check backend tests
pytest -q

# ローカルサーバー起動（ポート 8801、モックモード例）
DEVICELAB_DRIVER=mock uvicorn backend.api_server:app --host 127.0.0.1 --port 8801
```

### PR マージ前チェックリスト
- [ ] `ruff check` と `pytest` がクラウドサンドボックス（実機なし）で全件パスしている。
- [ ] `8799` ポートへの参照や、実機シリアル・秘密鍵のハードコードが含まれていない。
- [ ] UI変更がある場合、`.stitch/DESIGN.md` のカラートークン・タイポグラフィ・シングルラインヘッダー規約を満たしている。
- [ ] 変更系API / ツールに認証または環境変数ゲートが維持されている。

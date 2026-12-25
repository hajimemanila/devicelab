# Dogfooding 運用ガイド（2026-12-27〜2027-01-02 郊外滞在向け）

> 基準仕様・ロードマップは [docs/SPEC.md](SPEC.md)、役割別の標準手順は [docs/ops/fleet-and-health-runbook.md](ops/fleet-and-health-runbook.md) / [docs/ops/dogfooding-and-triage-guide.md](ops/dogfooding-and-triage-guide.md) / [docs/ops/release-and-security-checklist.md](ops/release-and-security-checklist.md) を正本とします。

## 1. 滞在前提・環境構成
- **期間**: 2026-12-27〜2027-01-02（6泊7日、郊外リモート）
- **持ち出し端末（2台のみ）**:
  - **Redmi Note 17 Pro Max**（Android）
  - **Xiaomi Pad mini**（Android）
- **留守番端末（M4 Mac mini 常時接続・3台）**:
  - **iPhone 12 Pro**（iOS）
  - **M1 iPad**（iPadOS）
  - **Xiaomi 15**（Android）
- **ヘルス／台数切り分け基準**:
  - 持ち出し 2 台が離脱している期間、`/api/health` および `/api/devices` の正常オンライン基準は **3台**（留守番 3 台）となる。過去の **4台** 表示との差分は、持ち出し端末の離脱（および USB 配線状態）を前提に切り分ける。
  - 留守番機の監視観点：iOS/iPadOS 機は WDA 応答・エイリアス解決、Android 機（Xiaomi 15）は ADB 接続状態・`list_apps` 応答を確認する。
- **常時稼働ホスト**: M4 Mac mini（`~/devicelab`、`com.devicelab.server` 稼働、Tailscale 経由でアクセス）
- **基準コミット**: `7f1eddb`（PR #191〜#200・`86a138e`・`efe695a`・`7f1eddb` 反映済み）
- **カスタムループ状態**: 新規カスタムループの構築・起動は今回は未着手（滞在中の蓄積後に別バッチで設計・投入）

## 2. 現行ステータス（PR #197〜#200 / INS-01〜INS-08 / 関連資産）
- **PR #197〜#200（`SUG-NEW-01`〜`04`）**: すべて Merged
  - PR #197（`SUG-NEW-01`）: コアエラー赤化・`DeviceNotFoundError` 硬化・`normalize_mcp_result` 失敗ペイロードサニタイズ
  - PR #198（`SUG-NEW-02`, `42ebd81`）: `scripts/dogfood_capture.py` 赤化拡張・孤児レコーダ回収・`O_NOFOLLOW` 状態読込
  - PR #199（`SUG-NEW-04`, `1751377`）: 6 ツール横断 `Fleet.resolve_serial` 統一・重複割当ゼロジョブ拒否・`len(TOOL_TAGS) == 32` 維持
  - PR #200（`SUG-NEW-03`, `460230e`）: `_adb_checked` 導入・MRO ベース WDA エラー分類（`DRIVER_WDA_UNAVAILABLE`）・iOS WDA 例外ガード
- **INS-01〜INS-08**: 6件 Merged、1件 Drop（`INS-04`）、1件 Hold（`INS-05`, P3 据え置き）
- **導入済みツール**:
  - `dogfood-jsonl-emitter`（評価結果を `DF-YYYYMMDD-NNN` の 1行 JSONL へ出力）
  - `scripts/manage_dogfood_backlog.py`（`validate` / `append` / `set-status` のアトミック検証・更新）
  - `docs/dogfood_backlog.jsonl`（ドッグフーディング台帳、初期 0 行）
- **参照テンプレート**: `hermes-pilot-three-node-graph` は現状 **凍結・参照テンプレ（未反映）**

## 3. 運用フロー
1. **実測・収集**: 持ち出し 2 台で実タスクを実行し、動画（`recording.mp4`）とメタ JSON（`meta.json` / `action_history.json` / `agent_trace.json`）を `scripts/dogfood_capture.py` 経由で収集する。
2. **人間目利き**: 評価スレッドで動画・ログ・最終回答の整合を確認する。
3. **JSONL 出力**: `dogfood-jsonl-emitter` で `DF-YYYYMMDD-NNN` 形式の 1行 JSONL を出力する。
4. **台帳反映**: Antigravity 経由で `scripts/manage_dogfood_backlog.py` を使い、`docs/dogfood_backlog.jsonl` へ重複なし追記（`append`）および状態更新（`set-status`）を行う。

## 4. ターゲット振り分け規約
- `core`: 後日カスタムループへ投入するハーネス／ドライバ／API の修正対象
- `skill`: 3ノード状態遷移の差分候補（エージェント判断・プロンプト・スキル側）
- `recipe`: 成功パターンの蒸留シード（再現手順レシピ化候補）

## 5. 新規カスタムループ新設条件
- 滞在中に一定件数の `status: "open", target: "core"` レコードが蓄積し、再現性が確認できた段階で新規カスタムループを設計・投入する。

## 6. 安全ガード・禁止事項
- 端末未接続・Tailscale 通信瞬断時は、推測で修復操作を走らせず、まず Read-Only（`adb devices -l` / `/api/health` / `/api/devices`）で切り分ける。
- 台帳・報告 JSON には生パス（`/Users/...`）・平文シリアル（末尾4桁のみ可）・トークン・LAN/外部 IP を絶対に含めない。
- `uhubctl` の電源操作・`adb kill-server`・無断サービス再起動・非接触スコープ（`backend/`, `frontend/`, `tests/`, `.github/`, `README.md` 等）の編集は行わない。

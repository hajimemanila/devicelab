# Dogfooding ＆ トリアージ運用ガイド（`docs/ops/dogfooding-and-triage-guide.md`）

> 公開契約・Stage 1〜4 Exit Criteria は [docs/SPEC.md](../SPEC.md)、端末体制・ヘルス切り分けは [fleet-and-health-runbook.md](fleet-and-health-runbook.md) を正本とします。

## 1. 記録・トリアージの標準フロー
1. **実機収録**: `scripts/dogfood_capture.py` で動画（`recording.mp4`）・操作履歴（`action_history.json`）・メタ（`meta.json`）をローカルバンドルディレクトリへ収録する。トレース入力がある場合は任意の `agent_trace.json` も同ローカルディレクトリへ書き出す。
   - **HTTP API 境界**: `backend/api_server.py` のファイル配信エンドポイント `/api/dogfood/bundles/{bundle_id}/files/{filename}` が配信するのは `recording.mp4`・`meta.json`・`action_history.json` の 3 ファイルのみ（`_DOGFOOD_ALLOWED_FILES`）。`agent_trace.json` は `/files/{filename}` からは配信されず、ローカルディレクトリ保存（および `GET /api/dogfood/bundles/{bundle_id}/bundle-json` 詳細 JSON 内のサニタイズ済み `agent_trace` フィールド）として扱う。
2. **人間目利き（評価スレッド）**: 動画の画面遷移・ログ・最終回答の整合を確認し、不具合や改善点を抽出する。
3. **JSONL 生成（`dogfood-jsonl-emitter`）**: 評価結果を 1 行 1 JSON（ID 形式 `DF-YYYYMMDD-NNN`）へ整形する。
4. **台帳追記・状態更新（任意の未追跡ローカル運用ツール：`scripts/manage_dogfood_backlog.py`）**:
   - ※ `scripts/manage_dogfood_backlog.py` と `docs/dogfood_backlog.jsonl` はリポジトリ管理外の **任意の未追跡ローカル運用ファイル** であり、クリーンなクローンには存在しません（未配置環境では本ステップをスキップしてください）。
   - 検証（存在時のみ実行）: `if [ -f scripts/manage_dogfood_backlog.py ] && [ -f docs/dogfood_backlog.jsonl ]; then python3 scripts/manage_dogfood_backlog.py validate --path docs/dogfood_backlog.jsonl --json; fi`
   - 追記: `python3 scripts/manage_dogfood_backlog.py append --input <file-or-stdin> --json`（重複 ID・不正スキーマ時はアトミック中止）
   - 状態更新: `python3 scripts/manage_dogfood_backlog.py set-status --id <DF-...> --status <open|triaged|resolved|dropped> [--pr-ref <ref>] --json`

## 2. ターゲット振り分け基準
- `core`: ハーネス／ドライバ／API 本体の欠陥・仕様強化（次期カスタムループ投入候補）
- `skill`: 3 ノード状態遷移やエージェント判断・プロンプトの差分候補
- `recipe`: 成功手順の再現レシピ化（蒸留シード）

## 3. 台帳保護・`Stitch_PR_Triage` 判定・昇格ルール
- **マスク規約・生ログ非対象化**: 台帳レコードには生ログ本文・生シリアル（末尾 4 桁超）・ホスト絶対パス（`/Users/...`）・トークン・LAN/Tailscale IP を絶対に含めない（要約・構造化根拠のみ記録する）。
- **台帳保護（ローカル運用環境のみ）**: 任意の未追跡ローカルファイルである `docs/dogfood_backlog.jsonl` を運用している環境では、既存行を手動削除・改変せず、`scripts/manage_dogfood_backlog.py` 経由で更新し、`git add` 対象へ含めないこと。
- **`Stitch_PR_Triage` 判定・昇格**:
  - `INS-05` は滞在中に `list_apps` 誤認・障害が発生したか一括スキーマ変更時のみ昇格（それ以外は `Hold / P3` 据え置き）。
  - 新規カスタム Stitch Loop は `status: "open", target: "core"` レコードが蓄積し再現性が明文化できた段階で非接触スコープを分離して着手し、生成 PR は `Stitch_PR_Triage` で還元する。
  - 参照テンプレート `hermes-pilot-three-node-graph` は凍結・未反映のまま維持する。

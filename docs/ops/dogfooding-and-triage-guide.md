# Dogfooding ＆ トリアージ運用ガイド（`docs/ops/dogfooding-and-triage-guide.md`）

## 1. 記録・トリアージの標準フロー
1. **実機収録**: `scripts/dogfood_capture.py` で動画（`recording.mp4`）・操作履歴（`action_history.json`）・メタ（`meta.json`）・エージェントトレース（`agent_trace.json`）を 1 バンドルへ収録する。
2. **人間目利き（評価スレッド）**: 動画の画面遷移・ログ・最終回答の整合を確認し、不具合や改善点を抽出する。
3. **JSONL 生成（`dogfood-jsonl-emitter`）**: 評価結果を 1 行 1 JSON（ID 形式 `DF-YYYYMMDD-NNN`）へ整形する。
4. **台帳追記・状態更新（`scripts/manage_dogfood_backlog.py`）**:
   - 検証: `python scripts/manage_dogfood_backlog.py validate --path docs/dogfood_backlog.jsonl --json`
   - 追記: `python scripts/manage_dogfood_backlog.py append --input <file-or-stdin> --json`（重複 ID・不正スキーマ時はアトミック中止）
   - 状態更新: `python scripts/manage_dogfood_backlog.py set-status --id <DF-...> --status <open|triaged|resolved|dropped> [--pr-ref <ref>] --json`

## 2. ターゲット振り分け基準
- `core`: ハーネス／ドライバ／API 本体の欠陥・仕様強化（次期カスタムループ投入候補）
- `skill`: 3 ノード状態遷移やエージェント判断・プロンプトの差分候補
- `recipe`: 成功手順の再現レシピ化（蒸留シード）

## 3. 台帳保護・カスタムループ新設条件
- `docs/dogfood_backlog.jsonl` の既存行は手動削除・改変せず、必ず `manage_dogfood_backlog.py` 経由で更新する。
- 新規カスタムループは、滞在中に一定件数の `status: "open", target: "core"` が蓄積し再現性が確認できた段階で設計・投入する（現状は未着手）。
- 参照テンプレート `hermes-pilot-three-node-graph` は凍結・未反映のまま維持する。

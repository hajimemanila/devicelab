# Dogfooding 運用ガイド（滞在補足・導線ポインタ）

> 本書の標準手順・端末体制・台帳規約はすべて以下の SSOT へ統合しました。最新の手順・制約は正本を参照してください。

## 関連 SSOT
- **公開契約・Phase 1〜4 ロードマップ**: [docs/SPEC.md](SPEC.md)
- **記録・トリアージ・台帳運用（正本）**: [docs/ops/dogfooding-and-triage-guide.md](ops/dogfooding-and-triage-guide.md)
- **端末体制・ヘルス切り分け・障害復旧（正本）**: [docs/ops/fleet-and-health-runbook.md](ops/fleet-and-health-runbook.md)
- **Push 前セキュリティゲート**: [docs/ops/release-and-security-checklist.md](ops/release-and-security-checklist.md)

## 滞在期間メモ（2026-12-27〜2027-01-02）
- 対象端末の配分（持ち出し 2 台／留守番 3 台）とヘルス基準（`3` 台）は [fleet-and-health-runbook.md](ops/fleet-and-health-runbook.md) に従う。
- 実測結果の台帳化（`dogfood-jsonl-emitter` → `scripts/manage_dogfood_backlog.py`）とターゲット振り分け（`core` / `skill` / `recipe`）は [dogfooding-and-triage-guide.md](ops/dogfooding-and-triage-guide.md) に従う。
- 滞在中の新規カスタム Stitch Loop 構築・起動は行わず、`status: "open", target: "core"` の蓄積後に帰着後フェーズで設計・投入する。

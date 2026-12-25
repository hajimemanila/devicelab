# DeviceLab 基準仕様（`docs/SPEC.md`）

> 本書は、DeviceLab の全体像・公開契約・安全境界・ロードマップを一般の読者にも理解できる粒度でまとめた基準仕様です（詳細な技術設計正本はルート `SPEC.md`、手順書は `docs/ops/` を参照）。

---

## 1. 目的・対象ユースケース・対応 OS

**DeviceLab** は、AI エージェント（LLM）と手元の実機スマートフォン／タブレット（Android・iOS・iPadOS）の間に入る **ハイブリッド実行ハーネス（操作の安全装置・中継基盤）** です。

- **解決する課題**: 画面スクリーンショットを毎回 AI に読ませて座標タップさせる方式（Raw Computer-Use）は、遅延・トークン消費・誤認識・OTP（ワンタイムパスワード）露出・USB 瞬断に弱い。DeviceLab は「観測の圧縮」「決定論的ツール呼び出し」「機密隔離」「物理接続の自動復旧」の 4 層でこれを吸収します。
- **主なユースケース**:
  1. **ローカル実機コックピット（Web QA / Overview）**: 複数端末の画面を 1 画面で俯瞰し、必要時だけ人間が即座に介入（HITL: Human-in-the-Loop）する。
  2. **AI エージェント向け並列デバイス操作（MCP / Fleet Dispatch）**: 自然言語指示から複数端末を安全に並列制御する。
  3. **実戦ドッグフーディング**: 操作動画（MP4）と構造化アクション履歴・エージェントトレースを 1 パックに記録し、品質改善へ循環させる。
- **対応 OS**:
  - **Android**（ADB / `uiautomator2` / `scrcpy` 経由）
  - **iOS / iPadOS**（WebDriverAgent [WDA] / `pymobiledevice3` 経由）

---

## 2. 公開 MCP ツール契約（32 ツール / 8 タグ）と安全・エラー境界

MCP（Model Context Protocol）サーバーは **32 ツール / 8 タグ**（`core`, `fleet`, `qa`, `hardware`, `notify`, `native`, `vision`, `automation`）を固定維持し、`--include-tags` で用途別に露出を絞り込めます。

- **端末エイリアス解決（`Fleet.resolve_serial`）**:
  - 6 ツール横断で端末名・エイリアス・4 文字以上プレフィックスを一貫解決します。
  - 曖昧一致（`ambiguous_device`）や未発見（`device_not_found`）時は、上限付き候補（`device_candidates`）を返して誤操作を防ぎます。重複割当・ゼロ件ジョブは実行前に拒否されます。
- **エラー分類とリカバリ契約**:
  - Android ADB 呼び出しは `_adb_checked` で統一検証され、iOS WDA 例外は MRO ベースで `DRIVER_WDA_UNAVAILABLE` 等へ構造化分類されます。
  - 失敗応答には `ok: false`・`error_code`・`retryable`・`recovery_hint` を付与し、AI が安全にリトライまたは中断判断できるようにします。
- **機密情報の赤化（マスク）境界**:
  - `DeviceNotFoundError`・`normalize_mcp_result`・`open_app` 失敗辞書・`scripts/dogfood_capture.py` は、生シリアル（末尾 4 桁のみ可）・ホスト絶対パス（`/Users/...`）・Bearer トークン・LAN/Tailscale IP・URL クエリ秘密情報を出力前にマスクします。
  - 変更系 API は起動時 Bearer トークン認証を必須とし、物理電源操作（`DEVICELAB_ALLOW_WRITE`）およびシェル実行（`DEVICELAB_ALLOW_SHELL`）は既定で無効（`0`）です。

---

## 3. 既知の軽微なドリフト・保留項目

- **`list_apps` の `webapk_metadata` 記述差分（低重要度）**:
  - Android 実機では `org.chromium.webapk.*`（Chrome PWA）に対して任意キー `webapk_metadata`（ホスト名等）をベストエフォート付与する実装が入っていますが、`backend/mcp_server.py` のツール説明文（docstring）には未追記です。
- **`INS-05`（Hold / P3）**: 次回評価フェーズまで据え置き。
- **`hermes-pilot-three-node-graph`**: 凍結・参照テンプレート扱い（未反映）。

---

## 4. ロードマップ

```mermaid
flowchart LR
  P1["Phase 1: 硬化完了<br/>PR #197-#200<br/>赤化・エイリアス・WDA分類"]
  P2["Phase 2: 年末年始リモート観測<br/>2026-12-27〜2027-01-02<br/>持ち出し2台＋留守番3台"]
  P3["Phase 3: 帰着後トリアージ<br/>INS-05 再評価<br/>蓄積 JSONL から次ループ設計"]
  P1 --> P2 --> P3
```

1. **完了済み（ベースライン）**: PR #197〜#200（`SUG-NEW-01`〜`04`）によるエラー赤化・`dogfood_capture` 硬化・6 ツール横断エイリアス統一・`_adb_checked` / WDA エラー分類。
2. **進行中（2026-12-27〜2027-01-02）**: 郊外滞在での持ち出し 2 台（Redmi Note 17 Pro Max / Xiaomi Pad mini）による実戦ドッグフーディングと、M4 Mac mini 留守番 3 台（iPhone 12 Pro / M1 iPad / Xiaomi 15）の安定稼働観測。
3. **次フェーズ（帰着後）**: `docs/dogfood_backlog.jsonl` に蓄積した `status: "open", target: "core"` レコードの再現性確認、`INS-05` の再評価、および新規カスタム改善ループの設計・投入。

---

## 5. 関連ドキュメント索引
- 端末体制・ヘルス切り分け: [docs/ops/fleet-and-health-runbook.md](ops/fleet-and-health-runbook.md)
- ドッグフーディング・台帳トリアージ: [docs/ops/dogfooding-and-triage-guide.md](ops/dogfooding-and-triage-guide.md)
- リリース前セキュリティ・push ゲート: [docs/ops/release-and-security-checklist.md](ops/release-and-security-checklist.md)
- 詳細アーキテクチャ・接続リファレンス: [docs/CURRENT_ARCHITECTURE_AND_MCP.md](CURRENT_ARCHITECTURE_AND_MCP.md)

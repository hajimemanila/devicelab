# DESIGN.md — DeviceLab デザインシステム（`.stitch/DESIGN.md` 用）

本ファイルは **DeviceLab** のフロントエンドUIにおける唯一のデザイン基準（Design SSOT）であり、Google Stitch / `stitch-loop` / Antigravity が画面生成・リファクタリングを行う際の必須参照ドキュメントである。

---

## 1. Visual Philosophy & Atmosphere

- **コンセプト**: **Precision Local Engineering Instrument（精密なローカル開発計器）**
- **トーン**: Linear / Vercel Dashboard / Chrome DevTools の延長線上にある、静かで高密度・高コントラストなダークエンジニアリングUI。
- **アンチパターン（厳禁）**:
  - 「フォーンファーム」「ボット量産」「自動化ツール」を想起させる派手なネオン発光、過度なグラデーション、装飾バッジの乱立、マーケティング用ヒーローバナーは禁止。
  - アプリを開いた瞬間（`y = 0`）から即座にライブの検証ワークスペースへ入る。

---

## 2. Color Tokens & Semantic Palette

すべてのコンポーネントは以下のトークンのみを使用し、WCAG 2.2 AA（本文テキスト 4.5:1 以上、および SC 1.4.11 非テキストコントラスト：インタラクティブコントロール境界・アイコン 3.0:1 以上）を保つ。非インタラクティブなカード枠・セパレータには `--border` / `--border-strong` を維持し、操作可能な入力・セレクト・ボタン・セグメントコントロールには専用の `--control-border*` トークンを適用する。

| Role | Token | Hex | Usage |
| :--- | :--- | :--- | :--- |
| **Canvas Background** | `--bg` | `#090d16` | アプリ最背面・モーダルプレビュー背景 |
| **Primary Surface** | `--surface` | `#111827` | 端末カード・比較スロット・インスペクター基調 |
| **Elevated Surface** | `--surface-elevated` | `#161f31` | ヘッダー・モーダルバー・ホバー状態 |
| **Hairline Border** | `--border` | `#1f2b40` | 非インタラクティブなカード枠・テレメトリ枠・内部セパレータ（1px） |
| **Strong Border** | `--border-strong` | `#334155` | 非インタラクティブな強調区切り・ドロワー/モーダル外枠 |
| **Interactive Control Border** | `--control-border` | `#64748b` | ニュートラル操作境界（`.seg-group`, `.control-input`, `.control-select`, `.btn`, `.btn-secondary`, `.btn-ghost`, `.btn-pin`, `.btn-live`, `.lt-shortcut-item`；対 `--surface-elevated` 3.46:1） |
| **Interactive Control Border (Strong)** | `--control-border-strong` | `#94a3b8` | プライマリ／アクティブ操作境界（`.btn-primary`, `.seg-btn.is-active`；対 `--surface-elevated` 6.43:1） |
| **Interactive Border: Info** | `--control-border-info` | `rgba(56, 189, 248, 0.75)` | Info系コントロール枠（`.btn-info`, `.btn-pin.is-pinned`, `.btn-sync-toggle.is-on`, `.audit-filter-chip`；対 `--surface-elevated` 4.95:1） |
| **Interactive Border: Warn / VLM** | `--control-border-warn` | `rgba(167, 139, 250, 0.75)` | Visual QA / 監査バンドルCTA枠（`.btn-accent`；対 `--surface-elevated` 4.01:1） |
| **Interactive Border: Pass / Live** | `--control-border-pass` | `rgba(16, 185, 129, 0.75)` | Live稼働中トグル枠（`.btn-live.is-on`；対 `--surface-elevated` 4.20:1） |
| **Interactive Border: Fail / Danger** | `--control-border-fail` | `rgba(244, 63, 94, 0.85)` | 破壊的操作・VBUSリセット枠（`.btn-danger`；対 `--surface-elevated` 3.54:1） |
| **Primary Text** | `--text` | `#f8fafc` | 端末名・見出し・主要値 |
| **Muted Text** | `--text-muted` | `#94a3b8` | 補助ラベル・タイムスタンプ・メタ情報 |
| **Semantic: PASS** | `--pass` | `#10b981` (`#34d399` text) | 正常・全項目パス・充電制御有効 |
| **Semantic: Visual QA / VLM** | `--warn` | `#a78bfa` (`#c4b5fd` text) | VLM崩れ検知・バウンディングボックス・監査バンドルCTA |
| **Semantic: Console Error / Fail** | `--fail` | `#f43f5e` (`#fb7185` text) | JS例外・4xx/5xx・重大崩れ・VBUSリセット |
| **Semantic: Active / CDP / Info** | `--info` | `#38bdf8` | 選択中端末枠・2pxキーボードフォーカスリング・CDP/WebKit応答・並列稼働中 |

---

## 3. Typography & Numeric Rules

- **Font Families（2系統＋等幅）**:
  - UI / 日本語本文: `'Inter', 'Noto Sans JP', -apple-system, BlinkMacSystemFont, sans-serif`
  - 数値・コード・シリアル・URL・ログ: `'JetBrains Mono', ui-monospace, SFMono-Regular, monospace`
- **Scale & Hierarchy**:
  - Brand Wordmark: `15px` Bold (`-0.015em`)
  - Device Card Title / Section Title: `14px` SemiBold
  - Primary Controls & Body: `12.5px`–`14px` Regular/Medium
  - Telemetry / Logs / Viewport: `11px`–`12px` Mono（必ず `font-variant-numeric: tabular-nums` を適用）
- **禁止**: 装飾的な `ALL CAPS` マイクロキッカーや、意味のない番号プレフィックス（`01 ·` 等）。

---

## 4. Layout Architecture & Core Components

1. **Top Command Bar（単一行・Sticky）**:
   - 左: `DeviceLab` ワードマーク ＋ `Web QA` / `Fleet Dispatch` セグメント切替 ＋ ポート/MCP状態
   - 中央: ルートプリセット `<select>` 付き URL入力 ＋ `全端末リロード` ＋ `Visual QA` ＋ `監査バンドル`
   - 右: `Grid` / `Compare` セグメント切替 ＋ リアルタイムサマリー（`PASS / QA / ERR`）
2. **Fleet Dispatch Bar（`Fleet Dispatch` モード時のみ展開）**:
   - 自然言語タスク入力欄 ＋ プリセット選択 ＋ `並列振り分け実行` ボタン。
3. **Grid View（俯瞰ボード）**:
   - デスクトップ 3列（`xl:grid-cols-3`）、タブレット 2列、モバイル 1列。
   - 各カードは左側に実機プレビュー枠（スマホ縦長 `86×146px`、タブレット横長 `124×94px` でアスペクト比維持）、右側に端末名・ブラウザ/ビューポート・4セル計器（`Web QA`時は `CDP/WebKit`, `Console`, `Layout`, `LCP`；`Fleet`時は割り当てジョブ・実行層・進捗）＋1行ログを配置。
   - VLMが検知した崩れ箇所は、プレビュー枠上に `2px` 枠線＋`QA-01` タグで直接オーバーレイする。
4. **Compare View（横並び実機比較）**:
   - 任意3台の端末を `<select>` で選択し、上部スライダーによる**同期スクロール**で同一URLの描画差を比較。
5. **Bottom Docked Inspector Drawer（折りたたみ可・5タブ）**:
   - `Visual QA` / `Fleet Job` / `Console & Net` / `Live Touch` / `Hardware` の5タブをセグメントコントロールで切替。
   - 泥臭いインフラ項目（`adb reverse`, `ShizukuPlus`, `uhubctl` 80%充電制御, VBUS 3秒リセット）は `Hardware` タブ内に格納し、メイン画面のノイズを抑える。
6. **Audit Bundle Modal（監査バンドル出力）**:
   - 「異常端末のみ / 全端末」「1枚コンタクトシート / 端末別シート」を切替可能。`<canvas>` プレビュー・Markdownプレビュー・JSONプレビューの3タブと、PNG保存・JSON保存・チャット用MDコピー・MCP直送ボタンを装備。

---

## 5. Interaction & Motion Rules

- トランジションは `140ms–180ms cubic-bezier(0.22, 1, 0.36, 1)` で明示プロパティのみ（`transition: all` 禁止）。
- モード切替・フィルタ・タブには独立ボタン群ではなく **Segmented Control（`.seg-group`）** を使用する。
- ブラウザ標準の `alert()` / `confirm()` / `prompt()` は禁止。フィードバックは右上の非ブロッキング Toast またはインページモーダルで行う。
- `@media (prefers-reduced-motion: reduce)` を必ず尊重する。

---

## 6. Design System Notes for Stitch Generation

*(Copy this block directly into `.stitch/next-prompt.md` for every `stitch-loop` iteration.)*

```text
Design System: DeviceLab (Local Real-Device Lab & Fleet Orchestrator)
Aesthetic: Precision dark developer instrument inspired by Linear, Vercel Dashboard, and Chrome DevTools. Zero marketing hero banner; open directly into the live workspace at y=0.
Colors: Canvas #090d16, Surface #111827, Elevated #161f31, Hairline border #1f2b40 (1px for non-interactive cards/dividers), Interactive control borders #64748b (neutral >=3.46:1) and #94a3b8 (primary/active >=6.43:1), Semantic interactive borders rgba(56,189,248,0.75) / rgba(167,139,250,0.75) / rgba(16,185,129,0.75) / rgba(244,63,94,0.85) (>=3.54:1), Text #f8fafc, Muted #94a3b8. Enforce WCAG 2.2 AA (>=4.5:1 text contrast and >=3.0:1 SC 1.4.11 non-text control boundary/icon contrast) with 2px #38bdf8 focus-visible rings. Semantic accents only: Emerald #10b981 (PASS), Violet #a78bfa (Visual QA / VLM bbox / Audit Bundle), Rose #f43f5e (Console Error / VBUS Reset), Sky #38bdf8 (Selected device / CDP active / Fleet running).
Typography: Inter + Noto Sans JP for UI, JetBrains Mono with tabular-nums for viewports, latencies, logs, and status counts. Sentence case everywhere; no decorative uppercase eyebrows or badge clutter.
Layout: Single-line sticky top command bar (Mode switch: Web QA | Fleet Dispatch, URL bar, Reload, Visual QA, Audit Bundle, View switch: Grid | Compare, live summary). Responsive 3-column device card grid handling both portrait phones and landscape tablets cleanly, with live VLM bounding-box overlays. Sticky collapsible bottom Inspector Drawer with 5 segmented tabs (Visual QA, Fleet Job, Console & Net, Live Touch, Hardware). Use connected segmented controls for all mode/filter/tab choices and in-page modals/toasts instead of browser dialogs.
```

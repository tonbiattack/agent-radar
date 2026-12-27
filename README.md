<div align="center">

# agent-radar

**Find opportunities before you even ask.**

ローカルの会話メモ・Markdown/JSONL・GitHub の Issue/PR から、繰り返しの不便、自動化の機会、未解決の課題を根拠付きで発見するローカルファーストのレーダーです。

[![CI](https://github.com/tonbiattack/agent-radar/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/tonbiattack/agent-radar/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![uv](https://img.shields.io/badge/package%20manager-uv-261230)](https://docs.astral.sh/uv/)
[![Ruff](https://img.shields.io/badge/lint-ruff-000000)](https://docs.astral.sh/ruff/)

[特徴](#主な機能) · [クイックスタート](#クイックスタート) · [コマンド](#コマンド) · [設定](#設定) · [ドキュメント](#ドキュメント) · [コントリビュート](#コントリビュート)

</div>

> **Status:** v0.1.0 — early-stage, local-first MVP. CLI、設定、データ形式は変更される可能性があります。

## 概要

agent-radar は、AI を作り直すのではなく、既存の AI エージェントに「次に何をすべきか」を根拠付きで提案するためのツールです。

観測したメモや Issue を SQLite に保存し、ルールベースまたは外部アナライザーで分析します。提案には必ず根拠（観測 ID・locator・引用）が付き、根拠が無効になった提案は自動的に invalidated されます。収集・分析・レビュー・引き継ぎの一連の流れを、既定では外部へ送信せずに実行できます。

> [!NOTE]
> agent-radar は外部 Issue/PR の作成、コードの実行、Slack / Dots / Muse への直接送信を行いません。提案は人間のレビューと明示的な承認を経て、handoff 文書または agent-hub のローカル outbox に渡されます。

## 主な機能

- **ローカルファースト** — 観測と提案は SQLite に保存。外部送信は明示的に有効化した場合だけ行います。
- **根拠付きの提案** — 提案ごとに観測 ID・locator・引用を保持し、根拠の消失時に自動で invalidated にします。
- **増分収集** — ローカルファイルは内容ハッシュ、GitHub は `since` カーソルで差分だけを取得します。
- **複数の分析モード** — 決定的な mock、手動 export/import、DSH headless などの外部アナライザーを選択できます。
- **重複抑制とフィードバック** — 同一・類似提案を統合し、`accepted` / `rejected` / `snoozed` / `resolved` を記録します。
- **Digest と handoff** — 新規提案の日次ダイジェストと、採用済み提案の実装引き継ぎ文書を生成します。
- **OSS 調査** — 公開 GitHub リポジトリを読み取り専用で検索し、README・ライセンス・更新状況を比較した提案を作成します。自動検索は既定で無効です。
- **安全なローカル連携** — Notion / Google Drive の export、ai-context-sync のフォルダ（front matter がない会話も取り込み、生成物・同期ログ・`state.json` を除外）、DSH、agent-hub のローカル outbox に対応します。
- **定期実行とヘルスチェック** — `scan --scheduled` のロックと二重起動防止、`health` / `doctor` での運用状態確認を提供します。

## アーキテクチャ

```mermaid
flowchart LR
    L[ローカルメモ / Markdown / JSONL] --> C[Collectors]
    G[GitHub Issues / PRs] --> C
    O[OSS search] --> DB[(SQLite Observations)]
    C --> DB
    DB --> A[Analyzer / mock / manual / DSH]
    A --> OP[(Opportunities + Evidence)]
    OP --> R[CLI review / Digest]
    OP --> H[Handoff / agent-hub outbox]
```

処理の流れは次のとおりです。

1. **収集** — 許可したローカル root と GitHub リポジトリから観測を取得します。
2. **分析** — mock、手動インポート、DSH などのアナライザーで構造化された提案を得ます。
3. **ランキング** — 重複・類似提案を統合し、根拠とスコアを付けて保存します。
4. **レビューと引き継ぎ** — CLI で確認・フィードバックし、digest・handoff・agent-hub outbox に出力します。

## 必要環境

- Python **3.11 以上**
- [uv](https://docs.astral.sh/uv/)
- Windows または Linux（CI は Ubuntu / Windows、Python 3.11 / 3.13 で検証）
- macOS は Python と uv が利用できれば動作する想定ですが、CI では未検証です

## クイックスタート

```powershell
git clone https://github.com/tonbiattack/agent-radar.git
cd agent-radar
uv sync
uv run agent-radar init
```

`init` で設定ファイルと SQLite データベースを作成します。既定ではすべての収集元が無効なので、設定ファイルを開いて使う収集元だけを有効にしてください。

```toml
[collectors.local]
enabled = true
roots = [{ path = "notes", sensitivity = "normal" }]
```

これで、指定したディレクトリの Markdown / JSONL を収集できます。まずはネットワークや LLM を使わない mock 分析で試すのがおすすめです。

```powershell
# 収集して mock 分析を実行
uv run agent-radar scan --mock

# 提案を一覧・詳細表示
uv run agent-radar list
uv run agent-radar show <opportunity-id>

# 日次ダイジェスト
uv run agent-radar digest

# フィードバック（採用）と実装引き継ぎ
uv run agent-radar feedback <opportunity-id> --decision accepted --reason "実装する"
uv run agent-radar handoff <opportunity-id> --out handoff.md
```

`init` が作成する設定ファイルは、Windows では `%APPDATA%\agent-radar\config.toml`、それ以外では `~/.config/agent-radar/config.toml` です。データベースは Windows では `%LOCALAPPDATA%\agent-radar`、それ以外では `~/.local/share/agent-radar` に置かれます。`--config` と `--data-dir` で上書きできます。

## コマンド

| コマンド | 説明 |
| --- | --- |
| `init` | 設定ファイルとデータベースを作成 |
| `doctor` | 設定・ストレージ・コレクター・運用状態を確認 |
| `health` | 最終成功スキャン、部分失敗、未レビュー件数、次回予定を確認（`--json` で機械可読） |
| `collect` | 観測だけを収集 |
| `analyze` | 分析入力の準備、結果の取り込み、mock 実行 |
| `scan` | 収集・分析・提案保存をまとめて実行（`--scheduled` で非対話定期実行） |
| `digest` | 新規提案のダイジェストを生成 |
| `list` / `show` | 提案の一覧・詳細 |
| `feedback` | `accepted` / `rejected` / `snoozed` / `resolved` を記録 |
| `handoff` | 採用済み提案のローカル引き継ぎ文書を生成 |
| `deliveries` | handoff / digest の配信履歴を表示 |
| `oss-search` | 公開 GitHub リポジトリを検索して OSS 提案を作成 |
| `agent-hub` | レビュー候補と承認済み実行依頼をローカル outbox に書き出す |
| `purge` | 保持期限超過データの削除、または全データ削除 |

すべてのコマンドとオプションは `uv run agent-radar --help`、または各コマンドの `--help` で確認できます。

## 設定

全項目の例は [config.example.toml](config.example.toml) にあります。主な設定は次のとおりです。

```toml
[collectors.local]
enabled = true
roots = [{ path = "notes", sensitivity = "normal" }]
extensions = [".md", ".markdown", ".jsonl"]

[collectors.github]
enabled = true
repos = ["owner/repo"]
token_env = "GITHUB_TOKEN"

[analysis]
lookback_days = 30
min_score = 60.0
max_daily = 3

[analysis.external]
enabled = false
adapter = "dsh"
command = ["dsh"]

[analysis.auto_research]
enabled = false
per_scan_limit = 1
daily_limit = 3
cache_days = 7

[integrations.agent_hub]
enabled = false
contract_version = "1"
# outbox_dir = "outbox/agent-hub"
```

- **許可リスト方式** — `collectors.local.roots` に指定したディレクトリ配下だけを読みます。
- **機微データ** — `sensitivity = "sensitive"` の root は `privacy.allow_sensitive_sources = true` のときだけ読みます。
- **GitHub** — `repos` に列挙したリポジトリだけを読みます。`GITHUB_TOKEN` は読み取り権限だけで十分です。
- **秘密情報** — 秘密情報らしいファイル名、シンボリックリンク、root 外のパスはスキップします。

## 分析モード

### mock（既定・ローカル）

`scan --mock` は決定的なルールベース分析です。ネットワークも LLM も使いません。fixture や日々の確認に利用できます。

### 手動エクスポート / インポート

LLM に渡す入力をファイルに書き出し、返ってきた JSON を検証して取り込みます。

```powershell
uv run agent-radar analyze --prepare --out analysis-input.json
# 任意の LLM に analysis-input.json を渡し、指定スキーマの JSON を受け取る
uv run agent-radar analyze --import result.json
```

`input_id` の不一致、未知の観測 ID、根拠の欠落・改変は拒否されます。取り込みに失敗した場合は scan run が `failed` として記録されます。

### 外部アナライザー（DSH）

`analysis.external.enabled = true` と `command` を設定すると、標準入力へ JSON を渡して標準出力から JSON を受け取るコマンドを実行できます。`adapter = "dsh"` では DSH の headless コマンドを読み取り専用・承認なしの権限で呼び出し、NDJSON の最終イベントから JSON を取り出します。送信前にプレビューを表示し、`scan --external` では確認を求めます。非対話環境では `--yes` が必須です。

```powershell
uv run agent-radar scan --external
uv run agent-radar scan --external --scheduled --yes --json
```

DSH の確認済み CLI 仕様、制限、スケジュール例は [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) を参照してください。

## 外部連携

- **GitHub** — Issue / PR のメタデータを読み取り専用で収集します。設定したリポジトリへの GET のみを行います。
- **DSH** — headless の外部アナライザーとして利用します。受信した提案内のコマンドを実行することはありません。
- **OSS 検索** — 公開 GitHub リポジトリを検索し、比較付きの提案を作成します。`[analysis.auto_research]` で成功スキャン後の自動調査を opt-in できます。
- **Notion / Google Drive / ai-context-sync** — ローカル export や同期済みフォルダを root に追加して取り込みます。公式 API は使いません。
- **agent-hub** — バージョン付き JSON 契約（`agent_radar.agent_hub.v1`）のローカル outbox を生成します。Slack やエージェントへの送信・承認の自動化は行いません。

## プライバシーと安全境界

- 既定ではすべての収集元・外部アナライザー・機微ソースが無効です。使う収集元だけを設定ファイルで明示的に許可します。
- 既定では健康・医療・金融・給与・勤務先を連想させるファイル名も `exclude_globs` で除外します。これは命名ベースの補助であり、完全なデータ分類ではありません。必要に応じて設定で置き換えてください。
- メールアドレス、電話番号、代表的なトークン / 秘密情報パターンは保存前にマスクします。ただし正規表現によるマスクは完全な保証ではありません。機密情報を含むファイルを root に置かないでください。
- 収集元のファイルや GitHub のデータを変更・投稿しません。提案の外部送信、自動投稿、提案内コマンドの実行も行いません。
- 自動 OSS 調査は既定で無効です。有効にした場合も、提案本文やファイルパスではなく、許可された一般語だけを検索クエリとして公開 GitHub API に送ります。日次上限・件数上限・キャッシュ・秘匿化を適用し、Issue/PR の作成や投稿は行いません。
- agent-hub 連携はローカル outbox への書き出しだけを行います。Slack やエージェントへの直接 API 呼び出し、提案内容の自動実行、承認の自動化は行いません。
- mock 分析は LLM ではなく、キーワードに基づく決定的な生成です。提案の品質は実データで評価してください。
- `purge --all` は観測・提案・フィードバック・実行履歴・カーソル・agent-hub outbox の記録を削除します。実行前に `--dry-run` で件数を確認できます。

## 運用

- **定期実行** — `scan --scheduled` はローカルロックで二重起動を防ぎ、部分失敗を記録します。Windows Task Scheduler / WSL cron の例は [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) にあります。
- **ヘルスチェック** — `health` で最終成功スキャン、部分失敗、未レビュー件数、次回予定時刻を確認できます。`--json` は監視やスクリプト向けです。
- **バックアップ** — データは SQLite とローカル outbox に保存されます。機密データを含む可能性があるため、共有前に `purge` や手動での確認を行ってください。

## 開発

```powershell
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

CI は Ubuntu / Windows の Python 3.11 / 3.13 で、lint、format、test を実行します。詳細は [.github/workflows/ci.yml](.github/workflows/ci.yml) を参照してください。

## ドキュメント

| ドキュメント | 内容 |
| --- | --- |
| [docs/SPEC.md](docs/SPEC.md) | プロダクト仕様、スコープ、非ゴール |
| [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) | DSH、OSS 調査、ai-context-sync、agent-hub、定期実行、タスクスケジューラ |
| [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) | 検証結果、未確認事項、オーナー確認が必要な項目 |
| [config.example.toml](config.example.toml) | 設定ファイルの完全な例 |
| [Issues](https://github.com/tonbiattack/agent-radar/issues) | バグ報告、機能提案、実装タスク |

## コントリビュート

コントリビュートを歓迎します。

1. バグや機能提案は [Issues](https://github.com/tonbiattack/agent-radar/issues) で相談してください。
2. 変更は小さな単位で fork / branch し、テストを追加してください。
3. PR を出す前に `uv run ruff check .`、`uv run ruff format --check .`、`uv run pytest` を実行してください。
4. 実データ、秘密情報、個人情報を Issue、PR、テスト、コミットに含めないでください。

日本語・英語のどちらでも Issue / PR を歓迎します。

## ライセンス

MIT License。詳細は [LICENSE](LICENSE) を参照してください。

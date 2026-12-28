# agent-radar

**Find opportunities before you even ask.**

agent-radar は、ローカルの会話メモ・Markdown/JSONL・GitHub の Issue/PR から、繰り返しの不便、自動化の機会、未解決の課題を発掘するローカルファーストの AI 支援ツールです。

AI を作り直すのではなく、既存の AI エージェントに「何をすべきか」を根拠付きで提案するレーダーを目指します。収集・分析・提案・フィードバック・引き継ぎまでを、既定ではネットワーク送信なしで実行できます。

## 特徴

- **ローカルファースト**: 観測と提案は SQLite に保存し、外部送信は明示的に有効化した場合だけ行います。
- **根拠付き**: 提案には観測 ID・locator・引用を保存し、根拠が消えた提案は自動的に invalidated になります。
- **増分収集**: ローカルファイルは内容ハッシュ、GitHub は since カーソルで差分だけを取得します。
- **重複抑制とフィードバック**: 同一・類似提案を統合し、accepted / rejected / snoozed / resolved を記録します。
- **決定的な mock 分析**: LLM/API なしで、fixture から一連の流れを再現できます。
- **読み取り専用の GitHub 連携**: 許可したリポジトリへの GET のみを行い、トークンは環境変数から読みます。
- **DSH 外部アナライザー**: DSH の headless モードを読み取り専用・承認なしの権限で呼び出し、構造化 JSON を受け取ります。
- **定期実行と二重起動防止**: `scan --scheduled` とローカルロックで cron / タスクスケジューラから安全に実行できます。
- **OSS 調査**: 公開 GitHub リポジトリを読み取り専用で検索し、比較付きの提案を作成します。Issue/PR は自動作成しません。
- **オプトインの自動 OSS 調査**: 有効にした場合だけ、成功したスキャンの後に一般化した検索語で公開リポジトリを調べ、上限・キャッシュ・秘匿化を適用します。
- **ローカル export の取り込み**: Notion / Google Drive の export や ai-context-sync のフォルダを、許可した root として取り込めます。
- **ai-context-sync 形式**: front matter とチャット種別を保持し（front matter がない会話も取り込み）、生成された digest/handoff・同期ログ・`state.json` を除外して安全に再取り込みできます。健康・金融・勤務関連のファイル名は既定で除外し、`exclude_globs` で変更できます。
- **運用ヘルスチェック**: `doctor` / `health` で最終成功スキャン、部分失敗、未レビュー件数、次回予定時刻を確認できます。
- **agent-hub 連携**: 承認境界を保ったローカル outbox 兼バージョン付き JSON 契約。Slack やエージェント API へは直接送信しません。

## 必要環境

- Python 3.11 以上
- [uv](https://docs.astral.sh/uv/)

## インストール

```powershell
git clone https://github.com/tonbiattack/agent-radar.git
cd agent-radar
uv sync
```

開発用の依存関係も入れる場合は `uv sync --dev` を使います。

## クイックスタート

```powershell
# 設定ファイルと SQLite データベースを作成
uv run agent-radar init

# 表示された config.toml で collectors.local.enabled = true にし、読み込むローカルディレクトリを明示的に許可する
# 例: roots = [{ path = "notes", sensitivity = "normal" }]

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

`init` は Windows では `%APPDATA%\agent-radar\config.toml`、それ以外では `~/.config/agent-radar/config.toml` に設定を作成します。データベースは Windows では `%LOCALAPPDATA%\agent-radar`、それ以外では `~/.local/share/agent-radar` に置かれます。`--config` と `--data-dir` で上書きできます。

## 設定

`config.example.toml` に全項目の例があります。主な設定は次のとおりです。

```toml
[collectors.local]
enabled = true
roots = [{ path = "notes", sensitivity = "normal" }]
extensions = [".md", ".markdown", ".jsonl"]

[collectors.github]
enabled = true
repos = ["owner/repo"]
token_env = "GITHUB_TOKEN"

[collectors.oss]
api_base_url = "https://api.github.com"

[analysis]
lookback_days = 30
min_score = 60.0
max_daily = 3

[analysis.auto_research]
enabled = false
per_scan_limit = 1
daily_limit = 3
cache_days = 7

[analysis.external]
enabled = true
adapter = "dsh"
command = ["dsh"]

[integrations.agent_hub]
enabled = false
contract_version = "1"
# outbox_dir = "outbox/agent-hub"
```

- ローカルの `roots` は許可リストです。指定したディレクトリ配下だけを読みます。
- `sensitivity = "sensitive"` の root は、`privacy.allow_sensitive_sources = true` のときだけ読みます。
- GitHub は `repos` に列挙したリポジトリだけを読みます。`GITHUB_TOKEN` は読み取り権限だけで十分です。
- 秘密情報らしいファイル名、シンボリックリンク、root 外のパスはスキップします。

## 分析モード

### mock（既定・ローカル）

`scan --mock` は決定的なルールベース分析です。ネットワークも LLM も使いません。fixture や日々の確認に利用できます。

### 手動エクスポート/インポート

LLM に渡す入力をファイルに書き出し、返ってきた JSON を検証して取り込みます。

```powershell
uv run agent-radar analyze --prepare --out analysis-input.json
# 任意の LLM に analysis-input.json を渡し、指定スキーマの JSON を受け取る
uv run agent-radar analyze --import result.json
```

`input_id` の不一致、未知の観測 ID、根拠の欠落・改変は拒否されます。取り込みに失敗した場合は scan run が `failed` として記録されます。

### 外部アナライザー

`analysis.external.enabled = true` と `command` を設定すると、標準入力へ JSON を渡して標準出力から JSON を受け取るコマンドを実行できます。`adapter = "dsh"` では DSH の headless コマンドを読み取り専用・承認なしの権限で呼び出し、NDJSON の最終イベントから JSON を取り出します。送信前にプレビューを表示し、`scan --external` では確認を求めます。非対話環境では `--yes` が必須です。

```powershell
uv run agent-radar scan --external
uv run agent-radar scan --external --scheduled --yes --json
```

DSH の確認済み CLI 仕様、制限、スケジュール例は [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) を参照してください。

## コマンド一覧

| コマンド | 説明 |
| --- | --- |
| `init` | 設定ファイルとデータベースを作成 |
| `doctor` | 設定・ストレージ・コレクター・運用状態を確認 |
| `health` | 最終成功スキャン、部分失敗、未レビュー件数、次回予定を JSON で確認 |
| `collect` | 観測だけを収集 |
| `analyze` | 分析入力の準備、結果の取り込み、mock 実行 |
| `scan` | 収集・分析・提案保存をまとめて実行（`--scheduled` で非対話定期実行） |
| `digest` | 新規提案のダイジェストを生成 |
| `list` / `show` | 提案の一覧・詳細 |
| `feedback` | accepted / rejected / snoozed / resolved を記録 |
| `handoff` | 採用済み提案のローカル引き継ぎ文書を生成 |
| `deliveries` | handoff / digest の配信履歴を表示 |
| `oss-search` | 公開 GitHub リポジトリを検索して OSS 提案を作成 |
| `agent-hub` | レビュー候補と承認済み実行依頼をローカル outbox に書き出す |
| `purge` | 保持期限超過データの削除、または全データ削除 |

## プライバシーと制限

- 既定ではすべての収集元・外部アナライザー・機微ソースが無効です。使う収集元だけを設定ファイルで明示的に許可します。
- メールアドレス、電話番号、代表的なトークン/秘密情報パターンは保存前にマスクします。ただし正規表現によるマスクは完全な保証ではありません。機密情報を含むファイルを root に置かないでください。
- 収集元のファイルや GitHub のデータを変更・投稿しません。提案の外部送信・自動投稿・提案内コマンドの実行も行いません。
- Notion / Google Drive / ai-context-sync はローカル export を root に追加して取り込みます。公式 API、Dots/Muse、通知サービスの連携は未実装または未確認です。詳細は [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) を参照してください。
- 自動 OSS 調査は既定で無効です。有効にした場合も、提案本文やファイルパスではなく、許可された一般語だけを検索クエリとして公開 GitHub API に送ります。日次上限・件数上限・キャッシュ・秘匿化を適用し、Issue/PR の作成や投稿は行いません。
- agent-hub 連携はローカル outbox への書き出しだけを行います。Slack やエージェントへの直接 API 呼び出し、提案内容の自動実行、承認の自動化は行いません。
- mock 分析は LLM ではなく、キーワードに基づく決定的な生成です。提案の品質は実データで評価してください。
- `purge --all` は観測・提案・フィードバック・実行履歴・カーソル・agent-hub outbox の記録を削除します。実行前に `--dry-run` で件数を確認できます。

## 開発

```powershell
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

仕様は [docs/SPEC.md](docs/SPEC.md)、外部連携は [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)、検証結果と未確認事項は [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md)、実装タスクは [Issues](https://github.com/tonbiattack/agent-radar/issues) を参照してください。

## ライセンス

MIT License。詳細は [LICENSE](LICENSE) を参照してください。

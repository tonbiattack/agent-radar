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

[analysis]
lookback_days = 30
min_score = 60.0
max_daily = 3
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

`analysis.external.enabled = true` と `command` を設定すると、標準入力へ JSON を渡して標準出力から JSON を受け取るコマンドを実行できます。送信前にプレビューを表示し、`scan --external` では確認を求めます。非対話環境では `--yes` が必須です。

## コマンド一覧

| コマンド | 説明 |
| --- | --- |
| `init` | 設定ファイルとデータベースを作成 |
| `doctor` | 設定・ストレージ・コレクターの前提を確認 |
| `collect` | 観測だけを収集 |
| `analyze` | 分析入力の準備、結果の取り込み、mock 実行 |
| `scan` | 収集・分析・提案保存をまとめて実行 |
| `digest` | 新規提案のダイジェストを生成 |
| `list` / `show` | 提案の一覧・詳細 |
| `feedback` | accepted / rejected / snoozed / resolved を記録 |
| `handoff` | 採用済み提案のローカル引き継ぎ文書を生成 |
| `purge` | 保持期限超過データの削除、または全データ削除 |

## プライバシーと制限

- 既定ではすべての収集元・外部アナライザー・機微ソースが無効です。使う収集元だけを設定ファイルで明示的に許可します。
- メールアドレス、電話番号、代表的なトークン/秘密情報パターンは保存前にマスクします。ただし正規表現によるマスクは完全な保証ではありません。機密情報を含むファイルを root に置かないでください。
- 収集元のファイルや GitHub のデータを変更・投稿しません。提案の外部送信・自動投稿も行いません。
- mock 分析は LLM ではなく、キーワードに基づく決定的な生成です。提案の品質は実データで評価してください。
- `purge --all` は観測・提案・フィードバック・実行履歴・カーソルを削除します。実行前に `--dry-run` で件数を確認できます。

## 開発

```powershell
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

仕様は [docs/SPEC.md](docs/SPEC.md)、実装タスクは [Issues](https://github.com/tonbiattack/agent-radar/issues) を参照してください。

## ライセンス

MIT License。詳細は [LICENSE](LICENSE) を参照してください。

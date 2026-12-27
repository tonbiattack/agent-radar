# Integrations

agent-radar の連携は、ローカルで完結する操作を既定にし、外部への送信・投稿・実行を伴う経路は明示的な設定と承認を必要とします。

## DSH 外部アナライザー

`analysis.external.adapter = "dsh"` を指定すると、DSH の headless コマンドを外部アナライザーとして使えます。

確認した DSH CLI（`dsh 0.2.2-rc.5`）では、次の形で NDJSON のイベント列を標準出力へ返します。

```text
dsh --profile headless --json --permission-mode read-only --approval-policy never -
```

agent-radar はこのコマンドを空の一時ディレクトリで起動し、分析入力 JSON を標準入力へ渡します。DSH が最後に返す `final` イベントの `text` から JSON オブジェクトを取り出し、通常の分析結果検証を通してから保存します。

設定例:

```toml
[analysis.external]
enabled = true
adapter = "dsh"
command = ["dsh"]
timeout_seconds = 600
max_output_bytes = 2000000
env_passthrough = []
```

- `--permission-mode read-only` と `--approval-policy never` を固定で使い、プロンプト内の未信頼データがツール実行や外部送信を要求しても従わないよう指示しています。
- Windows で `command = ["dsh"]` の実体が `.cmd` / `.bat` の場合、agent-radar は `cmd.exe /d /c` 経由で起動します。`.ps1` の場合は `pwsh` または `powershell` の `-File` で起動します。いずれもシェル文字列を組み立てず、設定済みの引数リストだけを渡します。
- DSH の起動環境にはモデルプロバイダーの認証情報が必要です。認証情報は agent-radar の設定ファイルへ書かず、DSH が通常使う環境変数や DSH の設定で管理してください。子プロセスには既定では `PATH` など最小限の環境変数だけを渡します。認証情報を環境変数で渡す場合は、その変数名を `analysis.external.env_passthrough` に明示してください（例: `env_passthrough = ["DEEPSEEK_API_KEY"]`）。設定ファイルに値そのものは書きません。
- 分析入力には、収集元の本文と候補が未信頼データとして含まれます。送信前に `scan --external` がプレビューを表示し、確認なしでは送信しません。スケジュール実行で送る場合は `--scheduled --yes` を明示します。
- 実モデルを使ったエンドツーエンドの品質確認は、このリポジトリのテストでは行っていません。テストはモックした CLI 出力で、成功・不完全ターン・不正 NDJSON・非ゼロ終了・最終イベント欠落・非 JSON 応答・出力上限を検証します。DSH のバージョンアップで CLI 仕様が変わった場合は、`src/agent_radar/analysis/external.py` と本ドキュメントを更新してください。

外部 CLI が利用できない場合も、手動 exchange は常に使えます。

```powershell
uv run agent-radar analyze --prepare --out analysis-input.json
# 任意のAIに analysis-input.json を渡し、スキーマに沿った JSON を受け取る
uv run agent-radar analyze --import result.json
```

## 定期スキャン

`scan --scheduled` は対話プロンプトを出さずに実行するモードです。`--mock` ならローカルだけで完結し、`--external` なら `--yes` も必要です。

```powershell
uv run agent-radar scan --mock --scheduled --json
uv run agent-radar scan --external --scheduled --yes --json
```

- 同時実行はデータディレクトリの `agent-radar.lock` で抑止します。ロック中に開始した実行は終了コード 3 で終わります。
- ロックファイルが `general.lock_ttl_seconds`（既定 43200 秒）より古い場合は、前回の異常終了とみなして置き換えます。TTL は実行時間より十分長く設定してください。
- 終了コードは、成功 0、分析失敗 1、一部収集元の失敗 2（`--scheduled`）、ロック競合 3 です。部分失敗でも成功した収集元のデータとカーソルは保存されるため、次回は増分から再開できます。
- 通知サービスへの送信は実装していません。失敗時に外部へ通知したい場合は、OS のタスクスケジューラ側で終了コードを監視してください。

Windows のタスクスケジューラ登録例（パスと Python 環境は環境に合わせて変更）:

```powershell
$action = New-ScheduledTaskAction -Execute "uv" `
  -Argument "run agent-radar scan --mock --scheduled --json" `
  -WorkingDirectory "C:\apps\agent-radar"
$trigger = New-ScheduledTaskTrigger -Daily -At "08:00"
Register-ScheduledTask -TaskName "agent-radar-daily" -Action $action -Trigger $trigger
```

Linux/WSL の cron 例:

```cron
0 8 * * * cd /path/to/agent-radar && /path/to/uv run agent-radar scan --mock --scheduled --json >> /path/to/agent-radar-scan.log 2>&1
```

## OSS の公開情報調査

`oss-search` は公開 GitHub リポジトリを読み取り専用の GET で検索し、README と未解決 Issue を確認して、比較表付きの提案を作ります。

```powershell
uv run agent-radar oss-search "csv export 自動化" --limit 5
uv run agent-radar oss-search --opportunity <opportunity-id> --json
```

- GitHub の Issue/PR 作成、スター、フォロー、コード実行は行いません。
- 認証が必要な場合は `collectors.oss.token_env` が指す環境変数を読みます。公開検索だけなら未認証でも動作します。
- 検索 API のレート制限や一時的な 5xx は、設定した上限内で待機・再試行します。候補の `verification_errors` はレポートに残します。
- 検索結果の README 抜粋や Issue タイトルも、保存前に agent-radar の秘匿化を通します。

## Notion・Google Drive・ai-context-sync の取り込み

公式 API 連携は実装していません。既存のローカル export / 同期先のフォルダを、ローカルファイル取り込みの許可リストへ追加する方式です。

```toml
[collectors.local]
enabled = true
roots = [
  { path = "C:/Users/me/notion-export", sensitivity = "normal" },
  { path = "C:/Users/me/Google Drive/export", sensitivity = "sensitive" },
  { path = "C:/Users/me/AI-Context", sensitivity = "sensitive" },
]
extensions = [".md", ".markdown", ".jsonl"]
```

- 読み取れる形式は UTF-8 の Markdown（`.md`, `.markdown`）と JSONL です。Notion の Markdown export のうち `.md` ページはそのまま取り込めます。Notion のデータベース CSV は未対応です。ai-context-sync の Markdown はそのまま取り込めます。Google Drive は `.md` / `.jsonl` へ export したフォルダを指定してください。バイナリ docx などは読みません。
- `sensitivity = "sensitive"` の root は `privacy.allow_sensitive_sources = true` にしない限り丸ごとスキップされます。
- 明示した root の外、シンボリックリンク、秘密情報らしいファイル名は読みません。内容は内容ハッシュで差分検出し、再実行しても同じ observation を重複登録しません。ファイルが変わった場合は古い observation を無効化して置き換えます。
- 根拠は `source_id`、`source_uri`、`metadata.root`、`metadata.path`、行番号・セクション、`locator` から元ファイルへ辿れます。
- Notion/Google Drive の OAuth、公式 API のスキーマ、ネットワーク同期は未検証のため実装していません。必要になった時点で API の可用性と認可要件を確認してから追加します。

## 引き継ぎと配信履歴

- `handoff <opportunity-id>` は accepted な提案からローカル Markdown を生成します。常に利用でき、外部サービスへの送信は行いません。
- `digest` と `handoff` の記録は `exports` テーブルに保存され、`deliveries` で一覧できます。

```powershell
uv run agent-radar deliveries --json
uv run agent-radar deliveries --channel handoff
```

- Dots と Muse の公式で公開された連携方法は、このリポジトリでは確認できていません。非公開 API、認証回避、ブラウザ自動操作には依存しません。現時点の引き継ぎは Markdown/JSON の手動 handoff です。
- 通知サービスへの送信は実装していません。追加する場合も、送信先と内容の明示承認、機微情報の除外、idempotency、失敗時の再送、配信履歴の記録を必須にします。
- agent-radar は提案を保存・表示するだけで、提案に含まれるコマンドやタスクを自動実行しません。

## 実装状況

| 連携 | 状態 |
| --- | --- |
| ローカル Markdown / JSONL | 実装済み |
| 公開 GitHub の読み取り収集 | 実装済み |
| 公開 GitHub リポジトリ検索（OSS discovery） | 実装済み |
| DSH headless 外部アナライザー | 実装済み（モック CLI で検証、実モデル E2E は未検証） |
| 定期実行の排他ロック | 実装済み |
| Notion export / Google Drive export / ai-context-sync フォルダ | ローカル root として取り込み可能 |
| Notion API / Google Drive API | 未実装・未検証 |
| Dots / Muse | 未確認・未実装 |
| 通知サービスへの外部送信 | 未実装 |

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
- 2026-12-28 に DSH 0.2.2-rc.5 の headless profile、読み取り専用・承認なしの設定で実モデル E2E を確認しました。検証では OpenKodo の `deepseek-v4.1-flash-1214` を一時的な `--patch` で有効にし、認証情報は DSH 側の credential store（`OPENKODO_API_KEY` 参照）に置きました。API キーの値は agent-radar の設定・リポジトリ・テストに保存していません。結果は合成 fixture の `scan --external` で提案 1 件を保存し、`list` / `show` / `digest` / `feedback` / `handoff` まで人間承認を挟んで確認しています。
- 通常の CLI 動作では、DSH headless の既定権限が保存済み credential store を読まない場合があります。その場合は DSH の公式な設定方法で credentials/authorization と認証情報を有効にしてください。agent-radar はモデル名や API キーを推測しません。
- CI とリポジトリのテストはモックした CLI 出力で、成功・不完全ターン・不正 NDJSON・非ゼロ終了・最終イベント欠落・非 JSON 応答・timeout・出力上限を検証します。実モデルの E2E はローカル acceptance のみで、DSH のバージョンアップで CLI 仕様が変わった場合は `src/agent_radar/analysis/external.py` と本ドキュメントを更新してください。
- 入力には明示的な出力スキーマと根拠ルールを含めます。DSH が返した JSON は、実行後に `validate_result_data` のスキーマ・evidence・重複ルールを通らない限り保存しません。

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
- `general.schedule_daily_at` に `HH:MM` を設定すると、`doctor` / `health` がそのタイムゾーンでの次回予定時刻を表示します。実際の起動は OS のスケジューラが行います。
- `health` はデータディレクトリに書き込めない場合、または直近のスキャンが部分失敗した場合に終了コード 1 を返します。`--json` で機械可読な結果を出せます。失敗時もローカルの履歴だけを使い、追加の外部通知は送りません。
- 通知サービスへの送信は実装していません。失敗時に外部へ通知したい場合は、OS のタスクスケジューラ側で終了コードを監視してください。

Windows のタスクスケジューラ登録例（パスと Python 環境は環境に合わせて変更）:

```powershell
$action = New-ScheduledTaskAction -Execute "uv" `
  -Argument "run agent-radar scan --mock --scheduled --json" `
  -WorkingDirectory "C:\apps\agent-radar"
$trigger = New-ScheduledTaskTrigger -Daily -At "08:00"
Register-ScheduledTask -TaskName "agent-radar-daily" -Action $action -Trigger $trigger
```

- 登録したタスクは `Get-ScheduledTask -TaskName "agent-radar-daily"` と
  `Get-ScheduledTaskInfo -TaskName "agent-radar-daily"` で状態・最終結果・次回予定を確認できます。
- 停止・削除は次のとおりです。検証用タスクは 3 回実行した後に削除しました。

```powershell
Disable-ScheduledTask -TaskName "agent-radar-daily"
Unregister-ScheduledTask -TaskName "agent-radar-daily" -Confirm:$false
```

- 2026-12-28 の acceptance では、一時的な Python 3.13 venv の `agent-radar.exe` を実行ファイルにして `--config ... scan --mock --scheduled --json` を登録し、3 回連続で `LastTaskResult = 0` を確認しました。検証後は上記でタスクを削除し、`agent-radar-daily` は残していません。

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

## 自動 OSS 調査（オプトイン）

`[analysis.auto_research] enabled = true` の場合に限り、成功したスキャンの後に 1 回だけ OSS 調査を実行します。既定では無効です。

- 調査対象は、新規状態・有効な根拠・許可されたカテゴリの提案から選びます。OSS 調査そのものの結果を次の調査元にはしません。
- 公開検索へ送るのは、カテゴリに応じた一般語と許可リストの一般語（例: `python`, `自動化`, `手作業`）だけです。タイトルに URL・パス・メールアドレスなどが含まれる場合は検索しません。提案本文やファイル内容は送りません。
- 1 スキャンあたり `per_scan_limit`、1 日あたり `daily_limit`、同一クエリと同一調査元は `cache_days` の間キャッシュします。上限に達した場合は調査せず、理由を実行結果に残します。
- 調査結果は通常の提案として保存され、元の提案との関連を rationale に記録します。Issue/PR の作成、投稿、コマンド実行は行いません。
- 失敗しても元のスキャンの収集・分析結果は保持し、失敗理由を `source_status.auto_research` に記録します。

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
- `sensitivity = "sensitive"` の root は `privacy.allow_sensitive_sources = true` にしない限り丸ごとスキップされます。既定では健康・医療・金融・給与・勤務先などを連想させるファイル名も `exclude_globs` で除外します。この判定は名前ベースの補助であり、完全なデータ分類ではありません。自分の命名規則に合わせて `exclude_globs` を置き換えてください（既定を無効にする場合は `exclude_globs = []`）。
- ai-context-sync の root では `conversations/` と `AGENTS.md` を入口にします。Markdown に front matter（`title`, `source`, `doc_id`, `format`, `drive_modified`, `occurred_at` など）があれば observation のメタデータへ取り込み、ない場合も通常の Markdown として読みます。`source_uri` に元ファイルの相対パスとアンカーを残します。実フォルダの出力形式が front matter を持たない場合や `state.json` が root にない場合も取り込めるよう、`state.json` を必須の検出条件にしていません。
- ファイル形式が `markdown` 以外、同期状態を表す `state.json`、`logs/`、生成された `digest` / `handoff` は読みません。`skip_generated_files = true` で agent-radar が生成したファイルも除外します。
- 同じチャット内容が ChatGPT / Muse / DSH など複数の会話フォルダに存在する場合は、重複 observation として `doctor` / `health` に件数を表示します。analysis 側でも同じ本文・根拠が重複提案にならないよう、observation 内容の重複を判定します。削除・改変されたファイルは内容ハッシュで検出し、次回の取り込みで古い observation を無効化します。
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

## agent-hub 連携

`[integrations.agent_hub] enabled = true` の場合、`agent-hub` コマンドがレビュー可能な JSON をローカル outbox に書き出します。agent-hub の公開 README には受信用の HTTP API が記載されていないため、現時点では共有ファイル渡しを正式な境界にしています。Slack やエージェントへの送信は agent-hub 側の承認フローで行います。

```powershell
uv run agent-radar agent-hub
uv run agent-radar agent-hub --json
```

- `review_candidate`: 新規提案をレビュー候補として出す。`owner_approved_in_radar = false`、`requires_agent_hub_approval = true`、`execution_request = null`。
- `execution_request`: accepted の提案だけを出す。agent-radar 側で accepted のフィードバック記録があることを必須にし、`owner_approved_in_radar = true`、`requires_agent_hub_approval = true` としても、agent-hub 側の承認を省略しません。
- 各項目には `contract = "agent_radar.agent_hub.v1"`、`contract_version`、`item_id`、`idempotency_key`、`content_hash`、根拠 observation が入ります。未対応の契約バージョン、根拠が無効な提案、承認を偽装した項目は拒否されます。
- outbox は `{item_id}.json` で原子的に書き込み、同じ内容の項目は再書き込みしません。`max_items` で件数を制限し、`include_review_candidates` / `include_execution_requests` で種類を絞れます。
- agent-hub の承認・実行・監査ログ・Slack 送信は agent-radar の責務外です。agent-radar はタスクを実行せず、Slack へ直接送信しません。
- agent-hub 側へ必要な対応（将来の受信機能を作る場合）: outbox の JSON を取り込み、`idempotency_key` で重複排除し、`review_candidate` と `execution_request` を区別し、`requires_agent_hub_approval = true` の項目は必ず Hub のオーナー承認を通し、Radar の accepted を Hub の実行承認として扱わない。未対応バージョンは拒否し、取り込み結果を監査ログに残す。

## 実装状況

| 連携 | 状態 |
| --- | --- |
| ローカル Markdown / JSONL | 実装済み |
| 公開 GitHub の読み取り収集 | 実装済み |
| 公開 GitHub リポジトリ検索（OSS discovery） | 実装済み |
| 自動 OSS 調査（オプトイン） | 実装済み（モック検索で検証、実 API の継続運用は未検証） |
| DSH headless 外部アナライザー | 実装済み（モック CLI で CI 検証、実 DSH 0.2.2-rc.5 / OpenKodo モデルで acceptance 確認済み） |
| 定期実行の排他ロック・ヘルスチェック | 実装済み（Windows タスクスケジューラで実登録・3 回実行を確認、検証後削除） |
| ai-context-sync 形式の取り込み | 実装済み（fixture と実フォルダのローカル trial で確認。5 件の判定はオーナーが AI 推奨に委任し全件却下） |
| Notion export / Google Drive export / ai-context-sync フォルダ | ローカル root として取り込み可能 |
| agent-hub ローカル outbox 契約 | 実装済み（契約テストあり、実 agent-hub との結合は未実施） |
| Notion API / Google Drive API | 未実装・未検証 |
| Dots / Muse | 未確認・未実装 |
| 通知サービスへの外部送信 | 未実装 |
| Slack への直接送信 / エージェント API 呼び出し | 未実装（agent-hub 側の責務） |

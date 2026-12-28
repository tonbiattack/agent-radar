# Acceptance coverage

最終更新: 2026-12-28。イシュー #16〜#20 の実装完了条件に対する検証の記録です。実在の認証情報・個人データ・外部サービスへの送信を伴う確認は、オーナーの許可とデータが揃うまで実施しません。

## 自動検証

```powershell
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

- `ruff check` / `ruff format --check` は成功。`uv run pytest -q` は 87 件中 86 件成功、Windows のシンボリックリンク 1 件をスキップ。
- CI（Ubuntu / Windows × Python 3.11 / 3.13）でも同じチェックを実行します。
- 単体・結合テストは、成功・部分失敗・再実行・idempotency・秘匿化・承認境界を対象にしています。

## 実環境での確認（2026-12-28）

### #16 実 DSH / 実モデル E2E

- 確認した DSH: `0.2.2-rc.5`、`headless` profile、`--permission-mode read-only --approval-policy never`。
- 確認したモデル経路: OpenKodo の `deepseek-v4.1-flash-1214`。検証時だけ DSH の一時的な `--patch` で provider と credentials/authorization を有効にし、API キーは DSH の credential store に置いた。キーの値は agent-radar の設定、リポジトリ、ログに保存していない。
- 合成 fixture に対して `scan --external --scheduled --yes` を実行し、終了コード 0、観測 2 件、提案 1 件の保存を確認した。その後 `list` / `show` / `digest` / `feedback` / `handoff` をローカルで実行し、人間の承認記録なしに実行依頼が作られないことを確認した。
- 実環境の失敗経路:
  - DSH の認証情報なし: `scan --external` は終了コード 1、`MISSING_CREDENTIAL` を表示。`health` も終了コード 1。
  - GitHub のネットワーク到達不能: `scan` は終了コード 2、収集元の接続エラーを保存。`health` は終了コード 1。
  - 手動 exchange: `analyze --prepare` の結果を `analyze --import` で取り込み、提案を作成できることを確認。
- timeout・不正 NDJSON・非 JSON 応答・出力上限・Windows の `.cmd` / `.ps1` 起動は自動テストで確認しています。CI では実モデルを呼びません。

### #18 運用・定期実行

- Windows のタスクスケジューラに検証用の `agent-radar-daily` を登録し、一時 Python 3.13 venv の `agent-radar.exe` から `--config ... scan --mock --scheduled --json` を実行した。
- 3 回連続で `LastTaskResult = 0` を確認し、その後、検証用タスクは削除済み。
- `scan --scheduled` のロック、部分失敗の終了コード、再実行時の再開、`doctor` / `health`、次回予定時刻は自動テストで確認しています。
- 失敗時も状態を残し、追加の外部通知は送りません。通知を追加する場合は明示的な設定と承認を必要とします。

### #17 ai-context-sync 実データ

- 実フォルダには `conversations/{chatgpt,dsh,muse}` と `AGENTS.md` があり、Markdown は front matter を持たない会話もありました。`state.json` は出力ルートにありませんでした。agent-radar は front matter がない Markdown も取り込み、`conversations/` と `AGENTS.md` を検出の入口にしています。
- 許可した非機密の技術メモ 10 件を隔離した root にコピーしてローカル mock 分析を実行した（外部送信なし）。1 回目は観測 47 件・提案 5 件、2 回目は観測 0 件・新規提案 0 件で idempotency を確認した。
- 実フォルダを直接変更・コミットせず、trial の会話本文もリポジトリに保存していません。
- 既定の除外: `health` / `medical` / `finance` / `bank` / `tax` / `salary` / `payroll` / `invoice` / `insurance` / `garmin` と、健康・医療・金融・給与・勤務先を連想させる日本語ファイル名。`exclude_globs` で置き換え可能。
- 人手評価（5 件）: 2026-12-28、オーナーは 5 件の判定を AI の推奨に委任（回答「おすすめで」）。AI 推奨は全 5 件却下だった。
  - 原因: 提案タイトルの主題が日本語のトークン断片（「ァイル」など）、ファイル名、関数名、日付になっていた。具体的な課題・手順・変更対象が文章として説明されていない。
  - 原因: mock 分析の固定テンプレートが、根拠の件数を優先して文面を組み立てていた。根拠の質と提案の具体性を十分に評価できていない。
  - 重複: 同じ内容が複数の会話フォルダに存在する場合は、取り込み時の重複 observation 表示と分析時の内容重複判定で抑止するようにした。
- 実データを外部モデルへ送っていない。送る場合は別途オーナーの明示許可が必要。

## イシュー別の確認

| Issue | ローカルで確認したこと | 未確認・オーナー確認が必要なこと |
| --- | --- | --- |
| #16 実 DSH / モデル E2E | 実 DSH 0.2.2-rc.5 / 実モデルで合成 fixture の E2E と失敗経路を確認。CI はモック CLI で timeout / 不正出力 / 上限 / Windows 起動を確認。 | 本番運用での品質・コスト・遅延の評価。 |
| #17 ai-context-sync 実データ | 実フォルダの形式確認、非機密 10 件の隔離 trial、front matter なし・`state.json` なし・生成物除外・重複/更新/削除の fixture、既定の機微ファイル名除外を確認。5 件の判定はオーナーが AI 推奨に委任し、全件却下（汎用・トークン断片・固定テンプレートが原因）。 | 実データでの継続的な提案品質の評価。実データを外部モデルへ送る場合は明示許可が必要。 |
| #18 運用・定期実行 | `scan --scheduled` のロック、部分失敗、再実行、`doctor` / `health`、次回予定、Windows タスクスケジューラでの実登録と 3 回連続実行を確認。検証用タスクは削除済み。 | 本番の運用タスクを常駐させるかの判断。 |
| #19 自動 OSS 調査 | 既定で無効、一般語のみのクエリ、URL・パス・メールの除外、カテゴリ・件数上限、日次上限、キャッシュを fake search で確認。実 GitHub Search API で 3 リポジトリの README・Issue・ライセンス Compare を確認。 | 実データでの提案品質と継続運用の評価。Issue/PR は作成していない。 |
| #20 agent-hub 連携 | 版付き JSON 契約、レビュー候補と実行依頼の境界、accepted の承認記録必須、`requires_agent_hub_approval` の保持、idempotency、outbox の原子書き込み、秘匿化をテスト。 | 実 agent-hub / Slack / エージェントとの結合。agent-hub に公開受信 API が確認できないため、ローカル outbox 渡しのみを実装。 |

## 意図的に自動化していないこと

- 提案内のコマンド・タスクの実行。
- Issue / PR の作成、コメント投稿、Slack への直接送信。
- 承認の自動化、認証情報の設定ファイルへの保存。
- 個人データ・機密データのテスト fixture への投入。
- 本番用の常駐タスクや通知の登録。

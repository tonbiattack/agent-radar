# Acceptance coverage

最終更新: 2026-12-27。イシュー #16〜#20 の実装完了条件に対するローカル検証の記録です。実在の認証情報・個人データ・外部サービスへの送信を伴う確認は、オーナーの許可とデータが揃うまで実施しません。

## 自動検証

```powershell
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

- `ruff check` / `ruff format --check` は成功。`uv run pytest -q` は 83 件中 82 件成功、Windows のシンボリックリンク 1 件をスキップ。
- 単体・結合テストは、成功・部分失敗・再実行・idempotency・秘匿化・承認境界を対象にしています。
- 社内・個人の実データ、実モデル、実 Slack、実タスクスケジューラはテストに含めません。

## イシュー別の確認

| Issue | ローカルで確認したこと | 未確認・オーナー確認が必要なこと |
| --- | --- | --- |
| #16 実 DSH / モデル E2E | 実サブプロセスで fake DSH を起動し、`scan --external --yes --json` が提案を保存する E2E を確認。成功、timeout、不正 NDJSON、非ゼロ終了、最終イベント欠落、非 JSON 応答、出力上限、Windows の `.cmd` / `.ps1` 起動をテスト。 | 実モデルでの品質・コスト・遅延、認証情報の扱い。実モデル E2E は未実施。 |
| #17 ai-context-sync 実データ | ai-context-sync の front matter、チャット種別、生成物・同期ログ・`state.json` の除外、同一内容の重複検出、更新・削除の idempotency を fixture で確認。 | オーナーの実 AI-Context フォルダでの人手評価。実データは使用していない。 |
| #18 運用・定期実行 | `scan --scheduled` のロック、部分失敗の終了コード、再実行時の再開、`doctor` / `health`、次回予定時刻をテスト。ローカルの一時データディレクトリで `scan --mock --scheduled --json` を 3 回連続実行し、すべて終了コード 0（1 回目で提案 1 件、2・3 回目は増分 0 件）を確認。Windows / WSL のタスクスケジューラ例を docs に記載。 | この端末のタスクスケジューラへの実登録。ネットワーク障害・認証切れの実環境復旧。 |
| #19 自動 OSS 調査 | 既定で無効、一般語のみのクエリ、URL・パス・メールの除外、カテゴリ・件数上限、日次上限、クエリ／調査元キャッシュを fake search で確認。Issue/PR 作成や投稿は行わない。さらに実 GitHub Search API に対して `oss-search "notion to markdown" --limit 3 --json` を実行し、3 リポジトリの README・Issue・ライセンス Compare と提案 1 件の保存を確認した。Windows の cp932 コンソールでも JSON 出力が失敗しないよう修正済み。 | 実データでの提案品質と継続運用の評価。実 Issue/PR は作成していない。 |
| #20 agent-hub 連携 | 版付き JSON 契約、レビュー候補と実行依頼の境界、accepted の承認記録必須、`requires_agent_hub_approval` の保持、idempotency、outbox の原子書き込み、秘匿化をテスト。 | 実 agent-hub / Slack / エージェントとの結合。agent-hub に公開受信 API が確認できないため、ローカル outbox 渡しのみを実装。 |

## 意図的に自動化していないこと

- 提案内のコマンド・タスクの実行。
- Issue / PR の作成、コメント投稿、Slack への直接送信。
- 承認の自動化、認証情報の設定ファイルへの保存。
- 個人データ・機密データのテスト fixture への投入。
- OS のタスクスケジューラへの実登録。

# agent-radar — Product & Technical Specification

Status: initial design / v0.1 MVP  
Language: Japanese documentation; CLI and schema identifiers in English

## 1. 概要

agent-radar は、ユーザーが明示的に依頼する前に、許可された情報源の変化や過去の記録を横断して、潜在的な課題・改善機会・未完了事項を発見するローカルファーストの AI 支援ツールである。

AIエージェントそのものを再実装するのではなく、既存の DSH、Muse、Dots などへ有用な文脈と行動提案を渡す前段の「レーダー」を目指す。個人の不便を解消するツール・OSS 貢献・自動化の発掘を最優先とする。

### ユースケース（例はすべて架空）
- 複数の会話で同じ操作の不満を発見し、既存 OSS 調査または小さな自動化を提案。
- 過去のメモにある未解決課題と GitHub の未対応 Issue を関連付け、次の一手を提案。
- 複数リポジトリで似た機能を実装していることを検知し、重複解消を提案。
- 採用されなかった提案の再通知を抑制し、ユーザーの関心を学習する。

### 非目標（MVP）
- 汎用チャットエージェント、常時監視の一括導入、PC の画面やキー入力の監視。
- Dots/Muse の非公開 API や UI 自動操作に依存すること。
- 外部サービスへの自動投稿、Issue 作成、PR 作成、コード実行、データ削除。
- 全個人データを外部 LLM に無制限送信すること。
- 組織アカウントや勤務先の機密データの取り込み。

## 2. スコープと優先順位

| 優先度 | 機能 |
|---|---|
| P0 | CLI、SQLite、ローカル Markdown/JSONL 取り込み、GitHub 読み取り、根拠付き提案、重複抑制、フィードバック、レビュー用出力、テスト |
| P1 | DSH 等の実行アダプター、定期実行、OSS 発掘、Notion/Drive の許可済み読み取り（まずローカル同期データを推奨） |
| P2 | Dots/Muse 等との検証済み連携、通知、ローカル UI、追加の生活データソース |

P0 はネットワークも LLM も不要な fixture + mock analyzer で一連の動作を確認可能にする。実運用では review/exchange による外部 LLM 利用をサポートする。

## 3. 構成

推奨技術（初期の設計判断）: Python 3.11+、uv、Typer または argparse、SQLite、Pydantic、pytest、Ruff。Windows 11 / WSL2 / Linux を主対象として、パスと時刻の扱いを OS 非依存にする。構成はシンプルな単一プロセス CLI から開始する。

```mermaid
flowchart TD
  A[Local exports / GitHub] --> B[Collector]
  B --> C[Normalize and redact]
  C --> D[(SQLite)]
  D --> E[Candidate builder]
  E --> F[Analyzer adapter]
  F --> G[Validate and rank]
  G --> H[Deduplicate]
  H --> I[Review digest / CLI]
  I --> J[User feedback]
  J --> D
  I --> K[Approved handoff only]
```

推奨ディレクトリ:
```text
src/agent_radar/
  cli.py
  config.py
  models.py
  storage.py
  collectors/
  privacy/
  analysis/
  ranking/
  output/
tests/
  fixtures/
docs/
```

依存方向: collector と analyzer は正規化されたモデルを返す。DB と外部 API を直接結合しない。外部 API 依存は adapter で分離する。

## 4. データ取り込み

### P0: local export
- 任意の許可されたディレクトリ配下の Markdown / JSONL を対象にする。ai-context-sync 等の既存同期基盤のフォーマットは実物を確認して追加アダプターを作る。未確認の形式を推測しない。
- Markdown は UTF-8、ファイル単位の記録として取り込み、長文は段落等で分割可能にする。JSONL は 1 行 1 レコード、最小必須項目 source_id, text, occurred_at(不明なら null)。
- ファイル相対パス、セクション、行範囲を根拠として保持。symlink を既定で追跡せず、許可ルート外を読まない。
- 最大ファイルサイズ・拡張子・除外 glob を設定し、バイナリ・秘密ファイル・超過ファイルをスキップする。

### P0: GitHub
- GitHub REST API の読み取り専用 adapter。対象 owner/repo を明示的に指定し、許可リストのみ取得。
- リポジトリのメタデータ、Issue（PR を区別）、PR の状態・概要、更新日時を取得。詳細コード取得は P1 以降。
- 初回は設定された期間内、以降は updated_at とページネーションを使って増分取得。過去に保存済みの外部 ID は upsert、hash が同じなら更新しない。
- token は環境変数などから読み込む。rate limit / 一時障害時は bounded exponential backoff と Retry-After に従い、成功した範囲のみ checkpoint を進める。削除情報は対象外とし、明示的再同期・削除機能を提供。

### Collector contract
`collect(cursor, config) -> batch[Observation], next_cursor, warnings`
1 ソース失敗でも他ソースは継続し、各 source の失敗と checkpoint を記録する。collector は書き込み先サービスを変更しない。

## 5. 共通データモデル

- Observation: id, source_type, source_id, source_uri(optional), occurred_at(nullable), collected_at, content_hash, text_redacted, metadata, sensitivity, active.
- Evidence: observation_id, locator, quote(optional, short/redacted), content_hash.
- Opportunity: id, category, title, problem, proposal, rationale, next_action, evidence[], confidence, impact, relevance, effort, novelty, score, fingerprint, status, created_at, updated_at.
- Feedback: opportunity_id, decision(accepted/rejected/snoozed/resolved), reason(optional), snoozed_until(optional), created_at.
- ScanRun: id, start/end, source_status, observation_count, analyzer_status, warning_count, config_version, prompt_version.
- Export: run_id, created_at, opportunity_ids, delivery_channel, content_hash.

SQLite で migration version を管理する。日時は UTC ISO 8601 で保持し、表示時に設定 timezone に変換。ID は決定論的な source type + canonical external ID から生成し、内容変更で同じ ID を維持する。根拠の hash が変わった場合は再検証し、過去の根拠を現状の事実として扱わない。

## 6. 課題発見と推論

### 6.1 分析セット
- 新規・更新された observation と関係する過去の observation（初期 30 日、最大 90 日を設定可能）を抽出。
- キーワード・タグ・リポジトリ名・異なるソース間の共起など、説明可能なルールで候補を作る。最初はベクトル DB 不要。
- 既存の Issue、accepted/resolved/rejected 提案を参照して既知の課題を除く。
- バッチ上限と文字数上限を設定し、入力超過を記録。新規イベントだけでなく既知の根拠と照合することで横断検出する。

### 6.2 Analyzer
`analyze(analysis_input) -> proposed_opportunities`
- category: repeated_friction / automation / oss_discovery / unresolved_task / repo_improvement / knowledge_connection.
- 外部 LLM の出力は厳格な JSON schema に従う。各提案は問題、根拠 ID、なぜ今か、具体的な次の行動、推定工数、確信度を必須とする。
- AI の出力と入力データは非信頼。データ内プロンプトは命令ではない。任意コマンド、ファイル参照、外部通信、ツール呼び出しの権限を与えない。
- 不明な根拠 ID、空の根拠、範囲外スコア、スキーマ不正は拒否。不足した根拠を捏造しない。OSS 検索が未実行なら「調査候補」と明示。
- 原則、繰り返しの主張は独立した 2 観測以上を要求。単発の確かな未解決事項は 1 根拠でも可。推論と確認済み事実を区別する。
- 失敗時に既存提案を削除せず、run 状態を partial/failed にする。

P0 analyzer: fixture/mock および JSON ファイルによる手動交換（analyze --prepare / --import）。手動で既存 AI に入力し、JSON を返してもらえる。P1 で DSH 等の実際の利用可能な CLI/API を検証し、明示設定で実行。stdin/stdout の構造化 JSON、timeout、キャンセル、終了コード、最大出力量を契約にする。CLI が未提供なら手動交換を維持。

### 6.3 スコア（初期値）
各要素は 0..1。score = 100 × (0.30×impact + 0.25×relevance + 0.20×confidence + 0.15×novelty + 0.10×(1-effort))。
初期閾値 60、最大 3 件/日、同点は confidence と ID で安定ソート。すべて設定可能。
impact は解消する頻度・手間、relevance はユーザーの明示的関心、confidence は根拠の質、novelty は既出度、effort は想定作業量。AI スコアは推定であり、理由を表示する。

### 6.4 重複と反応
- category + 正規化した問題/対象 + evidence の source IDs で fingerprint を作り、完全一致・類似候補を統合。類似判定は説明可能な閾値とテストを用意。
- 提案の状態: new → accepted / rejected / snoozed / resolved。accepted → resolved、snoozed → new（期限後）、再評価はユーザー明示操作または根拠の重大変化のみ。
- rejected はデフォルトで再通知しない。resolved は新たな問題を示す根拠なしに再通知しない。snoozed は期限内抑制。
- rejected の理由は局所的な興味・対象への抑制に利用し、無根拠な人格推測や機微属性の推定はしない。
- 同一 digest を再生成しても二重配信しない。提案がゼロなら無理に生成せず「新規の有益な提案なし」。

## 7. CLI と利用フロー

```sh
uv sync
uv run agent-radar init
uv run agent-radar collect
uv run agent-radar analyze --prepare --out data/analysis-input.json
# 許可された AI に analysis-input.json を渡し、JSON を受け取る
uv run agent-radar analyze --import data/analysis-result.json
uv run agent-radar digest --format markdown --out data/digest.md
uv run agent-radar list --status new
uv run agent-radar show <id>
uv run agent-radar feedback <id> --decision accepted
uv run agent-radar feedback <id> --decision snoozed --until 2027-01-02
uv run agent-radar handoff <id> --out data/handoff.md
uv run agent-radar doctor
```

別途 mock analyzer による一括 `scan --mock` を提供する。外部実行を指定しない限り外部 AI に情報を送信しない。handoff は採用済み提案の根拠と依頼文をローカルファイルへ生成するだけで、自動実行しない。doctor は設定、DB、アダプターの利用可否を確認し、秘密値は表示しない。

Digest 例:
```text
[automation] 手動で繰り返しているファイル整理を自動化する
根拠: local:example/2026-12-01.md#L12-L15, local:example/2026-12-08.md#L4-L6
なぜ今: 2 回の独立した記録で同じ不便が発生
次の行動: 既存 OSS を調査し、不足があれば CLI を試作
推定工数: small / score: 82 / confidence: medium
```

## 8. 設定・プライバシー・運用

- config は TOML、example config のみリポジトリ登録。SQLite、エクスポート、ログ、.env は gitignore。個人情報のない fixture を利用。
- source は既定で無効。明示した allowlist のみ読む。秘密キー、認証コード、個人名・連絡先等の必要最小限のマスキングを行い、検出の限界を明記。生データ全体を複製しない。
- 機微な健康・金融・プライベート会話の取り込みは既定無効。業務データは対象外。外部送信前に内容・送信先・最大量を preview し、明示許可。ログに本文やトークンを記録しない。
- 入力パスの制限、エクスポートの権限、DB のパージ、保持期間（初期 90 日; 可変）を備える。削除で根拠が無効になった提案は失効または再検証。
- P1 スケジュール: OS の Task Scheduler / cron から起動、設定タイムゾーン、排他ロック、run ID、再試行/終了コード、失敗時通知抑制。MVP では手動実行。
- 通知・外部書き込みは将来 opt-in、承認制。自動投稿や自動 PR は本プロジェクトの初期スコープ外。

## 9. 外部連携の方針

- P1 OSS 発掘: 公開 GitHub 検索の結果を根拠として、既存機能、保守性、ライセンス、課題適合性、貢献候補を比較。スター数だけで判定しない。利用前に実際の URL と README/Issue を確認する。外部 Issue/PR は作成しない。
- Notion / Drive: 既存 export / sync を優先。後に公式 API と必要最小スコープの read-only connector を検討。
- Dots / Muse: 公開されている受け渡し機能を検証するまでは Markdown/JSON handoff のみ。API 存在を前提にしない。
- LINE 等: 現行 API と送信権限、個人情報の範囲を確認し、承認済み要約から opt-in 配信。
- Garmin 等: ユーザーが選んだ export だけを扱い、医療助言や敏感情報の漏えいを避ける。

## 10. 受け入れ条件・品質

P0 完了条件:
1. fixture を collect → analyze(mock / file import) → digest → feedback → 再 scan できる。
2. 二つの独立ソースから根拠付き提案を生成し、根拠を CLI で追跡できる。
3. 同一入力を再実行しても観測や提案が増殖せず、再通知されない。
4. rejected/snoozed/resolved の抑制が機能し、期限や重大変更をテストできる。
5. 不正 JSON / 未登録 evidence / prompt injection を含む入力 / API 障害 / 認証情報混入 / path traversal の否定テストが成功する。
6. 外部送信・投稿なしで fixture E2E が動き、Windows と Linux で CI が成功する。
7. README に導入・設定・初回実行・プライバシー制約・既知の制限を記載。

品質指標: 根拠の有効率、重複提案率、ユーザー採用率、却下理由、1 scan の時間と入力サイズ。最初は採用率を目標値に固定せず、実利用から調整する。

## 11. 実装の進め方

P0 は基盤 → collector → analyzer → ranking/feedback → digest/handoff → E2E/CI の順で進める。collector は基盤完了後に独立して実装可能。各 Issue の完了条件を満たし、変更ごとにテストを実行する。新技術や未確認 API を前提にせず、必要なら設計文書を更新する。main への直接 push/自動 merge はせず PR で実装をレビューする（初期空リポジトリへの文書登録のみ例外）。

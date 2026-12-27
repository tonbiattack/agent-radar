# agent-radar

**Find opportunities before you even ask.**

agent-radar は、AIとの会話履歴・GitHub・メモから、潜在的な不便や自動化の機会、未解決の課題を発掘するローカルファーストの AI 支援ツールです。

AI を作り直すのではなく、既存の AI エージェントに「何をすべきか」を根拠付きで提案するレーダーを目指します。

## 開発状況

現在は設計段階です。以下は実装予定であり、まだ利用できません。

- ローカル Markdown/JSONL と GitHub の読み取り・増分収集
- 根拠付き提案生成、優先順位付け、重複抑制
- 採用・却下・保留・解決済みのフィードバック
- Markdown/JSON による既存 AI への引き継ぎ
- DSH 等の利用可能なインターフェースを用いた拡張

## 開発資料

- [仕様書](docs/SPEC.md)
- [実装 Issue](https://github.com/tonbiattack/agent-radar/issues)

まずは LLM/API なしで再現できる fixture ベースの MVP を作り、外部サービスとの連携を段階的に追加します。

## Privacy

許可されたデータだけを読み取り、機微情報の取得・外部送信・自動投稿は既定で無効にする設計です。実際の個人データや認証情報をこのリポジトリにコミットしないでください。

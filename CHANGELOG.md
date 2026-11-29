# 変更履歴

## 1.0.0 — 2026-11-29

- 初版。Agent Skill のふりかえり資料を作るスキル `skill-retrospective` を公開。
  - 同梱ヘルパー `scripts/retrospective.py`（Python 標準ライブラリのみ、読み取り専用、ネットワークアクセスなし）が、Copilot CLI の events.jsonl、Kiro v3 のセッションストア、VS Code の chatSessions（差分ログを再生）の3記録源を直接パースし、事実を JSON で出す。
  - 断定できる無駄は「書き込みを挟まない同一ファイルの重複読み込み（Copilot CLI／Kiro のみ）」と「同一参照の複数回渡し」の2項目に限定。それ以外（読まれなかった references、常時読み込みの固定分、失敗の繰り返し、VS Code の重複読み等）は「無駄の候補」として事実と根拠までを示す。
  - SkillTrace の注釈（`.skilltrace-annotations/` の `ann-*.jsonl`）を改訂・取り消しまで解決して併せ読みし、「悪かった」評価のセッションをメモ原文つきで並べる。注釈が無い場合はその旨を明記して処理を続ける。
  - 出力は Markdown 1枚（対象、消費の全体像、スキル別の事実、断定できる無駄、候補、注釈メモ、分からないこと、末尾に切り離せる「依頼の材料」）。チャットには要点だけを返す運用を SKILL.md に明記。
  - 公開形は jira-status と同じ（`.agents/skills/` が正本、`.kiro/skills/` はバイト同一ミラー、`.github` コピーは無し、ドキュメントは日本語のみ）。sync-and-release ワークフローでミラー同期・タグ・Release を自動化。
  - フィクスチャテスト（3記録源＋注釈の模擬記録で検証）を正本・ミラーの両方で実行できる形で同梱。

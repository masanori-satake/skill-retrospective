# 記録源ごとの形式と証拠の読み方

`scripts/retrospective.py` が読む記録の形式と、そこから取れる証拠の一覧。形式の実物知識は SkillTrace-Solo の実装（パーサとテストフィクスチャ）に基づく。

## 読み手規則（全記録源共通、SkillTrace の継承）

- 壊れた行（JSON として解釈できない、必須項目が無い）は、その行だけを飛ばし、読み込み全体を失敗させない。飛ばした行数は結果の `health.skipped_lines` に残る。
- 知らない項目・知らないイベント種別は無視する。
- 読み取り上限は1ファイル 256 MiB（SkillTrace の MAX_RECORD_BYTES と同値）。超えたファイルは読まなかったものとして `limits.skipped_oversized` に明記する。
- 利用者の発言（プロンプト）原文は結果に含めない。

## Copilot CLI

- 置き場所: `~/.copilot/session-state/<セッションID>/events.jsonl`（ワークスペースの控えは同フォルダの `workspace.yaml` の `cwd`、または `session.start` の `data.context.cwd`）。
- 形式: 1行1イベント `{type, timestamp, data}`。
- 主な証拠:
  - `skill.invoked`: 起動。`data.skillName`、`data.skillPath`。
  - `skill.invoked_ref`: スキルが参照として挙げた一覧。`data.references`（絶対パスの配列）。
  - `skill.context_delivered_ref`: 実際にコンテキストへ渡された参照。`data.delivered`（絶対パスの配列）。同一セッションで同一パスが複数回現れれば「重複した配信」の断定材料になる。
  - `tool.execution_start` / `tool.execution_complete`: ツール実行。`toolCallId` で対応付け、`data.arguments`（引数）、`data.success`（成否）。読み取りはツール名 `view`、書き込みは `edit` / `create`（いずれも `arguments.path` が対象）。これで「書き込みを挟まない重複読み」が判定できる。
  - `session.usage_record`: ターンごとの実測。`data.usage` の `inputTokens` / `outputTokens` / `cacheReadTokens` / `cacheWriteTokens` / `reasoningTokens` を合算する（SkillTrace の集計と同じ方針）。
  - ターン番号は `assistant.turn_start` の出現順（1始まり）。

## Kiro v3

- 置き場所: `~/.kiro/sessions/<バケット>/sess_<uuid>/` に `session.json`（メタ: `id`、`createdAt`、`workspacePaths` / `rootPaths`）＋ `messages.jsonl`。
- 形式: 1行1封筒 `{id, timestamp, payload}`。判定は `payload.type` で行う。
- 主な証拠:
  - 起動: `tool_call` で `actionType` が `disclose_context` のもの。`args.name` がスキル名（証拠グレードA: 開示はコンテキストへ読み込む仕組みそのもの）。
  - 読み取り: `tool_call`（`kind` が `read`、または `actionType` / `toolName` に read を含む）の `args.path` / `args.paths`。成否は `toolCallId` で対応付けた `tool_result` から取る（`payload.success` があればそれを正とし、無ければ `error` / `status` / `outcome` の失敗印だけを見る）。
  - 書き込み: `kind` が `write` / `edit` / `create`、または `actionType` / `toolName` に write・edit・create・replace・delete・move・rename のいずれかを含むもの。**書き込み系ツールの実名はフィクスチャで未確認**なため、この推定で連鎖が断たれた重複読みは断定から外れる方向に倒している（書き込みと推定すれば断定は減る）。
  - 常時読み込み: `steering_inclusion` と `user` の `payload.documents`（コンテキストへ取り込まれた文書の一覧）。
  - 実測: `usage_summary` の `promptTurnSummaries[].usage`（クレジット）の合算。トークンではなくクレジットである点に注意。
  - `session_metadata`（`key` が `contextUsage`）の `value.usagePercentage` はコンテキスト使用率の推移。
- 留保: Kiro の記録にはスキル起動の証拠が残りにくい（実測の前例: エクスポート59セッションで起動証拠1件）。起動証拠のあるセッションが0件でも、「使われなかった」とは言えない。

## VS Code（chatSessions）

- 置き場所: `<Code のユーザーデータ>/User/workspaceStorage/<ハッシュ>/chatSessions/<セッションID>.jsonl`。ユーザーデータの既定位置は OS ごとに異なる（Windows: `%APPDATA%\Code`、macOS: `~/Library/Application Support/Code`、Linux: `~/.config/Code`）。同ハッシュフォルダの `workspace.json` にワークスペースの控えがある。
- 形式: 差分ログ JSONL。`kind` 0 = セッション全体のスナップショット、1 = キー経路 `k` への値セット、2 = キー経路の配列への追記（`i` があれば、その長さに切り詰めてから追記）。順に再生すると最終状態（`requests` 配列）が復元できる。再生には SkillTrace と同じ安全策（添字と追記件数の上限、危険なキーの拒否、適用可否の事前確認）を入れてある。
- 主な証拠:
  - リクエスト単位の実測: `promptTokens` / `completionTokens` / `copilotCredits`。コンテキスト上限は `inputState.selectedModel.metadata.maxInputTokens`。
  - 読み取り: 応答パート `kind` が `toolInvocationSerialized` で `toolId` が `copilot_readFile` のもの。対象パスは `invocationMessage.uris` の `path` から引ける。
  - 起動（証拠グレードA）: URI のクエリ `vscodeLinkType=skill` で SKILL.md が「スキルとして」読み込まれた記録。パス `…/skills/<名前>/SKILL.md` からスキル名も引ける。
  - **判定できないこと**: 対象パスを抽出できるのは `copilot_readFile` だけで、他のツールは `toolId`・時刻・成否のみのため、読み取りの間に挟まった書き込みの対象ファイルが分からない。このため VS Code の重複読みは断定に使わない（`references/criteria.md`）。ツール引数自体も記録に残らないため、失敗の繰り返し（同一引数）も判定できない。

## 注釈（SkillTrace の注釈仕様）

- 置き場所: 個人用 `~/.skilltrace-annotations/` と、ワークスペースの `.skilltrace-annotations/`。ファイル名が `^ann-[a-z0-9]+(-[a-z0-9]+)*\.jsonl$` に一致するものだけを読む（一致しないファイルは中身を見ずに素通りする）。
- 1行1レコード: `v`（=1）、`id`、`ts`、`producer`、`target`（`source` / `session` / 任意で `turn`）、`kind` が必須。`kind` は `verdict`（値は `good` / `ok` / `bad` の3段階）、`note`（`text` が本文）、`tag`、`retract`。
- 改訂・取り消しの解決: 同じ `id` では `ts` が最新の行が有効（同時刻なら後方の行）。最新の行が `retract` なら、その注釈は無かったものとして扱う。
- 記録源の対応: 注釈の `target.source` は `copilot-cli` / `copilot-vscode` / `kiro`。本スキルでは VS Code のセッションを `copilot-vscode` として突き合わせる。
- 注釈が無いことは異常ではない。「注釈なし」と明記し、消費と証拠だけで資料を作る。

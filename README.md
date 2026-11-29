# Skill Retrospective

[![Latest release](https://img.shields.io/github/v/release/masanori-satake/skill-retrospective?style=flat)](https://github.com/masanori-satake/skill-retrospective/releases)
[![Sync mirror and release](https://github.com/masanori-satake/skill-retrospective/actions/workflows/sync-and-release.yml/badge.svg)](https://github.com/masanori-satake/skill-retrospective/actions/workflows/sync-and-release.yml)

Agent Skill の**ふりかえり資料**を作るための Agent Skill です。GitHub Copilot、Amazon Kiro など、Agent Skills 形式に対応したエージェントから使えます。

スキルを作った直後のレビューではなく、対象のスキルが自然に使われ、セッション記録と注釈が一定期間積み上がったあとに使うものです。同梱のヘルパーがセッション記録そのものを読み取り専用でひもとき、消費の全体像、機械的に断定できる無駄、無駄の候補、注釈メモ、分からないことを1枚の Markdown 資料にまとめます。成果物は改善提案ではありません。何を直すかの判断は、資料を受け取った人／エージェントが行います。

## できること

- **3つの記録源を直接読む** — Copilot CLI の `events.jsonl`、Kiro v3 のセッションストア、VS Code の `chatSessions`（差分ログ形式を再生）。SkillTrace-Solo の集計出力には依存しないので、拡張を入れていなくても記録があればふりかえれます
- **消費の全体像** — 記録源ごとの実測合計（単位は混ぜない）と、上位セッションへの集中度
- **断定できる無駄の検出** — 書き込みを挟まない同一ファイルの重複読み込み（Copilot CLI／Kiro のみ）と、同一参照の複数回渡し。機械的に確実なものだけを断定します
- **無駄の候補の列挙** — 読まれなかった references、常時読み込みの固定分、失敗したツール呼び出しの繰り返し、VS Code の重複読み込み（留保つき）など。事実と根拠までを示し、判断は読み手に委ねます
- **注釈との突き合わせ** — SkillTrace の注釈（`.skilltrace-annotations/`）を改訂・取り消しまで解決して読み、「悪かった」評価のセッションをメモ原文とともに消費の大きい順に並べます。注釈が無ければ、その旨を明記して消費と証拠だけで作ります
- **「依頼の材料」つきの資料** — 末尾の節だけ切り取って、改善を頼む相手へそのまま渡せます

## 安全の考え方

- **読み取り専用。** セッション記録・注釈ファイル・対象スキルのファイルには一切書き込みません。書き込むのは出力の Markdown ファイルだけです。
- **外部送信なし。** ネットワークアクセスは行わず、すべてローカルで処理します。ヘルパーは Python 標準ライブラリのみで動きます。
- **記録原文を必要以上に載せません。** 利用者の発言（プロンプト）原文は資料に入れません。載せるのはパス、件数、消費、ツール名、時刻などの事実と、判断材料として必要な注釈メモに限ります。
- **消費は実測のみ、単位は混ぜません。** Kiro のクレジットと Copilot のトークンのような単位の異なる値は合算せず、換算値も出しません。複数のスキルが起動したセッションでは、消費をスキルへ按分しません。
- **証拠が無いことは「無かった」ことと区別します。** 記録に残っていない範囲は、資料の「分からないこと」に必ず書きます。

## 動作環境

- Python 3.9 以降（ヘルパーは標準ライブラリのみ）
- 記録の置き場所は各ツールの既定位置を前提とします（Copilot CLI: `~/.copilot/session-state`、Kiro: `~/.kiro/sessions`、VS Code: ユーザーデータ配下の `workspaceStorage`）

## 導入

**このリポジトリを clone して開けば、その場でスキルが有効になります。** リポジトリ自体が、両ツールの発見先にスキルを内蔵しています。

- `.agents/skills/skill-retrospective/` — 正本のスキル（Copilot は `.agents/skills/` を発見する）
- `.kiro/skills/skill-retrospective/` — バイト同一のミラー（Kiro は `.kiro/skills/` を発見する）

```bash
git clone https://github.com/masanori-satake/skill-retrospective.git
```

配置作業もコピーも不要です。更新は `git pull` だけです。保守ルールの全文は [MAINTAINING.md](MAINTAINING.md) にあります。

## どのリポジトリでも使う（個人用インストール）

リポジトリ内への配置は、そのリポジトリを開いたときにだけ有効です。**どのリポジトリでも使いたい場合** は、スキルをユーザーディレクトリ（個人用）に導入します。導入先のディレクトリはツールごとに異なります。

どちらのツールでも、Agent Skills の導入・更新を担う CLI（Vercel Labs の skills）を使う方法と、フォルダをコピーする方法があります。CLI を使う場合は Node.js（`npx` コマンド）が必要です（`-g` が個人用への導入の指定、`-a` がツールの指定です）。

### Kiro の場合

導入先は `~/.kiro/skills/` です（Kiro IDE と Kiro CLI で共通）。

CLI を使う場合:

```bash
npx skills add masanori-satake/skill-retrospective -g -a kiro-cli -y
```

CLI を使わない場合は、このリポジトリの `.agents/skills/skill-retrospective/` フォルダを `~/.kiro/skills/skill-retrospective/` にコピーしても同じです。

### GitHub Copilot の場合

導入先は `~/.agents/skills/` または `~/.copilot/skills/` です。

CLI を使う場合（`~/.agents/skills/skill-retrospective/` に入ります）:

```bash
npx skills add masanori-satake/skill-retrospective -g -a github-copilot -y
```

CLI を使わない場合は、このリポジトリの `.agents/skills/skill-retrospective/` フォルダを `~/.agents/skills/skill-retrospective/`（または `~/.copilot/skills/skill-retrospective/`）にコピーしても同じです。

### 更新

CLI で導入した場合は、次のコマンドで更新できます。

```bash
npx skills update -g
```

コピーで導入した場合は、新しい版のフォルダで置き換えてください。

## プロジェクトで使う

対象スキルと同じリポジトリに置き、チームでふりかえりの手順を共有する形もできます。その場合は、正本フォルダをそのリポジトリの `.agents/skills/`（Kiro 向けは `.kiro/skills/`）に置いてください。個人用インストールが主で、こちらは従の使い方です。

## 使い方

エージェントに、対象スキルを指定してふりかえりを頼みます。

- 「`jira-status` スキルのふりかえりをして」
- 「このスキル（パス指定）の、先月分のふりかえり資料を作って」

対象は1スキルずつです。対象期間は任意で、既定は全期間です。対象スキルが見つからない場合は、推測で進めずに止まって知らせます。

出力は Markdown ファイル1枚（既定はカレントディレクトリへ `skill-retrospective-<対象スキル>-<日付>.md`）で、チャットには要点だけが返ります。

## 判定の線引き（要点）

- **断定できる無駄**は2項目だけです。(1) 同一セッション内で、同一ファイルを、間にそのファイルへの書き込みを挟まずに2回以上読み込んだ（断定は書き込み先が記録から判定できる Copilot CLI／Kiro に限る）。(2) 同一の参照が同一セッションで複数回渡された。
- VS Code の同一ファイルの複数回読み込みは「候補」止まりです。間に書き込みがあったかは VS Code の記録からは判定できないため、その留保を必ず付けます。
- 同一引数のツール呼び出しの失敗の繰り返しも「候補」止まりです（一時的な失敗への再試行は正当な場合があるため）。
- 消費の大きさだけでは無駄と断定しません。

詳細は、スキル同梱の `references/criteria.md`（判定基準）と `references/record-formats.md`（記録源ごとの形式と証拠の読み方）にあります。

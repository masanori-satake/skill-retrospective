# 保守手順 — 正本1つ、チェックアウトで即利用、両対応を維持する

## リポジトリの構成

このリポジトリは、チェックアウトして開けばスキルがそのまま使える構成です。

- 正本: `.agents/skills/skill-retrospective/`（SKILL.md、references/、scripts/、tests/）
- ミラー: `.kiro/skills/skill-retrospective/`（正本とバイト同一）
- リポジトリ直下: README、CHANGELOG、LICENSE、本書、`tools/sync_mirror.py`

Copilot は `.agents/skills/` をそのまま発見し、Kiro は `.kiro/skills/` を発見します。チェックアウトを開けば、どちらのツールでも配置作業なしでスキルが有効になります。

## 編集のルール

- 編集するのは正本だけです。ミラーを直接編集しません。
- 正本を編集したら、コミット前に必ず次を実行します。

```bash
python tools/sync_mirror.py
python tools/sync_mirror.py --check
```

`sync_mirror.py` は正本からミラーを再生成し、`--check` はファイル集合と SHA-256 で同一性を検証します（ずれがあれば該当ファイルを示して終了コード 1）。

## テスト

同梱のフィクスチャテストは、実記録の形を模した模擬記録（`tests/fixtures/`）だけで検証し、実際のセッション記録には触れません。任意の配置先を指定して実行できます（PowerShell: `$env:RETRO_SKILL_DIR="<配置先>"; python tests/test_retrospective.py`／bash: `RETRO_SKILL_DIR=<配置先> python tests/test_retrospective.py`。tests は正本フォルダ内にあります）。

```bash
python .agents/skills/skill-retrospective/tests/test_retrospective.py
RETRO_SKILL_DIR=.kiro/skills/skill-retrospective python .kiro/skills/skill-retrospective/tests/test_retrospective.py
```

## リリース手順（GitHub Actions で自動化）

`.github/workflows/sync-and-release.yml` が、正本への push を契機に次を自動実行します。

1. ミラーを再生成し、同一性を検証する。ずれていれば同期コミットを積む。
2. 正本・ミラーの両方でフィクスチャテストを実行する。
3. SKILL.md の metadata の版に対応する Release が無ければ、タグ `v<版>` を打ち、CHANGELOG の該当節をノートとして Release を作る。

版を上げるときは、SKILL.md の `metadata.version` と CHANGELOG の節をそろえて更新します。

## 判定基準を変えるとき

「断定できる無駄」に項目を足す場合は、スキル同梱の `references/criteria.md` の基準（記録だけで機械的に確実と言えること）で1項目ずつ判断し、SKILL.md・references・README・テストの記述をそろえて更新します。記録源ごとの証拠の残り方（`references/record-formats.md`）も併せて確認してください。

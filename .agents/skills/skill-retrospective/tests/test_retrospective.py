#!/usr/bin/env python3
"""skill-retrospective ヘルパーのフィクスチャテスト。

実記録の形を模したフィクスチャ (tests/fixtures/) に対して collect を実行し、
3記録源のパース、断定できる無駄の検出、候補の集計、注釈の解決を検証する。
実環境の記録には触れない。

実行:
  python tests/test_retrospective.py
  RETRO_SKILL_DIR=<配置先> python tests/test_retrospective.py   # ミラー等でも同じ検証
"""

import json
import os
import subprocess
import sys

SKILL_DIR = os.environ.get(
    "RETRO_SKILL_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
)
HELPER = os.path.join(SKILL_DIR, "scripts", "retrospective.py")
FIXTURES = os.path.join(SKILL_DIR, "tests", "fixtures")


def run_helper(*argv):
    return subprocess.run(
        [sys.executable, HELPER, *argv],
        capture_output=True,
        text=True,
        timeout=120,
    )


def collect(*extra):
    argv = [
        "collect",
        "probe-skill",
        "--home",
        os.path.join(FIXTURES, "home"),
        "--vscode-storage",
        os.path.join(FIXTURES, "vscode-storage"),
        "--workspace",
        os.path.join(FIXTURES, "workspace"),
        *extra,
    ]
    p = run_helper(*argv)
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    return json.loads(p.stdout), p.stdout


def main():
    # --- locate: 名前で解決できる ---
    p = run_helper(
        "locate",
        "probe-skill",
        "--home",
        os.path.join(FIXTURES, "home"),
        "--workspace",
        os.path.join(FIXTURES, "workspace"),
    )
    assert p.returncode == 0, (p.returncode, p.stderr)
    loc = json.loads(p.stdout)
    assert loc["ok"] and loc["name"] == "probe-skill", loc
    assert loc["version"] == "0.9.0", loc
    print("locate OK")

    # --- collect: 全記録源 ---
    r, raw = collect()
    assert r["ok"], r
    src = r["sources"]
    assert src["copilot-cli"]["sessions_scanned"] == 2, src
    assert src["copilot-cli"]["sessions_matched"] == 1, src
    assert src["kiro"]["sessions_scanned"] == 2, src
    assert src["kiro"]["sessions_matched"] == 1, src
    assert src["vscode"]["sessions_scanned"] == 2, src
    assert src["vscode"]["sessions_matched"] == 2, src
    sessions = {(s["source"], s["id"]): s for s in r["sessions"]}
    assert set(sessions) == {
        ("copilot-cli", "cop-1"),
        ("kiro", "sess_11111111-2222-3333-4444-555555555555"),
        ("vscode", "vs-1"),
        ("vscode", "vs-2"),
    }, sessions.keys()
    print("source scan/match OK")

    # --- スキルの参照集合: リンクで届くもの + 記録が挙げたもの。
    #     delta.md はどこからもリンクされていないので含まれない ---
    assert r["skill"]["references"] == [
        "references/alpha.md",
        "references/beta.md",
        "references/gamma.md",
    ], r["skill"]["references"]
    print("reference set OK")

    # --- 消費 (単位ごとに合算しない) ---
    tot = r["consumption_totals"]
    assert tot["copilot-cli"]["input_tokens"] == 3000, tot
    assert tot["copilot-cli"]["output_tokens"] == 300, tot
    assert tot["copilot-cli"]["cache_read_tokens"] == 2000, tot
    assert tot["kiro"]["credits"] == 1.25, tot
    assert tot["vscode"]["prompt_tokens"] == 11100, tot
    assert tot["vscode"]["credits"] == 3.5, tot
    assert r["concentration"]["copilot-cli"]["top1_share"] == 1.0, r["concentration"]
    print("consumption OK")

    # --- 断定できる無駄 ---
    reads = r["certain_waste"]["duplicate_reads"]
    assert len(reads) == 2, reads
    by_source = {(d["source"], d["path"].split("/")[-1]) for d in reads}
    assert by_source == {("copilot-cli", "beta.md"), ("kiro", "alpha.md")}, by_source
    deliveries = r["certain_waste"]["duplicate_deliveries"]
    assert len(deliveries) == 1, deliveries
    assert deliveries[0]["rel"] == "references/alpha.md", deliveries
    assert deliveries[0]["delivery_index"] == 2, deliveries
    print("certain waste OK")

    # --- 候補 ---
    cand = r["candidates"]
    assert cand["never_read_references"] == ["references/gamma.md"], cand
    assert cand["read_but_unlisted"] == [], cand
    assert len(cand["always_loaded"]) == 1, cand
    assert cand["always_loaded"][0]["path"].endswith("steering/guide.md"), cand
    assert cand["always_loaded"][0]["sessions"] == 1, cand
    failures = cand["repeated_failures"]
    assert len(failures) == 1 and failures[0]["tool"] == "grep" and failures[0]["count"] == 2, failures
    vdups = cand["vscode_duplicate_reads"]
    assert len(vdups) == 1 and vdups[0]["session"] == "vs-1", vdups
    assert "書き込み" in vdups[0]["caveat"], vdups
    print("candidates OK")

    # --- 注釈: 改訂・取り消し・命名規則を解決した結果 ---
    ann = r["annotations"]
    assert ann["present"], ann
    assert ann["verdict_counts"] == {"good": 1, "ok": 0, "bad": 1}, ann
    assert len(ann["bad_sessions"]) == 1, ann
    bad = ann["bad_sessions"][0]
    assert bad["session"] == "cop-1", bad
    assert "手戻りが多かった" in bad["texts"], bad
    assert "途中で同じファイルを何度も読んでいた" in bad["texts"], bad
    print("annotations OK")

    # --- 読み手規則: 壊れた行は飛ばし、利用者の発言原文は出さない ---
    cop = sessions[("copilot-cli", "cop-1")]
    assert cop["health"]["skipped_lines"] == 1, cop["health"]
    assert "SECRET_PROMPT_MARKER" not in raw
    print("reader rules OK")

    # --- 記録源の限定 ---
    r2, _ = collect("--source", "kiro")
    assert {s["source"] for s in r2["sessions"]} == {"kiro"}, r2["sessions"]
    print("source filter OK")

    # --- 期間の限定 (2026-11-21 以降: Copilot の 11-20 セッションは外れる) ---
    r3, _ = collect("--since", "2026-11-21")
    ids = {(s["source"], s["id"]) for s in r3["sessions"]}
    assert ("copilot-cli", "cop-1") not in ids, ids
    assert ("kiro", "sess_11111111-2222-3333-4444-555555555555") in ids, ids
    assert ("vscode", "vs-1") in ids, ids
    print("period filter OK")

    # --- 見つからないスキルは推測で進めず、終了コード 2 で知らせる ---
    p = run_helper(
        "collect",
        "no-such-skill",
        "--home",
        os.path.join(FIXTURES, "home"),
        "--workspace",
        os.path.join(FIXTURES, "workspace"),
    )
    assert p.returncode == 2, (p.returncode, p.stdout)
    ng = json.loads(p.stdout)
    assert ng["ok"] is False and ng["error"] == "skill_not_found", ng
    assert ng["searched"], ng
    print("not-found OK")

    # --- パス指定でも解決できる ---
    p = run_helper(
        "collect",
        os.path.join(FIXTURES, "workspace", ".agents", "skills", "probe-skill"),
        "--home",
        os.path.join(FIXTURES, "home"),
        "--vscode-storage",
        os.path.join(FIXTURES, "vscode-storage"),
        "--workspace",
        os.path.join(FIXTURES, "workspace"),
    )
    assert p.returncode == 0, (p.returncode, p.stderr)
    assert json.loads(p.stdout)["skill"]["name"] == "probe-skill"
    print("path target OK")

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()

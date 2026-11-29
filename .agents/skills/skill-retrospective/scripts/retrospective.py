#!/usr/bin/env python3
"""skill-retrospective の事実収集ヘルパー。

対象スキルについて、エージェントのセッション記録そのものを読み取り専用で
パースし、ふりかえり資料の材料になる「事実」を JSON で出す。

記録源は3種:
  - Copilot CLI:  ~/.copilot/session-state/<id>/events.jsonl
  - Kiro v3:      ~/.kiro/sessions/<bucket>/sess_<uuid>/ (session.json + messages.jsonl)
  - VS Code:      workspaceStorage/<hash>/chatSessions/<id>.jsonl (差分ログ形式)

ほかに、SkillTrace の注釈 (.skilltrace-annotations/ の ann-*.jsonl) を
併せて読み、改訂・取り消しを解決して突き合わせる。

方針 (SkillTrace の読み手規則の継承):
  - 読み取り専用。記録・注釈・対象スキルには一切書き込まない。
  - ネットワークアクセスなし。Python 標準ライブラリのみ。
  - 壊れた行はその行だけ飛ばす。知らない項目・種別は無視する。
  - 読み取りには上限 (MAX_RECORD_BYTES) を設け、超えたファイルは
    読まなかったものとして結果に明記する。
  - 利用者の発言 (プロンプト) 原文は結果に含めない。

使い方:
  python retrospective.py collect <スキル名|パス> [オプション]
  python retrospective.py locate  <スキル名|パス> [オプション]

終了コード: 0 = 成功、2 = 設定・対象のエラー (スキルが見つからない等)。
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import unquote

# 記録ファイルの読み取り上限 (バイト)。SkillTrace の MAX_RECORD_BYTES と同値。
MAX_RECORD_BYTES = 256 * 1024 * 1024

SOURCE_COPILOT = "copilot-cli"
SOURCE_KIRO = "kiro"
SOURCE_VSCODE = "vscode"
ALL_SOURCES = (SOURCE_COPILOT, SOURCE_KIRO, SOURCE_VSCODE)

# 注釈の target.source 値 (SkillTrace 注釈仕様の値と一致させる)
ANNOTATION_SOURCE = {
    SOURCE_COPILOT: "copilot-cli",
    SOURCE_KIRO: "kiro",
    SOURCE_VSCODE: "copilot-vscode",
}

ANNOTATION_DIR_NAME = ".skilltrace-annotations"
ANNOTATION_FILE_RE = re.compile(r"^ann-[a-z0-9]+(-[a-z0-9]+)*\.jsonl$")

# スキルを探す場所 (ワークスペース側・ホーム側とも、この順で探す)
SKILL_PARENT_DIRS = (".agents/skills", ".kiro/skills", ".github/skills", ".claude/skills", ".copilot/skills")


def _reconfigure_utf8():
    # Windows PowerShell (cp932) でも出力バイト列が UTF-8 になるように固定する
    # (jira-status の前例)。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


# --- パス整形 ---


def display_path(raw):
    """file:// を外し、% エンコードを戻した表示用パス (大文字小文字は保持)。"""
    s = str(raw).replace("\\", "/")
    s = re.sub(r"^file://", "", s, flags=re.IGNORECASE)
    try:
        s = unquote(s)
    except Exception:
        pass
    if re.match(r"^/[a-zA-Z]:", s):
        s = s[1:]
    return s


def norm_path(raw):
    """突き合わせ用の正規化パス (表示用表記を小文字化)。"""
    return display_path(raw).lower()


def skill_name_from_path(p):
    """.../skills/<名前>/SKILL.md からスキル名を引く (名前の大小は保持)。"""
    segs = [x for x in display_path(p).split("/") if x not in ("", ".")]
    lowered = [x.lower() for x in segs]
    if "skills" not in lowered:
        return None
    i = len(lowered) - 1 - lowered[::-1].index("skills")
    if i + 1 < len(segs) and lowered[-1] == "skill.md":
        return segs[i + 1]
    return None


def dir_of_skill_md(path_norm):
    i = path_norm.rfind("/skill.md")
    return path_norm[:i] if i > 0 else ""


def rel_under(path_norm, dir_norm):
    """dir_norm 配下のパスの相対部分。配下でなければ None。"""
    if not dir_norm:
        return None
    prefix = dir_norm if dir_norm.endswith("/") else dir_norm + "/"
    if path_norm.startswith(prefix):
        return path_norm[len(prefix) :]
    return None


def rel_by_segment(path_norm, name_lower):
    """フォルダが不明な場合の予備: /<スキル名>/ の後ろを相対パスとする。"""
    seg = "/" + name_lower + "/"
    idx = path_norm.find(seg)
    if idx < 0:
        return None
    return path_norm[idx + len(seg) :]


# --- 再帰探索 (SkillTrace events.ts の findNumber / findString と同じ方針) ---


def find_number(v, keys, depth=0):
    if depth > 8 or not isinstance(v, dict):
        return None
    for k in keys:
        if isinstance(v.get(k), (int, float)) and not isinstance(v.get(k), bool):
            return v[k]
    for x in v.values():
        r = find_number(x, keys, depth + 1)
        if r is not None:
            return r
    return None


def find_string(v, keys, depth=0):
    if depth > 8 or not isinstance(v, dict):
        return None
    for k in keys:
        if isinstance(v.get(k), str):
            return v[k]
    for x in v.values():
        r = find_string(x, keys, depth + 1)
        if r is not None:
            return r
    return None


# --- 読み取り (上限つき) ---


def read_text_within_limit(path, max_bytes=MAX_RECORD_BYTES):
    """通常ファイルで上限以下ならテキストを返す。それ以外は (None, 理由)。"""
    try:
        st = os.stat(path)
    except OSError:
        return None, "not_found"
    if not os.path.isfile(path):
        return None, "not_a_file"
    if st.st_size > max_bytes:
        return None, "too_large"
    try:
        with open(path, "rb") as f:
            data = f.read(max_bytes + 1)
    except OSError:
        return None, "unreadable"
    if len(data) > max_bytes:
        return None, "too_large"
    return data.decode("utf-8", errors="replace"), None


def parse_jsonl(text):
    """JSONL を解釈する。壊れた行はその行だけ飛ばす。(オブジェクト列, ヘルス)"""
    objs = []
    health = {"total_lines": 0, "parsed_lines": 0, "skipped_lines": 0}
    for line in text.splitlines():
        t = line.strip()
        if not t:
            continue
        health["total_lines"] += 1
        try:
            obj = json.loads(t)
        except Exception:
            health["skipped_lines"] += 1
            continue
        if not isinstance(obj, dict):
            health["skipped_lines"] += 1
            continue
        health["parsed_lines"] += 1
        objs.append(obj)
    return objs, health


def iso_from_ms(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        dt = datetime.fromtimestamp(v / 1000, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (dt.microsecond // 1000))
    return None


# --- 対象スキルの解決 ---


def parse_frontmatter(text):
    """SKILL.md の frontmatter から name と metadata.version を拾う (簡易解釈)。"""
    name = None
    version = None
    if not text.startswith("---"):
        return name, version
    end = text.find("\n---", 3)
    if end < 0:
        return name, version
    in_metadata = False
    for line in text[3:end].splitlines():
        if re.match(r"^metadata\s*:", line):
            in_metadata = True
            continue
        if line and not line[0].isspace():
            in_metadata = False
        m = re.match(r"^name\s*:\s*[\"']?([^\"'\n]+?)[\"']?\s*$", line)
        if m and name is None:
            name = m.group(1).strip()
        if in_metadata:
            m = re.match(r"^\s+version\s*:\s*[\"']?([^\"'\n]+?)[\"']?\s*$", line)
            if m and version is None:
                version = m.group(1).strip()
    return name, version


_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")


def linked_files(skill_dir):
    """SKILL.md から markdown リンクをたどって届くファイル (スキル内のみ)。"""
    found = set()
    visited = set()
    queue = [os.path.join(skill_dir, "SKILL.md")]
    depth = 0
    while queue and depth < 8:
        next_queue = []
        for path in queue:
            apath = os.path.abspath(path)
            if apath in visited:
                continue
            visited.add(apath)
            text, _ = read_text_within_limit(apath, 16 * 1024 * 1024)
            if text is None:
                continue
            for m in _LINK_RE.finditer(text):
                target = m.group(1).strip().strip("<>")
                if not target or target.startswith("#"):
                    continue
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                    continue  # スキーム付き (http: 等) は対象外
                target = target.split("#")[0].split("?")[0]
                if not target:
                    continue
                try:
                    target = unquote(target)
                except Exception:
                    pass
                full = os.path.normpath(os.path.join(os.path.dirname(apath), target))
                if os.path.commonpath([full, skill_dir]) != skill_dir:
                    continue
                if not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, skill_dir).replace(os.sep, "/")
                if rel not in found:
                    found.add(rel)
                    if rel.lower().endswith(".md"):
                        next_queue.append(full)
        queue = next_queue
        depth += 1
    found.discard("SKILL.md")
    return found


def skill_facts(skill_dir):
    skill_md = os.path.join(skill_dir, "SKILL.md")
    text, _ = read_text_within_limit(skill_md, 16 * 1024 * 1024)
    fm_name, fm_version = parse_frontmatter(text or "")
    files = []
    for dirpath, dirnames, filenames in os.walk(skill_dir):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".git")]
        for fn in filenames:
            if fn.endswith(".pyc"):
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), skill_dir).replace(os.sep, "/")
            files.append(rel)
    files.sort()
    return {
        "name": fm_name or os.path.basename(skill_dir),
        "dir": display_path(os.path.abspath(skill_dir)),
        "skill_md": display_path(os.path.abspath(skill_md)),
        "version": fm_version,
        "files": files,
        "linked_references": sorted(linked_files(skill_dir)),
    }


def _find_in_parent(parent, name):
    """<parent>/<name>/SKILL.md を探す (名前の大小違いも拾う)。"""
    direct = os.path.join(parent, name)
    if os.path.isfile(os.path.join(direct, "SKILL.md")):
        return direct
    if os.path.isdir(parent):
        try:
            entries = sorted(os.listdir(parent))
        except OSError:
            entries = []
        for entry in entries:
            if entry.lower() == name.lower():
                cand = os.path.join(parent, entry)
                if os.path.isfile(os.path.join(cand, "SKILL.md")):
                    return cand
    return None


def resolve_skill(arg, workspaces, home):
    """名前またはパスからスキルフォルダを解決する。

    戻り値: (skill_dir | None, searched[list])。
    パス指定 (フォルダ、または SKILL.md へのパス) を優先し、次に名前として
    既知の置き場所 (ワークスペース群 → ホーム) を探す。見つからなければ
    推測で進めず None を返す。
    """
    searched = []
    if arg:
        p = os.path.expanduser(arg)
        if os.path.isfile(p) and os.path.basename(p).lower() == "skill.md":
            return os.path.dirname(os.path.abspath(p)), searched
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, "SKILL.md")):
            return os.path.abspath(p), searched
    roots = list(workspaces) + [home]
    for root in roots:
        for parent_rel in SKILL_PARENT_DIRS:
            parent = os.path.join(root, *parent_rel.split("/"))
            searched.append(display_path(parent))
            hit = _find_in_parent(parent, arg)
            if hit:
                return os.path.abspath(hit), searched
    return None, searched


# --- 共通の分析部品 ---


def sanitize_args(args):
    """ツール引数を、出力に載せてよい形へ落とす。

    パスや短いスカラーは残し、それ以外の文字列は長さだけにする
    (記録原文を必要以上に載せないための措置)。
    """
    if not isinstance(args, dict):
        return {}
    keep_keys = ("path", "paths", "file", "filename", "cwd", "command", "pattern", "query", "name")
    out = {}
    for k, v in args.items():
        if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str):
            if k in keep_keys:
                out[k] = display_path(v) if k in ("path", "file", "filename", "cwd") else v[:200]
            else:
                out[k] = "<文字列 %d 文字>" % len(v)
        elif isinstance(v, list):
            items = []
            for x in v[:10]:
                if isinstance(x, str):
                    items.append(display_path(x) if k in ("paths",) else x[:200])
                elif isinstance(x, (int, float, bool)) or x is None:
                    items.append(x)
                else:
                    items.append("<オブジェクト>")
            out[k] = items
        else:
            out[k] = "<オブジェクト>"
    return out


def detect_duplicate_reads(events):
    """読み書き列から「書き込みを挟まない同一ファイルの重複読み」を検出する。

    events: [{"kind": "read"|"write", "norm": 正規化パス, "display": 表示パス,
              "at": 時刻|None, "turn": int, "seq": int, "success": bool|None}]
    読みは成功が確認できたものだけを数える。書き込みは成功したものだけが
    連鎖を断つ (失敗した書き込みでは内容は変わっていないため)。
    戻り値: 重複読み (2回目以降) の一覧。
    """
    seen = {}
    dups = []
    for ev in sorted(events, key=lambda e: e["seq"]):
        if ev["kind"] == "write":
            if ev["success"]:
                seen.pop(ev["norm"], None)
            continue
        if ev["kind"] != "read" or not ev["success"]:
            continue
        if ev["norm"] in seen:
            dups.append(
                {
                    "path": ev["display"],
                    "at": ev["at"],
                    "turn": ev["turn"],
                    "previous_at": seen[ev["norm"]],
                }
            )
        seen[ev["norm"]] = ev["at"]
    return dups


def group_repeated_failures(executions):
    """同一ツール・同一引数の失敗の繰り返しを数える (候補止まりの材料)。

    executions: [{"tool", "args"(dict|None), "success"(bool|None), "at", "turn"}]
    引数が記録に無い実行は判定対象にしない。
    """
    groups = {}
    for ex in executions:
        if ex.get("success") is not False or not isinstance(ex.get("args"), dict):
            continue
        key = ex["tool"] + "\n" + json.dumps(ex["args"], sort_keys=True, default=str)
        g = groups.setdefault(
            key,
            {
                "tool": ex["tool"],
                "args": sanitize_args(ex["args"]),
                "count": 0,
                "first_at": ex.get("at"),
                "turns": [],
            },
        )
        g["count"] += 1
        if ex.get("turn") is not None and ex["turn"] not in g["turns"]:
            g["turns"].append(ex["turn"])
    return [g for g in groups.values() if g["count"] >= 2]


def new_session(source, session_id):
    return {
        "source": source,
        "id": session_id,
        "started_at": None,
        "workspace": None,
        "turns": 0,
        "consumption": {},
        "primary_consumption": 0.0,
        "skills_invoked": [],
        "invocations": 0,
        "listed_refs": [],  # 記録が「参照」として挙げたもの (相対パス)
        "delivered_refs": [],  # 実際に渡された参照 (相対パス)
        "read_refs": [],  # 読み込まれた参照 (相対パス)
        "inclusions": [],  # 常時読み込み (表示パス)
        "tool_counts": {},
        "_io_events": [],  # 読み書き列 (重複検出用)
        "_executions": [],  # 失敗の繰り返し判定用
        "_deliveries": [],  # 配信列 (重複配信の検出用)
        "health": {},
    }


def relativize_session(sess, skill_name, candidate_dirs):
    """記録側パスを、対象スキルの相対パスへ寄せる。

    candidate_dirs: 記録から求めたスキルフォルダ (正規化済み) の候補。
    フォルダで引けない場合は /<スキル名>/ セグメントで予備判定する
    (SkillTrace fileusage と同じ方針)。
    """
    name_lower = skill_name.lower()

    def rel(norm):
        for d in candidate_dirs:
            r = rel_under(norm, d)
            if r is not None:
                return r
        return rel_by_segment(norm, name_lower)

    for key in ("listed_refs", "delivered_refs", "read_refs"):
        out = []
        for item in sess.pop("_raw_" + key, []):
            r = rel(item)
            if r is not None and r not in out:
                out.append(r)
        sess[key] = sorted(out)
    return sess


# --- Copilot CLI (events.jsonl) ---

COPILOT_READ_TOOLS = {"view"}
COPILOT_WRITE_TOOLS = {"edit", "create"}
TOKEN_KEYS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "reasoningTokens")


def parse_copilot_session(events_path, session_id):
    text, err = read_text_within_limit(events_path)
    if text is None:
        return None, err
    events, health = parse_jsonl(text)
    sess = new_session(SOURCE_COPILOT, session_id)
    sess["health"] = health
    starts = {}  # toolCallId -> (toolName, args)
    turn = 0
    seq = 0
    usage_totals = {k: 0 for k in TOKEN_KEYS}
    usage_records = 0
    recorded_dirs = []
    delivered_counter = {}

    for ev in events:
        seq += 1
        etype = ev.get("type")
        at = ev.get("timestamp") if isinstance(ev.get("timestamp"), str) else None
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if etype == "session.start":
            if sess["started_at"] is None:
                sess["started_at"] = at
            sid = find_string(data, ["sessionId"])
            if sid:
                sess["id"] = sid
            cwd = find_string(data, ["cwd"])
            if cwd:
                sess["workspace"] = display_path(cwd)
            continue
        if sess["started_at"] is None and at:
            sess["started_at"] = at
        if etype == "assistant.turn_start":
            turn += 1
            continue
        cur_turn = max(turn, 1)
        if etype == "skill.invoked":
            name = find_string(data, ["skillName", "name"])
            path = find_string(data, ["skillPath", "path"])
            if name and name not in sess["skills_invoked"]:
                sess["skills_invoked"].append(name)
            if path:
                d = dir_of_skill_md(norm_path(path))
                if d and d not in recorded_dirs:
                    recorded_dirs.append(d)
            sess.setdefault("_pending_invocations", []).append((name, path))
            continue
        if etype == "skill.invoked_ref":
            refs = data.get("references")
            if isinstance(refs, list):
                sess.setdefault("_raw_listed_refs", []).extend(norm_path(x) for x in refs if isinstance(x, str))
            continue
        if etype == "skill.context_delivered_ref":
            delivered = data.get("delivered")
            if isinstance(delivered, list):
                for x in delivered:
                    if not isinstance(x, str):
                        continue
                    n = norm_path(x)
                    sess.setdefault("_raw_delivered_refs", []).append(n)
                    delivered_counter[n] = delivered_counter.get(n, 0) + 1
                    sess["_deliveries"].append(
                        {
                            "norm": n,
                            "display": display_path(x),
                            "at": at,
                            "turn": cur_turn,
                            "count": delivered_counter[n],
                        }
                    )
            continue
        if etype == "tool.execution_start":
            cid = find_string(data, ["toolCallId", "toolCallID", "callId"])
            tool = find_string(data, ["toolName", "tool"]) or "tool"
            args = data.get("arguments") if isinstance(data.get("arguments"), dict) else None
            if cid:
                starts[cid] = (tool, args, at, cur_turn, seq)
            sess["tool_counts"][tool] = sess["tool_counts"].get(tool, 0) + 1
            continue
        if etype == "tool.execution_complete":
            cid = find_string(data, ["toolCallId", "toolCallID", "callId"])
            tool = find_string(data, ["toolName", "tool"]) or (
                starts.get(cid, ("tool",))[0] if cid in starts else "tool"
            )
            success = data.get("success") is not False and "error" not in data
            args = None
            started = None
            if cid in starts:
                _, args, started, t0, s0 = starts[cid]
            else:
                t0, s0 = cur_turn, seq
            sess["_executions"].append(
                {
                    "tool": tool,
                    "args": args,
                    "success": success,
                    "at": at or started,
                    "turn": t0,
                }
            )
            paths = []
            if isinstance(args, dict):
                if isinstance(args.get("path"), str):
                    paths = [args["path"]]
                elif isinstance(args.get("paths"), list):
                    paths = [x for x in args["paths"] if isinstance(x, str)]
            for p in paths:
                kind = None
                if tool in COPILOT_READ_TOOLS:
                    kind = "read"
                elif tool in COPILOT_WRITE_TOOLS:
                    kind = "write"
                if kind:
                    sess["_io_events"].append(
                        {
                            "kind": kind,
                            "norm": norm_path(p),
                            "display": display_path(p),
                            "at": at or started,
                            "turn": t0,
                            "seq": s0,
                            "success": success,
                        }
                    )
                    if kind == "read" and success:
                        sess.setdefault("_raw_read_refs", []).append(norm_path(p))
            continue
        if etype == "external_tool.requested":
            tool = find_string(data, ["toolName", "tool"]) or "external_tool"
            sess["tool_counts"][tool] = sess["tool_counts"].get(tool, 0) + 1
            continue
        if etype == "session.usage_record":
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            got = False
            for k in TOKEN_KEYS:
                v = usage.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    usage_totals[k] += v
                    got = True
            if got:
                usage_records += 1
            continue

    sess["turns"] = turn
    if usage_records:
        sess["consumption"] = {
            "unit": "tokens",
            "input_tokens": usage_totals["inputTokens"],
            "output_tokens": usage_totals["outputTokens"],
            "cache_read_tokens": usage_totals["cacheReadTokens"],
            "cache_write_tokens": usage_totals["cacheWriteTokens"],
            "reasoning_tokens": usage_totals["reasoningTokens"],
            "usage_records": usage_records,
        }
        sess["primary_consumption"] = float(sum(usage_totals.values()))
    return sess, recorded_dirs


def copilot_session_matched(sess, skill_name, skill_dir_norm):
    name_lower = skill_name.lower()
    for name, path in sess.pop("_pending_invocations", []):
        hit = False
        if name and name.lower() == name_lower:
            hit = True
        if path and dir_of_skill_md(norm_path(path)) == skill_dir_norm:
            hit = True
        if hit:
            sess["invocations"] += 1
    if sess["invocations"]:
        return True
    # 起動イベントが無くても、対象の SKILL.md が配信・読み取りされていれば対象とする
    for key in ("_raw_delivered_refs", "_raw_read_refs"):
        for n in sess.get(key, []):
            if n == skill_dir_norm + "/skill.md":
                sess["invocations"] = 1
                return True
    return False


def list_copilot_sessions(base_dir):
    """session-state/<id>/events.jsonl を列挙する。"""
    out = []
    if not os.path.isdir(base_dir):
        return out
    for name in sorted(os.listdir(base_dir)):
        d = os.path.join(base_dir, name)
        ep = os.path.join(d, "events.jsonl")
        if os.path.isdir(d) and os.path.isfile(ep):
            hint = None
            yaml_path = os.path.join(d, "workspace.yaml")
            if os.path.isfile(yaml_path):
                text, _ = read_text_within_limit(yaml_path, 1024 * 1024)
                if text:
                    m = re.search(r"^\s*cwd:\s*(.+)$", text, re.M)
                    if m:
                        hint = m.group(1).strip().strip("\"'")
            out.append({"id": name, "events_path": ep, "workspace_hint": hint})
    return out


# --- Kiro v3 (session.json + messages.jsonl) ---


def is_kiro_tool_success(payload):
    """tool_result の成功判定 (SkillTrace kiro.ts と同じ方針)。"""
    if isinstance(payload.get("success"), bool):
        return payload["success"]
    if payload.get("error"):
        return False
    st = payload.get("status")
    if isinstance(st, str) and st.lower() in ("error", "failed", "failure"):
        return False
    oc = payload.get("outcome")
    if isinstance(oc, str) and oc.lower() in ("error", "failed", "failure"):
        return False
    return True


_KIRO_WRITE_WORDS = ("write", "edit", "create", "replace", "delete", "move", "rename")


def kiro_call_kind(payload):
    """tool_call を read / write / other に分ける。

    読み取りは SkillTrace の判定 (kind=read、actionType / toolName に read)
    を正とし、書き込みは kind と名前に含まれる語から推定する
    (書き込み系の実名はフィクスチャで未確認のため、references に留保を明記)。
    """
    kind = str(payload.get("kind") or "")
    action = str(payload.get("actionType") or "")
    tool = str(payload.get("toolName") or "")
    blob = (action + " " + tool).lower()
    if kind == "read" or "read" in action.lower() or "read" in tool.lower():
        return "read"
    if kind in ("write", "edit", "create"):
        return "write"
    if any(w in blob for w in _KIRO_WRITE_WORDS):
        return "write"
    return "other"


def parse_kiro_session(session_dir, meta):
    messages_path = os.path.join(session_dir, "messages.jsonl")
    text, err = read_text_within_limit(messages_path)
    if text is None:
        return None, err
    envelopes, health = parse_jsonl(text)
    sess = new_session(SOURCE_KIRO, meta.get("id") or os.path.basename(session_dir))
    sess["health"] = health
    if isinstance(meta.get("createdAt"), str):
        sess["started_at"] = meta["createdAt"]
    for key in ("workspacePaths", "rootPaths"):
        v = meta.get(key)
        if isinstance(v, list) and v and isinstance(v[0], str):
            sess["workspace"] = display_path(v[0])
            break

    turn = 0
    seq = 0
    credits = 0.0
    credit_turns = 0
    calls = {}  # toolCallId -> dict
    resulted = set()  # tool_result を受けた toolCallId
    recorded_dirs = []

    def note_skill_md(path_norm):
        d = dir_of_skill_md(path_norm)
        if d and d not in recorded_dirs:
            recorded_dirs.append(d)

    for env in envelopes:
        seq += 1
        payload = env.get("payload") if isinstance(env.get("payload"), dict) else {}
        ptype = payload.get("type")
        at = env.get("timestamp") if isinstance(env.get("timestamp"), str) else None
        if sess["started_at"] is None and at:
            sess["started_at"] = at
        if ptype == "turn_start":
            turn += 1
            continue
        cur_turn = max(turn, 1)
        if ptype == "tool_call":
            tool = str(payload.get("toolName") or payload.get("actionType") or "tool")
            sess["tool_counts"][tool] = sess["tool_counts"].get(tool, 0) + 1
            args = payload.get("args") if isinstance(payload.get("args"), dict) else None
            cid = payload.get("toolCallId") or payload.get("executionId")
            if isinstance(cid, str):
                calls[cid] = {
                    "tool": tool,
                    "args": args,
                    "at": at,
                    "turn": cur_turn,
                    "seq": seq,
                    "kind": kiro_call_kind(payload),
                    "payload": payload,
                    "call_status": payload.get("status"),
                }
            if payload.get("actionType") == "disclose_context" and isinstance(args, dict):
                nm = args.get("name")
                if isinstance(nm, str):
                    if nm not in sess["skills_invoked"]:
                        sess["skills_invoked"].append(nm)
                    sess["_pending_kiro_activations"] = sess.get("_pending_kiro_activations", 0) + 1
            continue
        if ptype == "tool_result":
            cid = payload.get("toolCallId") or payload.get("executionId")
            if isinstance(cid, str):
                resulted.add(cid)
            call = calls.get(cid) if isinstance(cid, str) else None
            success = is_kiro_tool_success(payload)
            if call is not None:
                args = call["args"] or {}
                sess["_executions"].append(
                    {
                        "tool": call["tool"],
                        "args": args,
                        "success": success,
                        "at": at or call["at"],
                        "turn": call["turn"],
                    }
                )
                paths = []
                if isinstance(args.get("path"), str):
                    paths = [args["path"]]
                elif isinstance(args.get("paths"), list):
                    paths = [x for x in args["paths"] if isinstance(x, str)]
                for p in paths:
                    n = norm_path(p)
                    if n.endswith("/skill.md"):
                        note_skill_md(n)
                    if call["kind"] in ("read", "write"):
                        sess["_io_events"].append(
                            {
                                "kind": call["kind"],
                                "norm": n,
                                "display": display_path(p),
                                "at": at or call["at"],
                                "turn": call["turn"],
                                "seq": call["seq"],
                                "success": success,
                            }
                        )
                        if call["kind"] == "read" and success:
                            sess.setdefault("_raw_read_refs", []).append(n)
            continue
        if ptype == "usage_summary":
            sums = payload.get("promptTurnSummaries")
            if isinstance(sums, list):
                got = False
                for s in sums:
                    if (
                        isinstance(s, dict)
                        and isinstance(s.get("usage"), (int, float))
                        and not isinstance(s.get("usage"), bool)
                    ):
                        credits += float(s["usage"])
                        got = True
                if got:
                    credit_turns += 1
            continue
        if ptype in ("steering_inclusion", "user"):
            docs = payload.get("documents")
            if isinstance(docs, list):
                for d in docs:
                    if isinstance(d, str):
                        disp = display_path(d)
                        if disp not in sess["inclusions"]:
                            sess["inclusions"].append(disp)
            continue

    # tool_result が無い呼び出しは、呼び出し側の status が failed のときだけ失敗として数える
    for cid, call in calls.items():
        if cid in resulted:
            continue
        if call.get("call_status") in ("failed", "error"):
            sess["_executions"].append(
                {
                    "tool": call["tool"],
                    "args": call["args"],
                    "success": False,
                    "at": call["at"],
                    "turn": call["turn"],
                }
            )

    sess["turns"] = turn
    if credit_turns:
        sess["consumption"] = {"unit": "credits", "credits": round(credits, 6), "usage_records": credit_turns}
        sess["primary_consumption"] = credits
    return sess, recorded_dirs


def kiro_session_matched(sess, skill_name, skill_dir_norm):
    name_lower = skill_name.lower()
    if any(n.lower() == name_lower for n in sess["skills_invoked"]):
        sess["invocations"] = sess.pop("_pending_kiro_activations", 0) or 1
        return True
    sess.pop("_pending_kiro_activations", None)
    for n in sess.get("_raw_read_refs", []):
        if n == skill_dir_norm + "/skill.md":
            sess["invocations"] = 1
            return True
    return False


def list_kiro_sessions(kiro_home):
    base = os.path.join(kiro_home, "sessions")
    out = []
    if not os.path.isdir(base):
        return out
    for bucket in sorted(os.listdir(base)):
        bucket_dir = os.path.join(base, bucket)
        if not os.path.isdir(bucket_dir):
            continue
        for name in sorted(os.listdir(bucket_dir)):
            if not name.startswith("sess_"):
                continue
            d = os.path.join(bucket_dir, name)
            if not os.path.isdir(d) or not os.path.isfile(os.path.join(d, "messages.jsonl")):
                continue
            meta = {}
            meta_text, _ = read_text_within_limit(os.path.join(d, "session.json"), 16 * 1024 * 1024)
            if meta_text:
                try:
                    parsed = json.loads(meta_text)
                    if isinstance(parsed, dict):
                        meta = parsed
                except Exception:
                    pass
            out.append({"dir": d, "meta": meta})
    return out


# --- VS Code (chatSessions の差分ログ) ---

MAX_DIFF_INDEX = 100000
MAX_APPEND_ITEMS = 100000
_UNSAFE_KEYS = ("__proto__", "constructor", "prototype")


def _diff_index(key):
    if isinstance(key, bool):
        return -1
    if isinstance(key, int):
        idx = key
    elif isinstance(key, str) and key.isdigit():
        idx = int(key)
    else:
        return -1
    return idx if 0 <= idx <= MAX_DIFF_INDEX else -1


def _want_array(next_key):
    return (
        isinstance(next_key, int)
        and not isinstance(next_key, bool)
        or (isinstance(next_key, str) and next_key.isdigit())
    )


def _path_usable(state, path):
    """キー経路を最後まで適用できるかを、状態を変えずに事前に確認する
    (SkillTrace vscode.ts の pathUsable と同じ契約: 拒否される行は読み飛ばす)。"""
    cur = state
    for i, key in enumerate(path):
        is_last = i == len(path) - 1
        if isinstance(cur, list):
            idx = _diff_index(key)
            if idx < 0:
                return False
            if is_last:
                return True
            child = cur[idx] if idx < len(cur) else None
            nxt = path[i + 1]
            cur = child if isinstance(child, (dict, list)) else ([] if _want_array(nxt) else {})
        elif isinstance(cur, dict):
            if str(key) in _UNSAFE_KEYS:
                return False
            if is_last:
                return True
            child = cur.get(str(key))
            nxt = path[i + 1]
            cur = child if isinstance(child, (dict, list)) else ([] if _want_array(nxt) else {})
        else:
            return False
    return True


def _set_path(state, path, value):
    if not _path_usable(state, path):
        return
    cur = state
    for i in range(len(path) - 1):
        key, nxt = path[i], path[i + 1]
        if isinstance(cur, list):
            idx = _diff_index(key)
            if idx < 0:
                return
            while len(cur) <= idx:
                cur.append(None)
            if not isinstance(cur[idx], (dict, list)):
                cur[idx] = [] if _want_array(nxt) else {}
            cur = cur[idx]
        elif isinstance(cur, dict):
            k = str(key)
            if k in _UNSAFE_KEYS:
                return
            if not isinstance(cur.get(k), (dict, list)):
                cur[k] = [] if _want_array(nxt) else {}
            cur = cur[k]
        else:
            return
    last = path[-1]
    if isinstance(cur, list):
        idx = _diff_index(last)
        if idx < 0:
            return
        while len(cur) <= idx:
            cur.append(None)
        cur[idx] = value
    elif isinstance(cur, dict):
        k = str(last)
        if k in _UNSAFE_KEYS:
            return
        cur[k] = value


def _append_at_path(state, path, value, index_hint):
    if not _path_usable(state, path):
        return
    cur = state
    for i in range(len(path) - 1):
        key, nxt = path[i], path[i + 1]
        if isinstance(cur, list):
            idx = _diff_index(key)
            if idx < 0:
                return
            while len(cur) <= idx:
                cur.append(None)
            if not isinstance(cur[idx], (dict, list)):
                cur[idx] = [] if _want_array(nxt) else {}
            cur = cur[idx]
        elif isinstance(cur, dict):
            k = str(key)
            if k in _UNSAFE_KEYS:
                return
            if not isinstance(cur.get(k), (dict, list)):
                cur[k] = [] if _want_array(nxt) else {}
            cur = cur[k]
        else:
            return
    last = path[-1]
    if isinstance(cur, list):
        idx = _diff_index(last)
        if idx < 0:
            return
        while len(cur) <= idx:
            cur.append(None)
        if not isinstance(cur[idx], list):
            cur[idx] = []
        target = cur[idx]
    elif isinstance(cur, dict):
        k = str(last)
        if k in _UNSAFE_KEYS:
            return
        if not isinstance(cur.get(k), list):
            cur[k] = []
        target = cur[k]
    else:
        return
    if (
        isinstance(index_hint, (int, float))
        and not isinstance(index_hint, bool)
        and index_hint >= 0
        and len(target) > int(index_hint)
    ):
        del target[int(index_hint) :]
    if isinstance(value, list):
        target.extend(value[:MAX_APPEND_ITEMS])
    else:
        target.append(value)


def _vscode_extract_read(part):
    """ツール呼び出しパートから読み取りパスと「スキル読み取り」かを引く。"""
    msg = None
    for key in ("invocationMessage", "pastTenseMessage"):
        if isinstance(part.get(key), dict):
            msg = part[key]
            break
    if msg is None:
        return None, False
    value = msg.get("value") if isinstance(msg.get("value"), str) else ""
    skill_read = "vscodeLinkType=skill" in value or "vscodeLinkType%3Dskill" in value
    read_path = None
    uris = msg.get("uris")
    if isinstance(uris, dict):
        for u in uris.values():
            if isinstance(u, dict) and isinstance(u.get("path"), str):
                read_path = display_path(u["path"])
                if u.get("query") == "vscodeLinkType=skill":
                    skill_read = True
                break
    if not read_path:
        m = re.search(r"\((file://[^)\s]+)\)", value)
        if m:
            read_path = display_path(re.split(r"[?#]", m.group(1))[0])
    return read_path, skill_read


def parse_vscode_session(events_path):
    text, err = read_text_within_limit(events_path)
    if text is None:
        return None, err
    health = {"total_lines": 0, "parsed_lines": 0, "skipped_lines": 0}
    state = None
    for line in text.splitlines():
        t = line.strip()
        if not t:
            continue
        health["total_lines"] += 1
        try:
            e = json.loads(t)
        except Exception:
            health["skipped_lines"] += 1
            continue
        if not isinstance(e, dict):
            health["skipped_lines"] += 1
            continue
        health["parsed_lines"] += 1
        kind = e.get("kind")
        k = e.get("k")
        if kind == 0 and isinstance(e.get("v"), dict):
            state = json.loads(json.dumps(e["v"]))
        elif kind == 1 and state is not None and isinstance(k, list) and k:
            _set_path(state, k, e.get("v"))
        elif kind == 2 and state is not None and isinstance(k, list) and k:
            _append_at_path(state, k, e.get("v"), e.get("i"))

    sess = new_session(SOURCE_VSCODE, None)
    sess["health"] = health
    if not isinstance(state, dict):
        return sess, []
    sess["id"] = state.get("sessionId") if isinstance(state.get("sessionId"), str) else None
    sess["started_at"] = iso_from_ms(state.get("creationDate"))
    input_state = state.get("inputState") if isinstance(state.get("inputState"), dict) else {}
    selected = input_state.get("selectedModel") if isinstance(input_state.get("selectedModel"), dict) else {}
    metadata = selected.get("metadata") if isinstance(selected.get("metadata"), dict) else {}
    limit = metadata.get("maxInputTokens")
    if isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0:
        sess["context_token_limit"] = limit

    recorded_dirs = []
    prompt_total = 0
    completion_total = 0
    credits_total = 0.0
    read_counter = {}
    read_last_at = {}
    requests = state.get("requests")
    if not isinstance(requests, list):
        requests = []
    for ri, req in enumerate(requests):
        if not isinstance(req, dict):
            continue
        turn = ri + 1
        sess["turns"] = turn
        pt = req.get("promptTokens")
        ct = req.get("completionTokens")
        cr = req.get("copilotCredits")
        if isinstance(pt, (int, float)) and not isinstance(pt, bool):
            prompt_total += pt
        if isinstance(ct, (int, float)) and not isinstance(ct, bool):
            completion_total += ct
        if isinstance(cr, (int, float)) and not isinstance(cr, bool):
            credits_total += float(cr)
        response = req.get("response")
        if not isinstance(response, list):
            continue
        for part in response:
            if not isinstance(part, dict) or part.get("kind") != "toolInvocationSerialized":
                continue
            tool_id = part.get("toolId") if isinstance(part.get("toolId"), str) else "tool"
            sess["tool_counts"][tool_id] = sess["tool_counts"].get(tool_id, 0) + 1
            if tool_id != "copilot_readFile":
                continue
            read_path, skill_read = _vscode_extract_read(part)
            if not read_path:
                continue
            n = norm_path(read_path)
            if n.endswith("/skill.md"):
                d = dir_of_skill_md(n)
                if d and d not in recorded_dirs:
                    recorded_dirs.append(d)
            if skill_read:
                nm = skill_name_from_path(read_path)
                if nm and nm not in sess["skills_invoked"]:
                    sess["skills_invoked"].append(nm)
                    sess["_pending_vscode_activations"] = sess.get("_pending_vscode_activations", 0) + 1
            complete = part.get("isComplete") is not False
            if not complete:
                continue
            sess.setdefault("_raw_read_refs", []).append(n)
            at = iso_from_ms(part.get("startedAt"))
            read_counter[n] = read_counter.get(n, 0) + 1
            if read_counter[n] >= 2:
                sess.setdefault("_vscode_dup_reads", []).append(
                    {
                        "path": display_path(read_path),
                        "at": at,
                        "turn": turn,
                        "previous_at": read_last_at.get(n),
                    }
                )
            read_last_at[n] = at
    if sess["turns"]:
        sess["consumption"] = {
            "unit": "tokens+credits",
            "prompt_tokens": prompt_total,
            "completion_tokens": completion_total,
            "credits": round(credits_total, 6),
        }
        sess["primary_consumption"] = credits_total if credits_total > 0 else float(prompt_total + completion_total)
    return sess, recorded_dirs


def vscode_session_matched(sess, skill_name, skill_dir_norm):
    name_lower = skill_name.lower()
    if any(n.lower() == name_lower for n in sess["skills_invoked"]):
        sess["invocations"] = sess.pop("_pending_vscode_activations", 0) or 1
        return True
    sess.pop("_pending_vscode_activations", None)
    for n in sess.get("_raw_read_refs", []):
        if n == skill_dir_norm + "/skill.md":
            sess["invocations"] = 1
            return True
    return False


def default_vscode_storage_dir(home):
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(appdata, "Code", "User", "workspaceStorage")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "Code", "User", "workspaceStorage")
    return os.path.join(home, ".config", "Code", "User", "workspaceStorage")


def list_vscode_sessions(storage_dir):
    out = []
    if not os.path.isdir(storage_dir):
        return out
    for hash_name in sorted(os.listdir(storage_dir)):
        hash_dir = os.path.join(storage_dir, hash_name)
        chat_dir = os.path.join(hash_dir, "chatSessions")
        if not os.path.isdir(chat_dir):
            continue
        hint = None
        ws_path = os.path.join(hash_dir, "workspace.json")
        ws_text, _ = read_text_within_limit(ws_path, 1024 * 1024)
        if ws_text:
            try:
                j = json.loads(ws_text)
                raw = j.get("folder") or j.get("workspace")
                if isinstance(raw, str):
                    hint = display_path(raw)
            except Exception:
                pass
        for f in sorted(os.listdir(chat_dir)):
            if f.endswith(".jsonl"):
                out.append(
                    {
                        "id": f[: -len(".jsonl")],
                        "events_path": os.path.join(chat_dir, f),
                        "workspace_hint": hint,
                    }
                )
    return out


# --- 注釈 (.skilltrace-annotations) ---


def _ts_key(ts):
    """ISO 8601 を比較可能なキーにする。解釈できないものは最も古い扱い。"""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (1, dt.timestamp(), ts)
    except Exception:
        return (0, 0.0, ts)


def parse_annotation_text(text, scope):
    """1ファイル分を解釈し、改訂・取り消しを解決した注釈を返す。"""
    by_id = {}
    order = []
    for line in text.splitlines():
        t = line.strip()
        if not t:
            continue
        try:
            obj = json.loads(t)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("v") != 1:
            continue
        if not isinstance(obj.get("id"), str) or not obj["id"]:
            continue
        if not isinstance(obj.get("ts"), str) or not obj["ts"]:
            continue
        if not isinstance(obj.get("producer"), str) or not obj["producer"]:
            continue
        if not isinstance(obj.get("kind"), str) or not obj["kind"]:
            continue
        target = obj.get("target")
        if not isinstance(target, dict):
            continue
        if not isinstance(target.get("source"), str) or not target["source"]:
            continue
        if not isinstance(target.get("session"), str) or not target["session"]:
            continue
        turn = target.get("turn")
        if turn is not None and (not isinstance(turn, int) or isinstance(turn, bool) or turn < 1):
            continue
        ann = {
            "id": obj["id"],
            "ts": obj["ts"],
            "producer": obj["producer"],
            "author": obj.get("author") if isinstance(obj.get("author"), str) else None,
            "scope": scope,
            "source": target["source"],
            "session": target["session"],
            "turn": turn,
            "kind": obj["kind"],
            "value": obj.get("value"),
            "text": obj.get("text") if isinstance(obj.get("text"), str) else None,
            "tags": [x for x in obj.get("tags", []) if isinstance(x, str)] if isinstance(obj.get("tags"), list) else [],
        }
        prev = by_id.get(ann["id"])
        if prev is not None and _ts_key(prev[0]["ts"]) > _ts_key(ann["ts"]):
            continue
        if prev is None:
            order.append(ann["id"])
        by_id[ann["id"]] = (ann, ann["kind"] == "retract")
    out = []
    for aid in order:
        ann, retracted = by_id[aid]
        if not retracted:
            out.append(ann)
    out.sort(key=lambda a: _ts_key(a["ts"]))
    return out


def load_annotations(dirs):
    """フォルダ群 [(dir, scope)] の全注釈を読み、(source, session) で束ねる。

    戻り値: (grouped: dict[key, list], files_read: list, present: bool)
    """
    grouped = {}
    files_read = []
    for d, scope in dirs:
        if not os.path.isdir(d):
            continue
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if not ANNOTATION_FILE_RE.match(name):
                continue
            path = os.path.join(d, name)
            text, _ = read_text_within_limit(path)
            if text is None:
                continue
            files_read.append(display_path(path))
            for ann in parse_annotation_text(text, scope):
                key = ann["source"] + ":" + ann["session"]
                grouped.setdefault(key, []).append(ann)
    for lst in grouped.values():
        lst.sort(key=lambda a: _ts_key(a["ts"]))
    return grouped, files_read, bool(files_read)


def latest_session_verdict(annotations):
    """セッション全体への最新の verdict (ターン対象は数えない)。"""
    found = None
    for a in annotations or []:
        if a["kind"] == "verdict" and a.get("turn") is None and a.get("value") in ("good", "ok", "bad"):
            found = a
    return found


# --- collect ---


def _in_period(sess, since, until):
    if since is None and until is None:
        return True
    started = sess.get("started_at")
    if not started:
        return False
    day = started[:10]
    if since and day < since:
        return False
    if until and day > until:
        return False
    return True


def collect_facts(args):
    home = os.path.abspath(os.path.expanduser(args.home)) if args.home else os.path.expanduser("~")
    workspaces = [os.path.abspath(os.path.expanduser(w)) for w in (args.workspace or [])]
    if not workspaces:
        workspaces = [os.getcwd()]

    skill_dir, searched = resolve_skill(args.skill, workspaces, home)
    if skill_dir is None:
        return {
            "ok": False,
            "error": "skill_not_found",
            "skill_arg": args.skill,
            "searched": searched,
            "message": "対象スキルが見つかりませんでした。名前の綴りか、パス指定を確認してください。",
        }, 2

    facts = skill_facts(skill_dir)
    skill_name = facts["name"]
    skill_dir_norm = norm_path(skill_dir)
    sources_wanted = set(args.source or ALL_SOURCES)

    unknowns = []
    skipped_oversized = []
    source_stats = {}
    sessions = []

    def finish_session(sess, recorded_dirs):
        """重複検出と相対化を行い、内部キーを掃除する。"""
        if sess["source"] in (SOURCE_COPILOT, SOURCE_KIRO):
            for d in detect_duplicate_reads(sess["_io_events"]):
                d2 = dict(d)
                d2["source"] = sess["source"]
                d2["session"] = sess["id"]
                sess.setdefault("duplicate_reads", []).append(d2)
        dirs = list(recorded_dirs)
        if skill_dir_norm not in dirs:
            dirs.append(skill_dir_norm)
        relativize_session(sess, skill_name, dirs)
        # 重複配信 (同一セッションで同一参照が複数回渡された)
        for dv in sess.pop("_deliveries", []):
            if dv["count"] >= 2:
                rel = None
                for d in dirs:
                    rel = rel_under(dv["norm"], d)
                    if rel is not None:
                        break
                if rel is None:
                    rel = rel_by_segment(dv["norm"], skill_name.lower())
                sess.setdefault("duplicate_deliveries", []).append(
                    {
                        "source": sess["source"],
                        "session": sess["id"],
                        "path": dv["display"],
                        "rel": rel,
                        "at": dv["at"],
                        "turn": dv["turn"],
                        "delivery_index": dv["count"],
                    }
                )
        sess["repeated_failures"] = group_repeated_failures(sess.pop("_executions", []))
        sess.pop("_io_events", None)
        sess.pop("_raw_listed_refs", None)
        sess.pop("_raw_delivered_refs", None)
        sess.pop("_raw_read_refs", None)
        return sess

    # --- Copilot CLI ---
    if SOURCE_COPILOT in sources_wanted:
        base = (
            os.path.abspath(args.copilot_dir) if args.copilot_dir else os.path.join(home, ".copilot", "session-state")
        )
        infos = list_copilot_sessions(base)
        stat = {
            "found": os.path.isdir(base),
            "dir": display_path(base),
            "sessions_scanned": len(infos),
            "sessions_matched": 0,
        }
        for info in infos:
            sess, extra = parse_copilot_session(info["events_path"], info["id"])
            if sess is None:
                skipped_oversized.append(
                    {"source": SOURCE_COPILOT, "path": display_path(info["events_path"]), "reason": extra}
                )
                continue
            if sess.get("workspace") is None and info.get("workspace_hint"):
                sess["workspace"] = display_path(info["workspace_hint"])
            if not copilot_session_matched(sess, skill_name, skill_dir_norm):
                continue
            if not _in_period(sess, args.since, args.until):
                continue
            sessions.append(finish_session(sess, extra if isinstance(extra, list) else []))
            stat["sessions_matched"] += 1
        source_stats[SOURCE_COPILOT] = stat
        if not stat["found"]:
            unknowns.append(
                "Copilot CLI の記録フォルダ (%s) が見つかりませんでした。この記録源の証拠はありません。" % stat["dir"]
            )

    # --- Kiro ---
    if SOURCE_KIRO in sources_wanted:
        kiro_home = os.path.abspath(args.kiro_home) if args.kiro_home else os.path.join(home, ".kiro")
        infos = list_kiro_sessions(kiro_home)
        stat = {
            "found": os.path.isdir(os.path.join(kiro_home, "sessions")),
            "dir": display_path(kiro_home),
            "sessions_scanned": len(infos),
            "sessions_matched": 0,
        }
        for info in infos:
            sess, extra = parse_kiro_session(info["dir"], info["meta"])
            if sess is None:
                skipped_oversized.append({"source": SOURCE_KIRO, "path": display_path(info["dir"]), "reason": extra})
                continue
            if not kiro_session_matched(sess, skill_name, skill_dir_norm):
                continue
            if not _in_period(sess, args.since, args.until):
                continue
            sessions.append(finish_session(sess, extra if isinstance(extra, list) else []))
            stat["sessions_matched"] += 1
        source_stats[SOURCE_KIRO] = stat
        if not stat["found"]:
            unknowns.append(
                "Kiro のセッションフォルダ (%s) が見つかりませんでした。この記録源の証拠はありません。" % stat["dir"]
            )
        elif stat["sessions_scanned"] and not stat["sessions_matched"]:
            unknowns.append(
                "Kiro の記録は %d セッションありましたが、対象スキルの起動証拠が残っているセッションはありませんでした (Kiro の記録には起動証拠が残りにくいことが知られています)。"
                % stat["sessions_scanned"]
            )

    # --- VS Code ---
    if SOURCE_VSCODE in sources_wanted:
        storage = os.path.abspath(args.vscode_storage) if args.vscode_storage else default_vscode_storage_dir(home)
        infos = list_vscode_sessions(storage)
        stat = {
            "found": os.path.isdir(storage),
            "dir": display_path(storage),
            "sessions_scanned": len(infos),
            "sessions_matched": 0,
        }
        for info in infos:
            sess, extra = parse_vscode_session(info["events_path"])
            if sess is None:
                skipped_oversized.append(
                    {"source": SOURCE_VSCODE, "path": display_path(info["events_path"]), "reason": extra}
                )
                continue
            if sess.get("id") is None:
                sess["id"] = info["id"]
            if sess.get("workspace") is None and info.get("workspace_hint"):
                sess["workspace"] = info["workspace_hint"]
            if not sess["turns"]:
                continue  # リクエストの無い空セッションは対象にしない
            if not vscode_session_matched(sess, skill_name, skill_dir_norm):
                continue
            if not _in_period(sess, args.since, args.until):
                continue
            # VS Code の重複読みは候補止まり (仕様の決定8)
            for d in sess.pop("_vscode_dup_reads", []):
                d2 = dict(d)
                d2["source"] = SOURCE_VSCODE
                d2["session"] = sess["id"]
                d2["caveat"] = "間にそのファイルへの書き込みがあったかは、VS Code の記録からは確認できません。"
                sess.setdefault("duplicate_read_candidates", []).append(d2)
            sessions.append(finish_session(sess, extra if isinstance(extra, list) else []))
            stat["sessions_matched"] += 1
        source_stats[SOURCE_VSCODE] = stat
        if not stat["found"]:
            unknowns.append(
                "VS Code の chatSessions フォルダ (%s) が見つかりませんでした。この記録源の証拠はありません。"
                % stat["dir"]
            )

    sessions.sort(key=lambda s: (s.get("started_at") or "", s["source"], s["id"] or ""))

    # --- 集計 ---
    consumption_totals = {}
    concentration = {}
    for source in ALL_SOURCES:
        ss = [s for s in sessions if s["source"] == source]
        if not ss:
            continue
        tot = {}
        for s in ss:
            for k, v in s["consumption"].items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    tot[k] = tot.get(k, 0) + v
        if "credits" in tot:
            tot["credits"] = round(tot["credits"], 6)
        consumption_totals[source] = tot
        metric = {
            "copilot-cli": "全トークン種別の合計",
            "kiro": "クレジット",
            "vscode": "クレジット (無いセッションはプロンプト+完了トークン)",
        }[source]
        total_primary = sum(s["primary_consumption"] for s in ss)
        ranked = sorted(ss, key=lambda s: -s["primary_consumption"])
        top = [
            {
                "session": s["id"],
                "started_at": s.get("started_at"),
                "value": round(s["primary_consumption"], 6),
                "share": round(s["primary_consumption"] / total_primary, 4) if total_primary else 0.0,
            }
            for s in ranked[:3]
        ]
        concentration[source] = {
            "metric": metric,
            "total": round(total_primary, 6),
            "top_sessions": top,
            "top1_share": top[0]["share"] if top else 0.0,
            "top3_share": round(sum(t["share"] for t in top), 4),
        }

    certain_reads = []
    certain_deliveries = []
    vscode_dup_candidates = []
    repeated_failures = []
    tool_overuse = []
    listed_union = set()
    delivered_union = set()
    read_union = set()
    inclusions_map = {}
    for s in sessions:
        certain_reads.extend(s.get("duplicate_reads", []))
        certain_deliveries.extend(s.get("duplicate_deliveries", []))
        vscode_dup_candidates.extend(s.get("duplicate_read_candidates", []))
        for f in s.get("repeated_failures", []):
            f2 = dict(f)
            f2["source"] = s["source"]
            f2["session"] = s["id"]
            repeated_failures.append(f2)
        listed_union.update(s["listed_refs"])
        delivered_union.update(s["delivered_refs"])
        read_union.update(s["read_refs"])
        for inc in s["inclusions"]:
            inclusions_map.setdefault(inc, set()).add(s["id"])
        top_tools = sorted(s["tool_counts"].items(), key=lambda kv: -kv[1])[:5]
        if top_tools:
            tool_overuse.append(
                {
                    "source": s["source"],
                    "session": s["id"],
                    "tools": [{"tool": t, "count": c} for t, c in top_tools],
                }
            )
        # セッション側の内部キーは出さない
        for key in ("duplicate_reads", "duplicate_deliveries", "duplicate_read_candidates", "repeated_failures"):
            s.pop(key, None)

    reference_set = set(facts["linked_references"]) | listed_union
    reached = delivered_union | read_union
    never_read = sorted(r for r in reference_set if r not in reached and r != "skill.md")
    read_but_unlisted = sorted(r for r in reached if r not in reference_set and r != "skill.md")

    # --- 注釈 ---
    ann_dirs = [(os.path.join(home, ANNOTATION_DIR_NAME), "personal")]
    for w in workspaces:
        ann_dirs.append((os.path.join(w, ANNOTATION_DIR_NAME), "shared"))
    grouped, ann_files, ann_present = load_annotations(ann_dirs)
    verdict_counts = {"good": 0, "ok": 0, "bad": 0}
    bad_sessions = []
    for s in sessions:
        key = ANNOTATION_SOURCE[s["source"]] + ":" + str(s["id"])
        anns = grouped.get(key, [])
        if not anns:
            continue
        s["annotations"] = [
            {
                "kind": a["kind"],
                "value": a.get("value"),
                "text": a.get("text"),
                "ts": a["ts"],
                "turn": a.get("turn"),
                "scope": a["scope"],
                "producer": a["producer"],
            }
            for a in anns
        ]
        verdict = latest_session_verdict(anns)
        if verdict:
            verdict_counts[verdict["value"]] += 1
            if verdict["value"] == "bad":
                texts = []
                if verdict.get("text"):
                    texts.append(verdict["text"])
                for a in anns:
                    if a["kind"] == "note" and a.get("text"):
                        texts.append(a["text"])
                bad_sessions.append(
                    {
                        "source": s["source"],
                        "session": s["id"],
                        "started_at": s.get("started_at"),
                        "primary_consumption": round(s["primary_consumption"], 6),
                        "consumption": s["consumption"],
                        "verdict_ts": verdict["ts"],
                        "texts": texts,
                    }
                )
    bad_sessions.sort(key=lambda b: -b["primary_consumption"])
    if not ann_present:
        unknowns.append("注釈ファイルが見つかりませんでした (注釈なし)。消費と証拠だけで資料を作ります。")

    if any(s["source"] == SOURCE_VSCODE for s in sessions):
        unknowns.append(
            "VS Code では、読み取りの間にそのファイルへの書き込みがあったかを記録から判定できないため、同一ファイルの複数回読み込みは「候補」止まりです (断定は Copilot CLI / Kiro のみ)。"
        )
        unknowns.append(
            "VS Code の記録にはツール呼び出しの引数が残らないため、失敗したツール呼び出しの繰り返しは VS Code では判定できません。"
        )
    if skipped_oversized:
        unknowns.append(
            "読み取り上限 (%d バイト) を超えたため読まなかった記録が %d 件あります。"
            % (MAX_RECORD_BYTES, len(skipped_oversized))
        )
    if not sessions:
        unknowns.append(
            "対象スキルが起動したセッションが、指定範囲では見つかりませんでした。記録が無いことは、使われなかったことと区別できません。"
        )

    result = {
        "ok": True,
        "skill": {
            "name": skill_name,
            "dir": facts["dir"],
            "skill_md": facts["skill_md"],
            "version": facts["version"],
            "files": facts["files"],
            "references": sorted(reference_set),
        },
        "period": {"since": args.since, "until": args.until},
        "workspaces": [display_path(w) for w in workspaces],
        "sources": source_stats,
        "sessions": sessions,
        "consumption_totals": consumption_totals,
        "concentration": concentration,
        "certain_waste": {
            "duplicate_reads": certain_reads,
            "duplicate_deliveries": certain_deliveries,
        },
        "candidates": {
            "never_read_references": never_read,
            "read_but_unlisted": read_but_unlisted,
            "always_loaded": [{"path": p, "sessions": len(ids)} for p, ids in sorted(inclusions_map.items())],
            "repeated_failures": repeated_failures,
            "tool_overuse": tool_overuse,
            "vscode_duplicate_reads": vscode_dup_candidates,
        },
        "annotations": {
            "present": ann_present,
            "files": ann_files,
            "verdict_counts": verdict_counts,
            "bad_sessions": bad_sessions,
        },
        "unknowns": unknowns,
        "limits": {"max_record_bytes": MAX_RECORD_BYTES, "skipped_oversized": skipped_oversized},
    }
    return result, 0


def main(argv=None):
    _reconfigure_utf8()
    parser = argparse.ArgumentParser(
        description="対象スキルのセッション記録を読み、ふりかえりの事実を JSON で出す (読み取り専用)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("skill", help="対象スキル (名前、またはスキルフォルダ / SKILL.md へのパス)")
        p.add_argument(
            "--workspace",
            action="append",
            default=None,
            help="ワークスペースのルート (複数指定可。既定はカレントディレクトリ)",
        )
        p.add_argument("--home", default=None, help="ホームディレクトリの差し替え (テスト用)")
        p.add_argument("--copilot-dir", default=None, help="Copilot CLI の session-state フォルダの差し替え")
        p.add_argument("--kiro-home", default=None, help="Kiro のホーム (~/.kiro) の差し替え")
        p.add_argument("--vscode-storage", default=None, help="VS Code の workspaceStorage フォルダの差し替え")

    p_collect = sub.add_parser("collect", help="事実を収集して JSON で出す")
    add_common(p_collect)
    p_collect.add_argument("--since", default=None, help="対象期間の開始日 (YYYY-MM-DD)")
    p_collect.add_argument("--until", default=None, help="対象期間の終了日 (YYYY-MM-DD)")
    p_collect.add_argument(
        "--source",
        action="append",
        choices=list(ALL_SOURCES),
        default=None,
        help="記録源の限定 (複数指定可。既定は全て)",
    )

    p_locate = sub.add_parser("locate", help="対象スキルの置き場所だけを解決する")
    add_common(p_locate)

    args = parser.parse_args(argv)

    if args.command == "locate":
        home = os.path.abspath(os.path.expanduser(args.home)) if args.home else os.path.expanduser("~")
        workspaces = [os.path.abspath(os.path.expanduser(w)) for w in (args.workspace or [])] or [os.getcwd()]
        skill_dir, searched = resolve_skill(args.skill, workspaces, home)
        if skill_dir is None:
            print(
                json.dumps(
                    {"ok": False, "error": "skill_not_found", "skill_arg": args.skill, "searched": searched},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2
        facts = skill_facts(skill_dir)
        print(
            json.dumps(
                {
                    "ok": True,
                    "name": facts["name"],
                    "dir": facts["dir"],
                    "skill_md": facts["skill_md"],
                    "version": facts["version"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "collect":
        result, code = collect_facts(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return code
    return 2


if __name__ == "__main__":
    sys.exit(main())

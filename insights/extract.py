#!/usr/bin/env python3
"""Pull the owner's turns out of this host's Claude Code transcripts (~/.claude/projects).

Run on each host by insights.py as `python3 - <since>` with this file on stdin, so nothing is installed there.
Prints one JSON object: {"host_home", "events": [...], "files": {file: per-session counts}}.
Only sessions modified after <since> (epoch seconds) are read. Sessions run by `claude -p` (task reviews, watchers,
the classifier itself) and subagent transcripts are skipped. Secrets are masked before anything leaves the host.
Python 3.9+, stdlib only.
"""
import glob, json, os, re, sys

HOME = os.path.expanduser("~")
SINCE = float(sys.argv[1]) if len(sys.argv) > 1 else 0
# prompts written by the owner's own automation, not typed: counted apart, never classified
AUTOMATED = re.compile(r"^(\[Ask AI waker\]|You answer the admins|Task from the board|You review one short personal task"
                       r"|<teammate-message|\[room\]|\[switchboard\]|<channel)")
SECRET = [
    (re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9_-]{16,}"), "<key>"),
    (re.compile(r"\b(ghp|gho|github_pat|xox[abp])_[A-Za-z0-9_]{16,}"), "<token>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<key>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "<key>"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 <token>"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:api[_-]?key|token|secret|passw(?:or)?d|pwd))(\s*[=:]\s*)(['\"]?)[^\s'\"]{4,}"), r"\1\2\3<secret>"),
    (re.compile(r"(\bmysql\b[^\n]*?\s-p)\S+"), r"\1<secret>"),
    (re.compile(r"(\bsshpass\s+-p\s*)\S+"), r"\1<secret>"),
    (re.compile(r"\b[A-Za-z0-9+/]{48,}={0,2}"), "<blob>"),
]


def mask(s):
    for rx, rep in SECRET:
        s = rx.sub(rep, s)
    return s


def text_of(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return ""


def where(cwd):
    """The working folder relative to the home folder, e.g. workspace/case-demos/email."""
    if cwd and cwd.startswith(HOME):
        return cwd[len(HOME):].lstrip("/") or "~"
    return cwd or ""


def read(path):
    events, counts = [], {"tools": 0, "user_rejects": 0, "auto_denials": 0, "prompts": 0, "automated": 0}
    tool = {}   # tool_use id -> (name, short input, full input)
    last_text, cwd, sdk = "", "", False
    for line in open(path, errors="ignore"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("entrypoint") == "sdk-cli":
            sdk = True
            break
        if d.get("isSidechain"):
            continue
        cwd = d.get("cwd") or cwd
        m = d.get("message")
        if not isinstance(m, dict):
            continue
        ct, base = m.get("content"), {"id": d.get("uuid", ""), "ts": d.get("timestamp", ""), "cwd": where(cwd)}
        if d.get("type") == "assistant" and isinstance(ct, list):
            for x in ct:
                if x.get("type") == "tool_use":
                    counts["tools"] += 1
                    inp = x.get("input") or {}
                    tool[x.get("id")] = (x.get("name", ""), str(inp.get("command") or inp.get("file_path") or json.dumps(inp))[:300], inp)
                elif x.get("type") == "text" and x.get("text"):
                    last_text = x["text"]
            continue
        if d.get("type") != "user" or d.get("isMeta") or d.get("isCompactSummary"):
            continue
        ctx = mask(last_text[-700:])
        if isinstance(ct, str) or (isinstance(ct, list) and not any(x.get("type") == "tool_result" for x in ct if isinstance(x, dict))):
            t = text_of(ct).strip()
            if not t or t.startswith(("<local-command", "<bash-std", "<task-notification", "Caveat:", "<system-reminder", "<command-")):
                continue
            if "[Request interrupted" in t:
                events.append(dict(base, kind="interrupt", text="(interrupted)", ctx=ctx))
            elif AUTOMATED.match(t):
                counts["automated"] += 1
            else:
                counts["prompts"] += 1
                events.append(dict(base, kind="prompt", text=mask(t[:1500]), ctx=ctx))
            continue
        for x in ct:
            if not isinstance(x, dict) or x.get("type") != "tool_result":
                continue
            name, short, inp = tool.get(x.get("tool_use_id"), ("?", "", {}))
            c = text_of(x.get("content"))
            if name == "AskUserQuestion":
                events.append(dict(base, kind="answer", text=mask(c[:1200]), ctx=mask(json.dumps(inp.get("questions", ""), ensure_ascii=False)[:1200])))
            elif name == "ExitPlanMode" and x.get("is_error"):
                events.append(dict(base, kind="plan_reject", text=mask(c[:1200]), ctx=ctx))
            elif x.get("is_error") and "doesn't want to proceed" in c:
                counts["user_rejects"] += 1
                said = c.split("the user said:", 1)[1].strip() if "the user said:" in c else ""
                events.append(dict(base, kind="reject", text=mask(said[:800]), ctx=mask(f"{name}: {short}")))
            elif x.get("is_error") and "denied by the Claude Code auto mode classifier" in c:
                counts["auto_denials"] += 1
    if sdk:
        return [], None
    return events, counts


def main():
    out = {"host_home": HOME, "events": [], "files": {}}
    for f in glob.glob(os.path.join(HOME, ".claude", "projects", "*", "*.jsonl")):
        try:
            if os.path.getmtime(f) <= SINCE:
                continue
        except OSError:
            continue
        ev, counts = read(f)
        if counts is None:
            continue
        sid = os.path.basename(f)[:-6]
        for e in ev:
            e["session"] = sid
        out["events"] += ev
        out["files"][sid] = counts
    json.dump(out, sys.stdout, ensure_ascii=False)


main()

"""Read-only Codex session probe, also sent verbatim to SSH hosts by the app.

Writer locks identify live sessions; persisted files alone are never presence.
Rollouts are an internal format. Unknown activity stays unknown, never idle.
"""
import datetime
import glob
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path


def timestamp(value):
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def reverse_records(path):
    """Read complete JSONL records newest first, ignoring a partially written tail."""
    with open(path, "rb") as stream:
        stream.seek(0, 2)
        pos = stream.tell()
        pending = b""
        while pos:
            size = min(pos, 65536)
            pos -= size
            stream.seek(pos)
            chunks = (stream.read(size) + pending).split(b"\n")
            pending = chunks[0]
            for raw in reversed(chunks[1:]):
                try:
                    yield json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    pass
        try:
            yield json.loads(pending)
        except (ValueError, UnicodeDecodeError):
            pass


def live_writers(root):
    locks = list((root / "thread-writer-locks").glob("*.lock"))
    paths = {os.path.realpath(str(p)): p.stem for p in locks if not p.name.startswith(".")}
    found = {}
    if not paths:
        return found
    if os.path.isdir("/proc"):
        for fd in glob.iglob("/proc/[0-9]*/fd/*"):
            try:
                target = os.path.realpath(fd)
                if target in paths:
                    found[paths[target]] = int(fd.split("/")[2])
            except OSError:
                pass
    else:
        try:
            result = subprocess.run(["lsof", "-F", "pn", "--"] + list(paths),
                                    capture_output=True, text=True, timeout=3)
            pid = None
            for line in result.stdout.splitlines():
                if line.startswith("p"):
                    pid = int(line[1:])
                elif line.startswith("n") and pid:
                    cid = paths.get(os.path.realpath(line[1:]))
                    if cid:
                        found[cid] = pid
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return found


def codex_panes(root, live, rows):
    """Match live threads to foreground Codex clients, never the shared writer daemon."""
    if not live:
        return {}
    fmt = "#{pane_id}\t#{pane_current_command}\t#{pane_current_path}\t#{pane_title}"
    try:
        output = subprocess.run(["tmux", "list-panes", "-a", "-F", fmt],
                                capture_output=True, encoding="utf-8", errors="replace",
                                timeout=2, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return {}

    # The state DB title is often the first prompt. The TUI displays the latest
    # thread name from the append-only session index, even after a rename.
    names = {}
    try:
        for record in reverse_records(root / "session_index.jsonl"):
            if not isinstance(record, dict):
                continue
            cid = record.get("id")
            if isinstance(cid, str) and cid in live:
                names.setdefault(cid, record.get("thread_name"))
                if len(names) == len(live):
                    break
    except OSError:
        pass

    by_title = {}
    for cid in live:
        if cid not in rows:
            continue
        _, cwd, title = rows[cid]
        name = names.get(cid) or title
        if not cwd or not isinstance(name, str) or not name.strip():
            continue
        directory = os.path.realpath(cwd)
        for label in (name, name + " | " + os.path.basename(directory)):
            by_title.setdefault((directory, label), set()).add(cid)

    matches = {}
    for line in output.splitlines():
        fields = line.split("\t", 3)
        if len(fields) != 4:
            continue
        pane, command, cwd, title = fields
        if command != "codex" or not re.fullmatch(r"%[0-9]+", pane) or not cwd:
            continue
        # Busy Codex titles start with a rotating braille spinner.
        title = re.sub(r"^[\u2800-\u28ff]\s+", "", title)
        candidates = by_title.get((os.path.realpath(cwd), title), set())
        if len(candidates) == 1:
            matches.setdefault(next(iter(candidates)), set()).add(pane)
    return {cid: next(iter(panes)) for cid, panes in matches.items() if len(panes) == 1}


def activity_and_limits(path):
    state, since, limits = "unknown", None, {}
    now = time.time()
    lifecycle = False
    for record in reverse_records(path):
        if not isinstance(record, dict):
            continue
        payload = record.get("payload") or {}
        if not isinstance(payload, dict) or record.get("type") != "event_msg":
            continue
        event = payload.get("type")
        # A premium-only or partial event must not mask earlier account windows.
        quota = payload.get("rate_limits")
        if isinstance(quota, dict) and quota.get("limit_id") in (None, "codex"):
            ts = timestamp(record.get("timestamp"))
            for key in ("primary", "secondary"):
                w = quota.get(key)
                if not isinstance(w, dict) or ts is None:
                    continue
                minutes = w.get("window_minutes")
                label = "five_hour" if minutes == 300 else "seven_day" if minutes == 10080 else None
                pct, reset = w.get("used_percent"), w.get("resets_at")
                if (label and isinstance(pct, (int, float)) and 0 <= pct <= 100
                        and isinstance(reset, (int, float)) and reset > now):
                    limits.setdefault(label, dict(used_percentage=pct, resets_at=reset, observed_at=ts))
        if not lifecycle and event in ("task_started", "task_complete", "task_completed", "turn_aborted"):
            state = "busy" if event == "task_started" else "idle"
            since = timestamp(record.get("timestamp"))
            lifecycle = True
        if lifecycle:
            # Once only the short window is missing, stop at five hours.
            age = now - (timestamp(record.get("timestamp")) or now)
            horizon = 5 * 3600 if "seven_day" in limits else 7 * 86400
            if len(limits) == 2 or age > horizon:
                break
    return state, since, limits


def collect():
    root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser().resolve()
    if not root.is_dir():
        return
    live = live_writers(root)
    rows = {}
    # Select only display metadata, never prompts, credentials, or tool output.
    databases = sorted(root.glob("state_*.sqlite"), key=lambda p: int(re.search(r"(\d+)\.sqlite$", p.name)[1]), reverse=True)
    for database in databases:
        try:
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.5) as db:
                for row in db.execute("SELECT id, rollout_path, cwd, title FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT 1000"):
                    rows[row[0]] = row[1:]
            break
        except (sqlite3.Error, ValueError):
            continue
    # Older installations without the state DB still have rollout metadata.
    if any(cid not in rows for cid in live) or not rows:
        paths = sorted((root / "sessions").glob("**/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in paths:
            try:
                with path.open() as stream:
                    meta = json.loads(stream.readline()).get("payload", {})
                cid = meta.get("id")
                if cid:
                    rows.setdefault(cid, (str(path), meta.get("cwd", ""), ""))
            except (OSError, ValueError):
                pass
    panes = codex_panes(root, live, rows)
    # Only read live sessions plus a few recent rollouts for account quota.
    candidates = list(live) + [cid for cid in list(rows)[:8] if cid not in live]
    windows = {}
    for cid in candidates:
        if cid not in rows:
            continue
        path, cwd, title = rows[cid]
        try:
            state, since, limits = activity_and_limits(path)
        except (OSError, ValueError, TypeError):
            continue
        for label, window in limits.items():
            if label not in windows or window["observed_at"] > windows[label]["observed_at"]:
                windows[label] = window
        if cid not in live:
            continue
        name = os.path.basename(cwd.rstrip("/")) or cid[:8]
        if cwd == str(Path.home()):
            name = "~"
        obj = dict(pid=live[cid], sessionId=cid, name=name, status=state,
                   tmux=panes.get(cid), cwd=cwd, statusUpdatedAt=since * 1000 if since else None,
                   entrypoint="codex")
        clean_title = (title or "").replace("\n", " ").replace("\t", " ")
        print(json.dumps(obj, separators=(",", ":")) + "\t" + clean_title)
    if windows:
        ts = max(w["observed_at"] for w in windows.values())
        print("CODEX_USAGE\t" + str(ts) + "\t" + json.dumps({"rate_limits": windows}, separators=(",", ":")))


if __name__ == "__main__":
    collect()

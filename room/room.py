#!/usr/bin/env python3
"""room: let Claude Code and Codex sessions message each other through the switchboard room server.

Run `room help` for the commands. Hooks call `room hook <Event>`. They print nothing (no tokens) unless
there is something to deliver, and never fail the session.
Config: ~/.config/switchboard/room.json {"url": "http://<server>:8766", "token": "...", "host": "<label>"}
(`room join <url> <token> [--host NAME]` writes it and installs the hooks). Python 3.9+, stdlib only.
"""
__version__ = "0.2.4"

import glob, json, os, re, socket, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path

CFG_PATH = Path(os.environ.get("ROOM_CONFIG") or Path.home() / ".config" / "switchboard" / "room.json")
CACHE = Path.home() / ".cache" / "switchboard"
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
AGY_EDIT_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
INBOX_EVERY = 15          # seconds between inbox checks from PostToolUse
INBOX_PAGE = 20      # messages `room inbox` prints (and marks read) at a time
PKG = "switchboard-room"
CHECK_EVERY = 12 * 3600   # seconds between PyPI checks for a newer room


def _exe():
    """This command's own path (pipx/uv tool, the deploy.sh symlink, or room.py itself), so hooks and hints call it."""
    p = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if not os.path.basename(p).startswith("room"):
        import shutil
        p = shutil.which("room") or str(Path.home() / ".local" / "bin" / "room")
    return p


EXE = _exe()
ROOM = "~" + EXE[len(str(Path.home())):] if EXE.startswith(str(Path.home()) + os.sep) else EXE

def cfg():
    try:
        return json.loads(CFG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def api(method, path, body=None, timeout=4):
    c = cfg()
    if not c.get("url"):
        raise RuntimeError(f"not configured: {CFG_PATH}")
    req = urllib.request.Request(c["url"].rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + c.get("token", ""), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", str(e))
        except ValueError:
            msg = str(e)
        raise RuntimeError(msg)


def host_label():
    return cfg().get("host") or socket.gethostname().split(".")[0]


# ---- this session -------------------------------------------------------------------------------------
# Encode the client in the mailbox ID so existing servers can route it and short ID prefixes still work.
CODEX_SUFFIX = "-codex"
AGY_SUFFIX = "-agy"


def prefixed_name(sid, prefix, suffix):
    raw = sid.removesuffix(suffix)
    return f"{prefix}-{raw[:8]}-{raw[-8:]}"


def session_address(sid):
    if sid.startswith("human:") or sid.endswith(CODEX_SUFFIX) or sid.endswith(AGY_SUFFIX):
        return sid
    return sid[:8]


def _claude_dir():
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d).expanduser() if d else Path.home() / ".claude"


def registry():
    out = {}
    for f in glob.glob(str(_claude_dir() / "sessions" / "*.json")):
        try:
            d = json.loads(Path(f).read_text())
            out[int(d.get("pid") or Path(f).stem)] = d
        except (OSError, ValueError):
            pass
    return out


def current_session():
    """Identify this Codex/Antigravity session or look up the parent Claude Code process."""
    if os.environ.get("ROOM_SESSION"):
        return {"sessionId": os.environ["ROOM_SESSION"], "cwd": None, "name": ""}   # keep its registered folder
    if os.environ.get("CODEX_THREAD_ID"):
        sid = os.environ["CODEX_THREAD_ID"] + CODEX_SUFFIX
        return {"sessionId": sid, "cwd": None, "name": prefixed_name(sid, "codex", CODEX_SUFFIX)}
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        sid = os.environ["ANTIGRAVITY_CONVERSATION_ID"] + AGY_SUFFIX
        return {"sessionId": sid, "cwd": None, "name": prefixed_name(sid, "agy", AGY_SUFFIX)}
    reg, pid = registry(), os.getppid()
    for _ in range(12):
        if pid in reg:
            return reg[pid]
        try:
            pid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip() or 0)
        except ValueError:
            pid = 0
        if pid <= 1:
            break
    return None


def session_name(sid):
    for d in registry().values():
        if d.get("sessionId") == sid:
            return d.get("name") or ""
    return ""


def git_top(path):
    d = path if os.path.isdir(path) else os.path.dirname(path)
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    try:
        r = subprocess.run(["git", "-C", d or "/", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=2)
        return r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def repo_id(top):
    """Same ids as the repo map: the path below a `workspace` folder, else the folder name."""
    if not top:
        return ""
    parts = Path(top).parts
    if "workspace" in parts:
        i = len(parts) - 1 - parts[::-1].index("workspace")
        rest = parts[i + 1:]
        if rest:
            return "/".join(rest)
    return Path(top).name


def me(required=True):
    s = current_session()
    if s:
        return s["sessionId"], s.get("name") or "", s.get("cwd")
    if required:
        # Outside an agent session, your shell is "you@<host>".
        return "human:" + host_label(), "you", os.getcwd()
    return None, "", os.getcwd()


def register(sid, name, cwd, *, timeout=4, **extra):
    body = {"session": sid, "host": host_label(), "name": name, "version": __version__}
    if cwd:
        body.update(cwd=cwd, repo=repo_id(git_top(cwd)))
    body.update(extra)
    return api("POST", "/seen", body, timeout=timeout)


# ---- formatting -------------------------------------------------------------------------------------------
def ago(ts):
    s = int(time.time() - (ts or 0))
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h" if s < 86400 else f"{s // 86400}d"


def who_str(m):
    name = m.get("sender_name") or (m.get("sender") or "")[:8]
    return f"{name}@{m['sender_host']}" if m.get("sender_host") else name


def fmt_messages(msgs, sid, header=True):
    if not msgs:
        return ""
    lines = [f"[room] {len(msgs)} new message(s) from other sessions:"] if header else []
    for m in msgs:
        via = f" via link {m['link']}" if m.get("link") else ""
        re_ = f" (re #{m['reply_to']})" if m.get("reply_to") else ""
        lines.append(f"#{m['id']} {m['kind']} from {who_str(m)}{via}{re_}, {ago(m['ts'])} ago:")
        lines += ["  " + l for l in m["body"].splitlines()]
    asks = [m for m in msgs if m["kind"] == "ask"]
    if asks:
        a = asks[0]
        to = session_address(a["sender"])
        lines.append(f'Answer with: {ROOM} send {to} --re {a["id"]} "<short answer>"'
                     " (if you can't answer now, say when you will).")
    else:
        rs = [m for m in msgs if m["kind"] == "reply" and not m["sender"].startswith("human:")]
        if rs:
            r = rs[-1]
            lines.append(f'Only if the topic needs more: {ROOM} send {session_address(r["sender"])} --re {r["id"]} "…" '
                         "(the other side waits for it). If it is done, don't reply.")
    return "\n".join(lines)


# ---- versions and updates ---------------------------------------------------------------------------------
def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:3])


def deployed():
    """Installed by switchboard's deploy.sh (a copy under ~/.local/share/switchboard), not from PyPI."""
    return os.path.realpath(EXE).startswith(str(Path.home() / ".local" / "share" / "switchboard") + os.sep)


def latest_cached():
    try:
        return json.loads((CACHE / "latest.json").read_text())
    except (OSError, ValueError):
        return {}


def check_latest():
    """Ask PyPI for the newest version; cached in ~/.cache/switchboard/latest.json. Runs detached from hooks."""
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{PKG}/json", timeout=10) as r:
            v = json.loads(r.read())["info"]["version"]
        CACHE.mkdir(parents=True, exist_ok=True)
        (CACHE / "latest.json").write_text(json.dumps({"version": v, "ts": time.time()}))
    except Exception:
        CACHE.mkdir(parents=True, exist_ok=True)   # retry after CHECK_EVERY anyway; never in a session's way
        (CACHE / "latest.json").write_text(json.dumps(dict(latest_cached(), ts=time.time())))


def update_notice():
    """One line for SessionStart when PyPI has a newer room: once per machine per version, so only one session acts."""
    if deployed():
        return ""
    c = latest_cached()
    if time.time() - c.get("ts", 0) > CHECK_EVERY:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_check-latest"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    v = c.get("version")
    if not v or vtuple(v) <= vtuple(__version__):
        return ""
    mark = CACHE / f"notified-{v}"
    if mark.exists():
        return ""
    mark.touch()
    return (f"[room] room {v} is out (this machine has {__version__}). Run `{ROOM} update` once now, then carry on; "
            "other sessions on this machine are not told.")


def update_cmd():
    """The command that upgrades this install, as a list, or None for a deploy.sh copy."""
    import shutil
    pre = Path(sys.prefix)
    if (pre / "pipx_metadata.json").exists() and shutil.which("pipx"):
        return ["pipx", "upgrade", PKG]
    if (pre / "uv-receipt.toml").exists() and shutil.which("uv"):
        return ["uv", "tool", "install", PKG + "@latest"]   # `uv tool upgrade` would keep an install-time pin
    if subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True).returncode == 0:
        return [sys.executable, "-m", "pip", "install", "-U", PKG]
    if shutil.which("uv"):
        return ["uv", "pip", "install", "-U", "--python", sys.executable, PKG]
    raise RuntimeError(f"can't tell how room was installed ({sys.prefix}); upgrade {PKG} with the tool you used")


def exclusive_lock(path, *, blocking=True):
    """Hold an exclusive lock until the returned file is closed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                if blocking:
                    raise
                raise BlockingIOError("lock already held") from exc
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return lock
    except BaseException:
        lock.close()
        raise


def cmd_update(a):
    if deployed():
        return print("room here is a copy from switchboard's deploy.sh: it is updated by running room/deploy.sh on the "
                     "machine with the switchboard repo, not from PyPI.")
    with exclusive_lock(CACHE / "update.lock"):
        cmd = update_cmd()
        print("running: " + " ".join(cmd))
        r = subprocess.run(cmd)
        if r.returncode:
            raise RuntimeError(f"upgrade failed (exit {r.returncode})")
    new = subprocess.run([EXE, "--version"], capture_output=True, text=True).stdout.strip()
    if new == f"room {__version__}":
        latest = latest_cached().get("version")
        print(f"still room {__version__}" + (f" (PyPI has {latest}: the installer kept the old version, perhaps a "
                                              f"version pin; reinstall with: {' '.join(cmd)})" if latest and
                                              vtuple(latest) > vtuple(__version__) else ": already the newest."))
    else:
        print(f"{new or 'room'} installed (was {__version__}). Hooks pick it up on their next call; nothing to restart.")


# ---- hooks ----------------------------------------------------------------------------------------------
def emit(event, text, client="claude"):
    if not text:
        return
    if client == "agy":
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]}))
    else:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))


def _record_touch(sid, path):
    top = git_top(path) if path else None
    if not top:
        return []
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(top))
    r = api("POST", "/touch", {"session": sid, "repo": repo_id(top), "path": rel})
    return [f"[room] Heads-up: {o['name']}@{o['host']} also edited {repo_id(top)}/{rel} {ago(o['ts'])} ago. "
            f"If your changes could clash, tell it: {ROOM} send {session_address(o['session'])} \"…\""
            for o in r.get("others", [])]


def _poll_inbox(sid, force=False):
    stamp = CACHE / f"inbox-{sid}"
    if force or not stamp.exists() or time.time() - stamp.stat().st_mtime > INBOX_EVERY:
        CACHE.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        return fmt_messages(api("GET", f"/inbox?session={sid}"), sid)
    return ""


def fork_parent(path, sid):
    """The session a forked transcript was copied from: copied replies keep the id of the session that asked for them.
    None if that can't be told, or not yet (Claude Code may write the file only when the first turn ends)."""
    parent = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"requestSessionId"' in line or '"session_id"' in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    old = r.get("requestSessionId") or r.get("session_id")
                    if isinstance(old, str) and old != sid:
                        parent = old
    except (OSError, TypeError):
        pass
    return parent


def _take_over(event, data, sid, cwd):
    """A forked session joins the old one's links and gets its mail. Tried at each event until the parent is known."""
    mark = CACHE / f"fork-{sid}"
    if event == "SessionStart":
        # a scripted `claude -p --fork-session` ends right away: the mail stays with the session it was forked from
        if data.get("source") != "fork" or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
            return
        CACHE.mkdir(parents=True, exist_ok=True)
        mark.touch()
    elif not mark.exists():
        return
    parent = fork_parent(data.get("transcript_path"), sid)
    if parent:
        register(sid, session_name(sid), cwd, parent=parent)
    if parent or event == "Stop":
        mark.unlink(missing_ok=True)


def hook(event, client="claude"):
    try:
        data = json.loads(sys.stdin.read() or "{}")
        codex, agy = client == "codex", client == "agy"
        sid = data.get("conversationId") if agy else data.get("session_id")
        if not sid or not cfg().get("url"):
            return
        cwd = data.get("cwd") or os.getcwd()
        name = ""
        if codex:
            sid += CODEX_SUFFIX
            name = prefixed_name(sid, "codex", CODEX_SUFFIX)
        elif agy:
            sid += AGY_SUFFIX
            name = prefixed_name(sid, "agy", AGY_SUFFIX)
        if event == "SessionEnd":
            register(sid, name or session_name(sid), cwd, ended=True, timeout=2 if codex else 4)
            return
        # sessions that were already running when the hooks were installed register on their first event
        mark = CACHE / f"reg-{sid}-{__version__}{'-' + name if name else ''}"
        if event == "SessionStart" or not mark.exists():
            register(sid, name or session_name(sid), cwd)
            if event != "SessionStart":
                CACHE.mkdir(parents=True, exist_ok=True)
                mark.touch()
        if client == "claude":
            _take_over(event, data, sid, cwd)
        if event == "SessionStart":
            repo = repo_id(git_top(cwd))
            links = [l for l in api("GET", "/links") if any(m["member"] in ("s:" + sid, "r:" + repo) for m in l["members"])]
            if codex:
                text = [f"[room] Use `{ROOM} who` to find Codex and Claude Code sessions and `{ROOM} send` to message them. "
                        f"Messages arrive during a turn or at your next prompt. For idle wake-up use `{ROOM} listen --wake` in the background when requested. Run `{ROOM} help` when you need it."]
            elif agy:
                text = [f"[room] Use `{ROOM} who` to find Antigravity, Codex and Claude Code sessions and `{ROOM} send` to message them. "
                        f"Messages arrive during a turn or at your next prompt. Run `{ROOM} help` when you need it. "
                        f"If the user wants this session reachable while idle, keep `{ROOM} listen` running as a background command."]
            else:
                text = [f"[room] Use Claude Code's SendMessage for reachable Claude peers and `{ROOM}` for Codex, "
                        f"other Claude sessions, links and repo:/host:/all. Run `{ROOM} help` only when you need to. "
                        f"If the user wants this session reachable while idle, keep `{ROOM} listen` running in the background."]
            text[0] += f" Keep TODO.md in `{ROOM} todo format` and use `{ROOM} todo`."
            for l in links:
                text.append(f"[room] This session is in link `{l['name']}`: {l['purpose']}. Tell it (`{ROOM} send link:{l['name']} \"…\"`) "
                            "when you change something its members rely on.")
            try:
                n = update_notice()
                if n:
                    text.append(n)
            except Exception:
                pass
            msgs = api("GET", f"/inbox?session={sid}")
            if msgs:
                text.append(fmt_messages(msgs, sid))
            emit(event, "\n".join(text), client)
        elif event == "UserPromptSubmit":
            emit(event, fmt_messages(api("GET", f"/inbox?session={sid}"), sid), client)
        elif event == "PreInvocation" and agy:
            out = []
            pending = CACHE / f"touch-{sid}.txt"
            if pending.exists():
                try:
                    t = pending.read_text().strip()
                    pending.unlink()
                    if t:
                        out.append(t)
                except OSError:
                    pass
            m = _poll_inbox(sid, force=(data.get("invocationNum", 0) == 0))
            if m:
                out.append(m)
            emit(event, "\n".join(out), client)
        elif event == "PostToolUse":
            if agy:
                tc = data.get("toolCall") or {}
                if tc.get("name") in AGY_EDIT_TOOLS:
                    args = tc.get("args") or {}
                    path = args.get("TargetFile") or args.get("AbsolutePath") or args.get("Path") or args.get("file_path")
                    notices = _record_touch(sid, path)
                    if notices:
                        CACHE.mkdir(parents=True, exist_ok=True)
                        with open(CACHE / f"touch-{sid}.txt", "a") as f:
                            f.write("\n".join(notices) + "\n")
                return   # Antigravity PostToolUse cannot inject context; PreInvocation delivers queued notices
            out = []
            if data.get("tool_name") in EDIT_TOOLS:
                args = data.get("tool_input") or {}
                out.extend(_record_touch(sid, args.get("file_path") or args.get("notebook_path")))
            m = _poll_inbox(sid)
            if m:
                out.append(m)
            emit(event, "\n".join(out), client)
        elif event == "Stop":
            if agy and data.get("terminationReason", "NO_TOOL_CALL") != "NO_TOOL_CALL":
                return
            # questions and answers shouldn't wait for the next prompt: keep the turn going once to handle them
            msgs = api("GET", f"/inbox?session={sid}&kinds=ask,reply")
            if msgs:
                reason = fmt_messages(msgs, sid) + "\nHandle these, then finish your turn as you were going to."
                print(json.dumps({"decision": "continue" if agy else "block", "reason": reason}))
    except Exception:
        pass   # the room being down must never get in a session's way


# ---- commands -------------------------------------------------------------------------------------------
def cmd_who(a):
    show_all = a.all
    unread = api("GET", "/unread")
    sessions = [s for s in api("GET", "/sessions") if not s["id"].startswith("human:")]
    prefixes = {}
    for s in sessions:
        prefixes.setdefault(s["id"][:8], []).append(s["id"])
    rows = [s for s in sessions if
            (show_all or s["state"] != "exited" or s["last_seen"] > time.time() - 86400)]
    # grouped by host (hosts with a live session first, then the most recently active); in a host live, quiet,
    # exited, each newest first
    rank = {"live": 0, "quiet": 1}
    hosts = {}
    for s in rows:
        hosts.setdefault(s["host"], []).append(s)
    for g in hosts.values():
        g.sort(key=lambda s: (rank.get(s["state"], 2), -(s["last_seen"] or 0)))
    groups = sorted(hosts.items(), key=lambda kv: (rank.get(kv[1][0]["state"], 2),
                                                    -max(s["last_seen"] or 0 for s in kv[1])))
    for i, (host, g) in enumerate(groups):
        live = sum(s["state"] == "live" for s in g)
        print(("\n" if i else "") + f"{host}  ({live} live, {len(g)} shown)")
        for s in g:
            u = unread.get(s["id"], 0)
            sid = s["id"]
            short = sid[:8]
            peers = prefixes[short]
            while short != sid and any(other != sid and other.startswith(short) for other in peers):
                short = sid[:len(short) + 1]
            print(f"  {(s['name'] or short) + '@' + s['host']:<34} {short:<8}  {s['repo'] or '-':<28} "
                  f"{s.get('version') or '?':<6} {s['state']:<6} {ago(s['last_seen']):>4}{'  ✉' + str(u) if u else ''}"
                  f"{'  (' + ', '.join(s['polling']) + ')' if s.get('polling') else ''}"
                  f"{'  [' + ', '.join(s['links']) + ']' if s['links'] else ''}{'  → ' + s['next'][:8] if s.get('next') else ''}{'  — ' + s['status'] if s['status'] else ''}")
    if not rows:
        print("(no sessions yet)")


def cmd_send(a):
    re_ = a.re
    sid, name, cwd = me()
    codex = sid.endswith(CODEX_SUFFIX)
    agy = sid.endswith(AGY_SUFFIX)
    if not codex and not agy and not sid.startswith("human:") and not re_ and not a.local and ":" not in a.to and a.to.lower() != "all":
        try:
            t = find_session(a.to)
        except Exception:
            t = None   # let the server resolve it (or say it can't)
        if t and t["id"] != sid and not t["id"].endswith((CODEX_SUFFIX, AGY_SUFFIX)) and t["host"] == host_label():
            print(f"not sent: {t['name'] or t['id'][:8]}@{t['host']} is on this host. Message it with Claude Code's own "
                  f"messaging (SendMessage{', name ' + t['name'] if t['name'] else ''}). Only if it isn't in your peer list (ListAgents), "
                  f"run the same command with --local.")
            sys.exit(1)
    register(sid, name, cwd)
    r = api("POST", "/send", {"session": sid, "to": a.to, "body": " ".join(a.msg),
                              "kind": "reply" if re_ else ("ask" if a.ask else "notify"), "reply_to": re_})
    print(f"sent #{r['id']} to {len(r['recipients'])} session(s)")
    if r.get("held"):   # older servers send no "held"
        print(f"held for {', '.join(r['held'])}: no live session there; the next one to start gets it.")
    if r.get("waiting"):   # its hooks aren't delivering (not installed, not trusted, or failing)
        print(f"{r['waiting']} unread message(s) are waiting for you: run `{ROOM} inbox`.")
    if codex:
        if not re_:
            print(f"if you need the answer now: run `{ROOM} wait {r['id']}` and read its output.")
    elif not re_:
        print(f"if you need the answer: run `{ROOM} wait {r['id']}` as a background command now. It ends when the answer "
              "arrives and wakes this session even if it is idle; without it, you only see the answer at your next prompt.")
    else:
        print(f"if the topic may go on: run `{ROOM} wait {r['id']}` as a background command now, so a follow-up wakes this "
              "session even if it is idle. Skip it when the topic is done.")


def find_session(who):
    """A session as `who` shows it: name@host, name, or id prefix (most recently seen wins)."""
    rows = api("GET", "/sessions")
    for match in (lambda s: s["id"] == who, lambda s: f"{s['name']}@{s['host']}".lower() == who.lower(),
                  lambda s: s["name"] == who, lambda s: len(who) >= 4 and s["id"].startswith(who)):
        hit = [s for s in rows if match(s)]
        if hit:
            return hit[0]
    raise RuntimeError(f"no session matches {who!r} (room who --all)")


def cmd_inbox(a):
    if a.session:   # someone else's unread messages: always a peek, so they still get them
        s = find_session(a.session)
        print(f"unread for {s['name'] or s['id'][:8]}@{s['host']} (peek, still unread for it):")
        return print(fmt_messages(api("GET", f"/inbox?session={s['id']}&mark=0"), s["id"], header=False) or "none")
    sid, _, _ = me()
    msgs = api("GET", f"/inbox?session={sid}" + ("&mark=0" if a.peek else f"&mark=1&limit={INBOX_PAGE}"))
    print(fmt_messages(msgs, sid) or "no unread messages")
    if not a.peek and len(msgs) == INBOX_PAGE:
        print(f"there may be more: run `{ROOM} inbox` again.")


def cmd_ack(a):
    result = api("POST", "/ack", {"session": me()[0], "ids": a.ids})
    print(f"Marked {result['marked']} deliveries read")


def cmd_reconcile(a):
    rows = api("POST", "/reconcile", {"apply": a.apply})
    by_session = {}
    for row in rows:
        by_session.setdefault(row["session"], []).append(str(row["msg"]))
    for sid, ids in by_session.items():
        print(f"{sid} ({len(ids)}) " + " ".join(ids))
    print(f"{'Marked' if a.apply else 'Would mark'} {len(rows)} deliveries read")


def _reconcile(p):
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="preview matches without changing receipts")
    mode.add_argument("--apply", action="store_true", help="mark matching deliveries read across all sessions")


def cmd_wait(a):
    timeout = a.timeout
    sid, _, _ = me()
    end = time.time() + timeout
    while time.time() < end:
        rows = api("GET", f"/wait?id={a.id}&session={sid}&timeout={min(600, end - time.time())}", timeout=620)
        if rows:
            print(fmt_messages(rows, sid))
            return
    print(f"no answer to #{a.id} after {int(timeout)}s")
    sys.exit(1)


def cmd_listen(a):
    """Long-poll for a message and print it. In Claude Code, a background listener can wake the session."""
    sid, name, cwd = me()
    try:
        register(sid, name, cwd)   # so `who` and `inbox --session` know it by name even if it runs from a shell
    except Exception:
        pass
    CACHE.mkdir(parents=True, exist_ok=True)
    stem = "listen-" + sid.replace(":", "_")
    if sys.platform == "win32":
        # os.kill(pid, 0) can terminate the process on Windows.
        try:
            lock = exclusive_lock(CACHE / (stem + ".lock"), blocking=False)
        except BlockingIOError:
            return print("already listening for this session; nothing to do.")
        with lock:
            return listen_loop(a, sid)
    pidf = CACHE / (stem + ".pid")
    try:
        old = int(pidf.read_text())
        os.kill(old, 0)
        if old != os.getpid():
            return print(f"already listening for this session (pid {old}); nothing to do.")
    except (OSError, ValueError):
        pass
    pidf.write_text(str(os.getpid()))
    try:
        return listen_loop(a, sid)
    finally:
        try:
            if int(pidf.read_text()) == os.getpid():
                pidf.unlink()
        except (OSError, ValueError):
            pass


def listen_loop(a, sid):
    kinds = "" if a.all else "&kinds=ask,reply"
    while True:
        try:
            rows = api("GET", f"/listen?session={sid}{kinds}&timeout=600", timeout=630)
        except Exception:
            time.sleep(15)   # server down or restarting: wait quietly, never exit
            continue
        if rows:
            print(fmt_messages(rows, sid))
            flags = " --all" if a.all else ""
            background = " as a background command" if not sid.endswith(CODEX_SUFFIX) else ""
            print(f"Handle it, then run `{ROOM} listen{flags}`{background} again to keep listening.")
            return


def cmd_status(a):
    sid, name, cwd = me()
    register(sid, name, cwd, status=" ".join(a.text))
    print("status set")


def cmd_link_list(a):
    for l in api("GET", "/links"):
        print(f"{l['name']}: {l['purpose']}")
        for m in l["members"]:
            print(f"    {m['member']}{'  watch ' + ' '.join(m['watch']) if m['watch'] else ''}")
        print(f"    live sessions now: {len(l['sessions'])}")


def cmd_link_create(a):
    sid, sname, cwd = me()
    register(sid, sname, cwd)
    api("POST", "/link", {"op": "create", "name": a.name, "purpose": " ".join(a.purpose), "session": sid})
    print(f"link {a.name} created; join it with: {ROOM} link join {a.name} [--repo] [--watch 'glob']")


def cmd_link_member(a):
    """join / leave / delete: as this session, or with --repo [REPO] for a whole repo."""
    sid, sname, cwd = me()
    register(sid, sname, cwd)
    if a.repo is not None:
        member = "r:" + (a.repo or repo_id(git_top(cwd or os.getcwd())))
    else:
        member = "s:" + sid
    watch = [w for w in (getattr(a, "watch", None) or []) if w]
    api("POST", "/link", {"op": a.op, "name": a.name, "member": member, "watch": watch})
    print(f"{a.op} {a.name}: {member}{'  watch ' + ' '.join(watch) if watch else ''}")


def cmd_thread(a):
    q = f"?link={a.name}" if a.name else ""
    for m in reversed(api("GET", "/thread" + q)):
        print(f"#{m['id']} {ago(m['ts'])} {m['kind']} {who_str(m)} → {m['to_spec']}{' re #' + str(m['reply_to']) if m['reply_to'] else ''}: {m['body']}")


def _client_hook_path(client):
    if client == "agy":
        return Path.home() / ".gemini" / "config" / "hooks.json"
    if client == "codex":
        codex_home = os.environ.get("CODEX_HOME")
        return (Path(codex_home).expanduser() if codex_home else Path.home() / ".codex") / "hooks.json"
    return _claude_dir() / "settings.json"


def codex_hook_command(args, windows=sys.platform == "win32"):
    """Codex runs a hook through sh -lc, or on Windows through cmd.exe /C or PowerShell -Command, depending on its shell.
    Neither Windows shell runs a single-quoted path, and only cmd runs a double-quoted one: a plain path works in both."""
    import shlex
    if not windows:
        return shlex.join(args)
    if re.fullmatch(r"[\w:\\/.~-]+", args[0]):
        return " ".join(args)
    exe = args[0].replace("'", "''")
    return f"powershell -NoProfile -Command \"& '{exe}' {' '.join(args[1:])}\""


def is_room_hook(command, args):
    """Whether a hook command is room's own for these args, however an earlier version quoted it."""
    m = re.fullmatch(r"""(?:powershell -NoProfile -Command "& )?(['"]?)(.+?)\1 (hook [\w ]+?)"?""", command.strip())
    return bool(m) and re.split(r"[\\/]", m[2])[-1].lower() in ("room", "room.py", "room.exe") and m[3].split() == args


def install_hooks(client=None):
    """Install room hooks (defaults to all detected clients), keeping existing settings and a backup."""
    import shlex

    if client is None:
        found = [c for c in ("claude", "agy", "codex") if _client_hook_path(c).parent.exists()]
        if not found:
            return print("no client config directories found (~/.claude, ~/.gemini/config, ~/.codex); pass --client to force")
        return [install_hooks(c) for c in found]
    if client == "all":
        return [install_hooks(c) for c in ("claude", "agy", "codex")]

    path = _client_hook_path(client)
    if client == "agy":
        settings = json.loads(path.read_text()) if path.exists() else {}
        if path.exists():
            bak = path.with_name(path.name + ".bak-switchboard")
            if not bak.exists():
                bak.write_text(path.read_text())
        h = lambda ev: {"type": "command", "command": shlex.join([EXE, "hook", ev, "agy"]), "timeout": 5}
        settings["switchboard-room"] = {
            "SessionStart": [h("SessionStart")],
            "PreInvocation": [h("PreInvocation")],
            "PostToolUse": [{"matcher": "*", "hooks": [h("PostToolUse")]}],
            "Stop": [h("Stop")],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings, indent=2) + "\n")
        return print(f"room hooks installed in {path}")

    codex = client == "codex"
    settings = json.loads(path.read_text()) if path.exists() else {}
    if path.exists():
        bak = path.with_name(path.name + ".bak-switchboard")
        if not bak.exists():
            bak.write_text(path.read_text())
    hooks = settings.setdefault("hooks", {})
    for event in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"):
        groups = hooks.setdefault(event, [])
        args = ["hook", event] + (["codex"] if codex else [])
        for group in groups[:]:
            for handler in group.get("hooks", [])[:]:
                if is_room_hook(handler.get("command", ""), args):
                    group["hooks"].remove(handler)
                    if not group["hooks"]:
                        groups.remove(group)
        g = {"hooks": [{"type": "command", "command": codex_hook_command([EXE, *args]) if codex else shlex.join([EXE, *args]),
                        "timeout": 3 if codex and event == "SessionEnd" else 5}]}
        if event == "PostToolUse" and not codex:
            g["matcher"] = "*"
        groups.append(g)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")
    print(f"room hooks installed in {path}")
    if codex:
        print("Open Codex and review and trust the room hooks in /hooks (CLI) or Settings > Hooks (desktop).")


def cmd_join(a):
    import getpass
    import urllib.parse
    import room_ui
    url = (a.url if "://" in a.url else "http://" + a.url).rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
        raise RuntimeError("Expected a Room server URL such as http://10.0.0.5:8766")
    servers, _, _ = room_ui.connections(CFG_PATH)
    same = next((k for k, v in servers.items() if v["url"].rstrip("/") == url), None)
    name = a.name or same or ("default" if not servers else parsed.hostname.replace(":", "-").strip("-"))
    room_ui.validate_name(name)
    token = a.token or getpass.getpass("Room token: ").strip()
    entry = {"url": url, "token": token}
    if name in servers:
        if any(servers[name][k] != v for k, v in entry.items()):
            raise RuntimeError(f"Server {name} already exists. Use --name with a new name.")
        entry = servers[name]
    # A bad invitation must never disconnect existing hooks.
    try:
        sessions = room_ui.get(entry, "/sessions")
        if not isinstance(sessions, list):
            raise ValueError
    except (ValueError, OSError) as exc:
        raise RuntimeError(f"Could not join {name}. Check the server address and token. Settings unchanged.") from exc
    room_ui.select(CFG_PATH, name, entry, a.host or host_label())
    print(f"Joined {name} ({len(sessions)} sessions). Open the viewer with room web.")
    install_hooks(a.client)


def cmd_servers(a):
    import room_ui
    servers, active, _ = room_ui.connections(CFG_PATH)
    if not servers:
        print("No saved servers. Try room create NAME or room join URL.")
    for name, server in servers.items():
        print("*" if name == active else " ", name, server["url"], "(hosted here)" if "db" in server else "")


def cmd_use(a):
    import room_ui
    room_ui.select(CFG_PATH, a.name)
    print(f"CLI and hooks now use {a.name}.")


def cmd_web(a):
    import room_ui
    room_ui.web(CFG_PATH, a.port)


def named_server(a, create):
    import room_ui, room_server, secrets
    servers, _, _ = room_ui.connections(CFG_PATH)
    name = a.name
    room_ui.validate_name(name)
    if create:
        if name in servers:
            raise RuntimeError(f"Server {name} already exists. Use room serve {name} to restart a local server.")
        port = a.port
        if not 1 <= port <= 65535:
            raise RuntimeError("Choose a port between 1 and 65535.")
        for other, saved in servers.items():
            if saved.get("port") == port or saved["url"].rstrip("/") in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                raise RuntimeError(f"Port {port} is saved for {other}. Choose another with --port.")
        db = Path.home() / ".local" / "share" / "switchboard" / "rooms" / (name + ".db")
        if db.exists():
            raise RuntimeError(f"{db} already exists. Choose another name.")
        addr = "127.0.0.1" if a.bind == "0.0.0.0" else a.bind
        entry = dict(url=f"http://{addr}:{port}", token="r" + secrets.token_urlsafe(24), db=str(db), port=port, bind=a.bind)
    else:
        entry = servers.get(name)
        if not entry or "db" not in entry:
            raise RuntimeError(f"No local server named {name}. Try room servers.")
        if a.db or a.port is not None:
            raise RuntimeError("A named server uses its saved port and database. Run room serve NAME.")
        port = entry["port"]
        a.bind = a.bind or entry["bind"]
        if not Path(entry["db"]).is_file():
            raise RuntimeError(f"Missing database for {name}. Check {entry['db']} before restarting.")
    # Bind first so a busy port leaves the current connection untouched.
    with room_server.ThreadingHTTPServer((a.bind, port), room_server.Handler) as srv:
        room_server.Handler.room = room_server.Room(entry["db"])
        room_server.Handler.token = entry["token"]
        if create:
            room_ui.select(CFG_PATH, name, entry, host_label())
            install_hooks(a.client)
        print(f"Hosting {name} on port {port}. Restart with room serve {name}.")
        print("Run room web in another terminal to view messages.")
        if a.bind not in ("127.0.0.1", "localhost"):
            addr = lan_ip() if a.bind == "0.0.0.0" else a.bind
            secret = entry["token"] if sys.stdout.isatty() else "<token>"
            print("Share only on a trusted LAN. Anyone with this token can read and send messages.")
            print(f"room join http://{addr}:{port} {secret} --name {name}")
        print("Ctrl-C to stop.", flush=True)
        srv.serve_forever()


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))   # no packet is sent; it picks the interface a LAN peer would reach
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


SERVICE_MAC = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.switchboard.room</string>
  <key>ProgramArguments</key><array><string>{exe}</string><string>serve</string><string>--port</string><string>{port}</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
<!-- save as ~/Library/LaunchAgents/com.switchboard.room.plist, then:
     launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.switchboard.room.plist -->"""

SERVICE_LINUX = """[Unit]
Description=switchboard room server
After=network-online.target

[Service]
ExecStart={exe} serve --port {port}
Restart=always

[Install]
WantedBy=default.target
# save as ~/.config/systemd/user/switchboard-room.service, then:
#   systemctl --user enable --now switchboard-room && loginctl enable-linger $USER"""


def cmd_serve(a):
    import room_ui, room_server, secrets
    servers, _, c = room_ui.connections(CFG_PATH)
    port = a.port or 8766
    if a.service and a.name and "db" not in servers.get(a.name, {}):
        raise RuntimeError(f"No local server named {a.name}. Try room servers.")
    if a.service:
        tpl = SERVICE_MAC if sys.platform == "darwin" else SERVICE_LINUX
        if a.name:
            room_ui.validate_name(a.name)
            tpl = tpl.replace("<string>--port</string><string>{port}</string>", "<string>{name}</string>")
            tpl = tpl.replace("serve --port {port}", "serve {name}")
            tpl = tpl.replace("com.switchboard.room", "com.switchboard.room.{name}").replace("switchboard-room.service", "switchboard-room-{name}.service")
        return print(tpl.format(exe=EXE, port=port, name=a.name, log=Path.home() / ".local" / "share" / "switchboard" / "server.log"))
    if a.name:
        return named_server(a, False)
    # A pre-existing service must keep its original key even after room use.
    if c.get("servers") and not os.environ.get("ROOM_TOKEN"):
        legacy = servers.get("default", {})
        if "db" in legacy or not legacy:
            raise RuntimeError("Run room serve NAME to restart a local server, or room create NAME.")
        c = legacy
    a.bind = a.bind or "0.0.0.0"
    if not os.environ.get("ROOM_TOKEN") and c.get("token") and not c.get("url", "").startswith(("http://127.0.0.1:", "http://localhost:")):
        raise RuntimeError("This client is connected to another server. Use room create NAME for a fresh token.")
    if not os.environ.get("ROOM_TOKEN") and not c.get("token"):
        # first run: this machine becomes the server and also a member of its own room
        c.update(token="r" + secrets.token_urlsafe(24), url=f"http://127.0.0.1:{port}",
                 host=c.get("host") or socket.gethostname().split(".")[0])
        CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(CFG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(c, indent=2) + "\n")
        print(f"new room: token saved in {CFG_PATH}. Run `{ROOM} install-hooks` so sessions here join too.")
    token = os.environ.get("ROOM_TOKEN") or c.get("token")
    shown = token if sys.stdout.isatty() else f"<token from {CFG_PATH}>"   # never into a service's log file
    print(f"others join with:\n  pipx install {PKG}\n  room join http://{lan_ip()}:{port} {shown} --host <their-name>\n"
          "Anyone with the token can post into the Claude sessions in this room: share it only with people you trust, "
          "on a network you trust (plain HTTP). Ctrl-C stops the server.", flush=True)
    os.environ["ROOM_TOKEN"] = token
    room_server.main(["--port", str(port), "--host", a.bind] + (["--db", a.db] if a.db else []))


# ---- command line -----------------------------------------------------------------------------------------
# One table: each row is a command's usage, its help, which section of `room help` it is in, and its arguments.
# It builds both the argparse parser (so `room <command> -h` and argument errors work) and the grouped overview,
# which is written by hand because it is also read by Claude sessions as instructions.
SECTIONS = [
    ("msg", "Messaging", "for sessions: use it only when another session needs to know or answer something",
     "Use room when Claude Code's own messaging (SendMessage) can't reach the target, and for links, broadcasts and "
     "threads others should see. Keep messages short and concrete. Don't poll. Don't end a turn saying you are waiting for an answer unless "
     "`room wait` is running in the background; an idle session gets messages only at its next prompt."),
    ("todo", "TODO board", "for sessions working through a repo's TODO.md; no server needed",
     "Before claiming, check the item is still open (code, git log): already done -> `done` it with the evidence; "
     "needs someone else -> `wait` it. Hold one claim at a time; done needs where it is recorded."),
    ("update", "Update", "any session may run it when told a new room is out", ""),
    ("setup", "Set up this machine", "once, by a person", ""),
    ("server", "Run a room server", "on one machine, by a person", ""),
]


def _who(p):
    p.add_argument("--all", action="store_true", help="also sessions that exited more than a day ago")
    p.description = ("Grouped by host, live sessions first, then newest. Columns: name@host, id, repo, room version of that machine's client (? = older than 0.1.4), "
                     "state, last seen, unread, (listen / wait #N while one is running), links, status.")


def _send(p):
    p.add_argument("to", help="name@host (as in `who`), id prefix, link:NAME, repo:REPO, host:NAME or all")
    p.add_argument("msg", nargs="+", help="the message (several words are joined)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--ask", action="store_true", help="a question: the recipient's turn keeps going until it answers")
    g.add_argument("--re", type=int, metavar="ID", help="answer message #ID")
    p.add_argument("--local", action="store_true", help="send through the room even though the target is on this host "
                   "(only when Claude Code's own messaging can't reach it)")


def _wake_option(p):
    p.add_argument("--wake", action="store_true", help="wake the local Codex thread when idle (listen stays running)")


def _listen(p):
    _wake_option(p)
    p.add_argument("--all", action="store_true", help="include notices")


def _wait(p):
    _wake_option(p)
    p.add_argument("id", type=int, help="the message id that `send` printed")
    p.add_argument("--timeout", type=float, default=1800, metavar="SECONDS", help="give up after this long (default 1800)")


def _link_member(p, watch):
    p.add_argument("name", help="link name")
    p.add_argument("--repo", nargs="?", const="", metavar="REPO",
                   help="for every session of a repo (this one if REPO is left out), not just this session")
    if watch:
        p.add_argument("--watch", action="append", metavar="GLOB",
                       help="repo-relative glob; edits to matching files notify the link (repeatable)")


def _todo(op):
    """Arguments of `room todo <op>`. The code is in room_todo.py, imported only when a todo command runs."""
    def add(p):
        if op == "ready":
            p.add_argument("file", nargs="?", help="the TODO file (default: the nearest TODO.md in this repo)")
            p.add_argument("--all", action="store_true", help="also Waiting, Later and open items in other sections")
            return
        if op == "format":
            return
        p.add_argument("id", help="the item's id from `room todo ready` (or its first 3+ characters)")
        if op in ("done", "drop", "wait"):
            p.add_argument("note", nargs="+", help={"done": "where it is recorded: commit, log entry, deployed version",
                                                    "drop": "why: the number or reason that killed it",
                                                    "wait": "who or what it waits on"}[op])
        if op == "claim":
            p.add_argument("--force", action="store_true", help="take over an abandoned claim, or claim a waiting item")
        p.add_argument("--file", help="the TODO file (default: the nearest TODO.md in this repo)")
    return add


def cmd_todo(op):
    def run(a):
        import room_todo
        room_todo.run(op, a, sys.modules[__name__])
    return run


def _create(p):
    p.add_argument("name")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--bind", default="0.0.0.0", help="default LAN; use 127.0.0.1 for this machine only")
    _client(p)


def _serve(p):
    p.add_argument("name", nargs="?", help="restart a server made with room create")
    p.add_argument("--port", type=int, help="default 8766")
    p.add_argument("--bind", metavar="ADDR", help="address to listen on (default 0.0.0.0: the LAN)")
    p.add_argument("--db", metavar="PATH", help="SQLite file (default ~/.local/share/switchboard/room.db)")
    p.add_argument("--service", action="store_true", help="print a launchd/systemd unit that keeps it running, and exit")


def _client(p):
    p.add_argument("--client", choices=("claude", "codex", "agy", "all"), default=None,
                   help="which client's hooks to install (default: detected clients)")


def _join(p):
    p.add_argument("url", help="the room server, e.g. http://10.0.0.5:8766")
    p.add_argument("token", nargs="?", help="prompt privately if omitted")
    p.add_argument("--name", help="save this server under a local name")
    p.add_argument("--host", metavar="NAME", help="this machine's label in `room who` (default: hostname)")
    _client(p)


COMMANDS = [   # (section, path, usage, help, add_arguments, func); usage shows in `room help`, help in both
    ("msg", ("who",), "who [--all]", "sessions (live/exited), what they do, their links", _who, cmd_who),
    ("msg", ("send",), 'send <to> "msg" [--ask | --re <id>]', "to = name@host (as in `who`) | id prefix | link:NAME | repo:REPO | "
     "host:NAME | all", _send, cmd_send),
    ("msg", None, 'send <to> --re <id> "msg"', "answer message #id", None, None),
    ("msg", ("wait",), "wait <id> [--timeout 1800] [--wake]", "block until #id is answered. In Claude Code, a background wait "
     "wakes the session when the answer arrives", _wait, cmd_wait),
    ("msg", ("listen",), "listen [--all] [--wake]", "wait until an ask or reply arrives (--all: any message). In Claude Code, "
     "run it in the background to wake an idle session when the user asks. Restart it after handling the message",
     _listen,
     cmd_listen),
    ("msg", ("inbox",), "inbox [--peek] [--session S]", 'unread messages (they also arrive on their own as "[room]" '
     "context); --session: another session's, read-only",
     lambda p: (p.add_argument("--peek", action="store_true", help="show without marking read"),
                p.add_argument("--session", metavar="S", help="name@host, name or id prefix of another session; "
                               "always a peek")), cmd_inbox),
    ("msg", ("ack",), "ack <id> [id ...]", "mark specific messages read for this session",
     lambda p: p.add_argument("ids", nargs="+", type=int), cmd_ack),
    ("msg", ("reconcile",), "reconcile (--dry-run | --apply)", "repair unread deliveries with explicit replies across all sessions",
     _reconcile, cmd_reconcile),
    ("msg", ("status",), 'status "now: …"', "one line on what this session is doing, shown to others",
     lambda p: p.add_argument("text", nargs="*", help="the status line"), cmd_status),
    ("msg", ("link", "list"), "link [list]", "links: what they are for, members, watched files", lambda p: None, cmd_link_list),
    ("msg", ("link", "create"), 'link create NAME "purpose"', "start a link that groups sessions or whole repos on one topic",
     lambda p: (p.add_argument("name"), p.add_argument("purpose", nargs="*")), cmd_link_create),
    ("msg", ("link", "join"), "link join NAME [--repo [REPO]] [--watch GLOB]…",
     "join as this session, or a whole repo; files matching --watch globs auto-notify the link when edited",
     lambda p: _link_member(p, True), cmd_link_member),
    ("msg", ("link", "leave"), "link leave NAME [--repo [REPO]]", "leave a link (as this session, or for the whole repo)",
     lambda p: _link_member(p, False), cmd_link_member),
    ("msg", ("link", "delete"), "link delete NAME", "delete a link", lambda p: _link_member(p, False), cmd_link_member),
    ("msg", ("thread",), "thread [NAME]", "recent messages (all, or one link)",
     lambda p: p.add_argument("name", nargs="?", help="a link name"), cmd_thread),
    ("todo", ("todo", "ready"), "todo ready [FILE] [--all]", "In progress (who, since when) and the Next items free "
     "to pick, each with an id (bare `room todo` too)", _todo("ready"), cmd_todo("ready")),
    ("todo", ("todo", "show"), "todo show <id>", "one item with the lines under it", _todo("show"), cmd_todo("show")),
    ("todo", ("todo", "claim"), "todo claim <id>", "move it to In progress under this session's name; fails if "
     "someone holds it", _todo("claim"), cmd_todo("claim")),
    ("todo", ("todo", "done"), 'todo done <id> "evidence"', "move it to Done: the commit, log entry or deployed version",
     _todo("done"), cmd_todo("done")),
    ("todo", ("todo", "drop"), 'todo drop <id> "reason"', "move it to Rejected", _todo("drop"), cmd_todo("drop")),
    ("todo", ("todo", "wait"), 'todo wait <id> "who"', "move it to Waiting (never picked)", _todo("wait"), cmd_todo("wait")),
    ("todo", ("todo", "release"), "todo release <id>", "give a claim back (top of Next)", _todo("release"),
     cmd_todo("release")),
    ("todo", ("todo", "format"), "todo format", "the board format (sections, item lines); keep TODO.md in it",
     _todo("format"), cmd_todo("format")),
    ("update", ("update",), "update", "upgrade room on this machine (pipx, uv tool or pip, whichever installed it)",
     lambda p: None, cmd_update),
    ("update", None, "--version", "the installed version", None, None),
    ("setup", ("create",), "create NAME [--port 8766]", "start a separate server, select it and print an invitation",
     _create, lambda a: named_server(a, True)),
    ("setup", ("servers",), "servers", "list saved servers (* is used by CLI and hooks)", lambda p: None, cmd_servers),
    ("setup", ("use",), "use NAME", "switch the CLI and hooks to a saved server", lambda p: p.add_argument("name"), cmd_use),
    ("setup", ("web",), "web [--port 8767]", "view Room messages in your browser on this machine",
     lambda p: p.add_argument("--port", type=int, help="default 8767, or a free port if busy"), cmd_web),
    ("setup", ("join",), "join <url> [token] [--name NAME] [--host NAME] [--client claude|codex|agy|all]",
     "check the server, save it, install hooks (default: detected clients)", _join, cmd_join),
    ("setup", ("install-hooks",), "install-hooks [--client claude|codex|agy|all]",
     "(re)install hooks for a room already configured on this machine (default: detected clients)",
     _client, lambda a: install_hooks(a.client)),
    ("server", ("serve",), "serve [NAME] [--port 8766]", "serve a room here; the first run makes a token and prints the join line",
     _serve, cmd_serve),
    ("server", None, "serve [NAME] --service", "print a launchd/systemd unit that keeps it running", None, None),
]


def help_text(color=None):
    """Grouped overview. Colors only for a person at a terminal (sessions read it too), and never with NO_COLOR."""
    import shutil, textwrap
    if color is None:
        color = sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    c = (lambda code, t: f"\033[{code}m{t}\033[0m") if color else (lambda code, t: t)
    width = min(shutil.get_terminal_size((100, 24)).columns, 120)
    col = max(len(u) for _, _, u, *_ in COMMANDS if len(u) <= 34) + 4
    out = [f"{c('1', 'room')}: message other Claude Code sessions (this machine or others), and work a repo's TODO board. Command: {ROOM}",
           f"{c('2', 'room <command> -h shows one command in detail.')}"]
    for key, title, who, note in SECTIONS:
        out += ["", f"{c('1;34', title.upper())}  {c('2', '(' + who + ')')}"]
        for _, _, usage, desc, *_ in (r for r in COMMANDS if r[0] == key):
            lines = textwrap.wrap(desc, max(30, width - col - 2)) or [""]
            if len(usage) + 2 > col:   # long usage: description goes on the next line
                out.append("  " + c("32", usage))
                out += [" " * (col + 2) + l for l in lines]
            else:
                out.append("  " + c("32", usage) + " " * (col - len(usage)) + lines[0])
                out += [" " * (col + 2) + l for l in lines[1:]]
        if note:
            out += ["  " + c("2", l) for l in textwrap.wrap(note, width - 4)]
    return "\n".join(l.rstrip() for l in out)


def build_parser():
    import argparse

    class Parser(argparse.ArgumentParser):
        def error(self, message):   # short and pointing at the help, instead of argparse's usage dump
            more = f"room {self.prog[5:]} -h for details, " if len(self.prog) > 4 else ""
            self.exit(2, f"room: {message}\n{self.format_usage().strip()}\n({more}room help for all commands)\n")

    top = Parser(prog="room", add_help=False, usage="room <command> [options]")
    sub = top.add_subparsers(dest="cmd", metavar="<command>", parser_class=Parser)
    groups = {}   # "link" and "todo" take a second word
    group_help = {"link": ("room link {list,create,join,leave,delete} …", "Links group sessions or whole repos on one topic.",
                           cmd_link_list, {"op": "list"}),
                  "todo": ("room todo {ready,show,claim,done,drop,wait,release,format} …",
                           "Pick, claim and close items of this repo's TODO.md (the format `room todo format` prints).",
                           cmd_todo("ready"), {"file": None, "all": False})}
    for _, path, usage, desc, add_args, func in COMMANDS:
        if not path:
            continue
        if path[0] in group_help:
            if path[0] not in groups:
                gusage, gdesc, gfunc, gdefaults = group_help[path[0]]
                gp = sub.add_parser(path[0], usage=gusage, description=gdesc)
                gp.set_defaults(func=gfunc, **gdefaults)   # the bare word: `room link` lists, `room todo` shows ready
                ops = [r[1][1] for r in COMMANDS if r[1] and r[1][0] == path[0]]
                groups[path[0]] = gp.add_subparsers(dest="op", metavar="{" + ",".join(ops) + "}", parser_class=Parser)
            p = groups[path[0]].add_parser(path[1], usage="room " + usage, description=desc)
        else:
            p = sub.add_parser(path[0], usage="room " + usage, description=desc)
        add_args(p)
        p.set_defaults(func=func)
    v = sub.add_parser("version")
    v.set_defaults(func=lambda a: print(f"room {__version__}"))
    return top


def main():
    args = sys.argv[1:]
    try:
        # hooks run on every tool call: no argparse on that path
        if args[:1] == ["hook"]:
            if len(args) > 1:
                return hook(*args[1:3])
            return
        if args[:1] == ["_check-latest"]:
            return check_latest()
        if not args or args[0] in ("help", "-h", "--help"):
            return print(help_text())
        if args[0] in ("--version", "-V"):
            return print(f"room {__version__}")
        a = build_parser().parse_args(args)
        if a.cmd in ("listen", "wait") and (a.wake or os.environ.get("CODEX_THREAD_ID")):
            from room_codex import dispatch
            return dispatch(a, me()[0], CACHE, api)
        a.func(a)
    except KeyboardInterrupt:
        return
    except (RuntimeError, OSError, urllib.error.URLError, ValueError) as e:
        print(f"room: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

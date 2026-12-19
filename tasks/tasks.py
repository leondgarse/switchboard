#!/usr/bin/env python3
"""switchboard tasks: your own task list (tasks.md) next to every repo's TODO.md, with Claude reviews.

  tasks.py import-todoist dashboard.csv     add a Todoist CSV export to tasks.md (deduplicated)
  tasks.py add "<project>" "<task text>"    add one task (then reviews it in the background)
  tasks.py set <id> open|doing|later|done|dropped   change a task's state (later: set aside, not counted as open)
  tasks.py edit project:<name> delete       delete a project that has no open tasks (and its closed ones)
  tasks.py edit <id> key=value …            change text=, project=, pri=high|"", review=skip|"" or due=YYYY-MM-DD|""
                                            (q=<question> a=<answer>|"" answers a review question; no new review)
                                            (repo=<folder under ~/workspace>|"" relinks the task's whole project)
                                            (host=<switchboard-menubar host, e.g. RTX>|"" tracks the project's repo on that host)
                                            (sid=<session id>|"" links the session already working on it: an open
                                            task becomes doing; a pasted `claude --resume <id>` in the text does
                                            the same on the next collect)
  (add: start the text with "! " for high priority, "- " to skip the review; both work: "! - text")
  tasks.py send <id> [<session id>|all|new] post a task to one live session of its repo (as an ask), to all of them,
                                            or to a new session (a tmux window on the task's host, in its repo)
  tasks.py send item <repo> <file> <line> [<host>]   a new session for one item of a repo's TODO file
  tasks.py send board <repo> <file> [<host>]         a new session that works through a repo's TODO file
  tasks.py send read <session id>                    an idle session (in tmux) reads its room messages now
                                            (with `room todo ready/claim/done`, until nothing is left to pick)
  tasks.py review [<id>…] [--all]           ask Claude whether new tasks are clear + for a short proposal
                                            (--bg: start it detached and return at once)
  tasks.py weekly [YYYY-MM-DD]              the week's report as Markdown: tasks and repo TODO items done, commits
                                            on every host, in progress and next, open notes of a "Weekly Report" project
  tasks.py collect                          read tasks.md and the repos' TODO.md files into tasks.js

Reviews run `claude -p` locally in the task's repo, with read-only tools (Read, Grep, Glob) and the room hooks
off. Results are kept in reviews.json, not in tasks.md. Python 3.9+, stdlib only.

A project can track its repo on another host (`## RSTN · repo: rstn_local · host: RTX`, hosts from switchboard-menubar's config):
its TODO files are then read from ~/workspace/<repo> on that host over SSH, and its reviews run `claude -p` there.
"""
import csv, hashlib, json, os, re, shlex, subprocess, sys, time, uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT_DIR = HERE.parent
TASKS_MD, REVIEWS, OUT_JS = HERE / "tasks.md", HERE / "reviews.json", HERE / "tasks.js"
WORKSPACE = Path(os.path.expanduser("~/workspace"))
HOSTS_CONFIG = Path(os.path.expanduser("~/.config/switchboard/menubar.json"))
if not HOSTS_CONFIG.exists() and Path(os.path.expanduser("~/.config/cc-menubar/config.json")).exists():
    HOSTS_CONFIG = Path(os.path.expanduser("~/.config/cc-menubar/config.json"))
SNAPSHOT = Path(os.path.expanduser("~/.cache/switchboard/menubar/sessions.json"))   # switchboard-menubar's sessions, every ~5 s
if not SNAPSHOT.exists() and Path(os.path.expanduser("~/.cache/cc-menubar/sessions.json")).exists():
    SNAPSHOT = Path(os.path.expanduser("~/.cache/cc-menubar/sessions.json"))
REMOTE_CACHE = Path(os.path.expanduser("~/.cache/switchboard/todos"))   # per host: last TODO read, repo list
REMOTE_TTL = 60   # seconds a host's TODO files are reused before collect asks it again
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
GPU_HOST = "gwwang@micl-loyccws3.dynip.ntu.edu.sg"   # where work that needs a GPU runs
STATES = {" ": "open", "~": "doing", "x": "done", "X": "done", "-": "dropped"}
MARK = {v: k for k, v in STATES.items() if k != "X"}
MARK["later"] = " "   # later: an open item with later:<date> in its comment, set aside (not counted as open)
# Todoist project headings -> repo (and folder inside it)
PROJECT_REPOS = {
    "keystone": "keystone-ai-system", "pdf adapter": "keystone-ai-system/pdf_adapter", "ocr": "ocr-bench",
    "rstn": "rstn_local", "cocoa": "Cocoa_Shared", "case-demo": "case-demos", "case-demos": "case-demos",
    "switchboard": "switchboard",
}
# Todoist top-level tasks (no children) that belong to a project
TASK_PROJECTS = {"claude task board and chatting room": "switchboard",
                 "a todo list that agent can auto track, pick, update": "switchboard"}

HEAD_RE = re.compile(r"^##\s+(.+?)\s*$")
ANSWER_RE = re.compile(r"^\s+- \?\s+(.+?)\s+→\s+(.+?)\s*$")   # under an item: "  - ? question → answer"
YOUR_CALL = "your call"


def show_answer(a, review=False):
    """An answer as a prompt states it. "your call" (optionally "your call: <hint>") leaves the decision to Claude."""
    if a != YOUR_CALL and not a.startswith(YOUR_CALL + ":"):
        return a
    hint = a[len(YOUR_CALL) + 1:].strip()
    s = ("(owner: your call; pick a sensible default and state it as an assumption)" if review else
         "left to you: keep the proposal's assumption (or a sensible default) and say which you took")
    return s + (f"; the owner's hint: {hint}" if hint else "")
ITEM_RE = re.compile(r"^- \[([ ~xX-])\]\s+(.*?)\s*(?:<!--\s*t:(\w+)((?:\s+\w+:\S+)*)\s*-->)?\s*$")
META = ("pri", "review", "due", "added", "since", "done", "sid", "ev", "later", "kept", "via")   # later: set aside on <date>; kept: "keep" in triage on <date> (its clock restarts); via: how it was handed to a session (new, send, all, link)   # ev: commits it was done in (short hashes, "-" for none found)   # sid: the session started on it (Send to… new)   # review:skip = never auto-reviewed   # kept in the item's comment: <!-- t:id pri:high due:2026-12-01 … -->


def tid(project, text):
    return hashlib.sha1(f"{project}\n{text}".encode()).hexdigest()[:8]


# ---- tasks.md ----------------------------------------------------------------------------------------------
def load_tasks():
    """[{id, project, repo, host, state, text, line}] in file order.
    Project headings: `## Name`, `## Name · repo: id`, `## Name · repo: id · host: RTX`."""
    out, project, repo, host = [], "General", "", ""
    if not TASKS_MD.exists():
        return out
    for i, line in enumerate(TASKS_MD.read_text().splitlines(), 1):
        m = HEAD_RE.match(line)
        if m:
            project, *tags = m.group(1).split(" · ")
            kv = dict(t.split(": ", 1) for t in tags if ": " in t)
            project, repo, host = project.strip(), kv.get("repo", "").strip(), kv.get("host", "").strip()
            continue
        if line[:1] in (" ", "\t") and line.strip() and out:   # indented under the item above
            m = ANSWER_RE.match(line)
            if m:
                out[-1]["answers"].append({"q": m.group(1), "a": m.group(2)})
            else:
                out[-1]["notes"].append(line.rstrip())
            continue
        m = ITEM_RE.match(line)
        if m:
            text = m.group(2)
            meta = dict(kv.split(":", 1) for kv in (m.group(4) or "").split())
            out.append({"id": m.group(3) or tid(project, text), "project": project, "repo": repo, "host": host,
                        "state": "later" if STATES[m.group(1)] == "open" and meta.get("later") else STATES[m.group(1)], "text": text, "line": i, "answers": [], "notes": [],
                        **{k: meta.get(k, "") for k in META}})
    return out


def write_tasks(tasks):
    order = []
    for t in tasks:
        if (t["project"], t["repo"], t.get("host", "")) not in order:
            order.append((t["project"], t["repo"], t.get("host", "")))
    lines = ["# Tasks", "",
             "Your own task list, by project. Edit here or in the Tasks tab; format: TODO_FORMAT.md.", ""]
    for project, repo, host in order:
        lines.append(f"## {project}" + (f" · repo: {repo}" if repo else "") + (f" · host: {host}" if host else ""))
        for t in tasks:
            if (t["project"], t["repo"], t.get("host", "")) == (project, repo, host):
                meta = "".join(f" {k}:{t[k]}" for k in META if t.get(k))
                lines.append(f"- [{MARK[t['state']]}] {t['text']} <!-- t:{t['id']}{meta} -->")
                lines += t.get("notes", []) + [f"  - ? {x['q']} → {x['a']}" for x in t.get("answers", [])]
        lines.append("")
    TASKS_MD.write_text("\n".join(lines))


def today():
    return time.strftime("%Y-%m-%d")


def repo_for(project, tasks):
    repo = next((t["repo"] for t in tasks if t["project"] == project), None)
    if repo is None:
        repo = PROJECT_REPOS.get(project.lower(), "")
    if not repo and (WORKSPACE / project / ".git").exists():   # a project named after a repo links to it
        repo = project
    if not repo and project and not any(t["project"] == project for t in tasks) \
            and any(target and project in host_repos(h) for h, target in hosts().items()):
        repo = project   # ... also one checked out only on another host (host_for picks that host)
    return repo


def host_for(project, tasks):
    """An existing project's host; a new project named after a repo that only another host has gets that host."""
    if any(t["project"] == project for t in tasks):
        return next(t.get("host", "") for t in tasks if t["project"] == project)
    if not project or PROJECT_REPOS.get(project.lower()) or (WORKSPACE / project / ".git").exists():
        return ""
    return next((h for h, target in hosts().items() if target and project in host_repos(h)), "")


def hosts():
    """{name: ssh target or None} from switchboard-menubar's config; the local machine is None."""
    try:
        return {h["name"]: h.get("ssh") for h in json.loads(HOSTS_CONFIG.read_text()).get("hosts", []) if h.get("name")}
    except (OSError, ValueError):
        return {"Local": None}


def repo_exists(rel, host=""):
    """A folder under ~/workspace here, or on the project's host (a repo may only be checked out there)."""
    if rel.startswith("/") or ".." in Path(rel).parts:
        return False
    if (WORKSPACE / rel).is_dir():
        return True
    target = ssh_target(host)
    if not target:
        return False
    try:
        return subprocess.run(["/usr/bin/ssh"] + SSH_OPTS + [target, "test -d \"$HOME/workspace/\"" + shlex.quote(rel)],
                              capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


REPOS_TTL, REPOS_FAIL_TTL = 600, 120   # seconds a host's repo list is reused (and a failed listing before retrying)


def host_repos(host, fetch=False):
    """Repo folders under ~/workspace on a host (cached); with fetch, asks the host when the cache is stale."""
    f = REMOTE_CACHE / host / "repos.json"
    try:
        c = json.loads(f.read_text())
    except (OSError, ValueError):
        c = {"ts": 0, "list": [], "ok": False}
    if fetch and time.time() - c["ts"] > (REPOS_TTL if c.get("ok") else REPOS_FAIL_TTL) and ssh_target(host):
        try:
            r = subprocess.run(["/usr/bin/ssh"] + SSH_OPTS + [ssh_target(host), REPOS_LS], capture_output=True,
                               text=True, timeout=20)
            c = {"ts": time.time(), "list": r.stdout.split(), "ok": True} if r.returncode == 0 else dict(c, ts=time.time(), ok=False)
        except (OSError, subprocess.SubprocessError):
            c = dict(c, ts=time.time(), ok=False)
        save_host_repos(host, c)
    return c["list"]


REPOS_LS = 'for d in "$HOME"/workspace/*/.git; do [ -e "$d" ] && basename "$(dirname "$d")"; done; true'


def save_host_repos(host, c):
    f = REMOTE_CACHE / host / "repos.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(c))


def ssh_target(host):
    """The ssh target of a remote host, or None when it is this machine (or unknown)."""
    return hosts().get(host) if host else None


def add_task(project, text, repo=None):
    tasks = load_tasks()
    text = " ".join(text.split())
    pri = skip = ""
    while len(text) > 1 and text[0] in "!-\u2013\u2014" and text[1] == " ":   # "! " = high priority, "- " = no Claude review (– and — too: smart punctuation)
        pri, skip = (("high", skip) if text[0] == "!" else (pri, "skip"))
        text = text[2:].strip()
    if repo is None:
        repo = repo_for(project, tasks)
    t = {"id": tid(project, text), "project": project, "repo": repo, "host": host_for(project, tasks),
         "state": "open", "text": text,
         "pri": pri, "review": skip, "due": "", "added": today(), "since": "", "done": "", "answers": [], "notes": []}
    if any(x["id"] == t["id"] for x in tasks):
        return None
    # keep a project's tasks together
    idx = max((i for i, x in enumerate(tasks) if x["project"] == project), default=len(tasks) - 1) + 1
    tasks.insert(idx, t)
    write_tasks(tasks)
    return t


def set_state(t, state):
    if state not in MARK:
        raise SystemExit(f"unknown state {state!r}")
    if state != t["state"]:
        t["done"] = today() if state in ("done", "dropped") else ""
        t["later"] = today() if state == "later" else ""
        if t["state"] == "later":   # brought back: its triage clock starts again
            t["kept"] = today()
        t["ev"] = ""
        t["since"] = today() if state == "doing" else ""
        if not (t["state"] == "doing" and state == "done"):   # done keeps the session it was doing in: who did it
            t["sid"] = ""
    t["state"] = state


UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# a resume command pasted into a task's text, with the backticks, brackets or comma around it
RESUME_RE = re.compile(r"[\s,;(]*`?\s*claude\s+(?:--resume|-r)\s+(" + UUID_RE.pattern + r")\s*`?\)?")


def take_resume(tasks):
    """A task whose text holds `claude --resume <uuid>` and has no session yet: the id becomes its sid (an open task
    is then doing) and the command leaves the text. True when any changed."""
    changed = False
    for t in tasks:
        m = RESUME_RE.search(t["text"])
        if not m or t["sid"]:
            continue
        text = (t["text"][:m.start()] + t["text"][m.end():]).strip(" ,;")
        t["text"] = text or t["text"]
        if t["state"] == "open":
            set_state(t, "doing")
        t["sid"], t["via"], changed = m.group(1), t["via"] or "link", True
    return changed


def edit_task(t, tasks, changes):
    q = None
    for kv in changes:
        k, _, v = kv.partition("=")
        v = " ".join(v.split())
        if k == "text" and v:
            t["text"] = v
        elif k == "project" and v and v != t["project"]:
            rest = [x for x in tasks if x is not t]
            t["project"], t["repo"], t["host"] = v, repo_for(v, rest), host_for(v, rest)
            tasks.remove(t)   # move it to the end of its new project
            idx = max((i for i, x in enumerate(tasks) if x["project"] == v), default=len(tasks) - 1) + 1
            tasks.insert(idx, t)
        elif k == "repo" and (v == "" or repo_exists(v, t.get("host", ""))):
            for x in tasks:   # the repo belongs to the project heading, so every task of the project moves with it
                if x["project"] == t["project"]:
                    x["repo"] = v
        elif k == "host" and (v == "" or v in hosts()):
            for x in tasks:
                if x["project"] == t["project"]:
                    x["host"] = "" if ssh_target(v) is None else v   # the local machine is the default
        elif k == "q" and v:
            q = v.replace("→", "->")
        elif k == "a" and q:   # answer to the q= before it; "" removes the answer
            t["answers"] = [x for x in t["answers"] if x["q"] != q] + ([{"q": q, "a": v}] if v else [])
        elif k == "pri" and v in ("", "high"):
            t["pri"] = v
        elif k == "review" and v in ("", "skip"):
            t["review"] = v
        elif k == "due" and (v == "" or re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)):
            t["due"] = v
        elif k == "kept" and (v == "" or re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)):   # keep, from triage: restarts its clock
            t["kept"] = v
        elif k == "sid" and (v == "" or UUID_RE.fullmatch(v)):   # link the session working on it ("" unlinks)
            if v and t["state"] == "open":
                set_state(t, "doing")
            t["sid"] = v
            if v:
                t["via"] = "link"
        else:
            raise SystemExit(f"can't set {kv!r}")


def delete_project(project):
    """Remove a project with no open tasks: its heading, its closed tasks, and their reviews."""
    tasks = load_tasks()
    mine = [t for t in tasks if t["project"] == project]
    if not mine:
        raise SystemExit(f"no project {project!r}")
    if any(t["state"] in ("open", "doing", "later") for t in mine):
        raise SystemExit(f"{project} still has open tasks: close or move them first")
    write_tasks([t for t in tasks if t["project"] != project])
    reviews = load_reviews()
    if any(t["id"] in reviews for t in mine):
        for t in mine:
            reviews.pop(t["id"], None)
        REVIEWS.write_text(json.dumps(reviews, indent=1, ensure_ascii=False) + "\n")
    print(f"deleted {project} ({len(mine)} closed task(s))")


def import_todoist(path):
    rows = [r for r in csv.DictReader(open(path, encoding="utf-8-sig")) if r.get("TYPE") == "task"]
    added, project = [], None
    for i, r in enumerate(rows):
        text, indent = r["CONTENT"].strip(), int(r["INDENT"] or 1)
        has_children = i + 1 < len(rows) and int(rows[i + 1]["INDENT"] or 1) > indent
        if indent == 1 and (has_children or text.lower() in PROJECT_REPOS):
            project = text
            continue
        if indent == 1:   # a task of its own at top level
            proj = TASK_PROJECTS.get(text.lower())
            t = add_task(proj or "General", text, PROJECT_REPOS.get(proj or "", "") if proj else "")
        else:
            t = add_task(project or "General", text)
        if t:
            added.append(t)
    return added


# ---- repo TODO.md files --------------------------------------------------------------------------------------
def parse_todo(path, text=None):
    """A TODO file's items as `room todo` reads them (room_todo.Board), for the board: state, text, the item's markdown
    (md) and the lines under it (detail, shown when it is unfolded), section, line, id, claim, what it waits on, and
    whether `room todo ready` would offer it (pick). The format is "board", or "loose" when `room todo ready` would
    report problems with the file (listed in loose: unknown sections, Waiting items that name no one, …)."""
    sys.path.insert(0, str(ROOT_DIR / "room"))
    from room_todo import Board
    b = Board(path or "TODO.md", text)
    shown = {"next": "open", "other": "open"}   # Next and the file's own sections are open work; the rest by name
    items = []
    for it in b.items:
        st = b.state(it)
        items.append({"state": shown.get(st, st), "text": clean(it["text"]), "md": it["text"][:2000],
                      "detail": [l.rstrip() for l in b.block(it)[1:61]], "section": it["section"]["title"],
                      "line": it["line"] + 1, "id": it["id"], "pick": st == "next",
                      **({"claim": it["claim"][0], "since": it["claim"][1]} if it["claim"] else {}),
                      **({"waitOn": it["waiting"]} if it["waiting"] else {})})
    problems = b.problems()   # as `room todo ready` reports them
    return items, ("loose" if problems else "board" if items else "empty"), problems


def clean(s):
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    return s.replace("`", "").replace("**", "").replace("~~", "").strip()[:300]


def repo_list():
    """Repos from the last scan, plus top-level repos under ~/workspace that it hasn't seen yet."""
    try:
        nodes = [{"id": n["id"], "path": n["path"]} for n in json.loads((ROOT_DIR / "graph.json").read_text())["nodes"]]
    except (OSError, ValueError, KeyError):
        nodes = []
    known = {os.path.realpath(n["path"]) for n in nodes}
    try:
        excluded = set(json.loads((ROOT_DIR / "config.json").read_text()).get("exclude", []))
    except (OSError, ValueError):
        excluded = set()
    for g in sorted(WORKSPACE.glob("*/.git")):
        if os.path.realpath(g.parent) not in known and g.parent.name not in excluded:
            nodes.append({"id": g.parent.name, "path": str(g.parent)})
    return nodes


TODO_LS = ["ls-files", "--cached", "--others", "--exclude-standard", "*TODO.md", "TODO.md"]


def remote_todos(host, repos):
    """{repo: [(file, text, mtime)]} read from ~/workspace/<repo> on a host over SSH, in one call; reused for REMOTE_TTL s.
    Raises when the host can't be reached."""
    cache = REMOTE_CACHE / host / "index.json"
    try:
        c = json.loads(cache.read_text())
        if time.time() - c["ts"] < REMOTE_TTL and set(repos) <= set(c["repos"]):
            return {r: [tuple(x) for x in c["repos"][r]] for r in repos}
    except (OSError, ValueError, KeyError):
        pass
    ls = " ".join(shlex.quote(a) for a in TODO_LS)
    script = ('printf "\\036L\\n"; ' + REPOS_LS + '; '
              + "".join(
        f'printf "\\036R %s\\n" {shlex.quote(r)}; if cd "$HOME/workspace/"{shlex.quote(r)} 2>/dev/null; then '
        f'git {ls} 2>/dev/null | sort -u | while IFS= read -r f; do case "/$f" in */.*) continue;; esac; [ -f "$f" ] || continue; '
        f'printf "\\036F %s %s\\n" "$(date -r "$f" +%s 2>/dev/null || stat -c %Y "$f")" "$f"; cat "$f"; echo; done; fi; '
        for r in repos))
    r = subprocess.run(["/usr/bin/ssh"] + SSH_OPTS + [ssh_target(host), "sh -c " + shlex.quote(script)],
                       capture_output=True, text=True, errors="ignore", timeout=30)
    if r.returncode == 255:
        raise OSError((r.stderr.strip().splitlines() or ["ssh failed"])[-1][:200])
    out, repo, names = {}, None, []
    for part in r.stdout.split("\x1e")[1:]:
        head, _, body = part.partition("\n")
        if head == "L":
            names = body.split()
        elif head.startswith("R "):
            repo = head[2:]
            out[repo] = []
        elif head.startswith("F ") and repo is not None:
            mt, _, f = head[2:].partition(" ")
            body = body[:-1] if body.endswith("\n") else body   # the echo after each file
            out[repo].append((f, body,float(mt) if mt.isdigit() else time.time()))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"ts": time.time(), "repos": out}))
    save_host_repos(host, {"ts": time.time(), "list": names, "ok": True})
    return out


def repo_todos(remote=None):
    """Every TODO.md in each repo that git tracks or would track (new files count before their first commit).
    remote = {repo: host}: those repos are read on that host instead (falling back to the local copy if it is down)."""
    remote = remote or {}
    out, done = [], set()
    by_host = {}
    for repo, host in remote.items():
        by_host.setdefault(host, []).append(repo)
    errors = {}
    for host, rs in by_host.items():
        try:
            got = remote_todos(host, rs)
        except (OSError, subprocess.SubprocessError) as e:
            for rp in rs:
                errors[rp] = f"{host} unreachable ({e}); showing the local copy"
            continue
        for rp in rs:
            done.add(rp)
            for f, text, mtime in got.get(rp, []):
                items, fmt, loose = parse_todo(None, text)
                out.append({"repo": rp, "file": f, "path": f"{host}:~/workspace/{rp}/{f}", "format": fmt, "loose": loose,
                            "items": items, "mtime": mtime, "host": host})
    for n in repo_list():
        if n["id"] in done:
            continue
        try:
            files = subprocess.run(["git", "-C", n["path"], "ls-files", "--cached", "--others", "--exclude-standard",
                                    "*TODO.md", "TODO.md"],
                                   capture_output=True, text=True, timeout=10).stdout.split()
        except (OSError, subprocess.SubprocessError):
            continue
        for f in sorted(set(files)):
            p = Path(n["path"]) / f
            if not p.exists() or any(part.startswith(".") for part in Path(f).parts):
                continue
            items, fmt, loose = parse_todo(p)
            out.append({"repo": n["id"], "file": f, "path": str(p), "format": fmt, "loose": loose, "items": items,
                        "mtime": p.stat().st_mtime, **({"error": errors[n["id"]]} if n["id"] in errors else {})})
    return out


# ---- reviews -------------------------------------------------------------------------------------------------
PROMPT = """You review one short personal task note before it is worked on.

Project: {project}
Repo: {repo} (current folder){where}
Task note: "{text}"{answers}
The note is often only a few words: use the repo to work out what it most likely means.

Look at the code only as much as you need to: at most 6 searches or file reads, then answer even if unsure (a new
feature may have no code yet; then say where it would go). Do not change anything.
Settle what the code can settle yourself: where the note points to one reasonable reading, take it and say so in the
proposal as "Assuming …". Ask only about choices only the owner can make: what they want, priorities, access, anything
that costs money or touches customers. Whatever the session doing the work can find out by looking (code, machines,
logs, running a command, e.g. free memory or what is installed) is a step or an "Assuming …" in the proposal, not a
question. Never ask something your own title or proposal or the owner's answers already settle.
Reply with ONLY a JSON object, no prose around it:
{{"clear": true or false (true unless a question below must be answered before work can start),
 "questions": [at most 2 short questions for decisions only the owner can make; [] if none],
 "title": "the task restated as one clear imperative line",
 "proposal": "3 to 5 short lines: where in the code, the approach (with any assumptions), the main risk",
 "files": [up to 4 repo-relative paths that matter],
 "size": "S" (hours) or "M" (a day or two) or "L" (more),
 "needs_gpu": true or false (does doing or testing it need a GPU server?)}}"""


def load_reviews():
    try:
        return json.loads(REVIEWS.read_text())
    except (OSError, ValueError):
        return {}


def review_one(t):
    repo = t["repo"] or ""
    sub = ""
    if "/" in repo and not (WORKSPACE / repo / ".git").exists():   # a folder inside a repo, e.g. keystone/pdf_adapter
        sub = repo
    cwd = WORKSPACE / repo if repo and (WORKSPACE / repo).exists() else WORKSPACE
    ans = "".join(f"\n- {x['q']} → {show_answer(x['a'], review=True)}" for x in t.get("answers", []))
    prompt = PROMPT.format(project=t["project"], repo=repo or "none (whole workspace)", text=t["text"],
                           answers="\nThe owner's answers to earlier review questions (decisions; build on them, don't ask again):" + ans if ans else "",
                           where=f"\nFocus on the folder {sub}." if sub else "")
    env = dict(os.environ, ROOM_CONFIG="/nonexistent")   # keep review runs out of the room
    cmd = ["claude", "-p", prompt, "--model", "sonnet", "--max-turns", "14", "--output-format", "json",
           "--allowedTools", "Read,Grep,Glob"]
    target = ssh_target(t.get("host"))
    started = time.time()
    try:
        if target:   # the repo is worked on there: review that copy
            rdir = '"$HOME/workspace"' + ("/" + shlex.quote(repo) if repo else "")
            # ~/.local/bin first: that is where Claude Code's own installer keeps the current version (RTX also has
            # an old system /usr/bin/claude whose "sonnet" is a retired model)
            script = (f'export PATH="$HOME/.local/bin:$PATH:$HOME/bin:/usr/local/bin:/opt/homebrew/bin"; '
                      f'cd {rdir} 2>/dev/null || cd "$HOME/workspace" || exit 3; ROOM_CONFIG=/nonexistent exec '
                      + " ".join(shlex.quote(a) for a in cmd))
            r = subprocess.run(["/usr/bin/ssh"] + SSH_OPTS + [target, "sh -c " + shlex.quote(script)],
                               capture_output=True, text=True, timeout=300)
            cwd = f"{t['host']}:~/workspace/{repo}"
            if r.returncode == 255:
                raise OSError(f"{t['host']} unreachable: " + (r.stderr.strip().splitlines() or ["ssh failed"])[-1][:200])
        else:
            r = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=300)
        res = json.loads(r.stdout)
        text = res.get("result", "")
        m = re.search(r"\{.*\}", text, re.S)
        if res.get("is_error") or text.startswith("API Error"):   # e.g. a model the API no longer serves
            data = {"error": (text or res.get("subtype") or "claude failed")[:300]}
        elif m:
            data = json.loads(m.group(0))
            if not isinstance(data, dict) or "title" not in data:   # some other JSON, e.g. an API error body
                data = {"error": "unexpected reply: " + m.group(0)[:300]}
        elif res.get("subtype") == "error_max_turns":
            data = {"error": f"ran out of turns ({res.get('num_turns')}) before answering: Review now to retry"}
        else:
            data = {"error": "no JSON in reply", "raw": text[:500]}
        data["cost_usd"] = res.get("total_cost_usd")
    except Exception as e:
        data = {"error": str(e)[:300]}
    data.update(ts=time.time(), secs=round(time.time() - started), text=t["text"], cwd=str(cwd))
    if data.get("needs_gpu"):
        data["gpu_host"] = GPU_HOST
    return t["id"], data


def review(ids=None, all_=False):
    tasks = [t for t in load_tasks() if t["state"] in ("open", "doing")]
    reviews = load_reviews()
    # an explicit id is always reviewed; otherwise tasks marked review:skip are left alone
    todo = [t for t in tasks if (ids and t["id"] in ids) or (not ids and t["review"] != "skip" and
                                                             (all_ or t["id"] not in reviews or "error" in reviews[t["id"]]))]
    if not todo:
        print("nothing to review")
        return
    print(f"reviewing {len(todo)} task(s)…", flush=True)
    with ThreadPoolExecutor(3) as pool:
        for tid_, data in pool.map(review_one, todo):
            reviews = load_reviews()
            reviews[tid_] = data
            REVIEWS.write_text(json.dumps(reviews, indent=1, ensure_ascii=False) + "\n")
            print(f"  {tid_}: {'error: ' + data['error'] if 'error' in data else ('clear' if data.get('clear') else 'unclear') + ' ' + str(data.get('size'))}", flush=True)
            collect()


# a new Claude Code session for one task, the way TermiConnect (~/workspace/server_chat) starts its own: a window
# `crc-new-<stamp>` in the shared tmux session `agent-rc` on the task's host, in ~/workspace/<repo>, running
# `claude "<task>"`. No --remote-control: the phone would get a notification for every one of them. The pane
# stays open after claude exits. The prompt comes on stdin into a temp file, so no quoting reaches it.
RC_SESSION = "agent-rc"
LAUNCH = r"""
f=$(mktemp "${TMPDIR:-/tmp}/sb-task.XXXXXX") || exit 3; cat > "$f"
dir="$HOME/workspace/"%(repo)s
[ -d "$dir" ] || { echo "no folder $dir"; rm -f "$f"; exit 3; }
run="$f.sh"
cat > "$run" <<EOS
export PATH="\$HOME/.local/bin:\$PATH"
%(claude)s --session-id %(sid)s "\$(cat '$f')"
rm -f '$f' '$run'; echo; echo '[claude exited, press Enter to close]'; read _
EOS
T="%(tmux)s"; S=%(session)s; N=%(window)s
if $T has-session -t "=$S" 2>/dev/null; then
  W=$($T new-window -d -P -F '#{window_id}' -t "=$S:" -n "$N" -c "$dir" "bash -l -i '$run'")
else
  W=$($T new-session -d -P -F '#{window_id}' -s "$S" -n "$N" -x 200 -y 50 -c "$dir" "bash -l -i '$run'")
fi
[ -n "$W" ] || exit 4
$T set-window-option -t "$W" automatic-rename off >/dev/null 2>&1
$T set-window-option -t "$W" allow-rename off >/dev/null 2>&1
echo "$S:$N"
"""


def base36(n):
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + s
    return s or "0"


def start_session(host, repo, prompt, sid=None):
    """Open the new session (with this session id, or a new one); returns a line saying where it runs."""
    window = "crc-new-" + base36(int(time.time() * 1000))
    script = LAUNCH % {"repo": shlex.quote(repo), "session": shlex.quote(RC_SESSION), "window": shlex.quote(window),
                       "sid": shlex.quote(sid or str(uuid.uuid4())),
                       "claude": os.environ.get("SB_CLAUDE", "claude"),
                       "tmux": os.environ.get("SB_TMUX", "tmux")}
    target = ssh_target(host)
    cmd = (["/usr/bin/ssh"] + SSH_OPTS + [target, "sh -c " + shlex.quote(script)]) if target else ["/bin/sh", "-c", script]
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise SystemExit(f"couldn't start a session on {host or 'Local'}: " + (r.stdout + r.stderr).strip()[-300:])
    return (f"started a new Claude Code session on {host or 'Local'} in tmux {r.stdout.strip().splitlines()[-1]}. "
            f"It runs in the background: find it in Sessions.")


ROOM_BIN = "~/.local/bin/room"
ITEM_PROMPT = """Work on this item from {file} (line {line}{section}) in this repo:

{item}

First check that it is still open (the code, git log): if it is already done, close it with `{room} todo done {id} --file {file} "<where it is recorded>"`; if it needs someone else's decision, `{room} todo wait {id} --file {file} "<who>"`. Otherwise claim it before you start, `{room} todo claim {id} --file {file}` (it fails if another session holds it), and when it is finished, `{room} todo done {id} --file {file} "<commit, log entry or deployed version>"`. `{room} todo format` prints the board's format."""

BOARD_PROMPT = """Work through the board {file} in this repo, item by item, with `{room} todo` (`{room} todo format` prints the board's format):

1. `{room} todo ready {file}` lists In progress (who holds what) and the Next items free to pick, with ids.
2. Take the top Next item. Check it is still open (the code, git log, any other board it names). Already done: `{room} todo done <id> --file {file} "<where it is recorded>"`. Needs a person's decision, access or data: `{room} todo wait <id> --file {file} "<who>"`. Wrong or no longer worth it: `{room} todo drop <id> --file {file} "<why>"`. Then go back to 1.
3. Otherwise `{room} todo claim <id> --file {file}` (if it fails, another session holds it: back to 1). Plan its steps in your own task list, do it, verify it, commit as this repo usually does, then `{room} todo done <id> --file {file} "<commit, log entry or deployed version>"`. Then back to 1.

Hold one claim at a time; don't rewrite or reorder other items. Stop and tell me what you did when nothing in Next is left to pick, or when what is left needs my decision."""


def find_todo(repo, file, host=""):
    files = repo_todos({repo.split("/")[0]: host} if ssh_target(host) else {})
    f = next((x for x in files if x["repo"] == repo and x["file"] == file), None)
    if not f:
        raise SystemExit(f"no {repo}/{file} any more; reopen the tab")
    return f


def send_item(repo, file, line, host=""):
    """A new session for one item of a repo's TODO file (read again, so the session gets its current text)."""
    f = find_todo(repo, file, host)
    i = next((x for x in f["items"] if x["line"] == line), None)
    if not i:
        raise SystemExit(f"no item at {repo}/{file}:{line} any more; reopen the tab")
    item = f"- [{MARK.get(i['state'], ' ')}] {i.get('md') or i['text']}" + "".join("\n" + d for d in i.get("detail", []))
    prompt = ITEM_PROMPT.format(file=file, line=line, item=item, room=ROOM_BIN, id=i["id"],
                                section=f', section "{i["section"]}"' if i["section"] else "")
    print(start_session(f.get("host", ""), repo, prompt))


def send_board(repo, file, host=""):
    """A new session that works through a repo's TODO file with `room todo`: ready, check, claim, do, done, repeat."""
    f = find_todo(repo, file, host)
    print(start_session(f.get("host", ""), repo, BOARD_PROMPT.format(file=file, room=ROOM_BIN)))


READ_PROMPT = "[switchboard] You have new room messages (with this prompt): read them and act on them."


def send_read(sid):
    """Have an idle session read its room mail now: type a short prompt into its tmux pane, so the room's
    UserPromptSubmit hook hands it the messages. Only at an empty prompt: a draft there would be sent along."""
    try:
        snap = json.loads(SNAPSHOT.read_text())
    except (OSError, ValueError):
        raise SystemExit("no session snapshot from switchboard-menubar")
    s = next((x for x in snap.get("sessions", []) if x.get("sessionId") == sid), None)
    if not s or time.time() - float(snap.get("generated") or 0) > 120:
        raise SystemExit("that session isn't in a fresh switchboard-menubar snapshot; reload Sessions")
    who = f"{s['name']}@{s['host']}"
    if s.get("tool") != "cc" or not s.get("pane"):
        raise SystemExit(f"{who} isn't a Claude Code session in tmux: open it and send any prompt")
    if s.get("status") != "idle":
        raise SystemExit(f"{who} is {s.get('status')}: it reads its messages at its next step, or once you answer it")
    target = ssh_target(s["host"])
    pre = 'export PATH="$HOME/.local/bin:$PATH:/usr/local/bin:/opt/homebrew/bin"; '

    def sh(script):
        cmd = (["/usr/bin/ssh"] + SSH_OPTS + [target, "sh -c " + shlex.quote(pre + script)]) if target else ["/bin/sh", "-c", pre + script]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise SystemExit(f"couldn't reach {who}'s pane: " + (r.stdout + r.stderr).strip()[-200:])
        return r.stdout

    pane = shlex.quote(s["pane"])
    # the pane, on whichever tmux server has it (a session may run under its own socket, tmux -L <name>): its title
    # and screen, from every server that has a pane with that id
    if os.environ.get("SB_TMUX"):
        socks = f'for T in "{os.environ["SB_TMUX"]}"; do'
    else:
        socks = 'for s in "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)"/*; do [ -S "$s" ] || continue; T="tmux -S $s";'
    out = sh(socks + f' t=$($T display-message -p -t {pane} "#{{pane_id}} #{{pane_title}}" 2>/dev/null) || continue; '
             f'[ "${{t%% *}}" = {pane} ] || continue; printf "\\036%s\\037%s\\n" "$T" "${{t#* }}"; $T capture-pane -e -p -t {pane}; done')
    found = [c.split("\x1f", 1) for c in out.split("\x1e")[1:]]
    found = [(c[0], c[1].split("\n", 1)) for c in found]   # (tmux command, [title, screen])
    clean = lambda x: re.sub(r"^[^\w]+\s+", "", x.strip())
    if len(found) > 1:
        found = [f for f in found if clean(f[1][0]) == clean(s.get("title") or "")]
    if len(found) != 1:
        raise SystemExit(f"couldn't find {who}'s tmux pane {s['pane']}" + (" (several match)" if found else ""))
    tmux, (_, screen) = found[0][0], (found[0][1] + [""])[:2]
    # the input box is the line between the last two ──── rules: "❯" alone when empty. Dim text there is Claude
    # Code's suggestion, not a draft: typing replaces it
    esc_ = lambda x: re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", x)
    lines = screen.rstrip("\n").split("\n")
    rules = [i for i, l in enumerate(lines) if esc_(l).strip().startswith("─" * 8)]
    box = lines[rules[-2] + 1:rules[-1]] if len(rules) >= 2 else []
    if not box or not esc_(box[0]).lstrip().startswith("❯"):
        raise SystemExit(f"{who} isn't at its prompt (a menu or dialog?): open it and look")
    typed = esc_("".join(re.sub(r"\x1b\[2m.*?(?=\x1b\[(?:0|22)?m|$)", "", l) for l in box))
    if typed.replace("❯", "").replace("\xa0", " ").strip():
        raise SystemExit(f"{who} has a draft in its prompt; not typing over it: open it and send it yourself")
    sh(f"{tmux} send-keys -t {pane} -l {shlex.quote(READ_PROMPT)} && sleep 0.3 && {tmux} send-keys -t {pane} Enter")
    print(f"{who} is reading its messages")


def send(task_id, to=None):
    """Post a task (and its review's proposal) through the room: to one session (its id) as an ask, so it is handled
    and wakes a listening session; without one, as a notice to every live session of the task's repo;
    to "new", as the first prompt of a new session on the task's host. Sent to one session or a new one, the task is
    marked doing with that session's id (sid:)."""
    tasks = load_tasks()
    t = next((x for x in tasks if x["id"] == task_id), None)
    if not t or not t["repo"]:
        raise SystemExit("task not found, or it has no repo")
    rv = load_reviews().get(task_id, {})
    body = f"Task from the board ({t['project']}): {rv.get('title') or t['text']}"
    if t["answers"]:
        body += "\nDecided: " + "; ".join(f"{x['q']} → {show_answer(x['a'])}" for x in t["answers"])
    if rv.get("proposal"):
        body += "\nProposal: " + rv["proposal"]
    if to == "new":
        sid = str(uuid.uuid4())
        print(start_session(t.get("host", ""), t["repo"], body + "\n\nWork on it here. Check the proposal's assumptions "
                            "in the code first; ask me only about a decision that is still open (not one left to you).", sid))
        set_state(t, "doing")
        t["sid"], t["via"] = sid, "new"   # the board shows this session (name, status) on the task
        write_tasks(tasks)
        return
    repo = t["repo"].split("/")[0] if not (WORKSPACE / t["repo"] / ".git").exists() else t["repo"]
    room = os.path.expanduser("~/.local/bin/room")
    if to and to != "all":   # --local: from the board we are "you", not a session, so a target on this host is fine
        cmd = [room, "send", to, body + "\nPlease take this on if it fits your current work. No reply to say you will: reply once, "
               "when it is done (what changed, the commit), or now if you won't take it (why).",
               "--ask", "--local"]
    else:
        cmd = [room, "send", "repo:" + repo, body]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                       env={k: v for k, v in os.environ.items() if k != "ROOM_SESSION"})
    if r.returncode:
        raise SystemExit((r.stdout + r.stderr).strip()[-400:])
    print(r.stdout.strip().splitlines()[0] if r.stdout.strip() else "sent")   # the rest is advice for sessions
    if to and to != "all":   # one session has it now: the board shows it (name, status) on the task, as for a new one
        set_state(t, "doing")
        t["sid"], t["via"] = to, "send"
    else:
        t["via"] = t["via"] or "all"
    write_tasks(tasks)


# ---- evidence: the commits a task was done in -----------------------------------------------------------------
# Run on the session's host (python3 -c): for each {sid: since}, the session's transcript gives its working folders and
# the times it ran `git commit`; the commits in that folder made within a few minutes after each call are its commits
# (works for `git commit -q` too, which prints no hash). Prints {sid: [short hashes]}; a missing transcript gives [].
EV_SCRIPT = r"""
import glob, json, os, subprocess, sys
from datetime import datetime
want, out = json.loads(sys.argv[1]), {}
for sid, since in want.items():
    calls = []
    for f in glob.glob(os.path.expanduser("~/.claude/projects/*/%s.jsonl" % sid)):
        for line in open(f, errors="ignore"):
            if "git" not in line or "commit" not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            ts, cwd = d.get("timestamp", ""), d.get("cwd", "")
            if ts[:10] < since or not cwd:
                continue
            for c in (d.get("message") or {}).get("content") or []:
                cmd = isinstance(c, dict) and c.get("type") == "tool_use" and str((c.get("input") or {}).get("command", ""))
                if cmd and "git" in cmd and "commit" in cmd:
                    calls.append((cwd, datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()))
    hs = []
    for cwd in sorted({c for c, _ in calls}):
        top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
        if not top:
            continue
        log = subprocess.run(["git", "-C", top, "log", "--all", "--no-merges", "--since=" + since + "T00:00:00", "--format=%h %ct"],
                             capture_output=True, text=True).stdout.split("\n")
        ts = [t for c, t in calls if c == cwd]
        for l in log:
            h, _, ct = l.partition(" ")
            if ct and any(-30 <= int(ct) - t <= 600 for t in ts) and h not in hs:
                hs.append(h)
    out[sid] = hs
print(json.dumps(out))
"""
EV_RECHECK_DAYS = 2   # a task closed this recently with no commits found is asked again (its session may commit after)


def session_commits(host, want):
    """{sid: [short hashes]} for want = {sid: since} on a host ("" = here); {} when it can't be reached."""
    target = ssh_target(host)
    cmd = ["python3", "-c", EV_SCRIPT, json.dumps(want)]
    if target:
        cmd = ["/usr/bin/ssh"] + SSH_OPTS + [target, " ".join(shlex.quote(x) for x in cmd)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        return json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def fill_evidence(tasks):
    """Closed tasks with a session and no evidence yet get ev: (the session's commits since the task was added, at most 8;
    "-" once none were found and it was closed more than EV_RECHECK_DAYS ago). True when any changed."""
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - EV_RECHECK_DAYS * 86400))
    todo = [t for t in tasks if t["state"] == "done" and t["sid"] and not t["ev"]]
    by_host = {}
    for t in todo:
        by_host.setdefault(t.get("host", ""), {})[t["sid"]] = t["added"] or t["since"] or "2000-01-01"
    if not by_host:
        return False
    with ThreadPoolExecutor(4) as ex:
        found = dict(zip(by_host, ex.map(lambda h: session_commits(h, by_host[h]), by_host)))
    changed = False
    for t in todo:
        hs = found.get(t.get("host", ""), {}).get(t["sid"])
        if hs:
            t["ev"], changed = ",".join(hs[:8]), True
        elif hs is not None and t["done"] < old:
            t["ev"], changed = "-", True
    return changed


# ---- output for the page ---------------------------------------------------------------------------------
# ---- weekly report ---------------------------------------------------------------------------------------------
REPORT_PROJECT = "weekly report"   # open tasks of a project by this name are notes for the report, listed under "Also"
DONE_DATE_RE = re.compile(r"\((\d{4}-\d{2}-\d{2})\)\s*$")   # a TODO Done item ends with its date
GIT_SEP = "\x1f"


def week_of(day):
    """(monday, sunday) as YYYY-MM-DD for the ISO week holding day (YYYY-MM-DD)."""
    t = time.strptime(day, "%Y-%m-%d")
    mon = time.mktime(t) - t.tm_wday * 86400 + 3600 * 12   # noon, so a DST change can't move the date
    return time.strftime("%Y-%m-%d", time.localtime(mon)), time.strftime("%Y-%m-%d", time.localtime(mon + 6 * 86400))


def git_logs_script(since, until):
    """Shell: for every repo under ~/workspace, a header (folder, your git name and email there) and its commits in
    [since, until] on any branch."""
    fmt = GIT_SEP.join(["%H", "%ad", "%an", "%ae", "%s"])
    return ('for d in "$HOME"/workspace/*/.git; do [ -e "$d" ] || continue; r=$(dirname "$d"); '
            'printf "\\036%s\\037%s\\037%s\\n" "$(basename "$r")" "$(git -C "$r" config user.name)" '
            '"$(git -C "$r" config user.email)"; '
            f'git -C "$r" log --all --no-merges --date=short --since={since}T00:00 --until={until}T23:59:59 '
            f'--format={shlex.quote(fmt)} 2>/dev/null; done; true')


def week_commits(since, until):
    """({repo: {hash: (date, subject, {hosts})}}, {repo: [other folder names with the same commits]}, [hosts not reached]):
    your own commits (author = that checkout's git user.name or user.email) on every host's ~/workspace. A commit on
    two hosts counts once; a folder whose commits all show under another one is listed as that one's alias."""
    out, down = {}, []

    def one(host, target):
        script = git_logs_script(since, until)
        cmd = ["/usr/bin/ssh"] + SSH_OPTS + [target, script] if target else ["sh", "-c", script]
        try:
            return host, subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=60)
        except (OSError, subprocess.SubprocessError):
            return host, None

    with ThreadPoolExecutor(4) as ex:
        runs = list(ex.map(lambda hv: one(*hv), hosts().items()))
    for host, r in runs:
        if r is None or r.returncode == 255:
            down.append(host)
            continue
        for part in r.stdout.split("\x1e")[1:]:
            head, _, body = part.partition("\n")
            repo, *me = head.split(GIT_SEP)
            me = {x.lower() for x in me if x}
            for line in body.splitlines():
                h, date, name, email, subject = (line.split(GIT_SEP, 4) + [""] * 5)[:5]
                if h and (name.lower() in me or email.lower() in me):
                    c = out.setdefault(repo, {}).setdefault(h, (date, subject, set()))
                    c[2].add(host)
    seen, commits, aliases = {}, {}, {}
    for repo, cs in sorted(out.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        owner = {seen.get(h) for h in cs}
        if len(owner) == 1 and None not in owner:   # every commit already listed under one folder
            aliases.setdefault(owner.pop(), []).append(repo)
            continue
        commits[repo] = {h: c for h, c in cs.items() if h not in seen}
        for h in cs:
            seen.setdefault(h, repo)
    return {r: c for r, c in commits.items() if c}, aliases, down


def weekly(day=None, commits_per_repo=6):
    """The week's report as Markdown: your tasks done, repo TODO items done, commits by repo, what is in progress
    and next, and the open notes of a "Weekly Report" project."""
    since, until = week_of(day or today())
    tasks, reviews = load_tasks(), load_reviews()
    inweek = lambda d: bool(d) and since <= d <= until

    def label(t):
        text = clean(t["text"])
        title = (reviews.get(t["id"]) or {}).get("title", "")
        return title if title and (len(text) > 140 or len(text) < 25) else text   # a short or rambling note reads better as its review title

    def by_project(ts):
        g = {}
        for t in ts:
            g.setdefault(t["project"], []).append(t)
        return g

    notes = [t for t in tasks if t["project"].lower() == REPORT_PROJECT and t["state"] in ("open", "doing")]
    mine = [t for t in tasks if t["project"].lower() != REPORT_PROJECT]
    done = [t for t in mine if t["state"] == "done" and inweek(t["done"])]
    doing = [t for t in mine if t["state"] == "doing"]
    nxt = [t for t in mine if t["state"] == "open" and (t["pri"] == "high" or inweek(t["due"]) or
                                                        (t["due"] and t["due"] < until))]
    added = [t for t in mine if inweek(t["added"]) and t["state"] == "open"]

    remote = {t["repo"].split("/")[0]: t["host"] for t in tasks if t.get("host") and t["repo"] and ssh_target(t["host"])}
    todo_done = {}
    for f in repo_todos(remote):
        for i in f["items"]:
            m = DONE_DATE_RE.search(i.get("md", ""))
            if i["state"] == "done" and m and inweek(m.group(1)):
                todo_done.setdefault(f["repo"], []).append(i["text"].split(". ")[0].rstrip(".") if i["text"] else "")
    commits, aliases, down = week_commits(since, until)

    L = [f"# Weekly report: {since} to {until}", ""]
    L.append(f"{len(done)} task(s) done, {sum(map(len, todo_done.values()))} repo TODO item(s) done, "
             f"{sum(map(len, commits.values()))} commit(s) of yours in {len(commits)} repo(s); "
             f"{len(doing)} in progress, {len(added)} new task(s) still open.")
    if down:
        L.append(f"Not reached, so their commits are missing: {', '.join(down)}.")
    L.append("")
    L.append("## Done")
    for p, ts in by_project(done).items():
        L.append(f"**{p}**")
        L += [f"- {label(t)}" + (f" ({', '.join(t['ev'].split(','))})" if t["ev"] not in ("", "-") else "")
              for t in sorted(ts, key=lambda t: t["done"])]
        L.append("")
    if not done:
        L += ["Nothing ticked off on the board this week.", ""]
    if todo_done:
        L.append("## Repo TODO items done")
        for repo, items in sorted(todo_done.items()):
            L.append(f"**{repo}**")
            L += [f"- {x}" for x in items]
            L.append("")
    if commits:
        L.append("## Commits by repo")
        for repo, cs in sorted(commits.items(), key=lambda kv: -len(kv[1])):
            hs = sorted(set().union(*(h for _, _, h in cs.values())))
            also = f"; also as {', '.join(aliases[repo])}" if repo in aliases else ""
            L.append(f"**{repo}**: {len(cs)} commit(s) ({', '.join(hs)}{also})")
            for d, s, _ in sorted(cs.values(), reverse=True)[:commits_per_repo]:
                L.append(f"- {d[5:]} {s[:140]}")
            if len(cs) > commits_per_repo:
                L.append(f"- … and {len(cs) - commits_per_repo} more")
            L.append("")
    if doing or nxt:
        L.append("## In progress and next")
        for t in doing:
            L.append(f"- doing ({t['project']}): {label(t)}" + (f", since {t['since']}" if t["since"] else ""))
        for t in nxt:
            if t not in doing:
                tag = "★ " if t["pri"] == "high" else ""
                L.append(f"- {tag}{t['project']}: {label(t)}" + (f", due {t['due']}" if t["due"] else ""))
        L.append("")
    if notes:
        L.append("## Also")
        L += [f"- {t['text']}" for t in notes]
        L.append("")
    return "\n".join(L).rstrip() + "\n"


def collect():
    tasks = load_tasks()
    if take_resume(tasks) | fill_evidence(tasks):
        write_tasks(tasks)
    remote = {}
    for t in tasks:   # a project on another host: read its repo's TODO files there
        if t.get("host") and t["repo"] and ssh_target(t["host"]):
            remote[t["repo"].split("/")[0]] = t["host"]
    todos = repo_todos(remote)
    for f in todos:   # the board only unfolds open, in-progress, waiting and later items: keep the page data small
        f["next"] = sum(1 for i in f["items"] if i["pick"])   # what `room todo ready` would offer
        for i in f["items"]:
            if i["state"] not in ("open", "doing", "waiting", "later"):
                i.pop("md", None), i.pop("detail", None)
    data = {"generated": time.time(), "tasks": tasks, "reviews": load_reviews(), "todos": todos,
            "hosts": list(hosts()), "local_repos": sorted(n["id"] for n in repo_list()),
            "host_repos": {h: host_repos(h, fetch=True) for h, target in hosts().items() if target}}
    OUT_JS.write_text("window.TASKS = " + json.dumps(data, ensure_ascii=False) + ";\n")
    return data


def main():
    a = sys.argv[1:]
    cmd = a.pop(0) if a else "collect"
    if cmd == "import-todoist":
        added = import_todoist(a[0])
        print(f"imported {len(added)} task(s) into {TASKS_MD}")
        collect()
    elif cmd == "add":
        t = add_task(a[0], a[1])
        collect()
        if not t:
            return print("already there")
        print(f"added {t['id']}")
        if "--no-review" not in a and t["review"] != "skip":   # review in the background, so adding returns at once
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "review", t["id"]], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif cmd == "edit" and a and a[0].startswith("project:"):   # edit project:<name> delete
        if a[1:] != ["delete"]:
            raise SystemExit("usage: tasks.py edit project:<name> delete")
        delete_project(a[0][len("project:"):])
        collect()
    elif cmd in ("set", "edit"):
        tasks = load_tasks()
        t = next((x for x in tasks if x["id"] == a[0]), None)
        if not t:
            raise SystemExit("no task " + a[0])
        set_state(t, a[1]) if cmd == "set" else edit_task(t, tasks, a[1:])
        write_tasks(tasks)
        collect()
    elif cmd == "send":
        if a[0] == "item":   # send item <repo> <file> <line> [<host>]: a new session for a repo TODO item
            send_item(a[1], a[2], int(a[3]), a[4] if len(a) > 4 else "")
        elif a[0] == "board":   # send board <repo> <file> [<host>]: a new session that works through the file
            send_board(a[1], a[2], a[3] if len(a) > 3 else "")
        elif a[0] == "read":   # send read <session id>: an idle session reads its room mail now
            return send_read(a[1])
        else:
            send(a[0], a[1] if len(a) > 1 else None)
        collect()
    elif cmd == "review" and "--bg" in a:   # from the tab: callers wait at most 120 s, a review may take 300
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "review"] + [x for x in a if x != "--bg"],
                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("reviewing in the background")
    elif cmd == "review":
        review([x for x in a if not x.startswith("--")] or None, "--all" in a)
    elif cmd == "weekly":   # weekly [YYYY-MM-DD]: the report for that date's week (Mon–Sun), as Markdown
        print(weekly(a[0] if a else None), end="")
    elif cmd == "collect":
        d = collect()
        print(f"{len(d['tasks'])} tasks, {sum(len(f['items']) for f in d['todos'])} items in {len(d['todos'])} TODO files")
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()

"""room todo: pick, claim and close items of a repo's TODO.md board (the format `room todo format` prints).

Loaded only by `room todo …`, never on the hook path. It works on the TODO file in this checkout and needs no room
server: a claim is the item's own line (`- [~] … (since 2026-12-01, name@host)`), written under a lock and swapped
in atomically, so two sessions on one host can't both claim an item. It changes only the checkbox, the tail of the
item's first line and which section the item is in; the item's text is never rewritten or reordered.
"""
import hashlib, os, re, subprocess, sys, time
from pathlib import Path

ITEM = re.compile(r"^- \[([ ~xX-])\]\s+(.*)$")
HEAD = re.compile(r"^(#{2,4})\s+(.+?)\s*$")
CLAIM = re.compile(r"\s*\(since (\d{4}-\d\d-\d\d)(?:, ([^)]+))?\)\s*$")
WAITING = re.compile(r"\s*\(waiting: ([^)]+)\)\s*$")
EMPTY = re.compile(r"^_?\((nothing|none|empty)\)_?$", re.I)
STALE_DAYS = 3   # a claim older than this is shown as stale and may be taken over with --force
# canonical sections, in board order; a board's own heading counts as one of them when it matches the pattern
KINDS = [("doing", "In progress", r"\b(in progress|doing|current|active|now)\b"),
         ("waiting", "Waiting", r"\b(waiting|blocked|on hold|parked)\b"),
         ("next", "Next", r"^(next|up next|todo|to do|open|ready)\b"),
         ("later", "Later", r"\b(later|future|someday|backlog|not planned)\b"),
         ("done", "Done", r"\b(done|finished|shipped|closed|completed)\b"),
         ("dropped", "Rejected", r"\b(reject|dropped|won't|wont|abandon|not fixable)")]
ORDER = [k for k, _, _ in KINDS]
TITLE = {k: t for k, t, _ in KINDS}

FORMAT = """# TODO.md format

One convention for every `TODO.md` in the workspace (and for switchboard's `tasks/tasks.md`), so switchboard's Tasks
tab can read them and sessions can pick and close items with `room todo`. Add this line to a repo's `CLAUDE.md`:

    Keep TODO.md in the format `room todo format` prints; pick and close items with `room todo`.

## Shape

```markdown
# <Project>: work board

One or two lines: what this board covers, and where measurements and decisions go (not here).

## In progress
- [~] **Short title.** One or two sentences of detail; file paths in backticks. (since 2026-11-24, ocr-bench-70@RTX)

## Waiting
- [ ] **Ask the customer: short question.** Why it blocks work. (waiting: the customer, asked by mail 11-20)

## Next
- [ ] **Short title.** Detail.
  - Why: the reason or measurement that makes it worth doing.
  - Steps: only when the order matters.

## Later
- [ ] **Short title.** Detail.

## Done
- [x] **Short title.** What shipped. — `a1b2c3d`, accuracy_log 11-23 (2026-11-23)

## Rejected
- [-] **Short title.** — the number or reason that killed it (2026-11-20)
```

## Rules

- **One item per line**, starting `- [ ]`, `- [~]`, `- [x]` or `- [-]` (open, in progress, done, dropped).
  Continuation lines are indented under the item: plain `- Why:`, `- Next:`, `- Steps:` sub-bullets, never
  sub-checkboxes (a nested `- [ ]` reads as a separate item). One item per thing that can be closed on its own.
- **Bold title first**, ending with a full stop, then the detail. The title alone should say what to do; it is also
  the item's id in `room todo`, so keep it unique on the board.
- **Move items between sections; don't delete them.** Done and Rejected are the record, so a later session
  doesn't re-open a settled question. Newest first in both.
- **In progress says who:** `(since <date>, <session>@<host>)`, written by `room todo claim`. One claim per item.
- **Done says where it is recorded:** a commit, a log entry or a deployed version, and the date. Merged is not done
  when the item asked for a deployment.
- **Waiting** holds items blocked on someone else (the customer, another team, the owner), ending
  `(waiting: who)`. Sessions never pick them. A Next item that turns out to need someone's decision moves here.
- **A paused project** keeps its items as `[ ]`: under Waiting when someone else must act first, under Later when it
  may simply resume. Neither counts as open work (switchboard's Tasks tab, `room todo ready`); `[-]` is only for
  rejected. A long parked list can go to a `TODO-archive.md`, with one line under Waiting pointing to it.
- **Dates** in `(YYYY-MM-DD)` at the end of a line when they matter.
- **Sections** are only these six, in this order; leave one out if it's empty.
- **Priority is order** within a section, top first; commitments (what was promised) go above nice-to-haves.
- **Background goes in the header**, in two lines at most: what was promised and where the full text is.
- **Not here:** measured results (they belong in the repo's logs), long plans (link a `PLAN.md`), status essays.

## room todo

    room todo [ready [FILE]]          In progress (who, since when) and the Next items free to pick, with ids
    room todo show <id>               one item with its detail lines
    room todo claim <id>              move it to In progress under your name; fails if someone holds it
    room todo done <id> "<evidence>"  move it to Done: commit, log entry or deployed version
    room todo drop <id> "<reason>"    move it to Rejected
    room todo wait <id> "<who>"       move it to Waiting
    room todo release <id>            give a claim back (top of Next)

Before claiming, check the item is still open (the code, `git log`): if it is already done, `done` it with the
evidence; if it needs someone else, `wait` it. Claim one item at a time.
"""


def today():
    return time.strftime("%Y-%m-%d")


def kind_of(title):
    t = title.lower()
    for k, _, pat in KINDS:
        if re.search(pat, t):
            return k
    return "other"


def title_of(text):
    m = re.search(r"\*\*(.+?)\*\*", text[:200])
    t = m.group(1) if m else text[:80]
    return " ".join(re.sub(r"[`*_]", "", t).lower().split()).rstrip(".:")


def item_id(title, n=1):
    """6 hex characters from the title; the n-th item with the same title gets its own."""
    return hashlib.sha1((title + (f"#{n}" if n > 1 else "")).encode()).hexdigest()[:6]


class Board:
    """A TODO file as lines, with its sections and top-level checkbox items (each with its indented lines)."""

    def __init__(self, path, text=None):   # text: the file's content when it was read elsewhere (another host)
        self.path = Path(path)
        self.lines = (self.path.read_text() if text is None else text).split("\n")
        self.parse()

    def parse(self):
        self.sections, self.items, sec, cur, code = [], [], None, None, False
        for i, line in enumerate(self.lines):
            if line.strip().startswith("```"):
                code = not code
            if code:
                continue
            m = HEAD.match(line)
            if m:
                sec = {"title": m.group(2), "kind": kind_of(m.group(2)), "line": i}
                self.sections.append(sec)
                cur = None
                continue
            m = ITEM.match(line)
            if m:
                cur = {"mark": m.group(1), "text": m.group(2), "line": i, "end": i + 1,
                       "section": sec or {"title": "", "kind": "other", "line": -1}}
                self.items.append(cur)
                continue
            if cur and line[:1] in (" ", "\t") and line.strip():
                cur["end"] = i + 1
            elif line.strip():
                cur = None
        seen = {}
        for it in self.items:
            t = title_of(it["text"])
            n = seen[t] = seen.get(t, 0) + 1
            it["id"], it["title"] = item_id(t, n), t
            c = CLAIM.search(it["text"])
            it["claim"] = (c.group(2) or "", c.group(1)) if it["mark"] == "~" and c else None
            w = WAITING.search(it["text"])
            it["waiting"] = w.group(1) if w else ""

    def state(self, it):
        if it["mark"] in "xX":
            return "done"
        if it["mark"] == "-":
            return "dropped"
        if it["mark"] == "~":
            return "doing"
        if it["waiting"] or it["section"]["kind"] == "waiting":
            return "waiting"
        return it["section"]["kind"] if it["section"]["kind"] in ("next", "later") else "other"

    def problems(self):
        """Mistakes that change what `ready` offers without any error: a lost or unknown heading, Waiting items that
        name no one, "(waiting: …)" items outside Waiting, open items under Done or Rejected."""
        out = []
        known = [t.lower() for _, t, _ in KINDS]
        odd = [s["title"] for s in self.sections
               if not any(re.match(re.escape(k) + r"(\W|$)", s["title"].lower()) for k in known)]
        if odd:
            out.append("sections not in the format (their open items are never picked): " + ", ".join(odd))
        open_ = [it for it in self.items if it["mark"] == " "]
        n = sum(1 for it in open_ if it["section"]["kind"] == "waiting" and not it["waiting"])
        if n:
            out.append(f"{n} item(s) under Waiting don't end their first line with \"(waiting: who)\" (a lost heading, or a wrapped item?)")
        n = sum(1 for it in open_ if it["waiting"] and it["section"]["kind"] != "waiting")
        if n:
            out.append(f"{n} item(s) end \"(waiting: …)\" outside Waiting: move them there")
        n = sum(1 for it in open_ if it["section"]["kind"] in ("done", "dropped"))
        if n:
            out.append(f"{n} open [ ] item(s) under Done or Rejected")
        return out

    def find(self, ident):
        hits = [it for it in self.items if it["id"].startswith(ident.lower())] if len(ident) >= 3 else []
        if not hits:
            raise RuntimeError(f"no item {ident!r} in {self.path} (ids: `room todo ready --all`)")
        if len(hits) > 1:
            raise RuntimeError(f"{ident!r} matches {len(hits)} items; give more of the id")
        return hits[0]

    def block(self, it):
        return self.lines[it["line"]:it["end"]]

    def target(self, kind):
        """The section an item of this kind moves to: the first heading that starts like it ("Blocked", "Future
        work", "Rejected, with …"), so a "P1 (done 10-13)" phase heading doesn't collect every Done item."""
        pat = dict((k, p) for k, _, p in KINDS)[kind]
        return next((s for s in self.sections if re.match(pat.replace(r"\b(", "(", 1), s["title"].lower())), None)

    def move(self, it, kind, mark, text, top):
        """Take the item's lines out and put them, with a new first line, into the section of that kind."""
        block = [f"- [{mark}] {text}"] + self.block(it)[1:]
        at = it["line"]
        del self.lines[at:it["end"]]
        if 0 < at < len(self.lines) and not self.lines[at].strip() and not self.lines[at - 1].strip():
            del self.lines[at]   # don't leave two blank lines where the item was
        self.parse()
        sec = self.target(kind)
        if sec is None:   # add the section where the format puts it
            after = next((s for s in self.sections if s["kind"] in ORDER and ORDER.index(s["kind"]) > ORDER.index(kind)),
                         None)
            at = after["line"] if after else len(self.lines)
            while at > 0 and not self.lines[at - 1].strip() and after is None:
                at -= 1
            new = ([""] if at and self.lines[at - 1].strip() else []) + [f"## {TITLE[kind]}", ""] + block + [""]
            self.lines[at:at] = new
            return self.parse()
        nxt = next((s["line"] for s in self.sections if s["line"] > sec["line"]), len(self.lines))
        ph = next((i for i in range(sec["line"] + 1, nxt) if EMPTY.match(self.lines[i].strip())), None)
        if ph is not None:   # "_(nothing)_" goes away when the section gets an item
            del self.lines[ph]
            if ph < len(self.lines) and not self.lines[ph].strip() and not self.lines[ph - 1].strip():
                del self.lines[ph]
            self.parse()
            sec = self.target(kind)
            nxt = next((s["line"] for s in self.sections if s["line"] > sec["line"]), len(self.lines))
        own = [x for x in self.items if x["section"] is sec]
        if own:
            at = own[0]["line"] if top else own[-1]["end"]
        else:   # no items yet: after the heading and any intro text, with a blank line around
            at = max([sec["line"]] + [i for i in range(sec["line"] + 1, nxt) if self.lines[i].strip()]) + 1
            block = [""] + block + ([""] if at < len(self.lines) and self.lines[at].strip() else [])
        self.lines[at:at] = block
        self.parse()

    def save(self):
        tmp = self.path.with_name(f".{self.path.name}.room-todo-{os.getpid()}")
        tmp.write_text("\n".join(self.lines))
        os.chmod(tmp, self.path.stat().st_mode & 0o777)
        os.replace(tmp, self.path)


# ---- which file, who am I ------------------------------------------------------------------------------------
def git(args, cwd):
    try:
        r = subprocess.run(["git", "-C", str(cwd)] + args, capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def board_path(arg):
    if arg:
        p = Path(arg).expanduser()
        if p.is_dir():
            p = p / "TODO.md"
        if not p.exists():
            raise RuntimeError(f"no file {p}")
        return p
    top = Path(git(["rev-parse", "--show-toplevel"], os.getcwd()) or os.getcwd())
    cwd = Path(os.getcwd())
    for d in [cwd] + [x for x in cwd.parents if top in [x] + list(x.parents)]:   # nearest TODO.md up to the repo top
        if (d / "TODO.md").exists():
            return d / "TODO.md"
    found = [f for f in git(["ls-files", "--cached", "--others", "--exclude-standard"], top).splitlines()
             if f.endswith("TODO.md")]
    if len(found) == 1:
        return top / found[0]
    if found:
        raise RuntimeError("several TODO files here; name one: " + ", ".join(found))
    raise RuntimeError(f"no TODO.md in {top}")


def lock(path):
    import fcntl
    d = Path.home() / ".cache" / "switchboard"
    d.mkdir(parents=True, exist_ok=True)
    f = open(d / ("todo-" + hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:12] + ".lock"), "w")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def whoami(room):
    s = room.current_session()
    if s:
        name = s.get("name") or room.session_name(s["sessionId"]) or s["sessionId"][:8]
    else:
        name = "you"
    return f"{name}@{room.host_label()}"


# ---- commands -------------------------------------------------------------------------------------------------
def days(d):
    try:
        return int((time.time() - time.mktime(time.strptime(d, "%Y-%m-%d"))) // 86400)
    except ValueError:
        return 0


def short(it, width=110):
    t = re.sub(r"\s+", " ", it["text"])
    return t if len(t) <= width else t[:width - 1] + "…"


def cmd_ready(a, room):
    path = board_path(a.file)
    b = Board(path)
    age = git(["log", "-1", "--format=%cr", "--", path.name], path.parent)
    by = {}
    for it in b.items:
        by.setdefault(b.state(it), []).append(it)
    top = git(["rev-parse", "--show-toplevel"], path.parent)
    name = os.path.relpath(path, top) if top else str(path)
    print(f"{name}  (last committed {age or 'never'}; ids are for `room todo show|claim|done <id>`)")
    doing = by.get("doing", [])
    if doing:
        print("\nIn progress:")
        for it in doing:
            who, since = it["claim"] or ("?", "")
            stale = f", stale: claim --force to take it over" if since and days(since) > STALE_DAYS else ""
            print(f"  {it['id']}  {who} since {since or '?'}{stale}\n          {short(it)}")
    nxt = by.get("next", [])
    print("\nNext, free to pick (top first):" if nxt else "\nNothing in Next to pick.")
    for it in nxt:
        print(f"  {it['id']}  L{it['line'] + 1:<4} {short(it)}")
    rest = {k: len(by.get(k, [])) for k in ("waiting", "later", "other")}
    if a.all:
        for k, label in (("waiting", "Waiting (not picked)"), ("later", "Later"), ("other", "Open in other sections")):
            if by.get(k):
                print(f"\n{label}:")
                for it in by[k]:
                    sec = f"[{it['section']['title']}] " if k == "other" else ""
                    print(f"  {it['id']}  L{it['line'] + 1:<4} {sec}{short(it)}")
    elif any(rest.values()):
        print("\nAlso: " + ", ".join(f"{n} {k}" for k, n in rest.items() if n) +
              " (--all lists them; open items outside a Next section are never picked)")
    print(f"\nDone {len(by.get('done', []))}, rejected {len(by.get('dropped', []))}.")
    for p in b.problems():
        print("Check the board: " + p)


def cmd_show(a, room):
    b = Board(board_path(a.file))
    it = b.find(a.id)
    print(f"{b.path}:{it['line'] + 1}  [{it['section']['title'] or '(no section)'}]  {b.state(it)}")
    print("\n".join(b.block(it)))


def change(a, room, op):
    path = board_path(a.file)
    with lock(path):
        b = Board(path)
        it = b.find(a.id)
        st, text = b.state(it), CLAIM.sub("", WAITING.sub("", it["text"])).rstrip()
        me = whoami(room)
        note = " ".join(getattr(a, "note", None) or []).strip()
        if op == "claim":
            if st == "doing":
                who, since = it["claim"] or ("someone", "")
                if who == me:
                    return print(f"you already hold {it['id']}")
                if not a.force:
                    raise RuntimeError(f"{it['id']} is held by {who} since {since or '?'}: pick another "
                                       f"(--force takes it over, only for an abandoned claim)")
            elif st in ("done", "dropped"):
                raise RuntimeError(f"{it['id']} is closed ({st})")
            elif st == "waiting" and not a.force:
                raise RuntimeError(f"{it['id']} is waiting on {it['waiting'] or 'someone else'}; not for picking")
            b.move(it, "doing", "~", f"{text} (since {today()}, {me})", top=False)
            msg = f"claimed {it['id']} as {me}: {it['title']}. Close it with `room todo done {it['id']} \"<evidence>\"`."
        elif op in ("done", "drop"):
            if not note:
                raise RuntimeError("say where it is recorded (commit, log entry, deployed version)" if op == "done"
                                   else "say why (the number or reason)")
            if st in ("done", "dropped"):
                raise RuntimeError(f"{it['id']} is already {st}")
            kind, mark = ("done", "x") if op == "done" else ("dropped", "-")
            b.move(it, kind, mark, f"{text} — {note} ({today()})", top=True)
            msg = f"{op} {it['id']}: {it['title']}"
        elif op == "wait":
            if not note:
                raise RuntimeError("say who it waits on")
            b.move(it, "waiting", " ", f"{text} (waiting: {note})", top=False)
            msg = f"{it['id']} now waits on {note}"
        else:   # release
            if st != "doing":
                raise RuntimeError(f"{it['id']} isn't claimed")
            b.move(it, "next", " ", text, top=True)
            msg = f"released {it['id']} to the top of Next"
        b.save()
    print(msg)


def cmd_format(a, room):
    sys.stdout.write(FORMAT)


def run(op, a, room):
    {"ready": cmd_ready, "show": cmd_show, "format": cmd_format}.get(op, lambda a, r: change(a, r, op))(a, room)


if __name__ == "__main__":   # deploy.sh writes tasks/TODO_FORMAT.md from this
    sys.stdout.write(FORMAT)

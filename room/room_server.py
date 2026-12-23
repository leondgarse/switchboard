#!/usr/bin/env python3
"""switchboard room server: a mailbox for Claude Code sessions on several hosts.

One small HTTP + SQLite service on the LAN. It stores sessions, links and messages and does nothing on its
own: sessions (through their hooks and the `room` CLI) post and fetch. No agent runs here.

  room serve   (or: python3 room_server.py) [--host 0.0.0.0] [--port 8766] [--db ~/.local/share/switchboard/room.db]

Every request needs `Authorization: Bearer <token>`; the token is read from $ROOM_TOKEN or
~/.config/switchboard/room.json ("token"). Python 3.9+, stdlib only.
"""
import argparse, fnmatch, hmac, json, os, re, select, socket, sqlite3, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

LIVE_FOR = 6 * 3600          # a session not seen for this long (and not ended) counts as gone quiet
AUTO_NOTICE_EVERY = 30 * 60  # one "edited X" notice per session/link/file in this window
SAME_FILE_WINDOW = 20 * 60   # "another session edited this file" warning window
MAX_BODY = 4000
HOLD_FOR = 7 * 86400         # a link message held for a repo with no live session waits this long for one to start

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, host TEXT, name TEXT, cwd TEXT, repo TEXT,
  status TEXT DEFAULT '', started REAL, last_seen REAL, ended REAL);
CREATE TABLE IF NOT EXISTS links (name TEXT PRIMARY KEY, purpose TEXT, created REAL, created_by TEXT);
CREATE TABLE IF NOT EXISTS members (link TEXT, member TEXT, watch TEXT DEFAULT '[]', joined REAL,
  PRIMARY KEY (link, member));
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sender TEXT, to_spec TEXT,
  link TEXT, kind TEXT, body TEXT, reply_to INTEGER);
CREATE TABLE IF NOT EXISTS deliveries (msg INTEGER, session TEXT, read REAL, PRIMARY KEY (msg, session));
CREATE TABLE IF NOT EXISTS touches (session TEXT, repo TEXT, path TEXT, ts REAL, PRIMARY KEY (session, repo, path));
CREATE TABLE IF NOT EXISTS notices (session TEXT, link TEXT, path TEXT, ts REAL, PRIMARY KEY (session, link, path));
CREATE INDEX IF NOT EXISTS deliveries_by_session ON deliveries (session, read);
"""


class Room:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if "version" not in {r["name"] for r in self.q("PRAGMA table_info(sessions)")}:   # added in 0.1.4
            self.db.execute("ALTER TABLE sessions ADD COLUMN version TEXT DEFAULT ''")
        if "next" not in {r["name"] for r in self.q("PRAGMA table_info(sessions)")}:   # the fork that carries on for it
            self.db.execute("ALTER TABLE sessions ADD COLUMN next TEXT DEFAULT ''")
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)   # wakes /wait long-polls when a message arrives
        self.polls = {}   # in memory: id(handler) -> (session, "listen" | "wait #N"), while a long-poll is open

    def q(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # ---- sessions -------------------------------------------------------------------------------------
    def seen(self, sid, host=None, name=None, cwd=None, repo=None, ended=False):
        now = time.time()
        row = self.q("SELECT * FROM sessions WHERE id=?", sid)
        if not row:
            self.db.execute("INSERT INTO sessions (id, host, name, cwd, repo, started, last_seen, ended) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (sid, host or "", name or "", cwd or "", repo or "", now, now, now if ended else None))
        else:
            r = row[0]
            self.db.execute("UPDATE sessions SET host=?, name=?, cwd=?, repo=?, last_seen=?, ended=? WHERE id=?",
                            (host or r["host"], name or r["name"], cwd or r["cwd"], repo or r["repo"], now,
                             now if ended else None, sid))
        if not ended:
            self.claim(sid)
            self.inherit(sid)

    def claim(self, sid):
        """Hand a session the link messages held for its repo while no session of it was live (first one wins)."""
        repo = (self.q("SELECT repo FROM sessions WHERE id=?", sid) or [{}])[0].get("repo")
        if not repo or not self.q("SELECT 1 FROM deliveries WHERE session=? LIMIT 1", "r:" + repo):
            return
        self.db.execute("UPDATE OR IGNORE deliveries SET session=? WHERE session=?", (sid, "r:" + repo))
        self.db.execute("DELETE FROM deliveries WHERE session=?", ("r:" + repo,))   # ones it already had as s: member

    def sessions(self):
        now = time.time()
        out = self.q("SELECT * FROM sessions ORDER BY last_seen DESC")
        for s in out:
            s["state"] = "exited" if s["ended"] else ("live" if now - s["last_seen"] < LIVE_FOR else "quiet")
            s["polling"] = sorted({what for sid, what in self.polls.values() if sid == s["id"]})
            s["links"] = [m["link"] for m in self.q(
                "SELECT link FROM members WHERE member=? OR member=?", "s:" + s["id"], "r:" + (s["repo"] or "-"))]
        return out

    # ---- forks ----------------------------------------------------------------------------------------
    # A forked session has a new id, but it carries on the old one's conversation: it joins the old one's links and gets
    # its mail (sessions.next), until the old session is used again or the fork exits.
    def fork(self, parent, sid):
        if parent == sid or not self.q("SELECT 1 FROM sessions WHERE id=?", parent):
            return
        self.db.execute("INSERT OR IGNORE INTO members (link, member, watch, joined) "
                        "SELECT link, ?, watch, ? FROM members WHERE member=?", ("s:" + sid, time.time(), "s:" + parent))
        self.db.execute("UPDATE sessions SET next=? WHERE id=?", (sid, parent))
        self.inherit(sid)

    def used(self, sid):
        """The session itself did something (not just a listener left running): its mail is its own again."""
        self.db.execute("UPDATE sessions SET next='' WHERE id=? AND next<>''", (sid,))

    def heir(self, sid, kind, reply_to=None):
        """Who gets a message for sid now: itself while an open listen or wait of its own would print it, else its fork."""
        been = {sid}
        while not {"listen --all", f"wait #{reply_to}", "listen" if kind in ("ask", "reply") else None} & {
                what for s, what in self.polls.values() if s == sid}:
            r = self.q("SELECT n.id FROM sessions s JOIN sessions n ON n.id=s.next WHERE s.id=? AND n.ended IS NULL", sid)
            if not r or r[0]["id"] in been:
                break
            sid = r[0]["id"]
            been.add(sid)
        return sid

    def forked_from(self, sid):
        """The sessions sid carries on for, nearest first."""
        out, todo = [], [sid]
        while todo:
            for r in self.q("SELECT id FROM sessions WHERE next=?", todo.pop()):
                if r["id"] != sid and r["id"] not in out:
                    out.append(r["id"])
                    todo.append(r["id"])
        return out

    def inherit(self, sid):
        """Move the unread mail of the sessions sid carries on for to sid."""
        for old in self.forked_from(sid):
            for m in self.q("SELECT m.id, m.sender, m.kind, m.reply_to FROM deliveries d JOIN messages m ON m.id=d.msg "
                            "WHERE d.session=? AND d.read IS NULL", old):
                if self.heir(old, m["kind"], m["reply_to"]) != sid:
                    continue
                if m["sender"] != sid:   # never its own message back
                    self.db.execute("INSERT OR IGNORE INTO deliveries (msg, session) VALUES (?,?)", (m["id"], sid))
                self.db.execute("DELETE FROM deliveries WHERE msg=? AND session=?", (m["id"], old))

    def resolve_session(self, who):
        """Session id, unique id prefix, session name, or name@host as `room who` prints it (most recently seen wins)."""
        name, _, host = who.rpartition("@")
        r = self.q("SELECT id FROM sessions WHERE id=?", who) or \
            (self.q("SELECT id FROM sessions WHERE name=? AND lower(host)=lower(?) ORDER BY last_seen DESC LIMIT 1",
                    name, host) if name else []) or \
            self.q("SELECT id FROM sessions WHERE name=? ORDER BY last_seen DESC LIMIT 1", who) or \
            (self.q("SELECT id FROM sessions WHERE id LIKE ?", who + "%") if len(who) >= 6 else [])
        return r[0]["id"] if len(r) == 1 else None

    # ---- links ----------------------------------------------------------------------------------------
    def link_members(self, link, held=None):
        """Session ids in a link: joined sessions (even if exited) + live sessions of joined repos.
        A repo member with no live session goes into `held` (a set) when one is given."""
        ids = set()
        for m in self.q("SELECT member FROM members WHERE link=?", link):
            kind, val = m["member"].split(":", 1)
            if kind == "s":
                ids.add(val)
            else:
                live = {s["id"] for s in self.q(
                    "SELECT id FROM sessions WHERE repo=? AND ended IS NULL AND last_seen>?", val, time.time() - LIVE_FOR)}
                ids |= live
                if not live and held is not None:
                    held.add(val)
        return ids

    def links(self):
        out = self.q("SELECT * FROM links ORDER BY name")
        for l in out:
            l["members"] = [dict(m, watch=json.loads(m["watch"])) for m in self.q(
                "SELECT member, watch, joined FROM members WHERE link=? ORDER BY member", l["name"])]
            l["sessions"] = sorted(self.link_members(l["name"]))
        return out

    # ---- messages -------------------------------------------------------------------------------------
    def send(self, sender, to, body, kind="notify", reply_to=None):
        body = (body or "").strip()[:MAX_BODY]
        if not body:
            raise ValueError("empty message")
        if reply_to is not None and (type(reply_to) is not int or not 0 < reply_to < 2**63):
            raise ValueError("invalid reply ID")
        link, held = None, set()
        if to.startswith("link:"):
            link = to[5:]
            if not self.q("SELECT 1 FROM links WHERE name=?", link):
                raise ValueError(f"no link named {link!r} (room link list)")
            rcpt = self.link_members(link, held)
            held.discard((self.q("SELECT repo FROM sessions WHERE id=?", sender) or [{}])[0].get("repo"))
        elif to.startswith("repo:"):
            rcpt = {s["id"] for s in self.q("SELECT id FROM sessions WHERE repo=? AND ended IS NULL AND last_seen>?",
                                            to[5:], time.time() - LIVE_FOR)}
        elif to == "all" or to.startswith("host:"):   # every live session, or every live one on one host
            rows = self.q("SELECT id, host FROM sessions WHERE ended IS NULL AND last_seen>? AND id NOT LIKE 'human:%'",
                          time.time() - LIVE_FOR)
            rcpt = {r["id"] for r in rows if to == "all" or r["host"].lower() == to[5:].lower()}
        else:
            sid = self.resolve_session(to)
            if not sid:
                raise ValueError(f"no single session matches {to!r} (room who)")
            rcpt = {sid}
        rcpt = {self.heir(r, kind, reply_to) for r in rcpt}
        rcpt.discard(sender)
        if not rcpt and not held:
            raise ValueError(f"nobody to deliver to for {to!r}")
        if reply_to and not link:   # a reply to a link message stays in that link's thread
            parent = self.q("SELECT link FROM messages WHERE id=?", reply_to)
            link = parent[0]["link"] if parent else None
        now = time.time()
        cur = self.db.execute("INSERT INTO messages (ts, sender, to_spec, link, kind, body, reply_to) VALUES (?,?,?,?,?,?,?)",
                              (now, sender, to, link, kind, body, reply_to))
        mid = cur.lastrowid
        self.db.executemany("INSERT INTO deliveries (msg, session) VALUES (?,?)",
                            [(mid, r) for r in sorted(rcpt)] + [(mid, "r:" + h) for h in sorted(held)])
        if kind == "reply" and reply_to:
            self.ack(sender, [reply_to], now)
        self.db.execute("DELETE FROM deliveries WHERE session LIKE 'r:%' AND msg IN (SELECT id FROM messages WHERE ts<?)",
                        (time.time() - HOLD_FOR,))
        self.cond.notify_all()
        return {"id": mid, "recipients": sorted(rcpt), "held": sorted(held)}   # held: repos waiting for a session

    def ack(self, sid, ids, when=None):
        if not isinstance(ids, list) or not ids or any(type(i) is not int or not 0 < i < 2**63 for i in ids):
            raise ValueError("expected positive message IDs")
        params = [when if when is not None else time.time(), sid, *ids]
        marks = ",".join("?" for _ in ids)
        return self.db.execute(f"UPDATE deliveries SET read=? WHERE session=? AND read IS NULL AND msg IN ({marks})",
                               params).rowcount

    def reconcile(self, apply=False):
        # Use the earliest explicit reply by this recipient. Ignore mentions and invalid forward references.
        rows = self.q("""SELECT d.session, d.msg, MIN(m.ts) AS stamp FROM messages m
                         JOIN deliveries d ON d.msg=m.reply_to AND d.session=m.sender
                         WHERE d.read IS NULL AND m.kind='reply' AND m.id>d.msg AND m.ts IS NOT NULL
                         GROUP BY d.session, d.msg ORDER BY d.session, d.msg""")
        if apply and rows:
            self.db.execute("BEGIN")
            with self.db:
                self.db.executemany("UPDATE deliveries SET read=:stamp WHERE session=:session AND msg=:msg AND read IS NULL",
                                    rows)
        return rows

    def inbox(self, sid, mark=True, kinds=None, ids=None, limit=None):
        rows = self.q("""SELECT m.*, s.name AS sender_name, s.host AS sender_host FROM deliveries d
                         JOIN messages m ON m.id=d.msg LEFT JOIN sessions s ON s.id=m.sender
                         WHERE d.session=? AND d.read IS NULL ORDER BY m.id""", sid)
        if kinds:
            rows = [r for r in rows if r["kind"] in kinds]
        if ids is not None:   # only these messages (the board marks one conversation read)
            rows = [r for r in rows if r["id"] in ids]
        rows = rows[:limit]
        if mark and rows:
            self.db.executemany("UPDATE deliveries SET read=? WHERE msg=? AND session=?",
                                [(time.time(), r["id"], sid) for r in rows])
        return rows

    def unread(self):
        return {r["session"]: r["n"] for r in self.q(
            "SELECT session, COUNT(*) AS n FROM deliveries WHERE read IS NULL GROUP BY session")}

    def waiting(self, sid):
        """Unread for over 2 minutes: a working session's hooks deliver sooner than that."""
        return self.q("SELECT COUNT(*) AS n FROM deliveries d JOIN messages m ON m.id=d.msg "
                      "WHERE d.session=? AND d.read IS NULL AND m.ts<?", sid, time.time() - 120)[0]["n"]

    def pending(self):
        """Unread message ids per session, oldest first (the page shows who they are from)."""
        out = {}
        for r in self.q("SELECT session, msg FROM deliveries WHERE read IS NULL ORDER BY msg"):
            out.setdefault(r["session"], []).append(r["msg"])
        return out

    def conversation_messages(self, limit=200):
        """Newest messages per conversation for the dashboard, newest first overall."""
        # A DM has one delivery. Use its original recipient even if to_spec was a
        # name or an id prefix. Rank only keys so the sort doesn't copy bodies.
        return self.q("""
            WITH routes AS (
                SELECT id, sender,
                    CASE WHEN link IS NOT NULL THEN 'link'
                         WHEN to_spec = 'all' OR to_spec GLOB 'host:*' OR to_spec GLOB 'repo:*' THEN 'broadcast'
                         ELSE 'dm' END AS kind,
                    link, to_spec
                FROM messages
            ), targets AS (
                SELECT id, sender, kind,
                    CASE kind WHEN 'link' THEN link WHEN 'broadcast' THEN to_spec
                         ELSE COALESCE((SELECT session FROM deliveries WHERE msg = routes.id LIMIT 1), to_spec)
                    END AS target
                FROM routes
            ), ranked AS (
                SELECT id, CASE WHEN kind = 'dm' THEN target END AS recipient_id,
                    row_number() OVER (
                        PARTITION BY kind,
                            CASE WHEN kind = 'dm' THEN min(sender, target) ELSE target END,
                            CASE WHEN kind = 'dm' THEN max(sender, target) END
                        ORDER BY id DESC
                    ) AS position
                FROM targets
            )
            SELECT m.*, s.name AS sender_name, s.host AS sender_host, r.recipient_id,
                (SELECT COUNT(*) FROM deliveries WHERE msg = m.id) AS recipients
            FROM ranked r JOIN messages m ON m.id = r.id
            LEFT JOIN sessions s ON s.id = m.sender
            WHERE r.position <= ? ORDER BY m.id DESC
        """, limit)

    def thread(self, link=None, limit=100):
        where, args = ("WHERE m.link=?", (link,)) if link else ("", ())
        return self.q(f"""SELECT m.*, s.name AS sender_name, s.host AS sender_host FROM messages m
                          LEFT JOIN sessions s ON s.id=m.sender {where} ORDER BY m.id DESC LIMIT {int(limit)}""", *args)

    # ---- file touches ---------------------------------------------------------------------------------
    def touch(self, sid, repo, path):
        """Record an edit. Returns warnings for the editor; posts watched-file notices to links."""
        now = time.time()
        self.db.execute("INSERT OR REPLACE INTO touches VALUES (?,?,?,?)", (sid, repo, path, now))
        warn = [dict(r) for r in self.q(
            """SELECT t.session, t.ts, COALESCE(NULLIF(s.name, ''), substr(t.session, 1, 8)) AS name, s.host FROM touches t JOIN sessions s ON s.id=t.session
               WHERE t.repo=? AND t.path=? AND t.session<>? AND t.ts>? AND s.ended IS NULL""",
            repo, path, sid, now - SAME_FILE_WINDOW)]
        me = self.q("SELECT name, host FROM sessions WHERE id=?", sid)
        who = f"{me[0]['name'] or sid[:8]}@{me[0]['host']}" if me else sid[:8]
        posted = []
        for m in self.q("SELECT link, member, watch FROM members WHERE member=? OR member=?", "s:" + sid, "r:" + repo):
            globs = json.loads(m["watch"])
            if not globs or not any(fnmatch.fnmatch(path, g) for g in globs):
                continue
            last = self.q("SELECT ts FROM notices WHERE session=? AND link=? AND path=?", sid, m["link"], path)
            if last and now - last[0]["ts"] < AUTO_NOTICE_EVERY:
                continue
            self.db.execute("INSERT OR REPLACE INTO notices VALUES (?,?,?,?)", (sid, m["link"], path, now))
            try:
                self.send(sid, "link:" + m["link"], f"[auto] {who} edited {repo}/{path}", kind="auto")
                posted.append(m["link"])
            except ValueError:
                pass   # nobody else in the link right now
        return {"others": warn, "noticed": posted}


class Handler(BaseHTTPRequestHandler):
    room = None
    token = None

    def reply(self, code, obj=None):
        body = json.dumps(obj if obj is not None else {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def client_gone(self):
        """True once the client of this long-poll has closed its connection (its process was stopped)."""
        try:
            if select.select([self.connection], [], [], 0)[0]:
                return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True
        return False

    def long_poll(self, R, sid, what, fetch, timeout):
        """Hold the request until fetch() returns rows or the timeout passes; listed in `who` while open."""
        deadline = time.time() + min(float(timeout), 3600)
        R.polls[id(self)] = (sid, what)
        try:
            while True:
                rows = fetch()
                if rows:
                    return self.reply(200, rows)
                left = deadline - time.time()
                if left <= 0 or self.client_gone():
                    return self.reply(200, [])
                R.cond.wait(min(left, 10))
        finally:
            R.polls.pop(id(self), None)

    def authed(self):
        if hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + self.token).encode()):
            return True
        self.reply(401, {"error": "bad token"})
        return False

    def body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        if not self.authed():
            return
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        R = self.room
        try:
            with R.lock:
                if u.path == "/sessions":
                    return self.reply(200, R.sessions())
                if u.path == "/links":
                    return self.reply(200, R.links())
                if u.path == "/unread":
                    return self.reply(200, R.unread())
                if u.path == "/thread":
                    return self.reply(200, R.thread(qs.get("link"), int(qs.get("limit", 100))))
                if u.path == "/state":   # everything the page needs, in one call
                    return self.reply(200, {"sessions": R.sessions(), "links": R.links(), "unread": R.unread(),
                                            "pending": R.pending(), "messages": R.conversation_messages()})
                if u.path == "/inbox":
                    kinds = qs["kinds"].split(",") if qs.get("kinds") else None
                    mark = qs.get("mark", "1") == "1"
                    if qs.get("session"):
                        if mark:   # a peek may be someone else's
                            R.used(qs["session"])
                        R.seen(qs["session"])
                    ids = {int(x) for x in qs["ids"].split(",") if x.isdigit()} if "ids" in qs else None
                    return self.reply(200, R.inbox(qs["session"], mark, kinds, ids, int(qs["limit"]) if "limit" in qs else None))
                if u.path == "/listen":   # long-poll for any new message (of some kinds) for a session
                    sid = qs["session"]
                    kinds = qs["kinds"].split(",") if qs.get("kinds") else None

                    def fetch():
                        R.seen(sid)   # a listening session counts as live, not gone quiet
                        return R.inbox(sid, True, kinds)
                    return self.long_poll(R, sid, "listen" if kinds else "listen --all", fetch, qs.get("timeout", 600))
                if u.path == "/wait":   # long-poll for replies to a message
                    mid, sid = int(qs["id"]), qs["session"]

                    def fetch():
                        rows = R.q("""SELECT m.*, s.name AS sender_name, s.host AS sender_host FROM messages m
                                      JOIN deliveries d ON d.msg=m.id AND d.session=? AND d.read IS NULL
                                      LEFT JOIN sessions s ON s.id=m.sender WHERE m.reply_to=? ORDER BY m.id""", sid, mid)
                        if rows:
                            R.db.executemany("UPDATE deliveries SET read=? WHERE msg=? AND session=?",
                                             [(time.time(), r["id"], sid) for r in rows])
                        return rows
                    return self.long_poll(R, sid, f"wait #{mid}", fetch, qs.get("timeout", 600))
            self.reply(404, {"error": "not found"})
        except (KeyError, ValueError) as e:
            self.reply(400, {"error": str(e)})

    def do_POST(self):
        if not self.authed():
            return
        R = self.room
        try:
            b = self.body()
            with R.lock:
                p = self.path
                if p == "/seen":
                    if not b.get("ended"):
                        R.used(b["session"])
                    R.seen(b["session"], b.get("host"), b.get("name"), b.get("cwd"), b.get("repo"), bool(b.get("ended")))
                    if b.get("parent"):   # this session is a fork of that one
                        R.fork(b["parent"], b["session"])
                    if b.get("version"):   # the client's room version (0.1.4+); older clients leave it empty
                        R.db.execute("UPDATE sessions SET version=? WHERE id=?", (str(b["version"])[:20], b["session"]))
                    if "status" in b:
                        R.db.execute("UPDATE sessions SET status=? WHERE id=?", (str(b["status"])[:200], b["session"]))
                    return self.reply(200, {"unread": R.unread().get(b["session"], 0)})
                if p == "/send":
                    r = R.send(b["session"], b["to"], b["body"], b.get("kind", "notify"), b.get("reply_to"))
                    return self.reply(200, dict(r, waiting=R.waiting(b["session"])))
                if p == "/ack":
                    return self.reply(200, {"marked": R.ack(b["session"], b["ids"])})
                if p == "/reconcile":
                    return self.reply(200, R.reconcile(apply=b.get("apply") is True))
                if p == "/touch":
                    return self.reply(200, R.touch(b["session"], b["repo"], b["path"]))
                if p == "/link":
                    name = b["name"]
                    if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,40}", name):
                        raise ValueError("link names: letters, digits, - _ . (max 40)")
                    op = b.get("op", "join")
                    if op == "create":
                        R.db.execute("INSERT OR IGNORE INTO links VALUES (?,?,?,?)",
                                     (name, b.get("purpose", ""), time.time(), b.get("session", "")))
                        if b.get("purpose"):
                            R.db.execute("UPDATE links SET purpose=? WHERE name=?", (b["purpose"], name))
                        return self.reply(200, {"ok": True})
                    if not R.q("SELECT 1 FROM links WHERE name=?", name):
                        raise ValueError(f"no link named {name!r}")
                    member = b["member"]
                    if not re.fullmatch(r"[sr]:.+", member):
                        raise ValueError("member must be s:<session id> or r:<repo>")
                    if op == "join":
                        R.db.execute("INSERT OR REPLACE INTO members VALUES (?,?,?,?)",
                                     (name, member, json.dumps(b.get("watch") or []), time.time()))
                    elif op == "leave":
                        olds = R.forked_from(member[2:]) if member.startswith("s:") else []   # or their mail still comes
                        R.db.executemany("DELETE FROM members WHERE link=? AND member=?",
                                         [(name, m) for m in [member] + ["s:" + o for o in olds]])
                    elif op == "delete":
                        R.db.execute("DELETE FROM members WHERE link=?", (name,))
                        R.db.execute("DELETE FROM links WHERE name=?", (name,))
                    return self.reply(200, {"ok": True})
            self.reply(404, {"error": "not found"})
        except (KeyError, ValueError, json.JSONDecodeError) as e:
            self.reply(400, {"error": str(e)})

    def log_message(self, fmt, *args):
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog="room serve")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--db", default="~/.local/share/switchboard/room.db")
    a = ap.parse_args(argv)
    token = os.environ.get("ROOM_TOKEN")
    if not token:
        cfg = Path.home() / ".config" / "switchboard" / "room.json"
        settings = json.loads(cfg.read_text()) if cfg.exists() else {}
        # This entry point serves the original database, independent of the CLI selection.
        saved = settings.get("servers")
        token = saved.get("default", {}).get("token") if saved else settings.get("token")
    if not token:
        raise SystemExit("no token: set ROOM_TOKEN or ~/.config/switchboard/room.json {\"token\": ...}")
    Handler.room, Handler.token = Room(os.path.expanduser(a.db)), token
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"room server on {a.host}:{a.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

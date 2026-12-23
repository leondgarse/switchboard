import unittest

from room_server import Room


class ConversationMessagesTest(unittest.TestCase):
    def setUp(self):
        self.room = Room(":memory:")
        self.addCleanup(self.room.db.close)

    def message(self, sender, to, link=None, recipient=None):
        db = self.room.db
        mid = db.execute("INSERT INTO messages(sender, to_spec, link) VALUES (?, ?, ?)",
                         (sender, to, link)).lastrowid
        if recipient:
            db.execute("INSERT INTO deliveries(msg, session) VALUES (?, ?)", (mid, recipient))
        return mid

    def test_busy_link_does_not_displace_other_chats(self):
        self.message("a", "link:quiet", "quiet")
        self.message("b", "alice", recipient="a")
        self.message("a", "all")
        for _ in range(201):
            self.message("a", "link:busy", "busy")
        rows = self.room.conversation_messages()
        self.assertEqual([m["id"] for m in rows], list(range(204, 4, -1)) + [3, 2, 1])
        self.assertEqual(rows[-2]["recipient_id"], "a")
        self.assertEqual(len(self.room.thread(None, 200)), 200)

    def test_shared_windows_for_replies_aliases_and_broadcast_senders(self):
        self.message("a", "bob", recipient="b")
        self.message("b", "a", recipient="a")
        self.message("c", "bob", recipient="b")
        self.message("c", "host:one")
        self.message("a", "host:one")
        self.message("a", "repo:one")
        self.message("a", "link:one", "one")
        self.message("c", "bob", "one", recipient="b")
        rows = self.room.conversation_messages(limit=1)
        self.assertEqual([m["id"] for m in rows], [8, 6, 5, 3, 2])


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        self.room = Room(":memory:")
        self.addCleanup(self.room.db.close)
        for sid in "abc":
            self.room.seen(sid, host="local")
        self.parent = self.send("a", "all", "question")
        self.other = self.send("a", "b", "another")

    def send(self, *args):
        with self.room.lock:
            return self.room.send(*args)["id"]

    def test_reply_is_scoped_to_parent_and_recipient(self):
        self.send("b", "a", "#1 received")
        with self.assertRaises(ValueError):
            self.send("b", "missing", "failed", "reply", self.parent)
        self.assertEqual(self.room.pending()["b"], [self.parent, self.other])
        self.send("b", "a", "answer", "reply", self.parent)
        self.assertEqual(self.room.pending()["b"], [self.other])
        self.assertEqual(self.room.pending()["c"], [self.parent])
        self.assertEqual(self.room.ack("b", [self.parent, self.other, self.other]), 1)
        self.assertEqual(self.room.ack("b", [self.other]), 0)
        self.assertEqual(self.room.pending()["c"], [self.parent])

    def test_historical_reply_deduplication_and_preview(self):
        self.send("b", "a", "#2 received")
        for ts in (42, 50):
            self.room.db.execute("INSERT INTO messages(sender, kind, reply_to, ts) VALUES ('b','reply',?,?)",
                                 (self.parent, ts))
        before = self.room.pending()
        preview = self.room.reconcile()
        self.assertEqual(preview, [dict(session="b", msg=self.parent, stamp=42)])
        self.assertEqual(self.room.pending(), before)
        self.assertEqual(self.room.reconcile(apply=True), preview)
        self.assertEqual(self.room.reconcile(apply=True), [])
        self.assertEqual(self.room.pending()["b"], [self.other])
        self.assertEqual(self.room.pending()["c"], [self.parent])
        self.assertEqual(self.room.q("SELECT read FROM deliveries WHERE session='b' AND msg=?", self.parent),
                         [{"read": 42}])


class ForkTest(unittest.TestCase):
    def setUp(self):
        self.room = Room(":memory:")
        self.addCleanup(self.room.db.close)
        for sid in ("old", "new", "peer"):
            self.room.seen(sid, host="local")
        self.room.db.execute("INSERT INTO links VALUES ('l', '', 0, '')")
        for sid in ("old", "peer"):
            self.room.db.execute("INSERT INTO members VALUES ('l', ?, '[]', 0)", ("s:" + sid,))

    def send(self, *args):
        with self.room.lock:
            return self.room.send(*args)

    def inbox(self, sid):
        return [m["id"] for m in self.room.inbox(sid)]

    def test_fork_joins_links_and_takes_unread_and_later_mail(self):
        first = self.send("peer", "link:l", "before")["id"]
        self.room.fork("old", "new")
        self.assertIn("new", self.room.link_members("l"))
        direct, link = self.send("peer", "old", "to the old id"), self.send("peer", "link:l", "after")
        self.assertEqual((direct["recipients"], link["recipients"]), (["new"], ["new"]))
        self.assertEqual(self.inbox("new"), [first, direct["id"], link["id"]])
        self.assertEqual(self.room.pending(), {})

    def test_fork_never_gets_its_own_message(self):
        self.send("new", "link:l", "mine")
        self.room.fork("old", "new")
        self.assertEqual(self.room.pending(), {"peer": [1]})
        self.assertEqual(self.send("new", "link:l", "mine too")["recipients"], ["peer"])

    def test_old_session_used_again_or_fork_exited(self):
        self.room.fork("old", "new")
        self.room.used("old")
        self.assertEqual(self.send("peer", "old", "x")["recipients"], ["old"])
        self.room.fork("old", "new")
        self.room.seen("new", ended=True)
        self.assertEqual(self.send("peer", "old", "y")["recipients"], ["old"])

    def test_open_listener_of_the_old_session_still_gets_what_it_prints(self):
        self.room.polls[1] = ("old", "listen")
        self.room.fork("old", "new")
        self.assertEqual(self.send("peer", "old", "q", "ask")["recipients"], ["old"])
        self.assertEqual(self.send("peer", "old", "n")["recipients"], ["new"])
        self.room.polls.clear()
        self.room.seen("new")   # the listener is gone: what it left unread moves over
        self.assertEqual(self.room.pending(), {"new": [1, 2]})

    def test_open_wait_keeps_only_its_reply(self):
        ask = self.send("old", "peer", "q", "ask")["id"]
        self.room.polls[1] = ("old", f"wait #{ask}")
        self.room.fork("old", "new")
        self.assertEqual(self.send("peer", "old", "a", "reply", ask)["recipients"], ["old"])
        self.assertEqual(self.send("peer", "old", "other", "ask")["recipients"], ["new"])

    def test_fork_of_a_fork_and_a_cycle(self):
        self.room.seen("newer")
        self.send("peer", "old", "x")
        self.room.fork("old", "new")
        self.room.fork("new", "newer")
        self.assertEqual(self.send("peer", "old", "y")["recipients"], ["newer"])
        self.assertEqual(self.inbox("newer"), [1, 2])
        self.room.fork("newer", "old")
        self.assertEqual(len(self.send("peer", "old", "z")["recipients"]), 1)
        self.room.fork("nobody", "new")

    def test_waiting_ignores_fresh_mail_and_inbox_pages(self):
        for i in range(3):
            self.send("peer", "old", str(i))
        self.assertEqual(self.room.waiting("old"), 0)
        self.room.db.execute("UPDATE messages SET ts=ts-300")
        self.assertEqual(self.room.waiting("old"), 3)
        self.assertEqual([len(self.room.inbox("old", limit=2)) for _ in range(3)], [2, 1, 0])

    def test_recipients_are_counted(self):
        self.send("new", "link:l", "x")
        self.assertEqual(self.room.conversation_messages()[0]["recipients"], 2)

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

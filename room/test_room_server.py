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

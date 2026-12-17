import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import room
import room_codex as wake

THREAD = "00000000-0000-4000-8000-000000000001"
SID = THREAD + "-codex"


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.parser = room.build_parser()
        self.client = Mock()
        self.client.status.return_value = "idle"
        self.api = Mock()
        self.args = self.parser.parse_args(["listen", "--wake"])

    def run_monitor(self):
        with patch.object(wake.time, "sleep"), patch("builtins.print"):
            wake.monitor(self.args, SID, self.api, self.client)

    def test_wake_uses_only_agent_message_cue_and_inbox_fallback(self):
        client = wake.Codex(THREAD)
        client.connect = Mock()
        client.ws = Mock()
        client.call = Mock()
        client.wake()
        prompt = client.call.call_args.kwargs["input"][0]["text"]
        self.assertEqual(
            prompt,
            "[Room wake] Handle incoming agent messages as you would during an active turn. "
            "If none appear, run ~/.local/bin/room inbox.",
        )

    def test_active_then_idle_and_deduplication(self):
        self.client.status.side_effect = ["active", "active", "idle", "idle"]
        self.api.side_effect = [[{"id": i}] for i in (1, 1, 1, 2)]
        with self.assertRaises(StopIteration):
            self.run_monitor()
        self.assertEqual(self.client.wake.call_count, 2)
        self.api.assert_called_with("GET", f"/inbox?session={SID}&mark=0&kinds=ask,reply")

    def test_wait_only_matching_reply(self):
        self.args = self.parser.parse_args(["wait", "22", "--wake"])
        self.api.side_effect = [[{"id": 30, "reply_to": 21}], [{"id": 31, "reply_to": 22}]]
        self.run_monitor()
        self.assertEqual(self.api.call_count, 2)
        self.client.wake.assert_called_once()

    def test_notice_and_retry(self):
        self.args.all = True
        self.api.side_effect = [OSError(), [{"id": 5}]]
        with self.assertRaises(StopIteration):
            self.run_monitor()
        self.api.assert_called_with("GET", f"/inbox?session={SID}&mark=0")
        self.client.wake.assert_called_once()

    def test_disconnect_then_unloaded_then_idle(self):
        self.client.status.side_effect = [OSError(), "notLoaded", "idle", "idle"]
        self.api.side_effect = [[{"id": 5}]]
        with self.assertRaises(StopIteration):
            self.run_monitor()
        self.client.wake.assert_called_once()

    def test_recheck_inbox_after_failed_wake(self):
        self.client.wake.side_effect = [RuntimeError("socket closed"), None]
        self.api.side_effect = [[{"id": 5}], [], [{"id": 6}]]
        with self.assertRaises(StopIteration):
            self.run_monitor()
        self.assertEqual(self.client.wake.call_count, 2)

    def test_restart_skips_confirmed_wakes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wake.time, "sleep"), patch("builtins.print"):
            state = Path(tmp) / "wake.json"
            for ids in ([5], [5], [5, 6]):
                self.api.side_effect = [[{"id": i} for i in ids]]
                with self.assertRaises(StopIteration):
                    wake.monitor(self.args, SID, self.api, self.client, state)
            self.assertEqual(self.client.wake.call_count, 2)

    def test_wait_deadline_during_outage(self):
        self.args = self.parser.parse_args(["wait", "22", "--wake", "--timeout", "2"])
        self.client.status.side_effect = RuntimeError("disconnected")
        with patch.object(wake.time, "monotonic", side_effect=[0, 0, 0, 0, 2]), \
                patch.object(wake.time, "sleep") as sleep, patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "timeout"):
                wake.monitor(self.args, SID, self.api, self.client)
            sleep.assert_called_once_with(2)

    def test_missing_dependency_fails_promptly(self):
        self.client.status.side_effect = wake.MissingDependency("missing dependency")
        with self.assertRaises(wake.MissingDependency):
            self.run_monitor()

    def test_other_clients(self):
        for sid in ("claude", "test-agy", "another-codex"):
            with self.assertRaisesRegex(RuntimeError, "only available"):
                wake.dispatch(self.args, sid, None, None)
        for cmd in (["listen"], ["listen", "--all"], ["wait", "5"]):
            args = self.parser.parse_args(cmd)
            self.assertFalse(args.wake)
            self.assertIs(args.func, room.cmd_wait if cmd[0] == "wait" else room.cmd_listen)

    @patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD, "ANTIGRAVITY_CONVERSATION_ID": ""})
    @patch.object(sys, "platform", "win32")
    def test_windows_messaging_without_fcntl(self):
        crt = Mock()
        with tempfile.TemporaryDirectory() as tmp, patch.object(room, "CACHE", Path(tmp)), \
                patch.dict(sys.modules, {"fcntl": None, "msvcrt": crt}), \
                patch.object(room, "me", return_value=(SID, "test", tmp)), \
                patch.object(room, "register"), patch.object(room, "fmt_messages"), \
                patch.object(room, "api", return_value=[{"id": 6}]) as api, \
                patch("builtins.print"), patch.object(os, "kill") as kill:
            (Path(tmp) / f"listen-{SID}.pid").write_text("123")
            for cmd in (["wait", "5"], ["listen", "--all"]):
                with patch.object(sys, "argv", ["room", *cmd]):
                    room.main()
                self.assertTrue(api.call_args.args[1].startswith("/" + cmd[0] + "?"))
                with self.assertRaisesRegex(RuntimeError, "Unix Codex control socket"):
                    wake.dispatch(self.parser.parse_args(cmd + ["--wake"]), SID, Path(tmp), api)
            kill.assert_not_called()
            self.assertEqual(crt.locking.call_args.args[1:], (crt.LK_NBLCK, 1))
            crt.locking.side_effect = PermissionError()
            room.cmd_listen(self.parser.parse_args(["listen"]))
            self.assertEqual(api.call_count, 2)

    def test_exclusive_file_lock_released_on_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.lock"
            with room.exclusive_lock(path):
                with self.assertRaises(BlockingIOError):
                    room.exclusive_lock(path, blocking=False)
            with room.exclusive_lock(path, blocking=False):
                pass

    @unittest.skipIf(sys.platform == "win32", "Unix wake watcher")
    @patch.dict(os.environ, {"CODEX_THREAD_ID": THREAD, "ANTIGRAVITY_CONVERSATION_ID": ""})
    def test_exclusive_listener(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wake, "Codex"), patch.object(wake, "monitor") as monitor:
            def nested(*unused):
                for args in (self.args, self.parser.parse_args(["wait", "5"])):
                    with self.assertRaisesRegex(RuntimeError, "conflicting"):
                        wake.dispatch(args, SID, Path(tmp), self.api)
            monitor.side_effect = nested
            wake.dispatch(self.args, SID, Path(tmp), self.api)

"""Hook commands per client and OS, and replacing the ones an earlier version installed."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest import mock

import room

ARGS = ["hook", "Stop", "codex"]


class HookCommand(unittest.TestCase):
    def test_posix_quoting(self):
        self.assertEqual(shlex.split(room.codex_hook_command(["/a b/room", *ARGS], windows=False)), ["/a b/room", *ARGS])

    def test_windows_plain_path_has_no_quotes(self):
        self.assertEqual(room.codex_hook_command([r"C:\Users\me\.local\bin\room.exe", *ARGS], windows=True),
                         r"C:\Users\me\.local\bin\room.exe hook Stop codex")

    def test_windows_path_with_space_or_quote(self):
        self.assertEqual(room.codex_hook_command([r"C:\Users\O'Neil B\room.exe", *ARGS], windows=True),
                         "powershell -NoProfile -Command \"& 'C:\\Users\\O''Neil B\\room.exe' hook Stop codex\"")

    def test_recognizes_every_form(self):
        exes = ["/x/bin/room", "/a b/room.py", r"C:\Users\me\room.exe", r"C:\Users\me b\room.exe"]
        for exe in exes:
            for command in (shlex.join([exe, *ARGS]), f'"{exe}" hook Stop codex', room.codex_hook_command([exe, *ARGS], windows=True)):
                with self.subTest(command=command):
                    self.assertTrue(room.is_room_hook(command, ARGS))
                    self.assertFalse(room.is_room_hook(command, ["hook", "Stop"]))
        for other in ("", "echo hi", "/x/bin/mushroom hook Stop codex", "/x/other hook Stop codex"):
            self.assertFalse(room.is_room_hook(other, ARGS))

    def test_reinstall_replaces_broken_windows_hooks_and_keeps_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hooks.json"
            exe = r"C:\Users\me\room.exe"
            mine = {"hooks": [{"type": "command", "command": "echo mine"}]}
            old = {"hooks": [{"type": "command", "command": shlex.join([exe, *ARGS])}]}
            path.write_text(json.dumps({"hooks": {"Stop": [mine, old]}}))
            with mock.patch.dict(os.environ, CODEX_HOME=tmp), mock.patch.object(room, "EXE", exe), \
                    mock.patch.object(room.codex_hook_command, "__defaults__", (True,)), \
                    contextlib.redirect_stdout(io.StringIO()):
                room.install_hooks("codex")
                room.install_hooks("codex")   # twice: no duplicates
            hooks = json.loads(path.read_text())["hooks"]
            self.assertEqual([h["command"] for g in hooks["Stop"] for h in g["hooks"]],
                             ["echo mine", exe + " hook Stop codex"])
            self.assertEqual({e: len(g) for e, g in hooks.items()},
                             dict(Stop=2, SessionStart=1, UserPromptSubmit=1, PostToolUse=1, SessionEnd=1))


class ForkParentTest(unittest.TestCase):
    def parent(self, *rows):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.jsonl"
            path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))
            return room.fork_parent(str(path), "me")

    def test_nearest_parent(self):
        self.assertEqual(self.parent({"requestSessionId": "grandparent"}, {"session_id": "parent"},
                                     {"requestSessionId": "me"}, "not json \"session_id\""), "parent")

    def test_unknown(self):
        self.assertIsNone(self.parent({"message": {"session_id": "quoted in a tool result"}}, {"requestSessionId": "me"}))
        self.assertIsNone(room.fork_parent("/nonexistent.jsonl", "me"))
        self.assertIsNone(room.fork_parent(None, "me"))


if __name__ == "__main__":
    unittest.main()

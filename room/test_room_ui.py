"""Exercise CLI setup and dashboard reads with temporary homes and real loopback servers."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

import room_ui


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RoomSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = self.home / ".config/switchboard/room.json"
        self.cfg.parent.mkdir(parents=True)
        self.cfg.write_text(json.dumps(dict(url="http://127.0.0.1:1", token="old-secret", host="test")))
        self.args = [sys.executable, str(Path(__file__).with_name("room.py"))]
        self.env = dict(os.environ, HOME=tmp.name, ROOM_CONFIG=str(self.cfg), ROOM_TOKEN="",
                        CODEX_HOME=str(self.home / ".codex"), CLAUDE_CONFIG_DIR=str(self.home / ".claude"))

    def cli(self, *args, ok=True):
        result = subprocess.run(self.args + list(args), env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout

    def start(self, port, *args):
        proc = subprocess.Popen(self.args + list(args), env=self.env, stdout=subprocess.DEVNULL)
        self.addCleanup(self.stop, proc)
        for _ in range(100):
            self.assertIsNone(proc.poll())
            try:
                # A socket may already listen while setup is still writing the config.
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=.5):
                    return proc
            except urllib.error.HTTPError as err:
                err.close()
                self.assertEqual(err.code, 401)
                return proc
            except OSError:
                time.sleep(.05)
        self.fail("server did not start")

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)

    def create(self):
        port = free_port()
        return self.start(port, "create", "lab", "--port", str(port), "--bind", "127.0.0.1")

    def test_create_switch_restart(self):
        proc = self.create()
        servers, active, config = room_ui.connections(self.cfg)
        self.assertEqual(active, "lab")
        self.assertEqual(config["host"], "test")
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(servers["lab"]["token"], "old-secret")
        self.assertTrue(room_ui.state(self.cfg)["ok"])
        self.assertNotIn(config["token"], self.cli("servers"))
        self.assertNotIn(config["token"], self.cli("serve", "lab", "--service"))
        self.cli("create", "lab", ok=False)
        self.cli("create", "../unsafe", ok=False)
        self.cli("create", "busy", "--port", str(servers["lab"]["port"]), ok=False)
        self.cli("use", "default")
        self.assertEqual(json.loads(self.cfg.read_text())["token"], "old-secret")
        self.stop(proc)
        self.start(servers["lab"]["port"], "serve", "lab")
        self.assertTrue(room_ui.state(self.cfg, "lab")["ok"])
        self.assertFalse(room_ui.state(self.cfg)["ok"])
        self.assertFalse(room_ui.state(self.cfg, "unknown")["ok"])

    def test_join_and_viewer(self):
        self.create()
        server = room_ui.connections(self.cfg)[0]["lab"]
        self.env["ROOM_CONFIG"] = str(self.home / "client.json")
        self.cli("join", server["url"], server["token"], "--name", "team")
        client = Path(self.env["ROOM_CONFIG"])
        before = client.read_bytes()
        self.cli("join", server["url"], "bad", "--name", "broken", ok=False)
        self.assertEqual(before, client.read_bytes())
        port = free_port()
        self.start(port, "web", "--port", str(port))
        url = f"http://127.0.0.1:{port}"

        def read(path):
            with urllib.request.urlopen(url + path, timeout=5) as r:
                return r.read().decode()

        self.assertIn("Read only", read("/"))
        self.assertIn("function renderRoom", read("/room.js"))
        self.assertIn(".room-picker", read("/room.css"))
        state = read("/api/room?server=team")
        self.assertNotIn(server["token"], state)
        self.assertEqual(json.loads(state)["server"], "team")
        self.assertTrue(json.loads(state)["ok"])
        for route in ("/room.json", "/api/sessions", "/api/room/read", "/api/tasks"):
            with self.assertRaises(urllib.error.HTTPError) as err:
                read(route)
            self.assertEqual(err.exception.code, 404)
            err.exception.close()

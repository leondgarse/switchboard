"""Opt-in idle wake-up for the local Codex app server. No Room message becomes a user prompt."""
import json
import os
import socket
import sys
import time
from pathlib import Path
from uuid import UUID

PROMPT = (
    "[Room wake] Handle incoming agent messages as you would during an active turn. "
    "If none appear, run ~/.local/bin/room inbox."
)


class MissingDependency(RuntimeError):
    pass


class Codex:
    def __init__(self, thread):
        self.thread = thread

    def connect(self):
        try:
            import websocket
        except ImportError:
            raise MissingDependency("Codex --wake requires websocket-client in Room's Python environment")
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(5)
            sock.connect(str(home / "app-server-control/app-server-control.sock"))
            self.ws = websocket.create_connection("ws://localhost/", socket=sock, timeout=5,
                                                  suppress_origin=True)
            self.seq = 0
            self.call("initialize", clientInfo={"name": "switchboard_room", "version": "1"})
            self.ws.send(json.dumps({"method": "initialized"}))
        except Exception as exc:
            sock.close()
            raise RuntimeError(f"cannot connect to local Codex app server: {exc}") from exc

    def call(self, method, **params):
        self.seq += 1
        try:
            self.ws.send(json.dumps(dict(id=self.seq, method=method, params=params)))
            while True:
                msg = json.loads(self.ws.recv())
                if msg.get("id") == self.seq and "method" not in msg:
                    if "error" in msg:
                        raise RuntimeError(msg["error"]["message"])
                    return msg["result"]
        except Exception as exc:
            raise RuntimeError(f"Codex {method}: {exc}") from exc

    def status(self):
        # Keep the socket open only during RPCs, so long idle periods need no ping loop.
        self.connect()
        try:
            thread = self.call("thread/read", threadId=self.thread, includeTurns=False)["thread"]
            return thread["status"]["type"]
        finally:
            self.ws.close()

    def wake(self):
        self.connect()
        try:
            self.call("turn/start", threadId=self.thread, input=[{"type": "text", "text": PROMPT}])
        finally:
            self.ws.close()


def dispatch(args, sid, cache, api):
    thread = os.environ.get("CODEX_THREAD_ID", "")
    if not thread or sid != thread + "-codex" or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        if not args.wake:
            return args.func(args)
        raise RuntimeError("--wake is only available inside the target Codex session")
    try:
        valid = str(UUID(thread)) == thread
    except ValueError:
        valid = False
    if not valid:
        if not args.wake:
            return args.func(args)
        raise RuntimeError("invalid Codex thread id")
    # Only Unix has the Codex control socket used by this watcher.
    if sys.platform == "win32":
        if args.wake:
            raise RuntimeError("--wake requires a Unix Codex control socket. Use wait or listen without --wake on Windows.")
        return args.func(args)

    import fcntl
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / f"wake-{sid}.lock").open("a") as lock:
        try:
            mode = fcntl.LOCK_EX if args.wake else fcntl.LOCK_SH
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("a conflicting Room listener is already running for this Codex thread")
        if not args.wake:
            return args.func(args)
        pidfile = cache / f"listen-{sid}.pid"
        try:
            os.kill(int(pidfile.read_text()), 0)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass
        else:
            raise RuntimeError("stop the ordinary room listener before starting --wake")
        state = cache / f"wake-{sid}.json" if args.cmd == "listen" else None
        monitor(args, sid, api, Codex(thread), state)


def monitor(args, sid, api, client, state=None):
    waiting = args.cmd == "wait"
    end = time.monotonic() + args.timeout if waiting else float("inf")
    path = f"/inbox?session={sid}&mark=0"
    if not getattr(args, "all", False):
        path += "&kinds=ask,reply"
    notified = set()
    if state and state.exists():
        try:
            notified = {tuple(key) for key in json.loads(state.read_text())}
        except (ValueError, TypeError):
            pass
    persisted = notified.copy()
    check_at = 0
    delay = 5
    outage = None
    print(f"Watching {sid} for Codex wake-ups", flush=True)
    while time.monotonic() < end:
        try:
            now = time.monotonic()
            if now >= check_at:
                if client.status() not in ("active", "idle"):
                    raise RuntimeError("waiting for the target thread to load")
                check_at = now + 60
            rows = api("GET", path)
            # Different Room servers can reuse numeric IDs after a connection switch.
            ids = {(m["id"], m.get("ts")) for m in rows
                   if not waiting or m.get("reply_to") == args.id}
            notified.intersection_update(ids)
            if ids - notified and client.status() == "idle":
                # Leave delivery to the hook or inbox. Only record a confirmed turn/start.
                client.wake()
                notified.update(ids)
                print(f"Started Codex turn for Room {sorted(i for i, _ in ids)}", flush=True)
                if waiting:
                    return
            if state and persisted != notified:
                tmp = state.with_suffix(".tmp")
                tmp.write_text(json.dumps(sorted(notified)))
                tmp.replace(state)
                persisted = notified.copy()
        except MissingDependency:
            raise
        except (OSError, RuntimeError, json.JSONDecodeError) as exc:
            check_at = 0
            if outage != str(exc):
                print(f"{time.ctime()} Wake watcher retrying: {exc}", flush=True)
                outage = str(exc)
            time.sleep(min(delay, max(0, end - time.monotonic())))
            delay = min(60, delay * 2)
            continue
        if outage is not None:
            print(f"{time.ctime()} Wake watcher recovered", flush=True)
            outage = None
        delay = 5
        time.sleep(min(5, max(0, end - time.monotonic())))
    raise RuntimeError(f"no unread reply to #{args.id} triggered a wake before timeout")

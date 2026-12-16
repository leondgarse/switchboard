"""Saved Room connections and the loopback-only message viewer."""
import errno
import json
import os
import re
import tempfile
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def connections(path):
    """Keep the selected server at the top level for existing hooks and clients."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, None, {}
    except ValueError as exc:
        raise RuntimeError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("servers", {}), dict):
        raise RuntimeError(f"Invalid Room configuration in {path}")
    servers = data.get("servers", {})
    active = data.get("active", "default") if data.get("url") else None
    if active:
        if not data.get("token"):
            raise RuntimeError(f"Missing token in {path}")
        servers[active] = {**servers.get(active, {}), "url": data["url"], "token": data["token"]}
    return servers, active, data


def validate_name(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name):
        raise RuntimeError("Use a short server name with letters, digits, dots, underscores or dashes.")


def select(path, name, entry=None, host=None):
    validate_name(name)
    servers, _, data = connections(path)
    if entry:
        if name in servers and servers[name] != entry:
            raise RuntimeError(f"Server {name} already exists. Choose a different name.")
        servers[name] = entry
    if name not in servers:
        raise RuntimeError(f"Unknown server {name}. Try room servers.")
    data.update(servers=servers, active=name, url=servers[name]["url"], token=servers[name]["token"])
    if host:
        data["host"] = host
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp, indent=2)
        tmp.write("\n")
    os.replace(tmp.name, path)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def get(server, endpoint):
    req = urllib.request.Request(server["url"].rstrip("/") + endpoint,
                                 headers={"Authorization": "Bearer " + server["token"]})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=4) as r:
        return json.load(r)


def state(path, name=None):
    """Expose only names and message data. Never pass connection secrets to JavaScript."""
    meta = {"configured": False, "ok": False, "servers": []}
    try:
        servers, active, _ = connections(path)
        name = name or active
        meta.update(configured=bool(servers), servers=list(servers), active=active, server=name)
        if name in servers:
            fields = get(servers[name], "/state")
            if not isinstance(fields, dict) or not all(k in fields for k in ("sessions", "links", "messages", "unread")):
                return meta
            return {**{k: fields[k] for k in ("sessions", "links", "messages", "unread", "pending") if k in fields},
                    **meta, "ok": True}
    except (OSError, ValueError, RuntimeError, KeyError):
        pass
    return meta


def web(path, port):
    class Viewer(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self.send_error(403)
            url = urlsplit(self.path)
            if url.path == "/api/room":
                name = parse_qs(url.query).get("server", [None])[0]
                body = json.dumps(state(path, name)).encode()
                mime = "application/json"
            elif url.path in ("/", "/room.js", "/room.css"):
                file = url.path[1:] or "index.html"
                body = Path(__file__).with_name(file).read_bytes()
                mime = {"/": "text/html", "/room.js": "text/javascript", "/room.css": "text/css"}[url.path]
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", 8767 if port is None else port), Viewer)
    except OSError as exc:
        if port is not None or exc.errno != errno.EADDRINUSE:
            raise
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Viewer)
    with srv:
        port = srv.server_port
        print(f"Room messages at http://127.0.0.1:{port}/  (Ctrl-C to stop)", flush=True)
        srv.serve_forever()

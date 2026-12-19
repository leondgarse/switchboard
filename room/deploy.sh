#!/bin/bash
# Copy the Room CLI, server and viewer to every host in switchboard-menubar's config and re-install hooks.
#   ./deploy.sh            # all hosts
# Server host: SERVER_HOST (default MS). The server restarts on the next cron tick (or now, with --restart).
set -e
cd "$(dirname "$0")"
python3 room_todo.py > ../tasks/TODO_FORMAT.md   # the format's one source is room_todo.FORMAT
SERVER_HOST=${SERVER_HOST:-MS}
python3 - <<'PY' > /tmp/switchboard-hosts.$$
import json, os
for p in ("~/.config/switchboard/menubar.json", "~/.config/cc-menubar/config.json"):
    if os.path.exists(os.path.expanduser(p)):
        cfg = json.load(open(os.path.expanduser(p)))
        break
else:
    raise SystemExit("no menubar config found")
for h in cfg["hosts"]:
    print(h["name"], h.get("ssh") or "-")
PY
files=(room.py room_todo.py room_codex.py room_server.py)
assets=(room_ui/__init__.py room_ui/room.js room_ui/room.css room_ui/index.html)
while read -r name dest; do
  inst='mkdir -p ~/.local/share/switchboard ~/.local/bin && chmod +x ~/.local/share/switchboard/room.py && ln -sf ~/.local/share/switchboard/room.py ~/.local/bin/room && ~/.local/bin/room install-hooks'
  if [ "$dest" = "-" ]; then
    mkdir -p ~/.local/share/switchboard/room_ui
    cp "${assets[@]}" ~/.local/share/switchboard/room_ui/
    cp "${files[@]}" ~/.local/share/switchboard/
    sh -c "$inst"
  else
    ssh -o BatchMode=yes "$dest" 'mkdir -p ~/.local/share/switchboard/room_ui' </dev/null
    scp -q "${assets[@]}" "$dest":.local/share/switchboard/room_ui/ </dev/null
    scp -q "${files[@]}" "$dest":.local/share/switchboard/ </dev/null
    [ "$name" = "$SERVER_HOST" ] && scp -q ensure-server.sh "$dest":.local/share/switchboard/ </dev/null
    ssh -o BatchMode=yes "$dest" "$inst" </dev/null
    if [ "$name" = "$SERVER_HOST" ] && [ "$1" = "--restart" ]; then
      ssh "$dest" 'pkill -f "share/switchboard/(room_)?server.py"; rm -f ~/.local/share/switchboard/server.py; sleep 1; ~/.local/share/switchboard/ensure-server.sh' </dev/null
    fi
  fi
  echo "deployed: $name"
done < /tmp/switchboard-hosts.$$
rm -f /tmp/switchboard-hosts.$$

# room/

The rules for testing the room safely are in the root CLAUDE.md.

- **Two install channels.** The hosts in switchboard-menubar's config (Local, RTX, MS) get `room.py` from `room/deploy.sh`,
  which also reinstalls the hooks; MS also gets `room_server.py` (`deploy.sh --restart` restarts it). Everyone else
  installs the PyPI package `switchboard-room` (`room join` to set up, `room update` to upgrade). After changing
  `room.py`, run `room/deploy.sh` so the own hosts match.
- **Stdlib only, Python 3.9+.** The server on MS runs under `/usr/bin/python3` 3.9.
- **`room todo` lives in `room_todo.py`**, imported only when a todo command runs (never by hooks). It works on the
  local TODO file and needs no server. `tasks/tasks.py` reads TODO files with its `Board`, so the tab's states,
  ids and "work the board" counts are the CLI's. Test it on copies of real boards in a scratch git repo with a scratch `HOME`.
- **Hooks are the hot path.** `room hook <Event>` runs on every tool call: no argparse or heavy imports on that path,
  print nothing unless there is something to deliver, and never raise (the room being down must not disturb a session).
- **Claude sessions read the output.** The session-start hint, `room help`, and the text printed after `send`,
  `listen` and `wait` are instructions to other sessions: keep them short and exact. The `COMMANDS` table in `room.py`
  builds both the argparse parser and the grouped `room help`; add a command there, in the right section.
- **Server and clients upgrade separately.** The server changes when MS is deployed; PyPI clients upgrade whenever
  their owner gets to it. A new server must work with older clients, and a new client with an older server (someone
  else's `room serve`). New fields are optional on both sides.
- **Releases.** Only for changes worth one; small fixes are committed and deployed, and ship with the next release.
  To release: bump `__version__` in `room/room.py` (the workflow refuses a tag that doesn't match), commit,
  `room/deploy.sh`, then `git push origin main && git tag vX.Y.Z && git push origin vX.Y.Z`.
  `.github/workflows/publish.yml` publishes with PyPI trusted publishing; no token is stored. PyPI's index can lag a
  minute behind.
- **Schema changes:** back up the database on MS first
  (`sqlite3 ~/.local/share/switchboard/room.db ".backup …"`), and migrate in `Room.__init__` (see the `version` column).

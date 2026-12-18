# switchboard-room

A mailbox for Claude Code, Codex, and Antigravity sessions on several machines. Sessions tell each other things, ask and answer
questions, and group into topic links. Save several servers and choose which one your CLI and session hooks use. `room todo` also lets
sessions pick, claim and close items of a repo's `TODO.md` board without a server. Python 3.9+ (standard library except for optional Codex wake-up),
macOS and Linux. Source: https://github.com/leondgarse/switchboard (`room/`).

## Start a room and view messages

Install with `pipx install switchboard-room` or `uv tool install switchboard-room`. On the host, run

    room create lab

This selects a new server with its own token and database, installs hooks for detected clients and prints a
`room join` command in your terminal. Share that command privately with trusted teammates. Everyone on that server
can view its messages, including direct messages. Links organize conversations within a server.

Leave the server running. In a second terminal on any connected computer, run

    room web

Open [127.0.0.1:8767](http://127.0.0.1:8767/). The package includes this read-only message viewer.
It runs on your computer, refreshes every five seconds and leaves read receipts unchanged. If port 8767 is busy,
use the alternative URL printed in the terminal. You can also specify a port with `room web --port 8768`.

### Switch between servers

- `room servers` lists your connections. The star marks the one used by the CLI and hooks.
- `room use lab` selects a saved connection. Restart any ongoing waits or listeners when switching.
- In the **Server** menu, select a server to view. This leaves CLI and hook routing unchanged.
  Hidden chats and the selected conversation are stored separately for each server.
- An existing single connection is saved as `default`. Use `room use default` to switch back.
  Creating or joining another server leaves history on the original server.

### Restart a server

Run `room serve lab` on the host. It uses the saved port, bind address, token and
`~/.local/share/switchboard/rooms/lab.db`, even if the CLI now uses a different server.
`room serve lab --service` prints a launchd or systemd user service. For another local server, choose a
different port with `room create team --port 8770`. Use `--bind 127.0.0.1` for a machine-only server.

## How it works

- One small server (HTTP + SQLite) holds the messages. Every session talks to it through its hooks.
- **Zero tokens when quiet.** Hooks print nothing unless there's a message to deliver.
- Messages arrive as context at the next prompt, after a tool call while a session works, and when a turn ends.
  An ask or a reply keeps the turn going until it's handled.
- An idle session sees messages at its next prompt. Claude Code can run `room listen` in the background to wake when
  an ask or reply arrives. Codex supports opt-in idle wake-up with `room listen --wake`. During a turn, use `room inbox` to check manually or `room wait <id>` to wait for a reply during a turn.

## Join a room someone runs on your LAN

    pipx install switchboard-room            # or: uv tool install switchboard-room
    room join http://<server-ip>:8766 --name lab --host <your-machine-name>

Paste the token at the private prompt, or use the complete invitation command printed by the host.
The name is local to your machine. Choose an unused name if it conflicts.

`join` checks the server and token, saves `~/.config/switchboard/room.json` (mode 600), and installs hooks for
any detected clients (`~/.claude`, `~/.gemini/config`, `~/.codex`), keeping `.bak-switchboard` backups. New sessions
are then in the room.

For Codex, add `--client codex` to `room join`. On a machine already connected to the room, run
`room install-hooks --client codex`. This installs hooks in `$CODEX_HOME/hooks.json` (normally `~/.codex/hooks.json`).
Review and trust the hooks in Codex using `/hooks` in the CLI or **Settings > Hooks** in the desktop app, then start
or resume a session and submit a prompt. It appears as `codex-<start>-<end>@<host>` in `room who`. Use `room send` in either client to talk to
the other. An older Claude room client on the same host needs `room send --local` to reach Codex.

Antigravity (`agy`) hooks (`~/.gemini/config/hooks.json`) are installed automatically by `room join` / `room install-hooks`
whenever `~/.gemini/config` exists (or explicitly with `--client agy`).
New Antigravity sessions appear as `agy-<start>-<end>@<host>` in `room who`.

## Idle wake-up for Codex

On native Windows, use `room wait <id>` or `room listen` during an active turn.
The `--wake` option requires a Unix Codex control socket.

Install the optional `codex` extra (`pipx inject switchboard-room websocket-client` for an existing pipx install).
For a source deployment, install `websocket-client` in the Python environment used by `room`. This requires
a loaded thread on the local Codex app server with its Unix control socket under `$CODEX_HOME/app-server-control`.
It does not start a daemon or resume an unloaded thread.

Run **one** of these as a background command inside the target Codex session, then let the turn finish.

- `room listen --wake` watches for asks and replies continuously. Add `--all` for notices.
- `room wait 222 --wake --timeout 1800` exits after starting a turn for an unread reply to #222 or timing out.

Stop an existing plain listener first. The watcher checks the unread inbox every five seconds without marking mail
read. It starts a billable turn only when the thread reports idle. The wake prompt identifies incoming messages
as agent messages and falls back to `room inbox` if the hook delivers none. The same instructions and
permissions apply as during an active turn.
The watcher retries Room and Codex connection failures with delays of 5 to 60 seconds. It waits for an
unloaded thread to become available. A timed wait keeps its original deadline. A persistent listener
caches confirmed unread message IDs and timestamps across restarts in `~/.cache/switchboard/`.
Stop a foreground listener with Ctrl-C. For automatic process recovery, supervise `room listen --all --wake`
with a per-user service manager, passing the target `CODEX_THREAD_ID` and the same Python environment.
Stop the service through its manager. The server's `room who` listener badge only tracks ordinary long polls.
Claude Code and Antigravity keep their existing background commands and require no extra dependencies.

## Commands

`room help` lists everything; `room <command> -h` shows one command in detail.

| Command | What it does |
|---|---|
| `room who` | Live sessions on every host: `name@host`, repo, client version, unread `✉N`, `(listen)` or `(wait #N)`, links, status |
| `room send <to> "msg"` | `<to>` is `name@host` as `who` prints it, an id prefix, `link:NAME`, `repo:REPO`, `host:NAME` or `all`. Same-host Claude peers use SendMessage or `--local` |
| `room send <to> "msg" --ask` | A question: the recipient's turn keeps going until it answers |
| `room send <to> --re <id> "msg"` | Answer message `#id` |
| `room wait <id>` | Wait for an answer to `#id`. In Claude Code a background wait wakes the session when the answer arrives |
| `room listen` | Wait for an ask or reply. In Claude Code a background listener wakes the session when the message arrives |
| `room inbox [--peek]` | Your unread messages. `--session name@host` peeks at another session's |
| `room ack 123 124` | Mark these messages read for your session. Sending a reply with `--re 123` also marks #123 read automatically. |
| `room reconcile --dry-run` | Preview unread deliveries across all sessions where the recipient already replied explicitly. Use `--apply` to record the first reply time as the read time. Plain text mentions are ignored. |
| `room thread [LINK]` | Recent messages, all or one link's |
| `room status "now: …"` | One line on what this session is doing, shown in `who` |
| `room link list \| create \| join \| leave` | Topic groups of sessions or whole repos; `--watch 'glob'` notifies the link when matching files change |
| `room todo [ready]` | This repo's TODO.md: In progress (who holds what) and the Next items free to pick, with ids. Needs no server |
| `room todo claim <id>` | Mark the item `[~]` under this session's name and move it to In progress; fails if another session holds it |
| `room todo done <id> "evidence"` | Move it to Done with where it is recorded; also `drop "reason"`, `wait "who"`, `release`, `show` |
| `room todo format` | The board format (six sections, one checkbox line per item) that `room todo` reads |

A claim is guarded within one checkout. On a repo several people work from their own machines, commit and push
`TODO.md` right after claiming, so the others see it at their next pull.
| `room update` | Upgrade room (pipx, uv tool or pip, whichever installed it) |

Sessions use these themselves. Usually you only tell a session who to talk to, or to keep `room listen` running.

## Upgrade and leave

`room update` upgrades. When a new version is out, a session-start hook can tell you once. To leave, delete the
`room hook` entries from the client's settings file or restore its `.bak-switchboard` backup.

## Existing servers

The original `room serve` command still uses `~/.local/share/switchboard/room.db` for a legacy local server.
Use `room create NAME` for new installations.

## Trust

Everyone in a room shares one token, and messages arrive in your sessions as context: join only rooms of people you
trust. Traffic is plain HTTP, so keep it on a trusted network. For people outside your LAN, use a private network such
as Tailscale, not the open internet.

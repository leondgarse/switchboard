# switchboard

A map of the git repos under `~/workspace`, plus the Claude Code sessions running in them across hosts.

- **Architecture tab:** each repo is a card, and submodules or nested repos sit inside their parent's box. References between repos read left to right: a repo naming another one, or depending on its package. Each link has a short editable label (`labels.json`), and `case-demos` is the hub. Live sessions show as small squares on each card: red is waiting for input, orange is working, green is idle. `[` (or « in the sidebar) hides the sidebar.
- **Sessions tab:** one row per repo that has a live session and one column per host. Arcs on the left show which running sessions *should* talk, based on how the repo map connects their repos. Click a session to copy its `claude --resume` command; for a remote host it's wrapped in `ssh -t`. Drag a Claude Code session onto another host's column to copy it there (`move_session.py`): its transcript and subagent folder are copied with the home directory rewritten, and the `claude -r` command for that host is put on the clipboard. The original session stays open. It refuses when the session is running on the destination or that host's copy was continued there (it has turns the source lacks); you can then force it, and the replaced copy is kept in `.switchboard-moved/`.
  A session with unread mail shows the sender and the newest message on its card; when it is idle in tmux, **read now**
  there types a short prompt into its terminal so it reads them at once (`tasks.py send read <session id>`; refused if a
  draft is in its prompt). Contact with a session on a host the board doesn't poll (a colleague's machine), by direct
  message or a shared link, shows on the repo row as an orange **outside link**.
- **Room tab:** the room as a chat: conversations on the left (each link, each pair talking directly, each
  repo:/host:/all broadcast, with unread counts), the chosen one's thread of bubbles on the right (yours on the right,
  replies quoting what they answer, asks without a reply marked; messages to you count as read once their thread is on
  screen, through `POST /api/room/read`, which never touches a session's own mail), and an **✉ unread** card listing
  who has unread messages, from whom. Mail to a session that exited, or that the room hasn't seen for 3 days, isn't
  counted: its thread marks it **waits:** with the reason, and the session still gets it once resumed or active again
  (`claude --resume` keeps its id). A message to several sessions says **read by 2 of 3 · waiting for X**, and counts as
  unread only while none of them has read it. The list hides conversations quiet for 7 days,
  and any you hide with × until a newer message comes (never one with unread messages); **show N older or hidden**
  at its foot brings them back, dimmed, with ↺ to unhide. Only the board hides them: the messages stay on the server.
  The tab's badge counts links and messages waiting for you.
- **Insights tab** (in the browser or the switchboard-menubar app): rules learned from your own turns in every host's transcripts, and one global CLAUDE.md for all
  hosts. See [Insights tab](#insights-tab).

## Run

    python3 scan.py        # scan ~/workspace (about a minute); existing card positions never move
    python3 serve.py       # http://127.0.0.1:8767  (saves edits, serves live sessions)

**Sessions board in switchboard-menubar (macOS):** choose **Sessions board…** (⌘B) in the switchboard-menubar dropdown, or open
SwitchboardMenubar.app again. The page opens in a native window. switchboard-menubar pushes sessions and room state on every poll, so
no `serve.py` is needed. Clicking a session jumps to its tmux pane, and edits are saved through the app.

You can also open `index.html` directly. Without the server, edits are kept in the browser only and there are no live sessions.

| Command | What it does |
|---|---|
| `scan.py --render-only` | Rebuild `graph.js` and `vault/` from the last scan |
| `scan.py --relayout` | Recompute the layered layout (same as **Tidy layout** in the page) |

## Files

| File | Tracked | Contents |
|---|---|---|
| `config.json` | yes | `center` (hub repo), `exclude` (removed repos), optional `menubar` path |
| `labels.json` | yes | Short label for each `"source>target"` link |
| `layout.json` | yes | Card positions; written by layout runs and by dragging |
| `graph.json`, `graph.js`, `vault/` | no | Scan output; `vault/` is an Obsidian-style note per repo |

## Live sessions

Session data comes from [switchboard-menubar](menubar/), which already polls every host over SSH. On each poll it writes `~/.cache/switchboard/menubar/sessions.json`. If that file is more than 15 s old (the menu bar app isn't running), `serve.py` refreshes it with `menubar/switchboard-menubar.py --snapshot`. A session belongs to the repo whose name appears as a folder in its working directory, so paths on remote hosts match too.

## Tasks tab

`tasks/` puts your own task list next to every repo's `TODO.md`, one card per project.

- **One board.** At the top, a "next up" top 3 of your tasks and counts (open, doing, ★ high, late, due this week,
  done this week); then project filters (each with its open count, yours and its TODO files) and search. Below, one card
  per project: your open tasks (doing first, then ★, then due date, then oldest), then that repo's TODO files, with its
  live sessions as squares. Your projects come first, in `tasks.md` order, then repos that only have TODO files.
  Closed tasks are in a column on the right (the **closed** box hides it), grouped by week: this week and last week
  open, older weeks collapsed. Click a checkbox there to reopen a task.
- **Triage** (under next up; ▾/▸ folds it, remembered in the browser): your tasks that stopped moving, oldest first,
  each with why: review questions unanswered for 3+ days, open with no change for 14+ days, or doing for 3+ days.
  **keep** leaves it as it is and restarts its clock (`kept:<date>`), **later** sets it aside, **drop** drops it.
  A later task (`later:<date>` on an open item; `tasks.py set <id> later`, or **Later** in its panel) is listed last
  on its card, dimmed, and isn't counted as open; **Back to open** returns it with its clock restarted.
- **Your tasks** live in `tasks/tasks.md`, which is gitignored along with `tasks/reviews.json`; both are created on first use (first imported from Todolist's CSV export: `tasks.py import-todoist <csv>`).
  In the tab: add (start with `! ` for high priority, `- ` to skip Claude's review, or both: `! - …`), tick, ☆ star, and click a task for Start/Pause, a due date, moving
  it to another project, editing the text, or dropping it. Project headings link to repos (`## OCR · repo: ocr-bench`).
  The `- ` prefix marks a task `review:skip`: it is never reviewed automatically, but **Review now** still works.
  A project keeps its card even with nothing open (`+` on a card adds a task); such a project also has **−**, which
  deletes it with its closed tasks and their reviews (`tasks.py edit project:<name> delete`).
  Dates, priority and the skip mark are kept in the item's comment: `<!-- t:id pri:high review:skip due:2026-12-01 added:… -->`.
- **Claude reviews each task you add:** is it clear, a one-line restatement, a 3–5 line proposal (with its assumptions
  as "Assuming …"), the files involved, size S/M/L, and whether it needs a GPU (then it names the RTX host). It asks at
  most 2 questions, and only about choices that are yours (what you want, priorities, access, money, customers); what a
  session can find out by looking goes into the proposal. This runs `claude -p` in the repo, on the project's host,
  with read-only tools and the room hooks off: about 20 s and $0.15–0.30 a task. **Review now** runs it again, with
  your answers.
  Results go to `tasks/reviews.json`. Answering a question (Enter, or **your call** to leave it to Claude, with any typed
  text as a hint) saves it under the task without a new review; the answers go along with **Send to…**. **Send to…** posts a task and its proposal through the room: pick one of that
  repo's live sessions (idle ones first, with host and status) and it arrives as an ask, so the session handles it,
  replies once when it is done (or at once if it won't take it: no "taking it" reply), and wakes if it runs `room listen`; or pick "all" for a notice to every live session of the repo; or **a new session** on the project's host, in its repo, with the task and
  proposal as the first prompt (sent to one session or a new one, the task is marked doing, and that session's id is kept on it as `sid:`, so the
  board shows that session and its status beside the task; doing tasks are listed under **doing**, apart from next up). It starts the way TermiConnect (`../server_chat`) does: a
  window `crc-new-<stamp>` in the tmux session `agent-rc`, `claude …` (without Remote Control, so the phone isn't
  notified for each one). An unfolded repo TODO item has **Start a new session** too, told to claim the item
  with `room todo claim` and close it with `room todo done` and the evidence.
- **Link session…** ties a task to a session you started yourself, with nothing sent: pick one of the repo's live
  sessions, or paste a session id or its `claude --resume` command (`tasks.py edit <id> sid=<uuid>`, `sid=` unlinks).
  The board then shows it as for Send to…, and an open task becomes doing. A `claude --resume <uuid>` typed into a
  task's text does the same on the next collect, and leaves the text.
- **How a task was handed off** is kept as `via:` (`new`: Send to… a new session, `send`: one live session, `all`: a
  notice to the repo, `link`: Link session… or a pasted resume command), and stays when it is closed: the closed row
  says "via Send to · …" when its session is no longer known. Tasks closed before 12-07 lost their session id (closing
  cleared it); their `via:` was filled in from the room's messages and the sessions' first prompts.
- **A closed task keeps the commits it was done in** (`ev:` in its comment): `collect` reads the linked session's
  transcript on the task's host, takes the times it ran `git commit` (after the task was added), and keeps the
  commits in that folder made within 10 minutes after each one (up to 8; `git commit -q` counts too). The closed
  row says "by <session> · N commits", its panel lists them, and the weekly report prints them. Nothing found: asked
  again on each collect for 2 days, then `ev:-`. Reopening clears it.
- **Sessions pick and close repo TODO items with `room todo`** (in the room package, no server needed):
  `ready` lists In progress (who holds what) and the Next items free to pick, each with an id from its bold title;
  `claim` marks an item `[~]` and moves it to In progress as `(since <date>, <session>@<host>)`, and fails if another
  session holds it (under a lock, written atomically); `done "<evidence>"`, `drop "<reason>"`, `wait "<who>"` and
  `release` move it on. It changes only the checkbox, the end of the item's first line and its section, never the item's
  text. Only items in a Next section are offered: Waiting, Later and boards' own sections (Blocked, phases) are never
  picked. A TODO file with open Next items has **▶ work the board** on its card: a new session (as above) that loops
  ready → check it is still open → claim → do → commit → done, puts items that need someone into Waiting, and stops
  when nothing is left or a decision is yours. The board shows a claimed item's session instead of its section. Picking
  your own tasks stays yours: nothing picks from `tasks.md`.
- **Repo TODO files** (any `*TODO.md` that git tracks or would track, so a new one counts before its first commit; also in
  repos the last scan hasn't seen yet) are re-read each time the tab opens. They are only read, never written: their open and
  in-progress items, counts, and a flag on files with sections outside the format (read as `room todo` reads them: checkbox items at the start of a line). Click an item to unfold the lines under it (its Why/Next/Steps); the files are kept by sessions, not edited here. Waiting and Later items are listed after the open ones (⏸ with who it waits on, ◦ later) but not counted as open.
- **A project can track its repo on another host** (click `@ host` next to its repo on its card; in `tasks.md`:
  `## RSTN · repo: rstn_local · host: RTX`, host names from switchboard-menubar's config). Its repo's TODO files are then read
  from `~/workspace/<repo>` on that host over SSH (reused for 60 s;
  if the host is down the local copy is shown, flagged), and its reviews run `claude -p` there (`~/.local/bin/claude` first, where Claude Code's installer puts the current
  version; an old system-wide `claude` can map `sonnet` to a retired model).
- **The shared format** is what `room todo format` prints (`room/room_todo.py`'s `FORMAT`; `room/deploy.sh` writes it to
  `tasks/TODO_FORMAT.md`), so hosts without this repo have it too. To have sessions keep a repo's board in it, add one
  line to that repo's `CLAUDE.md`: `Keep TODO.md in the format `room todo format` prints; pick and close items with `room todo`.`
- **Weekly report** (`tasks.py weekly [YYYY-MM-DD]`, Markdown on stdout, Monday to Sunday of that date's week): your
  tasks done that week by project (a review's title stands in for a note that is very short or long), repo TODO
  items whose Done date falls in it, your own commits on every host (author = that checkout's git `user.name` or
  `user.email`; a commit on two hosts counts once; a folder holding only commits already listed shows as an alias),
  what is in progress, ★ or due, and the open items of a project named "Weekly Report" as notes. In progress and next
  are today's state, also for an earlier week. It is a cross-project overview; case-demos' weekly-report tool writes
  each project's own report for the Wednesday meeting.

    python3 tasks/tasks.py add|set|edit|review|send|collect …   (the tab drives these too)

## Insights tab

`insights/insights.py` (the tab drives it; `python3 insights/insights.py` prints its commands).

- **▶ Run analysis** reads your turns from `~/.claude/projects` on every host in switchboard-menubar's config
  (`insights/extract.py` is sent over SSH and run there: nothing to install). It skips subagents, `claude -p`
  sessions (reviews, watchers, its own calls) and prompts from your automation, and masks keys and passwords before
  anything leaves a host. Sessions moved between hosts are counted once. Only new turns are classified
  (`claude -p`, sonnet, 50 per call): go-ahead, decision, correction, checked output, outside info, question,
  follow-up, new task. A full first run cost $5.95 for 1,719 turns; later runs read only new turns.
- **Rule cards.** A second call reads the candidate rules with their evidence, the current rule files and your past
  decisions, and suggests at most 15 cards: **add** (needs turns from 2+ sessions, not already said, put in the
  narrowest file: a repo's `CLAUDE.md`, one host's, or global only when it spans repos), **update** (a line you
  corrected Claude for following, or two that overlap) and **remove** (what a line names is gone, a TEMP line whose
  reason passed, or a learned rule no session touched in 45 days). Each card shows your turns, the file's size before
  and after (warns past 4 KB global, 8 KB repo). **Apply…** shows the diff first; **Edit** changes the wording;
  **Deny** never suggests it again; **Keep as is** asks again only on new evidence or after 60 days. Added rules go
  under `## Learned rules`. A repo's file is written on its host and left uncommitted there.
- **One global CLAUDE.md.** The master copy is a private git repo, `~/.config/switchboard/claude-global`
  (`CLAUDE.md` shared by every host, `hosts/<NAME>.md` pushed as that host's `~/.claude/CLAUDE.host.md` and imported
  with `@~/.claude/CLAUDE.host.md`). Every apply, deny and sync is a commit there. The sync panel shows each host as
  in sync, behind, missing, edited on host or both changed (it remembers what it last pushed to each). Applying a
  global or host rule pushes to every host that has no edits of its own; a host edited there offers Diff, Pull (take
  its copy) or Push anyway (a `.bak-<time>` copy stays on the host).
- Transcript extracts, labels and cards are in `insights/data/` (gitignored: they quote your sessions).

## Room: sessions messaging each other across hosts

`room/` has a small mailbox for Claude Code and local Codex sessions. One server (`room/room_server.py`, HTTP + SQLite,
stdlib only) runs on the Mac Studio. Each host gets the `room` CLI (`~/.local/bin/room`) and Claude Code hooks in
`~/.claude/settings.json`. On a host already connected to the room, run `room install-hooks --client codex` and review
and trust the hooks in Codex. A new host can use `room join <url> <token> --client codex`.

Use Claude Code's SendMessage for reachable Claude peers. Use the room for Codex peers, other Claude sessions,
links, `repo:`/`host:`/`all`, and threads others should be able to read.

- **Zero tokens when quiet.** Hooks print nothing unless there's a message. Each session gets one hint line at start,
  plus one line per link it belongs to.
- **Delivery:** at the next prompt (`UserPromptSubmit`), mid-turn after a tool call (`PostToolUse`, at most every
  15 s), and when a turn ends (`Stop`). An `ask` or a `reply` keeps the turn going so it gets handled. An idle session
  reads messages when you next use it. In Claude Code, running `room listen` in the background wakes the session
  when an ask or reply arrives.
- **Links** group sessions or whole repos on one topic. Joining as a repo covers every future session there. A repo
  member's `--watch` globs (repo-relative) post an automatic "[auto] X edited <file>" notice to the link, at most
  once per file per 30 min. A link message for a repo with no live session is held (up to 7 days) and goes to the
  next session that starts there.
- **Forks:** a forked Claude Code session has a new id. It joins the old session's links and gets its unread and later
  mail (`→ <id>` in `room who`), until the old session is used again or the fork exits. A `room listen` or `room wait`
  the old session left running still prints what it waits for. A scripted `claude -p --fork-session` takes nothing over.
- **Same-file heads-up:** if another live session edited the same file in the last 20 minutes, the editor is told.
- Codex sessions appear as `codex-<start>-<end>@<host>` in `room who`, using both ends of the thread ID. Claude Code
  sessions use their configured name or id.

### Multiple Room servers

Run `room create lab` to create and select a separate server. Its terminal prints a join command for other
machines. Run `room serve lab` to restart it. `room servers` lists saved connections and `room use NAME`
changes the CLI and hooks. A previous single connection is retained as `default`.

The Room tab's **Server** menu only changes the messages in view. Sessions and Tasks follow the active CLI server.
The dashboard requests up to 200 recent messages per conversation on current servers.
For a standalone read-only viewer, run `room web` from the installed package and open the printed local URL.
See [Room setup](room/README.md) for invitation, networking and service options.

### Common commands

`room help` lists everything, grouped by who uses it; `room <command> -h` shows one command in detail.

| Command | What it does |
|---|---|
| `room who` | Live sessions on every host: `name@host`, id, repo, client version (`?` = older than 0.1.4), state, unread `✉N`, `(listen)` or `(wait #N)` while one runs, links, status. Exited sessions show for 24 h; `--all` shows every session |
| `room send <to> "msg"` | `<to>` is `name@host` as `who` prints it, an id prefix, `link:NAME`, `repo:REPO`, `host:NAME` or `all`. Same-host Claude peers use SendMessage or `--local` |
| `room send <to> "msg" --ask` | A question: the recipient's turn keeps going until it answers |
| `room send <to> --re <id> "msg"` | Answer message `#id` |
| `room wait <id>` | Wait for an answer to `#id`. In Claude Code a background wait wakes the session when the answer arrives |
| `room listen` | Wait for an ask or reply. In Claude Code a background listener wakes the session when the message arrives. `--all` includes notices |
| `room inbox [--peek]` | Your unread messages, 20 at a time (`--peek`: all, left unread). `room send` says when some have waited over 2 minutes: the hooks aren't delivering. `--session name@host` peeks at another session's, leaving them unread |
| `room thread [LINK]` | Recent messages, all or one link's |
| `room status "now: …"` | One line on what this session is doing, shown in `who` |
| `room link list \| create \| join \| leave` | Topic groups; `join NAME --repo --watch 'glob'` covers a whole repo and notifies the link when matching files change |
| `room update` | Upgrade a PyPI install (pipx, uv tool or pip). Hosts in switchboard-menubar's config get `room` from `deploy.sh` instead |
| `room join <url> <token> --host NAME` | Set up a new machine: config, server check, hooks |
| `room serve` | Run a room server (the first run makes a token); `--service` prints a launchd/systemd unit |

| Task | How |
|---|---|
| Update all hosts | `room/deploy.sh [--restart]` (hosts from switchboard-menubar's config; server host `MS`) |
| Someone else joins (any host on the LAN) | `pipx install switchboard-room && room join http://<MS-IP>:8766 <token> --host <name>` (see `room/README.md`). The token is `"token"` in `~/.config/switchboard/room.json` |
| Release to PyPI | Only for changes worth a release (small fixes ride along with the next one). Bump `__version__` in `room/room.py`, commit, `room/deploy.sh`, then `git push origin main && git tag v<version> && git push origin v<version>`; `.github/workflows/publish.yml` publishes with trusted publishing. Colleagues' first session after that is told to run `room update`; to push it now, `room send all "room <version> is out: run room update"` |
| Server on MS | `room/room_server.py`; cron runs `ensure-server.sh` (from `room/`, deployed to `~/.local/share/switchboard/`) every 5 min and at boot. Data in `~/.local/share/switchboard/room.db` |
| Config on each host | `~/.config/switchboard/room.json` `{url, token, host}` (mode 600). The server address is MS's LAN IP |
| Remove hooks | Delete the `room hook` entries from the client's settings, or restore its `.bak-switchboard` backup |

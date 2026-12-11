# switchboard: work board

Open work on the repo map, the Tasks tab, `room` and `room todo`. Format: `room todo format`; what shipped is in git log.

## In progress

## Next
- [ ] **Weekly report in the Tasks tab.** A Weekly button shows `tasks.py weekly` for a chosen week with Copy; the period can be Mon–Sun or meeting to meeting (Wednesday), as case-demos' weekly-report uses. Commit the CLI first.
  - Why: the "weekly report from switchboard" task (12-11); the CLI works (this week: 17 tasks, 184 own commits on 3 hosts).
- [ ] **Review flags a likely duplicate.** The review prompt gets the project's open and recently closed task titles and says when the new note repeats one.
  - Why: knowledge base / Claude memory was added three times on 11-26 (two dropped later), and "test" notes were added and dropped 3 times.

## Later
- [ ] **Hand a task to a repo's TODO.md.** Turn a clear, reviewed task into a Next item of its repo's board (title, Why from the proposal, the task's id kept on both), so sessions pick it with `room todo`; the task closes when that item reaches Done.
  - Why: tasks.md holds what you want, TODO.md what sessions work through; today only Send to… joins them (22 of 44 finished tasks went through it, 11-30 to 12-07; none since). Wait until linking and evidence (Next) show how tasks actually get done.
- [ ] **Decide on due dates.** No task has ever had one and 3 have ★; drop due from the task panel or show it where you add tasks.
- [ ] **room todo for a repo shared by people on different machines.** Today a claim is safe only within one checkout (a lock file on that machine), `ready` reads the local copy, and two `done`s on the same day both insert at the top of Done, so their pushes conflict.
  - Why: not needed yet. At most 2 people share a TODO.md, so conflicts will be rare; build it when a second person actually works a board.
  - Steps: `claim|done|drop|wait --push`: pull, check the item is still open, commit only TODO.md, push; on a rejected push, pull and check again (whoever pushes first wins the claim). `ready` runs `git fetch` and warns when TODO.md upstream is newer. Each claim/done sends a `repo:` notice through the room. An optional `"user"` in room.json adds the person to the claim (`(since <date>, <session>@<host>, <user>)`), a new optional field, so mixed client versions keep working.
  - Not chosen: claims kept on the room server (keyed by the git remote). It means two sources of truth, claims invisible outside the room, and every client upgraded first; only worth it if push conflicts become frequent.

## Done

- [x] **Triage view for tasks that stopped moving.** One list: open tasks with review questions not answered (7 today), open 14 days with no change (11, all from the 11-26 Todoist import), doing for 3+ days (fleet numbers, since 12-07); each with keep / later / drop. Personal tasks get a `later` state like TODO files, not counted as open. — 552938d, browser-checked in Edge (2026-12-11) (2026-12-11)
  - Why: done tasks take 0–8 days (one 14); nothing older than 14 days has moved, so these are decisions, not work.
- [x] **Closing a task records where it was done.** Ticking one offers the linked session's commits in the repo since the task was added (or a typed note) and keeps it as `ev:` in the comment, as `room todo done` does; the weekly report prints it. — 839b1eb, browser-checked in Edge (2026-12-11) (2026-12-11)
  - Why: 44 tasks done with no record of what shipped, so a report can only repeat their titles.
- [x] **Link a task to the session already working it.** A task whose text holds `claude --resume <uuid>` (2 today), or one picked from the session list on its line, gets `sid:` and shows that session's status, as Send to… does; the id leaves the task text. — dd60374, browser-checked in Edge (2026-12-11) (2026-12-11)
  - Why: since 12-07 you start sessions yourself and paste the resume command into the text (Send to… handed off 22 tasks before that; their links were lost, see `via:`).


# switchboard: work board

Open work on the repo map, the Tasks tab, `room` and `room todo`. Format: `room todo format`; what shipped is in git log.

## Later
- [ ] **room todo for a repo shared by people on different machines.** Today a claim is safe only within one checkout (a lock file on that machine), `ready` reads the local copy, and two `done`s on the same day both insert at the top of Done, so their pushes conflict.
  - Why: not needed yet. At most 2 people share a TODO.md, so conflicts will be rare; build it when a second person actually works a board.
  - Steps: `claim|done|drop|wait --push`: pull, check the item is still open, commit only TODO.md, push; on a rejected push, pull and check again (whoever pushes first wins the claim). `ready` runs `git fetch` and warns when TODO.md upstream is newer. Each claim/done sends a `repo:` notice through the room. An optional `"user"` in room.json adds the person to the claim (`(since <date>, <session>@<host>, <user>)`), a new optional field, so mixed client versions keep working.
  - Not chosen: claims kept on the room server (keyed by the git remote). It means two sources of truth, claims invisible outside the room, and every client upgraded first; only worth it if push conflicts become frequent.

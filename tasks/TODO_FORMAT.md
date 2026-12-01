# TODO.md format

One convention for every `TODO.md` in the workspace (and for switchboard's `tasks/tasks.md`), so switchboard's Tasks
tab can read them and sessions can pick and close items with `room todo`. Add this line to a repo's `CLAUDE.md`:

    Keep TODO.md in the format `room todo format` prints; pick and close items with `room todo`.

## Shape

```markdown
# <Project>: work board

One or two lines: what this board covers, and where measurements and decisions go (not here).

## In progress
- [~] **Short title.** One or two sentences of detail; file paths in backticks. (since 2026-11-24, ocr-bench-70@RTX)

## Waiting
- [ ] **Ask the customer: short question.** Why it blocks work. (waiting: the customer, asked by mail 11-20)

## Next
- [ ] **Short title.** Detail.
  - Why: the reason or measurement that makes it worth doing.
  - Steps: only when the order matters.

## Later
- [ ] **Short title.** Detail.

## Done
- [x] **Short title.** What shipped. — `a1b2c3d`, accuracy_log 11-23 (2026-11-23)

## Rejected
- [-] **Short title.** — the number or reason that killed it (2026-11-20)
```

## Rules

- **One item per line**, starting `- [ ]`, `- [~]`, `- [x]` or `- [-]` (open, in progress, done, dropped).
  Continuation lines are indented under the item: plain `- Why:`, `- Next:`, `- Steps:` sub-bullets, never
  sub-checkboxes (a nested `- [ ]` reads as a separate item). One item per thing that can be closed on its own.
- **Bold title first**, ending with a full stop, then the detail. The title alone should say what to do; it is also
  the item's id in `room todo`, so keep it unique on the board.
- **Move items between sections; don't delete them.** Done and Rejected are the record, so a later session
  doesn't re-open a settled question. Newest first in both.
- **In progress says who:** `(since <date>, <session>@<host>)`, written by `room todo claim`. One claim per item.
- **Done says where it is recorded:** a commit, a log entry or a deployed version, and the date. Merged is not done
  when the item asked for a deployment.
- **Waiting** holds items blocked on someone else (the customer, another team, the owner), ending
  `(waiting: who)`. Sessions never pick them. A Next item that turns out to need someone's decision moves here.
- **A paused project** keeps its items as `[ ]`: under Waiting when someone else must act first, under Later when it
  may simply resume. Neither counts as open work (switchboard's Tasks tab, `room todo ready`); `[-]` is only for
  rejected. A long parked list can go to a `TODO-archive.md`, with one line under Waiting pointing to it.
- **Dates** in `(YYYY-MM-DD)` at the end of a line when they matter.
- **Sections** are only these six, in this order; leave one out if it's empty.
- **Priority is order** within a section, top first; commitments (what was promised) go above nice-to-haves.
- **Background goes in the header**, in two lines at most: what was promised and where the full text is.
- **Not here:** measured results (they belong in the repo's logs), long plans (link a `PLAN.md`), status essays.

## room todo

    room todo [ready [FILE]]          In progress (who, since when) and the Next items free to pick, with ids
    room todo show <id>               one item with its detail lines
    room todo claim <id>              move it to In progress under your name; fails if someone holds it
    room todo done <id> "<evidence>"  move it to Done: commit, log entry or deployed version
    room todo drop <id> "<reason>"    move it to Rejected
    room todo wait <id> "<who>"       move it to Waiting
    room todo release <id>            give a claim back (top of Next)

Before claiming, check the item is still open (the code, `git log`): if it is already done, `done` it with the
evidence; if it needs someone else, `wait` it. Claim one item at a time.

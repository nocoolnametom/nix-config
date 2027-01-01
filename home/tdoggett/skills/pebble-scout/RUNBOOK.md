# Pebble scout runbook

The weekly pipeline that produces one reviewable Pebble video per week. Runs
on the scout host; the lab profile runs the skill and the 4-card chain. The
default profile's weekly cron creates at most one lab card,
`Start pebble-scout weekly run`, which invokes the skill. Nothing here starts
a second video while one is in progress.

## PebbleOS categories

PebbleOS content comes in three categories: watchfaces, apps (the store
collection `watchapps-and-companions`) and plugins. The list of apps in the
Pebble phone app is a UI/container list — the apps installed on the watch —
not a content kind and not a fourth category.

## State layout (the kit's scout dir)

The scout dir is the directory next to `GUIDE.md`. It holds:

- `covered.jsonl` — one JSON line per covered video:
  `{"title","id","status","where"}`. `where` is the video/outbox id (e.g.
  `hermes-2`). No delivery date: the weekly due check keys off the file's mtime
  (the last card-4 write to the live record) against the America/New_York
  week window.
- `reviews.md` — Tom's reviews, one line each, keyed by the outbox id
  (` - hermes-2: ...`). Only Tom adds lines here.
- `reviews-chat/hers-N.md` — Tom's chat replies, recorded verbatim by the
  `Record chat review: <video>` card (new; created on demand). The same file
  is copied to the repo clone's `reviews-chat/` by the same card: the clone is
  the planner's state, so the gate sees the review without any other
  transfer — `hermes-projects-sync` only fetches/fast-forwards git, and never
  carries these files.
- `GUIDE.md`, `viewer.md`, `cards/` — the kit's instructions.
- `home/videos/`, `home/clips/`, `home/apps/`, `home/looks/`, `home/tmp/` —
  delivery outputs and working state.

Two copies exist: the live kit on the scout host
(`/persist/agent-jobs/pebble-scout/`), and the repo clone on barliman
(`/var/lib/hermes-projects/pebble-vids/tools/video/scout/`). The plan script
reads the repo clone by default and takes `--state-dir <dir>` /
`PEBBLE_SCOUT_DIR=<dir>` to read the live kit (or any explicit copy) instead.
It never writes to the state dir — the only write it can make is the one lab
`Start pebble-scout weekly run` card.

## State checks

`pebble-scout-plan --dry-run --exclude-card "$HERMES_KANBAN_TASK"` reads
(all read-only):
- `$STATE_DIR/covered.jsonl` — last line, matched by its `where` value.
- `$STATE_DIR/reviews.md` and `$STATE_DIR/reviews-chat/*.md` — Tom's review
  for the last video (exact key/nonempty text in reviews.md; word-boundary id
  plus review text in chat replies).
- The board (`hermes kanban list --json`) — open cards titled
  `Start pebble-scout weekly run`, `Pilot hermes-*` or `Scouting video *`
  (the old scheduler's titles, counted until done/archived), with
  `Record chat review: <video>` excluded, `done` and `archived` cards not
  counted, and only the dispatched start card excluded.

Decisions printed (never acted on by the dry-run): due/not due (weekly), the
review gate, capacity (free/busy), and the exact 4-card plan.

Due check (weekly): the record carries no delivery date, so due means the
last write to `covered.jsonl` (the card-4 record write) happened in a
previous America/New_York week than the trigger — a flat 7-day-after-delivery
check would skip every other week (a Monday 06:00-16:00 run is only ~158 h
old at the next Monday's trigger). Known limitation: `covered.jsonl` is
rewritten by `scout mark` during card 4, so its mtime tracks the delivery, not
a card-3 stamp; a delivery whose record was touched by an unrelated write reads
as fresh (its week is this week). If the last video cannot be identified
(missing/unparseable `covered.jsonl`, no `where`), the plan fails closed:
"not starting", and non-dry exits 1 — never "reviewed: yes".

## Capacity

One video at a time.
- No open `Start pebble-scout weekly run` card (the cron is idempotent: a
  second trigger finds it and exits).
- No other open `Pilot hermes-*` or `Scouting video *` card (the whole pilot
  chain carries the Pilot prefix; outstanding cards of the replaced scheduler
  count until they are done/archived).
- `Record chat review: <video>` is explicitly excluded — it is a temporary
  card, not a chain.
- `done` and `archived` cards do not count toward capacity — a completed
  chain never blocks a later weekly run.
- In the dispatched dry-run, the current start card (the timer's card) is the
  only card excluded; the timer's own non-dry run excludes none — that is the
  duplicate-start guard.
- The board unreadable → busy (fail safe).

## 4-card lab handoff

The lead creates the 4-card chain after the gates pass, one card at a time,
as `lab` profile cards. Exact titles and dependencies:

1. `Pilot hermes-N, card 1 of 4: choose and record` — depends on nothing.
2. `Pilot hermes-N, card 2 of 4: write the scripts` — depends on card 1.
3. `Pilot hermes-N, card 3 of 4: build the video` — depends on card 2.
4. `Pilot hermes-N, card 4 of 4: check and report` — depends on card 3; asks
   Tom to reply in the Hermes chat naming the video.

Each card carries the full local spec (kit paths, the pick, the note files)
in its body; children share no context. Never run two cards in parallel.

## Delivery

`/persist/agent-outbox/hermes-N/` (N = next free number) on the scout host:
video, srt, report (verdict table, corrections, whether Tom's reviews.md
lines are honoured), the `scout used` output (an upper limit, never a
measurement), store links, a copy of covered.jsonl, the episode JSON. No
`/tmp` as a durable home. No publish, no git commit of videos.

## Chat reviews

After delivery, the delivery card asks Tom to reply in the Hermes chat,
naming the video. If Tom replies naming the video, the lead creates a lab
card `Record chat review: <video>` with Tom's reply verbatim. That card
writes `reviews-chat/hers-N.md` (N = next free number) on the scout host AND
copies the same verbatim file into the repo clone's `reviews-chat/` at the
planner's state dir — the handoff that lets the weekly timer's gate see the
chat review (the clone is the planner's default state; the scout host is not
readable from barliman, and `hermes-projects-sync` never transfers these
files). The next chain reads `reviews.md` and `reviews-chat/` in full. The
planner's review searches match only the exact Markdown key with nonempty
text (reviews.md) and a video id at a word boundary with other review text
(chat files) — a `hermes-20` review never satisfies a `hermes-2` gate, and an
empty `hermes-2:` placeholder never counts. Reviews are never paraphrased or
edited by the lead; Tom's direct edits to `reviews.md` still work.

## Cadence

Weekly is the only cadence wired here: Monday 06:00 America/New_York, as a
timer on the user and the system service. No daily mode is wired in the plan
command or the skill. If a daily cadence is wanted, the weekly timer, the
plan script and this runbook change deliberately (with Tom's go) — never
quietly.

## Triage

Anything odd (a kit fault, a failed check, a missing review, a capacity
skip) goes in notes.md and into the report; nothing is silently dropped.
Faults in the kit itself are reported in report.md, never fixed by editing
kit code.

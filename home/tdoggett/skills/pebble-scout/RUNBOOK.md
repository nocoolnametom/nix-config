# Pebble scout runbook

The weekly pipeline that produces one reviewable Pebble video per week. Runs
on the scout host; the lab profile runs the skill and the 4-card chain. The
default profile's weekly cron creates at most one lab card,
`Start pebble-scout weekly run`, which invokes the skill. Nothing here starts
a second video while one is in progress.

## State checks

`pebble-scout-plan --dry-run` reads (all read-only):
- `$PEBBLE_SCOUT_DIR/config` — `cadence=weekly` (default), optional `budget_min`.
- `$PEBBLE_SCOUT_DIR/topics` (optional) — one candidate topic per line.
- `$PEBBLE_SCOUT_DIR/covered.jsonl` — one JSON line per covered video
  (`{"video": "...", "outbox": "hermes-N", "delivered": "YYYY-MM-DD"}`).
- Outbox entries `/persist/agent-outbox/hermes-N` — the last one holds the
  last delivered video.
- Reviews: `reviews.md` and `reviews-chat/*.md` for the last delivered video.
- Capacity: an open card titled `Start pebble-scout weekly run` or any open
  card with the `pebble-scout` label/prefix (card title `Start pebble-scout weekly run`
  counts as in-progress). A regular job is busy when the board shows a running
  card or the scout host reports load/others — skip and report, never queue.

Decisions printed (never acted on by the dry-run): due/not due, cadence,
capacity (free/busy), and the exact 4-card plan:
1. `Pick pebble-scout video` — choose the next topic from `topics` (or the kit's
   own list), one at a time, local model only; write the pick to `notes/`.
2. `Build pebble-scout video` — run the pebble-vids kit on the pick (local
   models only, one model step at a time). No kit code edits: faults go to
   `notes/` and the report.
3. `Check pebble-scout video` — verify the video (duration, audio, report
   against expectations) with the local model; write `report.md`.
4. `Deliver pebble-scout video` — copy to `/persist/agent-outbox/hermes-N/`
   (video, srt, report.md, covered.jsonl entry, script, notes, stills, clips
   as applicable, and the scout's used output); the delivery card asks Tom to
   reply in the Hermes chat naming the video.

Chain order pick -> build -> check -> deliver, one in flight at a time.

## Cadence / review gate

Weekly default (the weekly cron fires Monday 06:00 America/New_York). The
review gate: if the last delivered video has no Tom review in `reviews.md` or
`reviews-chat/`, the run exits and reports — it does not start. Tom's direct
edits to `reviews.md` still work; the lead never paraphrases or edits it.

Daily is allowed ONLY with Tom's explicit go and a measured budget that leaves
regular work uninterrupted. Set `cadence=daily` and `tom-go` (a file in the
state dir naming the day Tom gave the go) by hand. The skill and command never
switch cadence on their own. Without `tom-go`, `daily` is not honored.

## Capacity

One video at a time. Before the pick card starts:
- No open `Start pebble-scout weekly run` card (the cron is idempotent: a
  second trigger finds it and exits).
- No other `pebble-scout` card open.
- The scout host is not in a busy window (a regular job or a starting run);
  on doubt, skip and report, do not queue.

## 4-card lab handoff

The lead creates the 4-card chain after the gates pass, one card at a time,
as `lab` profile cards:
1. `Pick pebble-scout video` — depends on nothing (in-charter only).
2. `Build pebble-scout video` — depends on card 1.
3. `Check pebble-scout video` — depends on card 2.
4. `Deliver pebble-scout video` — depends on card 3; asks Tom to reply in the
   Hermes chat naming the video.

Each card carries the full local spec (kit paths, the pick, the note files)
in its body; children share no context. Never run two cards in parallel.

## Delivery

`/persist/agent-outbox/hermes-N/` (N = next free number) on the scout host:
video, srt, report.md, covered.jsonl entry, script, notes, stills, clips as
applicable, and the scout's used output (the raw tool outputs the scout ran).
No `/tmp` as a durable home. No publish, no git commit of videos.

## Chat reviews

After delivery, the delivery card asks Tom to reply in the Hermes chat, naming
the video. If Tom replies naming the video, the lead creates a lab card
`Record chat review: <video>` with Tom's reply verbatim. That card writes
`reviews-chat/hers-N.md` (N = next free number) on the scout host. The next
chain reads `reviews.md` and `reviews-chat/` in full. Reviews are never
paraphrased or edited by the lead; Tom's direct edits to `reviews.md` still
work.

## Triage

Anything odd (a kit fault, a failed check, a missing review, a capacity
skip) goes in `notes/<run>.md` and into the report; nothing is silently
dropped. Faults in the kit itself are reported in `report.md`, never fixed by
editing kit code.

## Cadence changes

Cadence, the `tom-go` marker and the measured daily budget are changed only
by Tom, by hand, in the state dir (`config`, `tom-go`). The skill never edits
them. If a regular job needs the machine, Tom can set `cadence=weekly` and the
change takes effect on the next run.

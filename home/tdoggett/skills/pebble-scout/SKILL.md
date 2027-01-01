---
name: pebble-scout
description: "Weekly one-video reviewable pipeline over the pebble-vids kit: choose and record, write the scripts, build the video, and check and report it — with a review gate. Use for \"run the weekly scout\", \"is the weekly scout due\", \"what is the next pebble-scout run\"."
version: 1.1.0
author: nix-config
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [Pebble, Videos, Weekly, Lab]
    related_skills: []
---

# Pebble scout

The pebble-vids kit produces one reviewable Pebble video per week. This skill
is the lab-profile entry point for that pipeline. It never starts anything by
itself: a dispatched card runs it, and every state check happens before the
chain starts.

## PebbleOS categories

PebbleOS content comes in three categories: watchfaces, apps (the store
collection `watchapps-and-companions`) and plugins. The list of apps in the
Pebble phone app is a UI/container list — the apps installed on the watch —
not a content kind and not a fourth category.

State lives in the kit's scout dir — the dir next to `GUIDE.md` — never in a
fictional `config/topics` state dir:

- **Live kit (scout host)**: `/persist/agent-jobs/pebble-scout/` — carries
  `covered.jsonl`, `reviews.md`, `reviews-chat/`, `home/videos/`,
  `home/clips/`, `GUIDE.md`, `viewer.md`, `cards/`.
- **Repo copy (barliman)**: `/var/lib/hermes-projects/pebble-vids/tools/video/scout/`
  (the clone; `covered.jsonl` and `reviews.md` are the tracked live record
  there, `reviews-chat/` is new).
- `covered.jsonl` — one JSON line per covered video:
  `{"title","id","status","where"}`, where `where` is the video/outbox id
  (e.g. `hermes-2`). No delivery date: the weekly due check keys off the file's
  mtime (the last card-4 write to the live record) against the America/New_York
  week window.
- `reviews.md` — Tom's reviews, one line each, keyed by the outbox id
  (` - hermes-2: ...`). Only Tom adds lines here.
- `reviews-chat/hers-N.md` — Tom's chat replies, recorded verbatim by the
  "Record chat review: <video>" card.

## Rules (do not break)

- **Local models only.** No remote AI for choosing, watching, writing or
  checking. No kit code edits (faults go to the report). No secrets or
  personal data in the public repo.
- **One video per run, one at a time.** Never queue a parallel video.
- **Review gate.** The last delivered video (the last line of
  `covered.jsonl`, matched by its `where` value) must have Tom's review in
  `reviews.md` or `reviews-chat/` before the next run starts. If it does not,
  exit and report — never start.
- **Fail closed.** If the last delivered video cannot be identified (missing
  or unparseable `covered.jsonl`, no `where`), print "not starting" and exit
  non-zero. Never print "reviewed: yes".
- **Capacity.** Count open cards whose title starts with `Start pebble-scout
  weekly run`, `Pilot hermes-` or `Scouting video ` (the old scheduler's
  titles, counted until they are done or archived); the temporary
  `Record chat review: <video>` card is excluded, and `done` and `archived`
  cards do not count. The dispatched dry-run excludes only the current card
  (the timer's open start card); the timer's own non-dry run excludes none.
  One in flight at a time.
- **Cadence.** Weekly (Monday 06:00 America/New_York, the timer). There is no
  daily mode wired here; if Tom wants one, the script and runbook change
  deliberately, not on a whim.
- **Delivery.** `/persist/agent-outbox/hermes-N/` on the scout host: video,
  srt, report, `scout used` output, store links, a copy of covered.jsonl,
  episode JSON. No `/tmp` as a durable home.
- **No publish, no git commit of videos.**

## The 4-card chain

Titles and dependencies exactly as the pilot chain runs:

1. `Pilot hermes-N, card 1 of 4: choose and record`
2. `Pilot hermes-N, card 2 of 4: write the scripts` (depends on card 1)
3. `Pilot hermes-N, card 3 of 4: build the video` (depends on card 2)
4. `Pilot hermes-N, card 4 of 4: check and report` (depends on card 3)

Each card carries the full local spec in its body (kit paths, the pick, the
note files). Children share no context. Never run two cards in parallel.

## Steps

1. `pebble-scout-plan --dry-run --exclude-card "$HERMES_KANBAN_TASK"` —
   reads the kit dir, prints the picks/due/review/capacity decision and the
   exact 4-card plan, and starts nothing. Only the current card (the start
   card the weekly timer created, so the dry-run does not count itself as
   busy) is excluded; every other open chain card still counts. If it reports
   "not starting" (not due / not reviewed / busy / not identifiable), report
   that and stop.
2. Raise the 4-card chain above (the exact titles and dependencies are in the
   runbook).
3. After delivery, the lead asks Tom to reply in the Hermes chat naming the
   video; Tom's reply is recorded verbatim by the `Record chat review: <video>`
   card into the scout host's `reviews-chat/hers-N.md`. That card also copies
   the verbatim reply into the repo clone's `reviews-chat/` — the state the
   planner reads — so the gate sees the review. Never paraphrase or edit
   reviews.md.

The full detail — the gate, the capacity check, delivery layout, the chat
review flow — is in `RUNBOOK.md` beside this skill.

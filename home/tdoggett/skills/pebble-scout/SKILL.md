---
name: pebble-scout
description: "Weekly one-video reviewable pipeline over the pebble-vids kit: pick, build, check and deliver a single Pebble video per week, with a review gate and a measured budget. Use for \"run the weekly scout\", \"pick the next Pebble video\", \"is the weekly scout due\", \"deliver the scout video\"."
version: 1.0.0
author: nix-config
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [Pebble, Videos, Weekly, Lab]
    related_skills: []
---

# Pebble scout

The pebble-vids kit produces one reviewable Pebble video per week. This skill is
the lab-profile entry point for that pipeline. It never starts anything by
itself: a dispatched card runs it, and every state check happens before the
chain starts.

State dir (all on the scout host): `/persist/agent-jobs/pebble-scout/`
- `config` — cadence, default weekly. Keys: `cadence=weekly` (the only default;
  `daily` only on Tom's explicit go, see the runbook).
- `topics` — one candidate topic per line (the kit writes nothing here; the
  pick card produces the picks). Optional.
- `covered.jsonl` — one JSON line per delivered/covered video.
- `reviews.md` and `reviews-chat/hers-N.md` — Tom's reviews. Both are read;
  reviews-chat/ is written only by the "Record chat review" card.
- `notes/` — one file per run, with pick reasoning, faults and the check list.

## Rules (do not break)

- **Local models only.** No remote AI for choosing, watching, writing or
  checking. No kit code edits (faults go to `notes/` and the report). No
  secrets or personal data in the public repo.
- **One video per run, one at a time.** Never queue a parallel video.
- **Review gate.** The last delivered video must have Tom's review in
  `reviews.md` or `reviews-chat/` before the next run starts. If it does not,
  exit and report; do not start.
- **Capacity.** If the scout host or a regular job is busy, skip and report.
- **Cadence.** Weekly default. Daily only with Tom's explicit go and a
  measured budget (runbook); the skill must not switch cadence on its own.
- **Delivery.** `/persist/agent-outbox/hermes-N/` on the scout host: video,
  srt, report.md, covered.jsonl entry, script, notes, stills, clips as
  applicable, and the scout's used output. No `/tmp` as a durable home.
- **No publish, no git commit of videos.**

## Steps

1. State checks: `pebble-scout-plan --dry-run` — confirms due, review gate,
   capacity and the 4-card plan. If it reports "not due"/"not reviewed"/"busy",
   report that and stop. The plan must print the picks, the cadence decision,
   the capacity decision and the exact 4-card plan; it starts nothing.
2. Raise the 4-card chain (the exact titles and dependencies are in the
   runbook): pick -> build -> check -> deliver.
3. After delivery, the lead asks Tom to reply in the Hermes chat naming the
   video; Tom's reply is recorded verbatim by the "Record chat review: <video>"
   card into `reviews-chat/hers-N.md`. Never paraphrase or edit reviews.md.

The full detail — the gate, the capacity check, delivery layout, the chat
review flow and cadence changes — is in `RUNBOOK.md` beside this skill.

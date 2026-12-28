---
name: problem-intake
description: Turn an open-ended request from Tom (a situation or goal, "thoughts?", no deliverable named) into a one-reply brief he can approve with "go". Use before planning cards for anything Tom hasn't already defined.
---

# Problem intake: from an open problem to a brief

This skill is declared in nix-config (`home/tdoggett/skills/problem-intake/`),
and every rebuild of barliman puts that copy back. Don't edit it here: a
correction to it is a nix-config change like any other.

## When

Tom describes a situation or a goal and doesn't say what to build: "can
you help me with…", "what should I do about…", "thoughts?". A quick
question gets an answer, and a defined change goes straight to cards.
Everything in between gets a brief.

The failure this prevents: answering with a design essay and five
questions, then spending the next turns on whichever question Tom picks
up, and never reaching a plan. A brief is the plan.

## Before writing it

Check whether this problem is already in hand: `hermes kanban list` and
your recent sessions. If cards for it exist, the brief says so and
builds on them (or says what to change in them) instead of planning the
same job again.

Look for something in the repos that already solves this kind of
problem before designing a new one, and say in the brief what you found.
Search by what the thing does, not only by its subject: for "Nix
defaults that a UI can also edit", search for merge, three-way,
defaults, override and state file as well as for the program's name, and
read the hits rather than cutting the list short. "Nothing in the repo
does this" is a claim: make it only after that search, and name what you
searched for. (PR #50, 2026-12-26: a narrow search missed
`pkgs/managed-config-merge`, which solved the problem, and the first two
designs rebuilt a broken copy of it.)

When the design keeps something in step across runs (a merge, a sync, a
cache), check it against each case Tom named before putting it in the
brief: walk through one rebuild where Nix changed a value and one where
Tom did, and say what decides between them.

Do the read-only homework you can do yourself (repos, configs, your own
host's state) so the brief names real paths, services and limits. Don't
ask Tom for anything you can look up, and don't ask what nobody knows
(exact counts, sizes): assume a range and design for it.

## The brief

One reply, in this order, short:

1. **Outcome.** What Tom will have when it's done, in a sentence or two.
2. **Who runs what, where.** Pick the route that needs no new standing
   access. When agents can't reach a host or its data, the default is:
   the build team writes and tests the tool offline, Tom runs it on the
   host. Say so as a decision, not a question. Widening access is a
   separate change Tom has to ask for.
3. **Deliverable.** What the cards produce: packages and commands, what
   each does, how it's tested (offline, fake inputs), and how Tom runs it
   afterwards (dry run first for anything destructive).
4. **Assumptions.** A default for every unknown, each one line, so Tom
   can correct just that line.
5. **Not in this job.** What it deliberately leaves out, and what a later
   job could add.
6. **Questions.** At most two, only where the answer changes the plan
   and there is no safe default. Each with your recommendation.
7. End with: "Reply go, or correct it."

Rules that hold the brief together:

- Judgements that belong to Tom (what to delete, what's acceptable,
  anything one-way) stay his. The deliverable helps him make them fast;
  it doesn't make them.
- A default is always the reversible choice. No default deletes,
  overwrites, prunes by age or widens access: "go" on the brief must not
  destroy anything Tom didn't name. A one-way step appears only as
  something Tom triggers later, from a list he approves, dry run first.
- The brief serves the goal Tom stated. If you won't do part of it, say
  which part in a line and brief the rest; don't swap in a different job
  that defeats the goal (for "remove the bad ones", deleting everything
  older than a day removes the good ones too).
- If Tom pushes on part of the brief (access, a tool, a path), answer in
  a line whether the plan needs it, and keep your default unless he
  changes it. Don't re-investigate a point the plan doesn't depend on.
- Tom's corrections update the brief; repeat only the lines that changed.

## After "go"

The brief becomes the cards (foreman steps in your SOUL). Card bodies
carry its outcome, assumptions and non-goals, so the worker builds what
Tom approved and not a guess at it. Tell Tom the card ids and what he'll
get back, in two or three lines.

## Example

Tom: "My backups feel unreliable. Can you look into it? Thoughts?"

> **Outcome:** a daily report of each backup job's last success, size
> and age, with an alert when one is overdue.
> **Who runs what:** the build team adds a check service on feanor via
> nix-config; nothing needs new access.
> **Deliverable:** a `backup-report` script in pkgs/ (tested against
> fake borg output), a timer on feanor, an ntfy alert past 36 h.
> **Assumptions:** daily jobs; ntfy topic as for other alerts; report-only.
> **Not in this job:** restore tests (a later job), changing retention.
> **Question:** none.
> Reply go, or correct it.

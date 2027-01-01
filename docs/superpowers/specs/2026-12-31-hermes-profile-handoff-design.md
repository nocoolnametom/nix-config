# Hermes profiles handing work to each other outside the kanban board

Status: built 2027-01-01, differently from the design below: the `ask_profile` tool
(`home/tdoggett/hermes-plugins/ask-profile`) in the main profile, for `researcher` only.

- `message_agent` still works only in a Bot Chat in 1.1.2 and answers later. `ask_profile` runs
  `hermes -p NAME chat -q`, so it works in every chat, answers in the same turn and starts fresh each time.
- The list of who may be asked is the tool's own, so no second plugin has to block anything.
- `lab` is left out: its answers could carry limited-access data into a profile with web tools.
- Step 1, ten real questions that way: all ten answered usefully in 32 to 158 seconds (median 61).

## Goal

Let one Hermes profile ask another a small question and use the answer in the same conversation, for
example main asking `researcher` "which release fixed this?", without making a card, waiting for the
dispatcher and waking up later.

## What Hermes already offers (1.0.3)

| Way | What it does | Fit |
|---|---|---|
| `delegate_task` | Starts a child of the same agent with a fresh context | Splitting one's own work; not another profile's tools or limits |
| `message_agent` | Messages another profile's "Bot Chat"; the answer wakes the sender | The right shape, but only offered inside a Bot Chat, not in cards or ordinary chats |
| `hermes peer` | The same between two machines' gateways | One gateway here, so not needed |
| Kanban card | Durable, visible, retried, reviewed | Anything that changes something |

`message_agent` has its own guards: a hop limit, refusal of the same question twice in a chain, and no
reply to a reply.

## Design

Use `message_agent` and write no transport of our own.

- **Who may ask whom**, written in Nix and enforced, not just in a SOUL:
  main → `researcher`, main → `lab`. Nobody may message `main`, `mail` or `ring`. `mail` and `ring` read
  text from outside, so they may not send either.
- **How it is enforced.** Hermes has no such list as far as I found, so a small plugin refuses a
  `message_agent` call whose sender and target are not on it. If a plugin can't block that call, stop here
  and use cards.
- **Questions only.** The receiver answers in text. Anything that edits a repo, publishes, or takes over
  ten minutes becomes a card, and the receiver says so instead of starting it.
- **Limits.** Two hops (ask, answer), one target per question, and main's own model queue applies, so a
  question waits while cards are using the model.
- **Trace.** The plugin writes each question and answer to a log that the daily digest counts.

## Why not widen it to cards

A card already has a way to get help: a child card. That keeps the history the retro reads. A worker that
quietly asks another profile would hide part of how its result came about.

## Risks

- An answer from `researcher` is built from web pages. Main has wider access, so it must treat the answer
  as data, as it does with a card's result.
- Bot Chat is one long conversation per profile. Old questions could colour new ones; start each question
  with the facts it needs and check whether the chat can be reset daily.

## Order and proof

1. By hand, in main's Bot Chat, send `researcher` ten real questions. Note the time to answer and whether
   a card would have been better.
2. Build the plugin and the list only if at least seven of the ten were faster and right.

If step 1 disappoints, the cheaper improvement is a "quick question" card type with top priority.

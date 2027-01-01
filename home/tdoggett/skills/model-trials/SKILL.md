---
name: model-trials
description: Try a candidate local model on bill or barliman and compare it with the one in use. Use for "test this model", "is X better than what we run", or a research report's "worth testing" item.
---

# Model trials

bill and barliman each run at most one queued trial a night, from 01:00, in a
sandbox with a throwaway Hermes. You write a request and read the results. You
never download a model yourself, start a server, or stop a service for this.

This skill is declared in nix-config (`home/tdoggett/skills/model-trials/`);
a correction to it is a nix-config change.

## Before asking

- Say which job it is for, because that decides what counts as better:
  - **Main model** for cards and long work: tasks passed first, then speed.
  - **Small model that is always there** for quick questions, routines and
    bots: small enough to stay pinned beside the host's main model, and ideally
    the same one on bill and barliman, so either can answer while the other is
    busy. It only has to be good enough at small jobs; losing to the main model
    on hard tasks or on speed doesn't rule it out. barliman's pinned Inkling 2
    Mini is the one to beat.
- Say what it would replace, or which of those two jobs nothing does today on
  that host. A model with neither is news, not a trial.
- Check the ledger or board: a model already tried and rejected needs a new
  version or new evidence.
- Take claims from the model card or release notes, not from a video. Scores
  the maker measured are "claimed" until we measure.
- Only GGUF models that this host's Lemonade runs with its `llamacpp` recipe, or
  on bill `gufo`. One that needs its own engine or a repo's own code is not for
  this: report it to Tom.
- **Look for a Hermes harness LoRA** made for the candidate's base model (a small
  adapter trained inside the Hermes harness; harness-hub publishes most of them)
  and add it as `lora`. It must be the adapter alone, not a merged model, and for
  exactly that base. If there is none, say so in the report.
- bill takes up to 120 GiB, barliman up to 36.

## Asking

Write `/var/lib/ai-models/trials/requests/NAME.json` on the host: over SSH on
bill, directly in your shell on barliman. Write it there as `NAME.json.tmp`
and then `mv` it to `NAME.json`, so it is never read half-written (a `mv` from
another folder can be a copy).

```json
{"name": "example-q6", "recipe": "llamacpp",
 "checkpoints": {"main": {"repo": "someone/Example-GGUF",
   "revision": "<the full 40-digit commit>", "files": ["Example-Q6_K.gguf"]}},
 "lora": {"repo": "someone/Example-hermes-GGUF",
   "revision": "<the full 40-digit commit>", "files": ["Example-hermes-lora-F16.gguf"]},
 "args": {"--temp": "1.0", "--top-p": "0.95"},
 "why": "might replace NAME for cards; claims X on Y"}
```

It is a Lemonade recipe: `checkpoints` may also have `draft` and `mmproj`, and
`labels` are Lemonade's (`mtp`). Leave `lora` out only when there is none.

`status/NAME.json` beside it then says `downloading`, `queued` or `rejected`
with the reason. A rejection is an answer: fix the request, don't work around it.

**Also ask for the model in use**, by its Lemonade name:
`{"name": "current", "model": "user.NAME"}`. It runs with the recipe the host
declares, on the same engine, and with and without the LoRA that recipe names.
Without it there is nothing to compare with. An older result of it counts only
if its `versions` are exactly the candidate result's; otherwise ask again.

## Reading the results

`results/NAME/<time>/result.json` has one entry in `arms` for `plain` (no LoRA)
and one for `lora`, each with speeds (median, min and max of 3 runs) and tasks
passed of tasks run. Each task runs 3 times per arm; `planned` says how many
runs that makes. The two take turns, each on a
freshly started Lemonade, and `command` shows how the engine was started.

Report all four side by side:

| | without the LoRA | with it |
|---|---|---|
| current model | | |
| candidate | | |

Compare the best of the current model's two with the best of the candidate's,
and say whether the LoRA helped each. A candidate that only wins without its
rival's LoRA has not won.

- For the small always-there job, add `memory_gib` (memory in use while it was
  loaded, one value per start, not just the file's size) and `load_seconds`. Say
  whether that fits beside what the host keeps loaded, on both hosts. A small
  model that passes the same tasks as a big one is a win for this job. A
  trial has the GPU to itself, so it doesn't show how fast either model is while
  both are working: say that is untested.
- Report every number with its number of runs.
- A speed difference inside the two min-max ranges is no difference. A gap of
  one or two passes is chance; say so. Look at which tasks failed: one task
  failing all 3 times says more than three tasks failing once.
- Give passes of tasks planned as well as of tasks run, and the `errors` count.
  `skipped` is never the model's failure. `error` means Hermes gave up: read
  that task's `answer.txt` under `tasks/` before you discount it, because a
  model whose tool calls Hermes can't parse causes it too.
- `interrupted` (a deploy restarted a service mid-trial) is no result: the
  trial runs once more by itself the next night.
- The two models may run on different engines (bill's Qwen4 runs on Gufo). Then
  a speed difference is partly the engine's: say so.
- The tasks are small, some modelled on past cards. Passing them all means "worth a real trial on past
  cards", not "switch to it".
- `failed`: give the reason and stop. Don't ask again unless the cause is gone.

A winner becomes a proposal to Tom with these numbers, then a pull request to
my-sd-models. Candidates' files are deleted after 14 days.

# TODO: try Qwen 4 on bill

Opened 2026-12-04. Blocked until the `nix-amd-ai` input pins a newer llama.cpp.

## Unblock condition

Qwen 4 needs llama.cpp **b12969 or newer** (ggml-org/llama.cpp#33626). Lemonade
on bill and barliman runs the build pinned by the `nix-amd-ai` flake input
(`llamaCppPin` / `pinTag` in its `flake.nix`), which is **b12653** as of
nix-amd-ai 863b4883 (2026-11-25, the newest commit then). To check:

```bash
nix flake update nix-amd-ai
grep -n 'pinTag = ' "$(nix eval --raw --impure --expr '(builtins.getFlake (toString ./.)).inputs.nix-amd-ai.outPath')/flake.nix"
```

If upstream is slow, the fallback is to override the pin in this repo; prefer
waiting, since that means carrying an override of someone else's flake.

## What to do once unblocked

1. Add the **official** Qwen4-35B-A3B GGUF to bill's Lemonade models
   (`ggml-org/Qwen4-35B-A3B-GGUF`, Q8_0 is about 41 GB; or Unsloth's UD quants)
   plus its `mmproj` vision projector. Avoid repackaged builds at first:
   lemonade-sdk/lemonade#4362 reports Hermes tool calls failing on a repackaged
   build on gfx1151, while the official Q4_K_M on b12973 worked.
2. Check bill's memory budget: `max_loaded_models = 2` with LRU eviction, and
   the 122B already takes about 128 GiB of GTT.
3. Smoke-test from barliman through Hermes, not only plain chat: a multi-tool
   card (file read, terminal, kanban calls) with streaming on.
4. Trial roles, in this order:
   - **vision model** for image-heavy cards (e.g. reading the first pages of
     comics): native image input, about 3.8B active parameters, so far faster
     than the dense 27B (5.7 tok/s on bill);
   - **tester**;
   - **builder** last, and only if it matches the current builder on a few real
     cards.
5. If the vision trial hits refusals, `orcarouter/Qwen4-35B-A3B-abliterated-GGUF`
   exists (untested as of 2026-12-04).

## Keep on Qwen 3.8 for now

- **Builder**: `Qwen3.8-27B` + harness-hub's Hermes LoRA (see
  `home/tdoggett/barliman.nix`). It was RL-trained for this harness: SWE-bench
  Pro 29.4% to 43.1% and Terminal-Bench 2.1 44.7% to 58.8% with thinking off,
  using 3.5-4.4x fewer tokens. Nobody has compared it with Qwen 4 yet. Watch for
  a Hermes-tuned Qwen 4 (none was announced as of 2026-12-04).
- **Knowledge-heavy reasoning**: dense 3.8-27B leads on GPQA (89.2 vs 86.9).
- Lead, QA and retro run Qwen3.5-122B on bill and are not part of this.

## Sampling defaults for Qwen 4 (Unsloth's recommendations)

Thinking: temperature 1.0, top_p 0.95, top_k 20. Non-thinking: temperature 0.7,
top_p 0.8, top_k 20, presence_penalty 1.5. `reasoning_effort`: xhigh, high
(default), low, off.

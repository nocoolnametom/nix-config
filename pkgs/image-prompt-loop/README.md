# image-prompt-loop

Local, self-correcting image generation. It renders a prompt on ComfyUI or
InvokeAI, shows the result to a vision model running in Ollama, and lets that
model list what's wrong and rewrite the prompt. Then it renders again.

It uses two Ollama models:

- a critic that reviews images and rewrites prompts: Qwen3-VL 30B-A3B Instruct
  (`--critic-model`, default `qwen3-vl:30b-a3b-instruct`)
- a captioner that turns an image into a prompt: JoyCaption Beta One
  (`--caption-model`, default `aha2025/llama-joycaption-beta-one-hf-llava:Q6_K`)

barliman downloads them through `my-sd-models/machineLLMs/barliman.nix`, which
can list them under other names (e.g. `_qwen3-vl`). Those names, and the server
URLs, are set in `hosts/common/optional/image-prompt-loop.nix` (the
`programs.image-prompt-loop.*` options), which passes them on through
`IMAGE_PROMPT_LOOP_*` environment variables.

## Configuration

The tool reads `/etc/image-prompt-loop/config.toml` (written by the NixOS
module, the same for every account), then the user's
`~/.config/image-prompt-loop/config.toml` (or
`$XDG_CONFIG_HOME/image-prompt-loop/config.toml`), whose keys override the
system file's. Use `--config PATH` after a subcommand, or
`IMAGE_PROMPT_LOOP_CONFIG`, to choose another user file. Values are read from a
`[defaults]` table. Command-line flags override file values, file values
override environment variables, and environment variables override built-in
defaults.

```toml
[defaults]
ollama_url = "http://<llm-host>:13305"
api_key_file = "/run/secrets/<lemonade-key>"   # bearer key for ollama_url
caption_model = "<caption-model-name>"
critic_model = "<critic-model-name>"
backend = "comfyui"
comfyui_url = "http://<smeagol-host>:8188"
invokeai_url = "http://<smeagol-host>:9090"
template = "comfyui-workflow.json"
model = "<diffusion-model>.safetensors"         # fills %MODEL%
rounds = 5
target_score = 9
```

The same file can keep both renderers configured; choose one per run with
`backend` or `--backend`. Configured `template` and `out` paths are relative to
the config file's directory. Barliman's Nix defaults already point both
ComfyUI and InvokeAI at Smeagol; this file can override those defaults.

Remote renderers need to be reachable over HTTP from the machine running the
CLI. The tool submits jobs to the configured host, then downloads the resulting
image through ComfyUI's `/view` endpoint or InvokeAI's
`/api/v1/images/.../full` endpoint into the local run directory. The hosts do
not need a shared filesystem.

## Image to prompt

```bash
image-prompt-loop describe photo.png                  # Stable Diffusion-style prompt
image-prompt-loop describe --style booru photo.png    # booru tag list
```

Styles: `sd`, `booru`, `descriptive`, `straightforward`.

## Refine a prompt

### ComfyUI

1. Build the workflow in ComfyUI. In the positive prompt node, type exactly
   `%PROMPT%`. Optionally type `%NEGATIVE%` in the negative prompt.
2. Choose **Workflow → Export (API)**. The normal "Save" format won't work.
3. If you want, set the seed widget's value to `"%SEED%"` in the exported JSON.
   Without it, every `seed`/`noise_seed` input is overwritten.

`examples/comfyui-sdxl-api.json` is a minimal SDXL workflow. Set its
`ckpt_name` before using it.

`examples/comfyui-zimage-turbo-api.json` is a Z-Image Turbo workflow with
more slots: `%MODEL%` takes `--model` (the diffusion model's file name), and
`%WIDTH%`/`%HEIGHT%` take `--size WxH`. The default, `--size auto`, is about a
megapixel in the reference image's aspect ratio (PNG or JPEG), or 1024x1024.

```bash
image-prompt-loop refine --backend comfyui --template my-workflow-api.json \
  --prompt "a red fox sitting in fresh snow, morning light, photograph" --rounds 5
```

### InvokeAI

Generate one image in InvokeAI with the model and settings you want. Then reuse
its graph by giving the image's name (shown in the image's info panel, e.g.
`d69c538a-....png`):

```bash
image-prompt-loop refine --backend invokeai --from-image d69c538a-....png \
  --prompt "a red fox sitting in fresh snow, morning light, photograph"
```

The prompt and seed nodes are found by the ids InvokeAI's UI gives them
(`positive_prompt:…`, `seed:…`). Jobs go into InvokeAI's normal queue, so they
wait behind anything already queued there.

### Imitate a reference image

```bash
image-prompt-loop refine --backend comfyui --template my-workflow-api.json \
  --reference target.png --rounds 6
```

Without `--prompt`, JoyCaption writes the first prompt from the reference. The
critic then compares each result against the reference.

### Restyle a reference image

```bash
image-prompt-loop refine --reference anime.png \
  --restyle "a realistic photograph of a real person, natural skin texture, real-world lighting" \
  --model CyberRealistic_zit_v7.0_fp8.safetensors \
  --negative "anime, illustration, drawing, cartoon, 3d render, cel shading, line art"
```

`--restyle` keeps the reference's content (subjects, colors, clothing, pose,
setting, framing) but asks for another style. The critic writes the first
prompt in the target style, and then judges each result on content against
the reference and on style against the target. It gets each image in its own
labelled message and first names the result's medium (`candidate_medium` in
the log): given both images at once, small critics described the reference's
style as the result's.

### Critics

From the second round on, every review gets the previous round's problems
and checks each one again, so a problem is either still listed or moves to
`matches`. A thinking vision model (Qwen 4, say) makes a much better critic:
it notices the eye color, the crop or the time of day being wrong, and its
rewrite targets them. It spends most of its tokens thinking before it
answers, so give it room: `--critic-model <model> --critic-tokens 12000`.
With the default 1500 its replies come back empty or cut off. Expect minutes
per review instead of seconds.

## Output

Each round's image (`round-01.png`, …) and a `log.json` (prompt, score,
problems and seed for every round) are written to `--out`. By default that's a
new timestamped directory. The best prompt is printed to stdout.

The seed stays the same across rounds (use `--vary-seed` to change it), so the
differences between rounds come from the prompt. The loop stops at
`--target-score` (default 9/10) or after `--rounds`.

## Limitations

Vision models are lenient judges and can miss bad hands, garbled text, or a
wrong count of objects. The critic is asked for specific checks to reduce this,
but read the problems list instead of trusting the score alone.

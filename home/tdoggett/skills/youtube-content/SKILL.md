---
name: youtube-content
description: "YouTube transcripts to summaries, threads, blogs. Resilient to rate limits (429): retries with backoff, then falls back to a direct transcript fetch; handles Shorts and auto-captions."
version: 1.1.0-local
author: nix-config (local override of bundled youtube-content)
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [YouTube, Video, Transcripts, Media]
    related_skills: []
---

<!-- LOCAL OVERRIDE (applied-learning L12)
This skill is a Nix-managed local copy of the bundled hermes-agent
`youtube-content` skill, based on bundled version 1.0.0 (hermes-agent
v0.23.6, flake.lock ref v0.23.6, rev a6d60eda2aa6d0bf59189a79647ca8e35600a141).
It overrides the bundled copy via hermes's cross-directory skill precedence
(agent/skill_utils.py): a skill in the profile's own skills/ directory
(TIER_LOCAL) beats bundled/external copies. Because it is modified, it no
longer receives bundled updates: when the bundled version changes, rebase
this copy by hand and bump version: here.
-->

# YouTube Content Tool

## When to use

Use when the user shares a YouTube URL or video link, asks to summarize a video, requests a transcript, or wants to extract and reformat content from any YouTube video. Transforms transcripts into structured content (chapters, summaries, threads, blog posts).

Extract transcripts from YouTube videos and convert them into useful formats.

## Setup

Use `terminal` with a Python that has `youtube_transcript_api` (and `requests`) available in an isolated helper environment. If the sandbox has a PM-prepared Hermes source checkout, use it (the `youtube` extra declares the helper's dependency; do not install packages into Hermes with raw pip or project-discovering `uv run`); otherwise create a throwaway venv in your workspace:

```bash
# Option A: PM-prepared Hermes checkout (isolated development home)
source ./activate
python -c "import pm; pm.sync_venv(['youtube'], explicit=True)"
source ./activate

# Option B: throwaway isolated venv (any other host or sandbox)
python3 -m venv .yt-venv
. .yt-venv/bin/activate
python -m pip install --quiet youtube-transcript-api
```

Verify before running the helper:

```bash
python -c "import youtube_transcript_api; print(youtube_transcript_api.__file__)"
```

On Windows, use `. .\activate.ps1` instead of `source ./activate`. If the terminal runs on a different host or in a sandbox, use an explicitly isolated helper environment there, not the agent's production environment. Run every command below with the interpreter whose import check succeeded.

## Helper Script

`SKILL_DIR` is the directory containing this SKILL.md file. The script accepts any standard YouTube URL format, short links (youtu.be), shorts (`youtube.com/shorts/...`), embeds, live links, or a raw 11-character video ID.

```bash
# JSON output with metadata
python SKILL_DIR/scripts/fetch_transcript.py "https://youtube.com/watch?v=VIDEO_ID"

# Plain text (good for piping into further processing)
python SKILL_DIR/scripts/fetch_transcript.py "URL" --text-only

# With timestamps
python SKILL_DIR/scripts/fetch_transcript.py "URL" --timestamps

# Specific language with fallback chain
python SKILL_DIR/scripts/fetch_transcript.py "URL" --language tr,en
```

## Rate limits (HTTP 429) and fallback

YouTube rate-limits subtitle and transcript endpoints; requests return
`HTTP 429` (or an equivalent "blocked" / quota error) when too many requests
come from one address. The helper handles this automatically, in order:

1. **Retry with backoff.** On a 429 (or `RequestBlocked`, quota) error the
   script retries with increasing delays (default: 3 attempts, 5/15/45 s;
   tune with `--retries N` and `--backoff BASE`, delay = BASE * 3**attempt).
2. **Auto-caption fallback.** If a requested language fails, the script
   retries once with no language so auto-generated captions are used when no
   manual subtitles exist for that language.
3. **Transcript API fallback.** If the API still fails (still rate-limited,
   or the API is the blocked path), the script falls back to fetching the
   transcript directly from the watch page's caption track
   (`timedtext`), which is a different code path and is not rate-limited in
   the same way. It parses the XML/JSON3 payload into the same segments.

The script reports which path succeeded in the JSON output under
`"method"` (`"api"` or `"direct"`) so a run that used the fallback is
visible. If every path fails, the error JSON names the last error and the
exit code is 1.

## Output Formats

After fetching the transcript, format it based on what the user asks for:

- **Chapters**: Group by topic shifts, output timestamped chapter list
- **Summary**: Concise 5-10 sentence overview of the entire video
- **Chapter summaries**: Chapters with a short paragraph summary for each
- **Thread**: Twitter/X thread format — numbered posts, each under 280 chars
- **Blog post**: Full article with title, sections, and key takeaways
- **Quotes**: Notable quotes with timestamps

### Example — Chapters Output

```
00:00 Introduction — host opens with the problem statement
03:45 Background — prior work and why existing solutions fall short
12:20 Core method — walkthrough of the proposed approach
24:10 Results — benchmark comparisons and key takeaways
31:55 Q&A — audience questions on scalability and next steps
```

## Workflow

1. **Fetch** the transcript using `terminal` and the prepared Python with `--text-only --timestamps`.
2. **Validate**: confirm the output is non-empty and in the expected language. If empty, retry without `--language` to get any available transcript. If the output's `"method"` is `"direct"`, note that the rate-limited API path was bypassed. If still empty, tell the user the video likely has transcripts disabled.
3. **Chunk if needed**: if the transcript exceeds ~50K characters, split into overlapping chunks (~40K with 2K overlap) and summarize each chunk before merging.
4. **Transform** into the requested output format. If the user did not specify a format, default to a summary.
5. **Verify**: re-read the transformed output to check for coherence, correct timestamps, and completeness before presenting.

## Error Handling

- **Rate limited (429)**: the helper retries with backoff and then falls back to the direct caption fetch; the JSON output's `"method": "direct"` shows the fallback was used. If every path fails, say the video is rate-limited right now and retry later (the backoff delays are not a substitute for waiting out a sustained limit).
- **Transcript disabled**: tell the user; suggest they check if subtitles are available on the video page.
- **Private/unavailable video**: relay the error and ask the user to verify the URL.
- **No matching language**: retry without `--language` to fetch any available transcript (the helper does this automatically on a per-language failure), then note the actual language to the user.
- **Dependency missing**: repeat the isolated helper setup above, then verify the helper uses that Python. Do not repair the selected environment with raw pip into the production install.

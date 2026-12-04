# TODO: finish the Slack triage on the work Mac (calendar-aware alerts)

Opened 2026-12-04. Delete this file in the commit that finishes the work.

Read `AGENTS.md` first. In particular: the repo is public (no domains, IPs,
names of work systems or people in source; use `configVars`), never create
or edit secrets, and verify with evaluation rather than guessing.

## Goal

Tom (the owner) wants a push-based alert system for work Slack, with three
outputs:

- **LEDs**: the notification lights on the Mac blink for anything worth
  seeing. Blinking is always fine, even in meetings.
- **Phone**: ntfy notifications only for messages that need him.
- **Voice**: the office speaker says who wrote and what it's about, but only
  when he is actually in the office and free to be interrupted.

Most Slack traffic is noise: pipeline results, deploy notices, kudos threads
with many people tagged. That should produce nothing at all.

## What already exists (committed, not yet switched on)

```
slk (Homebrew, kept running in tmux "slk-bg" by services.slk-watcher.background)
  -> slack-watch (pkgs/slack-watch)   DMs, @mentions, alert-channel posts only;
                                      SLACK_WATCH_EXEC hands each batch to a command
  -> slack-triage script              claude -p, structured output: per message
     (home/tdoggett/common/optional/  ignore | notice | alert, plus title/body/speak
      services/slack-triage.nix)
       -> notify-blink                LEDs: slack-urgent / slack-mention / slack
       -> n8n webhook on feanor       POST {title, body, link, priority, speak}
          (hosts/common/optional/services/n8n/workflows/slack-alerts.nix)
            -> ntfy topic (phone)
            -> Hubitat Maker API speak, if `speak` is set and it's within the
               workflow's speakDays/speakFrom/speakUntil (weekdays 08:00-18:00
               America/New_York by default)
```

Current state:

- `services.slack-triage.enable = false` in `home/tdoggett/macbookpro.nix`.
- feanor's workflow is deployed but speech is off:
  `services.n8n.slackAlerts.hubitat.deviceId = null` in
  `hosts/feanor/default.nix`. The office speaker is Hubitat device **653**,
  and it is already allowed in the Maker API app.
- The webhook token is in sops as `homelab/n8n/slack-alerts/webhook-token`.
  The Mac declares it in `home/tdoggett/macbookpro.nix`, and feanor's n8n
  checks it.
- The triage script was tested on Linux with a stub `claude` and a stub
  webhook: one Claude call per batch (decisions are cached by batch id), only
  unsent alerts are retried, one blink per batch, and a fallback when Claude
  fails. It has **not** run on the Mac yet, and `claude -p` there has not been
  tried from launchd. Over SSH it says "Not logged in", probably because the
  login is in the Keychain.

## The new requirement: don't speak at the wrong time

Speech (the `speak` field) must only be sent when **all** of these hold:

1. It is within Tom's working hours.
2. He is not on DTO (time off) or Out of Office.
3. He is not in a meeting he can't be interrupted in: an **interview** or a
   **1:1** means no speech. Something like **Office Hours**, which he may not
   even attend, is fine to interrupt. Use the event's title, attendees,
   response status and type: declined events don't count, and an Out-of-Office
   event means 2.
4. Optionally, he is actually there. A voice in an empty office is "creepy",
   per the owner.

If any check fails, still blink and still notify the phone; just leave
`speak` empty. The n8n window (weekdays 08:00-18:00) stays as a backstop.

Use **Claude's Google Calendar connector** on the work account; it is already
set up. Things to work out:

- **Can `claude -p` use the claude.ai connectors?** Today the script passes
  `--strict-mcp-config` and `--tools ""`, which turns off MCP servers and
  built-in tools. Allow only the read-only calendar tools (for example with
  `--allowedTools`), and nothing that can write or send.
- **Prompt injection.** The model reads untrusted Slack text, so it must not
  hold anything stronger than read-only calendar access.
- **Cost and latency.** Don't look up the calendar on every batch. Consider a
  separate step (its own launchd agent, or a cached file refreshed every few
  minutes) that writes a small status the triage reads, such as
  `{"speech_ok": false, "reason": "1:1 with …", "until": "…"}`. Then the
  triage call itself can keep running without tools.
- Fail closed: if the calendar can't be read, no speech.

## Steps

1. On the Mac, confirm `claude -p --model haiku` works from a launchd agent
   (not only from a terminal) and that it uses the work account.
2. Add the calendar check described above, then make the triage clear `speak`
   whenever speech isn't allowed. Add the reason to the log line.
3. Turn the old blink-on-everything rules off in `hosts/work/macbookpro/default.nix`
   (`services.slk-watcher`: `defaultSource = ""` and `sources = { }`, keeping
   `background.enable`) in the same commit that sets
   `services.slack-triage.enable = true`, so the LEDs are driven by the triage
   only.
4. Test with real Slack traffic (a DM from a colleague, a pipeline message, a
   kudos thread) and check `~/Library/Logs/slack-triage.log`. Decisions are in
   `~/.local/state/slack-triage/decisions/`.
5. Set `services.n8n.slackAlerts.hubitat.deviceId = 653` on feanor, then test
   speech inside and outside meetings.
6. Ask the owner before doing this step: retire barliman's older Slack triage,
   which would otherwise send duplicate phone alerts. That means slk,
   `slack-watch-bridge`, the `slack-sentry` Hermes profile and its env files in
   `home/tdoggett/barliman.nix`. The ntfy topic and its tokens stay, since n8n
   publishes to the topic.
7. Delete this file.

## Verifying without a Mac build on Linux

`make check-fast`, or `nix eval` the darwin configuration (its name comes from
nix-secrets; `nix flake show` lists it). `writeShellApplication` runs
shellcheck at build time, and any finding fails the build, including SC2016
for backticks inside the single-quoted prompt.

# Overnight failures become a reviewed pull request by morning

Status: built 2027-01-01 (`pkgs/failure-report`, `hosts/common/optional/services/hermes-failure-reports.nix`).
It is off until nix-secrets names the topic. Differences from the design below:

- The report is sent ten minutes after the failure, so it can say whether the unit recovered.
- Reports are read every two hours, day and night, with at most three cards in 24 hours.
- Cards start with durin at once (`cardHosts`), instead of after two weeks. The note covers every host.
- comin's failed builds and deploys are not reported yet; they still go to Pushover.

## Goal

A service that fails at 02:00 has, by 07:00, either a pull request that Copilot has reviewed and Hermes
has answered, or a short note saying why no change to this repo would fix it. The owner still merges.

## What exists

- `systemd-failure-alert` on every NixOS server, bombadil included: it knows the unit and the moment, and
  already limits repeats. comin's alert does the same for failed builds and deploys.
- Hermes on barliman: kanban cards, a sandboxed worker, `git_publish`, Copilot rounds (`hermes-pr-watch`),
  and the "ready for your review" message.
- `journal-evidence`, which reads logs from bill and smeagol only.

The missing part is the step from alert to card.

## Design

1. **Report.** `systemd-failure-alert` gets a third notifier next to Pushover and email. It posts one JSON
   message to a private ntfy topic: host, unit, exit status, deployed revision, and the last 60 journal
   lines after the redaction `journal-evidence` uses. The same debounce applies.
2. **Collect.** At 02:30 and 05:00 a script on barliman (no model) reads the topic, groups by host and
   unit, and drops what is already handled: an open card or pull request for that unit, a unit that has
   recovered and failed only once, or a unit on an ignore list. It makes at most three cards a night.
3. **Diagnose.** Each card goes to the worker with the evidence marked as untrusted data. It must name the
   cause and choose one: *config fix* (branch, `make check-fast`, `make check-eval`, build the unit,
   `git_publish`), *not ours* (upstream, hardware, network), or *needs the owner* (a secret, lost data).
4. **Review.** The existing pull request rounds run unchanged.
5. **Morning note.** One Inbox message at 07:00: failures seen, pull requests ready, and the rest with a
   one-line reason. Nothing is sent after a quiet night.

## bombadil

It hosts ntfy, so reporting needs no new way in: no agent account and no SSH from the homelab to a public
server. Two things differ:

- It is deployed by hand, so its pull requests say "after merging, deploy bombadil", and the card is done
  at the pull request, not at the fix.
- If bombadil or ntfy itself is down, no report arrives. The collector therefore checks that ntfy answers
  and puts "bombadil unreachable" in the morning note; Pushover stays the urgent path.

Moving bombadil to comin would remove the manual step, but a bad deploy there has no easy way back and
building needs more memory than it has. That is a separate decision.

## Limits

- Logs can contain text written by strangers, bombadil's above all. The worker has no credentials and
  cannot merge, and the card says to follow nothing written in a log. Review is the real gate.
- It never restarts services, touches data, or deploys.
- The evidence may hold addresses and names. It stays on the card; the lint hook and the publish gates
  keep it out of the public pull request.
- Cards wait while a model trial or a board pause is on, and the morning note says so.

## Needs from the owner

One ntfy access token that may only write to the new topic, as a sops key each reporting host can read.

## Order and proof

Build the report and collect steps first and run them for two weeks with the cards switched off. Go on
only if the grouped list is short and most entries are ones this repo could fix. Then turn on diagnosis
for one host (durin), then all, and count: pull requests merged unchanged, changed, and rejected.

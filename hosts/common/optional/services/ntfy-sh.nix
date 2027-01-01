{
  lib,
  inputs,
  config,
  pkgs,
  configVars,
  ...
}:
let
  # Derive ntfy users from the existing SSO user list in nix-secrets.
  # Passwords come from nix-secrets SOPS as ntfy/<username>.
  # Admin role is granted to anyone in the server-admins SSO group.
  ntfyUsers = lib.mapAttrsToList (name: user: {
    inherit name;
    role = if lib.elem "server-admins" user.groups then "admin" else "user";
  }) inputs.nix-secrets.sso.users;

  # Service accounts with no SSO identity: plain (non-admin) ntfy users whose
  # passwords also come from nix-secrets as ntfy/<username>. Each reaches its
  # private topic only through its explicit grant in ntfy-user-sync.
  serviceUsers = [
    # Hermes gateway on barliman: publishes to and subscribes to hermesTopic,
    # with Basic auth (user:pass).
    {
      name = hermesUser;
      role = "user";
    }
    # Hermes's "ring" profile (Index 01 ring requests): its own account, so
    # its adapter is a separate credential from hermes-agent's, and it can
    # reach only ringTopic.
    {
      name = ringUser;
      role = "user";
      secret = "homelab/ntfy/service-users/${ringUser}";
    }
  ]
  # Hermes's "mail" profile (Proton inbox questions and watchers): its own
  # account and topic, like the ring's. Present once nix-secrets names the
  # topic (ntfy.topics.hermes-mail).
  ++ lib.optional (mailTopic != null) {
    name = mailUser;
    role = "user";
    # The account is hermes-mail; its password sits under this key in nix-secrets.
    secret = "homelab/ntfy/service-users/hermes-email";
  };
  allUsers = ntfyUsers ++ serviceUsers ++ failureUsers;

  # Reports of failed units (systemd-failure-pushover.nix): every server writes
  # with one account that can't read them; Hermes's account reads. Present once
  # nix-secrets names the topic.
  failureTopic = configVars.ntfy.topics.service-failures or null;
  failureUser = "failure-reporter";
  failureUsers = lib.optional (failureTopic != null) {
    name = failureUser;
    role = "user";
    secret = "homelab/ntfy/service-users/${failureUser}";
  };

  authFile = "/var/lib/ntfy-sh/user.db";
  # Use unstable to track the most recent stable-ish ntfy version.
  ntfyPackage = pkgs.unstable.ntfy-sh;
  ntfyBin = "${ntfyPackage}/bin/ntfy";

  # Subscriber on the phone: the family admin account, which bypasses ACLs.
  slkUser = configVars.username;
  # Account that owns n8n's publisher token (created on bombadil with `ntfy
  # token add`; the token lives in nix-secrets under the Slack topic's key).
  # Its name predates its job: n8n publishes the Slack alerts and the trip
  # watch announcements with it.
  slkPublisherUser = "hermes-alerts";
  slkTopic = configVars.ntfy.topics.important-slacks;
  # Trip watch announcements (n8n bouncie-hubitat.nix), same publisher.
  vehicleTopic = configVars.ntfy.topics.vehicle-alerts;

  # Hermes's own alert topic (agent replies, cron output, board-watch
  # findings), private to the hermes-agent service account. Not to be confused
  # with the hermes-alerts *user* above, which publishes only to slkTopic.
  hermesUser = "hermes-agent";
  hermesTopic = configVars.ntfy.topics.hermes-alerts;

  # Topic of Hermes's "ring" profile (answers to Index 01 ring requests, and
  # replies to them from the phone), private to its own service account.
  ringUser = "hermes-ring";
  ringTopic = configVars.ntfy.topics.hermes-ring;

  # Topic of Hermes's "mail" profile (inbox answers, watcher alerts, and
  # replies to them), private to its own service account.
  mailUser = "hermes-mail";
  mailTopic = configVars.ntfy.topics.hermes-mail or null;

  # sops key holding a user's password
  passwordSecret = u: u.secret or "ntfy/${u.name}";
in
{
  services.ntfy-sh.enable = lib.mkDefault true;
  services.ntfy-sh.package = ntfyPackage;
  services.ntfy-sh.settings.listen-http = "127.0.0.1:${builtins.toString configVars.networking.ports.tcp.ntfy}";
  services.ntfy-sh.settings.base-url = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
  services.ntfy-sh.settings.behind-proxy = true;
  # A line to every idle subscriber this often. The default, 45s, is 5s short
  # of the 50s after which the HAProxy in front drops a silent connection.
  services.ntfy-sh.settings.keepalive-interval = "30s";
  # When auth-file is present (set automatically by the NixOS module), ntfy denies
  # anonymous access by default. Explicit read-write allows unauthenticated fallback
  # while still enforcing credentials when provided.
  services.ntfy-sh.settings.auth-default-access = "read-write";

  # Private Slack triage topic: published by the Hermes gateway (barliman)
  # with the publisher token owned by ${slkPublisherUser}; subscribed to
  # on the phone while authenticated as ${slkUser} (ntfy app -> Settings
  # -> Auth).
  #
  # ntfy's ACL resolver (user/access_cache.go) falls back to the * entry for
  # ANY user without their own entry, before auth-default-access — so the
  # wildcard entry below denies topic to anonymous clients AND to
  # non-admin users without an explicit grant, while auth-default-access
  # keeps read-write for all other topics (UnifiedPush, alerts, ...).
  # Named-user grants cannot be declared here unless the users are also in
  # auth-users, so ntfy-user-sync below applies them to user.db:
  #   ${slkPublisherUser}:topic write-only (the gateway publisher)
  #   ${slkUser}:topic read-write (belt and braces: ${slkUser} is an
  #   admin, which already implies rw)
  # Verified live on ntfy 2.37.2: anon publish/subscribe -> 403,
  # token publish -> 200, anon publish/subscribe on other topics -> 200.
  #
  # The Hermes alert topic works the same way: denied to every user without
  # a grant, ${hermesUser}:topic read-write (the gateway subscribes as well
  # as publishes), and ${slkUser} reads it as an admin. So does the vehicle
  # topic: ${slkPublisherUser} (n8n) publishes, ${slkUser} reads as an admin.
  # And the ring and mail topics: ${ringUser} / ${mailUser} read-write on
  # their own, ${slkUser} as an admin.
  services.ntfy-sh.settings.auth-access = [
    "*:${slkTopic}:deny-all"
    "*:${hermesTopic}:deny-all"
    "*:${vehicleTopic}:deny-all"
    "*:${ringTopic}:deny-all"
  ]
  ++ lib.optional (mailTopic != null) "*:${mailTopic}:deny-all"
  ++ lib.optional (failureTopic != null) "*:${failureTopic}:deny-all";

  # One sops secret per SSO user — each file contains only the plaintext password.
  # In nix-secrets, add these under the ntfy key in the relevant SOPS YAML, e.g.:
  #   ntfy:
  #     username1: "somepassword"
  #     username2: "somepassword"
  # plus one per entry in serviceUsers (at ntfy/<name>, or at the entry's own
  # `secret` key when it has one). Any other ntfy/* secret is ignored.
  # Each password must be at most 72 bytes: ntfy hashes with bcrypt, which
  # refuses anything longer (ntfy-user-sync skips such a user and fails).
  sops.secrets = lib.listToAttrs (map (u: lib.nameValuePair (passwordSecret u) { }) allUsers);

  # Sync declared users into ntfy's SQLite DB on every boot/rebuild.
  # Idempotent: creates users that don't exist, updates passwords and roles for those that do.
  # Also applies the explicit read-write grant for the private Slack triage
  # topic (complementing the declarative anonymous-deny in auth-access above).
  systemd.services.ntfy-user-sync = {
    description = "Sync ntfy users and the topic grant from declarative config";
    after = [
      "ntfy-sh.service"
      "sops-install-secrets.service"
    ];
    wants = [ "ntfy-sh.service" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "ntfy-user-sync" ''
        set -euo pipefail
        export NTFY_AUTH_FILE="${authFile}"

        # One bad user (or grant) must not stop the rest: each failure is
        # reported and recorded, and the unit fails once everything else
        # has been applied.
        failed=0

        setup_user() {
          local user=$1 role=$2 pass_file=$3
          local pass out
          pass=$(cat "$pass_file")
          # ntfy stores bcrypt hashes, and bcrypt refuses passwords over 72
          # bytes ("bcrypt: password length exceeds 72 bytes").
          if [ "$(printf '%s' "$pass" | wc -c)" -gt 72 ]; then
            echo "ntfy user $user: password of $user is longer than 72 bytes, which ntfy (bcrypt) rejects; skipped" >&2
            return 1
          fi
          # Try to add; if the user already exists, update password and role
          # instead. Any other add error is shown, not mistaken for "exists".
          if ! out=$(printf '%s\n%s\n' "$pass" "$pass" | ${ntfyBin} user add --role="$role" "$user" 2>&1); then
            if ! printf '%s\n' "$out" | grep -q 'already exists'; then
              printf 'ntfy user %s: add failed:\n%s\n' "$user" "$out" >&2
              return 1
            fi
            printf '%s\n%s\n' "$pass" "$pass" | ${ntfyBin} user change-pass "$user" || return 1
            ${ntfyBin} user change-role "$user" "$role" || return 1
          fi
        }

        ${lib.concatMapStrings (u: ''
          setup_user "${u.name}" "${u.role}" "${config.sops.secrets.${passwordSecret u}.path}" || failed=1
        '') allUsers}

        # Explicit publisher/subscriber grant for the private Slack triage
        # topic (idempotent): anonymous is denied by auth-access in
        # server.yml, ${slkUser} keeps read-write on ${slkTopic}.
        # The grant is belt-and-braces (${slkUser} is an admin and bypasses
        # ACLs), and ntfy exits 1 with an "admin user" note in that case —
        # tolerate exactly that outcome, fail on anything else.
        if ! grant_out=$(${ntfyBin} access "${slkUser}" "${slkTopic}" read-write 2>&1); then
          if printf '%s\n' "$grant_out" | grep -q 'access control entries have no effect'; then
            echo "note: ${slkUser} is an admin; ACL grant on ${slkTopic} is a no-op (expected)"
          else
            printf 'unexpected failure applying ${slkUser} ACL grant on %s:\n%s\n' "${slkTopic}" "$grant_out" >&2
            exit 1
          fi
        fi

        # The gateway publisher account needs its own grant: ntfy's ACL
        # resolver falls back to the * entry (which denies ${slkTopic}) for
        # any user without an explicit entry, so without this the token
        # publish 403s. ${slkPublisherUser} is a plain (non-admin) user, so
        # the command succeeds normally.
        ${ntfyBin} access "${slkPublisherUser}" "${slkTopic}" read-write || failed=1
        ${ntfyBin} access "${slkPublisherUser}" "${vehicleTopic}" write-only || failed=1

        # Hermes's alert topic: the same reasoning, for its service account.
        # (Fails with "user does not exist" if setup_user skipped it above.)
        ${ntfyBin} access "${hermesUser}" "${hermesTopic}" read-write || failed=1
        ${ntfyBin} access "${ringUser}" "${ringTopic}" read-write || failed=1
        ${lib.optionalString (mailTopic != null) ''
          ${ntfyBin} access "${mailUser}" "${mailTopic}" read-write || failed=1
        ''}
        ${lib.optionalString (failureTopic != null) ''
          ${ntfyBin} access "${failureUser}" "${failureTopic}" write-only || failed=1
          ${ntfyBin} access "${hermesUser}" "${failureTopic}" read-only || failed=1
        ''}
        exit "$failed"
      '';
      User = "root";
    };
  };
}

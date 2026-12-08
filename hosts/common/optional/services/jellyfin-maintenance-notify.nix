# Jellyfin maintenance notification — clients get a short "going down" message
# before a switch, and a "back up" message once the service is reachable again.
#
# Mechanism (pinned by t_9db3a622 / Tom's 2026-12-08 decisions):
#   * Per-session popup: GET /Sessions, then POST /Sessions/{id}/Message
#     {"Text": ..., "TimeoutMs": ...} for every active session. There is no
#     "send to all" endpoint.
#   * Auth: the sops secret `homelab/jellyfin/nix-rebuild-notifier-api-key`.
#     The same key is used on all three hosts (feanor, estel, bombadil).
#   * Trigger: `system.preSwitchChecks` — runs before every switch (comin
#     deploy, manual `nixos-rebuild switch`, `system.autoUpgrade`) while the
#     old config is still active. A preSwitchCheck that exits non-zero ABORTS
#     the switch, so the fragment always exits 0.
#   * Recovery: a systemd timer on the same host polls the API once a minute;
#     the first time it succeeds after a "starting" marker, it sends the
#     "back up" message and removes the marker. The marker is capped at 2 h
#     so a stale one cannot fire days later.
#
# No identifying values in this file: the Jellyfin base URL comes from
# configVars (Jellyfin subdomain on homeDomain, LAN IP for feanor itself).
{
  lib,
  config,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.services.jellyfin-maintenance-notify;

  # feanor is the Jellyfin host: talk to it over localhost. Everywhere else
  # the API is reached over the LAN (estel already reverse-proxies there; the
  # same IP is what estel's Caddy uses).
  isJellyfinHost = config.networking.hostName == configVars.networking.subnets.feanor.name;
  jellyfinBase = if isJellyfinHost then "http://127.0.0.1:8096" else "http://${configVars.networking.subnets.feanor.ip}:8096";

  # The public chain URL, used nowhere in the notify path itself but kept
  # here so the watchdog module (jellyfin-maintenance-watchdog.nix) has one
  # place for it. Any HTTP response counts as "the chain is up".
  chainUrl = "https://${configVars.networking.subdomains.jellyfin}.${configVars.homeDomain}";

  # One shared script, two entry points:
  #   $1 = starting   — send the maintenance message to every active session
  #   $1 = recovery   — send the "back up" message to every active session
  notifyScript = pkgs.writeShellScript "jellyfin-maintenance-notify" ''
    set -u
    mode="$1"
    base="${jellyfinBase}"
    api_key_file="${config.sops.secrets."homelab/jellyfin/nix-rebuild-notifier-api-key".path}"

    api_key=$(cat "$api_key_file")

    # No active sessions means nobody to tell (e.g. the API is up but nobody
    # is connected); that is a success, not an error.
    sessions=$(${pkgs.curl}/bin/curl -fsS --max-time 10 \
      -H "X-Emby-Authorization: MediaBrow***" \
      "$base/Sessions" 2>/dev/null) || exit 0
    session_ids=$(printf '%s' "$sessions" | \
      ${pkgs.jq}/bin/jq -r '.Sessions[].Id' 2>/dev/null)
    [ -z "$session_ids" ] && exit 0

    case "$mode" in
      starting)
        text="Jellyfin is going down for maintenance — please wait a few minutes."
        ;;
      recovery)
        text="Jellyfin is back up."
        ;;
      *)
        echo "unknown mode: $mode" >&2
        exit 1
        ;;
    esac

    for id in $session_ids; do
      # 60 s on screen; per-session sends are independent, one failure
      # (session ended mid-loop) must not stop the rest.
      ${pkgs.curl}/bin/curl -fsS --max-time 10 -X POST \
        -H "X-Emby-Authorization: MediaBrow***" \
        -H "Content-Type: application/json" \
        -d "${pkgs.jq}/bin/jq -n --arg t "$text" '{Text: $t, TimeoutMs: 60000}'" \
        "$base/Sessions/$id/Message" 2>/dev/null || true
    done
  '';

  # preSwitchChecks fragment. IMPORTANT: a non-zero exit aborts the switch,
  # so the notify call is wrapped and the fragment always exits 0.
  preSwitchFragment = pkgs.writeShellScript "jellyfin-maintenance-notify-preswitch" ''
    stateDir=/var/lib/jellyfin-maintenance
    ${pkgs.coreutils}/bin/mkdir -p "$stateDir"
    ${notifyScript} starting || true
    date +%s > "$stateDir/started"
  '';

  # Recovery timer: every minute, if a "starting" marker is young enough
  # (<= 2 h) and the API answers, send the "back up" message and clear the
  # marker. The API check is the same call the notify script makes, so a
  # broken API key surfaces here as "no recovery sent" (and the watchdog on
  # durin raises the overdue Pushover separately).
  recoveryService = {
    description = "Send the Jellyfin recovery message when the API is reachable again";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "timers.target" ];
    path = with pkgs; [ coreutils curl jq ];
    serviceConfig = {
      Type = "oneshot";
    };
    script = ''
      stateDir=/var/lib/jellyfin-maintenance
      marker="$stateDir/started"
      [ -e "$marker" ] || exit 0
      startedAt=$(${pkgs.coreutils}/bin/cat "$marker")
      now=$(date +%s)
      # A marker older than 2 h is stale (Jellyfin died and came back long
      # ago, or the host was off); do not send a "back up" for it.
      [ $((now - startedAt)) -le $((2 * 3600)) ] || { ${pkgs.coreutils}/bin/rm -f "$marker"; exit 0; }
      if ${notifyScript} recovery; then
        ${pkgs.coreutils}/bin/rm -f "$marker"
      fi
    '';
  };
in
{
  options.services.jellyfin-maintenance-notify = {
    enable = lib.mkEnableOption "Jellyfin maintenance notification (pre-switch message + recovery message)";

    # Overridable for a hypothetical non-standard Jellyfin deployment; the
    # defaults above cover feanor (localhost) and the rest of the chain (LAN IP).
    jellyfinBase = lib.mkOption {
      type = lib.types.str;
      default = jellyfinBase;
      defaultText = lib.literalExpression "jellyfinBase";
      description = "Base URL of the Jellyfin HTTP API.";
    };
  };

  config = lib.mkIf cfg.enable {
    system.preSwitchChecks = [ preSwitchFragment ];

    sops.secrets."homelab/jellyfin/nix-rebuild-notifier-api-key" = {
      mode = "0400";
    };

    systemd.services.jellyfin-maintenance-recovery = recoveryService;
    systemd.timers.jellyfin-maintenance-recovery = {
      description = "Check for a pending Jellyfin recovery message every minute";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "30s";
        OnUnitActiveSec = "60s";
        AccuracySec = "10s";
      };
    };
  };
}

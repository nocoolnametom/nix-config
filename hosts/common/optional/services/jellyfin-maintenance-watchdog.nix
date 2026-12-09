# Jellyfin maintenance watchdog — the 10-minute overdue alert.
#
# Runs on durin (pinned by t_1cf3a250 / t_9db3a622, comment 407/411): durin is
# not a hop in the Jellyfin chain (bombadil HAProxy -> estel Caddy -> feanor),
# is 24/7 on the LAN, and already imports systemd-failure-pushover.nix, so the
# Pushover credentials are there. An estel-based watchdog would die exactly
# when estel is the host that is down.
#
# Dual probe, once a minute:
#   * LAN probe  — feanor's API directly (unauthenticated /System/Info): tests
#                  Jellyfin itself.
#   * Chain probe — the public URL clients actually use (SNI-routed through
#                  bombadil, proxied through estel): tests the whole path.
#                  ANY HTTP response (including 401/302 from SSO) counts as
#                  reachable; only timeout/connection-refused counts as down.
#
# Alert condition: BOTH probes unreachable for > 10 continuous minutes ->
# Pushover Tom, once per outage (state file resets when either probe returns).
#
# No identifying values in source: both URLs come from configVars.
{
  lib,
  config,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.services.jellyfin-maintenance-watchdog;
  alertCfg = config.services.systemd-failure-alert;
  pushoverEnabled = alertCfg.enable && alertCfg.pushover.enable;

  lanUrl = "http://${configVars.networking.subnets.feanor.ip}:8096/System/Info";
  chainUrl = "https://${configVars.networking.subdomains.jellyfin}.${configVars.homeDomain}";

  watchdogScript = pkgs.writeShellScript "jellyfin-maintenance-watchdog" ''
    set -u
    lanUrl="${lanUrl}"
    chainUrl="${chainUrl}"
    stateDir=/var/lib/jellyfin-maintenance-watchdog
    ${pkgs.coreutils}/bin/mkdir -p "$stateDir"

    # Any HTTP response (even 401/302 from SSO) means the path is up; -o
    # discards the body and -w prints the code (000 = no response at all).
    probe() {
      ${pkgs.curl}/bin/curl -o /dev/null -s -w '%{http_code}' --max-time 10 \
        --capath /etc/ssl/certs \
        "$1" 2>/dev/null
    }

    lanCode=$(probe "$lanUrl")
    chainCode=$(probe "$chainUrl")
    now=$(date +%s)

    # A "reachable" code is anything that is not 000 (no connection).
    reachable() {
      [ "$1" != "000" ] && [ -n "$1" ]
    }

    if reachable "$lanCode" || reachable "$chainCode"; then
      # Either path is up: the outage (if any) is over.
      ${pkgs.coreutils}/bin/rm -f "$stateDir/down-since"
      ${pkgs.coreutils}/bin/rm -f "$stateDir/alerted"
      exit 0
    fi

    # Both paths down. Track when the outage started.
    if [ ! -e "$stateDir/down-since" ]; then
      ${pkgs.coreutils}/bin/touch "$stateDir/down-since"
      date +%s > "$stateDir/down-since"
      exit 0
    fi

    downSince=$(${pkgs.coreutils}/bin/cat "$stateDir/down-since")
    downFor=$((now - downSince))
    [ "$downFor" -ge 600 ] || exit 0

    # Overdue: alert once per outage.
    [ -e "$stateDir/alerted" ] && exit 0

    hostName=$(${pkgs.hostname}/bin/hostname)
    ${pkgs.curl}/bin/curl -s --fail \
      --max-time 15 \
      --form-string "token=$(${pkgs.coreutils}/bin/cat ${alertCfg.pushover.apiTokenFile})" \
      --form-string "user=$(${pkgs.coreutils}/bin/cat ${alertCfg.pushover.userKeyFile})" \
      --form-string "title=[$hostName] Jellyfin unreachable" \
      --form-string "message=Both probes down for $((downFor / 60)) min: LAN probe HTTP $lanCode, chain probe HTTP $chainCode. The Jellyfin service or its proxy chain may be down." \
      --form-string "priority=${toString alertCfg.pushover.priority}" \
      https://api.pushover.net/1/messages.json \
      && ${pkgs.coreutils}/bin/touch "$stateDir/alerted"
  '';
in
{
  options.services.jellyfin-maintenance-watchdog = {
    enable = lib.mkEnableOption "Jellyfin maintenance watchdog (10-minute overdue Pushover)";
  };

  config = lib.mkIf cfg.enable {
    systemd.services.jellyfin-maintenance-watchdog = {
      description = "Check Jellyfin reachability; alert if down for over 10 minutes";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "timers.target" ];
      path = with pkgs; [ coreutils curl hostname ];
      serviceConfig = {
        Type = "oneshot";
      };
      script = watchdogScript;
    };
    systemd.timers.jellyfin-maintenance-watchdog = {
      description = "Jellyfin maintenance watchdog tick";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "1min";
        OnUnitActiveSec = "1min";
        AccuracySec = "30s";
      };
    };
  };
}

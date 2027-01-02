###############################################################################
#
#  hermes-trial-hold - no new cards while another host tries out a model
#
#  A nightly model trial (model-trials.nix) stops the models on its host. Cards
#  that use them move to the backup model here and stay on it until their run
#  ends, which can take hours; several at once overflowed its context and lost
#  a run (2027-01-02). So from `startAt` the board is paused
#  (hermes-board-pause), which gives running cards time to finish, until the
#  trial is over. On a night with no trial queued there, nothing is held.
#
#  This host's own trials do the same through `services.model-trials.readyCheck`.
#
#  Lift it: `sudo hermes-board-pause off`; it is not set again that night.
#
###############################################################################
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.hermes-trial-hold;
  worker = config.services.agent-worker;
  hold = pkgs.writeShellApplication {
    name = "hermes-trial-hold";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
      config.systemd.package
    ];
    # Root, for the pause file; `ssh` as the agents' worker, whose key `host` knows.
    text = ''
      PATH="$PATH:/run/current-system/sw/bin" # hermes-board-pause
      ssh() {
        ${lib.getExe' pkgs.util-linux "setpriv"} --reuid=${worker.user} --regid=${worker.user} --init-groups -- \
          env HOME=${worker.home} ${lib.getExe pkgs.openssh} "$@"
      }
    ''
    + builtins.readFile ./hermes-trial-hold.sh;
  };
in
{
  options.services.hermes-trial-hold = {
    host = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "gpu-box";
      description = "Host whose nightly model trial the board waits for, one of services.agent-worker's SSH targets; null turns this off.";
    };
    startAt = lib.mkOption {
      type = lib.types.str;
      default = "23:00";
      description = "When to stop starting cards (systemd calendar time): early enough for running ones to finish.";
    };
    trialAt = lib.mkOption {
      type = lib.types.str;
      default = "01:00";
      description = "When the trial starts on `host` (its services.model-trials.startAt).";
    };
    maxMinutes = lib.mkOption {
      type = lib.types.ints.positive;
      default = 450;
      description = "The pause ends by itself after this; it has to outlast the trial's wait and run.";
    };
  };

  config = lib.mkIf (cfg.host != null) {
    systemd.timers.hermes-trial-hold = {
      description = "Hold the Hermes board for a model trial on ${cfg.host}";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.startAt;
        AccuracySec = "1s";
      };
    };
    systemd.services.hermes-trial-hold = {
      description = "Hold the Hermes board until the model trial on ${cfg.host} is over";
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      # A deploy leaves a hold in place.
      restartIfChanged = false;
      serviceConfig = {
        Type = "exec";
        ExecStart = lib.escapeShellArgs [
          (lib.getExe hold)
          cfg.host
          cfg.trialAt
          (toString cfg.maxMinutes)
        ];
      };
    };
  };
}

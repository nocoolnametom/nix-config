{
  lib,
  pkgs,
  config,
  configVars,
  osConfig,
  inputs,
  ...
}:
{
  imports = [
    ########################## Required Configs ###########################
    common/core # required

    #################### Host-specific Optional Configs ####################
    common/optional/sops-work.nix # used instead of sops.nix!
    common/optional/ssh-work.nix
    common/optional/git.nix
    common/optional/jj.nix
    common/optional/devenv.nix
    common/optional/docker.nix
    common/optional/docker-darwin.nix
    common/optional/notification-leds.nix
    common/optional/work-email.nix
    common/optional/smolcoder.nix
    common/optional/services/slack-triage.nix
    common/optional/services/daily-timeline.nix
    common/optional/services/second-brain.nix
  ];

  sops.secrets."wakatime-token" = { };

  # Local record of the working day (Claude Code session events and WakaTime
  # spans) for the morning brief to read. The Claude Code hook arrives as a
  # plugin, so the hand-edited ~/.claude/settings.json is left alone.
  services.daily-timeline = {
    enable = true;
    # Under ~/Projects so it can be a folder connected to Claude on this machine.
    dir = "${config.home.homeDirectory}/Projects/daily-timeline";
    wakatime.enable = true;
    wakatime.tokenFile = config.sops.secrets."wakatime-token".path;
    # launchd agents don't get the shell's CA bundle, and curl needs it behind
    # the work network's TLS inspection.
    environment = {
      SSL_CERT_FILE = "/etc/ssl/certs/ca-certificates.crt";
      CURL_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt";
    };
  };

  # Work notebook kept current by scripts (Jira and GitLab mirrors, drift
  # report, daily notes, index, context packs for agents). An Obsidian vault in
  # its own git repository under ~/Projects, so it can also be a folder
  # connected to Claude on this machine. The notes never enter this repo.
  sops.secrets."work/gitlab-token" = { };
  services.second-brain = {
    enable = true;
    dir = "${config.home.homeDirectory}/Projects/${configVars.username}/second_brain_obsidian";
    # Merge-request board, read from GitLab with my own token.
    gitlab = {
      enable = true;
      hostFile = config.sops.secrets."work/git-server".path;
      tokenFile = config.sops.secrets."work/gitlab-token".path;
    };
    # launchd agents don't get the shell's CA bundle, and the GitLab calls need
    # it behind the work network's TLS inspection.
    environment.SSL_CERT_FILE = "/etc/ssl/certs/ca-certificates.crt";
    # What people ask of me in Slack, from the cache slk already keeps.
    slack.selfHandles = configVars.work.slack.selfHandles or [ ];
    # Count the Slack triage's own model calls in the token ledger.
    usage.logs.slack-triage = "${config.xdg.stateHome}/slack-triage/usage.jsonl";
  };

  # Claude triages what slk sees: LEDs for anything worth seeing, and alerts
  # (phone via ntfy, read aloud in the office) through feanor's n8n. slk itself
  # is kept running by services.slk-watcher.background (darwin config).
  # Alerts are only read aloud in working hours and outside time off,
  # interviews and 1:1s (from the calendar).
  sops.secrets."homelab/n8n/slack-alerts/webhook-token" = { };
  services.slack-triage = {
    enable = true;
    # launchd agents don't get the shell's CA bundle, and Claude Code needs it
    # behind the work network's TLS inspection.
    environment.NODE_EXTRA_CA_CERTS = "/etc/ssl/certs/ca-certificates.crt";
    ownerName = "Tom";
    selfHandles = configVars.work.slack.selfHandles or [ ];
    selfIds = configVars.work.slack.selfIds or { };
    webhookUrl = "https://${configVars.networking.subdomains.n8n}.${configVars.homeDomain}/webhook/slack-alert";
    webhookTokenFile = config.sops.secrets."homelab/n8n/slack-alerts/webhook-token".path;
    # Each calendar reading is a model call that takes in the whole day's
    # events, so read hourly (default 30). A meeting booked less than an hour
    # ahead can be missed.
    speech.calendar.refreshMinutes = 60;
    # Read the schedule from the macOS calendar store with fixed rules instead
    # of a model call. Only the work calendar, not the personal ones in the
    # same store. Its title comes from nix-secrets
    # (work.calendar.titles, a list of strings); unset reads every calendar.
    speech.calendar.source = "local";
    speech.calendar.local.calendars = configVars.work.calendar.titles or [ ];
  };

  programs.claude-code.package = pkgs.bleeding.claude-code;

  programs.git.settings.user.email = lib.mkForce configVars.email.work;
  programs.jujutsu.settings.user.email = lib.mkForce configVars.email.work;

  home.sessionVariables = {
    TERM = lib.mkForce "xterm-256color";
    TERMINAL = lib.mkForce "";
    GPG_TTY = "${"$"}(tty)";
    # Secrets defined in secrets flake file
    GITLAB_WORKFLOW_INSTANCE_URL = "https://$(cat ${config.sops.secrets."work/git-server".path})";
    GITLAB_WORKFLOW_TOKEN = "$(cat ${config.sops.secrets."work/git-server-key".path})";
    GITLAB_API_URL = "https://$(cat ${config.sops.secrets."work/git-server".path})/api/v4";
    GITLAB_PERSONAL_ACCESS_TOKEN = "$(cat ${config.sops.secrets."work/git-server-key".path})";
    TELEPORT_LOGIN = "$(cat ${config.sops.secrets."work/brand2-username".path})";
    TELEPORT_PROXY = "teleport.$(cat ${config.sops.secrets."work/brand2-url".path}):443";
    TELEPORT_USER = "$(cat ${config.sops.secrets."work/brand2-username".path})";
    DATABRICKS_HOST = "$(cat ${config.sops.secrets."work/databricks-host".path})";
    DATABRICKS_TOKEN = "$(cat ${config.sops.secrets."work/databricks-token".path})";
    DATABRICKS_SQL_WAREHOUSE_ID = "$(cat ${
      config.sops.secrets."work/databricks-sql-warehouse-id".path
    })";
  };

  # Login-shell setup: previously a hand-maintained ~/.zprofile.
  # brew shellenv exports PATH/MANPATH/INFOPATH/HOMEBREW_* for the Apple Silicon prefix.
  programs.zsh.profileExtra = ''
    eval "$(${osConfig.homebrew.prefix}/bin/brew shellenv)"
    export PATH="$HOME/.zpm/bin:$PATH"
  '';

  programs.zsh.initContent = ''
    # Setting this alias here because the HM way doesn't work with the secret lookup
    alias fub="$(cat ${config.sops.secrets."work/shell-tools-aliases/alias1".path})"
  '';

  # Regenerate ~/.zcompdump in the background so interactive shells can always
  # use `compinit -C` (~40ms) instead of running a full security-checked compinit
  # (~2.6s). Fires at login and daily at 06:00; if missed, runs on next wake.
  launchd.agents.zsh-compinit-refresh = {
    enable = true;
    config = {
      ProgramArguments = [
        "${pkgs.zsh}/bin/zsh"
        "-i"
        "-c"
        "autoload -Uz compinit && compinit"
      ];
      RunAtLoad = true;
      StartCalendarInterval = [
        {
          Hour = 6;
          Minute = 0;
        }
      ];
      StandardOutPath = "/tmp/zsh-compinit-refresh.log";
      StandardErrorPath = "/tmp/zsh-compinit-refresh.log";
    };
  };

  # After each `darwin-rebuild switch`, force the launchd agent to re-run so any
  # newly-installed tools' completions land in ~/.zcompdump immediately rather
  # than waiting for next login or 06:00. Soft-fails if there's no GUI session
  # (e.g. a headless rebuild) — the daily timer will catch up.
  home.activation.refreshZcompdump = lib.hm.dag.entryAfter [ "setupLaunchAgents" ] ''
    /bin/launchctl kickstart -k "gui/$UID/org.nix-community.home.zsh-compinit-refresh" 2>/dev/null || true
  '';

  home.stateVersion = "26.05";
  home.username = configVars.username;
  home.homeDirectory = lib.mkForce "/Users/${configVars.username}";
}

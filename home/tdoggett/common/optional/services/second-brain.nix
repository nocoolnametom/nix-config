###############################################################################
#
#  Second brain - a work notebook that scripts keep current
#
#  A folder of markdown notes with YAML frontmatter (`dir`), readable by
#  Obsidian or any editor, and by any agent: nothing in it is tied to one
#  assistant. The `brain` command (pkgs/second-brain) does all the upkeep and
#  never calls a language model.
#
#  What each command does is not repeated here, because a list kept by hand
#  goes stale. It is written once, in the COMMANDS and VIEWS tables of
#  pkgs/second-brain/second_brain.py, and everything else is printed from
#  them: `brain guide`, `brain --help`, the generated section of the vault's
#  AGENTS.md, and the agent skill below. A command missing from the table
#  stops `brain` from starting, and the tests fail on a view that is written
#  but not listed.
#
#  Agents
#
#  With `claudeSkill` (the default) the guide is also shipped as a Claude
#  Code skill, built by running `brain guide --skill` at build time, so an
#  agent in any folder on this machine knows which command answers which
#  question without reading the vault. It goes out the same way as the
#  daily-timeline hook: a small plugin through programs.claude-code.plugins.
#  Other agents can read the same text from <dir>/AGENTS.md.
#
#  Requests
#
#  `brain asks` reads what people asked of the owner in Slack (direct
#  messages and mentions) from the cache the Slack client slk already keeps
#  on this machine (`slack.db`), opened read-only. No Slack token and no
#  model. `slack.selfHandles` says who the owner is there.
#
#  Where the tokens go
#
#  Only one step needs a model: copying changed Jira issues into
#  <dir>/inbox/jira/ through a connector, because the connectors are the
#  sanctioned way in and a launchd job cannot use them. That "courier" job
#  makes no decisions; its prompt is in <dir>/inbox/README.md (written by
#  `brain init`), which is also the contract for what a file there may look
#  like. Run it as a scheduled task on the cheapest model. The agent below
#  picks a new file up within seconds (WatchPaths), and on a timer besides.
#
#  The notes hold work data. `dir` may be a git repository of its own, but
#  never this one, and never anything that syncs to a personal service. This
#  module holds only the mechanism: the vault's layout is specified in the
#  vault (SCHEMA.md), and team rules (QA branch, migration paths) in its
#  brain-config.md.
#
#  The vault's own AGENTS.md (also from `brain init`, and the owner's to edit
#  afterwards) tells an agent to run `brain context` before reading anything.
#
###############################################################################
{
  lib,
  config,
  pkgs,
  ...
}:
let
  cfg = config.services.second-brain;
  logFile = "${config.home.homeDirectory}/Library/Logs/second-brain.log";

  # `brain` with this machine's vault and git roots as defaults, so a shell,
  # an agent's shell and the launchd agent all reach the same notebook.
  brain = pkgs.writeShellApplication {
    name = "brain";
    text = ''
      export BRAIN_DIR=''${BRAIN_DIR:-${lib.escapeShellArg cfg.dir}}
      export BRAIN_GIT_ROOTS=''${BRAIN_GIT_ROOTS:-${lib.escapeShellArg (lib.concatStringsSep ":" cfg.gitRoots)}}
      export BRAIN_STALE_DAYS=''${BRAIN_STALE_DAYS:-${toString cfg.staleDays}}
      export BRAIN_TIMELINE_DIR=''${BRAIN_TIMELINE_DIR:-${lib.escapeShellArg cfg.timelineDir}}
      export BRAIN_GITLAB_HOST_FILE=''${BRAIN_GITLAB_HOST_FILE:-${lib.escapeShellArg cfg.gitlab.hostFile}}
      export BRAIN_GITLAB_TOKEN_FILE=''${BRAIN_GITLAB_TOKEN_FILE:-${lib.escapeShellArg cfg.gitlab.tokenFile}}
      export BRAIN_SLACK_DB=''${BRAIN_SLACK_DB:-${lib.escapeShellArg (lib.optionalString cfg.slack.enable cfg.slack.db)}}
      export BRAIN_SLACK_HANDLES=''${BRAIN_SLACK_HANDLES:-${lib.escapeShellArg (lib.concatStringsSep "," cfg.slack.selfHandles)}}
      export BRAIN_CLAUDE_DIR=''${BRAIN_CLAUDE_DIR:-${lib.escapeShellArg cfg.usage.claudeDir}}
      export BRAIN_USAGE_LOGS=''${BRAIN_USAGE_LOGS:-${
        lib.escapeShellArg (
          lib.concatStringsSep ":" (lib.mapAttrsToList (n: v: "${n}=${v}") cfg.usage.logs)
        )
      }}
      exec ${lib.getExe pkgs.second-brain} "$@"
    '';
  };

  # The guide as a Claude Code skill, printed from the code at build time.
  claudePlugin = pkgs.runCommand "second-brain-claude-plugin" { } ''
    install -Dm444 ${
      (pkgs.formats.json { }).generate "plugin.json" {
        name = "second-brain";
        description = "Which `brain` command answers which question about the work notebook.";
      }
    } $out/.claude-plugin/plugin.json
    mkdir -p $out/skills/second-brain
    ${lib.getExe pkgs.second-brain} guide --skill > $out/skills/second-brain/SKILL.md
  '';
in
{
  options.services.second-brain = {
    enable = lib.mkEnableOption "the script-maintained markdown work notebook and its sync agent";

    dir = lib.mkOption {
      type = lib.types.str;
      default = "${config.xdg.dataHome}/second-brain";
      defaultText = lib.literalExpression ''"''${config.xdg.dataHome}/second-brain"'';
      description = ''
        The vault. Put it where the agents that should read it can: a folder
        connected to Claude on this machine, for one. It may be its own git
        repository; not a folder synced to a personal service.
      '';
    };

    gitRoots = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "${config.home.homeDirectory}/Projects" ];
      defaultText = lib.literalExpression ''[ "''${config.home.homeDirectory}/Projects" ]'';
      description = ''
        Folders whose git clones (up to three levels down) the drift report
        reads. Only local refs are read; nothing is fetched.
      '';
    };

    timelineDir = lib.mkOption {
      type = lib.types.str;
      default =
        if config.services.daily-timeline.enable or false then config.services.daily-timeline.dir else "";
      defaultText = lib.literalExpression "config.services.daily-timeline.dir, when that service is enabled";
      description = ''
        Folder the daily-timeline collectors write to (claude/ and wakatime/).
        Each sync turns the last four days into daily notes. Empty: no daily
        notes.
      '';
    };

    staleDays = lib.mkOption {
      type = lib.types.ints.positive;
      default = 7;
      description = "An in-progress ticket with no commit or Jira update for this long is reported.";
    };

    syncMinutes = lib.mkOption {
      type = lib.types.ints.positive;
      default = 30;
      description = ''
        How often to run `brain sync` when nothing arrives in the inbox (new
        commits and edited notes still need the drift report and the index
        refreshed).
      '';
    };

    gitlab = {
      enable = lib.mkEnableOption "mirroring the owner's GitLab merge requests into the vault";
      hostFile = lib.mkOption {
        type = lib.types.str;
        default = "";
        description = "File holding the GitLab host name (or its API URL). Read at run time.";
      };
      tokenFile = lib.mkOption {
        type = lib.types.str;
        default = "";
        description = "File holding a GitLab token that may read the API. Read at run time; it never appears in a process's arguments or in the vault.";
      };
      refreshMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 10;
        description = "How often to refresh the merge-request board.";
      };
    };

    usage = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Keep the token-usage ledger and report up to date on a timer.";
      };
      claudeDir = lib.mkOption {
        type = lib.types.str;
        default = "${config.home.homeDirectory}/.claude/projects";
        defaultText = lib.literalExpression ''"''${config.home.homeDirectory}/.claude/projects"'';
        description = "Where Claude Code keeps its session transcripts.";
      };
      logs = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = { };
        example = lib.literalExpression ''{ slack-triage = "''${config.xdg.stateHome}/slack-triage/usage.jsonl"; }'';
        description = ''
          Usage logs of scheduled jobs to count as well, by label. A log is
          JSON lines, one per model call: `ts`, `call`, and the `usage` and
          `modelUsage` objects from `claude -p --output-format json`.
        '';
      };
      refreshHours = lib.mkOption {
        type = lib.types.ints.positive;
        default = 6;
        description = "How often to re-read the transcripts and logs.";
      };
    };

    slack = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = cfg.slack.selfHandles != [ ];
        defaultText = lib.literalExpression "config.services.second-brain.slack.selfHandles != [ ]";
        description = "Record what people ask of the owner in Slack, as part of every sync.";
      };
      db = lib.mkOption {
        type = lib.types.str;
        default = "${config.xdg.dataHome}/slk/cache.db";
        defaultText = lib.literalExpression ''"''${config.xdg.dataHome}/slk/cache.db"'';
        description = "The slk cache database. Opened read-only; never written.";
      };
      selfHandles = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = ''
          The owner's Slack user names. Messages from them are never asks, and
          a mention of them is what makes a channel message one.
        '';
      };
    };

    claudeSkill = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Ship `brain guide` as a Claude Code skill (programs.claude-code.plugins),
        so agents on this machine know the commands without reading the vault.
      '';
    };

    environment = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "Extra environment variables for the launchd agent.";
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ brain ];

    programs.claude-code.plugins = lib.mkIf cfg.claudeSkill {
      second-brain = claudePlugin;
    };

    launchd.agents.second-brain-sync = {
      enable = true;
      config = {
        ProgramArguments = [
          (lib.getExe brain)
          "sync"
        ];
        EnvironmentVariables = cfg.environment;
        StartInterval = cfg.syncMinutes * 60;
        # `brain sync` creates this folder on its first run (RunAtLoad).
        WatchPaths = [ "${cfg.dir}/inbox/jira" ];
        RunAtLoad = true;
        StandardOutPath = logFile;
        StandardErrorPath = logFile;
      };
    };

    launchd.agents.second-brain-mrs = lib.mkIf cfg.gitlab.enable {
      enable = true;
      config = {
        ProgramArguments = [
          (lib.getExe brain)
          "mrs"
        ];
        EnvironmentVariables = cfg.environment;
        StartInterval = cfg.gitlab.refreshMinutes * 60;
        RunAtLoad = true;
        StandardOutPath = logFile;
        StandardErrorPath = logFile;
      };
    };

    launchd.agents.second-brain-usage = lib.mkIf cfg.usage.enable {
      enable = true;
      config = {
        ProgramArguments = [
          (lib.getExe brain)
          "usage"
        ];
        EnvironmentVariables = cfg.environment;
        StartInterval = cfg.usage.refreshHours * 3600;
        RunAtLoad = true;
        StandardOutPath = logFile;
        StandardErrorPath = logFile;
      };
    };
  };
}

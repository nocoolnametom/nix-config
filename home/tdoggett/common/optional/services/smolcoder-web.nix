# smolcoder persistent web UI service
#
# Listens on 127.0.0.1 only; access from other machines via SSH tunnel:
#   ssh -N -L <port>:127.0.0.1:<port> barliman
# The auth URL (with ?k= token) changes every restart; retrieve it with:
#   smolcoder-url
#
# smolcoder speaks only the Ollama and LM Studio APIs and sends no API key,
# so it can't use Lemonade directly (every request needs the key). A host
# points it at an Ollama-compatible endpoint that needs none, such as Olla's
# Lemonade route (see barliman.nix).
{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.services.smolcoder-web;
in
{
  options.services.smolcoder-web = {
    ollamaHost = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "http://127.0.0.1:40114/olla/lemonade";
      description = ''
        Base URL of the Ollama-compatible server smolcoder uses (it calls
        <url>/api/tags, /api/chat, ...), passed as OLLAMA_HOST. Null leaves
        smolcoder to find a local Ollama or LM Studio on its own.
      '';
    };
    model = lib.mkOption {
      type = lib.types.str;
      default = "qwen3-coder:30b-a3b";
      description = "Model to start with, by (partial) name as the server lists it.";
    };
    contextWindow = lib.mkOption {
      type = lib.types.ints.positive;
      default = 32768;
      description = ''
        Context window smolcoder assumes (--ctx). With an Ollama server it is
        also sent as num_ctx, so match what the server serves the model with.
      '';
    };
  };

  config = {
    systemd.user.services.smolcoder-web = {
      Unit = {
        Description = "smolcoder web UI (local LLM coding agent)";
        After = [ "default.target" ];
      };
      Service = {
        ExecStart = "${pkgs.smolcoder}/bin/smolcoder --web ${toString configVars.networking.ports.tcp.smolcoder} --model ${cfg.model} --ctx ${toString cfg.contextWindow} --mode edit";
        Environment = lib.optional (cfg.ollamaHost != null) "OLLAMA_HOST=${cfg.ollamaHost}";
        WorkingDirectory = "%h";
        Restart = "on-failure";
        RestartSec = "10s";
      };
      Install = {
        WantedBy = [ "default.target" ];
      };
    };

    # Quick alias to find the current URL+auth-token from the service journal
    home.shellAliases.smolcoder-url = "journalctl --user -u smolcoder-web --no-pager | grep 'smolcoder web UI' | tail -1 | grep -oP 'http://\\S+'";
  };
}

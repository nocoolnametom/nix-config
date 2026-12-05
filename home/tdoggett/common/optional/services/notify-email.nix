# `notify-email "<subject>"`: email the body on stdin to the owner
# (configVars.email.user) through the homelab SMTP provider, the same one
# Mealie and Paperless use.
#
# Hermes's own email platform can't use this provider: it logs in with
# EMAIL_ADDRESS and sends as it too, and the provider's login is a plain
# username, not an address. This logs in with the username and sends as
# noreply+<sender>@<sendingDomain>, like Mealie. Agents run it from a shell
# (e.g. a Hermes cron job that emails once something it watches happens).
#
# Secrets (nix-secrets, read at send time): homelab/smtp/{host,port,username,
# password,sendingDomain}. The port is an implicit-TLS one (465).
{
  config,
  configVars,
  lib,
  pkgs,
  ...
}:
let
  smtp = lib.genAttrs [ "host" "port" "username" "password" "sendingDomain" ] (
    key: config.sops.secrets."homelab/smtp/${key}".path
  );
  notifyEmail = pkgs.writeShellApplication {
    name = "notify-email";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.msmtp
    ];
    text = ''
      if [ $# -lt 1 ] || [ -z "$1" ]; then
        echo "usage: notify-email <subject> [sender] < body" >&2
        exit 2
      fi
      subject=$(printf '%s' "$1" | tr '\r\n' '  ') # one header line, nothing injected
      sender=''${2:-hermes}
      case $sender in *[!A-Za-z0-9._-]*) echo "notify-email: bad sender name" >&2; exit 2 ;; esac
      to=${lib.escapeShellArg configVars.email.user}
      from="noreply+$sender@$(cat ${smtp.sendingDomain})"
      body=$(cat)
      {
        printf 'From: %s\nTo: %s\nSubject: %s\nDate: %s\nContent-Type: text/plain; charset=utf-8\n\n' \
          "$from" "$to" "$subject" "$(date -R)"
        printf '%s\n' "$body"
      } | msmtp \
        --host="$(cat ${smtp.host})" --port="$(cat ${smtp.port})" \
        --tls=on --tls-starttls=off --auth=on \
        --user="$(cat ${smtp.username})" --passwordeval="cat ${smtp.password}" \
        --from="$from" -- "$to"
      echo "notify-email: sent \"$subject\""
    '';
  };
in
{
  sops.secrets = lib.genAttrs (map (key: "homelab/smtp/${key}") (builtins.attrNames smtp)) (_: { });
  home.packages = [ notifyEmail ];
}

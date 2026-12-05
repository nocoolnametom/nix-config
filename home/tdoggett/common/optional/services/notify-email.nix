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
  notifyEmail = import ./notify-email-script.nix {
    inherit pkgs lib smtp;
    to = configVars.email.user;
  };
in
{
  sops.secrets = lib.genAttrs (map (key: "homelab/smtp/${key}") (builtins.attrNames smtp)) (_: { });
  home.packages = [ notifyEmail ];
}

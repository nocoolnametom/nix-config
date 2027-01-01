# The "mail" Hermes profile (its SOUL is souls/mail.md in private-ai-sources).
# Shared values come from ../default.nix as the `hermes` module argument.
{
  pkgs,
  lib,
  config,
  configVars,
  osConfig,
  inputs,
  hermes,
  ...
}:
let
  inherit (hermes)
    mailTopic
    mailEnabled
    mailToolsets
    lemonadeUrl
    hostPrimaryLLMs
    ;
in
{
  services.hermes-agent = {
    # The "mail" profile (mailEnabled): Tom's Proton inbox, through Proton
    # Mail Bridge on this host (proton-bridge.nix) and the proton-mail-mcp
    # stdio server. Questions about the inbox, triage toward inbox zero, and
    # cron watchers that post to its ntfy topic. Only mailToolsets, on every
    # platform, cron included; Nix-owned like the ring's. Its .env is
    # hermes-mail.env (profileEnvTemplates.mail on hosts/barliman).
    #
    # Organize and draft only: whatever a message says, the profile can't
    # send, reply, forward or permanently delete anything, nor write
    # attachments to disk (the tools are excluded below; the server's own
    # RESTRICT_OUTBOUND_TO_SELF backs that up). Moving to Trash stays, which
    # Proton keeps for 30 days.
    #
    # Use it with `hermes -p mail` (the CLI wrapper on this host), the
    # dashboard's profile switcher, or by replying on the mail ntfy topic.
    hermesHomeFiles."profiles/mail/config.yaml" = lib.mkIf mailEnabled (
      (pkgs.formats.yaml { }).generate "hermes-mail-config.yaml" {
        providers.lemonade-local = {
          api = lemonadeUrl;
          key_env = "LEMONADE_API_KEY";
        };
        model = {
          provider = "lemonade-local";
          default = hostPrimaryLLMs.hermesFast;
        };
        approvals = {
          mode = "manual";
          unattended_mode = "deny";
          cron_mode = "deny";
          single_query_mode = "deny";
        };
        agent.reasoning_effort = "medium";
        mcp_servers.protonmail = {
          command = lib.getExe pkgs.proton-mail-mcp;
          env = {
            # ${"$"}{...} expand from this profile's .env when the server starts
            PROTONMAIL_USERNAME = "${"$"}{PROTON_BRIDGE_USERNAME}";
            PROTONMAIL_PASSWORD = "${"$"}{PROTON_BRIDGE_PASSWORD}";
            # Bridge's certificate is issued for 127.0.0.1, not localhost
            IMAP_HOST = "127.0.0.1";
            PROTONMAIL_HOST = "127.0.0.1";
            NODE_EXTRA_CA_CERTS =
              osConfig.services.proton-bridge.certFile or "/var/lib/proton-bridge/export/cert.pem";
            RESTRICT_OUTBOUND_TO_SELF = "true";
          };
          tools.exclude = [
            "send_email"
            "reply_email"
            "reply_all_email"
            "forward_email"
            "send_draft"
            "delete_message"
            "delete_thread"
            "bulk_delete"
            "delete_folder"
            "rename_folder"
            "empty_folder"
            "download_attachment"
          ];
        };
        platform_toolsets = {
          cli = mailToolsets;
          ntfy = mailToolsets;
          cron = mailToolsets;
        };
        # Token from NTFY_TOKEN in the profile's .env
        platforms.ntfy = {
          enabled = true;
          extra = {
            server = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
            topic = mailTopic;
            publish_topic = mailTopic;
            markdown = true;
          };
        };
      }
    );

    hermesHomeFiles."profiles/mail/profile.yaml" = lib.mkIf mailEnabled (
      (pkgs.formats.yaml { }).generate "hermes-mail-profile.yaml" {
        display_name = "Molly the Mail Sorter"; # only a label: everything else uses "mail"
        description = "The owner's inbox assistant, for chat. Has no shell, files or board: never assign it a card.";
        description_auto = false;
      }
    );

    hermesHomeFiles."profiles/mail/SOUL.md" = lib.mkIf mailEnabled (
      builtins.replaceStrings [ "@mailTopic@" ] [ mailTopic ] (
        builtins.readFile inputs.private-ai-sources.souls.mail
      )
    );
  };
}

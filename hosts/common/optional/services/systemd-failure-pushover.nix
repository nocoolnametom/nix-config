{
  lib,
  config,
  configVars,
  ...
}:
let
  # The switch: reports start once nix-secrets names the topic.
  topic = configVars.ntfy.topics.service-failures or null;
  reporter = "failure-reporter";
in
{
  # Reports for Hermes to look into (hermes-failure-reports.nix on barliman
  # reads them; ntfy-sh.nix makes the account, which can only write).
  services.systemd-failure-alert.report = lib.mkIf (topic != null) {
    enable = lib.mkDefault true;
    url = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
    inherit topic;
    user = reporter;
    passwordFile = config.sops.secrets."homelab/ntfy/service-users/${reporter}".path;
  };
  sops.secrets."homelab/ntfy/service-users/${reporter}" = lib.mkIf (topic != null) { };

  services.systemd-failure-alert.enable = lib.mkDefault true;
  services.systemd-failure-alert.pushover.enable = lib.mkDefault true;
  services.systemd-failure-alert.pushover.priority = lib.mkDefault 1;
  sops.secrets."pushover/user_key" = { };
  sops.secrets."pushover/api_token" = { };
  services.systemd-failure-alert.pushover.userKeyFile = config.sops.secrets."pushover/user_key".path;
  services.systemd-failure-alert.pushover.apiTokenFile =
    config.sops.secrets."pushover/api_token".path;
}

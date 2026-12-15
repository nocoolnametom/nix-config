###############################################################################
#
#  Pebble Index 01 ring -> Hermes, through the relay in
#  modules/nixos/pebble-index-hermes-relay.nix. Import it on the host that
#  runs Hermes: the relay forwards to the Hermes webhook listener on
#  loopback.
#
#  Public path: bombadil -> estel Caddy, which sends webhook paths on the
#  Hermes API hostname to this relay (hosts/estel/caddy.nix). In the Index
#  app: Webhook URL
#  https://<subdomains.hermes>.<domain>/p/ring/webhooks/index01 (the index01
#  route runs in Hermes's "ring" profile, home/tdoggett/common/optional/hermes/profiles/ring.nix),
#  "Sign requests" on with the value of the sops key below as the signing
#  secret, body sent as form fields (the relay does not read the app's JSON
#  mode), transcription only.
#
#  sops keys:
#    homelab/hermes/webhook/index01-secret   ring signing secret, which is also
#                                            the Hermes index01 route's secret
#                                            (at least 32 bytes, as the app asks)
#
###############################################################################
{
  config,
  configVars,
  ...
}:
{
  sops.secrets."homelab/hermes/webhook/index01-secret" = { };
  sops.templates."pebble-index-hermes-relay.env".content = ''
    WEBHOOK_SECRET_INDEX01=${config.sops.placeholder."homelab/hermes/webhook/index01-secret"}
  '';

  services.pebble-index-hermes-relay = {
    enable = true;
    port = configVars.networking.ports.tcp.pebble-index-relay;
    # estel's Caddy reaches it over the LAN
    openFirewall = true;
    hermesWebhookRoot = "http://127.0.0.1:${toString configVars.networking.ports.tcp.hermesgateway}";
    environmentFile = config.sops.templates."pebble-index-hermes-relay.env".path;
  };
}

{
  services.hermes-agent.environment.cardStaleTimeout = "1200";
  services.hermes-agent.environment.local_stream_stale_timeout = "1200";
  systemd.services.hermes-board-watch.serviceConfig.Environment = [ "IDLE_LIMIT=1200" ];
}

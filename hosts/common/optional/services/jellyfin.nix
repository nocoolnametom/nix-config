{
  lib,
  config,
  pkgs,
  ...
}:
let
  # Before Jellyfin stops, pop a message up in every session active in the
  # last 15 minutes, saying why and roughly how long it will be gone. Runs as
  # the unit's ExecStop, so on every stop of a running Jellyfin: `systemctl
  # stop`/`restart`, a deploy that restarts it, and shutdown or reboot. Not
  # when Jellyfin crashes or is killed (nothing is left to send through).
  #
  # The reason comes from systemd's job queue: a queued reboot/poweroff
  # target means the machine is going down; a running switch-to-configuration
  # means a deploy (comin or nixos-rebuild); otherwise Jellyfin's own job is
  # `restart` or `stop`.
  #
  # Auth: a Jellyfin API key (Dashboard > API Keys) in the sops secret
  # homelab/jellyfin/nix-rebuild-notifier-api-key. Bounded to ~10s, well
  # inside the stop timeout; failures are logged and never block the stop.
  shutdownNotice = pkgs.writeShellApplication {
    name = "jellyfin-shutdown-notice";
    runtimeInputs = with pkgs; [
      coreutils
      curl
      gawk
      jq
      procps
      config.systemd.package
    ];
    text = ''
      jobs=$(systemctl list-jobs --no-legend 2>/dev/null || true)
      queued() { awk -v u="$1" '$2 == u { found = 1 } END { exit !found }' <<< "$jobs"; }

      if queued reboot.target || queued kexec.target || queued soft-reboot.target; then
        text="The server is rebooting. Jellyfin should be back in a few minutes."
      elif queued poweroff.target || queued halt.target; then
        text="The server is shutting down. Jellyfin will be back once it is powered on again."
      elif pgrep -f '/bin/switch-to-configuration' >/dev/null; then
        text="Jellyfin is restarting to apply an update. It should be back in about a minute."
      elif [ "$(awk '$2 == "jellyfin.service" { print $3 }' <<< "$jobs")" = restart ]; then
        text="Jellyfin is restarting. It should be back in a few seconds."
      else
        text="Jellyfin is being stopped for maintenance. It should be back in a few minutes."
      fi
      echo "Shutdown notice: $text"

      key=$(< ${config.sops.secrets."homelab/jellyfin/nix-rebuild-notifier-api-key".path})
      auth="Authorization: MediaBrowser Token=\"$key\""
      base=http://127.0.0.1:8096

      if ! ids=$(curl -fsS --max-time 4 -H "$auth" "$base/Sessions?activeWithinSeconds=900" | jq -r '.[].Id'); then
        echo "Could not list Jellyfin sessions; no notice sent." >&2
        exit 0
      fi
      if [ -z "$ids" ]; then
        echo "No active sessions."
        exit 0
      fi

      payload=$(jq -n --arg t "$text" '{Header: "Jellyfin", Text: $t, TimeoutMs: 60000}')
      sent=0
      for id in $ids; do
        # Sessions whose client cannot show messages just fail; skip them.
        curl -fsS --max-time 2 -X POST -H "$auth" -H "Content-Type: application/json" \
          -d "$payload" "$base/Sessions/$id/Message" >/dev/null && sent=$((sent + 1))
      done
      echo "Notified $sent session(s)."
      # Messages go out over each client's websocket; give them a moment
      # before Jellyfin closes those sockets.
      [ "$sent" -eq 0 ] || sleep 1
    '';
  };
in
{
  # Module and package come from the host's own nixpkgs. Up to 26.05 both were
  # pulled from nixos-unstable to get the 12.x series; 26.11 ships 12.x, so
  # that override is gone. A 12.x database cannot go back to 10.11.

  services.jellyfin.enable = lib.mkDefault true;
  services.jellyfin.openFirewall = lib.mkDefault true;

  # "+": as root and outside the unit's sandbox, which the job-queue and
  # process checks need; `timeout` keeps a hung Jellyfin from stalling the stop.
  systemd.services.jellyfin.serviceConfig.ExecStop =
    "+${pkgs.coreutils}/bin/timeout 10 ${lib.getExe shutdownNotice}";
  sops.secrets."homelab/jellyfin/nix-rebuild-notifier-api-key" = { };

  # NOTE: the NixOS module hardcodes Jellyfin's HTTP port to 8096; it is not an
  # option, so configVars.networking.ports.tcp.jellyfin is only useful to the
  # reverse proxy in front of it.

  # General-audience media group. NOT datadat: that group gates limited-access
  # content, and Jellyfin (which can now index ebooks too) must never be able
  # to list it. `render` and `video` are what let it reach the iGPU.
  users.users.jellyfin.extraGroups = [
    config.users.groups.media.name
    "render"
    "video"
  ];

  # Hardware transcoding via VAAPI / Quick Sync.
  #
  # On the Alder Lake iGPU in the DXP4800 Plus (Pentium Gold 8505) this covers
  # H.264 and HEVC encode+decode. AV1 is decode-only on this generation - an
  # AV1 source transcoding to anything else will still hit the GPU, but
  # transcoding *to* AV1 falls back to CPU and will be miserable.
  hardware.graphics.enable = lib.mkDefault true;
  hardware.graphics.extraPackages = with pkgs; [
    intel-media-driver # iHD - Broadwell and newer
    vpl-gpu-rt # oneVPL runtime, the modern QSV path
    intel-compute-runtime # OpenCL, used for tone mapping
  ];
}

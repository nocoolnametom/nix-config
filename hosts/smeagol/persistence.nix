###############################################################################
#
# System-Level Persistence (User-level is handled in home/<user>/persistence/smeagol.nix
#
###############################################################################

{
  inputs,
  configVars,
  configLib,
  lib,
  ...
}:

{
  imports = [
    inputs.impermanence.nixosModules.impermanence
    (configLib.relativeToRoot "hosts/common/optional/auto-persist-dirs.nix")
  ];

  # this folder is where the files will be stored (don't put it in tmpfs)
  environment.persistence."${configVars.persistFolder}" = {
    enable = lib.mkDefault true;
    hideMounts = true;
    directories = [
      "/etc/NetworkManager/system-connections"
      "/var/db/sudo/lectured"
      "/var/lib/bluetooth"
      "/var/lib/chrony"
      # "/var/lib/cups" # Handling via NixOS options
      # NOT /var/lib/docker or /var/lib/comfyui-docker: both already live on
      # their own btrfs subvolumes of the Insignia array (see
      # hardware-configuration.nix), so they survive a wipe without
      # impermanence. Listing them here was actively harmful - the bind mount
      # this generates overrides the fileSystems entry for the same path
      # entirely, so the subvolumes never mounted at boot and Docker rebuilt
      # its image store on the root filesystem until it filled.
      "/var/lib/comin" # comin deployment state + repo checkout
      # The video API's queue, chain segments and finished videos (DynamicUser),
      # so a reboot mid-batch doesn't lose them.
      {
        directory = "/var/lib/private/comfyui-video-api";
        mode = "0700";
      }
      "/var/lib/nixos"
      "/var/lib/nixpkgs-downgrade-guard" # newest nixpkgs ever activated here
      "/var/lib/systemd/coredump"
    ];
    files = [
      "/etc/machine-id"
      "/etc/machine-info"
      "/etc/nix/id_rsa"
      # "/var/lib/cups/printers.conf" # Handling via NixOS options
      # logrotate.status is NOT bind-mounted: logrotate writes via atomic rename
      # (write temp, rename into place) which fails on a bind-mount target with
      # "Device or resource busy". Losing it on reboot is harmless: logrotate
      # recreates it and may re-rotate a few logs once. (Same fix as feanor.)
      # "/var/lib/logrotate.status"
      {
        file = "/etc/ssh/ssh_host_ed25519_key";
        parentDirectory = {
          mode = "0755";
        };
      }
      {
        file = "/etc/ssh/ssh_host_ed25519_key.pub";
        parentDirectory = {
          mode = "0755";
        };
      }
      {
        file = "/etc/ssh/ssh_host_rsa_key";
        parentDirectory = {
          mode = "0755";
        };
      }
      {
        file = "/etc/ssh/ssh_host_rsa_key.pub";
        parentDirectory = {
          mode = "0755";
        };
      }
    ];
  };
}

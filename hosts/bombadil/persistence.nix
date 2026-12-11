###############################################################################
#
# System-Level Persistence (User-level is handled in home/<user>/persistence/bombadil.nix
#
###############################################################################

{
  inputs,
  configVars,
  config,
  configLib,
  lib,
  ...
}:
let
  wpStateDir = "/var/lib/wordpress/${inputs.nix-secrets.networking.blog.friends.domain}";
in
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
      "/var/backup/mysql"
      "/var/backup/postgresql"
      "/var/cache/nginx/cache/akkoma-media-cache"
      "/var/db/sudo/lectured"
      "/var/lib/acme"
      "/var/lib/akkoma"
      "/var/lib/chrony"
      "/var/lib/fail2ban"
      "/var/lib/fmd"
      "/var/lib/gotosocial"
      "/var/lib/mastodon"
      "/var/lib/mysql"
      "/var/lib/nixos"
      "/var/lib/pleroma"
      "/var/lib/postfix"
      # Previous recipient list, so edits to it are noticed across reboots
      "/var/lib/wordpress-mail-guard"
      "/var/lib/postgresql"
      "/var/lib/redis-mastodon"
      "/var/lib/systemd/coredump"
      "/var/lib/private/ntfy-sh"
      "/var/lib/private/uptime-kuma"
    ]
    # WordPress state is persisted piecemeal, NOT as all of /var/lib/wordpress, so that
    # secret-keys.php lives on the wiped root: the wordpress-init service regenerates it when
    # missing, which rotates the auth keys/salts on every boot (after the 2026-07 compromise the
    # old keys had been readable through SQL injection). The site directory itself is recreated
    # wordpress:nginx 0750 by the module's tmpfiles rule. webp-express (an empty leftover from an
    # uninstalled plugin) is deliberately dropped.
    ++ map (sub: "${wpStateDir}/${sub}") [
      "uploads"
      "fonts"
      "mmr" # writable dir symlinked into wp-content (see wordpress.nix)
      "wpdatatables" # same
    ];
    files = [
      # Lets wordpress-migrate-database notice a WordPress version change across a reboot
      # (it is written in place with `echo >`, so a bind-mounted file is fine here).
      "${wpStateDir}/src-version"
      "/etc/machine-id"
      "/etc/nix/id_rsa"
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

  # /var/lib/private handling is now automatic via auto-persist-dirs.nix
}

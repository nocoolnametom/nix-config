# immurok Bluetooth fingerprint key (modules/nixos/my-immurok.nix): sudo and
# polkit prompts accept a fingerprint, and a touch unlocks the screen.
# Pair the key once with `imk` (or the "immurok" settings app) after switching.
#
# Hosts that wipe root on boot must persist /var/lib/immurok (pairing and key
# material; owner immurok, mode 0700).
{
  services.my-immurok.enable = true;
}

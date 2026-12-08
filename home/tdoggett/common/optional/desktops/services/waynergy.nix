{ lib, configVars, ... }:
{
  services.waynergy = {
    enable = lib.mkDefault true;
    offset = lib.mkDefault 7;
    # The waynergy (Synergy) server is the work Mac.
    host = lib.mkDefault configVars.networking.work.macbookpro.ip;
    port = lib.mkDefault 24801;
  };
}

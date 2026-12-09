{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:

# HAProxy SNI-based router for bombadil
# Routes traffic based on SNI hostname without terminating TLS:
# - Friend domains → bombadil nginx (localhost:8080/8443, with PROXY protocol for client IPs)
# - Homelab domains → estel Caddy (its WireGuard address, ports 80/443)

let
  hostName = config.networking.hostName;
  isBombadil = hostName == configVars.networking.external.bombadil.name;
in
{
  config = lib.mkIf isBombadil {
    services.haproxy = {
      enable = true;
      config = ''
        global
          log /dev/log local0
          log /dev/log local1 notice
          maxconn 4096
          user haproxy
          group haproxy
          # No `daemon`: the nixpkgs unit runs HAProxy in systemd master-worker mode (-Ws),
          # which ignores it and logs a warning on every start/reload.

        defaults
          log     global
          mode    tcp
          option  tcplog
          option  dontlognull
          timeout connect 5000ms
          timeout client  50000ms
          timeout server  50000ms

        # Frontend for HTTP (port 80)
        frontend http_frontend
          bind *:80
          bind :::80 v4v6
          mode tcp
          tcp-request inspect-delay 5s
          tcp-request content accept if HTTP

          # Friend domains - stay on bombadil
          acl is_exmormon_social hdr_end(host) -i exmormon.social
          acl is_exploring_morm hdr_end(host) -i exploringmormonism.com
          acl is_morm_quotes hdr_end(host) -i mormonquotes.com
          acl is_morm_canon hdr_end(host) -i mormoncanon.com
          acl is_jod hdr_end(host) -i journalofdiscourses.com

          # Akkoma/Fediverse subdomains hosted on bombadil nginx (exact matches only)
          # All other *.${configVars.domain} traffic (kavitan, stash, etc.) falls through to homelab
          acl is_nct_bare    hdr(host) -i ${configVars.domain}
          acl is_nct_www     hdr(host) -i www.${configVars.domain}
          acl is_nct_cache   hdr(host) -i cache.${configVars.domain}
          acl is_nct_media   hdr(host) -i media.${configVars.domain}
          acl is_nct_private hdr(host) -i private.${configVars.domain}
          acl is_nct_handle  hdr(host) -i ${configVars.handles.mastodon}.${configVars.domain}

          # Locally-hosted subdomains under homeDomain (exact match)
          acl is_fmd_home     hdr(host) -i ${configVars.networking.subdomains.fmd}.${configVars.homeDomain}
          acl is_devices_home hdr(host) -i devices.${configVars.homeDomain}
          acl is_ntfy_home    hdr(host) -i ${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}
          # Uptime Kuma runs here on the VPS deliberately: a status page hosted at
          # home goes dark exactly when home does. Without this ACL the name fell
          # through to estel, which has no vhost for it (empty 200) - and, worse,
          # estel also answered the ACME http-01 challenge, so bombadil's cert for
          # this name last renewed 2026-01-25 while fmd/devices/push (which do have
          # ACLs) kept renewing fine.
          acl is_status_home  hdr(host) -i ${configVars.networking.subdomains.uptime-kuma}.${configVars.homeDomain}
          # Same Uptime Kuma, under the regular domain (nginx has a vhost for both names)
          acl is_status_nct   hdr(host) -i ${configVars.networking.subdomains.uptime-kuma}.${configVars.domain}

          # Route friend domains to local nginx
          use_backend bombadil_http if is_exmormon_social
          use_backend bombadil_http if is_exploring_morm
          use_backend bombadil_http if is_morm_quotes
          use_backend bombadil_http if is_morm_canon
          use_backend bombadil_http if is_jod
          use_backend bombadil_http if is_nct_bare
          use_backend bombadil_http if is_nct_www
          use_backend bombadil_http if is_nct_cache
          use_backend bombadil_http if is_nct_media
          use_backend bombadil_http if is_nct_private
          use_backend bombadil_http if is_nct_handle
          use_backend bombadil_http if is_fmd_home
          use_backend bombadil_http if is_devices_home
          use_backend bombadil_http if is_ntfy_home
          use_backend bombadil_http if is_status_home
          use_backend bombadil_http if is_status_nct

          # All other traffic goes to homelab (estel)
          default_backend homelab_http

        # Frontend for HTTPS (port 443)
        frontend https_frontend
          bind *:443
          bind :::443 v4v6
          mode tcp
          tcp-request inspect-delay 5s
          tcp-request content accept if { req_ssl_hello_type 1 }

          # Friend domains - stay on bombadil (using SNI)
          acl is_exmormon_social req_ssl_sni -m end exmormon.social
          acl is_exploring_morm req_ssl_sni -m end exploringmormonism.com
          acl is_morm_quotes req_ssl_sni -m end mormonquotes.com
          acl is_morm_canon req_ssl_sni -m end mormoncanon.com
          acl is_jod req_ssl_sni -m end journalofdiscourses.com

          # Akkoma/Fediverse subdomains hosted on bombadil nginx (exact matches only)
          # All other *.${configVars.domain} traffic (kavitan, stash, etc.) falls through to homelab
          acl is_nct_bare    req_ssl_sni -i ${configVars.domain}
          acl is_nct_www     req_ssl_sni -i www.${configVars.domain}
          acl is_nct_cache   req_ssl_sni -i cache.${configVars.domain}
          acl is_nct_media   req_ssl_sni -i media.${configVars.domain}
          acl is_nct_private req_ssl_sni -i private.${configVars.domain}
          acl is_nct_handle  req_ssl_sni -i ${configVars.handles.mastodon}.${configVars.domain}

          # Locally-hosted subdomains under homeDomain (exact match)
          acl is_fmd_home     req_ssl_sni -i ${configVars.networking.subdomains.fmd}.${configVars.homeDomain}
          acl is_devices_home req_ssl_sni -i devices.${configVars.homeDomain}
          acl is_ntfy_home    req_ssl_sni -i ${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}
          # See the matching note in http_frontend above.
          acl is_status_home  req_ssl_sni -i ${configVars.networking.subdomains.uptime-kuma}.${configVars.homeDomain}
          acl is_status_nct   req_ssl_sni -i ${configVars.networking.subdomains.uptime-kuma}.${configVars.domain}

          # Route friend domains to local nginx
          use_backend bombadil_https if is_exmormon_social
          use_backend bombadil_https if is_exploring_morm
          use_backend bombadil_https if is_morm_quotes
          use_backend bombadil_https if is_morm_canon
          use_backend bombadil_https if is_jod
          use_backend bombadil_https if is_nct_bare
          use_backend bombadil_https if is_nct_www
          use_backend bombadil_https if is_nct_cache
          use_backend bombadil_https if is_nct_media
          use_backend bombadil_https if is_nct_private
          use_backend bombadil_https if is_nct_handle
          use_backend bombadil_https if is_fmd_home
          use_backend bombadil_https if is_devices_home
          use_backend bombadil_https if is_ntfy_home
          use_backend bombadil_https if is_status_home
          use_backend bombadil_https if is_status_nct

          # All other traffic goes to homelab (estel)
          default_backend homelab_https

        # Backend: Bombadil nginx (friend domains)
        # send-proxy-v2 prefixes each connection with a PROXY protocol header carrying the real
        # client address; without it nginx sees every visitor as 127.0.0.1, which breaks per-IP
        # rate limits, logs and any IP-based blocking. nginx's 0.0.0.0:8080/8443 listeners require
        # the header (see hosts/bombadil/nginx.nix). check-send-proxy sends it on health checks too.
        backend bombadil_http
          mode tcp
          server bombadil_nginx 127.0.0.1:8080 check send-proxy-v2 check-send-proxy

        backend bombadil_https
          mode tcp
          server bombadil_nginx 127.0.0.1:8443 check send-proxy-v2 check-send-proxy

        # Backend: Homelab via WireGuard (estel Caddy)
        backend homelab_http
          mode tcp
          server estel_caddy ${configVars.networking.wireguard.estel.ip}:80 check

        backend homelab_https
          mode tcp
          server estel_caddy ${configVars.networking.wireguard.estel.ip}:443 check
      '';
    };

    # Ensure haproxy user/group exists
    users.users.haproxy = {
      isSystemUser = true;
      group = "haproxy";
    };
    users.groups.haproxy = { };

    # HAProxy depends on WireGuard being up
    systemd.services.haproxy = {
      # The nixpkgs unit reads /etc/haproxy.cfg indirectly and sets no reloadTriggers, so a
      # config-only change leaves the unit identical and switch-to-configuration never reloads
      # it: the new config only took effect at the next restart. On 2026-12-09 that took every
      # bombadil site down when nginx (restarted) began requiring the PROXY header HAProxy (not
      # reloaded) wasn't sending yet. ExecReload is a hitless USR2 reload.
      reloadTriggers = [ config.environment.etc."haproxy.cfg".source ];
      after = [ "wireguard-wg-homelab.service" ];
      wants = [ "wireguard-wg-homelab.service" ];
    };
  };
}

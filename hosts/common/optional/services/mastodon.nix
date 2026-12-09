{
  pkgs,
  inputs,
  lib,
  config,
  ...
}:
let
  emailDomainsPath = builtins.toString inputs.disposable-email-domains;
  emailDomainBlocklist = "${emailDomainsPath}/disposable_email_blocklist.conf";
in
{

  # For Elasticsearch service we store the password in sops: mastodon/<hostname>/elasticsearch-password
  # Expected username is elasticsearch-mastodon. Only needed when the host runs OpenSearch
  # (hosts/common/optional/services/opensearch.nix); without it Mastodon has no full-text search.
  sops.secrets."elasticsearch-mastodon-password" = lib.mkIf config.services.opensearch.enable {
    key = "mastodon/${config.networking.hostName}/elasticsearch-password";
    owner = config.services.mastodon.user;
    group = config.services.mastodon.group;
    mode = "0600";
  };

  # For Mastodon we store the secret key base, vapid private key, and vapid public key in sops
  sops.secrets."mastodon-vapid-public-key" = {
    key = "mastodon/${config.networking.hostName}/vapid/public";
    owner = config.services.mastodon.user;
    group = config.services.mastodon.group;
    mode = "0600";
  };
  sops.secrets."mastodon-vapid-private-key" = {
    key = "mastodon/${config.networking.hostName}/vapid/private";
    owner = config.services.mastodon.user;
    group = config.services.mastodon.group;
    mode = "0600";
  };
  sops.secrets."mastodon-secret-key-base" = {
    key = "mastodon/${config.networking.hostName}/key-base";
    owner = config.services.mastodon.user;
    group = config.services.mastodon.group;
    mode = "0600";
  };
  sops.secrets."mastodon-otp-secret" = {
    key = "mastodon/${config.networking.hostName}/otp";
    owner = config.services.mastodon.user;
    group = config.services.mastodon.group;
    mode = "0600";
  };

  services.mastodon.enable = lib.mkDefault true;
  services.mastodon.localDomain = lib.mkDefault "example.com"; # Change this to your domain! VERY IMPORTANT!
  services.mastodon.streamingProcesses = lib.mkDefault 1;
  services.mastodon.smtp.fromAddress = lib.mkDefault "noreply@${config.services.mastodon.localDomain}";
  services.mastodon.vapidPublicKeyFile = config.sops.secrets."mastodon-vapid-public-key".path;
  services.mastodon.vapidPrivateKeyFile = config.sops.secrets."mastodon-vapid-private-key".path;
  services.mastodon.secretKeyBaseFile = config.sops.secrets."mastodon-secret-key-base".path;
  services.mastodon.elasticsearch =
    if config.services.opensearch.enable then
      {
        host = lib.mkDefault config.services.opensearch.settings."network.host";
        user = "elasticsearch-mastodon";
        passwordFile = config.sops.secrets."elasticsearch-mastodon-password".path;
      }
    else
      { };
  # Disposable email domains are loaded into Mastodon's database (EmailDomainBlock, the same thing
  # the admin UI's "E-mail domain blocks" page manages) rather than the EMAIL_DOMAIN_DENYLIST env var.
  # The env var stopped working for two reasons:
  #   * The list grew past 128 KiB, and Linux refuses to exec a process with any single environment
  #     string larger than that (MAX_ARG_STRLEN), so every Mastodon unit failed with
  #     "Argument list too long".
  #   * Mastodon expects the value to be pipe-separated (it is pasted into a regex alternation);
  #     the comma-joined value we used never matched any address anyway.
  # Only the difference from the last applied list is sent to tootctl, so domains that upstream
  # drops get unblocked and nightly runs are quick. Type=exec keeps the first, slow import of
  # ~10k domains from holding up nixos-rebuild switch; RemainAfterExit + restartTriggers re-runs
  # it whenever the flake input changes.
  systemd.services.mastodon-email-domain-blocks =
    let
      mastodonTootctl =
        lib.findFirst (package: (package.name or "") == "mastodon-tootctl")
          (throw "mastodon-tootctl wrapper not found in environment.systemPackages")
          config.environment.systemPackages;
      appliedListPath = "/var/lib/mastodon/email-domain-blocklist.applied";
    in
    lib.mkIf config.services.mastodon.enable {
      description = "Sync disposable email domain blocks into Mastodon";
      after = [ "mastodon-web.service" ];
      wants = [ "mastodon-web.service" ];
      wantedBy = [ "mastodon.target" ];
      restartTriggers = [ emailDomainBlocklist ];
      serviceConfig = {
        Type = "exec";
        RemainAfterExit = true;
        User = config.services.mastodon.user;
        Group = config.services.mastodon.group;
      };
      script = ''
        set -euo pipefail
        desiredList=$(mktemp)
        appliedList=$(mktemp)
        trap 'rm -f "$desiredList" "$appliedList"' EXIT

        grep -v -e '^#' -e '^[[:space:]]*$' ${emailDomainBlocklist} | sort -u > "$desiredList"
        if [ -f ${appliedListPath} ]; then
          sort -u ${appliedListPath} > "$appliedList"
        fi

        # xargs splits long lists into several tootctl runs, keeping each command line small
        comm -23 "$appliedList" "$desiredList" | xargs -r ${mastodonTootctl}/bin/mastodon-tootctl email-domain-blocks remove
        comm -13 "$appliedList" "$desiredList" | xargs -r ${mastodonTootctl}/bin/mastodon-tootctl email-domain-blocks add

        cp "$desiredList" ${appliedListPath}
      '';
    };

  # If PostgreSql backup is enabled, make sure to backup the Mastodon database (expected name is `mastodon`)
  services.postgresqlBackup.databases = [ config.services.mastodon.database.name ];

  # services.nginx.virtualHosts.${config.services.mastodon.localDomain}.serverAliases = [ "www.${config.services.mastodon.localDomain}" ];
  # Below is the reconstructed Nginx config usually created by the mastodon service, but I can't figure out how to only enable
  # http3 and quic here like I'm enabling the serverAliases just above, so I'm copying the entire thing. Ends with comment "ENDS HERE"
  services.mastodon.configureNginx = false; # We're configuring it manually below
  services.nginx.virtualHosts.${config.services.mastodon.localDomain} = {
    serverAliases = [ "www.${config.services.mastodon.localDomain}" ];
    http2 = true;
    http3 = true;
    http3_hq = true;
    quic = true;
    reuseport = true;
    root = "${config.services.mastodon.package}/public/";
    forceSSL = true;
    enableACME = true;
    extraConfig = ''
      gzip_static on;
    '';
    locations."/system/".alias = "/var/lib/mastodon/public-system/";
    locations."/packs/" = {
      tryFiles = "$uri =404";
      extraConfig = ''
        # Cache assets for 1 year
        expires 1y;
        add_header Cache-Control "public, immutable";
      '';
    };
    locations."/".tryFiles = "$uri @proxy";
    locations."@proxy" = {
      proxyPass = (
        if config.services.mastodon.enableUnixSocket then
          "http://unix:/run/mastodon-web/web.socket"
        else
          "http://127.0.0.1:${toString (config.services.mastodon.webPort)}"
      );
      proxyWebsockets = true;
      extraConfig = ''
        # Apply rate limiting only to dynamic content
        limit_req zone=req_limit_per_ip burst=20 nodelay;
        limit_conn conn_limit_per_ip 10;
      '';
    };
    locations."/api/v1/streaming/" = {
      proxyPass = "http://mastodon-streaming";
      proxyWebsockets = true;
      extraConfig = ''
        # Apply rate limiting to API endpoints
        limit_req zone=req_limit_per_ip burst=20 nodelay;
        limit_conn conn_limit_per_ip 10;
      '';
    };
  };
  services.nginx.upstreams.mastodon-streaming.extraConfig = ''
    least_conn;
  '';
  services.nginx.upstreams.mastodon-streaming.servers = builtins.listToAttrs (
    map (i: {
      name = "unix:/run/mastodon-streaming/streaming-${toString i}.socket";
      value = { };
    }) (lib.range 1 config.services.mastodon.streamingProcesses)
  );
  users.groups.${config.services.mastodon.group}.members = [ config.services.nginx.user ];
  # ENDS HERE

  # Reddit Feed Webhook
  # IFTTT stores the API key itself so it's not present here!
  systemd.services.reddit-feed-webhook =
    let
      redeployScript = pkgs.writeShellScript "redeploy.sh" ''
        ACCESS_TOKEN=$HOOK_token
        POST_URL=${"$"}{HOOK_url/?utm_source=ifttt/}

        if [[ $HOOK_content != https://*.jpg && $HOOK_content != https://*.jpeg && $HOOK_content != https://*.png && $HOOK_content != https://*.bmp && $HOOK_content != https://*.mp4 ]]; then
          ${pkgs.curl}bin/curl -v -F spoiler_text="$HOOK_title" -F status="$HOOK_content $POST_URL" -F sensitive="0" https://${config.services.mastodon.localDomain}/api/v1/statuses?access_token=$ACCESS_TOKEN
          exit 0
        fi

        # Get image
        extension="${"$"}{HOOK_content##*.}"
        tmpfile=$(mktemp /tmp/mastodon-reddit-feedXXXXXXXXXXXX).$extension

        ${pkgs.curl}/bin/curl --silent --output "$tmpfile" $HOOK_content

          MEDIA_ID=$(${pkgs.curl}/bin/curl -v -F file=@$tmpfile https://${config.services.mastodon.localDomain}/api/v2/media?access_token=$ACCESS_TOKEN | ${pkgs.jq}/bin/jq '.id' | sed 's/"//g')
        rm "$tmpfile"
        sleep 5

        ${pkgs.curl}/bin/curl --silent -v -F spoiler_text="$HOOK_title" -F status="$POST_URL" -F sensitive="0" -F media_ids[]=$MEDIA_ID https://${config.services.mastodon.localDomain}/api/v1/statuses?access_token=$ACCESS_TOKEN
      '';
      confFile = pkgs.writeText "webhookConf.json" ''
        [
          {
            "id": "mastodon-reddit-hook",
            "execute-command": "${redeployScript}",
            "parse-parameters-as-json": [
              { "source": "payload", "name": "title" },
              { "source": "payload", "name": "content" },
              { "source": "payload", "name": "url" }
            ],
            "pass-environment-to-command": [
              { "source": "payload", "name": "title" },
              { "source": "payload", "name": "content" },
              { "source": "payload", "name": "url" },
              { "source": "payload", "name": "token" },
            ]
          }
        ]
      '';
    in
    {
      enable = true;
      after = [ "network.target" ];
      wantedBy = [ "multi-user.target" ];
      path = with pkgs; [
        webhook
        curl
        jq
      ];
      serviceConfig.ExecStart = "${pkgs.webhook}/bin/webhook -hooks ${confFile} -verbose";
    };
  systemd.services.restart-reddit-feed-webhook = {
    enable = true;
    after = [ "network.target" ];
    wantedBy = [ "multi-user.target" ];
    script = "systemctl restart reddit-feed-webhook";
    serviceConfig.Type = "oneshot";
  };
  systemd.timers.restart-reddit-feed-webhook = {
    enable = true;
    after = [ "network.target" ];
    wantedBy = [
      "timers.target"
      "multi-user.target"
    ];
    timerConfig.Unit = "restart-reddit-feed-webhook.service";
    timerConfig.OnCalendar = "Mon *-*-1..7 4:00:00"; # First Monday of the month at 4am
  };
  services.nginx.virtualHosts."reddit-feed.${config.services.mastodon.localDomain}" = {
    enableACME = true;
    forceSSL = true;
    http2 = true;
    locations."/".proxyPass = "http://127.0.0.1:9000";
  };
}

###############################################################################
#
#  Slack alerts -> ntfy + Hubitat speaker
#
#  The delivery half of the Slack triage. The triage (on the work Mac:
#  slk -> slack-watch -> Claude) keeps only what needs the owner and POSTs
#  each kept item, one JSON object per request, to
#  https://<n8n>/webhook/slack-alert:
#
#    {
#      "title":    "Raj needs your PR review before 3pm",      required
#      "body":     "DM from Raj: payment-retry PR, wants ...",  optional
#      "link":     "https://<workspace>.slack.com/archives/...", optional
#      "priority": "urgent" | "high" | "default" | "low",      optional
#      "speak":    "Raj sent you a DM. He needs ..."            optional
#    }
#
#  Every item is published to the ntfy topic (phone). An item with `speak`
#  is also read aloud on the Hubitat speaker, but only inside the speaking
#  window (days and hours, local time). Outside it, the phone notification
#  is the only alert; nothing is queued for later.
#
#  The speaker command goes through Hubitat's Maker API:
#    GET http://<hub>/apps/api/<app id>/devices/<deviceId>/speak/<text>,<volume>
#  Maker API separates arguments with commas and the path with slashes, so
#  both are replaced in the spoken text (a comma becomes a semicolon, which
#  a speech engine pauses on the same way).
#
#  The webhook only accepts requests with `Authorization: Bearer <token>`;
#  others get 403. It answers as soon as the request arrives, so the sender
#  does not wait for ntfy or the hub.
#
#  sops keys:
#    homelab/n8n/slack-alerts/webhook-token     shared with the sender
#    homelab/ntfy/topics/<topic>/token          ntfy token that can publish to the topic
#    hubitat/maker_api/app_id                   the Maker API instance's app id
#    hubitat/maker_api/access_token             its access token (the speaker
#                                               must be allowed in that instance)
#
###############################################################################

{
  lib,
  config,
  configVars,
  ...
}:
let
  cfg = config.services.n8n.slackAlerts;
  placeholder = config.sops.placeholder;
  ntfyTokenKey = "homelab/ntfy/topics/${cfg.ntfy.topic}/token";

  credentialIds = {
    webhookToken = "slackAlertsWebhookToken";
    ntfy = "slackAlertsNtfyToken";
    makerApi = "slackAlertsMakerApi";
  };
  credentialRef = id: {
    inherit id;
    name = config.services.n8n.declarative.credentials.${id}.name;
  };

  connect = from: to: {
    ${from}.main = [
      [
        {
          node = to;
          type = "main";
          index = 0;
        }
      ]
    ];
  };
in
{
  options.services.n8n.slackAlerts = {
    ntfy = {
      url = lib.mkOption {
        type = lib.types.str;
        default = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
        defaultText = lib.literalExpression ''"https://''${configVars.networking.subdomains.ntfy}.''${configVars.homeDomain}"'';
        description = "Base URL of the ntfy server.";
      };
      topic = lib.mkOption {
        type = lib.types.str;
        default = configVars.ntfy.topics.important-slacks;
        defaultText = lib.literalExpression "configVars.ntfy.topics.important-slacks";
        description = "Topic the alerts are published to.";
      };
    };

    hubitat = {
      address = lib.mkOption {
        type = lib.types.str;
        default = configVars.networking.subnets.hubitat.ip;
        defaultText = lib.literalExpression "configVars.networking.subnets.hubitat.ip";
        description = "LAN address of the Hubitat hub.";
      };
      deviceId = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        description = ''
          Hubitat id of the speaker (SpeechSynthesis capability, allowed in the
          Maker API instance). Null publishes to ntfy only.
        '';
      };
      volume = lib.mkOption {
        type = lib.types.ints.between 0 100;
        default = 50;
        description = "Volume passed with each `speak` command.";
      };
    };

    speakDays = lib.mkOption {
      type = lib.types.listOf (lib.types.ints.between 1 7);
      default = [
        1
        2
        3
        4
        5
      ];
      description = "Days the speaker is used, 1 = Monday ... 7 = Sunday.";
    };

    speakFrom = lib.mkOption {
      type = lib.types.strMatching "[0-2][0-9]:[0-5][0-9]";
      default = "08:00";
      description = "Start of the daily speaking window (HH:MM, `timeZone`).";
    };

    speakUntil = lib.mkOption {
      type = lib.types.strMatching "[0-2][0-9]:[0-5][0-9]";
      default = "18:00";
      description = "End of the daily speaking window, exclusive (HH:MM, `timeZone`).";
    };

    timeZone = lib.mkOption {
      type = lib.types.str;
      default = config.time.timeZone;
      defaultText = lib.literalExpression "config.time.timeZone";
      description = "IANA time zone the speaking window is in.";
    };
  };

  config = {
    sops.secrets = {
      "homelab/n8n/slack-alerts/webhook-token" = { };
      ${ntfyTokenKey} = { };
      "hubitat/maker_api/app_id" = { };
      "hubitat/maker_api/access_token" = { };
    };

    services.n8n.declarative.credentials = {
      ${credentialIds.webhookToken} = {
        id = credentialIds.webhookToken;
        name = "Slack alerts webhook token (derived from nix-config)";
        type = "httpHeaderAuth";
        data = {
          name = "Authorization";
          value = "Bearer ${placeholder."homelab/n8n/slack-alerts/webhook-token"}";
        };
      };
      ${credentialIds.ntfy} = {
        id = credentialIds.ntfy;
        name = "ntfy Slack alert topic publisher (derived from nix-config)";
        type = "httpHeaderAuth";
        data = {
          name = "Authorization";
          value = "Bearer ${placeholder.${ntfyTokenKey}}";
        };
      };
      ${credentialIds.makerApi} = {
        id = credentialIds.makerApi;
        name = "Hubitat Maker API for Slack alerts (derived from nix-config)";
        type = "httpQueryAuth";
        data = {
          name = "access_token";
          value = placeholder."hubitat/maker_api/access_token";
        };
      };
    };

    services.n8n.declarative.workflows.slack-alerts = {
      id = "slackAlerts00001";
      name = "Slack alerts -> ntfy + speaker (derived from nix-config)";
      nodes = [
        {
          id = "5b0c7d0e-6a43-4c55-9a0f-0d1b2f6b7a11";
          name = "Managed by Nix";
          type = "n8n-nodes-base.stickyNote";
          typeVersion = 1;
          position = [
            (-40)
            (-280)
          ];
          parameters = {
            width = 620;
            height = 220;
            color = 3;
            content = ''
              ## Derived from nix-config
              Generated by `hosts/common/optional/services/n8n/workflows/slack-alerts.nix` and re-imported over itself every time n8n starts (reboots, restarts, and rebuilds that touch n8n). Edits made here are lost then.

              To experiment, duplicate this workflow (the copy is never touched) and unpublish this one first: both cannot listen on `/webhook/slack-alert` at once. To keep a change, put it in the Nix file.
            '';
          };
        }
        {
          id = "8d2f4e61-1c7b-4a8e-b3f5-6e9a0c2d4b12";
          name = "Slack alert webhook";
          type = "n8n-nodes-base.webhook";
          typeVersion = 2;
          position = [
            0
            0
          ];
          webhookId = "2f6c1a9e-7b3d-4e8f-a5c2-9d0b1e3f5a13";
          parameters = {
            httpMethod = "POST";
            path = "slack-alert";
            authentication = "headerAuth";
            responseMode = "onReceived";
            options = { };
          };
          credentials.httpHeaderAuth = credentialRef credentialIds.webhookToken;
        }
        {
          id = "a4e7c2b9-3f1d-4c6a-8e5b-7d9f0a1c3e14";
          name = "Validate alert";
          type = "n8n-nodes-base.code";
          typeVersion = 2;
          position = [
            240
            0
          ];
          # One output item per valid alert; anything without a title stops here.
          parameters.jsCode = ''
            const priorities = { urgent: 5, high: 4, default: 3, low: 2 };
            const days = ${builtins.toJSON cfg.speakDays};
            const from = ${builtins.toJSON cfg.speakFrom};
            const until = ${builtins.toJSON cfg.speakUntil};
            const timeZone = ${builtins.toJSON cfg.timeZone};
            const deviceId = ${builtins.toJSON cfg.hubitat.deviceId};

            const parts = Object.fromEntries(
              new Intl.DateTimeFormat("en-GB", {
                timeZone, weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false,
              }).formatToParts(new Date()).map((p) => [p.type, p.value]),
            );
            const day = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].indexOf(parts.weekday) + 1;
            const now = `''${parts.hour}:''${parts.minute}`;
            const inWindow = days.includes(day) && now >= from && now < until;

            const text = (v, max) => (typeof v === "string" ? v.trim().slice(0, max) : "");
            const out = [];
            for (const item of $input.all()) {
              const a = item.json.body ?? {};
              const title = text(a.title, 200);
              if (!title) continue;
              const speak = text(a.speak, 400)
                .replace(/,/g, ";")
                .replace(/\//g, " ")
                .replace(/\s+/g, " ");
              const link = text(a.link, 1000);
              out.push({
                json: {
                  title,
                  body: text(a.body, 2000) || title,
                  link: /^https:\/\//.test(link) ? link : "",
                  priority: priorities[a.priority] ?? priorities.high,
                  speak,
                  speakNow: Boolean(speak && deviceId && inWindow),
                },
              });
            }
            return out;
          '';
        }
        {
          id = "c9b1e5d3-7a2f-4b8c-9e6d-1f3a5c7e9b15";
          name = "Publish to ntfy";
          type = "n8n-nodes-base.httpRequest";
          typeVersion = 4.2;
          position = [
            480
            (-100)
          ];
          parameters = {
            method = "POST";
            url = cfg.ntfy.url;
            authentication = "genericCredentialType";
            genericAuthType = "httpHeaderAuth";
            sendBody = true;
            specifyBody = "json";
            jsonBody = ''
              ={{ JSON.stringify({
                topic: ${builtins.toJSON cfg.ntfy.topic},
                title: $json.title,
                message: $json.body,
                priority: $json.priority,
                tags: ["speech_balloon"],
                ...($json.link ? { click: $json.link } : {}),
              }) }}
            '';
            options = { };
          };
          credentials.httpHeaderAuth = credentialRef credentialIds.ntfy;
        }
        {
          id = "e2d4f6a8-9b1c-4d3e-8f5a-2b4c6d8e0a16";
          name = "Speak now?";
          type = "n8n-nodes-base.filter";
          typeVersion = 2;
          position = [
            480
            100
          ];
          parameters = {
            conditions = {
              options = {
                caseSensitive = true;
                typeValidation = "strict";
              };
              combinator = "and";
              conditions = [
                {
                  id = "6a8c0e2f-4b6d-4f1a-9c3e-5d7f9b1d3f17";
                  leftValue = "={{ $json.speakNow }}";
                  rightValue = true;
                  operator = {
                    type = "boolean";
                    operation = "true";
                    singleValue = true;
                  };
                }
              ];
            };
            options = { };
          };
        }
        {
          id = "f3e5a7b9-0c2d-4e4f-9a6b-3c5d7e9f1b18";
          name = "Hubitat speak";
          type = "n8n-nodes-base.httpRequest";
          typeVersion = 4.2;
          position = [
            720
            100
          ];
          parameters = {
            method = "GET";
            url = "=http://${cfg.hubitat.address}/apps/api/${placeholder."hubitat/maker_api/app_id"}/devices/${
              toString (if cfg.hubitat.deviceId == null then 0 else cfg.hubitat.deviceId)
            }/speak/{{ encodeURIComponent($json.speak) }},${toString cfg.hubitat.volume}";
            authentication = "genericCredentialType";
            genericAuthType = "httpQueryAuth";
            options = { };
          };
          credentials.httpQueryAuth = credentialRef credentialIds.makerApi;
        }
      ];
      connections =
        connect "Slack alert webhook" "Validate alert"
        // {
          "Validate alert".main = [
            [
              {
                node = "Publish to ntfy";
                type = "main";
                index = 0;
              }
              {
                node = "Speak now?";
                type = "main";
                index = 0;
              }
            ]
          ];
        }
        // connect "Speak now?" "Hubitat speak";
    };
  };
}

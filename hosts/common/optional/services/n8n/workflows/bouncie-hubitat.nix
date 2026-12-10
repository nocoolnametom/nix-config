###############################################################################
#
#  Bouncie -> Hubitat
#
#  Bouncie (an OBD-II vehicle tracker) POSTs vehicle events to
#  https://<n8n>/webhook/bouncie (spec: the OpenAPI document on bouncie.dev).
#  Each event names its vehicle by `vin` (and its device by `imei`) and its
#  kind by `eventType`:
#  tripStart, tripData, tripMetrics, tripEnd, mil, battery, connect,
#  disconnect, vinChange, userGeozone, applicationGeozone. Geo-zone events
#  also carry `geozone.name` and `geozone.event` (ENTER or EXIT); userGeozone
#  covers the zones drawn in the Bouncie app, the same ones its IFTTT
#  "Geo-Circle entered/exited" triggers use.
#
#  This workflow maps the VIN to a Hubitat device and the event to a command
#  on that device (`geozoneCommands` for geo-zone events, `eventCommands` for
#  the rest), then sends it through Hubitat's Maker API:
#    GET http://<hub>/apps/api/<app id>/devices/<deviceId>/<command>
#  By default a vehicle's device is an "at home" Virtual Switch: on when it
#  enters the home user geo-zone (configVars.locations.home.bouncie, the
#  zone's name in the Bouncie app), off when it leaves.
#
#  Events from unknown VINs, or with no command, stop at the mapping step.
#  Their execution still shows up in n8n, which is the easiest place to read
#  a new vehicle's VIN.
#
#  Bouncie only sends events for accounts that have authorized the app
#  (developer portal: Users & Devices -> Authorize My Devices), and only the
#  event types ticked on the app's webhook.
#
#  The webhook only accepts requests carrying the key Bouncie sends with
#  every webhook (header named by `webhookKeyHeader`); others get 403.
#
#  Trip watch (tripWatch.enable): "tell me when the car starts its next
#  trip", once. A small state machine kept in the workflow's static data
#  ($getWorkflowStaticData), one entry per vehicle: either unarmed or armed
#  until a time. It is driven through POST https://<n8n>/webhook/trip-watch
#  (`Authorization: Bearer <token>`), one JSON object per request:
#
#    { "action": "arm",    "car": "<name or label | all>", "hours": 4 }
#    { "action": "disarm", "car": "<name or label | all>" }  (no car = all)
#    { "action": "status" }
#
#  and answers with the cars it knows and what is armed. Arming expires by
#  itself (`hours`, capped at tripWatch.maxHours). When a tripStart event
#  arrives for an armed vehicle, its entry is cleared first and then the
#  announcement goes out: an ntfy push and, with a speaker set, a spoken
#  line on the Hubitat speaker. Further trips stay silent until it is armed
#  again. Static data lives in n8n's database, which is not backed up; the
#  re-import on every n8n start may also clear it, which disarms (the safe
#  direction). The Hubitat branch above is not involved.
#
#  sops keys:
#    bouncie/my-unique-key              the app's webhook key (Bouncie developer portal)
#    hubitat/maker_api/app_id           the Maker API instance's app id (the number in its URLs)
#    hubitat/maker_api/access_token     the Maker API instance's access token
#    homelab/n8n/trip-watch/webhook-token   (tripWatch) bearer token for /webhook/trip-watch,
#                                       shared with whatever arms it (Hermes on barliman)
#    tripWatch.ntfy.tokenKey            (tripWatch) ntfy token that can publish to tripWatch.ntfy.topic
#
#  configVars (nix-secrets):
#    vehicles.<name>.bouncieId          Bouncie's internal vehicle id; marks the
#                                       vehicle as a Bouncie one (webhooks don't
#                                       carry it, so it isn't matched on)
#    vehicles.<name>.vin                the vehicle's VIN, which every event carries
#    vehicles.<name>.hubitatId          its Hubitat device (allowed in Maker API)
#    vehicles.<name>.label              optional; what announcements call it ("the
#                                       Prius"), and a name it can be armed by
#    locations.home.bouncie             name of the home user geo-zone
#    ntfy.topics.vehicle-alerts         (tripWatch) the ntfy topic for trip announcements
#
###############################################################################

{
  lib,
  config,
  configVars,
  ...
}:
let
  cfg = config.services.n8n.bouncieHubitat;
  placeholder = config.sops.placeholder;

  # Vehicles in configVars with a Bouncie device. One without a hubitatId is
  # a mistake (a typo, say), so it fails evaluation instead of being skipped.
  vehiclesFromVars = lib.mapAttrs (name: v: {
    vin = v.vin or (throw "configVars.vehicles.${name} has a bouncieId but no vin");
    hubitatDeviceId =
      v.hubitatId or (throw "configVars.vehicles.${name} has a bouncieId but no hubitatId");
    label = v.label or name;
  }) (lib.filterAttrs (_: v: v ? bouncieId) configVars.vehicles);

  homeZone = configVars.locations.home.bouncie or "Home";

  devicesByVin = lib.mapAttrs' (_: v: lib.nameValuePair v.vin v.hubitatDeviceId) cfg.vehicles;

  tw = cfg.tripWatch;
  # Trip watch: VIN -> { name, label } for the gate, name -> label for the
  # control endpoint.
  tripCarsByVin = lib.mapAttrs' (
    name: v:
    lib.nameValuePair v.vin {
      inherit name;
      inherit (v) label;
    }
  ) cfg.vehicles;
  tripCarLabels = lib.mapAttrs (_: v: v.label) cfg.vehicles;

  credentialIds = {
    webhookKey = "bouncieWebhookKey";
    makerApi = "hubitatMakerApi";
    tripWatchToken = "tripWatchWebhookToken";
    tripWatchNtfy = "tripWatchNtfyToken";
  };
  credentialRef = id: {
    inherit id;
    name = config.services.n8n.declarative.credentials.${id}.name;
  };
in
{
  options.services.n8n.bouncieHubitat = {
    webhookKeyHeader = lib.mkOption {
      type = lib.types.str;
      default = "Authorization";
      description = "Request header in which Bouncie sends the webhook key.";
    };

    hubitatAddress = lib.mkOption {
      type = lib.types.str;
      default = configVars.networking.subnets.hubitat.ip;
      defaultText = lib.literalExpression "configVars.networking.subnets.hubitat.ip";
      description = "LAN address of the Hubitat hub.";
    };

    vehicles = lib.mkOption {
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            vin = lib.mkOption {
              type = lib.types.str;
              description = "The vehicle's VIN (the `vin` of its events).";
            };
            hubitatDeviceId = lib.mkOption {
              type = lib.types.ints.positive;
              description = "Hubitat device id that receives this vehicle's commands; it must be allowed in the Maker API instance.";
            };
            label = lib.mkOption {
              type = lib.types.str;
              description = "Name the trip watch announces the vehicle by (and accepts besides the attribute name).";
            };
          };
        }
      );
      default = vehiclesFromVars;
      defaultText = lib.literalMD "every `configVars.vehicles` entry with a `bouncieId`, by its `vin` and `hubitatId`";
      example = {
        minivan = {
          vin = "1HGBH41JXMN109186";
          hubitatDeviceId = 412;
          label = "the minivan";
        };
      };
      description = "Vehicles to forward, by any name.";
    };

    geozoneCommands = lib.mkOption {
      type = lib.types.attrsOf (lib.types.attrsOf lib.types.str);
      default = {
        ${homeZone} = {
          ENTER = "on";
          EXIT = "off";
        };
      };
      defaultText = lib.literalExpression ''{ ''${configVars.locations.home.bouncie} = { ENTER = "on"; EXIT = "off"; }; }'';
      description = ''
        Maker API command per user geo-zone name (as named in the Bouncie app)
        and transition (ENTER or EXIT). The default drives an "at home"
        Virtual Switch.
      '';
    };

    eventCommands = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        tripStart = "on";
        tripEnd = "off";
      };
      description = ''
        Maker API command per other Bouncie event type. A command may carry
        arguments as extra path segments, e.g. `setVariable/driving`. Empty by
        default: the vehicle devices are "at home" switches, which trip events
        say nothing about.
      '';
    };

    tripWatch = {
      enable = lib.mkEnableOption "the one-shot \"tell me when this car starts its next trip\" watch (see the header comment)";

      defaultHours = lib.mkOption {
        type = lib.types.ints.positive;
        default = 4;
        description = "How long an `arm` without `hours` stays armed.";
      };

      maxHours = lib.mkOption {
        type = lib.types.ints.positive;
        default = 24;
        description = "Upper bound on `hours`, so a mistaken arm cannot last for days.";
      };

      timeZone = lib.mkOption {
        type = lib.types.str;
        default = config.time.timeZone;
        defaultText = lib.literalExpression "config.time.timeZone";
        description = "IANA time zone the announced trip start time is given in.";
      };

      ntfy = {
        url = lib.mkOption {
          type = lib.types.str;
          default = "https://${configVars.networking.subdomains.ntfy}.${configVars.homeDomain}";
          defaultText = lib.literalExpression ''"https://''${configVars.networking.subdomains.ntfy}.''${configVars.homeDomain}"'';
          description = "Base URL of the ntfy server.";
        };
        topic = lib.mkOption {
          type = lib.types.str;
          default = configVars.ntfy.topics.vehicle-alerts;
          defaultText = lib.literalExpression "configVars.ntfy.topics.vehicle-alerts";
          description = "Topic the trip announcements are published to.";
        };
        tokenKey = lib.mkOption {
          type = lib.types.str;
          default = "homelab/ntfy/topics/${configVars.ntfy.topics.important-slacks}/token";
          defaultText = lib.literalExpression ''"homelab/ntfy/topics/''${configVars.ntfy.topics.important-slacks}/token"'';
          description = ''
            sops key of an ntfy token that may publish to `topic`. The default
            is n8n's existing publisher token (the one slack-alerts.nix uses);
            ntfy-sh.nix grants its account the vehicle topic too.
          '';
        };
      };

      speaker = {
        deviceId = lib.mkOption {
          type = lib.types.nullOr lib.types.ints.positive;
          default = null;
          description = ''
            Hubitat id of the speaker (SpeechSynthesis capability, allowed in
            the Maker API instance). Null announces on ntfy only. Unlike the
            Slack alerts there is no speaking window: the owner armed it.
          '';
        };
        volume = lib.mkOption {
          type = lib.types.ints.between 0 100;
          default = 60;
          description = "Volume passed with the `speak` command.";
        };
      };
    };
  };

  config = {
    sops.secrets = {
      "bouncie/my-unique-key" = { };
      "hubitat/maker_api/app_id" = { };
      "hubitat/maker_api/access_token" = { };
    }
    // lib.optionalAttrs tw.enable {
      "homelab/n8n/trip-watch/webhook-token" = { };
      ${tw.ntfy.tokenKey} = { };
    };

    services.n8n.declarative.credentials =
      lib.optionalAttrs tw.enable {
        ${credentialIds.tripWatchToken} = {
          id = credentialIds.tripWatchToken;
          name = "Trip watch webhook token (derived from nix-config)";
          type = "httpHeaderAuth";
          data = {
            name = "Authorization";
            value = "Bearer ${placeholder."homelab/n8n/trip-watch/webhook-token"}";
          };
        };
        ${credentialIds.tripWatchNtfy} = {
          id = credentialIds.tripWatchNtfy;
          name = "ntfy trip watch publisher (derived from nix-config)";
          type = "httpHeaderAuth";
          data = {
            name = "Authorization";
            value = "Bearer ${placeholder.${tw.ntfy.tokenKey}}";
          };
        };
      }
      // {
        ${credentialIds.webhookKey} = {
          id = credentialIds.webhookKey;
          name = "Bouncie webhook key (derived from nix-config)";
          type = "httpHeaderAuth";
          data = {
            name = cfg.webhookKeyHeader;
            value = placeholder."bouncie/my-unique-key";
          };
        };
        ${credentialIds.makerApi} = {
          id = credentialIds.makerApi;
          name = "Hubitat Maker API (derived from nix-config)";
          type = "httpQueryAuth";
          data = {
            name = "access_token";
            value = placeholder."hubitat/maker_api/access_token";
          };
        };
      };

    services.n8n.declarative.workflows.bouncie-hubitat = {
      id = "bouncieHubitat01";
      # The name and the sticky note say it outright in the editor: this
      # workflow is re-imported over itself on every n8n start.
      name = "Bouncie -> Hubitat (derived from nix-config)";
      nodes = [
        {
          id = "7ef1bdbf-3156-42e4-8580-8e1193b2de48";
          name = "Managed by Nix";
          type = "n8n-nodes-base.stickyNote";
          typeVersion = 1;
          position = [
            (-40)
            (-260)
          ];
          parameters = {
            width = 560;
            height = 200;
            color = 3;
            content = ''
              ## Derived from nix-config
              Generated by `hosts/common/optional/services/n8n/workflows/bouncie-hubitat.nix` and re-imported over itself every time n8n starts (reboots, restarts, and rebuilds that touch n8n). Edits made here are lost then.

              To experiment, duplicate this workflow (the copy is never touched) and unpublish this one first: both cannot listen on `/webhook/bouncie` at once. To keep a change, put it in the Nix file.
            '';
          };
        }
        {
          id = "cfda6aaf-2ddf-4996-aecb-c6699993ef6e";
          name = "Bouncie webhook";
          type = "n8n-nodes-base.webhook";
          typeVersion = 2;
          position = [
            0
            0
          ];
          webhookId = "681de7e6-6fef-466b-84b3-ac5aea636d87";
          parameters = {
            httpMethod = "POST";
            path = "bouncie";
            authentication = "headerAuth";
            responseMode = "onReceived";
            options = { };
          };
          credentials.httpHeaderAuth = credentialRef credentialIds.webhookKey;
        }
        {
          id = "f666a042-e00e-47dd-8577-a117a8a53d28";
          name = "Map to Hubitat command";
          type = "n8n-nodes-base.code";
          typeVersion = 2;
          position = [
            240
            0
          ];
          parameters.jsCode = ''
            const devices = ${builtins.toJSON devicesByVin};
            const commands = ${builtins.toJSON cfg.eventCommands};
            const geozoneCommands = ${builtins.toJSON cfg.geozoneCommands};
            const out = [];
            for (const item of $input.all()) {
              const event = item.json.body ?? {};
              const deviceId = devices[event.vin];
              const command =
                event.eventType === "userGeozone"
                  ? geozoneCommands[event.geozone?.name]?.[event.geozone?.event]
                  : commands[event.eventType];
              if (deviceId !== undefined && command) {
                out.push({
                  json: { deviceId, command, eventType: event.eventType, geozone: event.geozone?.name },
                });
              }
            }
            return out;
          '';
        }
        {
          id = "c61a9501-778c-4b9c-8d6e-54213ab6d87f";
          name = "Hubitat Maker API";
          type = "n8n-nodes-base.httpRequest";
          typeVersion = 4.2;
          position = [
            480
            0
          ];
          parameters = {
            method = "GET";
            url = "=http://${cfg.hubitatAddress}/apps/api/${
              placeholder."hubitat/maker_api/app_id"
            }/devices/{{ $json.deviceId }}/{{ $json.command }}";
            authentication = "genericCredentialType";
            genericAuthType = "httpQueryAuth";
            options = { };
          };
          credentials.httpQueryAuth = credentialRef credentialIds.makerApi;
        }
      ]
      ++ lib.optionals tw.enable (
        [
          # Control endpoint: arm / disarm / status. Answers with the state
          # after the change (the last node's first item).
          {
            id = "a6cfe832-810c-4f6c-b519-47402162a8ab";
            name = "Trip watch webhook";
            type = "n8n-nodes-base.webhook";
            typeVersion = 2;
            position = [
              0
              400
            ];
            webhookId = "58081053-1913-43e6-861a-f505f6c4ac86";
            parameters = {
              httpMethod = "POST";
              path = "trip-watch";
              authentication = "headerAuth";
              responseMode = "lastNode";
              responseData = "firstEntryJson";
              options = { };
            };
            credentials.httpHeaderAuth = credentialRef credentialIds.tripWatchToken;
          }
          {
            id = "a2c4c335-8fd0-42a3-9bdb-d206b5681bdc";
            name = "Trip watch control";
            type = "n8n-nodes-base.code";
            typeVersion = 2;
            position = [
              240
              400
            ];
            parameters.jsCode = ''
              const cars = ${builtins.toJSON tripCarLabels};
              const defaultHours = ${toString tw.defaultHours};
              const maxHours = ${toString tw.maxHours};
              const state = $getWorkflowStaticData("global");
              const armed = state.armed ?? {};
              const now = Date.now();

              // A car by attribute name or label, case-insensitively.
              const find = (car) => {
                const key = String(car ?? "").trim().toLowerCase();
                return Object.keys(cars).find(
                  (n) => n.toLowerCase() === key || cars[n].toLowerCase() === key,
                );
              };
              const isAll = (car) =>
                ["all", "both", "any"].includes(String(car ?? "").trim().toLowerCase());

              // Expired or no longer configured entries go first.
              for (const n of Object.keys(armed)) {
                if (!(n in cars) || armed[n] <= now) delete armed[n];
              }

              const body = $input.first().json.body ?? {};
              const action = String(body.action ?? "status").trim().toLowerCase();
              let error = null;
              if (action === "arm") {
                const hours = body.hours === undefined ? defaultHours : Number(body.hours);
                const names = isAll(body.car) ? Object.keys(cars) : [find(body.car)].filter(Boolean);
                if (names.length === 0) error = "unknown car: " + JSON.stringify(body.car ?? null);
                else if (!(hours > 0)) error = "hours must be a positive number";
                else for (const n of names) armed[n] = now + Math.min(hours, maxHours) * 3600000;
              } else if (action === "disarm") {
                if (body.car === undefined || isAll(body.car)) {
                  for (const n of Object.keys(armed)) delete armed[n];
                } else {
                  const n = find(body.car);
                  if (!n) error = "unknown car: " + JSON.stringify(body.car);
                  else delete armed[n];
                }
              } else if (action !== "status") {
                error = "unknown action: " + JSON.stringify(action) + " (arm, disarm or status)";
              }
              state.armed = armed;

              return [{
                json: {
                  ok: error === null,
                  error,
                  action,
                  cars,
                  armed: Object.fromEntries(
                    Object.entries(armed).map(([n, until]) => [
                      n,
                      { label: cars[n], until: new Date(until).toISOString() },
                    ]),
                  ),
                },
              }];
            '';
          }
          # Gate: tripStart of an armed car clears its entry, then announces.
          {
            id = "3c659151-755f-41e3-a0bc-6a71f53a5a1b";
            name = "Trip watch gate";
            type = "n8n-nodes-base.code";
            typeVersion = 2;
            position = [
              240
              200
            ];
            parameters.jsCode = ''
              const byVin = ${builtins.toJSON tripCarsByVin};
              const timeZone = ${builtins.toJSON tw.timeZone};
              const state = $getWorkflowStaticData("global");
              const armed = state.armed ?? {};
              const now = Date.now();
              const out = [];
              for (const item of $input.all()) {
                const event = item.json.body ?? {};
                if (event.eventType !== "tripStart") continue;
                const car = byVin[event.vin];
                if (!car || armed[car.name] === undefined) continue;
                const until = armed[car.name];
                // Fire at most once: the entry is cleared before anything is sent.
                delete armed[car.name];
                if (until <= now) continue;
                const started = new Date(event.tripStart?.timestamp ?? now);
                const at = new Intl.DateTimeFormat("en-US", {
                  timeZone, hour: "numeric", minute: "2-digit",
                }).format(Number.isNaN(started.getTime()) ? new Date(now) : started);
                const label = car.label.charAt(0).toUpperCase() + car.label.slice(1);
                out.push({
                  json: {
                    title: label + " is on the move",
                    message: label + " started a trip at " + at + ".",
                    speak: (label + " has started driving.").replace(/,/g, ";").replace(/\//g, " "),
                  },
                });
              }
              state.armed = armed;
              return out;
            '';
          }
          {
            id = "10a5535e-aab4-4b31-98fe-0e6e53bb6527";
            name = "Trip watch ntfy";
            type = "n8n-nodes-base.httpRequest";
            typeVersion = 4.2;
            position = [
              480
              150
            ];
            parameters = {
              method = "POST";
              url = tw.ntfy.url;
              authentication = "genericCredentialType";
              genericAuthType = "httpHeaderAuth";
              sendBody = true;
              specifyBody = "json";
              jsonBody = ''
                ={{ JSON.stringify({
                  topic: ${builtins.toJSON tw.ntfy.topic},
                  title: $json.title,
                  message: $json.message,
                  priority: 4,
                  tags: ["red_car"],
                }) }}
              '';
              options = { };
            };
            credentials.httpHeaderAuth = credentialRef credentialIds.tripWatchNtfy;
          }
        ]
        ++ lib.optional (tw.speaker.deviceId != null) {
          id = "c0c4f7b4-7eac-44ca-9102-3a6613844b21";
          name = "Trip watch speak";
          type = "n8n-nodes-base.httpRequest";
          typeVersion = 4.2;
          position = [
            480
            250
          ];
          parameters = {
            method = "GET";
            url = "=http://${cfg.hubitatAddress}/apps/api/${
              placeholder."hubitat/maker_api/app_id"
            }/devices/${toString tw.speaker.deviceId}/speak/{{ encodeURIComponent($json.speak) }},${toString tw.speaker.volume}";
            authentication = "genericCredentialType";
            genericAuthType = "httpQueryAuth";
            options = { };
          };
          credentials.httpQueryAuth = credentialRef credentialIds.makerApi;
        }
      );
      connections = {
        "Bouncie webhook".main = [
          (
            [
              {
                node = "Map to Hubitat command";
                type = "main";
                index = 0;
              }
            ]
            ++ lib.optional tw.enable {
              node = "Trip watch gate";
              type = "main";
              index = 0;
            }
          )
        ];
        "Map to Hubitat command".main = [
          [
            {
              node = "Hubitat Maker API";
              type = "main";
              index = 0;
            }
          ]
        ];
      }
      // lib.optionalAttrs tw.enable {
        "Trip watch webhook".main = [
          [
            {
              node = "Trip watch control";
              type = "main";
              index = 0;
            }
          ]
        ];
        "Trip watch gate".main = [
          (
            [
              {
                node = "Trip watch ntfy";
                type = "main";
                index = 0;
              }
            ]
            ++ lib.optional (tw.speaker.deviceId != null) {
              node = "Trip watch speak";
              type = "main";
              index = 0;
            }
          )
        ];
      };
    };
  };
}

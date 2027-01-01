# Ask Lemonade to look again for the models of any cloud provider it lists none for.
#
# Lemonade keeps what a provider offered when it last asked. A provider that was
# away then (a host busy with a model trial, or rebooting) stays empty after it
# is back, and every request for <provider>.<model> answers 404. Registering it
# anew with the same settings (POST /v1/install) makes Lemonade ask again.
#
# LEMONADE_URL        this host's Lemonade, without a path
# LEMONADE_API_KEY    its key
# LEMONADE_PROVIDERS  JSON list, as in settings.cloud_providers

# A file for curl, not an argument: arguments show in the process list.
auth() { printf 'header = "Authorization: Bearer %s"\n' "$LEMONADE_API_KEY"; }

if ! listed=$(curl -fsS --max-time 60 -K <(auth) "$LEMONADE_URL/api/v1/models?show_all=true" |
	jq -c '[.data[].id]'); then
	# It asks every provider when it starts.
	echo "Lemonade is not answering; nothing to refresh"
	exit 0
fi

while IFS= read -r provider; do
	name=$(jq -r .name <<<"$provider")
	jq -e --arg p "$name." 'any(.[]; startswith($p))' <<<"$listed" >/dev/null && continue
	found=$(curl -fsS --max-time 60 -K <(auth) -H 'Content-Type: application/json' \
		-d "$(jq -c 'del(.name) + {backend: "cloud", provider: .name}' <<<"$provider")" \
		"$LEMONADE_URL/v1/install" | jq -r '.models_discovered // 0') || found=0
	# Still away is normal, so it is not a failure.
	echo "$name: no models were listed; found ${found:-0} now"
done < <(jq -c '.[]' <<<"$LEMONADE_PROVIDERS")

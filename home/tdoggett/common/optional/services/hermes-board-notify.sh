# Send the board watch's new findings (stdin, one per line) to the phone.
#
# Anything that needs Tom is a message of its own that says what to do; the
# rest is one quiet message. Prints the findings that could not be sent, so
# the watch tries them again, and exits 1 if there are any.
#
# Environment: NTFY_URL and NTFY_TOPIC, and NTFY_TOKEN (`user:pass` is sent as
# Basic auth, as Hermes's ntfy adapter does; anything else as Bearer).
set -euo pipefail

auth=""
case ${NTFY_TOKEN:-} in
"") ;;
*:*) auth="Authorization: Basic $(printf '%s' "$NTFY_TOKEN" | base64 -w0)" ;;
*) auth="Authorization: Bearer $NTFY_TOKEN" ;;
esac

failed=0
# send FINDINGS TITLE PRIORITY TAG MESSAGE [CLICK_URL]. The auth header goes
# through a file descriptor, so the secret never shows in ps. The hermes-agent
# tag makes Hermes's own ntfy listener skip the message.
send() {
	if ! jq -n --arg topic "$NTFY_TOPIC" --arg title "$2" --argjson priority "$3" --arg tag "$4" \
		--arg message "$5" --arg click "${6:-}" '
		{$topic, title: $title[0:120], $priority, tags: [$tag, "hermes-agent"],
			message: (if ($message | length) > 2500 then $message[0:2500] + " …" else $message end)}
		+ (if $click == "" then {} else {$click} end)' |
		curl -fsS --max-time 30 -o /dev/null -H @<(printf '%s\n' "$auth") --data-binary @- "$NTFY_URL"; then
		printf '%s\n' "$1"
		failed=1
	fi
}

status=""
priority=2
while IFS= read -r line; do
	case $line in
	"") ;;
	"ask {"*)
		card=${line#ask }
		id=$(jq -r .id <<<"$card")
		text=$(jq -r '
			.text[0:1800]
			| gsub("\\n[ \\t*#>-]*(?<label>I NEED|OPTIONS|IF NO ANSWER):[ \\t*]*"; "\n\n\(.label): ")
			| "QUESTION: " + sub("\\s+\\z"; "")' <<<"$card")
		send "$line" "Hermes needs your answer: $(jq -r .title <<<"$card")" 4 question \
			"$text"$'\n\n'"TO ANSWER, post this here in ntfy, or tell Hermes in Kyllene:"$'\n'"Answer for $id: ..."
		;;
	"stuck {"*)
		card=${line#stuck }
		id=$(jq -r .id <<<"$card")
		send "$line" "Hermes card on hold: $(jq -r .title <<<"$card")" 3 hourglass \
			"It has been blocked for over 2 hours, and nobody wrote down a question for you. If you put it on hold yourself, ignore this."$'\n\n'"OTHERWISE, ask here in ntfy, or in Kyllene:"$'\n'"What does $id need from me?"
		;;
	"pull request open, waiting for your review: "*)
		url=${line#pull request open, waiting for your review: }
		url=${url%% *}
		send "$line" "Hermes needs your review: pull request #${url##*/}" 4 eyes \
			"Merge it, or comment on it: Hermes picks up your comments by itself."$'\n\n'"$url" "$url"
		;;
	*)
		status+=$line$'\n'
		case $line in "gateway "* | "hermes-pr-watch failed"*) priority=3 ;; esac
		;;
	esac
done
if [[ -n $status ]]; then
	send "${status%$'\n'}" "Hermes status (no answer needed)" "$priority" clipboard "${status%$'\n'}"
fi
exit "$failed"

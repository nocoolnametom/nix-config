# hermes-copilot-review TOKEN_FILE OWNER/REPO PR_NUMBER
#
# Ask GitHub Copilot to review a pull request, using the owner's own token.
# Copilot ignores a request made with the GitHub App's token: GitHub answers
# 201 and does nothing (tested 2026-12-19). The repo's "request Copilot review"
# ruleset doesn't fire for App-opened PRs either. Copilot bills the requester,
# so the request has to come from the owner.
#
# Best effort: prints one line and exits 0 either way, so a failed request
# never fails a publish. The review effort is whatever the owner's Copilot
# settings choose (set it to Adaptive there).
#
# Success can't be read from the response: its requested_reviewers list leaves
# the Copilot bot out even when the request worked. The PR's timeline shows a
# review_requested event for Copilot instead.

token_file=$1 slug=$2 pr=$3
api=${HERMES_GITHUB_API:-https://api.github.com}

if ! token=$(cat "$token_file" 2>/dev/null) || [ -z "$token" ]; then
	echo "Copilot review not requested: no token at $token_file."
	exit 0
fi
github() {
	curl -sS --fail-with-body -H "Authorization: Bearer $token" \
		-H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" "$@"
}

if ! out=$(github -X POST -d '{"reviewers":["copilot-pull-request-reviewer[bot]"]}' \
	"$api/repos/$slug/pulls/$pr/requested_reviewers"); then
	echo "Copilot review not requested: GitHub refused ($(jq -r '.message // .' <<<"$out" 2>/dev/null | head -1))."
	exit 0
fi

# The timeline can lag the request by a moment.
for delay in 1 2 4; do
	sleep "$delay"
	if github "$api/repos/$slug/issues/$pr/timeline?per_page=100" 2>/dev/null |
		jq -e 'any(.[]; .event == "review_requested" and ((.requested_reviewer.login // "") | test("copilot"; "i")))' >/dev/null; then
		echo "Copilot review requested."
		exit 0
	fi
done
echo "Copilot review not confirmed: GitHub accepted the request, but no review request for Copilot shows on the pull request (is Copilot code review available to the token's owner on $slug?)."
exit 0

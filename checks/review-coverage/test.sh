#!/usr/bin/env bash
# test.sh — offline tests for review-coverage-check.sh.
# Run: bash checks/review-coverage/test.sh
# Uses fixture files in a temporary directory; exits non-zero on failure.
set -u

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [ -n "${CHECKER:-}" ]; then
	checker="$CHECKER"
elif command -v review-coverage-check >/dev/null 2>&1; then
	checker="review-coverage-check"
else
	checker="$here/review-coverage-check.sh"
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

pass=0
fail=0

# expect <desc> <expected-exit> <expected-substr> <card> <coverage> [missing-substr]
expect() {
	local desc="$1" want_code="$2" want_substr="$3" card="$4" coverage="$5"
	local got_code
	got_code=""
	out=$("$checker" --card "$card" --coverage "$coverage" 2>&1)
	got_code=$?
	if [ "$got_code" != "$want_code" ]; then
		echo "FAIL $desc: exit $got_code, want $want_code"
		echo "  output: $out"
		fail=$((fail + 1))
		return
	fi
	if [ -n "$want_substr" ] && ! printf '%s' "$out" | grep -qF -- "$want_substr"; then
		echo "FAIL $desc: output missing '$want_substr'"
		echo "  output: $out"
		fail=$((fail + 1))
		return
	fi
	echo "ok   $desc"
	pass=$((pass + 1))
}

# complete: every check has explicit evidence
cat >"$tmp/card-complete.txt" <<'CARD'
- Check: run the checks in the card.
- Check: verify the unit builds.
CARD
cat >"$tmp/coverage-complete.txt" <<'COV'
- Check: run the checks in the card. — evidence: make check-fast output, all green
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "complete" 0 "ok 1" "$tmp/card-complete.txt" "$tmp/coverage-complete.txt"
expect "complete-status-line" 0 "review coverage OK: 2 checks covered" "$tmp/card-complete.txt" "$tmp/coverage-complete.txt"

# missing bullet: second check has no coverage
cat >"$tmp/coverage-missing.txt" <<'COV'
- Check: run the checks in the card. — evidence: make check-fast output, all green
COV
expect "missing bullet" 1 "MISSING 2" "$tmp/card-complete.txt" "$tmp/coverage-missing.txt"
expect "missing bullet-exit-line" 1 "1 of 2 checks missing" "$tmp/card-complete.txt" "$tmp/coverage-missing.txt"

# ambiguous: coverage line with no evidence and no not-checked reason
cat >"$tmp/coverage-ambiguous.txt" <<'COV'
- Check: run the checks in the card. — looks good
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "ambiguous coverage line" 1 "MISSING 1" "$tmp/card-complete.txt" "$tmp/coverage-ambiguous.txt"

# explicit not-checked with reason: covered-with-caveat, exit 0
cat >"$tmp/coverage-caveat.txt" <<'COV'
- Check: run the checks in the card. — not checked — unavailable in sandbox
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "explicit not-checked reason" 0 "caveat 1" "$tmp/card-complete.txt" "$tmp/coverage-caveat.txt"
expect "caveat unavailable reason" 0 "unavailable in sandbox" "$tmp/card-complete.txt" "$tmp/coverage-caveat.txt"

# explicit not-checked WITHOUT reason: ambiguous, exit 1
cat >"$tmp/coverage-caveat-no-reason.txt" <<'COV'
- Check: run the checks in the card. — not checked —
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "not-checked without reason" 1 "MISSING 1" "$tmp/card-complete.txt" "$tmp/coverage-caveat-no-reason.txt"

# "not checked" ending the line with no reason at all: also not a caveat
# (a bare line must not pass as its own reason)
cat >"$tmp/coverage-caveat-bare.txt" <<'COV'
- Check: run the checks in the card. — not checked
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "not-checked bare line is missing" 1 "MISSING 1" "$tmp/card-complete.txt" "$tmp/coverage-caveat-bare.txt"

# false-positive guard: coverage for a different check must not cover this one
cat >"$tmp/coverage-wrong.txt" <<'COV'
- Check: the wording is completely unrelated. — evidence: something unrelated
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "unrelated coverage is not a match" 1 "MISSING 1" "$tmp/card-complete.txt" "$tmp/coverage-wrong.txt"

# bold bullet and checkmark-style text still parse
cat >"$tmp/card-bold.txt" <<'CARD'
- **Check:** verify the unit builds.
- Check: run the checks in the card.
CARD
cat >"$tmp/coverage-bold.txt" <<'COV'
- **Check:** verify the unit builds. — evidence: nix build … succeeded
- **Check:** run the checks in the card. — evidence: make check-fast output
COV
expect "bold Check bullets" 0 "review coverage OK: 2 checks covered" "$tmp/card-bold.txt" "$tmp/coverage-bold.txt"

# the "Check:" prefix matches case-insensitively on both card and coverage
cat >"$tmp/card-unit.txt" <<'CARD'
- Check: verify the unit builds.
CARD
cat >"$tmp/card-unit-lower.txt" <<'CARD'
- check: verify the unit builds.
CARD
cat >"$tmp/coverage-unit-canonical.txt" <<'COV'
- Check: verify the unit builds. — evidence: nix build … succeeded
COV
cat >"$tmp/coverage-unit-lower.txt" <<'COV'
- check: verify the unit builds. — evidence: nix build … succeeded
COV
expect "lowercase card bullet matches canonical coverage" 0 "ok 1" "$tmp/card-unit-lower.txt" "$tmp/coverage-unit-canonical.txt"
expect "canonical card matches lowercase coverage bullet" 0 "ok 1" "$tmp/card-unit.txt" "$tmp/coverage-unit-lower.txt"
expect "lowercase bullets on both sides" 0 "ok 1" "$tmp/card-unit-lower.txt" "$tmp/coverage-unit-lower.txt"

# a missing or unreadable input file is an error (exit 2), not a silent pass
expect "missing card file errors" 2 "not found or unreadable" "$tmp/no-such-card.txt" "$tmp/coverage-complete.txt"
expect "missing coverage file errors" 2 "not found or unreadable" "$tmp/card-complete.txt" "$tmp/no-such-coverage.txt"

# no Check: bullets: nothing to verify (not a failure of the checker)
cat >"$tmp/card-empty.txt" <<'CARD'
No checks listed here.
CARD
cat >"$tmp/coverage-empty.txt" <<'COV'
- Check: anything. — evidence: whatever
COV
expect "no bullets" 0 "nothing to verify" "$tmp/card-empty.txt" "$tmp/coverage-empty.txt"

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]

#!/usr/bin/env bash
# Tests for the forbidden-strings half of the no-identifying-values hook.
#
# Run (offline, in a temporary directory):
#   checks/no-identifying-values.test.sh [HOOK]
set -eu
hook=$(realpath -- "${1:-$(dirname -- "$0")/no-identifying-values}")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
export NO_IDENTIFYING_VALUES_ALLOW=/dev/null NO_IDENTIFYING_VALUES_FORBIDDEN=$tmp/list

fail() {
	echo "FAIL: $1" >&2
	exit 1
}
printf '# a comment\n\nsecret phrase\nword.with.dots\n' >list
printf 'nothing here\na comment\nwordXwithXdots\n' >clean.txt
printf 'one\nA Secret Phrase, capitalised\n' >'has space.txt'
printf 'word.with.dots\n' >'co:lon.txt'

bash "$hook" clean.txt >out 2>&1 || fail "a clean file was refused"
if bash "$hook" clean.txt 'has space.txt' 'co:lon.txt' >out 2>&1; then
	fail "forbidden strings were accepted"
fi
grep -qF 'has space.txt:2: forbidden' out || fail "match in another case not reported"
grep -qF 'co:lon.txt:1: forbidden' out || fail "match in a file name with a colon not reported"
if grep -qi 'secret phrase\|word.with.dots' out; then fail "a forbidden string was printed"; fi

printf '# only a comment\n' >list
bash "$hook" 'has space.txt' >out 2>&1 || fail "an empty list refused a file"
echo ok

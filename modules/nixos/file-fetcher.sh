# file-fetcher: fetch, verify and link the files in a manifest (see
# file-fetcher.nix). Usage: file-fetcher <manifest.json>, with STATE_DIR set and
# optionally TRASH_RETENTION_DAYS (unset: keep trashed downloads forever).
#
# Order matters: everything is fetched first, then links are reconciled, then
# unreferenced downloads are moved to the trash, so a link never points at a
# file that is about to disappear.

manifest="$1"
state="${STATE_DIR:?STATE_DIR must be set}"
blobs="$state/blobs"
partial="$state/partial"
trash="$state/trash"
link_list="$state/links.list"
runtime="${RUNTIME_DIRECTORY:-$(mktemp -d)}"

mkdir -p "$blobs" "$partial" "$trash"
chmod 0755 "$state" "$blobs"
chmod 0700 "$partial" "$trash"

failures=0
declare -A ready=() # entry name -> path its links should point at

log() { echo "$*"; }
warn() { echo "WARNING: $*" >&2; }

# Writes a curl header file for the first auth rule matching the URL, and
# prints its path; prints nothing when no rule matches or its token is unset.
# Tokens go through a file so they never appear in argv.
auth_header() {
	local url="$1" i n pattern var token
	n=$(jq '.auth | length' "$manifest")
	for ((i = 0; i < n; i++)); do
		pattern=$(jq -r ".auth[$i].urlPattern" "$manifest")
		if [[ $url =~ $pattern ]]; then
			var=$(jq -r ".auth[$i].tokenVariable" "$manifest")
			token="${!var:-}"
			if [[ -z $token ]]; then
				warn "auth rule for $pattern matched, but \$$var is empty; downloading without a token"
				return 0
			fi
			local hdr="$runtime/auth-$i.header"
			(umask 077 && printf 'Authorization: Bearer %s\n' "$token" >"$hdr")
			echo "$hdr"
			return 0
		fi
	done
}

# Checks a fetched file in $part against the expected sha256 and moves it
# into place. On a mismatch, deletes it and returns non-zero.
install_part() {
	local name="$1" sha="$2" target="$3" part="$4" dir
	dir=$(dirname "$target")
	if [[ -n $sha ]]; then
		local actual
		actual=$(sha256sum "$part" | cut -d' ' -f1)
		if [[ $actual != "$sha" ]]; then
			warn "$name: sha256 mismatch (expected $sha, got $actual); discarding it"
			rm -f "$part"
			return 1
		fi
	fi
	mkdir -p "$dir"
	chmod 0444 "$part"
	mv "$part" "$target"
	chmod 0555 "$dir"
	log "$name: done ($(du -h "$target" | cut -f1))"
}

# Fetches one entry into its blob directory: from the trash, an earlier name,
# a seed copy, or a download. Returns non-zero on failure, leaving any partial
# download in place to resume next time.
fetch() {
	local name="$1" url="$2" sha="$3" target="$4"
	local dir key part hdr
	dir=$(dirname "$target")
	key=$(basename "$dir")
	part="$partial/$key.part"

	if [[ -f $target ]]; then
		return 0
	fi

	# Declared again after being trashed: bring it back instead of downloading.
	if [[ ! -e $dir && -d $trash/$key ]]; then
		log "$name: restoring from the trash"
		chmod u+w "$trash/$key"
		mv "$trash/$key" "$dir"
		chmod 0555 "$dir"
		if [[ -f $target ]]; then
			return 0
		fi
	fi

	# Same content under another name: reuse it instead of downloading again.
	# A name another entry still declares is hard-linked, not renamed, so two
	# entries for one file (same sha256, different names) both keep theirs.
	if [[ -d $dir ]]; then
		local existing
		existing=$(find "$dir" -mindepth 1 -maxdepth 1 -type f -print -quit)
		if [[ -n $existing ]]; then
			chmod u+w "$dir"
			if [[ -n ${declared[$existing]:-} ]]; then
				log "$name: linking $(basename "$existing") as $(basename "$target")"
				ln -- "$existing" "$target"
			else
				log "$name: renaming $(basename "$existing") -> $(basename "$target")"
				mv -- "$existing" "$target"
			fi
			chmod 0555 "$dir"
			return 0
		fi
	fi

	# An existing copy elsewhere (e.g. an old Nix store path): verify it where
	# it is, then copy it (it may be on another filesystem). Hashing the source
	# rather than the copy avoids reading every file back from a slow target.
	local seed actual
	while IFS= read -r seed; do
		[[ -f $seed ]] || continue
		actual=$(sha256sum "$seed" | cut -d' ' -f1)
		if [[ $actual != "$sha" ]]; then
			warn "$name: $seed does not match sha256 $sha; not using it"
			continue
		fi
		log "$name: copying from $seed"
		rm -f "$part"
		if cp --reflink=auto -- "$seed" "$part" && install_part "$name" "" "$target" "$part"; then
			return 0
		fi
		rm -f "$part"
	done < <(jq -r --arg n "$name" '.files[] | select(.name == $n) | .seedFrom[]?' "$manifest")

	log "$name: downloading $url"
	hdr=$(auth_header "$url")
	local -a curl_args=(--location --fail --silent --show-error --retry 5 --retry-delay 15
		--connect-timeout 30 --continue-at - --output "$part")
	if [[ -n $hdr ]]; then
		curl_args+=(--header "@$hdr")
	fi

	local rc=0
	curl "${curl_args[@]}" "$url" || rc=$?
	if [[ $rc -eq 33 ]]; then
		# Server refused to resume; start over.
		rm -f "$part"
		rc=0
		curl "${curl_args[@]}" "$url" || rc=$?
	fi
	if [[ $rc -ne 0 ]]; then
		warn "$name: download failed (curl exit $rc); will resume on the next run"
		return 1
	fi

	install_part "$name" "$sha" "$target" "$part"
}

# --- 1. fetch downloads, check local files --------------------------------

# Every download target in the manifest, to tell a blob name still in use from
# a stale one.
declare -A declared=()
while IFS= read -r target; do
	declared[$target]=1
done < <(jq -r '.files[] | select(.url != null) | .target' "$manifest")

# Fields are joined with the ASCII unit separator: read collapses runs of
# whitespace delimiters such as tab, which would drop empty fields.
while IFS=$'\x1f' read -r name url path sha target; do
	if [[ -n $path ]]; then
		if [[ -e $path ]]; then
			ready[$name]="$path"
		else
			warn "$name: local file $path is missing; its links are withheld"
		fi
	elif fetch "$name" "$url" "$sha" "$target"; then
		ready[$name]="$target"
	else
		failures=$((failures + 1))
	fi
done < <(jq -r '.files[] | [.name, (.url // ""), (.path // ""), (.sha256 // ""), .target] | join("\u001f")' "$manifest")

# --- 2. reconcile links ----------------------------------------------------

new_links="$runtime/links.new"
: >"$new_links"
while IFS=$'\x1f' read -r name link; do
	[[ -n ${ready[$name]:-} ]] || continue
	if [[ -e $link || -L $link ]] && [[ ! -L $link ]]; then
		warn "$name: $link exists and is not a symlink; leaving it alone"
		continue
	fi
	mkdir -p "$(dirname "$link")"
	if [[ "$(readlink "$link" 2>/dev/null || true)" != "${ready[$name]}" ]]; then
		ln -sfn "${ready[$name]}" "$link"
	fi
	echo "$link" >>"$new_links"
done < <(jq -r '.files[] | .name as $n | .links[] | [$n, .] | join("\u001f")' "$manifest")

# Remove links this service made last time that are no longer wanted, or
# whose target is currently unavailable. Only ever symlinks.
if [[ -f $link_list ]]; then
	while IFS= read -r link; do
		if ! grep -qxF -- "$link" "$new_links" && [[ -L $link ]]; then
			log "unlinking $link"
			rm -f "$link"
		fi
	done <"$link_list"
fi
sort -u "$new_links" >"$link_list"

# --- 3. move downloads no longer declared to the trash ----------------------

declare -A wanted=()
while IFS= read -r target; do
	wanted[$(basename "$(dirname "$target")")]=1
done < <(jq -r '.files[] | select(.url != null) | .target' "$manifest")

if [[ ${#wanted[@]} -eq 0 ]] && [[ -n "$(find "$blobs" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
	# An empty list next to existing downloads is far more likely a mistake
	# than an intent to drop everything.
	warn "no downloads declared but $blobs is not empty; leaving it as is (clear it by hand if intended)"
else
	for dir in "$blobs"/*/; do
		dir="${dir%/}"
		[[ -d $dir ]] || continue
		key=$(basename "$dir")
		if [[ -z ${wanted[$key]:-} ]]; then
			log "trashing undeclared download $key: $(ls "$dir") ($(du -sh "$dir" | cut -f1))"
			if [[ -e $trash/$key ]]; then
				chmod -R u+w "$trash/$key"
				rm -rf "${trash:?}/$key"
			fi
			chmod u+w "$dir"
			mv "$dir" "$trash/$key"
			chmod 0555 "$trash/$key"
			# The directory's mtime records when it was trashed, for retention.
			touch "$trash/$key"
		else
			# A declared download can carry extra names (hard links) left from
			# an entry since renamed or removed; drop those, never the last one.
			for f in "$dir"/*; do
				[[ -f $f && -z ${declared[$f]:-} ]] || continue
				if [[ $(stat -c %h "$f") -gt 1 ]]; then
					log "removing stale name $f"
					chmod u+w "$dir"
					rm -f -- "$f"
					chmod 0555 "$dir"
				fi
			done
		fi
	done
	# Incomplete downloads are not kept: re-declaring one starts it over.
	for part in "$partial"/*.part; do
		[[ -f $part ]] || continue
		key=$(basename "$part" .part)
		if [[ -z ${wanted[$key]:-} ]]; then
			rm -f "$part"
		fi
	done
fi

# --- 4. empty the trash of anything past its retention ----------------------

if [[ -n ${TRASH_RETENTION_DAYS:-} ]]; then
	while IFS= read -r -d '' dir; do
		log "deleting $(basename "$dir") from the trash: $(ls "$dir") (trashed over $TRASH_RETENTION_DAYS days ago)"
		chmod -R u+w "$dir"
		rm -rf "$dir"
	done < <(find "$trash" -mindepth 1 -maxdepth 1 -type d -mmin "+$((TRASH_RETENTION_DAYS * 1440))" -print0)
fi

if [[ $failures -gt 0 ]]; then
	warn "$failures download(s) failed"
	exit 1
fi
log "all files present"

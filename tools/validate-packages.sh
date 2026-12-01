#!/usr/bin/env bash
#
# Validate the production WordPress archives.
#
# Usage:
#   bash tools/validate-packages.sh [dist-dir]
#
# Each archive must contain exactly one expected top-level directory, the
# expected plugin/theme entry file, and no development or sensitive paths.
# The archive is also extracted to a temporary directory to prove that the
# directory structure survives extraction.

set -euo pipefail

DIST="${1:-dist}"

fail() {
	printf '::error::%s\n' "$*" >&2
}

validate_archive() {
	local zip="$1"
	local expected="$2"
	local entry_file="$3"
	local entries
	local tops
	local matches
	local required
	local required_match
	local tmp
	local -a required_paths=(
		"${expected}/inc/"
		"${expected}/assets/"
	)

	if [ ! -s "$zip" ]; then
		fail "Archive is missing or empty: $zip"
		return 1
	fi

	if ! entries="$(unzip -Z1 "$zip" 2>/dev/null)"; then
		fail "Archive cannot be listed as a ZIP: $zip"
		return 1
	fi
	if [ -z "$entries" ]; then
		fail "Archive has no entries: $zip"
		return 1
	fi

	matches="$(printf '%s\n' "$entries" | grep -E '^/|(^|/)\.\.(/|$)' || true)"
	if [ -n "$matches" ]; then
		fail "$zip contains absolute or traversal paths:"
		printf '%s\n' "$matches" | head -20 >&2
		return 1
	fi

	matches="$(printf '%s\n' "$entries" | awk -F/ 'NF == 1 { print }')"
	if [ -n "$matches" ]; then
		fail "$zip contains root-level files (expected only '$expected/'):"
		printf '%s\n' "$matches" | head -20 >&2
		return 1
	fi

	tops="$(printf '%s\n' "$entries" | awk -F/ 'NF > 1 { print $1 }' | sort -u)"
	if [ "$tops" != "$expected" ]; then
		fail "$zip must contain exactly one top-level directory '$expected' (found: ${tops:-none})"
		return 1
	fi

	matches="$(printf '%s\n' "$entries" | grep -Ev "^${expected}(/|$)" || true)"
	if [ -n "$matches" ]; then
		fail "$zip contains entries outside '$expected/':"
		printf '%s\n' "$matches" | head -20 >&2
		return 1
	fi

	required_match="$(printf '%s\n' "$entries" | grep -x "${expected}/${entry_file}" || true)"
	if [ -z "$required_match" ]; then
		fail "$zip is missing ${expected}/${entry_file}"
		return 1
	fi

	case "$expected" in
		parsian-assistant)
			required_paths+=(
				"parsian-assistant/docs/"
				"parsian-assistant/inc/store.php"
				"parsian-assistant/inc/privacy.php"
				"parsian-assistant/assets/pa-popup.js"
			)
			;;
		parsian-music)
			required_paths+=(
				"parsian-music/template-parts/"
				"parsian-music/functions.php"
				"parsian-music/index.php"
				"parsian-music/inc/enqueue.php"
			)
			;;
		*)
			fail "Unknown expected archive root: $expected"
			return 1
			;;
	esac

	for required in "${required_paths[@]}"; do
		required_match="$(printf '%s\n' "$entries" | grep -E "^${required}" || true)"
		if [ -z "$required_match" ]; then
			fail "$zip is missing required package path ${required}"
			return 1
		fi
	done

	matches="$(printf '%s\n' "$entries" | grep -Ei '(^|/)(\.env($|\.)|\.git/|\.gitignore$|node_modules/|\.github/|\.agents/|wp-local/|tests?/|fixtures?/|__tests__/|\.DS_Store$|Thumbs\.db$|wp-config\.php$|id_rsa[^/]*$)' || true)"
	if [ -n "$matches" ]; then
		fail "$zip contains forbidden development or sensitive paths:"
		printf '%s\n' "$matches" | head -20 >&2
		return 1
	fi

	matches="$(printf '%s\n' "$entries" | grep -Ei '\.(sql|sqlite|sqlite3|db|dump|log|bak|backup|old|orig|tmp|temp|swp|tar|tgz|zip|pem|key|p12|pfx)$' || true)"
	if [ -n "$matches" ]; then
		fail "$zip contains forbidden file types (database, log, backup, temporary, or credential):"
		printf '%s\n' "$matches" | head -20 >&2
		return 1
	fi

	tmp="$(mktemp -d)"
	if ! unzip -q "$zip" -d "$tmp"; then
		rm -rf "$tmp"
		fail "Archive could not be extracted: $zip"
		return 1
	fi
	if [ ! -d "$tmp/$expected" ] || [ ! -f "$tmp/$expected/$entry_file" ]; then
		rm -rf "$tmp"
		fail "$zip did not extract to the expected '$expected/' directory with '$entry_file'"
		return 1
	fi
	if [ -n "$(find "$tmp" -mindepth 1 -maxdepth 1 ! -name "$expected" -print -quit)" ]; then
		rm -rf "$tmp"
		fail "$zip extracted with unexpected top-level entries"
		return 1
	fi
	rm -rf "$tmp"

	printf 'OK: %s -> %s/%s\n' "$zip" "$expected" "$entry_file"
}

validate_archive "${DIST}/parsian-assistant.zip" "parsian-assistant" "parsian-assistant.php"
validate_archive "${DIST}/parsian-music.zip" "parsian-music" "style.css"

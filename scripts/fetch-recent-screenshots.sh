#!/usr/bin/env bash
# Fetch screenshots and screen recordings from the last N minutes (default: 60)
# from the active Dropbox root into a temp directory.
#
# Usage:
#   bash scripts/fetch-recent-screenshots.sh          # last 60 minutes
#   bash scripts/fetch-recent-screenshots.sh 30       # last 30 minutes

set -euo pipefail

MINUTES="${1:-60}"
OUT_DIR="/tmp/loseit-screenshots"

if [[ ! "$MINUTES" =~ ^[1-9][0-9]*$ ]]; then
    echo "error: minutes must be a positive integer, got '$MINUTES'" >&2
    exit 2
fi

mkdir -p "$OUT_DIR"

SOURCE_DIRS=(
    "$HOME/Dropbox/Screenshots"
    "$HOME/Dropbox/Records"
    "$HOME/Library/CloudStorage/Dropbox/Screenshots"
    "$HOME/Library/CloudStorage/Dropbox/Records"
)

# Track checksums for dedup.
#
# A PLAIN array plus a linear scan, deliberately NOT an associative array:
# ``declare -A`` is bash 4.0 and ``[[ -v arr[key] ]]`` is bash 4.2, and on macOS
# ``/bin/bash`` (3.2.57) both are PARSE errors. The previous
# ``declare -A ... || SEEN_CHECKSUMS=""`` looked like a graceful degradation but
# could never run: 3.2 rejects the file before executing any line of it, so a
# runtime fallback cannot rescue a parse error (hstack#1589). The set is one
# checksum per recent screenshot, so a linear scan costs nothing measurable.
SEEN_CHECKSUMS=()

# The checksum tool is chosen ONCE, by availability, and its failure is the
# failure of THIS file rather than of a fallback that was never going to run.
#
# ``md5 -q "$f" 2>/dev/null || md5sum "$f" | cut -d' ' -f1`` hid every macOS
# ``md5`` error -- permission denied, an I/O error, a file that vanished --
# and then reported whatever the absent-on-macOS ``md5sum`` said instead, so
# the diagnostic named the wrong tool and never named the file
# (hstack#1592 review).
_checksum_tool() {
    if command -v md5 >/dev/null 2>&1; then
        printf 'md5'
    elif command -v md5sum >/dev/null 2>&1; then
        printf 'md5sum'
    else
        echo "ERROR: neither md5 nor md5sum is available; cannot de-duplicate screenshots" >&2
        return 1
    fi
}

_checksum_of() {
    local file="$1" tool out
    tool="$(_checksum_tool)" || return 1
    case "$tool" in
        md5) out="$(md5 -q "$file")" || { echo "ERROR: md5 failed for $file" >&2; return 1; } ;;
        *) out="$(md5sum "$file")" || { echo "ERROR: md5sum failed for $file" >&2; return 1; }
           out="${out%% *}" ;;
    esac
    if [ -z "$out" ]; then
        echo "ERROR: $tool produced an empty checksum for $file" >&2
        return 1
    fi
    printf '%s' "$out"
}

_checksum_already_seen() {
    local candidate="$1" seen
    # ``${arr+"${arr[@]}"}`` — not a bare ``"${arr[@]}"`` — because bash 3.2
    # under ``set -u`` treats expanding an EMPTY array as an unbound variable
    # (hstack#1325), which would abort on the very first file.
    for seen in ${SEEN_CHECKSUMS+"${SEEN_CHECKSUMS[@]}"}; do
        if [ "$seen" = "$candidate" ]; then
            return 0
        fi
    done
    return 1
}

found=0
find_tmp_files=()

cleanup_find_tmp_files() {
    # ``${arr+"${arr[@]}"}`` — same guard as ``_checksum_already_seen`` above,
    # for the same bash 3.2 / ``set -u`` reason (hstack#1325). This trap fires on
    # EVERY exit, including the no-source-dirs path where the loop below
    # ``continue``s past every directory and the array is still empty: a bare
    # ``"${find_tmp_files[@]}"`` aborts the trap with ``unbound variable`` and
    # turns the intended no-results SUCCESS into exit status 1. ``rm -f`` with
    # zero operands is a documented no-op that exits 0.
    rm -f ${find_tmp_files+"${find_tmp_files[@]}"}
}
trap cleanup_find_tmp_files EXIT

for src_dir in "${SOURCE_DIRS[@]}"; do
    [ -d "$src_dir" ] || continue

    find_tmp="$(mktemp "${TMPDIR:-/tmp}/loseit-screenshots-find.XXXXXX")"
    find_tmp_files+=("$find_tmp")
    if ! find "$src_dir" -maxdepth 1 -type f \( -name "*.png" -o -name "*.jpg" -o -name "*.jpeg" -o -name "*.mov" -o -name "*.mp4" \) -mmin "-${MINUTES}" -print0 > "$find_tmp"; then
        exit 1
    fi

    while IFS= read -r -d '' file; do
        [ -f "$file" ] || continue

        basename="$(basename "$file")"

        if ! checksum="$(_checksum_of "$file")"; then
            exit 1
        fi

        if _checksum_already_seen "$checksum"; then
            continue
        fi
        SEEN_CHECKSUMS+=("$checksum")

        ext="${basename##*.}"
        ts=$(echo "$basename" | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}' | head -1 || true)
        tm=$(echo "$basename" | grep -oE '[0-9]{2}\.[0-9]{2}\.[0-9]{2}' | head -1 || true)
        if [ -n "$ts" ] && [ -n "$tm" ]; then
            safe_name="screenshot_${ts}_${tm//./-}.${ext}"
        else
            safe_name="file_${checksum:0:8}.${ext}"
        fi

        cp -f "$file" "$OUT_DIR/$safe_name"
        echo "$OUT_DIR/$safe_name"
        found=$((found + 1))

    done < "$find_tmp"
done

if [ "$found" -eq 0 ]; then
    echo "No screenshots or recordings found in the last ${MINUTES} minutes." >&2
    echo "Checked:" >&2
    for src_dir in "${SOURCE_DIRS[@]}"; do
        echo "  $src_dir" >&2
    done
    exit 0
fi

echo "" >&2
echo "Found $found file(s) from the last ${MINUTES} minutes in $OUT_DIR" >&2

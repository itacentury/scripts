#!/usr/bin/env bash
#
# reduce_subtitles.sh
#
# Removes unwanted embedded subtitle tracks from MKV, MP4 and M4V files.
# All other file types in the library are ignored.
# Uses stream copy only (no re-encoding, no quality loss).
# Keeps: all video, all audio, attachments (fonts), chapters, metadata,
#        and subtitle tracks whose language is listed in KEEP_LANGS.
# Removes: every other subtitle track, including untagged/undefined ones.
# Files that already contain only wanted subtitles (or none) are left untouched.
# Originals are moved to a backup directory (keeping the folder structure).
#
# Usage:
#   ./reduce_subtitles.sh <library_dir> <backup_dir>
#   DRY_RUN=1 ./reduce_subtitles.sh <library_dir> <backup_dir>    # only report, change nothing
#
# Settings (override via environment variables):
#   KEEP_LANGS  subtitle languages to keep          default: "ger deu de eng en"
#   DRY_RUN     1 = only list what would be changed                         default: 0
#
# Example:
#   KEEP_LANGS="ger deu eng" ./reduce_subtitles.sh /media/tv /media/backup_tv

set -euo pipefail

KEEP_LANGS="${KEEP_LANGS:-ger deu de eng en}"
DRY_RUN="${DRY_RUN:-0}"

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <library_dir> <backup_dir>" >&2
  exit 1
fi

for cmd in ffmpeg ffprobe realpath; do
  command -v "$cmd" >/dev/null || { echo "Error: '$cmd' not found." >&2; exit 1; }
done

[[ -d "$1" ]] || { echo "Error: library dir '$1' does not exist." >&2; exit 1; }
mkdir -p "$2"
SRC="$(realpath "$1")"
BACKUP="$(realpath "$2")"

if [[ "$BACKUP" == "$SRC" || "$BACKUP" == "$SRC"/* ]]; then
  echo "Error: backup dir must NOT be inside the library dir (Emby would show duplicates)." >&2
  exit 1
fi

# Lowercased set of wanted languages; tags are compared case-insensitively.
declare -A keep_set=()
for l in $KEEP_LANGS; do keep_set["${l,,}"]=1; done

tmp=""
cleanup() { [[ -n "$tmp" && -f "$tmp" ]] && rm -f -- "$tmp"; }
trap 'cleanup; echo; echo "Aborted." >&2; exit 130' INT TERM

processed=0; unchanged=0; failed=0

while IFS= read -r -d '' f; do
  rel="${f#"$SRC"/}"

  # Decide per subtitle stream in bash and select kept ones by absolute index,
  # so counting and ffmpeg's selection can never disagree.
  # ffmpeg mapping: take everything, drop all subtitles, then add back the kept ones.
  total=0; keep=0
  map_args=(-map 0 -map -0:s)
  while IFS=, read -r idx lang; do
    [[ -n "$idx" ]] || continue
    total=$((total + 1))
    [[ -n "$lang" && -n "${keep_set[${lang,,}]:-}" ]] || continue
    keep=$((keep + 1))
    map_args+=(-map "0:${idx}")
  done < <(ffprobe -v error -select_streams s \
             -show_entries stream=index:stream_tags=language \
             -of csv=p=0 "$f" </dev/null || true)

  # Nothing to remove (no subtitles, or only wanted ones) -> leave file alone
  if (( total == keep )); then
    unchanged=$((unchanged + 1))
    continue
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    echo "WOULD $rel  ($total -> $keep subtitle tracks)"
    processed=$((processed + 1))
    continue
  fi

  echo "DO    $rel  ($total -> $keep subtitle tracks)"
  ext="${f##*.}"
  case "${ext,,}" in
    mkv)     fmt=(-f matroska) ;;
    mp4|m4v) fmt=(-f mp4 -movflags +faststart) ;;
  esac

  tmp="$f.tmp"
  if ffmpeg -nostdin -hide_banner -v error -y -i "$f" "${map_args[@]}" \
        -c copy "${fmt[@]}" "$tmp" && [[ -s "$tmp" ]]; then
    mkdir -p "$BACKUP/$(dirname "$rel")"
    mv -- "$f" "$BACKUP/$rel"
    mv -- "$tmp" "$f"
    tmp=""
    processed=$((processed + 1))
  else
    echo "FAIL  $rel  (original left untouched)" >&2
    cleanup; tmp=""
    failed=$((failed + 1))
  fi
done < <(find "$SRC" -type f \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' \) -print0)

echo
echo "Summary:"
if [[ "$DRY_RUN" == "1" ]]; then
  echo "  would process:           $processed"
else
  echo "  processed:               $processed"
fi
echo "  already clean (skipped): $unchanged"
echo "  failed:                  $failed"

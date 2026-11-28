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
#
# Requires: bash >= 4.4, GNU coreutils, ffmpeg/ffprobe, flock.

set -euo pipefail

# 4.4+: associative arrays, ${x,,} and empty "${arr[@]}" under set -u.
(( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 404 )) \
  || { echo "Error: bash >= 4.4 required." >&2; exit 1; }

KEEP_LANGS="${KEEP_LANGS:-ger deu de eng en}"
DRY_RUN="${DRY_RUN:-0}"

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <library_dir> <backup_dir>" >&2
  exit 1
fi

for cmd in ffmpeg ffprobe flock realpath; do
  command -v "$cmd" >/dev/null || { echo "Error: '$cmd' not found." >&2; exit 1; }
done

[[ -d "$1" ]] || { echo "Error: library dir '$1' does not exist." >&2; exit 1; }
SRC="$(realpath "$1")"
BACKUP="$(realpath -m "$2")"

if [[ "$BACKUP" == "$SRC" || "$BACKUP" == "$SRC"/* ]]; then
  echo "Error: backup dir must NOT be inside the library dir (Emby would show duplicates)." >&2
  exit 1
fi
if [[ "$SRC" == "$BACKUP"/* ]]; then
  echo "Error: library dir must NOT be inside the backup dir." >&2
  exit 1
fi

# Lock the library dir itself: no lock file, released by the kernel on exit.
exec 9<"$SRC"
flock -n 9 || { echo "Error: another run is active on '$SRC'." >&2; exit 1; }

[[ "$DRY_RUN" == "1" ]] || mkdir -p -- "$BACKUP"

# Lowercased set of wanted languages; tags are compared case-insensitively.
declare -A keep_set=()
for l in $KEEP_LANGS; do keep_set["${l,,}"]=1; done

tmp=""; part=""
cleanup() {
  [[ -n "$tmp" ]] && rm -f -- "$tmp"
  [[ -n "$part" ]] && rm -f -- "$part"
  return 0
}
trap cleanup EXIT
trap 'echo; echo "Aborted." >&2; exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Puts a copy of $1 at $2 without touching $1. Hard link when on the same filesystem
# (instant, no extra space); otherwise copy to a .part file and rename it, so an
# interrupted copy never looks like a complete backup.
backup_copy() {
  ln -- "$1" "$2" 2>/dev/null && return 0
  part="$2.part"
  # ln instead of mv: fails atomically if the target exists, so a backup is never overwritten.
  cp -p -- "$1" "$part" && ln -- "$part" "$2" || return 1
  rm -f -- "$part"; part=""
}

# Max allowed duration difference (seconds) between original and new file.
DURATION_TOLERANCE=2

# Prints "<video> <audio> <subtitle> <duration|NA>" for a file.
probe_summary() {
  ffprobe -v error -show_entries stream=codec_type:format=duration \
          -of default=nw=1:nk=1 "$1" </dev/null \
    | awk '/^video$/{v++} /^audio$/{a++} /^subtitle$/{s++} /^[0-9.]+$/{d=$0}
           END{printf "%d %d %d %s\n", v, a, s, (d == "" ? "NA" : d)}'
}

# Checks the remuxed file $2 against the original $1: same video/audio track counts,
# exactly $3 subtitle tracks, and about the same duration.
verify_output() {
  local sv sa ss sd ov oa os od
  read -r sv sa ss sd < <(probe_summary "$1")
  read -r ov oa os od < <(probe_summary "$2")
  if (( ov != sv || oa != sa )); then
    echo "      check: video/audio tracks $sv/$sa -> $ov/$oa" >&2; return 1
  fi
  if (( os != $3 )); then
    echo "      check: expected $3 subtitle tracks, got $os" >&2; return 1
  fi
  [[ "$sd" == NA || "$od" == NA ]] && return 0
  awk -v a="$sd" -v b="$od" -v t="$DURATION_TOLERANCE" \
      'BEGIN { d = a - b; if (d < 0) d = -d; exit !(d <= t) }' && return 0
  echo "      check: duration ${sd}s -> ${od}s" >&2
  return 1
}

processed=0; unchanged=0; failed=0

while IFS= read -r -d '' f; do
  rel="${f#"$SRC"/}"

  ext="${f##*.}"
  case "${ext,,}" in
    mkv)     fmt=(-f matroska) ;;
    mp4|m4v) fmt=(-f mp4 -movflags +faststart) ;;
    *)
      echo "FAIL  $rel  (unsupported extension)" >&2
      failed=$((failed + 1))
      continue ;;
  esac

  # Decide per subtitle stream in bash and select kept ones by absolute index,
  # so counting and ffmpeg's selection can never disagree.
  # ffmpeg mapping: take everything, then drop each unwanted subtitle by index (keeps original order).
  # Probe into a variable first: a process substitution would hide ffprobe's exit status.
  if ! probe="$(ffprobe -v error -select_streams s \
                  -show_entries stream=index:stream_tags=language \
                  -of csv=p=0 "$f" </dev/null)"; then
    echo "FAIL  $rel  (unreadable, ffprobe failed)" >&2
    failed=$((failed + 1))
    continue
  fi

  total=0; keep=0
  map_args=(-map 0)
  while IFS=, read -r idx lang; do
    [[ -n "$idx" ]] || continue
    total=$((total + 1))
    if [[ -n "$lang" && -n "${keep_set[${lang,,}]:-}" ]]; then
      keep=$((keep + 1))
    else
      map_args+=(-map "-0:${idx}")
    fi
  done <<< "$probe"

  # Nothing to remove (no subtitles, or only wanted ones) -> leave file alone
  if (( total == keep )); then
    unchanged=$((unchanged + 1))
    continue
  fi

  # Never overwrite an earlier backup (e.g. same name, re-downloaded file).
  dest="$BACKUP/$rel"
  if [[ -e "$dest" ]]; then
    echo "FAIL  $rel  (backup already exists: $dest)" >&2
    failed=$((failed + 1))
    continue
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    echo "WOULD $rel  ($total -> $keep subtitle tracks)"
    processed=$((processed + 1))
    continue
  fi

  echo "DO    $rel  ($total -> $keep subtitle tracks)"

  # Backup first, then swap in the new file with a same-directory rename (atomic),
  # so the library path always holds either the old or the new file.
  # Inside the if-chain set -e is suspended: any failing step lands in FAIL.
  tmp="$f.tmp"
  if ffmpeg -nostdin -hide_banner -v error -y -i "$f" "${map_args[@]}" \
        -c copy "${fmt[@]}" "$tmp" && [[ -s "$tmp" ]] \
     && verify_output "$f" "$tmp" "$keep" \
     && chown --reference="$f" -- "$tmp" \
     && chmod --reference="$f" -- "$tmp" \
     && mkdir -p -- "$(dirname -- "$dest")" \
     && backup_copy "$f" "$dest" \
     && mv -f -- "$tmp" "$f"; then
    tmp=""
    processed=$((processed + 1))
  else
    echo "FAIL  $rel  (original left untouched)" >&2
    cleanup; tmp=""; part=""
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

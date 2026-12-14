#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# check_video_resolution.sh
#
# Lists all videos in a library below a minimum resolution (default 1080p).
# Read-only: no file is changed.
# A video counts as large enough if its long side is at least --min-width pixels OR its
# short side at least --min-height pixels, so wide-screen films (e.g. 1920x800) count as
# Full HD, and portrait videos (e.g. 720x1280) are judged like their landscape equivalent.
# The larger of the two minimums always applies to the long side, so -W 1080 -H 1920 means
# the same as -W 1920 -H 1080.
# Both minimums allow CROP_TOLERANCE percent less, so encodes with borders cropped on both
# axes (e.g. 1904x800) still count.
# Only the first real video track is checked; attached pictures (cover art) are ignored.
# Checked file types: mkv mp4 m4v avi mov wmv ts m2ts webm mpg mpeg flv (any case).
# Symlinks to video files are checked; symlinked directories are not followed. A symlink
# whose target cannot be reached is reported as FAIL with the cause: broken symlink, symlink
# loop, or e.g. no permission to enter the target's folder. A symlink or hard link to a video
# already listed (same device and inode) is skipped, so each video appears once.
# Output, one line per file, paths relative to <library_dir>:
#   LOW   <file>  (<width>x<height>)       below the minimum (stdout)
#   FAIL  <file>  (<reason>)               unreadable, no video track, a video track of
#                                          unknown resolution, a symlink whose target
#                                          cannot be reached, or a file that vanished
#                                          during the scan (stderr)
# Messages from probing a file are printed as "note: <file>: <message>" (stderr) before its
# FAIL line; with -v also for files that were read fine (e.g. a missing chapter track).
# Control characters in names (e.g. a newline) are printed as "?".
#
# Usage:
#   ./check_video_resolution.sh [-W N] [-H N] [-v] [-L PATH|--no-log] <library_dir>
#
# Options:
#   -W, --min-width N     minimum long side in pixels (default 1920, at most 999999)
#   -H, --min-height N    minimum short side in pixels (default 1080, at most 999999)
#   -v, --verbose         print probe messages for every file, not only for failed ones
#   -L, --log-file PATH   also write all output to PATH (appended)
#                         default: logs/check_video_resolution_<date>_<time>_<pid>.log
#                         next to this script (the newest LOG_KEEP logs are kept, see -h;
#                         if that folder is not writable, the run continues without a
#                         log with a warning); stdout and stderr stay separate, so in the
#                         log their lines may be slightly out of order
#       --no-log          write no log file (the last of -L and --no-log wins)
#   -h, --help            show usage
# No environment variables are read; all configuration is done via options.
#
# Exit status: 0 = all files readable, 1 = at least one file failed or a usage/setup error.
#
# Example:
#   ./check_video_resolution.sh /media/movies
#   ./check_video_resolution.sh -W 1280 -H 720 /media/tv     # list videos below 720p
#
# Requires: bash >= 4.4, GNU coreutils >= 8.24, GNU sed, GNU findutils, ffprobe (ffmpeg), jq,
#           flock.
# See README.md for setup.

set -euo pipefail

# 4.4+: empty "${arr[@]}" under set -u.
(( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 404 )) \
  || { echo "Error: bash >= 4.4 required." >&2; exit 1; }

# External tools run under a UTF-8 locale (repo convention, see docs/code-style.md).
# C.UTF-8 keeps C's number formatting and collation.
if command -v locale >/dev/null && [[ "$(locale charmap 2>/dev/null)" != UTF-8 ]] \
   && [[ "$(LC_ALL=C.UTF-8 locale charmap 2>/dev/null)" == UTF-8 ]]; then
  export LC_ALL=C.UTF-8
fi

MIN_WIDTH=1920
MIN_HEIGHT=1080
VERBOSE=0
LOG_FILE=""
NO_LOG=0
LOG_KEEP=30   # newest default log files kept (current included)
# Percent a side may fall short of its minimum: encodes often crop a few black pixels on
# every edge (1920x1080 -> 1904x800), which should not make them count as low.
CROP_TOLERANCE=5

usage() {
  cat <<EOF
Usage: $0 [-W N] [-H N] [-v] [-L PATH|--no-log] <library_dir>
  Lists videos whose long side is below --min-width AND short side below --min-height,
  each with a tolerance of $CROP_TOLERANCE% for cropped borders. The larger value always
  applies to the long side, so -W 1080 -H 1920 equals -W 1920 -H 1080.
  -W, --min-width N     minimum long side in pixels (default 1920, at most 999999)
  -H, --min-height N    minimum short side in pixels (default 1080, at most 999999)
  -v, --verbose         print probe messages for every file, not only for failed ones
  -L, --log-file PATH   also write all output to PATH (appended); default:
                        logs/check_video_resolution_<date>_<time>_<pid>.log next to this
                        script (newest $LOG_KEEP logs kept; not writable = warning, no log);
                        in the log, stdout and stderr lines may be slightly out of order
      --no-log          write no log file (the last of -L and --no-log wins)
  -h, --help            show this help
EOF
}

orig_args=("$@")
while (( $# )); do
  case "$1" in
    -W|--min-width)
      (( $# >= 2 )) || { echo "Error: $1 needs an argument." >&2; usage >&2; exit 1; }
      MIN_WIDTH="$2"; shift 2 ;;
    --min-width=*) MIN_WIDTH="${1#*=}"; shift ;;
    -H|--min-height)
      (( $# >= 2 )) || { echo "Error: $1 needs an argument." >&2; usage >&2; exit 1; }
      MIN_HEIGHT="$2"; shift 2 ;;
    --min-height=*) MIN_HEIGHT="${1#*=}"; shift ;;
    -v|--verbose) VERBOSE=1; shift ;;
    -L|--log-file)
      (( $# >= 2 )) || { echo "Error: $1 needs an argument." >&2; usage >&2; exit 1; }
      LOG_FILE="$2"; NO_LOG=0; shift 2 ;;
    --log-file=*) LOG_FILE="${1#*=}"; NO_LOG=0; shift ;;
    --no-log)     NO_LOG=1; LOG_FILE=""; shift ;;
    -h|--help)    usage; exit 0 ;;
    --)           shift; break ;;
    -*)           echo "Error: unknown option '$1'." >&2; usage >&2; exit 1 ;;
    *)            break ;;
  esac
done

# At most 6 digits: larger values would overflow bash arithmetic and silently match nothing.
[[ "$MIN_WIDTH" =~ ^[1-9][0-9]{0,5}$ ]] \
  || { echo "Error: --min-width needs a positive integer up to 999999." >&2; exit 1; }
[[ "$MIN_HEIGHT" =~ ^[1-9][0-9]{0,5}$ ]] \
  || { echo "Error: --min-height needs a positive integer up to 999999." >&2; exit 1; }
# Ordered like the video's sides, so portrait minimums (-W 1080 -H 1920) work too.
MIN_LONG=$(( MIN_WIDTH > MIN_HEIGHT ? MIN_WIDTH : MIN_HEIGHT ))
MIN_SHORT=$(( MIN_WIDTH > MIN_HEIGHT ? MIN_HEIGHT : MIN_WIDTH ))

if [[ $# -ne 1 ]]; then
  usage >&2
  exit 1
fi

for cmd in ffprobe jq flock realpath; do
  command -v "$cmd" >/dev/null && continue
  hint=""
  [[ $cmd == ffprobe ]] && hint=" (install the ffmpeg package)"
  echo "Error: '$cmd' not found$hint." >&2; exit 1
done

# Checked before logging starts, so a mistyped path leaves no log behind.
[[ -d "$1" ]] || { echo "Error: library dir '$1' does not exist." >&2; exit 1; }
SRC="$(realpath -- "$1")"

# All further output also goes to the log file. The logger ignores INT/TERM/HUP, so it
# still records "Aborted." on Ctrl-C; sed keeps only the final state of \r progress lines.
# The logger (finish_log, log_sink, the fd-7 lock handshake, the EXIT trap) is copied in
# reduce_subtitles.sh: the blocks between the "shared logger" markers must stay identical
# (tests/test_shell_logger.py checks this).
# >>> shared logger
logging=0
# shellcheck disable=SC2329  # check_video_resolution.sh calls it only via traps
finish_log() {   # <exit status>
  (( logging )) || return 0
  echo "=== $(date '+%F %T') end: exit status $1"
  # Closing the pipes ends the loggers; wait so their last lines appear before the prompt.
  # bash < 5.1 cannot wait for an earlier process substitution, so the loggers are
  # awaited via the shared lock they inherited on fd 7 (a private temp file): the
  # exclusive lock is granted once tee and sed, the only holders, are done.
  exec 1>&3 2>&4
  flock -x -w 10 "$log_lock" true 2>/dev/null || true
  rm -f -- "$log_lock"
  logging=0
}
default_log=0
# <<< shared logger
if (( ! NO_LOG )); then
  if [[ -z "$LOG_FILE" ]]; then
    default_log=1
    # The PID keeps runs started in the same second from sharing (and deleting) one log.
    LOG_FILE="$(dirname -- "$(realpath -- "$0")")/logs/check_video_resolution_$(date +%F_%H-%M-%S)_$$.log"
  fi
  # >>> shared logger
  if ! { mkdir -p -- "$(dirname -- "$LOG_FILE")" && : >>"$LOG_FILE"; } 2>/dev/null; then
    (( default_log )) || { echo "Error: cannot write log file '$LOG_FILE'." >&2; exit 1; }
    # The default location may be read-only (system install, other user); not fatal.
    echo "Warning: cannot write log file '$LOG_FILE'; continuing without a log" \
         "(use -L PATH or --no-log)." >&2
    NO_LOG=1
  fi
fi
if (( ! NO_LOG )); then
  exec 3>&1 4>&2
  # One logger per stream, so stderr stays on the original stderr (fd 4) and stdout on the
  # original stdout (fd 3); both append to the log, so their lines may interleave slightly
  # out of order. A separate sh: bash does not keep trap '' INT for commands run from a
  # process substitution. tee writes via the inherited fd, never via /dev/fd/3: on Linux
  # that path re-opens (and truncates) a redirected file. /dev/fd/5 is the pipe to sed.
  # shellcheck disable=SC2016  # expanded later by sh -c, not here
  log_sink='trap "" INT TERM HUP
            { tee --output-error=warn /dev/fd/5 >&"$2"; } 5>&1 |
              sed -u "s/\r\$//; s/.*\r//" >>"$1"'
  # stderr logger first, so it does not hold the stdout pipe open.
  # A private lock file, shared-locked before the loggers start so they inherit it
  # (see finish_log); closed again here so other children do not hold it.
  log_lock="$(mktemp)"
  exec 7>"$log_lock"
  flock -s 7
  exec 2> >(exec sh -c "$log_sink" sh "$LOG_FILE" 4)
  exec > >(exec sh -c "$log_sink" sh "$LOG_FILE" 3)
  exec 7>&-
  logging=1
  # Replaced by on_exit (which calls finish_log) once the main setup is done.
  trap 'finish_log $?' EXIT
  cmdline="$(printf "%q " "$0" "${orig_args[@]}")"
  echo "=== $(date "+%F %T") start: ${cmdline% }"
  echo "Log file: $LOG_FILE"
fi
# <<< shared logger

if (( ! NO_LOG && default_log )); then
  # Each run holds a shared lock on its own log until it exits; pruning removes a log only
  # under an exclusive lock, so the log of a run still in progress is kept, however many
  # runs started after it. Opened after the loggers started, so they do not inherit it.
  exec 8>>"$LOG_FILE"
  flock -s 8
  # Names start with the date, so glob order is roughly oldest first (within one second
  # they sort by PID as a string). Only the script's own log folder is pruned, never a
  # directory given with -L.
  old_logs=("$(dirname -- "$LOG_FILE")"/check_video_resolution_*.log)
  if (( ${#old_logs[@]} > LOG_KEEP )); then
    for old_log in "${old_logs[@]:0:${#old_logs[@]}-LOG_KEEP}"; do
      [[ "$old_log" != "$LOG_FILE" ]] || continue
      flock -n -x "$old_log" rm -f -- "$old_log" 2>/dev/null || true
    done
  fi
fi

file_list="$(mktemp)"
probe_err="$(mktemp)"
# shellcheck disable=SC2329  # invoked via trap EXIT
on_exit() {
  local rc=$?
  rm -f -- "$file_list" "$probe_err"
  finish_log "$rc"
}
trap on_exit EXIT
trap 'echo; echo "Aborted." >&2; exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Prints "<width> <height>" of the first video track of $1 that is not an attached picture
# ("V" instead of "v"), or nothing if there is none. A dimension ffprobe cannot read
# (damaged or unsupported stream) is printed as 0.
probe_resolution() {
  local json
  json="$(ffprobe -v error -select_streams V:0 -show_entries stream=width,height \
                  -of json "$1" </dev/null)" || return 1
  jq -r '.streams[0] // empty | "\(.width // 0) \(.height // 0)"' <<< "$json"
}

echo "Minimum resolution: ${MIN_LONG}x${MIN_SHORT} (long OR short side is enough, ${CROP_TOLERANCE}% tolerance)"

checked=0; low=0; failed=0

# Listed completely first, so a find error is known before the summary.
find_ok=1
# -type l, not -xtype f: find (< 4.10) reports a symlink loop as an error; the loop below
# reports broken links and loops itself and skips links to anything but a file.
find "$SRC" \( -type f -o -type l \) \( \
       -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' -o \
       -iname '*.avi' -o -iname '*.mov' -o -iname '*.wmv' -o \
       -iname '*.ts'  -o -iname '*.m2ts' -o -iname '*.webm' -o \
       -iname '*.mpg' -o -iname '*.mpeg' -o -iname '*.flv' \
     \) -print0 >"$file_list" || find_ok=0
sort -z -o "$file_list" -- "$file_list"

# Keyed by device:inode, so hard links and symlinks to one video count once. Regular files
# are recorded first, so a video is listed under its own path rather than a symlink's, and
# among hard links under the first in sort order.
declare -A owner=() id_of=()
while IFS= read -r -d '' f; do
  [[ -L "$f" ]] && continue
  id="$(stat -c '%d:%i' -- "$f" 2>/dev/null)" || continue   # reported in the next pass
  id_of["$f"]="$id"
  [[ -n "${owner[$id]+x}" ]] || owner["$id"]="$f"
done <"$file_list"

while IFS= read -r -d '' f; do
  rel="${f#"$SRC"/}"
  rel="${rel//[[:cntrl:]]/?}"   # keeps one line per file, even for a newline in a name
  if [[ -L "$f" && ! -e "$f" ]]; then
    # Plain C keeps stat's message English, so the cause can be matched: glibc < 2.39 still
    # honours LANGUAGE under C.UTF-8. Only the suffix is matched, so the name's encoding
    # does not matter.
    err="$(LANGUAGE='' LC_ALL=C stat -L -c '' -- "$f" 2>&1 >/dev/null)" || true
    case "$err" in
      *": No such file or directory") reason="broken symlink" ;;
      *": Too many levels of symbolic links") reason="symlink loop" ;;
      *) reason="symlink target not reachable: ${err##*: }" ;;
    esac
    echo "FAIL  $rel  (${reason//[[:cntrl:]]/?})" >&2
    checked=$((checked + 1))
    failed=$((failed + 1))
    continue
  fi
  if [[ -L "$f" ]]; then
    [[ -f "$f" ]] || continue   # a link to a directory or other non-file
    id="$(stat -L -c '%d:%i' -- "$f" 2>/dev/null)" || id=""
  elif [[ -f "$f" ]]; then
    id="${id_of[$f]-}"          # empty if the first pass could not stat it
  else
    id=""
  fi
  # Removed or replaced since find listed it, e.g. while the library is reorganised.
  if [[ -z "$id" ]]; then
    echo "FAIL  $rel  (vanished during scan)" >&2
    checked=$((checked + 1))
    failed=$((failed + 1))
    continue
  fi
  if [[ -L "$f" ]]; then
    [[ -z "${owner[$id]+x}" ]] || continue
    owner["$id"]="$f"
  elif [[ "${owner[$id]}" != "$f" ]]; then
    continue
  fi
  checked=$((checked + 1))

  # Probe into a variable first: a process substitution would hide the exit status.
  # Its messages are re-printed with the relative name; the absolute path ffprobe puts in
  # front of some of them is removed whole, as it may contain a newline.
  probe_rc=0
  resolution="$(probe_resolution "$f" 2>"$probe_err")" || probe_rc=$?
  messages="$(<"$probe_err")"
  messages="${messages//"$f: "/}"
  reason=""
  if (( probe_rc != 0 )); then
    reason="unreadable, probe failed"
  elif [[ -z "$resolution" ]]; then
    reason="no video track"
  else
    read -r width height <<< "$resolution"
    if [[ ! "$width" =~ ^[1-9][0-9]*$ || ! "$height" =~ ^[1-9][0-9]*$ ]]; then
      reason="video track of unknown resolution"
    fi
  fi
  # ffprobe also reports harmless stream errors (e.g. a missing chapter track) of files it
  # reads fine; by default they are shown only to explain a FAIL.
  if [[ -n "$messages" ]] && { (( VERBOSE )) || [[ -n "$reason" ]]; }; then
    while IFS= read -r line; do
      echo "      note: $rel: $line" >&2
    done <<< "$messages"
  fi
  if [[ -n "$reason" ]]; then
    echo "FAIL  $rel  ($reason)" >&2
    failed=$((failed + 1))
    continue
  fi

  long=$(( width > height ? width : height ))
  short=$(( width > height ? height : width ))
  (( long * 100 < MIN_LONG * (100 - CROP_TOLERANCE)
     && short * 100 < MIN_SHORT * (100 - CROP_TOLERANCE) )) || continue
  echo "LOW   $rel  (${width}x${height})"
  low=$((low + 1))
done <"$file_list"

if (( ! find_ok )); then
  # find already printed the reason (e.g. permission denied).
  echo "FAIL  (find could not read the whole library; files there were not checked)" >&2
  failed=$((failed + 1))
fi

echo
echo "Summary:"
echo "  checked:                 $checked"
echo "  below minimum:           $low"
echo "  failed:                  $failed"

exit $(( failed > 0 ))

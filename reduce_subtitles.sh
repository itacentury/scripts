#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# reduce_subtitles.sh
#
# Removes unwanted embedded subtitle tracks from MKV, MP4 and M4V files.
# All other file types in the library are ignored.
# Remuxes only (no re-encoding, no quality loss): mkvmerge for MKV, ffmpeg for MP4/M4V.
# Keeps: all video, all audio, attachments (fonts), chapters, metadata,
#        and subtitle tracks whose language is in the --keep list.
# Removes: every other subtitle track, including ones tagged "und" (undefined),
#          and data tracks (timecode, QuickTime chapter text) in MP4/M4V;
#          chapters are rewritten from the chapter metadata.
#          MP4s with a timecode track make ffmpeg/ffprobe print "Valid timecode frame rate
#          must be specified"; this is harmless, the output is still correct.
#          Likewise "Referenced QT chapter track not found" (an MP4 points to a chapter track
#          that does not exist) is harmless. Messages from probing a file are printed as
#          "note: <file>: <message>".
# Note: an MKV track without a language element is English by Matroska definition
#       (mkvmerge reports "eng"), so it is kept when English is in the --keep list.
# Language codes: ISO 639-1, 639-2/B, 639-2/T or BCP 47 are accepted and normalised, so
#       "de", "deu" and "ger" are the same and also match regional tags like "de-AT".
#       A code with a subtag (e.g. "pt-BR") matches only that exact tag, which only MKV
#       files can carry (MP4 stores plain 3-letter codes). An unknown 2-letter code is an
#       error; a 3-letter code outside ISO 639-2 (e.g. "yue" or a typo) gives a warning.
# Files that already contain only wanted subtitles (or none) are left untouched.
# A rewritten file keeps the original's owner, group and mode where the filesystem allows
# it (a note is printed otherwise; a mode that would grant more access fails the file),
# but not its xattrs or ACLs (e.g. SELinux labels, NAS ACLs); its mtime becomes the time
# of the run.
# Originals are moved to a backup directory (keeping the folder structure), unless
# --no-backup is given: then originals are replaced (still only after a successful check).
# If a backup with the same name already exists (e.g. from an earlier run), the next free
# name a.~1~.mkv, a.~2~.mkv, ... is used.
# Files with other hard links (e.g. a seeding torrent copy) are skipped unless
# --break-hardlinks is given: replacing them would break the link and double the used space.
# Note: a SIGKILL or power loss after a cross-filesystem backup copy but before the swap
#       leaves a backup of an unchanged file; the next run backs the file up again under
#       a numbered name, so the leftover is a redundant copy that can be deleted.
#       A temporary X.mkv.reduce-subs.tmp left next to X.mkv by such an abort is removed
#       on the next run.
#
# Usage:
#   ./reduce_subtitles.sh [-n] [-v] [-k LANGS] [-m N] [-l PATH] [-L PATH|--no-log] [-H] <library_dir> <backup_dir>
#   ./reduce_subtitles.sh [-n] [-v] [-k LANGS] [-m N] [-l PATH] [-L PATH|--no-log] [-H] -B <library_dir>
#
# Options:
#   -n, --dry-run         only list what would be changed, change nothing (except
#                         writing the log file)
#   -k, --keep LANGS      space- or comma-separated subtitle languages to keep (empty = remove all)
#                         default: "ger eng"
#   -m, --min-remove N    only process files with at least N unwanted subtitle tracks
#                         (default 1); remuxing rewrites the whole file, so a higher value
#                         skips files where only a few small tracks would go; such
#                         files are only counted in the summary (listed with -v)
#   -v, --verbose         also list each file skipped by --min-remove
#   -B, --no-backup       keep no backup of the originals (no <backup_dir> argument)
#   -H, --break-hardlinks also process files with other hard links (breaks those links)
#   -l, --lock-file PATH  lock file path (default /tmp/reduce_subtitles.lock)
#   -L, --log-file PATH   also write all output to PATH (appended)
#                         default: logs/reduce_subtitles_<date>_<time>_<pid>[_dry-run].log
#                         next to this script (the newest LOG_KEEP real-run and
#                         LOG_KEEP dry-run logs are kept, see -h; pruned by real runs
#                         only; a run blocked by the lock keeps none; if that folder is
#                         not writable, the run continues without a log with a
#                         warning); stdout and stderr stay separate, so in the log
#                         their lines may be slightly out of order
#       --no-log          write no log file (the last of -L and --no-log wins)
#   -h, --help            show usage
# No environment variables are read; all configuration is done via options.
#
# Exit status: 0 = all files ok, 1 = at least one file failed or a usage/setup error.
#
# Example:
#   ./reduce_subtitles.sh -k "de en fr" /media/tv /media/backup_tv
#   ./reduce_subtitles.sh -n /media/tv /media/backup_tv        # only report
#   ./reduce_subtitles.sh -k "" /media/tv /media/backup_tv     # remove all subtitles
#   ./reduce_subtitles.sh -B /media/tv                         # no backups
#
# Requires: bash >= 4.4, GNU coreutils >= 8.24, GNU sed, ffmpeg/ffprobe, mkvmerge (mkvtoolnix),
#           jq, flock.
# Optional: pkill (procps); without it, an early exit during a large library may take up
#           to 10 s longer.
# See README.md for setup.

set -euo pipefail

# 4.4+: associative arrays, ${x,,} and empty "${arr[@]}" under set -u.
(( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 404 )) \
  || { echo "Error: bash >= 4.4 required." >&2; exit 1; }

# mkvmerge decodes paths and encodes output with the locale's charset; in a non-UTF-8
# locale (e.g. C/POSIX) it cannot open non-ASCII paths and truncates its JSON.
# C.UTF-8 keeps C's number formatting and collation, so nothing else in the script
# changes. Without the locale command (e.g. Alpine/busybox on musl) the charset is
# UTF-8 by default, so there is usually nothing to fix.
# The warning is printed once logging has started, so unattended runs record it.
no_utf8_locale=0
if command -v locale >/dev/null && [[ "$(locale charmap 2>/dev/null)" != UTF-8 ]]; then
  if [[ "$(LC_ALL=C.UTF-8 locale charmap 2>/dev/null)" == UTF-8 ]]; then
    export LC_ALL=C.UTF-8
  else
    no_utf8_locale=1
  fi
fi

KEEP_LANGS="ger eng"
MIN_REMOVE=1
DRY_RUN=0
VERBOSE=0
NO_BACKUP=0
BREAK_HARDLINKS=0
LOCK_FILE=/tmp/reduce_subtitles.lock
LOG_FILE=""
NO_LOG=0
LOG_KEEP=30   # newest default log files kept per kind, real or dry run (current included)
# Script-specific, so the stale cleanup never deletes another tool's temp file.
TMP_SUFFIX=.reduce-subs.tmp

usage() {
  cat <<EOF
Usage: $0 [-n] [-v] [-k LANGS] [-m N] [-l PATH] [-L PATH|--no-log] [-H] <library_dir> <backup_dir>
       $0 [-n] [-v] [-k LANGS] [-m N] [-l PATH] [-L PATH|--no-log] [-H] -B <library_dir>
  -n, --dry-run         only list what would be changed, change nothing (except
                        writing the log file)
  -k, --keep LANGS      space- or comma-separated subtitle languages to keep (empty = remove all)
                        default: "ger eng"
                        ISO 639-1/-2 codes are equivalent ("de" = "deu" = "ger", also
                        matches "de-AT"); a code with subtag ("pt-BR") matches only exactly;
                        3-letter codes outside ISO 639-2 print a warning
  -m, --min-remove N    only process files with at least N unwanted subtitle tracks
                        (default 1); skipped files are only counted in the summary
                        (listed with -v)
  -v, --verbose         also list each file skipped by --min-remove
  -B, --no-backup       keep no backup of the originals (no <backup_dir> argument)
  -H, --break-hardlinks also process files with other hard links (breaks those links)
  -l, --lock-file PATH  lock file path (default /tmp/reduce_subtitles.lock)
  -L, --log-file PATH   also write all output to PATH (appended); default:
                        logs/reduce_subtitles_<date>_<time>_<pid>[_dry-run].log next to this
                        script (newest $LOG_KEEP real-run and $LOG_KEEP dry-run logs kept,
                        pruned by real runs only; a run blocked by the lock keeps none;
                        not writable = warning, no log);
                        in the log, stdout and stderr lines may be slightly out of order
      --no-log          write no log file (the last of -L and --no-log wins)
  -h, --help            show this help
EOF
}

orig_args=("$@")
while (( $# )); do
  case "$1" in
    -n|--dry-run) DRY_RUN=1; shift ;;
    -v|--verbose) VERBOSE=1; shift ;;
    -k|--keep)
      (( $# >= 2 )) || { echo "Error: $1 needs an argument." >&2; usage >&2; exit 1; }
      KEEP_LANGS="$2"; shift 2 ;;
    --keep=*)     KEEP_LANGS="${1#*=}"; shift ;;
    -m|--min-remove)
      (( $# >= 2 )) || { echo "Error: $1 needs an argument." >&2; usage >&2; exit 1; }
      MIN_REMOVE="$2"; shift 2 ;;
    --min-remove=*) MIN_REMOVE="${1#*=}"; shift ;;
    -B|--no-backup) NO_BACKUP=1; shift ;;
    -H|--break-hardlinks) BREAK_HARDLINKS=1; shift ;;
    -l|--lock-file)
      (( $# >= 2 )) || { echo "Error: $1 needs an argument." >&2; usage >&2; exit 1; }
      LOCK_FILE="$2"; shift 2 ;;
    --lock-file=*) LOCK_FILE="${1#*=}"; shift ;;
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

[[ "$MIN_REMOVE" =~ ^[1-9][0-9]*$ ]] \
  || { echo "Error: --min-remove needs a positive integer." >&2; exit 1; }

if [[ $# -ne $(( NO_BACKUP ? 1 : 2 )) ]]; then
  usage >&2
  exit 1
fi

for cmd in ffmpeg ffprobe mkvmerge jq flock realpath; do
  command -v "$cmd" >/dev/null && continue
  hint=""
  [[ $cmd == mkvmerge ]] && hint=" (install the mkvtoolnix package)"
  echo "Error: '$cmd' not found$hint." >&2; exit 1
done

# Checked before the log redirect below turns stderr into a pipe.
interactive=0
[[ -t 2 ]] && interactive=1

# All further output also goes to the log file. Set up before the lock fd 9 is opened, so
# the logger never holds the lock. The logger ignores INT/TERM/HUP, so it still records
# "Aborted." on Ctrl-C; sed keeps only the final state of \r progress lines.
# The logger (finish_log, log_sink, the fd-7 lock handshake, the EXIT trap) is copied in
# check_video_resolution.sh: the blocks between the "shared logger" markers must stay identical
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
    LOG_FILE="$(dirname -- "$(realpath -- "$0")")/logs/reduce_subtitles_$(date +%F_%H-%M-%S)_$$"
    (( DRY_RUN )) && LOG_FILE+="_dry-run"
    LOG_FILE+=".log"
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
if (( no_utf8_locale )); then
  echo "Warning: no UTF-8 locale available; files with non-ASCII paths will fail."
fi

# Language tags are normalised to ISO 639-2/B, the form mkvmerge reports; ffprobe returns
# whatever 3-letter code an MP4 stores (B or T). These are all 20 T codes that differ from B.
declare -A lang_t2b=(
  [sqi]=alb [hye]=arm [eus]=baq [mya]=bur [zho]=chi [ces]=cze [nld]=dut
  [fra]=fre [kat]=geo [deu]=ger [ell]=gre [isl]=ice [mkd]=mac [mri]=mao
  [msa]=may [fas]=per [ron]=rum [slk]=slo [bod]=tib [cym]=wel
)
# ISO 639-1 -> 639-2/B, all 184 codes as listed by 'mkvmerge --list-languages'. Hardcoded
# because mkvmerge truncates that list when no UTF-8 locale is available.
declare -A lang_1to2=(
  [aa]=aar [ab]=abk [ae]=ave [af]=afr [ak]=aka [am]=amh [an]=arg [ar]=ara [as]=asm
  [av]=ava [ay]=aym [az]=aze [ba]=bak [be]=bel [bg]=bul [bh]=bih [bi]=bis [bm]=bam
  [bn]=ben [bo]=tib [br]=bre [bs]=bos [ca]=cat [ce]=che [ch]=cha [co]=cos [cr]=cre
  [cs]=cze [cu]=chu [cv]=chv [cy]=wel [da]=dan [de]=ger [dv]=div [dz]=dzo [ee]=ewe
  [el]=gre [en]=eng [eo]=epo [es]=spa [et]=est [eu]=baq [fa]=per [ff]=ful [fi]=fin
  [fj]=fij [fo]=fao [fr]=fre [fy]=fry [ga]=gle [gd]=gla [gl]=glg [gn]=grn [gu]=guj
  [gv]=glv [ha]=hau [he]=heb [hi]=hin [ho]=hmo [hr]=hrv [ht]=hat [hu]=hun [hy]=arm
  [hz]=her [ia]=ina [id]=ind [ie]=ile [ig]=ibo [ii]=iii [ik]=ipk [io]=ido [is]=ice
  [it]=ita [iu]=iku [ja]=jpn [jv]=jav [ka]=geo [kg]=kon [ki]=kik [kj]=kua [kk]=kaz
  [kl]=kal [km]=khm [kn]=kan [ko]=kor [kr]=kau [ks]=kas [ku]=kur [kv]=kom [kw]=cor
  [ky]=kir [la]=lat [lb]=ltz [lg]=lug [li]=lim [ln]=lin [lo]=lao [lt]=lit [lu]=lub
  [lv]=lav [mg]=mlg [mh]=mah [mi]=mao [mk]=mac [ml]=mal [mn]=mon [mr]=mar [ms]=may
  [mt]=mlt [my]=bur [na]=nau [nb]=nob [nd]=nde [ne]=nep [ng]=ndo [nl]=dut [nn]=nno
  [no]=nor [nr]=nbl [nv]=nav [ny]=nya [oc]=oci [oj]=oji [om]=orm [or]=ori [os]=oss
  [pa]=pan [pi]=pli [pl]=pol [ps]=pus [pt]=por [qu]=que [rm]=roh [rn]=run [ro]=rum
  [ru]=rus [rw]=kin [sa]=san [sc]=srd [sd]=snd [se]=sme [sg]=sag [si]=sin [sk]=slo
  [sl]=slv [sm]=smo [sn]=sna [so]=som [sq]=alb [sr]=srp [ss]=ssw [st]=sot [su]=sun
  [sv]=swe [sw]=swa [ta]=tam [te]=tel [tg]=tgk [th]=tha [ti]=tir [tk]=tuk [tl]=tgl
  [tn]=tsn [to]=ton [tr]=tur [ts]=tso [tt]=tat [tw]=twi [ty]=tah [ug]=uig [uk]=ukr
  [ur]=urd [uz]=uzb [ve]=ven [vi]=vie [vo]=vol [wa]=wln [wo]=wol [xh]=xho [yi]=yid
  [yo]=yor [za]=zha [zh]=chi [zu]=zul
)
# ISO 639-2/B codes as listed by mkvmerge; the reserved range qaa-qtz is matched separately.
lang_639_2=" \
  aar abk ace ach ada ady afa afh afr ain aka akk alb
  ale alg alt amh ang anp apa ara arc arg arm arn arp
  art arw asm ast ath aus ava ave awa aym aze bad bai
  bak bal bam ban baq bas bat bej bel bem ben ber bho
  bih bik bin bis bla bnt bos bra bre btk bua bug bul
  bur byn cad cai car cat cau ceb cel cha chb che chg
  chi chk chm chn cho chp chr chu chv chy cmc cnr cop
  cor cos cpe cpf cpp cre crh crp csb cus cze dak dan
  dar day del den dgr din div doi dra dsb dua dum dut
  dyu dzo efi egy eka elx eng enm epo est ewe ewo fan
  fao fat fij fil fin fiu fon fre frm fro frr frs fry
  ful fur gaa gay gba gem geo ger gez gil gla gle glg
  glv gmh goh gon gor got grb grc gre grn gsw guj gwi
  hai hat hau haw heb her hil him hin hit hmn hmo hrv
  hsb hun hup iba ibo ice ido iii ijo iku ile ilo ina
  inc ind ine inh ipk ira iro ita jav jbo jpn jpr jrb
  kaa kab kac kal kam kan kar kas kau kaw kaz kbd kha
  khi khm kho kik kin kir kmb kok kom kon kor kos kpe
  krc krl kro kru kua kum kur kut lad lah lam lao lat
  lav lez lim lin lit lol loz ltz lua lub lug lui lun
  luo lus mac mad mag mah mai mak mal man mao map mar
  mas may mdf mdr men mga mic min mis mkh mlg mlt mnc
  mni mno moh mon mos mul mun mus mwl mwr myn myv nah
  nai nap nau nav nbl nde ndo nds nep new nia nic niu
  nno nob nog non nor nqo nso nub nwc nya nym nyn nyo
  nzi oci oji ori orm osa oss ota oto paa pag pal pam
  pan pap pau peo per phi phn pli pol pon por pra pro
  pus que raj rap rar roa roh rom rum run rup rus sad
  sag sah sai sal sam san sas sat scn sco sel sem sga
  sgn shn sid sin sio sit sla slo slv sma sme smi smj
  smn smo sms sna snd snk sog som son sot spa srd srn
  srp srr ssa ssw suk sun sus sux swa swe syc syr tah
  tai tam tat tel tem ter tet tgk tgl tha tib tig tir
  tiv tkl tlh tli tmh tog ton tpi tsi tsn tso tuk tum
  tup tur tut tvl twi tyv udm uga uig ukr umb und urd
  uzb vai ven vie vol vot wak wal war was wel wen wln
  wol xal xho yao yap yid yor ypk zap zbl zen zgh zha
  znd zul zun zxx zza "
lang_639_2="${lang_639_2//$'\n'/ }"

# Prints the canonical key of tag $1: primary subtag, lowercased, as ISO 639-2/B.
lang_key() {
  local k="${1,,}"
  k="${k%%-*}"
  k="${lang_1to2[$k]:-$k}"
  echo "${lang_t2b[$k]:-$k}"
}

# Set of wanted languages: canonical keys for plain codes, lowercased full tags for codes
# with a subtag (those match only exactly). Keys never contain "-", so both share one set.
declare -A keep_set=()
IFS=$', \t' read -ra keep_langs <<< "$KEEP_LANGS"
for l in "${keep_langs[@]}"; do
  [[ "$l" =~ ^[A-Za-z]{2,3}(-[A-Za-z0-9]+)*$ ]] \
    || { echo "Error: invalid language code '$l'." >&2; exit 1; }
  p="${l%%-*}"
  p="${p,,}"
  if [[ ${#p} == 2 && -z "${lang_1to2[$p]:-}" ]]; then
    echo "Error: unknown language code '$l'." >&2; exit 1
  fi
  p="${lang_t2b[$p]:-$p}"
  if [[ ${#p} == 3 && "$lang_639_2" != *" $p "* && "$p" != q[a-t][a-z] ]]; then
    echo "Warning: '$l' is not an ISO 639-2 code; only files tagged with exactly this" \
         "code will match (typo?)." >&2
  fi
  if [[ "$l" == *-* ]]; then
    keep_set["${l,,}"]=1
  else
    keep_set["$(lang_key "$l")"]=1
  fi
done
echo "Keeping subtitles: ${keep_langs[*]:-(none, all subtitles will be removed)}"
(( MIN_REMOVE > 1 )) \
  && echo "Min. tracks to remove: $MIN_REMOVE (files with fewer unwanted tracks are skipped)"
(( NO_BACKUP )) && echo "Backups: disabled (originals are replaced without a copy)"
(( BREAK_HARDLINKS )) && echo "Hard-linked files: processed (links to them will be broken)"

[[ -d "$1" ]] || { echo "Error: library dir '$1' does not exist." >&2; exit 1; }
SRC="$(realpath "$1")"
BACKUP=""
# "/" breaks the relative paths and the "$dir"/* containment checks below.
[[ "$SRC" != / ]] || { echo "Error: library dir must not be /." >&2; exit 1; }

if (( ! NO_BACKUP )); then
  BACKUP="$(realpath -m "$2")"
  [[ "$BACKUP" != / ]] || { echo "Error: backup dir must not be /." >&2; exit 1; }
  if [[ "$BACKUP" == "$SRC" || "$BACKUP" == "$SRC"/* ]]; then
    echo "Error: backup dir must NOT be inside the library dir (Emby would show duplicates)." >&2
    exit 1
  fi
  if [[ "$SRC" == "$BACKUP"/* ]]; then
    echo "Error: library dir must NOT be inside the backup dir." >&2
    exit 1
  fi
fi

# One global lock file on local disk: flock on an NFS library dir would need a write fd,
# and a global lock also blocks overlapping runs (e.g. /media/tv and /media/tv/Show).
# Opened read-only, so runs as other users can share it (fs.protected_regular); created
# with mode 644 regardless of the caller's umask. Use --lock-file with a shared path when
# runs may see different /tmp directories (e.g. a systemd service with PrivateTmp=).
lock="$LOCK_FILE"
[[ -e "$lock" ]] || (umask 022; : >>"$lock") 2>/dev/null || true
{ exec 9<"$lock"; } 2>/dev/null \
  || { echo "Error: cannot open lock file '$lock' (check its owner/mode, or use --lock-file)." >&2; exit 1; }
if ! flock -n 9; then
  echo "Error: another run is active (lock: $lock)." >&2
  # A default log holding only this message would push real logs out later.
  if (( default_log && ! NO_LOG )); then finish_log 1; rm -f -- "$LOG_FILE"; fi
  exit 1
fi

if (( ! NO_LOG && default_log && ! DRY_RUN )); then
  # Pruned only under the lock, so no other run can remove the log of the run in progress.
  # A dry run changes nothing but its own log, so real runs prune both kinds, each kept
  # separately. Names start with the date, so glob order is oldest first. Only the script's
  # own log folder is pruned, never a directory given with -L.
  for kind in 0 1; do
    old_logs=()
    for f in "$(dirname -- "$LOG_FILE")"/reduce_subtitles_*.log; do
      [[ "$f" == *_dry-run.log ]] && is_dry=1 || is_dry=0
      (( is_dry == kind )) && old_logs+=("$f")
    done
    if (( ${#old_logs[@]} > LOG_KEEP )); then
      rm -f -- "${old_logs[@]:0:${#old_logs[@]}-LOG_KEEP}" 2>/dev/null || true
    fi
  done
fi

[[ "$DRY_RUN" == "1" || -z "$BACKUP" ]] || mkdir -p -- "$BACKUP"

tmp=""; part=""; new_backup=""; backup_dest=""; find_pid=""
probe_err="$(mktemp)"
cleanup() {
  # A backup from this pass is redundant only before the swap (tmp still there).
  if [[ -n "$new_backup" && -n "$tmp" && -e "$tmp" ]]; then rm -f -- "$new_backup"; fi
  [[ -n "$tmp" ]] && rm -f -- "$tmp"
  [[ -n "$part" ]] && rm -f -- "$part"
  # Last, since the files removed above may sit in these folders.
  [[ -n "$backup_dest" ]] && prune_backup_dirs "$backup_dest"
  return 0
}
# cleanup also runs after a failed pass; this runs only once, at exit.
# shellcheck disable=SC2329  # invoked via trap EXIT
on_exit() {
  local rc=$?
  # A find blocked on a full pipe would keep the stderr logger open (see finish_log).
  # Matched as a child of this shell: find has usually exited long ago, and its PID may
  # already belong to an unrelated process. pkill is optional: if missing, this fails
  # silently and finish_log's 10 s timeout applies.
  [[ -z "$find_pid" ]] || pkill -P $$ -x find 2>/dev/null || true
  cleanup
  rm -f -- "$probe_err"
  finish_log "$rc"
}
trap on_exit EXIT
trap 'echo; echo "Aborted." >&2; exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Puts a copy of $1 at $2 without touching $1. Hard link when on the same filesystem
# (instant, no extra space); otherwise copy to a .part file and rename it, so an
# interrupted copy never looks like a complete backup.
backup_copy() {
  ln -- "$1" "$2" 2>/dev/null && return 0
  part="$2.part"
  # Plain copy, metadata best effort: FAT/exFAT/CIFS may refuse owner or mode.
  cp -- "$1" "$part" || return 1
  chown --reference="$1" -- "$part" 2>/dev/null || true
  chmod --reference="$1" -- "$part" 2>/dev/null || true
  touch -r "$1" -- "$part" 2>/dev/null || true
  # ln instead of mv: fails atomically if the target exists, so a backup is never overwritten.
  # Disks without hard links fall back to mv; safe because the lock rules out a second writer.
  ln -- "$part" "$2" 2>/dev/null || { [[ ! -e "$2" ]] && mv -- "$part" "$2"; } || return 1
  rm -f -- "$part"; part=""
}

# Removes the now empty folders between backup path $1 and $BACKUP, e.g. after a failed
# or aborted pass created them; rmdir leaves every non-empty folder alone.
prune_backup_dirs() {
  local d
  d="$(dirname -- "$1")"
  while [[ "$d" == "$BACKUP"/* ]] && rmdir -- "$d" 2>/dev/null; do
    d="$(dirname -- "$d")"
  done
}

# copy_owner and copy_mode take the file's name as $3 for their messages: with logging,
# stderr can land away from the file's DO line.

# Gives $2 the owner and group of $1. Without root the owner usually cannot be changed:
# keep at least the group if possible and warn instead of failing.
copy_owner() {
  local err
  err="$(chown --reference="$1" -- "$2" 2>&1)" && return 0
  chgrp --reference="$1" -- "$2" 2>/dev/null || true
  echo "      note: $3: owner not preserved: $(stat -c %U:%G -- "$1") -> $(stat -c %U:%G -- "$2") (${err##*: })" >&2
}

# Gives $2 the mode of $1. Shares with ACLs (e.g. TrueNAS aclmode=restricted) refuse
# chmod even for root, so a failed chmod is accepted with a warning, but only if $2
# grants nothing that $1 does not; otherwise a private file could become readable by
# others. On ACL datasets the mode is derived from the ACL, so a file that inherited
# the original's ACL passes.
copy_mode() {
  local old new err
  old="$(stat -c %a -- "$1")" && new="$(stat -c %a -- "$2")" || return 1
  # aclmode=restricted refuses chmod even when nothing would change.
  [[ "$old" == "$new" ]] && return 0
  err="$(chmod --reference="$1" -- "$2" 2>&1)" && return 0
  if (( (8#$new & ~8#$old) & 8#7777 )); then
    echo "      check: $3: mode $old -> $new would widen access (${err##*: })" >&2
    return 1
  fi
  echo "      note: $3: mode not preserved: $old -> $new (${err##*: })" >&2
}

# Max allowed duration difference (seconds) between original and new file.
DURATION_TOLERANCE=2

# Extra free space (bytes) required on the library disk beyond one file size.
FREE_SPACE_MARGIN=$((64 * 1024 * 1024))

# Progress output only on interactive runs.
if (( interactive )); then
  ffmpeg_progress=(-stats); mkvmerge_progress=()
else
  ffmpeg_progress=(); mkvmerge_progress=(-q)
fi

# Prints one line "<id>,<lang>[,<lang_ietf>]" per subtitle track of file $2 (kind $1).
# MKV uses mkvmerge's own track IDs, so selection and remux can never disagree.
probe_subtitles() {
  if [[ "$1" == mp4 ]]; then
    ffprobe -v error -select_streams s -show_entries stream=index:stream_tags=language \
            -of csv=p=0 "$2" </dev/null
    return
  fi
  local json rc=0
  json="$(mkvmerge --output-charset UTF-8 -J "$2" </dev/null)" || rc=$?
  if (( rc > 1 )); then   # 1 = warnings only
    # mkvmerge writes the reason only to the JSON, not to stderr.
    jq -r '.errors[]? | rtrimstr("\n")' <<< "$json" >&2 2>/dev/null || true
    return 1
  fi
  jq -r 'if .container.recognized != true then error("not recognized") else
           .tracks[] | select(.type == "subtitles")
           | "\(.id),\(.properties.language // ""),\(.properties.language_ietf // "")"
         end' <<< "$json"
}

is_wanted() {
  [[ -n "$1" ]] || return 1
  [[ -n "${keep_set[${1,,}]:-}" || -n "${keep_set[$(lang_key "$1")]:-}" ]]
}

# mkvmerge exit code 1 means warnings only; the result is verified afterwards anyway.
# shellcheck disable=SC2329  # invoked indirectly via the remux array
remux_mkv() {   # <in> <out> <track selection args...>
  local rc=0
  mkvmerge --output-charset UTF-8 "${mkvmerge_progress[@]}" -o "$2" "${@:3}" "$1" </dev/null || rc=$?
  (( rc <= 1 ))
}

# True if the filesystem holding $1 has room for one more copy of it.
has_free_space() {
  local avail size
  avail="$(df -B1 --output=avail -- "$(dirname -- "$1")" | tail -n 1)" || return 1
  size="$(stat -c %s -- "$1")" || return 1
  (( avail >= size + FREE_SPACE_MARGIN ))
}

# Prints "<video> <audio> <subtitle> <duration|NA> <t|c>" for a file.
# Duration is the longest video/audio track (container duration as fallback): a dropped
# subtitle track with cues past the video end would otherwise extend the container duration.
# The last field says where the duration came from: t = track, c = container fallback.
probe_summary() {
  ffprobe -v error \
          -show_entries stream=codec_type,duration:stream_tags:format=duration \
          -of default "$1" </dev/null \
    | awk -F= '
        /^\[STREAM\]/ { sec = "s"; t = "" }
        /^\[FORMAT\]/ { sec = "f" }
        sec == "s" && $1 == "codec_type" {
          t = $2
          if (t == "video") v++; else if (t == "audio") a++; else if (t == "subtitle") s++
        }
        sec == "s" && (t == "video" || t == "audio") {
          x = ""
          if ($1 == "duration" && $2 ~ /^[0-9.]+$/) x = $2
          if ($1 ~ /^TAG:DURATION(-|$)/ && split($2, p, ":") == 3) x = p[1] * 3600 + p[2] * 60 + p[3]
          if (x != "" && x + 0 > m) m = x + 0
        }
        sec == "f" && $1 == "duration" && $2 ~ /^[0-9.]+$/ { fd = $2 }
        END {
          d = (m > 0 ? m : fd)
          printf "%d %d %d %s %s\n", v, a, s, (d == "" ? "NA" : d), (m > 0 ? "t" : "c")
        }'
}

# Checks the remuxed file $2 against the original $1: same video/audio track counts,
# exactly $3 subtitle tracks, and about the same video/audio duration.
verify_output() {
  local s o sv sa sd ssrc ov oa os od
  s="$(probe_summary "$1")" || { echo "      check: probe failed" >&2; return 1; }
  o="$(probe_summary "$2")" || { echo "      check: probe failed" >&2; return 1; }
  read -r sv sa _ sd ssrc <<< "$s"
  read -r ov oa os od _ <<< "$o"
  (( sv + sa > 0 )) || { echo "      check: no video/audio found" >&2; return 1; }
  if (( ov != sv || oa != sa )); then
    echo "      check: video/audio tracks $sv/$sa -> $ov/$oa" >&2; return 1
  fi
  if (( os != $3 )); then
    echo "      check: expected $3 subtitle tracks, got $os" >&2; return 1
  fi
  [[ "$sd" == NA || "$od" == NA ]] && return 0
  # A container duration may include dropped late subtitle cues, and dropping tracks can
  # only shorten the file: then only check that the output is not longer.
  awk -v a="$sd" -v b="$od" -v t="$DURATION_TOLERANCE" -v one_way="$([[ $ssrc == c ]] && echo 1)" \
      'BEGIN { d = a - b; if (one_way) exit !(-d <= t); if (d < 0) d = -d; exit !(d <= t) }' \
    && return 0
  echo "      check: duration ${sd}s -> ${od}s" >&2
  return 1
}

processed=0; unchanged=0; below_min=0; hardlinked=0; failed=0

exec {find_fd}< <(find "$SRC" -type f \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' \) -print0)
find_pid=$!
while IFS= read -r -d '' f; do
  # Keeps the lock file young for systemd-tmpfiles aging during long runs (best effort).
  touch -c -- "$lock" 2>/dev/null || true
  rel="${f#"$SRC"/}"

  # Leftover of a run killed mid-remux; the lock rules out a run still writing it.
  if [[ -f "$f$TMP_SUFFIX" ]]; then
    if [[ "$DRY_RUN" == "1" ]]; then
      echo "      note: stale temp file from an interrupted run: $rel$TMP_SUFFIX" >&2
    elif rm -f -- "$f$TMP_SUFFIX"; then
      echo "      note: removed stale temp file from an interrupted run: $rel$TMP_SUFFIX" >&2
    fi
  fi

  # find only yields .mkv, .mp4 and .m4v (any case).
  ext="${f##*.}"
  if [[ "${ext,,}" == mkv ]]; then kind=mkv; else kind=mp4; fi

  # Decide per subtitle track in bash and select by ID, so counting and the remux
  # selection can never disagree.
  # Probe into a variable first: a process substitution would hide the exit status.
  # Its messages (e.g. ffprobe warnings) name no file, so they are re-printed with it.
  probe_rc=0
  probe="$(probe_subtitles "$kind" "$f" 2>"$probe_err")" || probe_rc=$?
  while IFS= read -r line || [[ -n "$line" ]]; do
    echo "      note: $rel: $line" >&2
  done <"$probe_err"
  if (( probe_rc != 0 )); then
    echo "FAIL  $rel  (unreadable, probe failed)" >&2
    failed=$((failed + 1))
    continue
  fi

  total=0; keep=0
  keep_ids=(); drop_maps=()
  while IFS=, read -r id lang lang_ietf; do
    [[ -n "$id" ]] || continue
    total=$((total + 1))
    if is_wanted "$lang" || is_wanted "$lang_ietf"; then
      keep=$((keep + 1))
      keep_ids+=("$id")
    else
      drop_maps+=(-map "-0:${id}")
    fi
  done <<< "$probe"

  # Nothing to remove (no subtitles, or only wanted ones) -> leave file alone
  if (( total == keep )); then
    unchanged=$((unchanged + 1))
    continue
  fi

  # Listed only with -v; a line per file would flood large libraries.
  if (( total - keep < MIN_REMOVE )); then
    if (( VERBOSE )); then
      s=s; (( total - keep == 1 )) && s=""
      echo "SKIP  $rel  ($((total - keep)) unwanted track$s, below --min-remove $MIN_REMOVE)"
    fi
    below_min=$((below_min + 1))
    continue
  fi

  # Never overwrite an earlier backup (e.g. an earlier run, or a re-downloaded file with the
  # same name): take the next free name a.mkv, a.~1~.mkv, a.~2~.mkv, ...
  # A hard link to the current file (a leftover from an interrupted run, or a file restored
  # from the backup by ln) is reused as the backup and kept even if the pass fails.
  dest=""; n=0
  if (( ! NO_BACKUP )); then
    dest="$BACKUP/$rel"
    while [[ -e "$dest" && ! "$dest" -ef "$f" ]]; do
      n=$((n + 1))
      dest="$BACKUP/${rel%.*}.~$n~.$ext"
    done
  fi
  backup_note=""
  (( n == 0 )) || backup_note=", backup: ${dest#"$BACKUP"/}"
  reuse_note=""
  [[ -n "$dest" && -e "$dest" ]] \
    && reuse_note="      note: existing hard link reused as backup: ${dest#"$BACKUP"/}"

  # Links from outside the library (e.g. a seeding torrent) would be broken by the swap,
  # leaving two full copies. A leftover backup link of this file (see above) does not count.
  if (( ! BREAK_HARDLINKS )); then
    if ! links="$(stat -c %h -- "$f")"; then
      echo "FAIL  $rel  (stat failed)" >&2
      failed=$((failed + 1))
      continue
    fi
    [[ -n "$dest" && "$dest" -ef "$f" ]] && links=$((links - 1))
    if (( links > 1 )); then
      echo "SKIP  $rel  (hard-linked, $links links; use --break-hardlinks to process)"
      hardlinked=$((hardlinked + 1))
      continue
    fi
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    echo "WOULD $rel  ($total -> $keep subtitle tracks$backup_note)"
    [[ -z "$reuse_note" ]] || echo "$reuse_note" >&2
    processed=$((processed + 1))
    continue
  fi

  echo "DO    $rel  ($total -> $keep subtitle tracks$backup_note)"
  [[ -z "$reuse_note" ]] || echo "$reuse_note" >&2

  if ! has_free_space "$f"; then
    echo "FAIL  $rel  (not enough free space for the temporary file)" >&2
    failed=$((failed + 1))
    continue
  fi

  tmp="$f$TMP_SUFFIX"; backup_dest="$dest"
  if [[ "$kind" == mkv ]]; then
    if (( keep == 0 )); then
      selection=(--no-subtitles)
    else
      selection=(--subtitle-tracks "$(IFS=,; echo "${keep_ids[*]}")")
    fi
    remux=(remux_mkv "$f" "$tmp" "${selection[@]}")
  else
    # Take everything, then drop unwanted subtitles (keeps original order) and data tracks,
    # which the MP4 muxer may refuse; chapters are rewritten from the chapter metadata.
    remux=(ffmpeg -nostdin -hide_banner -v error "${ffmpeg_progress[@]}" -y -i "$f"
           -map 0 "${drop_maps[@]}" -map -0:d
           -c copy -f mp4 -movflags +faststart "$tmp")
  fi

  # Backup first, then swap in the new file with a same-directory rename (atomic),
  # so the library path always holds either the old or the new file.
  # Inside the if-chain set -e is suspended: any failing step lands in FAIL.
  if "${remux[@]}" && [[ -s "$tmp" ]] \
     && verify_output "$f" "$tmp" "$keep" \
     && copy_owner "$f" "$tmp" "$rel" \
     && copy_mode "$f" "$tmp" "$rel" \
     && { [[ -z "$dest" ]] || { mkdir -p -- "$(dirname -- "$dest")" \
            && { [[ "$dest" -ef "$f" ]] || { backup_copy "$f" "$dest" && new_backup="$dest"; }; }; }; } \
     && mv -f -- "$tmp" "$f"; then
    tmp=""; new_backup=""; backup_dest=""
    processed=$((processed + 1))
  else
    echo "FAIL  $rel  (original left untouched)" >&2
    # The swap is the last step, so it has not happened: the backup is redundant.
    [[ -n "$new_backup" ]] && rm -f -- "$new_backup"
    cleanup; tmp=""; part=""; new_backup=""; backup_dest=""
    failed=$((failed + 1))
  fi
done <&"$find_fd"

# bash < 5.1 can wait only for the newest process substitution; nothing in the loop starts
# one. find already printed the reason (e.g. permission denied).
if ! wait "$find_pid"; then
  echo "FAIL  (find could not read the whole library; files there were not checked)" >&2
  failed=$((failed + 1))
fi
find_pid=""
exec {find_fd}<&-

echo
echo "Summary:"
if [[ "$DRY_RUN" == "1" ]]; then
  echo "  would process:           $processed"
else
  echo "  processed:               $processed"
fi
echo "  already clean (skipped): $unchanged"
(( MIN_REMOVE > 1 )) && echo "  skipped (< min-remove):  $below_min"
echo "  skipped (hard-linked):   $hardlinked"
echo "  failed:                  $failed"

exit $(( failed > 0 ))

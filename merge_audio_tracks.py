#!/usr/bin/env python3
r"""
merge_audio_tracks.py - merges language versions stored in separate files into one MKV.

Expected naming (language as a suffix after " - "):
    S01E01 - German.mkv           S01E01 - English.mkv
    S01E01.mp4  (no suffix)       S01E01 - English.mkv     -> use --no-suffix-lang ger
    Movie (2002) - German.mkv     Movie (2002) - English.mp4

Steps for each episode/movie:
  1. Analysis with ffprobe (frame rate, duration, resolution) and mkvmerge -J (track IDs, languages)
  2. Check whether the versions match (same frame rate, duration difference < tolerance)
  3. Video from the file with the highest resolution, audio tracks of the other files added
The original files are never modified.

Examples:
    ./merge_audio_tracks.py "/mnt/media/Series/Gravity Falls/Season 01" \
        --no-suffix-lang ger --dry-run
    ./merge_audio_tracks.py "/mnt/media/Series/Gravity Falls" -r --no-suffix-lang ger
    ./merge_audio_tracks.py "/mnt/media/Movies/Harry Potter" -r -o ~/merged

All output is also written to logs/merge_audio_tracks_<date>_<time>_<pid>[_dry-run].log next
to this script (see -L / --no-log).
"""

import argparse
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import traceback
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, TextIO, TypeAlias, TypedDict, cast

VIDEO_EXTENSIONS: set[str] = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts"}
LOG_KEEP: int = 30  # newest default log files kept per kind, real or dry run (current included)

# mkvmerge decodes paths and encodes output with the locale's charset; in a non-UTF-8
# locale (e.g. C/POSIX) it cannot open non-ASCII paths and truncates its JSON.
TOOL_ENV: dict[str, str] = {**os.environ, "LC_ALL": "C.UTF-8"}

# Canonical ISO 639-2 code -> spellings that appear as file suffixes or track tags.
# 2-letter codes are accepted in tags, options and region-coded suffixes only (see split_name).
LANGUAGES: dict[str, list[str]] = {
    "ger": ["deutsch", "german", "ger", "deu", "de", "dt"],
    "eng": ["english", "englisch", "eng", "en"],
    "fre": ["französisch", "franzoesisch", "french", "francais", "français", "fre", "fra", "fr"],
    "spa": ["spanisch", "spanish", "español", "espanol", "spa", "es"],
    "ita": ["italienisch", "italian", "italiano", "ita", "it"],
    "jpn": ["japanisch", "japanese", "jpn", "ja"],
}
TRACK_NAMES: dict[str, str] = {
    "ger": "Deutsch",
    "eng": "English",
    "fre": "Français",
    "spa": "Español",
    "ita": "Italiano",
    "jpn": "日本語",
}
ALIASES: dict[str, str] = {word: code for code, words in LANGUAGES.items() for word in words}

# (group name, status, details) entries collected for the final summary
Report: TypeAlias = list[tuple[str, str, str]]


class AudioTrack(TypedDict):
    id: int
    codec: str
    channels: int
    lang: str | None


class Args(argparse.Namespace):
    folder: str
    output: str | None
    recursive: bool
    no_suffix_lang: str | None
    default_lang: str
    tolerance: float
    dry_run: bool
    overwrite: bool
    log_file: str | None


def normalize_lang(text: str | None) -> str | None:
    """'German', 'de-DE', 'deu' -> 'ger'; unknown/'und' -> None"""
    if not text:
        return None
    return ALIASES.get(text.strip().lower().split("-")[0])


def split_name(stem: str) -> tuple[str, str | None]:
    """'S01E01 - English' -> ('S01E01', 'eng');  'S01E01' -> ('S01E01', None)"""
    if " - " in stem:
        base: str
        suffix: str
        base, suffix = stem.rsplit(" - ", 1)
        # 2-letter suffixes are too often titles ('Stephen King - It', '... - Es',
        # '... - En-Garde'); checked before the hyphen, where normalize_lang splits.
        # Region-coded ones ('de-DE', 'en-US') are kept.
        parts: list[str] = suffix.strip().split("-")
        region_coded: bool = len(parts) == 2 and len(parts[1]) == 2 and parts[1].isalpha()
        lang: str | None = normalize_lang(suffix) if len(parts[0]) > 2 or region_coded else None
        if lang:
            return base.strip(), lang
    return stem.strip(), None


def lang_name(code: str | None) -> str:
    return TRACK_NAMES.get(code, code) if code else "?"


def fps_text(fps: Fraction | None) -> str:
    return f"{float(fps):.3f}".rstrip("0").rstrip(".") if fps else "?"


def run_tool(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    # Callers interpret the exit code themselves (mkvmerge uses 1 for warnings).
    return subprocess.run(
        cmd, check=False, capture_output=True, env=TOOL_ENV, encoding="utf-8", errors="replace"
    )


def run_json(cmd: list[str]) -> dict[str, Any]:
    r: subprocess.CompletedProcess[str] = run_tool(cmd)
    if r.returncode not in (0, 1) or not r.stdout.strip():
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or "no output")
    data: dict[str, Any] = json.loads(r.stdout)
    return data


class MediaFile:
    path: Path
    base: str
    suffix_lang: str | None
    lang: str | None
    track: int | None  # selected audio track ID (mkvmerge numbering)
    warning: str | None
    duration: float
    width: int
    height: int
    fps: Fraction | None
    video_ids: list[int]
    audio: list[AudioTrack]

    def __init__(self, path: Path) -> None:
        self.path = path
        self.base, self.suffix_lang = split_name(path.stem)
        self.lang = None
        self.track = None
        self.warning = None

        ff: dict[str, Any] = run_json(
            [
                "ffprobe",
                "-v",
                "error",
                "-of",
                "json",
                "-show_entries",
                "format=duration:stream=index,codec_type,width,height,r_frame_rate"
                ":stream_disposition=attached_pic",
                str(path),
            ]
        )
        self.duration = float(ff.get("format", {}).get("duration") or 0)
        video: list[dict[str, Any]] = [
            s
            for s in ff.get("streams", [])
            if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
        ]
        v: dict[str, Any] = video[0] if video else {}
        self.width = v.get("width", 0)
        self.height = v.get("height", 0)
        try:
            self.fps = Fraction(v.get("r_frame_rate", "0/1"))
        except (ValueError, ZeroDivisionError):
            self.fps = None

        mkv: dict[str, Any] = run_json(["mkvmerge", "-J", str(path)])
        tracks: list[dict[str, Any]] = mkv.get("tracks", [])
        self.video_ids = [t["id"] for t in tracks if t["type"] == "video"]
        self.audio = [
            {
                "id": t["id"],
                "codec": t.get("codec", "?"),
                "channels": t.get("properties", {}).get("audio_channels", 0),
                "lang": normalize_lang(t.get("properties", {}).get("language_ietf"))
                or normalize_lang(t.get("properties", {}).get("language")),
            }
            for t in tracks
            if t["type"] == "audio"
        ]

    @property
    def pixels(self) -> int:
        return self.width * self.height

    def detect_lang(self, no_suffix_lang: str | None) -> str | None:
        # An explicit --no-suffix-lang beats the tags: it is passed because tags are wrong.
        if self.suffix_lang:
            self.lang = self.suffix_lang
        elif no_suffix_lang:
            self.lang = no_suffix_lang
        else:
            tags: set[str | None] = {a["lang"] for a in self.audio}
            if len(tags) == 1 and None not in tags:
                self.lang = tags.pop()
        return self.lang

    def select_track(self) -> int | None:
        """Finds the audio track that belongs to the file's language."""
        matching: list[AudioTrack] = [a for a in self.audio if a["lang"] == self.lang]
        track: AudioTrack
        if matching:
            track = max(matching, key=lambda a: a["channels"])  # several: most channels
        elif len(self.audio) == 1:
            track = self.audio[0]
            if track["lang"] and track["lang"] != self.lang:
                self.warning = (
                    f"audio track is tagged '{track['lang']}', file name says "
                    f"'{self.lang}' - using it anyway (only audio track)"
                )
        else:
            return None
        self.track = track["id"]
        return self.track


def compare(main: MediaFile, other: MediaFile, tolerance: float) -> tuple[bool, str]:
    if not main.fps or not other.fps:
        return False, "frame rate not readable"
    if abs(float(main.fps) - float(other.fps)) > 0.01:
        ratio: float = main.duration / other.duration if other.duration else 0
        hint: str = (
            " - probably PAL speedup, audio would have to be stretched"
            if abs(ratio - float(other.fps / main.fps)) < 0.003
            else ""
        )
        return False, f"frame rate {fps_text(other.fps)} instead of {fps_text(main.fps)}{hint}"
    diff: float = other.duration - main.duration
    if abs(diff) > tolerance:
        return False, (
            f"duration differs by {diff:+.1f} s ({diff / 60:+.1f} min) - probably a different cut"
        )
    return True, f"duration difference {diff:+.2f} s"


def merge(
    main: MediaFile, partners: list[MediaFile], target: Path, default_lang: str, tolerance: float
) -> tuple[bool, str]:
    files: list[MediaFile] = [main, *partners]
    langs: list[str | None] = [f.lang for f in files]
    has_default: bool = default_lang in langs
    part: Path = target.with_name(target.name + ".part")
    cmd: list[str] = ["mkvmerge", "-o", str(part)]
    for i, f in enumerate(files):
        t: int | None = f.track
        is_default: bool = (f.lang == default_lang) if has_default else (i == 0)
        cmd += [
            "-a",
            str(t),
            "--language",
            f"{t}:{f.lang}",
            "--track-name",
            f"{t}:{lang_name(f.lang)}",
            "--default-track-flag",
            f"{t}:{'yes' if is_default else 'no'}",
        ]
        if i == 0:
            for v in f.video_ids:
                cmd += ["--default-track-flag", f"{v}:yes"]
        else:  # from partner files take audio only
            cmd += ["-D", "-S", "-B", "-M", "--no-chapters", "--no-global-tags"]
        cmd.append(str(f.path))
    # Track order: video, then default language first, then remaining audio tracks
    order: list[str] = [f"0:{v}" for v in main.video_ids]
    order += [
        f"{i}:{f.track}"
        for i, f in sorted(enumerate(files), key=lambda x: x[1].lang != default_lang)
    ]
    cmd += ["--track-order", ",".join(order)]

    # The finally also removes the .part file on exceptions and Ctrl+C; subprocess.run
    # kills mkvmerge before re-raising.
    try:
        r: subprocess.CompletedProcess[str] = run_tool(cmd)
        if r.returncode < 0:
            return False, f"mkvmerge killed by signal {-r.returncode}"
        if r.returncode not in (0, 1):
            errors: list[str] = [line for line in r.stdout.splitlines() if "Error" in line]
            return False, (errors[-1] if errors else r.stdout.strip()[-300:])

        # Sanity check: duration and number of audio tracks of the result
        result: dict[str, Any] = run_json(["mkvmerge", "-J", str(part)])
        n_audio: int = sum(1 for t in result["tracks"] if t["type"] == "audio")
        duration: float = result.get("container", {}).get("properties", {}).get("duration", 0) / 1e9
        if not duration:
            return False, "sanity check failed (duration of the result unreadable)"
        # The container lasts as long as its longest track, which may be a partner's audio.
        if n_audio != len(files) or abs(duration - main.duration) > max(tolerance, 2):
            return False, f"sanity check failed ({n_audio} audio tracks, {duration:.1f} s)"
        part.rename(target)
    finally:
        part.unlink(missing_ok=True)
    return True, " + ".join(lang_name(lang) for lang in langs)


def process_folder(folder: Path, out_folder: Path, args: Args, report: Report) -> None:
    try:
        paths: list[Path] = sorted(
            p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        )
    except OSError as e:
        print(f"\n✗ {folder}: cannot read folder: {e}")
        report.append((folder.name, "error", str(e)))
        return
    groups: dict[str, list[Path]] = {}
    for p in paths:
        groups.setdefault(split_name(p.stem)[0], []).append(p)

    for base, group_paths in sorted(groups.items()):
        name: str = f"{folder.name}/{base}"
        if len(group_paths) < 2:
            # A language suffix hints at a missing or misnamed partner; other names
            # ('Show - S01E01 - Title') are single versions.
            stem: str = group_paths[0].stem
            suffix: str = stem.rsplit(" - ", 1)[1].strip() if " - " in stem else ""
            hint: str
            if split_name(stem)[1]:
                hint = "no other language version found"
            elif len(suffix) == 2 and suffix.lower() in ALIASES:
                hint = "2-letter suffixes are not read as languages"
            else:
                continue
            print(f"\n- {folder.name}/{group_paths[0].name}: no partner file ({hint})")
            report.append((name, "no partner", hint))
            continue
        print(f"\n▶ {name}")
        # One broken file or failing tool must not end a run over a whole library.
        try:
            process_group(name, group_paths, out_folder / f"{base}.mkv", args, report)
        except (OSError, RuntimeError, ValueError, KeyError) as e:
            print(f"  ✗ error: {e}")
            report.append((name, "error", str(e)))


def process_group(  # noqa: PLR0911, PLR0912, PLR0915 - one linear pipeline per group
    name: str, group_paths: list[Path], target: Path, args: Args, report: Report
) -> None:
    try:
        group: list[MediaFile] = [MediaFile(p) for p in group_paths]
    except (RuntimeError, json.JSONDecodeError) as e:
        print(f"  ✗ analysis failed: {e}")
        report.append((name, "error", str(e)))
        return

    for f in group:
        f.detect_lang(args.no_suffix_lang)
        tracks: str = (
            ", ".join(
                f"ID {a['id']}={a['lang'] or 'und'} {a['codec']} {a['channels']}ch" for a in f.audio
            )
            or "none"
        )
        print(
            f"  {f.path.name}\n"
            f"     language: {f.lang or '?':4}  {f.width}x{f.height}  "
            f"{fps_text(f.fps)} fps  {f.duration:.2f} s  audio: {tracks}"
        )

    reason: str
    ok: bool
    info: str
    no_audio: list[MediaFile] = [f for f in group if not f.audio]
    if no_audio:
        reason = f"no audio track in '{no_audio[0].path.name}'"
        print(f"  ✗ {reason}")
        report.append((name, "skipped", reason))
        return
    unknown: list[MediaFile] = [f for f in group if not f.lang]
    if unknown:
        reason = (
            f"language of '{unknown[0].path.name}' unknown (add a suffix or pass --no-suffix-lang)"
        )
        print(f"  ✗ {reason}")
        report.append((name, "skipped", reason))
        return
    langs: list[str | None] = [f.lang for f in group]
    if len(set(langs)) != len(langs):
        reason = f"duplicate language ({', '.join(lang or '?' for lang in langs)})"
        print(f"  ✗ {reason}")
        report.append((name, "skipped", reason))
        return

    no_track: list[MediaFile] = [f for f in group if f.select_track() is None]
    if no_track:
        reason = f"audio track in '{no_track[0].path.name}' is ambiguous"
        print(f"  ✗ {reason}")
        report.append((name, "skipped", reason))
        return
    for f in group:
        if f.warning:
            print(f"  ⚠ {f.path.name}: {f.warning}")

    main: MediaFile = max(group, key=lambda f: (f.pixels, f.path.stat().st_size))
    print(f"  video from: {main.path.name} ({main.width}x{main.height}), audio ID {main.track}")
    accepted: list[tuple[MediaFile, str]] = []
    rejected: list[tuple[MediaFile, str]] = []
    for f in group:
        if f is main:
            continue
        ok, reason = compare(main, f, args.tolerance)
        print(
            f"  {'✓' if ok else '✗'} {lang_name(f.lang)}: {reason}"
            + (f", audio ID {f.track}" if ok else "")
        )
        (accepted if ok else rejected).append((f, reason))
    if not accepted:
        report.append((name, "skipped", "; ".join(r for _, r in rejected)))
        return
    for f, reason in rejected:  # partly matching: still report the rest
        report.append((name, f"without {lang_name(f.lang)}", reason))
    partners: list[MediaFile] = [f for f, _ in accepted]

    exists: bool = target.exists()
    if exists and not args.overwrite:
        print(f"  - {target.name} already exists (use --overwrite to replace)")
        report.append((name, "exists", str(target)))
        return
    if args.dry_run:
        print(f"  → would {'overwrite' if exists else 'create'}: {target}")
        report.append((name, "mergeable", " + ".join(lang_name(f.lang) for f in [main, *partners])))
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    print("  … merging", flush=True)
    ok, info = merge(main, partners, target, args.default_lang, args.tolerance)
    print(f"  {'✓ done: ' + str(target) if ok else '✗ ' + info}")
    report.append((name, "merged" if ok else "error", info))


class Tee:
    """Writes to the original stream and to the log file shared by stdout and stderr."""

    stream: TextIO
    log: TextIO

    def __init__(self, stream: TextIO, log: TextIO) -> None:
        self.stream = stream
        self.log = log

    def write(self, text: str) -> int:
        self.stream.write(text)
        self.log.write(text)
        return len(text)

    def flush(self) -> None:
        self.stream.flush()
        self.log.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def open_log(args: Args) -> tuple[TextIO, Path] | tuple[None, None]:
    """Returns the opened log file and its path, or (None, None) when not logging."""
    if args.log_file == "":
        return None, None
    default: bool = args.log_file is None
    path: Path
    if args.log_file is not None:
        path = Path(args.log_file).expanduser()
    else:
        # The PID keeps runs started in the same second from sharing one log.
        name: str = (
            f"merge_audio_tracks_{datetime.now():%Y-%m-%d_%H-%M-%S}_{os.getpid()}"
            f"{'_dry-run' if args.dry_run else ''}.log"
        )
        path = Path(__file__).resolve().parent / "logs" / name
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.open("a", encoding="utf-8", errors="replace", buffering=1), path
    except OSError as e:
        if not default:
            sys.exit(f"Error: cannot write log file '{path}': {e}")
        # The default location may be read-only (system install, other user); not fatal.
        print(
            f"Warning: cannot write log file '{path}'; continuing without a log "
            "(use -L PATH or --no-log).",
            file=sys.stderr,
        )
        return None, None


def prune_logs(log_dir: Path) -> None:
    """Keeps the newest LOG_KEEP real-run and LOG_KEEP dry-run default logs."""
    # Names start with the date, so name order is oldest first.
    logs: list[Path] = sorted(log_dir.glob("merge_audio_tracks_*.log"))
    for dry in (False, True):
        kind: list[Path] = [p for p in logs if p.name.endswith("_dry-run.log") == dry]
        for p in kind[:-LOG_KEEP]:
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)


def parse_args() -> Args:
    ap: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Merges language versions stored in separate files into one MKV."
    )
    ap.add_argument("folder", help="folder containing the episodes/movies")
    ap.add_argument(
        "-o",
        "--output",
        help="output folder (default: ~/emby_merged/<parent name>/<folder name>, "
        "with -r on a folder with video subfolders ~/emby_merged/<folder name>)",
    )
    ap.add_argument(
        "-r", "--recursive", action="store_true", help="include subfolders (e.g. all seasons)"
    )
    ap.add_argument(
        "--no-suffix-lang",
        metavar="LANG",
        help="language of files without a language suffix, e.g. ger",
    )
    ap.add_argument(
        "--default-lang",
        default="ger",
        metavar="LANG",
        help="audio track marked as default (default: ger)",
    )
    ap.add_argument(
        "--tolerance",
        type=float,
        default=1.0,
        metavar="SEC",
        help="allowed duration difference in seconds (default: 1.0)",
    )
    ap.add_argument("--dry-run", action="store_true", help="analyze only, write nothing")
    ap.add_argument("--overwrite", action="store_true", help="replace existing output files")
    ap.add_argument(
        "-L",
        "--log-file",
        metavar="PATH",
        help="also write all output to PATH (appended); default: logs/"
        "merge_audio_tracks_<date>_<time>_<pid>[_dry-run].log next to this "
        f"script (newest {LOG_KEEP} real-run and {LOG_KEEP} dry-run logs kept, "
        "pruned by real runs only; not writable = warning, no log)",
    )
    ap.add_argument(
        "--no-log",
        dest="log_file",
        action="store_const",
        const="",
        help="write no log file (the last of -L and --no-log wins)",
    )
    return ap.parse_args(namespace=Args())


def run(args: Args) -> None:
    for prog in ("ffprobe", "mkvmerge"):
        if not shutil.which(prog):
            sys.exit(
                f"'{prog}' not found - install ffmpeg and mkvtoolnix "
                "(e.g. sudo dnf install ffmpeg-free mkvtoolnix, "
                "or sudo apt install ffmpeg mkvtoolnix)"
            )
    for opt in ("no_suffix_lang", "default_lang"):
        value: str | None = getattr(args, opt)
        if value:
            code: str | None = normalize_lang(value)
            if not code:
                sys.exit(f"Unknown language '{value}' (known: {', '.join(LANGUAGES)})")
            setattr(args, opt, code)

    source: Path = Path(args.folder).expanduser().resolve()
    if not source.is_dir():
        sys.exit(f"Folder not found: {source}")
    # The parent keeps e.g. two shows' "Season 01" folders apart. When -r descends into
    # subfolders with videos (a show folder), they do that, so a season ends up at
    # <show>/<season> either way.
    has_video_subfolders: bool = args.recursive and any(
        p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS for p in source.glob("*/**/*")
    )
    default_out: Path = Path.home() / "emby_merged"
    if not has_video_subfolders:
        default_out /= source.parent.name
    out: Path = (
        Path(args.output).expanduser() if args.output else default_out / source.name
    ).resolve()
    # Output names (<base>.mkv) can equal unsuffixed inputs; --overwrite would replace them.
    # samefile also catches other spellings (case-insensitive mounts, bind mounts).
    try:
        same: bool = out == source or (out.exists() and out.samefile(source))
    except OSError as e:
        sys.exit(f"Output folder {out}: {e}")
    if same:
        sys.exit(f"Output folder must differ from the source folder: {out}")

    folders: list[Path] = [source]
    if args.recursive:
        folders += sorted(
            p for p in source.rglob("*") if p.is_dir() and out not in p.parents and p != out
        )
    report: Report = []
    try:
        for folder in folders:
            process_folder(folder, out / folder.relative_to(source), args, report)
    finally:  # also on Ctrl+C, so finished groups are not lost
        print_summary(report, out)


def print_summary(report: Report, out: Path) -> None:
    print("\n" + "=" * 70 + "\nSummary")
    if not report:
        print("  No file groups with multiple language versions found.")
    for name, status, info in report:
        print(f"  {status:18} {name}  ({info})")
    if any(s == "merged" for _, s, _ in report):
        print(
            f"\nResults are in: {out}\n"
            "Spot-check a few files first, then replace the old ones and rescan Emby."
        )


def main() -> None:
    # Never crash on printing ✓/✗/▶ in a terminal with a non-UTF-8 locale.
    stdout: TextIO = sys.stdout
    stderr: TextIO = sys.stderr
    for stream in (stdout, stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    args: Args = parse_args()
    log: TextIO | None
    log_path: Path | None
    log, log_path = open_log(args)
    if log and log_path:
        # Tee duck-types TextIO: write/flush, everything else delegated to the stream.
        sys.stdout = cast(TextIO, Tee(stdout, log))
        sys.stderr = cast(TextIO, Tee(stderr, log))
        print(f"=== {timestamp()} start: {shlex.join(sys.argv)}")
        print(f"Log file: {log_path}")
        if args.log_file is None and not args.dry_run:
            prune_logs(log_path.parent)

    # Errors and aborts are caught here so they also end up in the log.
    status: int = 1
    try:
        run(args)
        status = 0
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
        else:
            status = e.code or 0
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        status = 130
    except Exception:
        traceback.print_exc()

    if log:
        print(f"=== {timestamp()} end: exit status {status}")
        sys.stdout, sys.stderr = stdout, stderr
        log.close()
    sys.exit(status)


if __name__ == "__main__":
    main()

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
from typing import Any, TextIO, TypedDict, cast

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts"}
LOG_KEEP = 30  # newest default log files kept per kind, real or dry run (current included)

# mkvmerge decodes paths and encodes output with the locale's charset; in a non-UTF-8
# locale (e.g. C/POSIX) it cannot open non-ASCII paths and truncates its JSON.
TOOL_ENV = {**os.environ, "LC_ALL": "C.UTF-8"}

# Canonical ISO 639-2 code -> spellings that appear as file suffixes or track tags
LANGUAGES = {
    "ger": ["deutsch", "german", "ger", "deu", "de", "dt"],
    "eng": ["english", "englisch", "eng", "en"],
    "fre": ["französisch", "franzoesisch", "french", "francais", "français", "fre", "fra", "fr"],
    "spa": ["spanisch", "spanish", "español", "espanol", "spa", "es"],
    "ita": ["italienisch", "italian", "italiano", "ita", "it"],
    "jpn": ["japanisch", "japanese", "jpn", "ja"],
}
TRACK_NAMES = {
    "ger": "Deutsch",
    "eng": "English",
    "fre": "Français",
    "spa": "Español",
    "ita": "Italiano",
    "jpn": "日本語",
}
ALIASES = {word: code for code, words in LANGUAGES.items() for word in words}

# (group name, status, details) entries collected for the final summary
Report = list[tuple[str, str, str]]


class AudioTrack(TypedDict):
    id: int
    codec: str
    channels: int
    lang: str | None


def normalize_lang(text: str | None) -> str | None:
    """'German', 'de-DE', 'deu' -> 'ger'; unknown/'und' -> None"""
    if not text:
        return None
    return ALIASES.get(text.strip().lower().split("-")[0])


def split_name(stem: str) -> tuple[str, str | None]:
    """'S01E01 - English' -> ('S01E01', 'eng');  'S01E01' -> ('S01E01', None)"""
    if " - " in stem:
        base, suffix = stem.rsplit(" - ", 1)
        lang = normalize_lang(suffix)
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
    r = run_tool(cmd)
    if r.returncode not in (0, 1) or not r.stdout.strip():
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or "no output")
    data: dict[str, Any] = json.loads(r.stdout)
    return data


class MediaFile:
    def __init__(self, path: Path):
        self.path = path
        self.base, self.suffix_lang = split_name(path.stem)
        self.lang: str | None = None
        self.track: int | None = None  # selected audio track ID (mkvmerge numbering)
        self.warning: str | None = None

        ff = run_json(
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
        video = [
            s
            for s in ff.get("streams", [])
            if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
        ]
        v = video[0] if video else {}
        self.width: int = v.get("width", 0)
        self.height: int = v.get("height", 0)
        self.fps: Fraction | None
        try:
            self.fps = Fraction(v.get("r_frame_rate", "0/1"))
        except (ValueError, ZeroDivisionError):
            self.fps = None

        mkv = run_json(["mkvmerge", "-J", str(path)])
        tracks = mkv.get("tracks", [])
        self.video_ids: list[int] = [t["id"] for t in tracks if t["type"] == "video"]
        self.audio: list[AudioTrack] = [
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
        if self.suffix_lang:
            self.lang = self.suffix_lang
        else:
            tags = {a["lang"] for a in self.audio}
            if len(tags) == 1 and None not in tags:
                self.lang = tags.pop()
            elif no_suffix_lang:
                self.lang = no_suffix_lang
        return self.lang

    def select_track(self) -> int | None:
        """Finds the audio track that belongs to the file's language."""
        matching = [a for a in self.audio if a["lang"] == self.lang]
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
        ratio = main.duration / other.duration if other.duration else 0
        hint = (
            " - probably PAL speedup, audio would have to be stretched"
            if abs(ratio - float(other.fps / main.fps)) < 0.003
            else ""
        )
        return False, f"frame rate {fps_text(other.fps)} instead of {fps_text(main.fps)}{hint}"
    diff = other.duration - main.duration
    if abs(diff) > tolerance:
        return False, (
            f"duration differs by {diff:+.1f} s ({diff / 60:+.1f} min) - probably a different cut"
        )
    return True, f"duration difference {diff:+.2f} s"


def merge(
    main: MediaFile, partners: list[MediaFile], target: Path, default_lang: str
) -> tuple[bool, str]:
    files = [main, *partners]
    langs = [f.lang for f in files]
    has_default = default_lang in langs
    part = target.with_name(target.name + ".part")
    cmd = ["mkvmerge", "-o", str(part)]
    for i, f in enumerate(files):
        t = f.track
        is_default = (f.lang == default_lang) if has_default else (i == 0)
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
    order = [f"0:{v}" for v in main.video_ids]
    order += [
        f"{i}:{f.track}"
        for i, f in sorted(enumerate(files), key=lambda x: x[1].lang != default_lang)
    ]
    cmd += ["--track-order", ",".join(order)]

    r = run_tool(cmd)
    if r.returncode >= 2:
        part.unlink(missing_ok=True)
        errors = [line for line in r.stdout.splitlines() if "Error" in line]
        return False, (errors[-1] if errors else r.stdout.strip()[-300:])

    # Sanity check: duration and number of audio tracks of the result
    result = run_json(["mkvmerge", "-J", str(part)])
    n_audio = sum(1 for t in result["tracks"] if t["type"] == "audio")
    duration = result.get("container", {}).get("properties", {}).get("duration", 0) / 1e9
    if n_audio != len(files) or (duration and abs(duration - main.duration) > 2):
        part.unlink(missing_ok=True)
        return False, f"sanity check failed ({n_audio} audio tracks, {duration:.1f} s)"
    part.rename(target)
    return True, " + ".join(lang_name(lang) for lang in langs)


def process_folder(  # noqa: PLR0912, PLR0915 - one linear pipeline per group
    folder: Path, out_folder: Path, args: argparse.Namespace, report: Report
) -> None:
    paths = sorted(
        p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    )
    groups: dict[str, list[Path]] = {}
    for p in paths:
        groups.setdefault(split_name(p.stem)[0], []).append(p)

    for base, group_paths in sorted(groups.items()):
        if len(group_paths) < 2:
            continue
        name = f"{folder.name}/{base}"
        print(f"\n▶ {name}")
        try:
            group = [MediaFile(p) for p in group_paths]
        except (RuntimeError, json.JSONDecodeError) as e:
            print(f"  ✗ analysis failed: {e}")
            report.append((name, "error", str(e)))
            continue

        for f in group:
            f.detect_lang(args.no_suffix_lang)
            tracks = (
                ", ".join(
                    f"ID {a['id']}={a['lang'] or 'und'} {a['codec']} {a['channels']}ch"
                    for a in f.audio
                )
                or "none"
            )
            print(
                f"  {f.path.name}\n"
                f"     language: {f.lang or '?':4}  {f.width}x{f.height}  "
                f"{fps_text(f.fps)} fps  {f.duration:.2f} s  audio: {tracks}"
            )

        unknown = [f for f in group if not f.lang]
        if unknown:
            reason = (
                f"language of '{unknown[0].path.name}' unknown "
                "(add a suffix or pass --no-suffix-lang)"
            )
            print(f"  ✗ {reason}")
            report.append((name, "skipped", reason))
            continue
        langs = [f.lang for f in group]
        if len(set(langs)) != len(langs):
            reason = f"duplicate language ({', '.join(lang or '?' for lang in langs)})"
            print(f"  ✗ {reason}")
            report.append((name, "skipped", reason))
            continue

        no_track = [f for f in group if f.select_track() is None]
        if no_track:
            reason = f"audio track in '{no_track[0].path.name}' is ambiguous"
            print(f"  ✗ {reason}")
            report.append((name, "skipped", reason))
            continue
        for f in group:
            if f.warning:
                print(f"  ⚠ {f.path.name}: {f.warning}")

        main = max(group, key=lambda f: (f.pixels, f.path.stat().st_size))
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
            continue
        for f, reason in rejected:  # partly matching: still report the rest
            report.append((name, f"without {lang_name(f.lang)}", reason))
        partners = [f for f, _ in accepted]

        target = out_folder / f"{base}.mkv"
        if args.dry_run:
            print(f"  → would create: {target}")
            report.append(
                (name, "mergeable", " + ".join(lang_name(f.lang) for f in [main, *partners]))
            )
            continue
        if target.exists() and not args.overwrite:
            print(f"  - {target.name} already exists (use --overwrite to replace)")
            report.append((name, "exists", str(target)))
            continue
        out_folder.mkdir(parents=True, exist_ok=True)
        print("  … merging", flush=True)
        ok, info = merge(main, partners, target, args.default_lang)
        print(f"  {'✓ done: ' + str(target) if ok else '✗ ' + info}")
        report.append((name, "merged" if ok else "error", info))


class Tee:
    """Writes to the original stream and to the log file shared by stdout and stderr."""

    def __init__(self, stream: TextIO, log: TextIO) -> None:
        self.stream, self.log = stream, log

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


def open_log(args: argparse.Namespace) -> tuple[TextIO, Path] | tuple[None, None]:
    """Returns the opened log file and its path, or (None, None) when not logging."""
    if args.log_file == "":
        return None, None
    default = args.log_file is None
    if default:
        # The PID keeps runs started in the same second from sharing one log.
        name = (
            f"merge_audio_tracks_{datetime.now():%Y-%m-%d_%H-%M-%S}_{os.getpid()}"
            f"{'_dry-run' if args.dry_run else ''}.log"
        )
        path = Path(__file__).resolve().parent / "logs" / name
    else:
        path = Path(args.log_file).expanduser()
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
    logs = sorted(log_dir.glob("merge_audio_tracks_*.log"))
    for dry in (False, True):
        kind = [p for p in logs if p.name.endswith("_dry-run.log") == dry]
        for p in kind[:-LOG_KEEP]:
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Merges language versions stored in separate files into one MKV."
    )
    ap.add_argument("folder", help="folder containing the episodes/movies")
    ap.add_argument("-o", "--output", help="output folder (default: ~/emby_merged/<folder name>)")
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
    return ap.parse_args()


def run(args: argparse.Namespace) -> None:
    for prog in ("ffprobe", "mkvmerge"):
        if not shutil.which(prog):
            sys.exit(
                f"'{prog}' not found - install ffmpeg and mkvtoolnix "
                "(e.g. sudo dnf install ffmpeg-free mkvtoolnix, "
                "or sudo apt install ffmpeg mkvtoolnix)"
            )
    for opt in ("no_suffix_lang", "default_lang"):
        value = getattr(args, opt)
        if value:
            code = normalize_lang(value)
            if not code:
                sys.exit(f"Unknown language '{value}' (known: {', '.join(LANGUAGES)})")
            setattr(args, opt, code)

    source = Path(args.folder).expanduser().resolve()
    if not source.is_dir():
        sys.exit(f"Folder not found: {source}")
    out = (
        Path(args.output).expanduser().resolve()
        if args.output
        else Path.home() / "emby_merged" / source.name
    )

    folders = [source]
    if args.recursive:
        folders += sorted(
            p for p in source.rglob("*") if p.is_dir() and out not in p.parents and p != out
        )
    report: Report = []
    for folder in folders:
        process_folder(folder, out / folder.relative_to(source), args, report)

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
    stdout, stderr = sys.stdout, sys.stderr
    for stream in (stdout, stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    args = parse_args()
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
    status = 1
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

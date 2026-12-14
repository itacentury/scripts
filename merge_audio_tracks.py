#!/usr/bin/env -S uv run --script
# SPDX-License-Identifier: GPL-3.0-or-later
# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy>=2.4.6"]
# ///
r"""
merge_audio_tracks.py - merges language versions stored in separate files into one MKV.

Expected naming (language as a suffix after " - "):
    S01E01 - German.mkv           S01E01 - English.mkv
    S01E01.mp4  (no suffix)       S01E01 - English.mkv     -> use --no-suffix-lang ger
    Movie (2002) - German.mkv     Movie (2002) - English.mp4

Steps for each episode/movie:
  1. Analysis with ffprobe (frame rate, duration, resolution) and mkvmerge -J (track IDs, languages)
  2. Check whether the versions match (same frame rate, video durations differ < tolerance;
     a stream starting before the video does not count)
  3. Frame check: small grayscale frames around several points in time are compared to measure
     the video offset of each partner. A constant offset is corrected with mkvmerge --sync,
     a varying one means a different cut. The search covers the duration difference, so with
     a raised --tolerance an extra logo or intro in one version is found. Scenes without
     enough distinct content (black, static, differently cropped) are skipped; if too few
     remain, only a warning is printed.
     The same goes for points that disagree by a frame around an offset of 1-2 frames
     (timestamp jitter or a real offset): it is not corrected.
  4. Video from the file with the highest resolution; at equal resolution the best video
     bitrate weighted by codec (HEVC/VP9 count more than H.264, AV1 less: no hardware
     decoding on the server); among about equal ones (within 15 %) the longer version, so an
     extra intro stays and the other audio is delayed instead of cut. If a file states no
     video bitrate, all are compared by file size minus the known audio and subtitle
     bitrates; audio of unknown bitrate then counts as video. Plus the audio track of each
     file's own language. Extra tracks are taken only for known languages no file is
     named with; their language comes from the track tag, and the best one across all files
     wins: most channels, then the better codec (lossless > DTS/E-AC-3 > AC-3 > others).
     If no audio track of a file is tagged, its best one by the same ranking is taken as its
     own language, with a warning. The language of a version rejected in step 2 or 3 is
     taken like an extra track, from a tag in the other files.
     Tracks not taken are listed, those in other languages (e.g. rus) with their tag. Every
     partner track keeps its start relative to its own video (an MP4 delay, the leading audio
     of a DVB capture), whatever the container; the result is checked for it.
     If the video would come from an MPEG-TS whose timestamps wrap around (at 2^33/90 kHz,
     about 26.5 h), it is taken from the best version that does not wrap, with a warning;
     if every version wraps, the episode/movie is skipped.
  5. Audio order: the --default-lang track (default eng) first and marked as default, then the
     others
The original files are never modified. A partial result (<name>.mkv.part) left behind by a
killed run (SIGTERM, power loss) is removed when the next run reaches its episode/movie.
Do not run two instances on the same output folder at once: a run cannot tell another run's
.part file from a stale one, removes it, and the other run then fails with an error.

Requires: uv (runs this script and fetches Python >= 3.11 and numpy itself; not in apt, see
          https://docs.astral.sh/uv/), ffmpeg/ffprobe >= 5.1, mkvmerge (mkvtoolnix).
          See README.md for setup.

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
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import IO, Any, TextIO, TypeAlias, TypedDict, cast

import numpy as np
import numpy.typing as npt

VIDEO_EXTENSIONS: set[str] = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts"}
LOG_KEEP: int = 30  # newest default log files kept per kind, real or dry run (current included)

# Frame check (see measure_offset)
SYNC_POINTS: tuple[float, ...] = (0.15, 0.3, 0.5, 0.7, 0.85)  # fractions of the duration
SYNC_CLIP: float = 3.0  # seconds of the main video compared per point
SYNC_SEARCH: float = 3.0  # seconds searched in the partner beyond 0 … the duration difference
SYNC_MIN_CORR: float = 0.8  # the best match must correlate at least this well
SYNC_MIN_MARGIN: float = 0.005  # and beat shifts > 2 frames away by this much (not static)
SYNC_MIN_POINTS: int = 2  # usable points needed to trust the result
START_TOLERANCE: float = 0.05  # allowed error of a partner's audio start in the result (s),
# or one audio frame if longer and the start was cut (negative --sync)
FRAME_SIZE: tuple[int, int] = (32, 18)
# read_frames seeks this much earlier (s), the next margin if frames are still missing: in MPEG-TS
# ffmpeg seeks by byte position and decodes from the next keyframe, up to a GOP after the target.
SEEK_MARGINS: tuple[float, ...] = (3.0, 15.0, 60.0)
END_ALLOWANCE: float = 0.5  # s at the video's end where read_frames requires no frames: the
# video duration can be a bit off
# video_end reads the packets from this much (s) before the format duration: whether that is the
# end (ffmpeg's Matroska muxer) or the span from the earliest stream (mkvmerge), the position
# lies at least this far before the end, and only the last part of the file is read.
END_READ: float = 30.0

# Audio quality tie-breaker after the channel count: substring of mkvmerge's codec name
# (lowercase) -> rank; first match wins, so "e-ac-3" must come before "ac-3".
# Channels rank first on purpose: 5.1 AAC beats 2.0 FLAC or TrueHD.
CODEC_RANKS: tuple[tuple[str, int], ...] = (
    ("truehd", 3), ("master audio", 3), ("dts-hd ma", 3), ("flac", 3), ("pcm", 3), ("alac", 3),
    ("e-ac-3", 2), ("dts", 2),
    ("ac-3", 1),
)  # fmt: skip

# Main video choice (see pick_main): resolution, then video bitrate weighted by how efficient
# the codec is (ffprobe codec_name; others count 1.0). AV1 is rated low on purpose: the Emby
# server cannot decode it in hardware, so transcoding it is CPU-bound.
VIDEO_CODEC_FACTORS: dict[str, float] = {
    "hevc": 1.5, "vp9": 1.4, "h264": 1.0, "mpeg4": 0.7, "mpeg2video": 0.5, "av1": 0.5,
}  # fmt: skip
QUALITY_MARGIN: float = 0.15  # weighted bitrates within this fraction of the best count as equal
MAIN_LONGER_MARGIN: float = 1.0  # s; among equal ones a longer version (extra intro) wins only
# beyond this: smaller differences are a few frames or audio priming

# mkvmerge decodes paths and encodes output with the locale's charset; in a non-UTF-8
# locale (e.g. C/POSIX) it cannot open non-ASCII paths and truncates its JSON.
TOOL_ENV: dict[str, str] = {**os.environ, "LC_ALL": "C.UTF-8"}
PROGRESS_LINE: re.Pattern[str] = re.compile(r"Progress: (\d+)%")  # mkvmerge, English via TOOL_ENV
MIN_FFMPEG: tuple[int, int] = (5, 1)  # decode_frames uses -fps_mode, added in ffmpeg 5.1
FFMPEG_VERSION: re.Pattern[str] = re.compile(r"ffmpeg version n?(\d+)\.(\d+)")
TS_WRAP: float = 2**33 / 90000  # s; MPEG-TS timestamps are 33 bit at 90 kHz and wrap here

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
    """An audio track as listed by mkvmerge -J."""

    id: int
    codec: str
    channels: int
    lang: str | None  # normalized, None if untagged or not in LANGUAGES
    tag: str | None  # raw tag for display ('rus'), None if untagged


class Args(argparse.Namespace):
    """Typed namespace of the command line options."""

    folder: str
    output: str | None
    recursive: bool
    no_suffix_lang: str | None
    default_lang: str
    tolerance: float
    no_frame_check: bool
    dry_run: bool
    overwrite: bool
    log_file: str | None


def normalize_lang(text: str | None) -> str | None:
    """'German', 'de-DE', 'deu' -> 'ger'; unknown/'und' -> None"""
    if not text:
        return None
    return ALIASES.get(text.strip().lower().split("-")[0])


def lang_tag(properties: dict[str, Any]) -> str | None:
    """
    Raw language tag of a track for display: ISO 639-2 if set, else BCP 47; 'und' -> None.
    The reverse of MediaFile's lookup order on purpose: the tag is only shown when neither
    normalizes, and then the ISO 639-2 code matches the codes the other messages use.
    """
    for key in ("language", "language_ietf"):
        value: str = str(properties.get(key) or "").strip().lower()
        if value and value != "und":
            return value
    return None


def stream_bitrate(stream: dict[str, Any]) -> float | None:
    """
    Bitrate of an ffprobe stream in bit/s: bit_rate, else mkvmerge's statistics tag BPS
    (MKV streams have no bit_rate); None if neither is set.
    """
    tags: dict[str, Any] = stream.get("tags", {})
    for value in (stream.get("bit_rate"), tags.get("BPS"), tags.get("BPS-eng")):
        try:
            rate: float = float(str(value))  # ffprobe gives strings; 'None' fails like 'N/A'
        except ValueError:
            continue
        if rate > 0:
            return rate
    return None


def split_name(stem: str) -> tuple[str, str | None]:
    """'S01E01 - English' -> ('S01E01', 'eng');  'S01E01' -> ('S01E01', None)"""
    if " - " in stem:
        base: str
        suffix: str
        base, suffix = stem.rsplit(" - ", 1)
        # 2-letter suffixes are too often titles ('Stephen King - It', '... - Es').
        # A hyphen is only accepted for a region code ('de-DE', 'en-US'): normalize_lang
        # would read 'En-Garde' as 'en' and 'Deutsch-Englisch' as German only.
        parts: list[str] = suffix.strip().split("-")
        region_coded: bool = len(parts) == 2 and len(parts[1]) == 2 and parts[1].isalpha()
        single: bool = len(parts) == 1 and len(parts[0]) > 2
        lang: str | None = normalize_lang(suffix) if single or region_coded else None
        if lang:
            return base.strip(), lang
    return stem.strip(), None


def lang_name(code: str | None) -> str:
    """Track name for a language code ('ger' -> 'Deutsch'), '?' if unknown."""
    return TRACK_NAMES.get(code, code) if code else "?"


def audio_quality(track: AudioTrack) -> tuple[int, int]:
    """Sort key of an audio track: channel count, then codec rank (CODEC_RANKS)."""
    codec: str = track["codec"].lower()
    rank: int = next((r for name, r in CODEC_RANKS if name in codec), 0)
    return track["channels"], rank


def fps_text(fps: Fraction | None) -> str:
    """Frame rate for messages ('23.976', '25'), '?' if unknown."""
    return f"{float(fps):.3f}".rstrip("0").rstrip(".") if fps else "?"


def parse_rate(text: str | None) -> Fraction | None:
    """'30000/1001' -> Fraction; '0/0', '0/1' or garbage -> None"""
    try:
        rate: Fraction = Fraction(text or "0")
    except (ValueError, ZeroDivisionError):
        return None
    return rate or None


def run_tool(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Runs an external tool under TOOL_ENV and returns its decoded output."""
    # Callers interpret the exit code themselves (mkvmerge uses 1 for warnings).
    return subprocess.run(
        cmd, check=False, capture_output=True, env=TOOL_ENV, encoding="utf-8", errors="replace"
    )


def run_with_progress(
    cmd: list[str], on_progress: Callable[[int], None]
) -> subprocess.CompletedProcess[str]:
    """Runs mkvmerge like run_tool(), passing its progress percentages to on_progress."""
    # Universal newlines split mkvmerge's "Progress: N%\r" updates into lines. stderr is merged
    # into stdout, so neither pipe can fill up and block mkvmerge.
    kept: list[str] = []
    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=TOOL_ENV,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        try:
            for line in cast(IO[str], proc.stdout):
                match: re.Match[str] | None = PROGRESS_LINE.fullmatch(line.strip())
                if match:
                    on_progress(int(match[1]))
                else:
                    kept.append(line)
        except BaseException:  # Ctrl+C included: do not leave mkvmerge writing the .part file
            proc.kill()
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, "".join(kept), "")


def progress_bar(percent: int, width: int = 30) -> str:
    """Text progress bar for a percentage, clamped to 0-100."""
    clamped: int = min(max(percent, 0), 100)
    filled: int = round(width * clamped / 100)
    return f"[{'█' * filled}{'░' * (width - filled)}] {clamped:3d}%"


def terminal() -> TextIO | None:
    """The terminal behind stdout, bypassing the log, or None if stdout is not a terminal."""
    stream: TextIO = sys.stdout.stream if isinstance(sys.stdout, Tee) else sys.stdout
    return stream if stream.isatty() else None


def run_with_bar(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Runs mkvmerge with a progress bar on the terminal; the log does not get it."""
    screen: TextIO | None = terminal()
    if screen is None:
        return run_with_progress(cmd, lambda _: None)

    def show(percent: int) -> None:
        screen.write(f"\r    {progress_bar(percent)}")
        screen.flush()

    try:
        return run_with_progress(cmd, show)
    finally:
        screen.write("\r\033[K")  # clear the bar line for the result line
        screen.flush()


def run_json(cmd: list[str]) -> dict[str, Any]:
    """Runs a tool that prints JSON (ffprobe, mkvmerge -J) and parses its output."""
    r: subprocess.CompletedProcess[str] = run_tool(cmd)
    if r.returncode not in (0, 1) or not r.stdout.strip():
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or "no output")
    try:
        data: dict[str, Any] = json.loads(r.stdout)
    except json.JSONDecodeError as e:  # e.g. ffprobe exits with 1 after printing "{"
        raise RuntimeError(r.stderr.strip() or f"unreadable output: {e}") from e
    return data


class MediaFile:
    """One video file with its language, tracks and video properties."""

    path: Path
    base: str
    suffix_lang: str | None
    lang: str | None
    track: int | None  # selected audio track ID (mkvmerge numbering)
    warnings: list[str]
    offset: float  # video offset measured against main (s): partner frames come this much later
    audio_starts: dict[int, float]  # audio track ID -> its start minus the video start (s)
    audio_mux_starts: dict[int, float]  # audio track ID -> its start when muxed without video
    video_mux_start: float  # where mkvmerge puts the video when this file is the main one
    ts_wraps: bool  # MPEG-TS timestamps wrap around: video_mux_start does not hold
    delay_error: str | None  # why audio_starts could not be read
    video_start: float  # timestamp of the video's first frame (s)
    seek_shift: float  # video start minus container start: -ss counts from the latter
    duration: float  # of the container: counts leading or trailing streams
    video_duration: float  # span of the video stream, compared between versions
    width: int
    height: int
    video_codec: str  # ffprobe codec_name, '' if unknown
    video_bitrate: float | None  # bit/s of the video stream, None if the file does not say
    other_bitrate: float  # known bit/s of all other streams (audio, subtitles)
    fps: Fraction | None  # used to sample frames
    rates: list[Fraction]  # average and base frame rate, compared between versions
    video_ids: list[int]
    audio: list[AudioTrack]

    def __init__(self, path: Path) -> None:
        """Analyses path with ffprobe and mkvmerge -J; raises RuntimeError if that fails."""
        self.path = path
        self.base, self.suffix_lang = split_name(path.stem)
        self.lang = None
        self.track = None
        self.warnings = []
        self.delay_error = None
        self.offset = 0.0

        ff: dict[str, Any] = run_json(
            [
                "ffprobe",
                "-v",
                "error",
                "-of",
                "json",
                "-show_entries",
                "format=duration,format_name,start_time:stream=index,codec_type,codec_name,width,"
                "height,r_frame_rate,avg_frame_rate,start_time,duration,bit_rate:stream_tags=BPS,BPS-eng"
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
        self.video_start = float(v.get("start_time") or 0)
        self.seek_shift = self.video_start - float(ff.get("format", {}).get("start_time") or 0)
        formats: list[str] = str(ff.get("format", {}).get("format_name", "")).split(",")
        # Matroska streams have no duration, and the format duration is the end timestamp when
        # ffmpeg wrote the file but the span from the earliest stream when mkvmerge did: the
        # last video packet is read instead. Elsewhere the format duration is that span.
        if "matroska" in formats:
            end: float = video_end(path, self.duration) if self.duration else 0.0
            self.video_duration = max(end - self.video_start, 0.0) if end else 0.0
        else:
            self.video_duration = float(v.get("duration") or 0) or max(
                self.duration - self.seek_shift, 0.0
            )
        self.width = v.get("width", 0)
        self.height = v.get("height", 0)
        self.video_codec = str(v.get("codec_name") or "")
        self.video_bitrate = stream_bitrate(v)
        self.other_bitrate = sum(
            stream_bitrate(s) or 0.0
            for s in ff.get("streams", [])
            if s.get("codec_type") != "video"
        )
        # r_frame_rate is the timebase-like base rate: for VFR or soft-telecined video it can
        # be a multiple of the real rate. The average is closer to what is shown.
        avg: Fraction | None = parse_rate(v.get("avg_frame_rate"))
        base: Fraction | None = parse_rate(v.get("r_frame_rate"))
        self.fps = avg or base
        self.rates = [r for r in (avg, base) if r]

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
                "tag": lang_tag(t.get("properties", {})),
            }
            for t in tracks
            if t["type"] == "audio"
        ]

        # Where mkvmerge puts the tracks: Matroska and AVI keep their timestamps, MPEG TS counts
        # from its earliest stream (of all, selected or not), and MP4/MOV audio muxed without
        # its video (-D) starts at 0. ffprobe's format name is used: mkvmerge's container type
        # string differs by version.
        origin: float = float(ff.get("format", {}).get("start_time") or 0)
        # ffprobe unwraps a wraparound (a negative start, or an end past TS_WRAP), mkvmerge
        # keeps the raw timestamps: the origin does not hold, and process_group skips such a
        # main file.
        self.ts_wraps = "mpegts" in formats and (origin < 0 or origin + self.duration > TS_WRAP)
        if "mpegts" not in formats:
            origin = 0.0
        v_start: float = float(v.get("start_time") or 0)
        self.video_mux_start = v_start - origin
        self.audio_starts = {}
        self.audio_mux_starts = {}
        ff_audio: list[dict[str, Any]] = [
            s for s in ff.get("streams", []) if s.get("codec_type") == "audio"
        ]
        starts: list[float] = [float(s.get("start_time") or 0) for s in ff_audio]
        if len(ff_audio) != len(self.audio):
            if any(abs(start - v_start) >= 0.001 for start in starts):  # else nothing is lost
                self.delay_error = (
                    f"audio start not readable (ffprobe lists {len(ff_audio)}, mkvmerge "
                    f"{len(self.audio)} audio tracks) - the merge stops if a track does not "
                    "start with the video"
                )
            starts = [v_start] * len(self.audio)
        for a, start in zip(self.audio, starts, strict=True):
            self.audio_starts[a["id"]] = start - v_start
            self.audio_mux_starts[a["id"]] = 0.0 if "mov" in formats else start - origin

    @property
    def pixels(self) -> int:
        """Video resolution as the number of pixels."""
        return self.width * self.height

    def detect_lang(self, no_suffix_lang: str | None) -> str | None:
        """Sets and returns the file's language: suffix, --no-suffix-lang or the tags."""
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
            track = max(matching, key=audio_quality)  # several: the best
        elif len(self.audio) == 1:
            track = self.audio[0]
            if track["lang"] and track["lang"] != self.lang:
                self.warnings.append(
                    f"audio track is tagged '{track['lang']}', file name says "
                    f"'{self.lang}' - using it anyway (only audio track)"
                )
        elif self.audio and all(a["lang"] is None for a in self.audio):
            track = max(self.audio, key=audio_quality)
            self.warnings.append(
                f"no audio track is tagged - using the best of {len(self.audio)}: "
                f"{describe_track(track)}"
            )
        else:
            return None
        self.track = track["id"]
        return self.track


@dataclass
class OutputTrack:
    """An audio track planned for the result."""

    file: MediaFile
    from_main: bool
    track_id: int
    lang: str
    sync_ms: int  # mkvmerge --sync delay (partners only)
    start: float  # expected start in the result relative to its video (partners only)


def partner_start(f: MediaFile, track_id: int) -> float:
    """
    Where a partner's track must start relative to main's video: its start relative to its own
    video, minus the video offset (partner frames come that much later).
    """
    return f.audio_starts[track_id] - f.offset


def track_sync_ms(main: MediaFile, f: MediaFile, track_id: int) -> int:
    """--sync delay (ms) moving a partner's track from where mkvmerge puts it to partner_start."""
    shift: float = main.video_mux_start - f.audio_mux_starts[track_id]
    return round((partner_start(f, track_id) + shift) * 1000)


def describe_track(a: AudioTrack) -> str:
    """'ID 2 (eng AC-3 6ch)' for notes."""
    return f"ID {a['id']} ({a['lang'] or a['tag'] or 'und'} {a['codec']} {a['channels']}ch)"


def best_candidate(found: list[tuple[MediaFile, AudioTrack]]) -> tuple[MediaFile, AudioTrack]:
    """Best track of one language by audio_quality; on a tie the first."""
    return max(found, key=lambda candidate: audio_quality(candidate[1]))


def plan_tracks(files: list[MediaFile]) -> tuple[list[OutputTrack], list[str]]:
    """
    Picks each file's selected track for its language, plus the best audio track of every other
    known language across files (main first), including that of a rejected file.

    Returns the tracks, ordered by the files' own languages and then by first appearance,
    and notes on the tracks not taken.
    """
    # A file named with a language always supplies it: tags can be wrong (see detect_lang),
    # so a track tagged with that language in another file must not replace it.
    owners: dict[str, MediaFile] = {f.lang: f for f in files if f.lang}
    candidates: dict[str, list[tuple[MediaFile, AudioTrack]]] = {
        f.lang: [] for f in files if f.lang
    }
    notes: list[str] = []
    for f in files:
        for a in f.audio:
            # The selected track belongs to the file's language even if tagged otherwise.
            lang: str | None = f.lang if a["id"] == f.track else a["lang"]
            if lang is None:
                reason: str = "language not in LANGUAGES" if a["tag"] else "language unknown"
                notes.append(f"{f.path.name}: {describe_track(a)} - {reason}")
                continue
            owner: MediaFile | None = owners.get(lang)
            if owner is not None and a["id"] != f.track:
                notes.append(
                    f"{f.path.name}: {describe_track(a)} - {owner.path.name} ID {owner.track} "
                    "is used"
                )
                continue
            candidates.setdefault(lang, []).append((f, a))

    tracks: list[OutputTrack] = []
    for lang, found in candidates.items():
        best_file: MediaFile
        best: AudioTrack
        best_file, best = best_candidate(found)
        for f, a in found:
            if a is not best:
                notes.append(
                    f"{f.path.name}: {describe_track(a)} - "
                    f"{best_file.path.name} {describe_track(best)} is better"
                )
        from_main: bool = best_file is files[0]
        sync_ms: int = 0
        start: float = 0.0
        if not from_main:
            sync_ms = track_sync_ms(files[0], best_file, best["id"])
            start = partner_start(best_file, best["id"])
        tracks.append(OutputTrack(best_file, from_main, best["id"], lang, sync_ms, start))
    return tracks, notes


def video_scores(files: list[MediaFile]) -> dict[MediaFile, float]:
    """
    Quality score per file: video bitrate times VIDEO_CODEC_FACTORS. If any file lacks the
    video bitrate, all use the total rate (size / duration) minus the known rates of the other
    streams: mixed rates are not comparable. A stream without a known rate (e.g. lossless audio
    in an MKV without statistics tags) then still counts as video.
    """
    use_video: bool = all(f.video_bitrate for f in files)
    scores: dict[MediaFile, float] = {}
    for f in files:
        rate: float
        if use_video:
            rate = f.video_bitrate or 0.0
        else:
            total: float = f.path.stat().st_size * 8 / f.duration if f.duration else 0.0
            rate = max(total - f.other_bitrate, 0.0)
        scores[f] = rate * VIDEO_CODEC_FACTORS.get(f.video_codec, 1.0)
    return scores


def pick_main(group: list[MediaFile]) -> MediaFile:
    """
    The file whose video goes into the result: most pixels, then the best video_scores();
    among scores within QUALITY_MARGIN the longer version (beyond MAIN_LONGER_MARGIN), so an
    extra intro stays in the picture and the other audio is delayed instead of cut.
    Without video bitrates the scores can favour a file for its bigger audio (see video_scores).
    """
    most_pixels: int = max(f.pixels for f in group)
    candidates: list[MediaFile] = [f for f in group if f.pixels == most_pixels]
    scores: dict[MediaFile, float] = video_scores(candidates)
    best: float = max(scores.values())
    candidates = [f for f in candidates if scores[f] >= best * (1 - QUALITY_MARGIN)]
    longest: float = max(f.video_duration for f in candidates)
    candidates = [f for f in candidates if f.video_duration > longest - MAIN_LONGER_MARGIN]
    return max(candidates, key=scores.__getitem__)


def video_text(f: MediaFile) -> str:
    """Video description for messages ('1920x1080 HEVC 8.2 Mbit/s')."""
    text: str = f"{f.width}x{f.height}"
    if f.video_codec:
        text += f" {f.video_codec.upper()}"
    if f.video_bitrate:
        text += f" {f.video_bitrate / 1e6:.1f} Mbit/s"
    return text


def compare(main: MediaFile, other: MediaFile, tolerance: float) -> tuple[bool, str]:
    """Checks that other matches main in frame rate and duration; returns (ok, reason)."""
    # The frame check and the duration comparison need it; without, both run on nonsense.
    if not other.duration or not other.video_duration:
        return False, "duration unreadable"
    if not main.fps or not other.fps:
        return False, "frame rate not readable"
    if not any(abs(float(a) - float(b)) <= 0.01 for a in main.rates for b in other.rates):
        ratio: float = main.video_duration / other.video_duration if other.video_duration else 0
        hint: str = (
            " - probably PAL speedup, audio would have to be stretched"
            if abs(ratio - float(other.fps / main.fps)) < 0.003
            else ""
        )
        return False, f"frame rate {fps_text(other.fps)} instead of {fps_text(main.fps)}{hint}"
    diff: float = other.video_duration - main.video_duration
    if abs(diff) > tolerance:
        return False, (
            f"duration differs by {diff:+.1f} s ({diff / 60:+.1f} min) - probably a different cut"
        )
    return True, f"duration difference {diff:+.2f} s"


Frames: TypeAlias = npt.NDArray[np.float32]


def decode_frames(f: MediaFile, position: float, skip: int, count: int, fps: Fraction) -> Frames:
    """
    Tiny grayscale frames on the fps grid from position (s, counted from the video stream's
    start), each z-normalized (black -> 0), without the first skip grid frames, at most count
    of them. Fewer come back if decoding starts late.
    """
    w: int
    h: int
    w, h = FRAME_SIZE
    # -ss before -i counts from the container's start (the earliest stream, e.g. AAC audio with
    # priming). -copyts keeps the file's timestamps: without it, ffmpeg counts MPEG-TS from the
    # start of the selected stream instead of the seek point. The first setpts puts the fps
    # grid (time base 1/fps) at position; the second keeps the rawvideo output from padding
    # up to the first frame left by trim. V skips attached cover pictures. passthrough: the fps
    # filter already made the grid; ffmpeg >= 7's output frame-rate sync would otherwise
    # duplicate frames (3 s at 23.976 fps gave 74 instead of 72), so clip and window drift.
    # -fps_mode needs ffmpeg >= 5.1 (MIN_FFMPEG); its predecessor -vsync is gone in FFmpeg master.
    cmd: list[str] = [
        "ffmpeg", "-v", "error", "-nostdin", "-copyts",
        "-ss", f"{position + f.seek_shift:.6f}", "-i", str(f.path), "-map", "0:V:0",
        "-vf", f"setpts=PTS-{f.video_start + position:.6f}/TB,"
        f"fps={fps.numerator}/{fps.denominator},trim=start_pts={skip}:end_pts={skip + count},"
        f"setpts=PTS-STARTPTS,scale={w}:{h},format=gray",
        "-fps_mode", "passthrough", "-f", "rawvideo", "-",
    ]  # fmt: skip
    r: subprocess.CompletedProcess[bytes] = subprocess.run(
        cmd, check=False, capture_output=True, env=TOOL_ENV
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode(errors="replace").strip() or "ffmpeg failed")
    raw: npt.NDArray[np.uint8] = np.frombuffer(r.stdout, dtype=np.uint8)
    frames: Frames = raw[: raw.size - raw.size % (w * h)].reshape(-1, w * h).astype(np.float32)
    frames -= frames.mean(axis=1, keepdims=True)
    std: Frames = frames.std(axis=1, keepdims=True)
    return np.divide(frames, std, out=np.zeros_like(frames), where=std > 1)


def read_frames(f: MediaFile, start: float, length: float, fps: Fraction) -> Frames:
    """
    Decodes length seconds from start (counted from the video stream's start) with
    decode_frames, seeking earlier until no frame is missing. Raises RuntimeError if ffmpeg
    fails or cannot decode from start.
    """
    count: int = math.ceil(round(length * fps, 6))
    # Frames within END_ALLOWANCE of the end are not required. A window reaching that far cannot
    # tell a late decoding start, but the first margin covers usual keyframe distances.
    needed: int = min(count, max(int((f.video_duration - END_ALLOWANCE - start) * fps), 0))
    # Whole frames, so the grid keeps start's phase; not before the container's start, where
    # ffmpeg returns no frames from some MPEG-TS
    to_file_start: int = max(math.floor((start + f.seek_shift) * fps), 0)
    for margin in SEEK_MARGINS:
        skip: int = min(round(margin * fps), to_file_start)
        frames: Frames = decode_frames(f, start - skip / float(fps), skip, count, fps)
        if len(frames) >= needed or skip == to_file_start:
            return frames
    raise RuntimeError(f"cannot decode from {start:.3f} s: keyframes too far apart")


def match_clip(clip: Frames, window: Frames) -> int | None:
    """Index in window where clip fits best, None if the match is weak or not unique."""
    n: int = len(clip)
    if n == 0 or len(window) < n:
        return None
    # Mean Pearson correlation of the frame pairs for every shift
    scores: list[float] = [
        float(np.einsum("ij,ij->", clip, window[k : k + n])) / clip.size
        for k in range(len(window) - n + 1)
    ]
    best: int = max(range(len(scores)), key=scores.__getitem__)
    others: list[float] = scores[: max(best - 2, 0)] + scores[best + 3 :]
    if scores[best] < SYNC_MIN_CORR:
        return None
    if others and scores[best] - max(others) < SYNC_MIN_MARGIN:
        return None  # static scene: many shifts fit equally well
    return best


def measure_offset(main: MediaFile, other: MediaFile) -> tuple[bool, float | None, str]:
    """
    Measures how much later (+) or earlier (-) other shows the same frames as main.
    Returns (accepted, offset in seconds or None if not measurable or unclear, description).
    """
    fps: Fraction = main.fps or Fraction(25)
    frame: float = 1 / float(fps)
    # Extra content (a logo, an intro, longer credits) at the start, in the middle or at the end
    # puts the true offset between 0 and the duration difference, so search all of that range.
    diff: float = other.video_duration - main.video_duration
    n_before: int = round((SYNC_SEARCH + max(-diff, 0)) * fps)
    after: float = SYNC_SEARCH + max(diff, 0)
    offsets: list[float] = []
    errors: list[str] = []
    for p in SYNC_POINTS:
        # Both reads start on main's frame grid, counted from each file's video start, a quarter
        # frame before a frame: the decoded frames then do not depend on how the seek and the
        # fps filter treat frames near the start, nor on ms-rounded timestamps, and the window
        # has the same phase as the clip.
        i: int = max(round(p * main.video_duration * fps), 1)
        t: float = (i - 0.25) * frame
        # Near the file start, start is a quarter frame below 0. ffmpeg accepts that, and
        # clamping it to 0 would move the window off main's frame grid.
        start: float = t - min(n_before, i) * frame
        try:
            clip: Frames = read_frames(main, t, SYNC_CLIP, fps)
            window: Frames = read_frames(other, start, t - start + SYNC_CLIP + after, fps)
        except RuntimeError as e:  # one bad spot is treated like an unusable scene
            errors.append(str(e))
            continue
        k: int | None = match_clip(clip, window)
        if k is not None:
            offsets.append(start + k * frame - t)
    if len(errors) == len(SYNC_POINTS):
        return False, None, f"frame check failed: {errors[-1]}"

    failed: str = f", {len(errors)} failed" if errors else ""
    points: str = f"{len(offsets)}/{len(SYNC_POINTS)} points"
    if len(offsets) < SYNC_MIN_POINTS:
        return True, None, f"⚠ sync not verifiable ({points} usable{failed})"
    return judge_offsets(offsets, frame, points + failed)


def judge_offsets(
    offsets: list[float], frame: float, points: str
) -> tuple[bool, float | None, str]:
    """
    Turns the offsets measured at the usable points into measure_offset's result.
    points describes them for the message.
    """
    median: float = float(np.median(offsets))
    if max(abs(o - median) for o in offsets) > 1.5 * frame:
        return (
            False,
            None,
            (
                f"offset varies ({min(offsets):+.3f} s … {max(offsets):+.3f} s) "
                "- probably a different cut"
            ),
        )
    # Points that disagree by a frame (timestamp jitter, e.g. H.264 in AVI) can put the median
    # up to 2 frames away from a true offset of 0, but a real 1-2 frame offset with one outlier
    # looks the same. Neither is corrected, and the result is flagged for a spot check;
    # agreeing points are corrected. The median of an even split is a half frame (plus float
    # error), so it is rounded.
    spread: float = max(offsets) - min(offsets)
    in_frames: float = round(abs(median) / frame, 6)
    if in_frames < 0.5:
        return True, 0.0, f"in sync ({points})"
    if in_frames < 2.5 and spread > frame / 2:
        return (
            True,
            None,
            (
                f"⚠ offset unclear ({points}, {min(offsets):+.3f} s … {max(offsets):+.3f} s) "
                "- not corrected"
            ),
        )
    return True, median, f"offset {median:+.3f} s ({points}) → corrected"


def track_label(t: OutputTrack) -> str:
    """Audio track description for messages ('English -40 ms')."""
    return lang_name(t.lang) + (f" {t.sync_ms:+d} ms" if t.sync_ms else "")


def first_packet_duration(path: Path, audio_index: int) -> float:
    """Duration of the first packet of the file's audio stream audio_index."""
    packets: list[dict[str, Any]] = run_json(
        ["ffprobe", "-v", "error", "-of", "json", "-select_streams", f"a:{audio_index}",
         "-read_intervals", "%+#1", "-show_entries", "packet=duration_time", str(path)]
    ).get("packets", [])  # fmt: skip
    return float(packets[0].get("duration_time") or 0) if packets else 0.0


def video_end(path: Path, duration: float) -> float:
    """End timestamp of the video stream (s), read from its packets near duration; 0 if none."""
    packets: list[dict[str, Any]] = run_json(
        ["ffprobe", "-v", "error", "-of", "json", "-select_streams", "V:0",
         "-read_intervals", f"{max(duration - END_READ, 0.0):.3f}%",
         "-show_entries", "packet=pts_time,duration_time", str(path)]
    ).get("packets", [])  # fmt: skip
    # The maximum, not the last packet: with B-frames packets come in decoding order
    return max(
        (
            float(p["pts_time"]) + float(p.get("duration_time") or 0)
            for p in packets
            if p.get("pts_time") not in (None, "N/A")
        ),
        default=0.0,
    )


def check_starts(part: Path, ordered: list[OutputTrack]) -> str | None:
    """
    Partner tracks must start where OutputTrack.start says, whatever mkvmerge does with their
    timestamps when the video is dropped. Returns what is wrong, if anything.
    The result must have one audio track per entry in ordered, in that order.
    """
    streams: list[dict[str, Any]] = run_json(
        ["ffprobe", "-v", "error", "-of", "json", "-show_entries",
         "stream=codec_type,start_time", str(part)]
    ).get("streams", [])  # fmt: skip
    v_start: float = next(
        (float(s.get("start_time") or 0) for s in streams if s.get("codec_type") == "video"),
        0.0,
    )
    starts: list[float] = [
        float(s.get("start_time") or 0) - v_start for s in streams if s.get("codec_type") == "audio"
    ]
    # A track meant to start before the result's start (timestamp 0) loses whole packets, so
    # the first one left may start up to one codec frame late: ~25 ms for AAC or AC-3, but
    # ~90 ms for FLAC or ALAC. The frame length is read from the partner file: mkvmerge laces
    # FLAC and ALAC, and ffprobe then reports no packet durations in the result.
    for t, start in zip(ordered, starts, strict=True):
        cut: bool = v_start + t.start < 0
        expected: float = 0.0 - v_start if cut else t.start  # 0.0 - : never -0.000 in messages
        if t.from_main or abs(start - expected) <= START_TOLERANCE:
            continue
        error: str = f"{lang_name(t.lang)} starts at {start:.3f} s, expected {expected:.3f} s"
        # With a delay_error, ffprobe and mkvmerge list different audio tracks: no index
        if not cut or t.file.delay_error:
            return error
        # ffprobe lists the audio tracks in mkvmerge's order, as audio_starts relies on too
        index: int = next(n for n, a in enumerate(t.file.audio) if a["id"] == t.track_id)
        if not 0 <= start - expected <= first_packet_duration(t.file.path, index):
            return error
    return None


def part_path(target: Path) -> Path:
    """The file mkvmerge writes before it is verified and renamed to target."""
    return target.with_name(target.name + ".part")


def remove_stale_part(target: Path, dry_run: bool) -> None:
    """Removes target's .part file left by a killed run; a dry run only reports it."""
    part: Path = part_path(target)
    if not part.exists():
        return
    if dry_run:
        print(f"  note: stale partial file from an interrupted run: {part.name}")
        return
    try:
        part.unlink()
    except OSError as e:
        print(f"  ⚠ cannot remove stale partial file {part.name}: {e}")
        return
    print(f"  note: removed stale partial file from an interrupted run: {part.name}")


def mkvmerge_warnings(output: str) -> list[str]:
    """The warnings in mkvmerge's output (exit code 1), e.g. timestamp gaps in a track."""
    # Worth knowing when spot-checking the results; the output is English via TOOL_ENV.
    return [
        line.removeprefix("Warning:").strip()
        for line in output.splitlines()
        if line.startswith("Warning:")
    ]


def result_order(tracks: list[OutputTrack], default_lang: str) -> list[OutputTrack]:
    """The audio tracks in their order in the result: default language first."""
    return sorted(tracks, key=lambda t: t.lang != default_lang)


def merge_command(
    main: MediaFile, tracks: list[OutputTrack], part: Path, default_lang: str
) -> tuple[list[str], list[OutputTrack]]:
    """mkvmerge command writing main's video and tracks to part; also the tracks in result order."""
    # Inputs follow the tracks: a file can supply several, and main comes first for its video.
    inputs: list[MediaFile] = [main]
    for t in tracks:
        if t.file not in inputs:
            inputs.append(t.file)
    default: OutputTrack = next((t for t in tracks if t.lang == default_lang), tracks[0])
    cmd: list[str] = ["mkvmerge", "-o", str(part)]
    for i, f in enumerate(inputs):
        own: list[OutputTrack] = [t for t in tracks if t.file is f]
        cmd += ["-a", ",".join(str(t.track_id) for t in own)]
        for t in own:
            cmd += [
                "--language",
                f"{t.track_id}:{t.lang}",
                "--track-name",
                f"{t.track_id}:{lang_name(t.lang)}",
                "--default-track-flag",
                f"{t.track_id}:{'yes' if t is default else 'no'}",
            ]
            if t.sync_ms:
                cmd += ["--sync", f"{t.track_id}:{t.sync_ms}"]
        if i == 0:
            for v in f.video_ids:
                cmd += ["--default-track-flag", f"{v}:yes"]
        else:  # from partner files take audio only
            cmd += ["-D", "-S", "-B", "-M", "--no-chapters", "--no-global-tags"]
        cmd.append(str(f.path))
    # Track order: video, then default language first, then remaining audio tracks
    order: list[str] = [f"0:{v}" for v in main.video_ids]
    ordered: list[OutputTrack] = result_order(tracks, default_lang)
    order += [f"{inputs.index(t.file)}:{t.track_id}" for t in ordered]
    cmd += ["--track-order", ",".join(order)]
    return cmd, ordered


def merge(
    main: MediaFile, tracks: list[OutputTrack], target: Path, default_lang: str, tolerance: float
) -> tuple[str | None, list[str]]:
    """
    Writes main's video and the planned audio tracks to target and verifies the result.
    Returns what went wrong, if anything, and mkvmerge's warnings.
    """
    part: Path = part_path(target)
    cmd: list[str]
    ordered: list[OutputTrack]
    cmd, ordered = merge_command(main, tracks, part, default_lang)

    # The finally also removes the .part file on exceptions and Ctrl+C; run_with_progress
    # kills mkvmerge before re-raising. After SIGTERM, kill or a power loss the next run
    # removes it (remove_stale_part).
    try:
        r: subprocess.CompletedProcess[str] = run_with_bar(cmd)
        if r.returncode < 0:
            return f"mkvmerge killed by signal {-r.returncode}", []
        if r.returncode not in (0, 1):
            errors: list[str] = [line for line in r.stdout.splitlines() if "Error" in line]
            return (errors[-1] if errors else r.stdout.strip()[-300:]), []
        warnings: list[str] = mkvmerge_warnings(r.stdout)
        for w in warnings:
            print(f"  ⚠ mkvmerge: {w}")

        # Sanity check: video duration and number of audio tracks of the result. The video is
        # main's, so both durations are measured the same way, whoever wrote the files; the
        # container durations are not (see MediaFile) and include delayed partner audio.
        result: MediaFile = MediaFile(part)
        n_audio: int = len(result.audio)
        duration: float = result.video_duration
        if not duration:
            return "sanity check failed (duration of the result unreadable)", warnings
        if n_audio != len(tracks) or abs(duration - main.video_duration) > max(tolerance, 2):
            return f"sanity check failed ({n_audio} audio tracks, {duration:.1f} s)", warnings
        error: str | None = check_starts(part, ordered)
        if error:
            return f"sanity check failed ({error})", warnings
        part.rename(target)
    finally:
        part.unlink(missing_ok=True)
    return None, warnings


def report_entry(name: str, status: str, labels: str, warnings: list[str]) -> tuple[str, str, str]:
    """Summary entry of a group to merge: warnings mark the status with ⚠ and follow labels."""
    suffix: str = " ⚠" if warnings else ""
    return name, status + suffix, "; ".join([labels, *warnings])


def process_folder(folder: Path, out_folder: Path, args: Args, report: Report) -> None:
    """Groups the folder's video files by base name and merges each group."""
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
    """Analyses, checks and merges one group of language versions into target."""
    remove_stale_part(target, args.dry_run)
    try:
        group: list[MediaFile] = [MediaFile(p) for p in group_paths]
    except RuntimeError as e:
        print(f"  ✗ analysis failed: {e}")
        report.append((name, "error", str(e)))
        return

    for f in group:
        f.detect_lang(args.no_suffix_lang)
        tracks: str = (
            ", ".join(
                f"ID {a['id']}={a['lang'] or a['tag'] or 'und'} {a['codec']} {a['channels']}ch"
                for a in f.audio
            )
            or "none"
        )
        print(
            f"  {f.path.name}\n"
            f"     language: {f.lang or '?':4}  {f.width}x{f.height}  "
            f"{fps_text(f.fps)} fps  {f.video_duration:.2f} s  audio: {tracks}"
        )

    reason: str
    ok: bool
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
        for w in f.warnings:
            print(f"  ⚠ {f.path.name}: {w}")

    # The result needs main's duration; compare() rejects the files left out here
    readable: list[MediaFile] = [f for f in group if f.duration and f.video_duration]
    if not readable:
        reason = "duration unreadable in every version"
        print(f"  ✗ {reason}")
        report.append((name, "skipped", reason))
        return
    # A wrapping TS breaks video_mux_start as main only; as a partner it merges fine
    usable: list[MediaFile] = [f for f in readable if not f.ts_wraps]
    if not usable:
        names: str = ", ".join(f"'{f.path.name}'" for f in readable)
        reason = f"MPEG-TS timestamps wrap around in {names}"
        print(f"  ✗ {reason}")
        report.append((name, "skipped", reason))
        return
    best: MediaFile = pick_main(readable)
    main: MediaFile = pick_main(usable)
    print(f"  video from: {main.path.name} ({video_text(main)}), audio ID {main.track}")
    if main is not best:
        note: str = (
            "video from the lower-ranked file: MPEG-TS timestamps wrap around in "
            f"'{best.path.name}'"
        )
        main.warnings.append(note)
        print(f"  ⚠ {main.path.name}: {note}")
    exists: bool = target.exists()
    if exists and not args.overwrite:
        print(f"  - {target.name} already exists (use --overwrite to replace)")
        report.append((name, "exists", str(target)))
        return
    accepted: list[tuple[MediaFile, str]] = []
    rejected: list[tuple[MediaFile, str]] = []
    unverified: dict[MediaFile, str] = {}
    for f in group:
        if f is main:
            continue
        ok, reason = compare(main, f, args.tolerance)
        offset: float | None = None
        sync_info: str
        if ok and not args.no_frame_check:
            ok, offset, sync_info = measure_offset(main, f)
            reason = f"{reason}, {sync_info}" if ok else sync_info
            if ok and offset is None:
                unverified[f] = sync_info.removeprefix("⚠ ")
        f.offset = offset or 0.0
        print(
            f"  {'✓' if ok else '✗'} {lang_name(f.lang)}: {reason}"
            + (f", audio ID {f.track}" if ok else "")
        )
        if ok and f.delay_error:  # the main file keeps its video, so only partners lose it
            f.warnings.append(f.delay_error)
            print(f"  ⚠ {f.path.name}: {f.delay_error}")
        (accepted if ok else rejected).append((f, reason))
    if not accepted:
        report.append((name, "skipped", "; ".join(r for _, r in rejected)))
        return
    partners: list[MediaFile] = [f for f, _ in accepted]
    planned: list[OutputTrack]
    notes: list[str]
    planned, notes = plan_tracks([main, *partners])
    for note in notes:
        print(f"  note: not taken: {note}")
    planned_langs: set[str] = {t.lang for t in planned}
    for f, reason in rejected:  # partly matching: still report the rest
        status: str = f"without {lang_name(f.lang)}"
        if f.lang in planned_langs:
            status = f"{lang_name(f.lang)} from tag"
            print(f"  note: {lang_name(f.lang)} taken from a track tagged with it instead")
        report.append((name, status, reason))
    # Shown in the summary too, so they do not scroll past on a library run
    warnings: list[str] = []
    for f in [main, *partners]:
        warnings += [f"{f.path.name}: {w}" for w in f.warnings]
        if f in unverified:
            warnings.append(f"{lang_name(f.lang)}: {unverified[f]}")
    ordered: list[OutputTrack] = result_order(planned, args.default_lang)
    labels: str = " + ".join(track_label(t) for t in ordered)

    if args.dry_run:
        print(f"  → would {'overwrite' if exists else 'create'}: {target}")
        report.append(report_entry(name, "mergeable", labels, warnings))
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    print("  … merging", flush=True)
    error: str | None
    merge_warnings: list[str]
    error, merge_warnings = merge(main, planned, target, args.default_lang, args.tolerance)
    # They may explain a failed sanity check, e.g. a timestamp gap and the duration
    mkvmerge_notes: list[str] = [f"mkvmerge: {w}" for w in merge_warnings]
    if error:
        print(f"  ✗ {error}")
        report.append((name, "error", "; ".join([error, *mkvmerge_notes])))
        return
    print(f"  ✓ done: {target}")
    warnings += mkvmerge_notes
    report.append(report_entry(name, "merged", labels, warnings))


class Tee:
    """Writes to the original stream and to the log file shared by stdout and stderr."""

    stream: TextIO
    log: TextIO

    def __init__(self, stream: TextIO, log: TextIO) -> None:
        self.stream = stream
        self.log = log

    def write(self, text: str) -> int:
        """Writes text to the stream and the log."""
        self.stream.write(text)
        self.log.write(text)
        return len(text)

    def flush(self) -> None:
        """Flushes the stream and the log."""
        self.stream.flush()
        self.log.flush()

    def __getattr__(self, name: str) -> Any:
        """Everything else (isatty, encoding, ...) comes from the stream."""
        return getattr(self.stream, name)


def timestamp() -> str:
    """Current local time for the log's start and end lines."""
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


def non_negative_float(text: str) -> float:
    """argparse type for --tolerance: a negative value would reject every partner."""
    try:
        value: float = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: '{text}'") from None
    if not value >= 0:  # also rejects nan
        raise argparse.ArgumentTypeError(f"must be >= 0, got {text}")
    return value


def parse_args() -> Args:
    """Parses the command line."""
    ap: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Merges language versions stored in separate files into one MKV."
    )
    ap.add_argument("folder", help="folder containing the episodes/movies")
    ap.add_argument(
        "-o",
        "--output",
        help="output folder (default: ~/emby_merged/<parent name>/<folder name>, "
        "with -r on a folder without videos of its own ~/emby_merged/<folder name>)",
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
        default="eng",
        metavar="LANG",
        help="audio track placed first and marked as default (default: eng)",
    )
    ap.add_argument(
        "--tolerance",
        type=non_negative_float,
        default=1.0,
        metavar="SEC",
        help="allowed difference of the video durations in seconds (default: 1.0)",
    )
    ap.add_argument(
        "--no-frame-check",
        action="store_true",
        help="skip comparing video frames to measure and correct the partners' offset",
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


def require_folder(path: Path) -> None:
    """Exit with a message unless *path* is a readable folder."""
    # is_dir() returns False for a missing path but raises on EACCES (e.g. an NFS mount).
    try:
        is_folder: bool = path.is_dir()
    except PermissionError:
        sys.exit(f"No permission to read folder: {path} (check the mount's user/group mapping)")
    if not is_folder:
        sys.exit(f"Folder not found: {path}")


def default_output(source: Path, recursive: bool) -> Path:
    """The output folder used without -o: ~/emby_merged/[<parent name>/]<folder name>."""
    # The parent keeps e.g. two shows' "Season 01" folders apart. A folder without videos of its
    # own, run with -r, is a show folder: its season subfolders do that. A season with an
    # Extras subfolder still has videos of its own and keeps its show's name.
    out: Path = Path.home() / "emby_merged"
    if not recursive or has_own_videos(source):
        out /= source.parent.name
    return out / source.name


def has_own_videos(folder: Path) -> bool:
    """Whether folder directly contains video files; True if it cannot be read (safe default)."""
    try:
        return any(p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS for p in folder.iterdir())
    except OSError:
        return True


def ffmpeg_version(text: str) -> tuple[int, int] | None:
    """Returns (major, minor) from ``ffmpeg -version`` output, None if it names no release."""
    # Git builds report e.g. "N-112345-gabcdef" and are newer than any release.
    match: re.Match[str] | None = FFMPEG_VERSION.match(text)
    if not match:
        return None
    return int(match[1]), int(match[2])


def run(args: Args) -> None:
    """Validates the options and processes the source folder (and subfolders with -r)."""
    for prog in ("ffprobe", "ffmpeg", "mkvmerge"):
        if not shutil.which(prog):
            sys.exit(
                f"'{prog}' not found - install ffmpeg and mkvtoolnix "
                "(e.g. sudo dnf install ffmpeg-free mkvtoolnix, "
                "or sudo apt install ffmpeg mkvtoolnix)"
            )
    version: tuple[int, int] | None = ffmpeg_version(run_tool(["ffmpeg", "-version"]).stdout)
    if version and version < MIN_FFMPEG:
        sys.exit(
            f"ffmpeg {version[0]}.{version[1]} is too old - need >= "
            f"{MIN_FFMPEG[0]}.{MIN_FFMPEG[1]} (Ubuntu 22.04 ships 4.4: use Ubuntu >= 24.04, "
            "Debian >= 12 or a static build, see README.md)"
        )
    for opt in ("no_suffix_lang", "default_lang"):
        value: str | None = getattr(args, opt)
        if value:
            code: str | None = normalize_lang(value)
            if not code:
                sys.exit(f"Unknown language '{value}' (known: {', '.join(LANGUAGES)})")
            setattr(args, opt, code)

    source: Path = Path(args.folder).expanduser().resolve()
    require_folder(source)
    # Only needed for the default, so -o skips the scan.
    out: Path = (
        Path(args.output).expanduser() if args.output else default_output(source, args.recursive)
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
    """Prints the status of every group and where the results are."""
    print("\n" + "=" * 70 + "\nSummary")
    if not report:
        print("  No file groups with multiple language versions found.")
    width: int = max((len(s) for _, s, _ in report), default=0)
    for name, status, info in report:
        print(f"  {status:{width}} {name}  ({info})")
    if any(s.startswith("merged") for _, s, _ in report):
        print(
            f"\nResults are in: {out}\n"
            "Spot-check a few files first, then replace the old ones and rescan Emby."
        )


def main() -> None:
    """Entry point: sets up the log, runs and exits with the run's status."""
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

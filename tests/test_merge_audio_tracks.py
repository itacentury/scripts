# SPDX-License-Identifier: GPL-3.0-or-later
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any, TextIO

import numpy as np
import pytest

import merge_audio_tracks as m

SCRIPT: Path = Path(m.__file__)
TOOLS: bool = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="ffmpeg/ffprobe/mkvmerge not installed")

FPS: int = 25
LENGTH: int = 16  # seconds; long enough for every sync point's search window


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("S01E01 - English", ("S01E01", "eng")),
        ("Movie (2002) - Deutsch", ("Movie (2002)", "ger")),
        ("S01E01 - de-DE", ("S01E01", "ger")),
        ("S01E01 - en-US", ("S01E01", "eng")),
        ("S01E01", ("S01E01", None)),
        ("Stephen King - It", ("Stephen King - It", None)),
        ("Movie - En-Garde", ("Movie - En-Garde", None)),
        ("Movie - Deutsch-Englisch", ("Movie - Deutsch-Englisch", None)),
        ("Show - S01E01 - Pilot", ("Show - S01E01 - Pilot", None)),
    ],
)
def test_split_name(stem: str, expected: tuple[str, str | None]) -> None:
    assert m.split_name(stem) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("German", "ger"),
        ("de-DE", "ger"),
        ("deu", "ger"),
        ("EN", "eng"),
        ("und", None),
        (None, None),
    ],
)
def test_normalize_lang(text: str | None, expected: str | None) -> None:
    assert m.normalize_lang(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023", (6, 1)),
        ("ffmpeg version 4.4.2-0ubuntu0.22.04.1 Copyright", (4, 4)),
        ("ffmpeg version n7.0.2 Copyright", (7, 0)),
        ("ffmpeg version 9.0.2 Copyright", (9, 0)),
        ("ffmpeg version N-112345-gabcdef Copyright", None),
        ("", None),
    ],
)
def test_ffmpeg_version(text: str, expected: tuple[int, int] | None) -> None:
    assert m.ffmpeg_version(text) == expected


@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        ({"language": "rus", "language_ietf": "ru"}, "rus"),
        ({"language": "und", "language_ietf": "ru"}, "ru"),
        ({"language": "UND"}, None),
        ({}, None),
    ],
)
def test_lang_tag(properties: dict[str, str], expected: str | None) -> None:
    assert m.lang_tag(properties) == expected


def normalized(frames: m.Frames) -> m.Frames:
    frames = frames - frames.mean(axis=1, keepdims=True)
    result: m.Frames = frames / frames.std(axis=1, keepdims=True)
    return result


def test_match_clip_finds_shift() -> None:
    rng: np.random.Generator = np.random.default_rng(0)
    window: m.Frames = normalized(rng.standard_normal((60, 64)).astype(np.float32))
    assert m.match_clip(window[17:37], window) == 17


def test_match_clip_rejects_static_scene() -> None:
    frame: m.Frames = normalized(
        np.random.default_rng(1).standard_normal((1, 64)).astype(np.float32)
    )
    window: m.Frames = np.repeat(frame, 60, axis=0)
    assert m.match_clip(window[:20], window) is None


def test_match_clip_rejects_unrelated_content() -> None:
    rng: np.random.Generator = np.random.default_rng(2)
    clip: m.Frames = normalized(rng.standard_normal((20, 64)).astype(np.float32))
    window: m.Frames = normalized(rng.standard_normal((60, 64)).astype(np.float32))
    assert m.match_clip(clip, window) is None


@pytest.mark.parametrize(
    "offsets",
    [
        [0.08, 0.04, 0.04, 0.08 + 2e-16],  # even split: median 1.5 frames
        [0.04, 0.04, 0.08, 0.08, 0.08],  # median 2 frames, could be jitter
        [0.08, 0.08, 0.08, 0.08, 0.04],  # could be a real 2-frame offset with one outlier
    ],
)
def test_judge_offsets_unclear_small_offset(offsets: list[float]) -> None:
    """Disagreeing points around 1-2 frames: not corrected, but flagged."""
    points: str = f"{len(offsets)}/5 points"
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.judge_offsets(offsets, 0.04, points)
    assert (ok, offset) == (True, None)
    assert info.startswith(f"⚠ offset unclear ({points}, ")
    assert info.endswith("- not corrected")


def test_judge_offsets_in_sync() -> None:
    assert m.judge_offsets([0.0, 0.0, 0.04], 0.04, "3/5 points") == (
        True,
        0.0,
        "in sync (3/5 points)",
    )


def test_judge_offsets_corrects_large_disagreeing_offset() -> None:
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.judge_offsets([0.12, 0.12, 0.08], 0.04, "3/5 points")
    assert ok
    assert offset == pytest.approx(0.12)
    assert info.endswith("→ corrected")


def test_judge_offsets_corrects_agreeing_points() -> None:
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.judge_offsets([0.08] * 4, 0.04, "4/5 points")
    assert ok
    assert offset == pytest.approx(0.08)
    assert info.endswith("→ corrected")


def test_judge_offsets_rejects_varying_offset() -> None:
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.judge_offsets([0.0, 0.0, 0.5], 0.04, "3/5 points")
    assert (ok, offset) == (False, None)
    assert info.startswith("offset varies")


@pytest.mark.parametrize(
    ("folder", "recursive", "expected"),
    [
        ("Show A", True, "Show A"),  # a show folder: its seasons keep the show's name
        # A season with extras: still <show>/<season>, or two shows' seasons collide
        ("Show A/Season 01", True, "Show A/Season 01"),
        ("Show A/Season 01", False, "Show A/Season 01"),
    ],
)
def test_default_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, recursive: bool, expected: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    extras: Path = tmp_path / "Show A" / "Season 01" / "Extras"
    extras.mkdir(parents=True)
    (extras.parent / "S01E01.mkv").touch()
    (extras / "Making of.mkv").touch()
    result: Path = m.default_output(tmp_path / folder, recursive)
    assert result == tmp_path / "home" / "emby_merged" / expected


@pytest.mark.parametrize(
    ("percent", "expected"),
    [(0, "[░░░░░░░░░░]   0%"), (45, "[████░░░░░░]  45%"), (100, "[██████████] 100%")],
)
def test_progress_bar(percent: int, expected: str) -> None:
    assert m.progress_bar(percent, width=10) == expected


def test_run_with_progress_separates_progress_from_output() -> None:
    seen: list[int] = []
    script: str = r'printf "Progress: 10%%\rProgress: 50%%\rError: broken\n"; exit 2'
    r: subprocess.CompletedProcess[str] = m.run_with_progress(["sh", "-c", script], seen.append)
    assert seen == [10, 50]
    assert r.stdout == "Error: broken\n"
    assert r.returncode == 2


def test_mkvmerge_warnings() -> None:
    output: str = (
        "mkvmerge v104.0 ('Chimera') 64-bit\n"
        "Warning: 'E.mkv' track 1: A timestamp gap was found.\n"
        "Multiplexing took 1 second.\n"
    )
    assert m.mkvmerge_warnings(output) == ["'E.mkv' track 1: A timestamp gap was found."]


def test_report_entry_marks_warnings() -> None:
    assert m.report_entry("E", "merged", "English + Deutsch", []) == (
        "E",
        "merged",
        "English + Deutsch",
    )
    assert m.report_entry("E", "merged", "English", ["mkvmerge: gap"]) == (
        "E",
        "merged ⚠",
        "English; mkvmerge: gap",
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_remove_stale_part(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    target: Path = tmp_path / "S01E01.mkv"
    part: Path = tmp_path / "S01E01.mkv.part"
    part.touch()
    m.remove_stale_part(target, dry_run)
    assert part.exists() == dry_run
    assert "stale partial file" in capsys.readouterr().out


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)


def make_video(  # noqa: PLR0913 - independent knobs of one synthetic test video
    path: Path,
    *,
    size: str = "320x180",
    skip_frames: int = 0,
    fps: str = str(FPS),
    audio_lead: float = 0.0,
    length: float = LENGTH,
) -> None:
    """
    testsrc2 with a tone; skip_frames drops the first frames, so the content comes earlier.
    audio_lead starts the audio that much before the video (like AAC priming): ffmpeg then
    moves the video's start after the container's start. length is the duration in seconds.
    """
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={fps}:duration={LENGTH + 1}",
        "-itsoffset", f"{-audio_lead}", "-f", "lavfi", "-i", f"sine=duration={LENGTH}",
        "-map", "0", "-map", "1",
        "-vf", f"select=gte(n\\,{skip_frames}),setpts=N/({fps})/TB,scale={size}",
        "-t", str(length), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    )  # fmt: skip


def stream_starts(path: Path) -> list[float]:
    out: str = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=start_time", "-of", "csv=p=0", path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [float(line) for line in out.split()]


@needs_tools
@pytest.mark.parametrize(
    ("fps", "partner_ext"),
    [(str(FPS), ".mkv"), ("24000/1001", ".mkv"), ("24000/1001", ".mp4")],
)
def test_measure_offset_sign(tmp_path: Path, fps: str, partner_ext: str) -> None:
    main_path: Path = tmp_path / "M - Deutsch.mkv"
    other_path: Path = tmp_path / f"M - English{partner_ext}"
    make_video(main_path, audio_lead=0.023, fps=fps)
    make_video(other_path, skip_frames=5, fps=fps)  # shows every frame 5 frames earlier
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.measure_offset(m.MediaFile(main_path), m.MediaFile(other_path))
    assert ok, info
    assert offset == pytest.approx(-5 / float(Fraction(fps)), abs=1e-6)


@needs_tools
def test_measure_offset_finds_offset_beyond_search(tmp_path: Path) -> None:
    """An extra intro longer than SYNC_SEARCH is found through the duration difference."""
    main_path: Path = tmp_path / "M - Deutsch.mkv"
    other_path: Path = tmp_path / "M - English.mkv"
    extra: int = 4
    assert extra > m.SYNC_SEARCH
    make_video(main_path, skip_frames=extra * FPS, length=LENGTH - extra)
    make_video(other_path)  # shows every frame 4 s later and is 4 s longer
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.measure_offset(m.MediaFile(main_path), m.MediaFile(other_path))
    assert ok, info
    assert offset == pytest.approx(extra, abs=1e-6), info


@needs_tools
@pytest.mark.parametrize("partner_ext", [".mkv", ".mp4"])
def test_measure_offset_in_sync_23976(tmp_path: Path, partner_ext: str) -> None:
    """3 s is no whole number of frames at 23.976 fps; ms-rounded MKV timestamps must not bias."""
    main_path: Path = tmp_path / "M - Deutsch.mkv"
    other_path: Path = tmp_path / f"M - English{partner_ext}"
    make_video(main_path, audio_lead=0.023, fps="24000/1001")
    make_video(other_path, fps="24000/1001")
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.measure_offset(m.MediaFile(main_path), m.MediaFile(other_path))
    assert ok, info
    assert offset == 0.0, info


@needs_tools
@pytest.mark.parametrize("ts_is_main", [True, False])
@pytest.mark.parametrize("ts_offset", [None, 10.0])
def test_measure_offset_ts_late_start(
    tmp_path: Path, ts_is_main: bool, ts_offset: float | None
) -> None:
    """A TS whose timestamps start late (DVB) is in sync with the same content in MKV."""
    mkv: Path = tmp_path / "M - Deutsch.mkv"
    ts: Path = tmp_path / "M - English.ts"
    make_video(mkv, audio_lead=0.5)
    shift: list[str] = [] if ts_offset is None else ["-output_ts_offset", str(ts_offset)]
    ffmpeg("-i", str(mkv), "-map", "0", "-c", "copy", *shift, str(ts))
    assert min(stream_starts(ts)) > 1.0  # ffmpeg's TS muxer starts late even without an offset
    main: Path
    other: Path
    main, other = (ts, mkv) if ts_is_main else (mkv, ts)
    ok: bool
    offset: float | None
    info: str
    ok, offset, info = m.measure_offset(m.MediaFile(main), m.MediaFile(other))
    assert ok, info
    assert offset == 0.0, info


@needs_tools
def test_ts_wrap_main_falls_back(tmp_path: Path) -> None:
    """The better TS wrapping 8 s in becomes a partner; the video comes from the other file."""
    src: Path = tmp_path / "src"
    src.mkdir()
    plain: Path = tmp_path / "plain.mkv"
    make_video(plain, size="640x360")
    wrapping: Path = src / "M - English.ts"
    ffmpeg("-i", str(plain), "-map", "0", "-c", "copy", "-output_ts_offset", "95434", str(wrapping))
    make_video(src / "M - Deutsch.mkv")
    shifted: Path = tmp_path / "M - English.ts"
    ffmpeg("-i", str(plain), "-map", "0", "-c", "copy", "-output_ts_offset", "10", str(shifted))
    assert m.MediaFile(wrapping).ts_wraps
    assert not m.MediaFile(shifted).ts_wraps

    out: Path = tmp_path / "out"
    r: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(out), "--no-log"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "lower-ranked file: MPEG-TS timestamps wrap around in 'M - English.ts'" in r.stdout
    result: m.MediaFile = m.MediaFile(out / "M.mkv")
    assert (result.width, result.height) == (320, 180)
    assert sorted(t["lang"] or "" for t in result.audio) == ["eng", "ger"]


@needs_tools
def test_mp4_partner_keeps_audio_delay(tmp_path: Path) -> None:
    src: Path = tmp_path / "src"
    src.mkdir()
    make_video(src / "M - Deutsch.mkv", size="640x360")  # higher resolution: the video source
    partner: Path = src / "M - English.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={FPS}:duration={LENGTH}",
        "-itsoffset", "0.476", "-f", "lavfi", "-i", f"sine=duration={LENGTH - 1}",
        "-map", "0", "-map", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(partner),
    )  # fmt: skip
    video_start: float
    audio_start: float
    video_start, audio_start = stream_starts(partner)
    assert audio_start - video_start > 0.4

    out: Path = tmp_path / "out"
    r: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(out), "--no-log"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    english: float
    _, english, _ = stream_starts(out / "M.mkv")  # video, English (default), Deutsch
    assert english == pytest.approx(audio_start - video_start, abs=0.002)


@needs_tools
def test_merge_late_start_passes_sanity_check(tmp_path: Path) -> None:
    """
    Both versions start 5 s late: the result's duration (a span, mkvmerge wrote it) must not be
    compared with main's (the end timestamp, ffmpeg wrote it).
    """
    src: Path = tmp_path / "src"
    src.mkdir()
    for name, size in (("M - Deutsch.mkv", "640x360"), ("M - English.mkv", "320x180")):
        plain: Path = tmp_path / name
        make_video(plain, size=size)
        ffmpeg(
            "-i", str(plain), "-map", "0", "-c", "copy", "-output_ts_offset", "5", str(src / name)
        )
    out: Path = tmp_path / "out"
    r: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(out), "--no-log"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (out / "M.mkv").exists(), r.stdout


@needs_tools
def test_alac_partner_start_within_one_frame(tmp_path: Path) -> None:
    """
    A negative sync cuts ALAC at its next ~93 ms frame boundary. mkvmerge laces ALAC, so the
    frame length must come from the partner file, not the result. The 0.093 bound is one frame of
    ffmpeg's ALAC encoder (4096 samples at 44.1 kHz); it must follow if that frame size changes.
    """
    src: Path = tmp_path / "src"
    src.mkdir()
    # The partner shows every frame 4 frames later; with its 50 ms audio delay: sync -110 ms
    make_video(src / "M - Deutsch.mkv", size="640x360")
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={FPS}:duration={LENGTH + 1}",
        "-itsoffset", "0.05", "-f", "lavfi", "-i", f"sine=duration={LENGTH - 1}",
        "-map", "0", "-map", "1", "-vf", "tpad=start=4:start_mode=clone", "-t", str(LENGTH + 1),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "alac", str(src / "M - English.mp4"),
    )  # fmt: skip

    out: Path = tmp_path / "out"
    r: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(out), "--no-log"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert (out / "M.mkv").exists(), r.stdout + r.stderr
    english: float
    _, english, _ = stream_starts(out / "M.mkv")
    assert m.START_TOLERANCE < english <= 0.093  # only the one-frame allowance accepts it


@needs_tools
def test_partner_extra_track_kept_in_sync(tmp_path: Path) -> None:
    """A partner's second language is kept, with its own start delay, and English comes first."""
    src: Path = tmp_path / "src"
    src.mkdir()
    make_video(src / "M - Deutsch.mkv", size="640x360")
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={FPS}:duration={LENGTH}",
        "-itsoffset", "0.476", "-f", "lavfi", "-i", f"sine=duration={LENGTH - 1}",
        "-itsoffset", "0.476", "-f", "lavfi", "-i", f"sine=frequency=880:duration={LENGTH - 1}",
        "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=fre",
        str(src / "M - English.mp4"),
    )  # fmt: skip
    video_start: float
    eng_start: float
    fre_start: float
    video_start, eng_start, fre_start = stream_starts(src / "M - English.mp4")

    out: Path = tmp_path / "out"
    r: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(out), "--no-log"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    info: dict[str, Any] = m.run_json(["mkvmerge", "-J", str(out / "M.mkv")])
    langs: list[str | None] = [
        m.normalize_lang(t["properties"].get("language"))
        for t in info["tracks"]
        if t["type"] == "audio"
    ]
    assert langs == ["eng", "ger", "fre"]
    english: float
    german: float
    french: float
    _, english, german, french = stream_starts(out / "M.mkv")
    assert english == pytest.approx(eng_start - video_start, abs=0.002)
    assert german == pytest.approx(0.0, abs=m.START_TOLERANCE)
    assert french == pytest.approx(fre_start - video_start, abs=0.002)


@needs_tools
@pytest.mark.parametrize(
    ("main_ext", "partner_ext", "main_lead", "partner_lead"),
    [
        # MKV keeps its timestamps: English must start 0.3 s before main's video, at 0.2 s
        (".mkv", ".mkv", 0.5, 0.3),
        # TS counts from its earliest stream, the leading audio: German starts with the video
        (".ts", ".mkv", 0.5, 0.0),
    ],
)
def test_partner_start_relative_to_video(
    tmp_path: Path, main_ext: str, partner_ext: str, main_lead: float, partner_lead: float
) -> None:
    """A partner's audio keeps its start relative to its own video, whatever the container."""
    src: Path = tmp_path / "src"
    src.mkdir()
    make_video(src / f"M - Deutsch{main_ext}", size="640x360", audio_lead=main_lead)
    make_video(src / f"M - English{partner_ext}", audio_lead=partner_lead)

    out: Path = tmp_path / "out"
    r: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, str(SCRIPT), str(src), "-o", str(out), "--no-log"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (out / "M.mkv").exists(), r.stdout + r.stderr
    video: float
    english: float
    german: float
    video, english, german = stream_starts(out / "M.mkv")
    assert english - video == pytest.approx(-partner_lead, abs=m.START_TOLERANCE)
    assert german - video == pytest.approx(-main_lead, abs=m.START_TOLERANCE)


@needs_tools
@pytest.mark.parametrize("ext", [".mkv", ".ts"])
def test_video_duration_ignores_leading_audio(tmp_path: Path, ext: str) -> None:
    """Audio starting 1 s before the video lengthens the container, not the video."""
    path: Path = tmp_path / f"M - English{ext}"
    make_video(path, audio_lead=1.0)
    f: m.MediaFile = m.MediaFile(path)
    assert f.duration > LENGTH + 0.9
    assert f.video_duration == pytest.approx(LENGTH, abs=0.1)


@needs_tools
@pytest.mark.parametrize("mkvmerge_remux", [False, True])
def test_video_duration_ignores_late_start(tmp_path: Path, mkvmerge_remux: bool) -> None:
    """
    Streams that all start late do not count, whether the Matroska duration is the end
    timestamp (ffmpeg) or the span from the earliest stream (mkvmerge).
    """
    src: Path = tmp_path / "src.mkv"
    shifted: Path = tmp_path / "shifted.mkv"
    path: Path = tmp_path / "M - English.mkv"
    make_video(src)
    ffmpeg("-i", str(src), "-map", "0", "-c", "copy", "-output_ts_offset", "1.5", str(shifted))
    if mkvmerge_remux:
        subprocess.run(["mkvmerge", "-q", "-o", str(path), str(shifted)], check=True)
    else:
        shifted.rename(path)
    assert min(stream_starts(path)) > 1.4
    assert m.MediaFile(path).video_duration == pytest.approx(LENGTH, abs=0.1)


# Tests below need no external tools: MediaFile is replaced by fakes.


def fake_media(  # noqa: PLR0913 - one knob per MediaFile property the tests vary
    path: Path,
    audio_langs: list[str | None],
    *,
    width: int = 320,
    fps: Fraction = Fraction(FPS),
    duration: float = 100.0,
    codec: str = "h264",
    bitrate: float | None = 5e6,
) -> m.MediaFile:
    """A MediaFile with the given properties, without running ffprobe or mkvmerge."""
    f: m.MediaFile = object.__new__(m.MediaFile)
    f.path = path
    f.base, f.suffix_lang = m.split_name(path.stem)
    f.lang = None
    f.track = None
    f.warnings = []
    f.delay_error = None
    f.offset = 0.0
    f.video_mux_start = 0.0
    f.ts_wraps = False
    f.video_start = 0.0
    f.seek_shift = 0.0
    f.duration = duration
    f.video_duration = duration
    f.width = width
    f.height = width * 9 // 16
    f.video_codec = codec
    f.video_bitrate = bitrate
    f.other_bitrate = 0.0
    f.fps = fps
    f.rates = [fps]
    f.video_ids = [0]
    set_audio(
        f,
        [
            {"id": i + 1, "codec": "AAC", "channels": 2, "lang": lang, "tag": lang}
            for i, lang in enumerate(audio_langs)
        ],
    )
    return f


def set_audio(f: m.MediaFile, audio: list[m.AudioTrack]) -> None:
    """Gives f these audio tracks, each starting with the video at 0."""
    f.audio = audio
    f.audio_starts = {a["id"]: 0.0 for a in audio}
    f.audio_mux_starts = {a["id"]: 0.0 for a in audio}


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ({"bit_rate": "4000000"}, 4e6),
        ({"tags": {"BPS": "3500000"}}, 3.5e6),
        ({"bit_rate": "N/A", "tags": {"BPS-eng": "2000000"}}, 2e6),
        ({}, None),
    ],
)
def test_stream_bitrate(stream: dict[str, Any], expected: float | None) -> None:
    assert m.stream_bitrate(stream) == expected


def test_pick_main_prefers_resolution(tmp_path: Path) -> None:
    low: m.MediaFile = fake_media(tmp_path / "M - German.mkv", ["ger"], width=1280, bitrate=20e6)
    high: m.MediaFile = fake_media(tmp_path / "M - English.mkv", ["eng"], width=1920, bitrate=2e6)
    assert m.pick_main([low, high]) is high


@pytest.mark.parametrize(
    ("winner", "loser"),
    [
        (("hevc", 4e6), ("h264", 5e6)),  # codec weighting
        (("h264", 5e6), ("av1", 5e6)),  # AV1 rated low
        (("h264", 8e6), ("h264", 5e6)),  # beyond QUALITY_MARGIN
    ],
)
def test_pick_main_prefers_quality_over_length(
    tmp_path: Path, winner: tuple[str, float], loser: tuple[str, float]
) -> None:
    good: m.MediaFile = fake_media(
        tmp_path / "M - German.mkv", ["ger"], codec=winner[0], bitrate=winner[1]
    )
    longer: m.MediaFile = fake_media(
        tmp_path / "M - English.mkv", ["eng"], codec=loser[0], bitrate=loser[1], duration=120
    )
    assert m.pick_main([good, longer]) is good


@pytest.mark.parametrize(("extra", "longer_wins"), [(21.0, True), (0.5, False)])
def test_pick_main_longer_at_equal_quality(tmp_path: Path, extra: float, longer_wins: bool) -> None:
    better: m.MediaFile = fake_media(tmp_path / "M - German.mkv", ["ger"], bitrate=5.5e6)
    longer: m.MediaFile = fake_media(
        tmp_path / "M - English.mkv", ["eng"], bitrate=5e6, duration=100 + extra
    )
    assert (m.pick_main([better, longer]) is longer) == longer_wins


@pytest.mark.parametrize(("large_audio", "large_wins"), [(0.0, True), (100.0, False)])
def test_pick_main_without_video_bitrate_uses_size(
    tmp_path: Path, large_audio: float, large_wins: bool
) -> None:
    """
    One file lacks the video bitrate: both are compared by size / duration (80 and 160 bit/s)
    minus the known bitrates of their other streams.
    """
    (tmp_path / "M - German.mkv").write_bytes(b"x" * 1000)
    (tmp_path / "M - English.mkv").write_bytes(b"x" * 2000)
    small: m.MediaFile = fake_media(tmp_path / "M - German.mkv", ["ger"], bitrate=50e6)
    large: m.MediaFile = fake_media(tmp_path / "M - English.mkv", ["eng"], bitrate=None)
    large.other_bitrate = large_audio
    assert (m.pick_main([small, large]) is large) == large_wins


def test_leading_stream_neither_longer_nor_different_cut(tmp_path: Path) -> None:
    """Only the video durations count: 1.1 s of leading audio is no extra content."""
    better: m.MediaFile = fake_media(tmp_path / "M - German.mkv", ["ger"], bitrate=5.5e6)
    leading: m.MediaFile = fake_media(tmp_path / "M - English.mkv", ["eng"], bitrate=5e6)
    leading.duration += 1.1
    assert m.pick_main([better, leading]) is better
    assert m.compare(better, leading, 1.0) == (True, "duration difference +0.00 s")


def make_args(dry_run: bool = True, overwrite: bool = False) -> m.Args:
    args: m.Args = m.Args()
    args.folder = ""
    args.output = None
    args.recursive = False
    args.no_suffix_lang = None
    args.default_lang = "eng"
    args.tolerance = 1.0
    args.no_frame_check = True
    args.dry_run = dry_run
    args.overwrite = overwrite
    args.log_file = ""
    return args


def test_process_folder_groups_and_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names: list[str] = [
        "A - German.mkv", "A - English.mp4", "B - German.mkv", "C - en.mkv",
        "Show - S01E01 - Pilot.mkv", "notes.txt",
    ]  # fmt: skip
    for name in names:
        (tmp_path / name).touch()
    calls: list[tuple[str, list[str], Path]] = []

    def record(
        name: str, group_paths: list[Path], target: Path, args: m.Args, report: m.Report
    ) -> None:
        calls.append((name, [p.name for p in group_paths], target))

    monkeypatch.setattr(m, "process_group", record)
    report: m.Report = []
    out: Path = tmp_path / "out"
    m.process_folder(tmp_path, out, make_args(), report)
    folder: str = tmp_path.name
    assert calls == [(f"{folder}/A", ["A - English.mp4", "A - German.mkv"], out / "A.mkv")]
    assert report == [
        (f"{folder}/B", "no partner", "no other language version found"),
        (f"{folder}/C - en", "no partner", "2-letter suffixes are not read as languages"),
    ]
    assert "Pilot" not in capsys.readouterr().out


def run_group(  # noqa: PLR0913 - one knob per fake property the tests vary
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[str | None]],
    args: m.Args,
    durations: dict[str, float] | None = None,
    *,
    wrapping: frozenset[str] = frozenset(),
) -> m.Report:
    """
    Runs process_group on fake files (name -> audio track languages), the first the largest.
    durations replaces the default duration of the files named in it; the files named in
    wrapping are MPEG-TS with a timestamp wraparound.
    """
    fakes: dict[Path, m.MediaFile] = {}
    for i, (name, audio_langs) in enumerate(files.items()):
        path: Path = tmp_path / name
        path.write_bytes(b"x")
        duration: float = (durations or {}).get(name, 100.0)
        fakes[path] = fake_media(path, audio_langs, width=640 if i == 0 else 320, duration=duration)
        fakes[path].ts_wraps = name in wrapping
    monkeypatch.setattr(m, "MediaFile", fakes.__getitem__)
    report: m.Report = []
    m.process_group("E", list(fakes), tmp_path / "out" / "E.mkv", args, report)
    return report


PAIR: dict[str, list[str | None]] = {"E - German.mkv": ["ger"], "E - English.mkv": ["eng"]}


def test_process_group_main_not_from_unreadable_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The largest file without a duration does not supply the video; it is rejected instead."""
    files: dict[str, list[str | None]] = {**PAIR, "E - French.mkv": ["fre"]}
    report: m.Report = run_group(tmp_path, monkeypatch, files, make_args(), {"E - German.mkv": 0.0})
    assert report == [
        ("E", "without Deutsch", "duration unreadable"),
        ("E", "mergeable", "English + Français"),
    ]


def test_process_group_skips_all_durations_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No file with a duration: no bogus sync points or "different cut"."""
    durations: dict[str, float] = dict.fromkeys(PAIR, 0.0)
    report: m.Report = run_group(tmp_path, monkeypatch, PAIR, make_args(), durations)
    assert report == [("E", "skipped", "duration unreadable in every version")]


def test_process_group_rejects_unreadable_partner_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partner without a duration is left out; the other partners are still merged."""
    files: dict[str, list[str | None]] = {**PAIR, "E - French.avi": ["fre"]}
    report: m.Report = run_group(tmp_path, monkeypatch, files, make_args(), {"E - French.avi": 0.0})
    assert report == [
        ("E", "without Français", "duration unreadable"),
        ("E", "mergeable", "English + Deutsch"),
    ]


@pytest.mark.parametrize(
    ("wrapping", "expected"),
    [
        (
            {"E - German.mkv"},
            (
                "E",
                "mergeable ⚠",
                "English + Deutsch; E - English.mkv: video from the lower-ranked file: "
                "MPEG-TS timestamps wrap around in 'E - German.mkv'",
            ),
        ),
        ({"E - English.mkv"}, ("E", "mergeable", "English + Deutsch")),  # partner: merges fine
        (
            {"E - German.mkv", "E - English.mkv"},
            (
                "E",
                "skipped",
                "MPEG-TS timestamps wrap around in 'E - German.mkv', 'E - English.mkv'",
            ),
        ),
    ],
)
def test_process_group_ts_wrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapping: set[str],
    expected: tuple[str, str, str],
) -> None:
    report: m.Report = run_group(
        tmp_path, monkeypatch, PAIR, make_args(), wrapping=frozenset(wrapping)
    )
    assert report == [expected]


def test_process_group_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report: m.Report = run_group(tmp_path, monkeypatch, PAIR, make_args())
    assert report == [("E", "mergeable", "English + Deutsch")]
    assert not (tmp_path / "out").exists()


def test_process_group_dry_run_extra_track(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files: dict[str, list[str | None]] = {
        "E - German.mkv": ["ger", "fre"],
        "E - English.mkv": ["eng"],
    }
    report: m.Report = run_group(tmp_path, monkeypatch, files, make_args())
    assert report == [("E", "mergeable", "English + Deutsch + Français")]


@pytest.mark.parametrize(
    ("english_audio", "status", "labels"),
    [
        (["eng", "ger"], "Deutsch from tag", "English + Français + Deutsch"),
        (["eng"], "without Deutsch", "English + Français"),
    ],
)
def test_process_group_rejected_language_from_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    english_audio: list[str | None],
    status: str,
    labels: str,
) -> None:
    """A rejected file's language comes from a track tagged with it in an accepted file."""
    files: dict[str, list[str | None]] = {
        "E - English.mkv": english_audio,
        "E - German.mkv": ["ger"],
        "E - French.mkv": ["fre"],
    }

    def reject_german(main: m.MediaFile, other: m.MediaFile, tolerance: float) -> tuple[bool, str]:
        return other.lang != "ger", "different cut"

    monkeypatch.setattr(m, "compare", reject_german)
    report: m.Report = run_group(tmp_path, monkeypatch, files, make_args())
    assert report == [("E", status, "different cut"), ("E", "mergeable", labels)]


def test_process_group_merge_error_keeps_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_merge(*_: object) -> tuple[str | None, list[str]]:
        return "sanity check failed (2 audio tracks, 90.0 s)", ["timestamp gap"]

    monkeypatch.setattr(m, "merge", failing_merge)
    report: m.Report = run_group(tmp_path, monkeypatch, PAIR, make_args(dry_run=False))
    assert report == [
        ("E", "error", "sanity check failed (2 audio tracks, 90.0 s); mkvmerge: timestamp gap")
    ]


def test_process_group_skips_existing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "E.mkv").touch()
    report: m.Report = run_group(tmp_path, monkeypatch, PAIR, make_args())
    assert report == [("E", "exists", str(tmp_path / "out" / "E.mkv"))]


def test_process_group_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "E.mkv").touch()
    report: m.Report = run_group(tmp_path, monkeypatch, PAIR, make_args(overwrite=True))
    assert report == [("E", "mergeable", "English + Deutsch")]
    assert "would overwrite" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({"E - German.mkv": ["ger"], "E - Deutsch.mkv": ["ger"]}, "duplicate language (ger, ger)"),
        (
            {"E - German.mkv": ["ger"], "E - English.mkv": ["fre", "jpn"]},
            "audio track in 'E - English.mkv' is ambiguous",
        ),
        (
            {"E - German.mkv": ["ger"], "E - English.mkv": []},
            "no audio track in 'E - English.mkv'",
        ),
    ],
)
def test_process_group_skips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, list[str | None]],
    reason: str,
) -> None:
    assert run_group(tmp_path, monkeypatch, files, make_args()) == [("E", "skipped", reason)]


@pytest.mark.parametrize(
    ("fps", "duration", "tolerance", "ok", "text"),
    [
        (Fraction(FPS), 100.5, 1.0, True, "duration difference +0.50 s"),
        (Fraction(FPS), 101.5, 1.0, False, "duration differs by +1.5 s"),
        (Fraction(FPS), 100.0, 0.0, True, "duration difference +0.00 s"),
        (Fraction(FPS), 0.0, 1.0, False, "duration unreadable"),
        (Fraction(24), 100.0, 1.0, False, "frame rate 24 instead of 25"),
        # PAL: 24 fps sped up to 25 fps runs 24/25 as long
        (Fraction(24), 104.1667, 1.0, False, "25 - probably PAL speedup"),
    ],
)
def test_compare(fps: Fraction, duration: float, tolerance: float, ok: bool, text: str) -> None:
    main: m.MediaFile = fake_media(Path("M - German.mkv"), ["ger"])
    other: m.MediaFile = fake_media(Path("M - English.mkv"), ["eng"], fps=fps, duration=duration)
    result_ok: bool
    info: str
    result_ok, info = m.compare(main, other, tolerance)
    assert result_ok == ok
    assert text in info
    assert ("PAL" in info) == ("PAL" in text)


@pytest.mark.parametrize(
    ("video", "planned", "audio", "expected"),
    [
        (0.0, 0.0, 0.02, None),
        (0.0, 0.0, 0.3, "English starts at 0.300 s, expected 0.000 s"),
        (0.0, 0.2, 0.2, None),
        (0.0, -0.1, 0.08, None),  # cut at the result's start: up to one packet late
        (0.0, -0.1, 0.12, "English starts at 0.120 s, expected 0.000 s"),
        (0.5, -0.3, 0.2, None),  # before main's video, but not cut
        (0.526, 0.0, 0.0, "English starts at -0.526 s, expected 0.000 s"),  # TS main
    ],
)
def test_check_starts(
    monkeypatch: pytest.MonkeyPatch,
    video: float,
    planned: float,
    audio: float,
    expected: str | None,
) -> None:
    """video and audio are the start times in the result, planned is OutputTrack.start."""
    main: m.MediaFile = fake_media(Path("M - German.mkv"), ["ger"])
    partner: m.MediaFile = fake_media(Path("M - English.mkv"), ["eng"])
    partner.lang = "eng"
    partner.track = 1
    streams: list[dict[str, str]] = [
        {"codec_type": "video", "start_time": f"{video:.3f}"},
        {"codec_type": "audio", "start_time": f"{video:.3f}"},
        {"codec_type": "audio", "start_time": f"{audio:.3f}"},
    ]
    monkeypatch.setattr(m, "run_json", lambda cmd: {"streams": streams})
    monkeypatch.setattr(m, "first_packet_duration", lambda path, index: 0.093)
    ordered: list[m.OutputTrack] = [
        m.OutputTrack(main, True, 1, "ger", 0, 0.0),
        m.OutputTrack(partner, False, 1, "eng", round(planned * 1000), planned),
    ]
    assert m.check_starts(Path("result.mkv"), ordered) == expected


def test_check_starts_unreadable_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without matching audio streams, the one-frame allowance would come from the wrong one."""
    main: m.MediaFile = fake_media(Path("M - German.mkv"), ["ger"])
    partner: m.MediaFile = fake_media(Path("M - English.ts"), ["eng"])
    partner.lang = "eng"
    partner.delay_error = "audio start not readable"
    streams: list[dict[str, str]] = [
        {"codec_type": "video", "start_time": "0.000"},
        {"codec_type": "audio", "start_time": "0.000"},
        {"codec_type": "audio", "start_time": "0.080"},
    ]
    monkeypatch.setattr(m, "run_json", lambda cmd: {"streams": streams})

    def no_packet_read(path: Path, index: int) -> float:
        raise AssertionError("the stream index does not match")

    monkeypatch.setattr(m, "first_packet_duration", no_packet_read)
    ordered: list[m.OutputTrack] = [
        m.OutputTrack(main, True, 1, "ger", 0, 0.0),
        m.OutputTrack(partner, False, 1, "eng", -100, -0.1),
    ]
    result: str | None = m.check_starts(Path("result.mkv"), ordered)
    assert result == "English starts at 0.080 s, expected 0.000 s"


def audio_track(
    track_id: int,
    lang: str | None,
    codec: str = "AAC",
    channels: int = 2,
    tag: str | None = None,
) -> m.AudioTrack:
    return {"id": track_id, "codec": codec, "channels": channels, "lang": lang, "tag": tag or lang}


@pytest.mark.parametrize(
    ("codec", "channels", "quality"),
    [
        ("AAC", 2, (2, 0)),
        ("AC-3", 6, (6, 1)),
        ("E-AC-3", 6, (6, 2)),
        ("DTS", 6, (6, 2)),
        ("DTS-HD Master Audio", 8, (8, 3)),
        ("TrueHD Atmos", 8, (8, 3)),
        ("FLAC", 2, (2, 3)),
    ],
)
def test_audio_quality(codec: str, channels: int, quality: tuple[int, int]) -> None:
    assert m.audio_quality(audio_track(1, "eng", codec, channels)) == quality


@pytest.mark.parametrize(
    ("audio", "expected", "warned"),
    [
        # untagged 5.1 + stereo commentary: the 5.1 track
        ([audio_track(1, None, channels=6), audio_track(2, None)], 1, True),
        ([audio_track(1, None), audio_track(2, None, codec="AC-3")], 2, True),
        ([audio_track(1, "fre"), audio_track(2, "jpn")], None, False),
        ([audio_track(1, "fre"), audio_track(2, None)], None, False),
    ],
)
def test_select_track(audio: list[m.AudioTrack], expected: int | None, warned: bool) -> None:
    f: m.MediaFile = fake_media(Path("E - English.mkv"), [])
    f.audio = audio
    f.lang = "eng"
    assert f.select_track() == expected
    assert bool(f.warnings) == warned


def planned_files(
    main_audio: list[m.AudioTrack], partner_audio: list[m.AudioTrack]
) -> list[m.MediaFile]:
    """Main 'E - English.mkv' and partner 'E - German.mkv' with languages and tracks selected."""
    files: list[m.MediaFile] = []
    for name, audio in (("E - English.mkv", main_audio), ("E - German.mkv", partner_audio)):
        f: m.MediaFile = fake_media(Path(name), [])
        set_audio(f, audio)
        f.detect_lang(None)
        f.select_track()
        files.append(f)
    return files


@pytest.mark.parametrize(
    ("main_audio", "partner_audio", "expected", "note"),
    [
        # the example: French from the English file is kept as well
        (
            [audio_track(1, "fre"), audio_track(2, "eng")],
            [audio_track(1, "ger")],
            [
                ("E - English.mkv", 2, "eng"),
                ("E - German.mkv", 1, "ger"),
                ("E - English.mkv", 1, "fre"),
            ],
            None,
        ),
        # the file named with a language supplies it, even against a better tagged track
        (
            [audio_track(1, "eng"), audio_track(2, "ger", "AC-3", 6)],
            [audio_track(1, "ger")],
            [("E - English.mkv", 1, "eng"), ("E - German.mkv", 1, "ger")],
            "E - English.mkv: ID 2 (ger AC-3 6ch) - E - German.mkv ID 1 is used",
        ),
        # a language no file is named with: more channels win
        (
            [audio_track(1, "eng"), audio_track(2, "fre")],
            [audio_track(1, "ger"), audio_track(2, "fre", "AC-3", 6)],
            [
                ("E - English.mkv", 1, "eng"),
                ("E - German.mkv", 1, "ger"),
                ("E - German.mkv", 2, "fre"),
            ],
            "E - English.mkv: ID 2 (fre AAC 2ch) - E - German.mkv ID 2 (fre AC-3 6ch) is better",
        ),
        # same channels: the better codec wins
        (
            [audio_track(1, "eng"), audio_track(2, "fre", "DTS")],
            [audio_track(1, "ger"), audio_track(2, "fre", "AC-3")],
            [
                ("E - English.mkv", 1, "eng"),
                ("E - German.mkv", 1, "ger"),
                ("E - English.mkv", 2, "fre"),
            ],
            "E - German.mkv: ID 2 (fre AC-3 2ch) - E - English.mkv ID 2 (fre DTS 2ch) is better",
        ),
        # unknown language: not taken
        (
            [audio_track(1, "eng"), audio_track(2, None)],
            [audio_track(1, "ger")],
            [("E - English.mkv", 1, "eng"), ("E - German.mkv", 1, "ger")],
            "E - English.mkv: ID 2 (und AAC 2ch) - language unknown",
        ),
        # language not in LANGUAGES: not taken, shown with its tag
        (
            [audio_track(1, "eng"), audio_track(2, None, tag="rus")],
            [audio_track(1, "ger")],
            [("E - English.mkv", 1, "eng"), ("E - German.mkv", 1, "ger")],
            "E - English.mkv: ID 2 (rus AAC 2ch) - language not in LANGUAGES",
        ),
    ],
)
def test_plan_tracks(
    main_audio: list[m.AudioTrack],
    partner_audio: list[m.AudioTrack],
    expected: list[tuple[str, int, str]],
    note: str | None,
) -> None:
    tracks: list[m.OutputTrack]
    notes: list[str]
    tracks, notes = m.plan_tracks(planned_files(main_audio, partner_audio))
    assert [(t.file.path.name, t.track_id, t.lang) for t in tracks] == expected
    assert [t.from_main for t in tracks] == [t.file.path.name == "E - English.mkv" for t in tracks]
    if note is None:
        assert notes == []
    else:
        assert len(notes) == 1
        assert notes[0].startswith(note)


@pytest.mark.parametrize(
    ("main_video", "mux_starts", "syncs"),
    [
        (0.0, (0.0, 0.0), (400, 200)),  # MP4/MOV partner: its audio is muxed at 0
        (0.0, (0.5, 0.3), (-100, -100)),  # MKV partner with video at 0: only the offset
        (0.6, (0.5, 0.3), (500, 500)),  # the same with main's video muxed at 0.6 (TS)
    ],
)
def test_plan_tracks_partner_sync(
    main_video: float, mux_starts: tuple[float, float], syncs: tuple[int, int]
) -> None:
    """
    Every partner track starts at its own start minus the partner's video offset, relative to
    main's video; --sync moves it there from where mkvmerge puts it.
    """
    main: m.MediaFile
    partner: m.MediaFile
    main, partner = planned_files(
        [audio_track(1, "eng")], [audio_track(1, "ger"), audio_track(2, "fre")]
    )
    main.video_mux_start = main_video
    partner.offset = 0.1
    partner.audio_starts = {1: 0.5, 2: 0.3}
    partner.audio_mux_starts = {1: mux_starts[0], 2: mux_starts[1]}
    tracks: list[m.OutputTrack]
    tracks, _ = m.plan_tracks([main, partner])
    assert [(t.lang, t.start) for t in tracks] == [
        ("eng", 0.0),
        ("ger", pytest.approx(0.4)),
        ("fre", pytest.approx(0.2)),
    ]
    assert [t.sync_ms for t in tracks] == [0, *syncs]


def test_plan_tracks_rejected_language_from_tag() -> None:
    """Without its (rejected) German file, German comes from main's track tagged with it."""
    main: m.MediaFile
    main, _ = planned_files([audio_track(1, "eng"), audio_track(2, "ger")], [])
    tracks: list[m.OutputTrack]
    notes: list[str]
    tracks, notes = m.plan_tracks([main])
    assert [(t.track_id, t.lang, t.from_main) for t in tracks] == [
        (1, "eng", True),
        (2, "ger", True),
    ]
    assert notes == []


def test_merge_command_default_lang_first() -> None:
    """The --default-lang track comes first and is the default, wherever it comes from."""
    main: m.MediaFile
    partner: m.MediaFile
    main, partner = planned_files(
        [audio_track(1, "eng")], [audio_track(1, "ger"), audio_track(2, "fre")]
    )
    tracks: list[m.OutputTrack]
    tracks, _ = m.plan_tracks([main, partner])
    cmd: list[str]
    ordered: list[m.OutputTrack]
    cmd, ordered = m.merge_command(main, tracks, Path("E.mkv.part"), "ger")
    assert [t.lang for t in ordered] == ["ger", "eng", "fre"]
    assert cmd[:5] == ["mkvmerge", "-o", "E.mkv.part", "-a", "1"]
    assert cmd[cmd.index("--track-order") + 1] == "0:0,1:1,0:1,1:2"
    assert cmd[cmd.index("--default-track-flag") + 1] == "1:no"  # main's English
    partner_args: list[str] = cmd[cmd.index(str(main.path)) :]
    assert partner_args[partner_args.index("--default-track-flag") + 1] == "1:yes"


def test_prune_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "LOG_KEEP", 2)
    real: list[str] = [f"merge_audio_tracks_2026-01-0{day}_10-00-00_1.log" for day in range(1, 5)]
    dry: list[str] = [
        f"merge_audio_tracks_2026-01-0{day}_10-00-00_1_dry-run.log" for day in range(1, 4)
    ]
    for name in [*real, *dry, "other.log"]:
        (tmp_path / name).touch()
    m.prune_logs(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [*real[-2:], *dry[-2:], "other.log"]
    )


def test_open_log_disabled() -> None:
    args: m.Args = make_args()
    assert m.open_log(args) == (None, None)


def test_open_log_explicit_path(tmp_path: Path) -> None:
    args: m.Args = make_args()
    args.log_file = str(tmp_path / "sub" / "run.log")
    log: TextIO | None
    path: Path | None
    log, path = m.open_log(args)
    assert log is not None
    log.close()
    assert path == tmp_path / "sub" / "run.log"
    assert path.exists()


def test_open_log_unwritable_explicit_path_exits(tmp_path: Path) -> None:
    (tmp_path / "file").touch()
    args: m.Args = make_args()
    args.log_file = str(tmp_path / "file" / "run.log")
    with pytest.raises(SystemExit, match="cannot write log file"):
        m.open_log(args)


def test_open_log_unwritable_default_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(m, "__file__", str(tmp_path / "merge_audio_tracks.py"))
    (tmp_path / "logs").touch()  # a file where the log folder should be
    args: m.Args = make_args()
    args.log_file = None
    assert m.open_log(args) == (None, None)
    assert "continuing without a log" in capsys.readouterr().err


def raising(error: BaseException | None) -> Callable[[m.Args], None]:
    def run(args: m.Args) -> None:
        if error is not None:
            raise error

    return run


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (None, 0),
        (SystemExit("Folder not found: x"), 1),
        (SystemExit(3), 3),
        (KeyboardInterrupt(), 130),
        (ValueError("unexpected"), 1),
    ],
)
def test_main_exit_status(
    monkeypatch: pytest.MonkeyPatch, error: BaseException | None, status: int
) -> None:
    monkeypatch.setattr(sys, "argv", ["merge_audio_tracks.py", "folder", "--no-log"])
    monkeypatch.setattr(m, "run", raising(error))
    with pytest.raises(SystemExit) as exit_info:
        m.main()
    assert exit_info.value.code == status


@pytest.mark.parametrize("value", ["-1", "-0.5", "nan", "abc"])
def test_tolerance_rejects_invalid(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(sys, "argv", ["merge_audio_tracks.py", "folder", "--tolerance", value])
    with pytest.raises(SystemExit) as exit_info:
        m.parse_args()
    assert exit_info.value.code == 2


def test_tolerance_accepts_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["merge_audio_tracks.py", "folder", "--tolerance", "0"])
    assert m.parse_args().tolerance == 0.0


def test_script_header_matches_pyproject() -> None:
    """The PEP 723 header keeps the script standalone; it must not drift from pyproject."""
    block: re.Match[str] | None = re.search(
        r"^# /// script\n(.*?)^# ///$", SCRIPT.read_text(), re.MULTILINE | re.DOTALL
    )
    assert block
    header: str = "".join(
        line.removeprefix("# ").removeprefix("#") for line in block[1].splitlines(True)
    )
    pyproject: Path = SCRIPT.parent / "pyproject.toml"
    project: dict[str, Any] = tomllib.loads(pyproject.read_text())["project"]
    script: dict[str, Any] = tomllib.loads(header)
    assert script["dependencies"] == project["dependencies"]
    assert script["requires-python"] == project["requires-python"]

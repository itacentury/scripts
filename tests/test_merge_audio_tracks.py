# SPDX-License-Identifier: GPL-3.0-or-later
import re
import shutil
import subprocess
import sys
import tomllib
from fractions import Fraction
from pathlib import Path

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


def test_judge_offsets_even_split_is_in_sync() -> None:
    """4 points split between 1 and 2 frames: the median 1.5 frames is no correction."""
    offsets: list[float] = [0.08, 0.04, 0.04, 0.08 + 2e-16]
    assert m.judge_offsets(offsets, 0.04, "4/5 points") == (True, 0.0, "in sync (4/5 points)")


def test_judge_offsets_corrects_agreeing_points() -> None:
    ok, offset, info = m.judge_offsets([0.08] * 4, 0.04, "4/5 points")
    assert ok
    assert offset == pytest.approx(0.08)
    assert info.endswith("→ corrected")


def test_judge_offsets_rejects_varying_offset() -> None:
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


def test_print_mkvmerge_warnings(capsys: pytest.CaptureFixture[str]) -> None:
    output: str = (
        "mkvmerge v104.0 ('Chimera') 64-bit\n"
        "Warning: 'E.mkv' track 1: A timestamp gap was found.\n"
        "Multiplexing took 1 second.\n"
    )
    m.print_mkvmerge_warnings(output)
    assert capsys.readouterr().out == "  ⚠ mkvmerge: 'E.mkv' track 1: A timestamp gap was found.\n"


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


def make_video(
    path: Path,
    size: str = "320x180",
    skip_frames: int = 0,
    fps: str = str(FPS),
    audio_lead: float = 0.0,
) -> None:
    """
    testsrc2 with a tone; skip_frames drops the first frames, so the content comes earlier.
    audio_lead starts the audio that much before the video (like AAC priming): ffmpeg then
    moves the video's start after the container's start.
    """
    ffmpeg(
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={fps}:duration={LENGTH + 1}",
        "-itsoffset", f"{-audio_lead}", "-f", "lavfi", "-i", f"sine=duration={LENGTH}",
        "-map", "0", "-map", "1",
        "-vf", f"select=gte(n\\,{skip_frames}),setpts=N/({fps})/TB,scale={size}",
        "-t", str(LENGTH), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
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
    ok, offset, info = m.measure_offset(m.MediaFile(main_path), m.MediaFile(other_path))
    assert ok, info
    assert offset == pytest.approx(-5 / float(Fraction(fps)), abs=1e-6)


@needs_tools
@pytest.mark.parametrize("partner_ext", [".mkv", ".mp4"])
def test_measure_offset_in_sync_23976(tmp_path: Path, partner_ext: str) -> None:
    """3 s is no whole number of frames at 23.976 fps; ms-rounded MKV timestamps must not bias."""
    main_path: Path = tmp_path / "M - Deutsch.mkv"
    other_path: Path = tmp_path / f"M - English{partner_ext}"
    make_video(main_path, audio_lead=0.023, fps="24000/1001")
    make_video(other_path, fps="24000/1001")
    ok, offset, info = m.measure_offset(m.MediaFile(main_path), m.MediaFile(other_path))
    assert ok, info
    assert offset == 0.0, info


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
    _, _, english = stream_starts(out / "M.mkv")  # video, Deutsch (default), English
    assert english == pytest.approx(audio_start - video_start, abs=0.002)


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
    _, _, english = stream_starts(out / "M.mkv")
    assert m.START_TOLERANCE < english <= 0.093  # only the one-frame allowance accepts it


def test_script_dependencies_match_pyproject() -> None:
    """The PEP 723 header keeps the script standalone; it must not drift from pyproject."""
    block: re.Match[str] | None = re.search(
        r"^# /// script\n(.*?)^# ///$", SCRIPT.read_text(), re.MULTILINE | re.DOTALL
    )
    assert block
    header: str = "".join(
        line.removeprefix("# ").removeprefix("#") for line in block[1].splitlines(True)
    )
    pyproject: Path = SCRIPT.parent / "pyproject.toml"
    project: dict[str, list[str]] = tomllib.loads(pyproject.read_text())["project"]
    assert tomllib.loads(header)["dependencies"] == project["dependencies"]

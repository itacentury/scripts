# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs check_video_resolution.sh on temporary libraries of tiny ffmpeg videos."""

import fcntl
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT: Path = Path(__file__).resolve().parent.parent / "check_video_resolution.sh"
TOOLS: bool = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "jq", "flock"))
needs_tools = pytest.mark.skipif(not TOOLS, reason="ffmpeg/ffprobe/jq/flock not installed")
# root ignores directory permissions, so tests that revoke them cannot fail as root.
needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")


def make_video(path: Path, size: str) -> None:
    """Write a short FFV1 video of the given ``WxH`` size to *path*."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=s={size}:d=0.2",
         "-c:v", "ffv1", str(path)],
        check=True,
    )  # fmt: skip


def run(library: Path, *args: str, script: Path = SCRIPT) -> subprocess.CompletedProcess[str]:
    """Run *script* on *library* with *args* and capture its output."""
    return subprocess.run(
        [str(script), *args, str(library)], capture_output=True, text=True, check=False
    )


def check(library: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run with ``--no-log``, so tests never write into the repo's ``logs/``."""
    return run(library, "--no-log", *args)


def low_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    """Return the ``LOW`` lines of stdout."""
    return [line for line in result.stdout.splitlines() if line.startswith("LOW")]


def fail_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    """Return the ``FAIL`` lines of stderr."""
    return [line for line in result.stderr.splitlines() if line.startswith("FAIL")]


@needs_tools
def test_lists_videos_below_minimum(tmp_path: Path) -> None:
    make_video(tmp_path / "sd.mkv", "640x480")
    make_video(tmp_path / "hd.mkv", "1280x720")
    make_video(tmp_path / "full.mkv", "1920x1080")
    make_video(tmp_path / "wide.mkv", "1920x800")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert result.returncode == 0, result.stderr
    assert low_lines(result) == ["LOW   hd.mkv  (1280x720)", "LOW   sd.mkv  (640x480)"]
    assert "checked:                 4" in result.stdout


@needs_tools
def test_scans_library_named_like_option(tmp_path: Path) -> None:
    library: Path = tmp_path / "-lib"
    library.mkdir()
    make_video(library / "sd.mkv", "640x480")
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [str(SCRIPT), "--no-log", "--", "-lib"],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    assert low_lines(result) == ["LOW   sd.mkv  (640x480)"]


@needs_tools
def test_judges_portrait_by_long_and_short_side(tmp_path: Path) -> None:
    make_video(tmp_path / "portrait_hd.mkv", "720x1280")
    make_video(tmp_path / "portrait_full.mkv", "1080x1920")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert low_lines(result) == ["LOW   portrait_hd.mkv  (720x1280)"]


@needs_tools
def test_custom_minimum(tmp_path: Path) -> None:
    make_video(tmp_path / "sd.mkv", "640x480")
    make_video(tmp_path / "hd.mkv", "1280x720")
    result: subprocess.CompletedProcess[str] = check(tmp_path, "-W", "1280", "-H", "720")
    assert low_lines(result) == ["LOW   sd.mkv  (640x480)"]


@needs_tools
def test_swapped_minimum_means_the_same(tmp_path: Path) -> None:
    make_video(tmp_path / "hd.mkv", "1280x720")
    result: subprocess.CompletedProcess[str] = check(tmp_path, "-W", "1080", "-H", "1920")
    assert "Minimum resolution: 1920x1080" in result.stdout
    assert low_lines(result) == ["LOW   hd.mkv  (1280x720)"]


@needs_tools
def test_lists_linked_video_once(tmp_path: Path) -> None:
    make_video(tmp_path / "a.mkv", "640x480")
    (tmp_path / "b.mkv").hardlink_to(tmp_path / "a.mkv")
    (tmp_path / "c.mkv").symlink_to("a.mkv")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert result.returncode == 0, result.stderr
    assert low_lines(result) == ["LOW   a.mkv  (640x480)"]


@needs_tools
def test_unreadable_file_fails(tmp_path: Path) -> None:
    (tmp_path / "bad.mkv").write_text("not a video\n")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert result.returncode == 1
    assert fail_lines(result) == ["FAIL  bad.mkv  (unreadable, probe failed)"]


@pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5", "1000000", "9223372036854775808"])
def test_rejects_invalid_minimum(tmp_path: Path, value: str) -> None:
    result: subprocess.CompletedProcess[str] = check(tmp_path, "-W", value)
    assert result.returncode == 1
    assert "--min-width needs" in result.stderr


@needs_tools
def test_tolerates_cropped_borders(tmp_path: Path) -> None:
    make_video(tmp_path / "cropped.mkv", "1904x800")
    make_video(tmp_path / "hd.mkv", "1280x720")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert low_lines(result) == ["LOW   hd.mkv  (1280x720)"]


@needs_tools
def test_reports_broken_symlinks_and_loops(tmp_path: Path) -> None:
    make_video(tmp_path / "ok.mkv", "1920x1080")
    (tmp_path / "broken.mkv").symlink_to("missing.mkv")
    (tmp_path / "loop1.mkv").symlink_to("loop2.mkv")
    (tmp_path / "loop2.mkv").symlink_to("loop1.mkv")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert result.returncode == 1
    assert fail_lines(result) == [
        "FAIL  broken.mkv  (broken symlink)",
        "FAIL  loop1.mkv  (symlink loop)",
        "FAIL  loop2.mkv  (symlink loop)",
    ]
    assert "failed:                  3" in result.stdout


@needs_tools
@needs_non_root
def test_reports_unreachable_symlink_target(tmp_path: Path) -> None:
    locked: Path = tmp_path / "locked"
    locked.mkdir()
    make_video(locked / "x.mkv", "640x480")
    library: Path = tmp_path / "lib"
    library.mkdir()
    (library / "via_locked.mkv").symlink_to("../locked/x.mkv")
    locked.chmod(0o600)
    try:
        result: subprocess.CompletedProcess[str] = check(library)
    finally:
        locked.chmod(0o700)
    assert result.returncode == 1
    assert fail_lines(result) == [
        "FAIL  via_locked.mkv  (symlink target not reachable: Permission denied)"
    ]


@needs_tools
def test_keeps_one_line_per_file(tmp_path: Path) -> None:
    (tmp_path / "new\nline.mkv").write_text("not a video\n")
    result: subprocess.CompletedProcess[str] = check(tmp_path)
    assert fail_lines(result) == ["FAIL  new?line.mkv  (unreadable, probe failed)"]
    notes: list[str] = [line for line in result.stderr.splitlines() if "note:" in line]
    assert notes
    assert all(line.startswith("      note: new?line.mkv: ") for line in notes)
    assert str(tmp_path) not in result.stderr


@needs_tools
def test_notes_of_readable_file_only_with_verbose(tmp_path: Path) -> None:
    """A broken cover picture makes ffprobe complain, but the video track is still read."""
    work: Path = tmp_path / "work"
    work.mkdir()
    library: Path = tmp_path / "lib"
    library.mkdir()
    make_video(work / "plain.mkv", "640x480")
    cover: Path = work / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64", "-frames:v", "1",
         str(cover)],
        check=True,
    )  # fmt: skip
    cover.write_bytes(cover.read_bytes()[:200])
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(work / "plain.mkv"), "-attach", str(cover),
         "-metadata:s:t", "mimetype=image/jpeg", "-c", "copy", str(library / "cover.mkv")],
        check=True,
    )  # fmt: skip
    quiet: subprocess.CompletedProcess[str] = check(library)
    assert quiet.returncode == 0, quiet.stderr
    assert low_lines(quiet) == ["LOW   cover.mkv  (640x480)"]
    assert "note:" not in quiet.stderr
    verbose: subprocess.CompletedProcess[str] = check(library, "-v")
    assert verbose.returncode == 0, verbose.stderr
    assert low_lines(verbose) == ["LOW   cover.mkv  (640x480)"]
    assert "      note: cover.mkv: " in verbose.stderr


@needs_tools
def test_pruning_keeps_logs_in_use(tmp_path: Path) -> None:
    """Logs beyond LOG_KEEP are pruned, except one whose run still holds it."""
    script: Path = tmp_path / "bin" / SCRIPT.name
    script.parent.mkdir()
    shutil.copy2(SCRIPT, script)
    logs: Path = script.parent / "logs"
    logs.mkdir()
    old: list[Path] = [
        logs / f"check_video_resolution_2000-01-01_00-00-{i:02}_1.log" for i in range(31)
    ]
    for log in old:
        log.write_text("old\n")
    library: Path = tmp_path / "lib"
    library.mkdir()
    with old[0].open() as held:
        fcntl.flock(held, fcntl.LOCK_SH)
        result: subprocess.CompletedProcess[str] = run(library, script=script)
    assert result.returncode == 0, result.stderr
    assert old[0].exists()
    assert not old[1].exists()
    assert all(log.exists() for log in old[2:])
    assert len(list(logs.glob("*.log"))) == 31  # 30 kept + the held one


@needs_tools
@needs_non_root
def test_reports_find_failure(tmp_path: Path) -> None:
    make_video(tmp_path / "ok.mkv", "1920x1080")
    locked: Path = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        result: subprocess.CompletedProcess[str] = check(tmp_path)
    finally:
        locked.chmod(0o700)
    assert result.returncode == 1
    assert fail_lines(result) == [
        "FAIL  (find could not read the whole library; files there were not checked)"
    ]
    assert "checked:                 1" in result.stdout


@needs_tools
def test_log_file_appends_without_pruning(tmp_path: Path) -> None:
    library: Path = tmp_path / "lib"
    library.mkdir()
    make_video(library / "sd.mkv", "640x480")
    logs: Path = tmp_path / "logs"
    logs.mkdir()
    others: list[Path] = [
        logs / f"check_video_resolution_2000-01-01_00-00-{i:02}_1.log" for i in range(31)
    ]
    for other in others:
        other.write_text("old\n")
    log: Path = logs / "mine.log"
    log.write_text("previous\n")
    result: subprocess.CompletedProcess[str] = run(library, "-L", str(log))
    assert result.returncode == 0, result.stderr
    content: str = log.read_text()
    assert content.startswith("previous\n")
    assert "LOW   sd.mkv  (640x480)" in content
    assert all(other.exists() for other in others)


@needs_tools
@needs_non_root
def test_unwritable_default_log_folder_is_a_warning(tmp_path: Path) -> None:
    script: Path = tmp_path / "bin" / SCRIPT.name
    script.parent.mkdir()
    shutil.copy2(SCRIPT, script)
    library: Path = tmp_path / "lib"
    library.mkdir()
    make_video(library / "sd.mkv", "640x480")
    script.parent.chmod(0o555)
    try:
        result: subprocess.CompletedProcess[str] = run(library, script=script)
    finally:
        script.parent.chmod(0o755)
    assert result.returncode == 0, result.stderr
    assert "Warning: cannot write log file" in result.stderr
    assert low_lines(result) == ["LOW   sd.mkv  (640x480)"]
    assert not (script.parent / "logs").exists()


@needs_tools
def test_lists_video_outside_library_once(tmp_path: Path) -> None:
    outside: Path = tmp_path / "outside"
    outside.mkdir()
    make_video(outside / "x.mkv", "640x480")
    library: Path = tmp_path / "lib"
    library.mkdir()
    (library / "a.mkv").symlink_to("../outside/x.mkv")
    (library / "b.mkv").symlink_to("../outside/x.mkv")
    result: subprocess.CompletedProcess[str] = check(library)
    assert result.returncode == 0, result.stderr
    assert low_lines(result) == ["LOW   a.mkv  (640x480)"]
    assert "checked:                 1" in result.stdout

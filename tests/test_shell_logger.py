# SPDX-License-Identifier: GPL-3.0-or-later
"""The logger is copied in both bash scripts; the marked blocks must not drift apart."""

import re
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parent.parent
BLOCK: re.Pattern[str] = re.compile(
    r"^[ \t]*# >>> shared logger\n(.*?)^[ \t]*# <<< shared logger$", re.DOTALL | re.MULTILINE
)


def shared_blocks(script: str) -> list[str]:
    """Return the shared logger blocks of *script*, in order."""
    return BLOCK.findall((ROOT / script).read_text())


def test_logger_copies_identical() -> None:
    reduce_blocks: list[str] = shared_blocks("reduce_subtitles.sh")
    check_blocks: list[str] = shared_blocks("check_video_resolution.sh")
    assert len(reduce_blocks) == 2
    assert reduce_blocks == check_blocks

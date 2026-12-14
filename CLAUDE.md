# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this
repository.

## Overview

Media maintenance scripts for an MKV/MP4 library (Emby/Jellyfin style):

- `merge_audio_tracks.py` merges language versions stored in separate files
  (`S01E01 - German.mkv` + `S01E01 - English.mkv`) into one MKV with each file's own
  language track plus the best tagged track of other languages in `LANGUAGES`; tracks with
  an unknown or unlisted language (e.g. `pol`) are dropped with a note. It never touches the
  originals; output goes to a separate folder (`-o`, default `~/emby_merged/…`).
- `reduce_subtitles.sh` removes unwanted embedded subtitle tracks from MKV/MP4/M4V by
  remuxing (no re-encoding). Originals are moved to a backup dir unless `-B` is given.
- `check_video_resolution.sh` lists videos below a minimum resolution (default 1080p: long
  side < 1920 and short side < 1080, each with 5% tolerance (`CROP_TOLERANCE`), so the real
  cutoffs are long < 1824 and short < 1026; portrait videos count like landscape ones).
  Read-only; it changes no media file.

Each script's header (module docstring / top comment) is the authoritative user
documentation: usage, options, edge cases. Keep it in sync with `--help` and the code.

## Code Style

See @docs/code-style.md.

## Commands

Tooling is driven through `uv`:

```bash
uv sync                      # install deps + dev tools into .venv
uv run ruff format .         # format
uv run ruff check            # lint
uv run mypy                  # strict type check (files listed in [tool.mypy] in pyproject.toml)
uv run shellcheck *.sh       # lint the bash scripts (shellcheck-py is a dev dependency)
uv run pytest                # tests
```

Running the tools (the two that modify files support a dry run; check `--help`):

```bash
./merge_audio_tracks.py "<folder>" [-r] [--no-suffix-lang ger] [--dry-run]
./reduce_subtitles.sh -n -k "ger eng" <library_dir> <backup_dir>
./check_video_resolution.sh [-W 1920] [-H 1080] <library_dir>
```

`merge_audio_tracks.py` is a PEP 723 inline script (`#!/usr/bin/env -S uv run --script`):
its `# /// script` header must declare the same dependencies and Python version as
`pyproject.toml`. External tools needed at runtime: `ffmpeg`/`ffprobe` (≥ 5.1 for
`merge_audio_tracks.py`: `-fps_mode`, checked at startup) and `mkvmerge` (mkvtoolnix);
`reduce_subtitles.sh` additionally needs bash ≥ 4.4, GNU coreutils/sed, `jq` and `flock`;
`check_video_resolution.sh` needs no mkvmerge; it needs `ffprobe`, bash ≥ 4.4, GNU
coreutils/sed/findutils, `jq` and `flock`.

A new Python script must be added to `[tool.mypy] files` in `pyproject.toml`, or it is not
type-checked.

## CI

`.github/workflows/ci.yml` has two jobs that must pass:

- `lint`: `ruff check`, `ruff format --check`, `mypy`, `shellcheck *.sh`.
- `test`: `pytest` on a matrix of `ubuntu-24.04` and `ubuntu-latest` with ffmpeg,
  mkvtoolnix and jq installed. mkvmerge output differs between versions (24.04 ships an older v82),
  so changes to how mkvmerge output is parsed or verified must hold on both.

Tests that need the external tools are decorated with `needs_tools` (a `skipif` alias, not a
registered marker, so `pytest -m` cannot select them) and are skipped locally when
ffmpeg/ffprobe/mkvmerge are missing — a green local run can therefore hide failures CI will
report. The integration tests build short synthetic media with ffmpeg (`FPS`, `LENGTH`
at the top of the test module).

`tests/test_check_video_resolution.py` runs the bash script on a temporary library of tiny
ffmpeg videos (its own `needs_tools`: ffmpeg/ffprobe/jq/flock). Its tests that revoke
permissions (unreachable symlink target, find failure, unwritable log folder) also carry
`needs_non_root` and are skipped when pytest runs as root, as in many containers — so a green
root run can hide the same kind of failures CI reports. `tests/test_shell_logger.py`
needs no tools and checks that the logger blocks between the `# >>> shared logger` /
`# <<< shared logger` markers are identical in both bash scripts.

## Architecture — `merge_audio_tracks.py`

Single module, imported by the tests as `merge_audio_tracks`.

- **Grouping:** `process_folder()` groups video files by base name; `split_name()` strips the
  language suffix after `" - "` using the `LANGUAGES` alias table. Two-letter codes count as
  languages only in tags, options and region-coded suffixes (`de-DE`), so titles like
  `Show - S01E01 - Pilot` are not misread.
- **Per group, `process_group()`** runs one linear pipeline: analyse each file
  (`MediaFile` = `ffprobe` + `mkvmerge -J`), `compare()` frame rates and durations, measure
  each partner's video offset with the frame check (`measure_offset()` / `match_clip()` on
  small grayscale frames at `SYNC_POINTS`), plan the tracks with `plan_tracks()`: each
  file's selected track for its own language, plus the best tagged track of every known
  language no file is named with (`audio_quality()`: channels, then `CODEC_RANKS`),
  `merge()` with `mkvmerge --sync` per track, then verify the audio starts in the result with
  `check_starts()` against `START_TOLERANCE`.
- **Tuning constants** (`SYNC_*`, `SEEK_MARGINS`, `END_ALLOWANCE`, `END_READ`, `START_TOLERANCE`,
  `FRAME_SIZE`, `CODEC_RANKS`, `LOG_KEEP`) live at the top of the module with their reasoning;
  change values there, not inline.
- **External tools** run through `run_tool()` / `run_json()` with `TOOL_ENV` (UTF-8 locale).
  `run_tool()` never raises on the exit code because mkvmerge uses 1 for warnings; callers
  decide. The merge itself runs through `run_with_bar()`, which shows mkvmerge's progress
  on the terminal only (not in the log). Per-group failures are expected as `RuntimeError`
  (and a few others in `process_folder()`), reported, and the run continues.
- **Logging:** `Tee` duplicates stdout/stderr into the log opened by `open_log()`;
  `prune_logs()` keeps the newest `LOG_KEEP` per kind. `print_summary()` prints the final
  status table from the collected `Report`.

## Architecture — `reduce_subtitles.sh`

- Probes each file (`probe_subtitles`, JSON via `jq`), keeps subtitle tracks whose language is
  in `--keep` (normalised by `lang_key`, ISO 639-1/-2 and BCP 47), and skips files with fewer
  than `--min-remove` unwanted tracks.
- Remuxes to `<file>.reduce-subs.tmp` next to the original (mkvmerge for MKV, ffmpeg for
  MP4/M4V), checks it with `verify_output`, copies owner/mode, then backs up and swaps.
  Stale temp files from an aborted run are removed on the next run.
- Files with other hard links are skipped unless `-H`; a global `flock` lock file prevents
  concurrent runs; cleanup happens in the `EXIT` trap.

## Architecture — `check_video_resolution.sh`

- Lists candidates with one `find` (files and symlinks by extension), sorted, before probing,
  so a `find` error is known before the summary.
- Deduplicates by `device:inode` in two passes: regular files first (a hard-linked video is
  listed under the first path in sort order), then symlinks to videos not yet listed. A symlink
  whose target cannot be reached is a `FAIL`; the reason, from `stat -L`'s message under the
  C locale with `LANGUAGE` cleared (glibc < 2.39 translates under C.UTF-8 if it is set),
  tells a broken link and a loop from other errors such as no permission.
- `probe_resolution` reads the first non-picture video track (`V:0`). A video is `LOW` if its
  long side is below the larger and its short side below the smaller of `--min-width` and
  `--min-height` (so swapped, portrait minimums mean the same), each with
  `CROP_TOLERANCE` percent slack, so orientation and cropped borders do not matter.
- Exit status 1 if any file failed (unreadable, no video track, unknown resolution, unreachable
  symlink target, vanished during the scan) or `find` could not read the whole library.
- Shares the logger with `reduce_subtitles.sh` (marked blocks, see CI). Without a global lock,
  each run holds a shared `flock` on its own default log, and pruning deletes a log only under
  a non-blocking exclusive lock, so the log of a running scan is never removed.

## Repository notes

- `README.md` holds the end-user setup; keep it and the "Requires" lines of the script headers
  in sync with the runtime dependencies.
- `logs/` holds runtime logs of all scripts and is gitignored.
- The repository has no package (`[tool.uv] package = false`); tests import the script via
  `pythonpath = ["."]`.

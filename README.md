# scripts

Media maintenance scripts for an MKV/MP4 library (Emby/Jellyfin style):

- `merge_audio_tracks.py` merges language versions stored in separate files
  (`S01E01 - German.mkv` + `S01E01 - English.mkv`) into one MKV with each file's own language track, plus the best extra track of every other known language. Extra tracks are taken by their language tag, so that tag must be right; tracks with an unknown language or one the script does not know (e.g. `pol`) are dropped with a note. The originals are never touched; output goes to a separate folder (default `~/emby_merged/…`).
- `reduce_subtitles.sh` removes unwanted embedded subtitle tracks from MKV/MP4/M4V by remuxing (no re-encoding). Originals are moved to a backup directory unless `-B` is given.
- `check_video_resolution.sh` lists videos below a minimum resolution (default 1080p; wide-screen films like 1920x800 count as Full HD, portrait videos are judged by their long and short side, and each side may fall up to 5% short, e.g. for cropped borders). It changes no file.

The full usage documentation (options, edge cases) is in each script's header and `--help`.

## Setup (Debian/Ubuntu)

1. Install the external tools:

   ```bash
   sudo apt install ffmpeg mkvtoolnix jq
   ```

   `merge_audio_tracks.py` needs ffmpeg >= 5.1 (`ffmpeg -version`). Debian >= 12 and Ubuntu >= 24.04 ship that; Ubuntu 22.04 ships 4.4, so there install a newer ffmpeg, e.g. a static build from <https://johnvansickle.com/ffmpeg/> in your `PATH`. `reduce_subtitles.sh` and `check_video_resolution.sh` work with older versions.

   `jq` is only needed by `reduce_subtitles.sh` and `check_video_resolution.sh`, which also need bash >= 4.4, GNU coreutils/sed/findutils and `flock` (util-linux); these are preinstalled on Debian/Ubuntu.

2. Install [uv](https://docs.astral.sh/uv/) for your user (it is not in apt; no root needed, installs to `~/.local/bin`):

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   source ~/.local/bin/env   # or open a new shell
   uv --version
   ```

   `merge_audio_tracks.py` starts through uv (`#!/usr/bin/env -S uv run --script`). On the first run uv downloads a matching Python and numpy into its cache by itself; no `pip`, virtualenv or `uv sync` is needed.

3. Run the scripts as the user that installed uv and can access the media, not with `sudo`: root's `PATH` does not contain your uv.

## Usage

Always start with a dry run; it changes nothing except writing a log file. `check_video_resolution.sh` only reports and has no dry run.

```bash
./merge_audio_tracks.py "/mnt/media/Series/Gravity Falls/Season 01" --no-suffix-lang ger --dry-run
./merge_audio_tracks.py "/mnt/media/Series/Gravity Falls" -r --no-suffix-lang ger

./reduce_subtitles.sh -n -k "ger eng" /mnt/media/Series /mnt/backup/Series
./reduce_subtitles.sh -k "ger eng" /mnt/media/Series /mnt/backup/Series

./check_video_resolution.sh /mnt/media/Movies
./check_video_resolution.sh -W 1280 -H 720 /mnt/media/Series   # below 720p
```

Logs of all scripts are written to `logs/` next to the scripts.

## Development

```bash
uv sync                      # install deps + dev tools into .venv
uv run ruff format .
uv run ruff check
uv run mypy
uv run shellcheck *.sh
uv run pytest                # tests needing ffmpeg/mkvmerge are skipped if missing
```

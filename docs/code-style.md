# Code Style

Style conventions for this repository. These apply on every machine and do not depend on a
global Claude configuration.

Much of this is enforced by the toolchain: `ruff` (rules `E F W I UP B SIM RUF PTH C4 RET PL`,
line length 100, `PLR2004` ignored — see `pyproject.toml`), `mypy --strict` and `shellcheck`.
The rules below apply to new and changed code; existing code is not rewritten just to conform.

## Engineering principles

- **Do not touch unrelated code.**
- Prefer pure functions: output depends solely on input, no side effects, where feasible.
- Break code into small, focused, reusable functions.
- Use early returns where they improve readability and reduce nesting.
- **Comments:** explain "why", not "what", sparingly and only when non-obvious.

## Script conventions (Python and Bash alike)

- **Originals are never lost.** `merge_audio_tracks.py` only writes new files to a separate
  output folder; `reduce_subtitles.sh` replaces a file only after its result was verified, and
  keeps a backup unless `-B` is given.
- **Dry run** (`-n` / `--dry-run`) changes nothing except writing the log file.
- **Logs** go to `logs/<script>_<date>_<time>_<pid>[_dry-run].log` next to the script; the
  newest `LOG_KEEP` real-run and dry-run logs are kept, pruned by real runs only. An unwritable
  default log location is a warning, not an error.
- **External tools run under a UTF-8 locale** (`LC_ALL=C.UTF-8`): mkvmerge cannot open
  non-ASCII paths and truncates its JSON otherwise.
- **One broken file must not end a run** over a whole library: catch the expected errors per
  file, report them, continue, and summarise at the end.
- **Usage text stays in sync:** the header comment / module docstring, `--help` and the actual
  options describe the same behaviour. Change them together.

## Python

Target version is Python 3.11 (`requires-python`, ruff and mypy targets).

- **Annotate all local variables**, not just parameters and return types (`count: int = 0`).
  Always specify type parameters for generics; otherwise they default to `Any`.
- Prefer `TypedDict`, `dataclass` or a typed class over untyped dictionaries where appropriate.
- Write minimal Sphinx-style docstrings for modules, classes and functions.
- Use `pathlib` instead of `os.path`. Keep imports at module top level.
- Prefer explicit exception handling over silent failures; catch specific exceptions.
- **Naming:** descriptive names; avoid ambiguous abbreviations and never abbreviate by deleting
  letters within a word. Conventional short names in tiny scopes are fine (`e` in `except`, a
  loop index `i`).
- **Comprehensions:** multiple `for` clauses only for a simple flatten or cross product; no
  filter expressions with complex logic — optimise for readability, not conciseness.
- Use generators to iterate without holding the whole sequence in memory.
- **Lambdas:** if the body spans multiple lines or exceeds ~60–80 chars, use a named nested
  function instead.
- **Ternaries:** only when each of the true / `if` / else parts fits on one line; otherwise use
  a full `if`.
- Avoid mutable global state; module-level constants (tuning values, tables) are fine.
- Use decorators judiciously. Avoid `staticmethod`; limit `classmethod`.
- Avoid "power features" (custom metaclasses, bytecode access, dynamic inheritance, reflection).
- Use parentheses sparingly: not in `return`/conditional statements unless for line
  continuation or to denote a tuple.
- `# noqa` only with a reason after it (`# noqa: PLR0912 - one linear pipeline per group`).

## Bash

- Start with `set -euo pipefail`; check the required bash version explicitly when using
  features beyond the baseline (the script needs ≥ 4.4).
- Must pass `shellcheck` cleanly. Every `# shellcheck disable=…` carries a reason comment.
  Use `uv run shellcheck`, the version pinned in `uv.lock`; older distro versions (< 0.10)
  do not know SC2329.
- Declare function variables `local`. Use `UPPER_CASE` for option/config globals,
  `lower_case` for everything else.
- Quote every expansion (`"$file"`, `"${args[@]}"`); use `[[ … ]]` for tests and arrays for
  command lines instead of word-split strings.
- Parse tool output as JSON with `jq`, not with text scraping, wherever the tool offers JSON.
- Clean up temporary files and locks in an `EXIT` trap.

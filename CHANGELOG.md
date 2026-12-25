# Changelog

Date-based history of key changes to `tv-cast`, newest first.

## 2026-12-24

- **Conversion — no more truncated videos:** Pressing `q` during a conversion no longer cuts the video short and caches it as complete. Conversions also no longer hang on files with unusual text in their tags, or fail on very long filenames.
- **App restore — works when a cast fails:** If a cast fails partway, or you press `Ctrl+C` while YouTube is opening, the TV goes back to what it was showing.
- **Device discovery:** Scans now include TVs that answer late, and the macOS network scan no longer comes back empty when name lookups are slow. Streams use the network that reaches your TV, even with a VPN on.
- **Exit codes:** Failed commands now exit with a non-zero status, and `Ctrl+C` outside playback exits with 130.
- **Reliability:** A damaged config file no longer stops the app from starting, interrupted YouTube downloads are no longer listed as playable, live streams report encoder crashes, and dropped TV connections no longer print tracebacks.
- **Code quality:** File and live casting now share one playback path. The test suite grew from 121 to 215 tests, with coverage up from 72% to 93% and a 90% minimum.

## 2026-11-25

- **Native YouTube casting — cleaner finish:** After a native YouTube cast stops, the TV's YouTube app now closes instead of staying on its home screen.
- **App restore accuracy:** If the TV drops the connection before confirming an app launch, the restore is now reported as failed instead of successful.
- **Security scanning:** CodeQL now scans the Python code and GitHub workflows on every pull request and weekly.

## 2026-11-22

- **CLI:** Added `--version`, and `-v`/`--verbose` to show debug logs for errors that are normally skipped quietly. Use `uv run tv-cast`; the old `tv_cast.py` wrapper is gone.
- **Native YouTube casting — honours duration and Ctrl+C:** Videos played in the TV's YouTube app now stop when `-d` runs out, or on `Ctrl+C` when no duration is given, and then restore what was open. If the native cast fails, your original app is restored instead of YouTube.
- **TV state & restore accuracy:** `--tv-state` and auto-restore keep app results that arrive in time instead of discarding them all, cancel slow app checks cleanly on `Ctrl+C`, and report failure when the TV rejects an app launch.
- **Reliability:** `Ctrl+C` at device prompts returns straight to the menu. The config file (with your TV pairing token) is saved atomically, ffmpeg's output pipes are always closed, and failed casts only show tracebacks with `--verbose`.
- **Cache reporting:** Cache counts ignore leftover temporary files, and `--status` and `--clear-cache` list RIO animations separately from image videos.
- **Code quality & CI:** CI checks lint, formatting and types, tests Python 3.11–3.13 against the lockfile, and builds the package. 120 tests run with warnings treated as errors and a 70% coverage minimum (now 72%).
- **Project hygiene:** Added weekly Dependabot updates, pre-commit hooks, `CONTRIBUTING.md`, `SECURITY.md`, and issue and PR templates.
- **Legal notices:** The README now states that TV Cast is unofficial and not affiliated with Samsung, Google or YouTube, and that users are responsible for the content they cast or download. Tests use a video from the project author's own YouTube channel instead of a third-party video.

## 2026-11-21

- **TV status & auto-restore:** Added `--tv-state` to show what your Samsung TV is currently displaying (including running apps and the active YouTube video, channel, and timestamp) and `--tv-apps` to list installed apps. Casting now remembers what was open and automatically restores it afterward, including resuming YouTube videos where you left off (`--no-restore` to skip).
- **Instant native YouTube casting:** Casting a YouTube URL now plays directly inside the TV's YouTube app with no download wait, falling back to local `yt-dlp` + HLS streaming when needed.
- **Dancing RIO logo (cached & live):** Added `--rio` (menu `r`) to cast a dancing RIO logo animation and `--rio-live` (menu `l`) to stream it continuously in real time until `Ctrl+C`.
- **Reliability & cross-platform fixes:** Fixed `Ctrl+C` interruption and cleanup, `ffmpeg` conversion deadlocks and partial cache bugs, macOS TV discovery, Linux ping/ARP handling, IPv6/mDNS crashes, menu `EOF` loops, and input validation. Expanded automated tests from 5 to 54 and added `ruff` linting in CI.
- **Security & dependency cleanup:** Removed unused dependencies (`pyatv`, `pillow`, `nmap`) and upgraded all remaining packages, resolving all 110 Dependabot alerts. Tightened `~/.tv_cast` config permissions for stored TV pairing tokens.
- **Changelog:** Added this `CHANGELOG.md`.

## 2026-05-09

- **Open-source release prep:** Updated dependency baselines, added MIT license metadata to `pyproject.toml`, added GitHub Actions CI, refreshed the README, and added initial unit tests.

## 2025-12-28

- **Initial release:** Launched `tv-cast` for casting local videos, YouTube links, and images to Samsung TVs over DLNA with automatic HLS conversion, caching, network discovery, CLI flags, and interactive menus.

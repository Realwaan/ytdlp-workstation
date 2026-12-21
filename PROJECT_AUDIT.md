# YT-DLP Workstation project audit

17 December 2026 · Windows · Working tree based on `ba2f7ec`

## Implementation and verification

The working tree now includes fixes for the six priority findings and eight additional correctness issues below. The [regression tests](tests/test_audit_regressions.py) cover file preservation, actual FFmpeg audio recovery, queue and subscription lifecycles, clipboard consent, format selection, trimming, retry persistence and migration of an existing SQLite job table.

- **Recovery** now requires the explicit `merge` command. Startup only announces pending fragments. [Staged FFmpeg output](ytdlp_workstation/engine/media_output.py) must succeed before publication. A name collision produces a new file. Unknown sidecars and original base files are retained, which can require extra disk space.
- **Queue and subscriptions** reject equivalent pending and active requests and archive on success. The main interactive queue [journals unfinished requests](ytdlp_workstation/queue/journal.py) and restores them paused. [Restart tests](tests/test_queue_recovery.py) cover abrupt process exit, concurrent duplicates, cancellation, a second instance and interrupted subscriptions. Jobs with custom request headers are session-only. Cancellation produces one terminal event. Existing archive entries have not been changed. The application cannot infer which old subscription entries were previously queued but never finished.
- **User choices** survive backend selection and [retry](ytdlp_workstation/core/retry.py). Old history can only recover the options it stored. New retry records exclude raw headers and cookies. Clipboard prompt mode defers remote lookups until acceptance.
- **Download integrity** uses temporary files and fails on unavailable fragments in both yt-dlp backends. [Loopback tests](tests/test_download_integrity.py) verify that a clip has the requested duration and leaves the original intact. [FFprobe verification](ytdlp_workstation/engine/verification.py) samples up to 128 packets from each reported output when available, before committing staged archive additions. This cannot detect all corruption. Without FFprobe the basic non-empty file check remains in effect.
- **Direct downloads** can [resume](ytdlp_workstation/engine/resume.py) when HTTP byte ranges, length and a strong ETag identify the same version. Both engines requested byte 4,096 in local tests and produced identical PCM samples. A changed or weak ETag prevented partial reuse. Clips and segmented streams continue to restart.
- **Dashboard** shows queue state and failure details. Retry reuses settings held by the server and blocks concurrent retries of the same history entry. A local headless Chrome smoke test exercised retry at a mobile viewport.
- **Structure** now separates [dashboard markup](ytdlp_workstation/web/dashboard.html) and [subscription commands](ytdlp_workstation/cli/subscription_commands.py). Windows setup checks required steps and reports optional Rust fallback.

| Local check after changes | Result |
| --- | --- |
| Full pytest suite with the locally built Rust wheel | 256 passed |
| Pytest with `YTDLP_WS_DISABLE_RUST=1` | 247 passed, 9 extension tests skipped |
| Offline Cargo check of all workspace targets and offline Maturin wheel build | Passed |
| Python wheel build and isolated dashboard, recovery and download tests against the unpacked wheels | 42 passed |
| Git whitespace check | Passed |

Test counts overlap. The Python package and debug Rust extension were built and loaded locally without replacing the installed packages. Setuptools warned about deprecated license metadata. Live platform downloads, Windows installer execution and non-Windows platforms remain unverified.

## Original audit before changes

An unrelated video disappeared in both cleanup probes. A separate probe reported a failed job as complete using nine bytes left by another download. These findings motivated the recovery changes above.

The following inventory, line numbers, baseline test counts and recommendations describe the pre-fix working tree, including 42 modified files, one deletion and four untracked files. File links point to the corresponding modules in the current tree. The original review did not attribute defects to individual commits.

## Project map

The Python package has 50 files and 12,034 lines. The Rust extension has seven source files and 3,437 lines. The 36 pytest modules exercise the Python application and the installed extension. Counts include comments and blank lines.

| Area | Responsibility | Where to start |
| --- | --- | --- |
| Launch and packaging | Portable Windows setup, Python console scripts and optional Rust wheel | [run.bat](run.bat), [pyproject.toml](pyproject.toml), [scripts](scripts/), [Cargo.toml](Cargo.toml) |
| CLI and dashboard | Commands, clipboard, rank downloads and local HTTP requests | [cli/main.py](ytdlp_workstation/cli/main.py), [cli/command_dispatcher.py](ytdlp_workstation/cli/command_dispatcher.py), [web/server.py](ytdlp_workstation/web/server.py) |
| Extraction | URL validation, stream discovery, music and metadata lookups | [extractors](ytdlp_workstation/extractors/) |
| Queue | Job lifecycle, subscription polling, completion and cancellation | [queue/manager.py](ytdlp_workstation/queue/manager.py), [subscription_scheduler.py](ytdlp_workstation/queue/subscription_scheduler.py) |
| Download and processing | Select Rust HLS, native yt-dlp or subprocess execution, then handle media files | [engine/native_engine.py](ytdlp_workstation/engine/native_engine.py), [engine/format_builder.py](ytdlp_workstation/engine/format_builder.py), [rust_core/src](rust_core/src/), [utils](ytdlp_workstation/utils/) |
| State and persistence | Configuration, SQLite, JSON history, text archive, events and webhooks | [core](ytdlp_workstation/core/), [data/config.example.json](data/config.example.json) |

## What passed locally

| Check | Result |
| --- | --- |
| `python -m pytest -o addopts= -q -ra --tb=short` | 216 passed in 10.46 s |
| Same command with `YTDLP_WS_DISABLE_RUST=1` and `--ignore=tests/test_rust_core.py` | 207 passed in 6.17 s. These overlap the full suite. |
| `cargo check --workspace --all-targets --locked --offline` | Passed for the current workspace, including test targets |

Python 3.13.5, pytest 9.1.1, yt-dlp 2026.10.26 and installed ytdlp-rust-core 0.3.0. Cargo checked the source separately. The wheel was not rebuilt or compared byte for byte with the checkout. The probes used temporary files, isolated application data, synthetic metadata and fake network or process responses. No live platform downloads, installer runs or other operating systems were tested.

## Fix first

### 1. Cleanup can delete unrelated media and artwork

**Reproduced.** Calling cleanup for an unrelated job removed `Trip-Fragments.mp4` with Rust both on and off. The Python glob and Rust substring search accept any name containing `-Frag`. The registry excludes other active jobs but does not establish ownership. The thumbnail recovery helper also removed a pre-existing `Trip.png` and nonempty `Trip.temp.mp4`.

**Fix and verify.** Record exact paths created by each job, preferably in a private staging directory. Restrict automatic deletion to those paths. Require a valid numeric fragment suffix and reserve folder-wide recovery for an explicit user action. Test both backends with unrelated files, another active job and pre-existing artwork. All must remain byte-for-byte intact after failure or cancellation.

Evidence in [system.py lines 38–60](ytdlp_workstation/utils/system.py), [merger.rs lines 117–130](rust_core/src/merger.rs) and [subprocess_engine.py lines 67–78](ytdlp_workstation/engine/subprocess_engine.py). Failure invokes cleanup at [line 415](ytdlp_workstation/engine/subprocess_engine.py).

### 2. A failed download can be reported as complete

**Reproduced twice with both backends.** A simulated exit code of 1 at 99.5% produced `COMPLETED` in an empty directory. Separately, an explicit download error plus an unrelated `old.mp4-Frag1` and failed remux produced a nine-byte `old.mp4` marked complete. The merger deletes inputs before the final flush and marks completion after FFmpeg failure.

**Fix and verify.** Require a successful process result or verified recovery of this job's own media. Treat archive skips separately. Stage the merge, verify the container and expected streams, publish the result, then remove inputs. Preserve recovery files on write or remux failure. Reverse the [99% success expectation](tests/test_subprocess_engine.py) and add an unrelated-fragment case.

Evidence in [subprocess_engine.py lines 290–316](ytdlp_workstation/engine/subprocess_engine.py), [native_engine.py lines 211–227](ytdlp_workstation/engine/native_engine.py), [fragment_merger.py lines 52–75](ytdlp_workstation/engine/fragment_merger.py) and [lines 309–391](ytdlp_workstation/engine/fragment_merger.py), and [merger.rs lines 237–271](rust_core/src/merger.rs).

### 3. HLS jobs can share temporary files or overwrite a previous output

**Reproduced at path selection.** Two different URLs with the same title chose the same destination before either file existed. With the plain and URL-hashed names already occupied, the third request selected an existing file. The staging name derives from that destination. FFmpeg gets `-y` and the fallback uses `replace`. No real media was overwritten in this probe.

**Fix and verify.** Use unique per-job staging, reserve the final name exclusively and retry collisions. Verify two concurrent same-title jobs and three successive runs preserve every prior output. Only promote a fallback stream after verifying its container.

Evidence in [hls_turbo.py lines 122–125](ytdlp_workstation/engine/hls_turbo.py), [155–156](ytdlp_workstation/engine/hls_turbo.py) and [229–270](ytdlp_workstation/engine/hls_turbo.py).

### 4. One invalid destination can stall the queue

**Reproduced.** A file used as the output directory raised `FileExistsError` before the engine's error handler. With one worker, the thread died, the failed job stayed active and the next job remained queued.

**Fix and verify.** Catch exceptions per job, isolate UI callbacks, record a single failure and always free the slot and notify waiters in a `finally` block. Run a bad destination followed by a valid job with one worker. Repeat with a callback that raises.

Evidence in [format_builder.py line 244](ytdlp_workstation/engine/format_builder.py), [native_engine.py line 104](ytdlp_workstation/engine/native_engine.py), [subprocess_engine.py line 331](ytdlp_workstation/engine/subprocess_engine.py) and [manager.py lines 60–84](ytdlp_workstation/queue/manager.py).

### 5. Clipboard prompt mode starts third-party lookups before consent

**Reproduced with mocked network calls.** With watermark removal enabled, the watcher constructed a TikWM request containing the sample TikTok URL and query string before displaying the prompt. The simulated user declined. The resolver also matches platform names anywhere in the URL.

**Fix and verify.** In prompt mode, ask before resolving redirects or contacting services. Match the parsed hostname and approved subdomains. Explain third-party lookups in settings. Assert that declining triggers zero network calls and accepting resolves the link once.

Evidence in [clipboard.py lines 168–210](ytdlp_workstation/cli/clipboard.py) and [no_watermark.py lines 125–139](ytdlp_workstation/extractors/no_watermark.py) and [288–294](ytdlp_workstation/extractors/no_watermark.py).

### 6. Cancelled subscriptions stay archived

**Reproduced.** A synthetic feed queued one item. Cancelling it before execution left its ID archived and the next poll queued zero items. The scheduler persists an archive entry immediately after enqueue. A failed or interrupted download can be skipped in the same way.

**Fix and verify.** Reserve pending items separately and write the archive on verified success. Release reservations after cancellation, failure or queue clearing and recover stale reservations on restart. Test repeated polls while pending, cancellation followed by a poll, and success followed by a poll. Revise the [test that currently requires immediate archival](tests/test_subscriptions.py).

Evidence in [subscription_scheduler.py lines 199–220](ytdlp_workstation/queue/subscription_scheduler.py).

## Correctness fixes for the next pass

These findings were reproduced locally. The descriptions distinguish builder and callback checks from complete downloads.

| Issue | Observed behavior | Change and regression check |
| --- | --- | --- |
| Audio format | [Dashboard jobs](ytdlp_workstation/web/server.py) with preset IDs 8–11 produced MP3 options in both builders. The [M4A and AAC aliases](ytdlp_workstation/core/presets.py) pass the same flag. [Preset resolution](ytdlp_workstation/engine/format_builder.py) forces 7. The [subprocess renderer](ytdlp_workstation/engine/format_builder.py) also loses audio quality, metadata, thumbnail and source-format flags. | Preserve explicit audio presets. Resolve one effective preset for rendering, history and status. Test IDs 7–11 through CLI and API, including each preset's extra flags. |
| Native trim | A synthetic 600-second video submitted with `01:00-02:00` reached yt-dlp's processing step with no section bounds. A control using `download_ranges` produced 60 and 120 seconds. The [native options](ytdlp_workstation/engine/format_builder.py) supply `download_sections`. | Parse the range once and pass a native callback or route trims to the existing CLI implementation. Assert actual bounds and keep partial clips out of the full-media archive. |
| Output identity | Simulated native hooks left history with filename `new.mp3` and a nonexistent `old.webm` path. The [postprocessor](ytdlp_workstation/engine/native_engine.py) updates only the filename and size. [Queue resolution](ytdlp_workstation/queue/manager.py) can also select another job's recent output for artwork or lyrics. | Update the absolute path on final move. Require a verified per-job path before modifying media. Test conversion, playlist subfolders and two workers finishing together. |
| Retry fidelity | [CLI retry](ytdlp_workstation/cli/commands.py) lost a failed FLAC job's preset and directory. [Web retry](ytdlp_workstation/web/server.py) recovers a preset but omits the destination. [Failure history](ytdlp_workstation/queue/manager.py) lacks clip and playlist selections. | Persist a versioned subset of safe job options. Use one retry constructor for both interfaces and test a trimmed, ranked or playlist job. Exclude credentials and raw request headers. |
| Cancellation | A whitespace-only target cancelled the first job through [prefix matching](ytdlp_workstation/queue/manager.py). The [API](ytdlp_workstation/web/server.py) accepts whitespace. Cancelling an active job emitted two events, formatted locally as “Download Completed” and “Download Cancelled”. | Require exact nonempty IDs for the API and unambiguous CLI prefixes. Emit one final event with status and ID. Check [request handling](ytdlp_workstation/queue/manager.py), [finalization](ytdlp_workstation/queue/manager.py) and [webhook defaults](ytdlp_workstation/core/webhooks.py). |
| Archive consistency | With Rust disabled, appending an external archive row and then a local one left the external ID invisible. The Rust index saw both. The [local append](ytdlp_workstation/core/history.py) advances the byte offset past unread data. | Advance only by bytes actually indexed. Exercise this sequence and a partial last line against both index implementations. |
| Subscription IDs | Adding A, adding B and updating A returned IDs 1, 2, 2. [The upsert](ytdlp_workstation/core/database.py) returns the connection's last insert ID, which can identify a different channel. | Select the ID by URL in the same transaction or use `RETURNING id` where supported. Assert that updating A returns A's original ID. |
| Worker settings | [Settings option 9](ytdlp_workstation/cli/command_dispatcher.py) saved four workers while the live queue still had one. [Dashboard status](ytdlp_workstation/web/server.py) reports the saved value. | Call [set_max_workers](ytdlp_workstation/queue/manager.py) from the menu and report the active limit. Test increases and decreases without restarting. |

## Structural improvements and release checks

The following observations come from source review.

1. **Keep the Rust migration together.** The modified [crate manifest](rust_core/Cargo.toml) inherits workspace fields. The root `Cargo.toml`, root `Cargo.lock`, `rust_core/pyproject.toml` and `tests/test_architecture_fixes.py` are untracked. Include these alongside the removal of the former crate lockfile when preparing the change. A commit limited to tracked files would omit the workspace definition and ten tests.
2. **Make tests exercise production decisions.** [Queue merging](ytdlp_workstation/queue/manager.py), [HLS routing](ytdlp_workstation/engine/native_engine.py), [remux fallback](ytdlp_workstation/engine/hls_turbo.py) and [retry behavior](ytdlp_workstation/engine/subprocess_engine.py) branch on a callable's `__module__`. Inject process and network functions explicitly. Test doubles should return realistic results without changing the decision logic. The [Rust tests](tests/test_rust_core.py) require an installed extension. Separate them as a local compiled-extension suite and retain fallback coverage for a clean Python-only install.
3. **Separate request options from running state.** [commands.py](ytdlp_workstation/cli/commands.py) has 1,405 lines. [server.py](ytdlp_workstation/web/server.py) has 1,064, including the dashboard HTML. First consolidate job creation, retry and finalization so both interfaces agree. Then move dashboard assets into package resources and group CLI handlers by feature. Test the packaged dashboard as well as the checkout.
4. **Make setup failures visible.** [setup.bat](scripts/setup.bat) continues after a failed pip retry, and [run.bat](run.bat) hides optional build errors. [build_rust.bat](scripts/build_rust.bat) prints the extension state without asserting it. Propagate required-step failures, identify optional fallback clearly and check the installed version with the selected interpreter.
5. **Align documentation with the checkout.** The [one-line installer](README.md) references a root script that lives under [scripts](scripts/install.ps1). Replace machine-specific links and the stale 172-test count in the [structure table](README.md). Reconcile [package metadata](pyproject.toml) at 2.1.0 with [runtime version](ytdlp_workstation/__init__.py) at 2.0.0. The [documented low-space warning](README.md) has a display badge but no matching pre-download threshold check. Implement the warning for the actual job destination or revise the claim.

## Suggested delivery order

1. Add failing regression cases for cleanup, false completion and HLS naming. Fix ownership, staging and final output validation together.
2. Make queue finalization reliable, then tie subscription archival and notifications to that result. Move clipboard lookups behind confirmation independently.
3. Unify format, trim and retry options. Verify both execution modes, then address the remaining persistence, UI, packaging and documentation items.

Run the local pytest suite after each change. Exercise both compiled and fallback paths before releasing. No hosted workflows or Git hooks are needed.

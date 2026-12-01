# Download integrity investigation

## Scope and environment

Base: upstream `main` at `feecd909f79eab69ff4fd1ac49cc92160e1e9fe6`.
The local checkout matches that SHA. The upstream MIT license is retained.
Testing used Python 3.14.6, yt-dlp 2026.11.23 (release commit
`696c0673e9e06bf50514a11e6796644771ce330e`), FFmpeg/FFprobe 9.0.1,
and synthetic localhost HLS only. No provider stream or credentials were used.
Upstream [issue #16](https://github.com/testingbetaversion/anikoto/issues/16)
contains an older report of an unreadable downloaded file. No existing
download-integrity pull request was found in the upstream PR search at review
time.

## Proven behavior

The fixture generates five two-second TS segments with time-varying video and
continuous audio. Its decoded video contains 250 frame hashes. The HTTP server
returns 503 for segment 3 in the failure run. Reproduce with:

```sh
python3 tests/compare_baseline.py
python3 -m unittest discover -s tests -v
python3 tests/benchmark_hls.py
```

The controlled comparison on this machine returned:

| Client | Exit/return | Published MP4 | Decoded frames |
| --- | --- | --- | ---: |
| yt-dlp CLI, 10 connections, defaults | exit 1 | yes | 200/250 |
| Anikoto at base SHA | `None` | yes | 200/250 |
| Patched Anikoto, 10 connections, strict mode | `False` | no | 0 |

The CLI did report a failure, but still left a truncated artifact. Anikoto's
wrapper ignored yt-dlp's status and returned `None`, so its caller could not
distinguish success. The patched wrapper refuses to publish a failed attempt.
This establishes a concrete silent-output bug on the local fixture. It does
not establish the cause of the incident's missing local `.part-Frag` files.

yt-dlp's CLI defaults to one concurrent fragment, 10 fragment retries, three
file access retries, and skipping unavailable fragments. The old Anikoto code
set 10 concurrent fragments, passed `hls_prefer_native` as a dictionary even
though that parameter expects a boolean, and passed a scalar `aria2c` external
downloader setting. On this fixture it chose native HLS and published an
incomplete file. The patched wrapper explicitly selects native HLS and sets
`skip_unavailable_fragments=False`. The installed yt-dlp source confirms this
turns every missing HLS fragment into a fatal condition. The wrapper checks
yt-dlp's return code and decodes the complete candidate with FFmpeg before
publishing it. Decoding alone cannot establish that every source segment was
present; strict fragment handling ensures a fragment reported unavailable by
yt-dlp cannot be silently skipped on this VOD path. A server that returns
valid but incorrect media with HTTP 200 could still evade this check.

## Result and policy

The 13 regression tests pass. They cover complete output (250 matching frame
hashes and full decode), transient 503 recovery, permanent 503 rejection,
injected local fragment disappearance, fresh adaptive retry after a failed
attempt, parallel independent downloads, nonzero yt-dlp status, validation
failure, preexisting corrupt file preservation, interruption, subtitle
metadata, version, and CLI failure status. Two parallel downloads completed
with identical hashes. A yt-dlp `ResourceWarning` about an unclosed buffered
writer appeared during failed/concurrent tests; the exact upstream cause and
the incident's local-file disappearance remain unproven.

Each invocation uses a unique temporary directory inside the destination
directory. Each adaptive attempt gets a fresh subdirectory. The default starts
with four fragment connections, then halves on a failed attempt until one;
`--connections N` changes the starting count and
`--no-adaptive-concurrency` disables the fallback. yt-dlp's HTTP, fragment,
and file-access retries use capped exponential delays. Failed attempts leave
no final file. On interruption, the isolated temporary directory is retained
for inspection and the process exits nonzero. A successful MP4 is hard-linked
into place without overwriting another file, then the temporary directory is
removed. Existing output is preserved and reported as unverified, so the
command returns failure rather than claiming it complete. Users must move an
existing file themselves before requesting a fresh download. This also means
automatic resume is intentionally unavailable across independent attempts.

The current release expects MP4 output. If yt-dlp selects another final
container, validation fails closed. Decode validation adds work proportional
to media duration and may make a download slower than the network transfer.
The specialized non-yt-dlp source path and external downloader modes retain
their existing output behavior; this patch's atomic publication guarantee
applies to the yt-dlp branch. TLS certificate settings are unchanged and
should be reviewed separately. A clean install was tested on Python 3.14.6;
other supported Python versions were not available here.

## Controlled concurrency benchmark

The benchmark ran three fresh downloads per setting, validating complete
decode and all 250 frame hashes each time. All 15 passed. Seconds, in run
order:

| Connections | Run 1 | Run 2 | Run 3 |
| ---: | ---: | ---: | ---: |
| 1 | 0.343 | 0.170 | 0.165 |
| 2 | 0.166 | 0.164 | 0.165 |
| 4 | 0.167 | 0.165 | 0.167 |
| 8 | 0.173 | 0.165 | 0.166 |
| 10 | 0.164 | 0.165 | 0.163 |

This small local fixture shows no material speed benefit from higher
concurrency. It does not predict performance on remote servers or long media.
The first run includes more startup overhead. Reliability and completeness
remain the deciding factors for the four-connection default.

## Packaging and rollback

Before metadata correction, `python3 -m pip wheel --no-build-isolation
--no-deps . -w /private/tmp/anikoto-wheel-check` failed because the project's
author email was an empty string. After removing it, the wheel built. Its
metadata reports version 8.3.0, Python >=3.8 and `langcodes[data]`. The CLI
now reads the installed version and says `uninstalled source checkout` when
package metadata is absent. A standalone `setup.py` now matches Python >=3.8.
Installing this wheel with dependencies into a new virtual environment pulled
`language-data 1.4.0`; `Language.find("English").language` returned `en`,
`anikoto --version` printed `anikoto 8.3.0`, and `pip check` found no broken
requirements.

For rollback, revert the review branch changes and reinstall the previous
release. Keep any existing output file untouched. Work directories left by an
interruption are named `.anikoto-*` inside that episode's destination
directory; inspect them before deleting only those directories. Reverting
strict fragment handling can again publish incomplete media, as the fixture
demonstrates.

## Suggested upstream PR descriptions

**Downloader integrity:** "Fix HLS download integrity and isolate temporary
download state". Include the 200/250 versus unpublished fixture result,
13-test command, benchmark table, and the policy and limitations above.

**Subtitle and dependency:** "Handle missing subtitle track metadata and
declare language data". Null labels, thumbnail tracks, missing file fields,
and malformed entries are ignored; a valid English caption still saves. The
wheel declares `langcodes[data]`. This can be extracted into a separate PR.

**Version and packaging:** "Report installed CLI version and repair package
metadata". The CLI reads distribution metadata, source checkout behavior is
explicit, and the wheel build succeeds. This can be extracted into a separate
PR. None of these PRs has been submitted.

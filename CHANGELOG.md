# Changelog

All notable changes to this project will be documented in this file.
Follows [Keep a Changelog](https://keepachangelog.com/) conventions.

## [Unreleased]

## [0.4.6] — 2026-12-31

### Fixed
- **A filter too long for one protocol line no longer loses the cases at the
  cut.** An over-long `ETST:ARGS` payload was split on its first space, which
  assumes the payload is one flag and one value. It is neither. Reported from
  ESP32-S3 hardware: five exact `--tc` names framed to more than one line and
  went out as `--tc "name 1,name 2,name 3,name 4` followed by
  `--tc name 5"`. The device accumulates `ETST:ARGS` payloads and folds them
  into one body before tokenizing, so the two lines rejoined into a single
  quoted token that swallowed the second `--tc` and glued the tail onto the
  fourth name: the run reported `3 to run` and said nothing about the two
  that vanished. Every line was well formed and the CRC is computed after the
  split, so no layer had anything to complain about.

  The same parse also cut through a *later flag*. A run carrying both a case
  filter and a suite exclusion arrives as one line,
  `--tc "a,b,c" --tse *DeepSleep*,*Restart*`, and splitting it left the
  `--tse` inside a quoted token the device read as part of a test-case name,
  so the exclusion was not applied at all. On a suite that excludes a sleep
  or restart case that is worse than a wider run: the excluded case
  interrupts the device mid-run.

  The payload is now tokenized the way the device's own `tokenize_args` does,
  paired into flags and values, and only the value that overflows is split —
  other flags keep their place and their own line. A value keeps the quote
  character it arrived with, since one quote character may legitimately
  appear inside the other.

### Changed
- **An unbalanced quote in a filter is now refused rather than sent.** The
  device closes an unterminated quote at the end of the line it is
  tokenizing, so a malformed filter did not fail — it ran a different set of
  tests and reported success. `split_args_payload` now raises the new
  `MalformedFilter` on the splitting path, where that silent loss lives. A
  short malformed payload is still passed through unchanged.

## [0.4.5] — 2026-12-30

### Fixed
- **A resumed case is counted once again.** A test that sleeps or restarts runs
  in two cycles, and PlatformIO's parser can emit an entry for each. The
  reconciliation kept every PASSED entry naming a known test, identical names
  included, so PlatformIO's total ran ahead of the runner's own by one per such
  case: a 609-case run on ESP32-S3 hardware reported `[runner] 609 ran | 609
  passed` beside `619 test cases: 619 succeeded`. `completed_tests` dedupes,
  which is why only the outer number was wrong. One PASSED entry per test now.
  The key is the entry name, which carries the suite — in that same run, five
  case names were each used in two `TEST_SUITE`s, and keying on the bare name
  would have reported 604, deleting five real tests to fix an overcount of ten.
  Duplicate *failed* entries are deliberately left alone: they carry different
  diagnostics, and inflating a count beats dropping a failure message.

- **A case that fails on purpose no longer fails the run.** doctest settles
  `should_fail`, `may_fail` and `expected_failures(n)` itself, but it prints
  the `ERROR:` lines for the assertions involved *first* and gives its verdict
  after. The runner scrapes those lines, so a case that failed exactly as it
  was decorated to was counted as failed: doctest ended with "1 passed, 0
  failed | Status: SUCCESS!" while the runner reported one failure and exited
  1. A good run never showed zero failures, which meant reading every log by
  hand to check that the one failure was the expected one — and a real failure
  looked just like it. doctest's verdict now wins, in both directions: the
  three lines that clear a case ("...marking it as not failed") drop the
  tracked failure and override a FAILED entry PlatformIO's own parser may have
  added from the same `ERROR:` lines, and the two that condemn one
  ("...marking it as failed") record a failure even though no `ERROR:` line is
  printed at all — a `should_fail` case that did not fail emits nothing else
  for the runner to see.

## [0.4.4] — 2026-12-19

### Fixed
- **A failing case with no test suite is no longer reported as passing.** A
  `TEST_CASE` declared outside any `TEST_SUITE` that failed an assertion came
  out PASSED, with a separate FAILED case named `unknown` beside it: the run
  was green for that test, red for a test that does not exist, and one case
  too long. Three defects on the same seam. `current_test_full` returned `""`
  whenever the suite was empty, so a suiteless case had no identity there
  while `completed_tests` recorded it under its bare name — the failure was
  filed against `unknown` and the real case, carrying none, was re-added as
  passed; it now falls back to the bare name, the rule `completed_tests`
  already used. An empty `suite=` on `CASE:START` was read as "unchanged"
  rather than "no suite", so a standalone case inherited the previous case's
  suite name — doctest leaves the field empty for such a case and the device
  emits it either way, while a genuinely absent key still leaves it untouched.
  And a PASSED entry and a FAILED entry for the same test both survived
  reconciliation; failure now takes precedence. That last one is independent
  of the suite question: it hit any test PlatformIO's parser recorded as
  passing while the runner had tracked an assertion failure against it.

- **A native environment no longer breaks.** `configure_orchestrated()`
  returned True whatever the platform, so a `platform = native` environment
  took the orchestrated path, asked a boardless environment for its board to
  resolve a serial port, and died with `KeyError: 'board'` before reporting
  anything. Orchestration now requires an embedded platform. Separately, the
  line-callback override never forwarded to PlatformIO's runner despite its
  own docstring saying PlatformIO does the echoing and parsing, so a native
  run printed no test output at all; it forwards now. Note what is *not* ours:
  PlatformIO reports a native doctest run as `SKIPPED` with "0 test cases"
  even when doctest prints its passes — its own `DoctestTestRunner` does the
  same on the same project with this library absent.

- **A resume that finds nothing left says so.** When the sleeping case is the
  last of a batch, the trailing `RESUME_AFTER` reports "0 to run", which reads
  like a run that selected nothing rather than an answered question. It now
  prints "Nothing left to run after: <case>".

- **A batched sleep case no longer re-runs the whole batch when it wakes.**
  Regression from 0.4.2's filter coalescing. On a post-sleep resume the host
  replays the run's `ETST:ARGS` in front of `RUN: --wake --tc "<case>"`, so the
  device received the session's `--tc` *and* the resume's. Before coalescing,
  doctest kept the last flag and the resume ran the woken case alone; after it,
  the two became a union and every case in the batch ran again ahead of the
  woken one. Reported from hardware, where the re-run cases re-uploaded a
  sensor image and reset counters the woken case depended on, so it woke to
  wiped state and failed. The replay is now dropped for that one command, which
  already names its case exactly. `RESUME_AFTER` keeps the session filter, and
  must: "run what is left" has to stay inside the batch, so dropping it there —
  the tempting simplification — would run every remaining test in the firmware.
  Note this failure is quiet on an idempotent suite: the re-run cases pass and
  the run reports success, which is why it surfaced only where re-running had
  side effects.

- **The no-runner warning no longer races a healthy resume.** It fired after
  10s unanswered, and the runner's port-drop window — how long it waits to
  decide a reset kept USB up — was also 10s. After a software reset the device
  starts counting unanswered `ETST:READY` lines while the host is still inside
  that window, so the only thing separating the two was however long the board
  took to boot. On hardware the warning duly appeared on a healthy run (see
  0.4.3's sleep fix, which shortened the host's wait and stopped it firing).
  The device now waits 30s, and `tests/test_warning_margin.py` reads the C++
  default out of the header and fails if it ever drops below three times the
  host's window — neither language can see the other's constant, so that test
  is the only place the relationship is written down. Waiting longer costs
  nothing: the warning is for a run that will never proceed at all.

## [0.4.3] — 2026-11-30

### Added
- **The device says so when no runner ever answers it.** A project's shim that
  imports `etst` inside a `try` and falls back on `ImportError` binds
  PlatformIO's own `DoctestTestRunner`, which speaks none of this protocol and
  reports nothing about it. What follows depends on `config.ready_timeout_ms`:
  at its default of `0` the device waits forever — reproduced on hardware as
  `ETST:READY` once a second indefinitely while PlatformIO printed "Testing..."
  and never returned, with no component anywhere reporting a problem; with a
  non-zero timeout the device falls back to its compiled-in filters and the
  under-run check reports the shortfall as a count rather than a cause. After
  10s unanswered the device now prints one warning naming the likely causes and
  carries on waiting exactly as before. The idle loop is deliberately exempt: a
  device waiting for more commands after `ETST_ON_DONE=wait` is waiting forever
  on purpose, and a diagnostic that can fire on a healthy run is worse than
  none at all.

### Fixed
- **A sleep whose port never drops no longer waits for it to come back.** After
  a software or watchdog reset the USB-CDC port can stay up. The runner still
  waited the sleep time plus its padding for the port to reappear, about 5 s
  for nothing, while the restarted device waited for a runner: long enough for
  the device's 10 s no-runner warning to fire on a healthy run. When the port
  never drops, the runner now resumes as soon as its 10 s drop window ends.
- **A device that stops reading can no longer hang the host.** On ESP32-S3
  hardware a case aborted and the chip wedged with its USB port still
  enumerated, no longer draining its input. The runner caught the crash, then
  sent its end-of-run command; the port's buffer filled and the write never
  returned, so the run sat there for days. Reads had a 1 s timeout; writes had
  none, and `flush()` waits in `tcdrain()` with no timeout of its own. Every
  write and its flush now give up after 5 s. A command the device never takes
  ends the run with an ERRORED `device_stopped_reading` case, not a deep-sleep
  resume; a lost end-of-run command is a warning, since the run's result
  already stands. `open_serial()` also sets a 5 s `write_timeout` on the port.

## [0.4.2] — 2026-11-17

### Added
- **The integration suite now restarts the device.** Deep sleep drops the
  USB-CDC port; a software reset leaves USB-Serial-JTAG enumerated, so the
  port never disappears and the rebooted device is already waiting for a
  command. Only the second shape could produce the 0.4.0 end-of-run-command
  regression, and nothing here restarted, so this project had to borrow a
  downstream firmware suite to reproduce its own bug. `test_z_restart.cpp`
  covers it, with a case after the restart that fails loudly if the resume
  goes wrong.

### Fixed
- **A filter too long for one protocol line is now split instead of failing
  the run.** A focus run with 18 suite patterns built a 334-byte
  `ETST:ARGS --ts ...` line. The device reads at most `MAX_LINE_LEN` (256)
  bytes and checks a CRC over what it read, so the line did not arrive
  truncated-but-usable: it failed its CRC, the device answered
  `ETST:NAK reason=crc`, the host resent the same over-long line five times and
  the run ended `ERRORED` with zero cases — about seven minutes after the host
  already knew, since it had detected the over-long line before sending a byte
  and only printed a warning. Long filters are now split at pattern boundaries
  across several `ETST:ARGS` lines, and anything still too long to split (a
  single pattern longer than a line, a non-filter argument) fails immediately
  and names the offender.

  Splitting is only safe because the device now folds repeated filter flags
  into one before doctest sees them. doctest resolves an option by scanning
  argv backwards — `parseOptionImpl`'s own comment says "going from the end to
  the beginning and stopping on the first occurrence from the end" — so a
  split filter would otherwise have kept only its last fragment and run a
  narrower set that looked correct. Worse, `FilterState` captures every flag,
  so the count and the run would have described different sets of tests and
  tripped the under-run detection on top of filtering wrongly. Coalescing
  happens in `include/etst/doctest/filter_flags.h`, before either the capture
  or doctest looks at argv.

  **Protocol 3.** A device that coalesces announces `ETST:READY proto=3`, and
  the host splits a long filter only for such a device. Against `proto=2` it
  refuses immediately and says why, because splitting for a device that cannot
  reassemble would trade today's loud CRC failure for a silently narrower run
  that reports success — the worse of the two. Every host comparison is
  `>= 2`, so a `proto=3` device still works with older hosts, which keep the
  transaction path and simply never split.

## [0.4.1] — 2026-11-17

### Fixed
- **The device no longer runs every test when it gets a command it does not
  understand.** `apply_runner_command()` ended in "unknown runner command —
  using compiled-in filters" and started a full unfiltered run, which is the
  most destructive available reading of a command the device cannot parse. It
  is the device half of the restart bug below: the host no longer sends an
  end-of-run command after a restart, and a device that receives one anyway
  now goes to its idle loop instead of running the suite. `WAIT`, `SLEEP`,
  `LIGHTSLEEP` and `RESTART` are recognised as the idle-loop commands they
  are, and anything unrecognised declines to run. Classification moved to
  `include/etst/doctest/command_kind.h`, free of Arduino dependencies so the
  native harness tests the real code. Note for anyone who had been relying on
  the old behaviour: a garbled command used to start a run and now does not.

- **A test that restarted the device made the whole suite run again, and the
  rest of the run was lost.** Regression in 0.4.0, on any case that calls
  `etst::signal_restart()` / `esp_restart()`. A software reset leaves
  USB-Serial-JTAG enumerated, so the port never drops and the rebooted device
  is already back in `wait_for_command()`. The runner treated `ETST:RESTART`
  as the end of the cycle and sent the end-of-run command (`ETST_ON_DONE`,
  default `WAIT`), which the rebooted device read as a run with no filter and
  started the suite again from the first case. The resume for the restarted
  case then went to a busy device and was ignored, and the run ended with most
  of its tests never run. 0.4.0 is what exposed it: before that release the
  end-of-run command went out without a CRC and was refused, so it did no
  harm. A cycle that ends in the device's own `ETST:SLEEP` or `ETST:RESTART`
  is an intermediate cycle — no `ETST:DONE` is coming and no end-of-run
  command is sent; the caller resumes the case that slept. Reported and fixed
  against ESP32-S3 hardware, where a full suite went from 441 of 483 tests
  never run to completing.

- **A test case whose name holds a non-ASCII character could be reported as
  never run.** The host decoded each serial read on its own, so when a read
  ended inside a multi-byte UTF-8 character (an em dash is three bytes), its
  halves became replacement characters and the line failed its CRC
  (`CRC mismatch, ignoring: ETST:CASE:START ... name="a �� b"`). The case ran
  and passed on the device, but its start was dropped and the run ended with
  "1 of N tests never ran". Seen intermittently on ESP32-S3 hardware, wherever
  a read boundary fell. The serial reads now go through an incremental UTF-8
  decoder that holds a split character until the rest of it arrives. Closing
  or reopening the port discards a held partial character and partial line, so
  nothing cut off by a sleep or restart carries into the next connection.

## [0.4.0] — 2026-11-10

### Fixed
- **A post-wake test case could run twice, the first time without one of its
  arguments.** Seen on ESP32-S3 hardware after every deep-sleep wake: a USB hub
  agent probed the re-enumerated port with an ESP32 ROM-bootloader SYNC frame
  (46 bytes, no newline), which was glued to the front of the host's first
  `ETST:ARGS` line. The device logged `CRC fail (69 bytes): 55 55 55 …` (the
  frame less its 13 leading non-letter bytes, plus the 36-byte line), dropped
  that argument, announced READY again, and ran the command on the remaining
  arguments. The host read that READY as "command lost" and resent, and the
  device ran the same case a second time; a phase that is not idempotent
  failed. Three changes, each of which would have prevented it:
  - The host writes a bare newline before each configuration, so noise
    already on the device's input fails as a line of its own.
  - Against a v0.3.x device, the host resends only on a *second* READY with no
    `ETST:COUNTS` or `ETST:CASE:START` in between. The first may be the device
    re-announcing after refusing noise in front of an intact command.
  - A device line that fails its CRC is tried again from its first `ETST:`
    when the bytes in front of it contain no `ETST:`, so a glued protocol line
    is recovered (`[ETST] discarded N bytes of input noise`).

  Measured on ESP32-S3 hardware with the integration DeepSleep suite. With
  v0.3.4 on both sides, each wake logged `CRC fail (61 bytes)` and ran its
  phase-2 case twice. With this host and an unchanged v0.3.3 device, the
  probe failed alone (`CRC fail (33 bytes)`) and each case ran once with all
  its arguments.

- **`ETST_ON_DONE` now takes effect.** The end-of-run command was written
  without a CRC, and the device checks the CRC on every line, so it refused
  it (`CRC fail`, then READY) and stayed in its idle loop whatever was asked.
  **`ETST_ON_DONE=sleep`, `lightsleep` and `restart` now actually put the
  device to sleep or restart it, where before they were silently refused**;
  a setup that relied on the device staying awake after such a run should
  switch to `wait` (the default) or `none`. The command is now CRC-framed
  after a bare newline, and a protocol-2 device receives it as a transaction
  it acknowledges, resent under the same id until it does, so it is acted on
  once. Works with v0.3.x devices too: they accept a CRC-framed `SLEEP`.

### Changed
- **The embedded-bridge release gate now counts only the path this project
  installs.** It blocked on any unreleased bridge commit, including one that
  touched nothing but the bridge's own CI workflow — demanding a bridge
  release that the bridge's CHANGELOG had nothing to say about, and could not
  have produced. The dependency names what it consumes
  (`#subdirectory=python`), so the gate reads that and counts commits against
  it; a commit that cannot reach a consumer no longer blocks a release. It
  still fires on unreleased changes to the installed code.

### Added
- **Protocol 2: commands are acknowledged, and a command is never run twice.**
  The device announces `ETST:READY proto=2`. A host that sees it frames each
  command as a transaction: `ETST:BEGIN id=<id> args=<n>`, the `ETST:ARGS`
  lines, then `ETST:CMD id=<id> <command>`. The device runs the command only
  if all n arguments arrived, replies `ETST:ACK id=<id>`, and answers a copy of
  an id it already ran with `ETST:ACK id=<id> dup=1` without running it. A
  refused line gets `ETST:NAK reason=crc|incomplete|malformed` instead of a
  bare READY, so the host can tell noise from a lost command. The host resends
  (same id) after a NAK and 0.5 s without an ACK, or after 2 s with no reply,
  and fails the run with error code `protocol` after 5 resends. The receiver
  is `include/etst/doctest/command_receiver.h`, covered natively by eleven new
  cases in `tests/test_doctest_internals.cpp`.

  Compatible both ways: a host that predates it reads `ETST:READY proto=2` as
  READY and keeps sending legacy commands, which the device still accepts, and
  it no longer gets the immediate READY that made it resend (it gets the
  periodic one within a second if the command really was lost). A new host
  talking to a v0.3.x device uses the legacy sequence.

## [0.3.4] — 2026-09-11

### Added
- **Two gates now stand between a release commit and its tag**, because v0.3.3
  was tagged on a red build. `scripts/release.sh` first installs the package
  into an empty virtualenv and runs the suite there, before anything is
  committed — a working checkout cannot tell a declared dependency from one
  that merely happens to be installed, which is exactly how `pyserial` went
  undeclared. It then pushes the release commit and waits for every workflow
  run on that exact SHA to conclude successfully before creating the tag, so a
  tag on a red build is structurally impossible rather than merely
  discouraged. If CI fails, `main` is left carrying an untagged commit, which
  is an ordinary state to fix forward from. `--skip-venv` and `--skip-ci` exist
  for emergencies.

### Fixed
- **CI could not collect the acceptance tests.** Dropping CI's
  `--ignore=tests/acceptance` in 0.3.3 exposed that `pyserial` was never
  declared anywhere: `tests/acceptance/helpers.py` imports it at module scope,
  so collection died with `ModuleNotFoundError: No module named 'serial'` even
  though those tests skip themselves without a `--port`. It went unnoticed
  locally because PlatformIO's environment already provides the module. Now
  declared in the `dev` extra, and verified by running CI's exact command in a
  clean virtualenv rather than the working one.

## [0.3.3] — 2026-09-11

### Fixed
- **`RESUME_AFTER` discarded the run's accumulated `ETST:ARGS`.** They were
  folded into `RUN`, `RUN_ALL` and `RUN:`, but a `RESUME_AFTER:` command
  matched neither branch and fell through to the passthrough, silently
  dropping them. Every deep-sleep test forces a resume cycle, so on any suite
  that sleeps, the first cycle honoured the run's filters and environment and
  every cycle after it ran without them. The failure runs in the dangerous
  direction: coverage quietly changes while the run still exits green, because
  a test that skips counts as a test that passed. Measured on ESP32-S3
  hardware, a 19-cycle suite applied `--env` on the first cycle only, and all
  five environment-gated cases then skipped while the suite reported
  218 ran / 218 passed. Filters travel the same path, so a focused `--ts` run
  over-reported for the same reason.

  The folding logic is extracted to `include/etst/doctest/command_args.h` so it
  can be covered natively rather than fixed in place — it had no native
  coverage precisely because it was tangled with Arduino dependencies. Ten
  cases now exercise the real function; three of them failed before the fix.

- **A plain `pytest` run could not collect this project's own test suite.**
  Two separate defects, both hidden by CI's
  `--ignore=tests/integration --ignore=tests/acceptance`. First, `tests/` and
  `tests/acceptance/` both hold a `conftest.py`, and pytest imports each under
  the bare module name `conftest`, so the seven unit-test modules doing
  `from conftest import MockProjectConfig` got whichever loaded first —
  acceptance, alphabetically — and failed to import. The shared mocks moved to
  `tests/pio_mocks.py`, an ordinary importable module; `conftest.py` keeps only
  the `install_pio_mocks()` side effect that must happen at collection time.
  Second, `pytest_addoption` for `--port`/`--baud` sat in the acceptance
  conftest, and pytest only calls that hook on *initial* conftests, so a
  whole-tree run never declared the options and every acceptance fixture died
  on `ValueError: no option named 'port'`. The declaration moved to
  `tests/conftest.py` and dropped `required=True`, which pytest had been
  applying to the entire session rather than the directory that asked for it.
  Acceptance tests now skip without a `--port` instead of breaking the run,
  CI runs `pytest tests/ -v` with no ignore flags, and
  `tests/test_suite_hygiene.py` fails if plain collection ever breaks again.

### Added
- **`scripts/release.sh --publish <version>`** — finishes a release left local
  by `--no-push`: pushes `main` and the tag, then creates the GitHub release
  from the CHANGELOG section for that version. `--no-push` previously exited
  with no way back into the script, so the publish half had to be retyped by
  hand — which is how v0.3.2's GitHub release was actually created. The pushes
  are no-ops if the tag went out by hand first, and the run refuses if the
  GitHub release already exists.

## [0.3.2] — 2026-09-01

### Fixed
- **`RESUME_AFTER` silently dropped tests** (high severity — sessions could
  skip whole suites and still exit `PASSED`). `apply_resume_after()` computed
  the resume point as an index over *all registered tests*, then passed it to
  doctest's `first` option, which is an index over *tests that pass filters*
  (doctest compares it against `numTestCasesPassingFilters`). Any
  `doctest::skip()`-attributed or filtered-out test before the resume point
  made the two spaces diverge, so `first` was set too high and silently
  excluded that many tests *after* the resume point. The error compounded
  across sleep/wake cycles; when the inflated index passed the end of the
  list, a cycle ran nothing at all. Observed in the field: 148 of 186 tests
  ran, 8 of 35 suites never started, result reported `PASSED`.

  Resume is now implemented by force-setting `m_skip` on the already-completed
  prefix instead of using `first`. This removes the index arithmetic entirely,
  lets doctest's own filter chain do the counting, and composes correctly with
  filters and env requirements applied after the resume is processed.

- **Under-run is now a failure, not a pass.** The runner compares tests
  actually executed against the runnable count the device reported on its
  first cycle, and reports an `ERRORED` case (`runner/under_run`) when tests
  went missing. The summary line also shows the shortfall
  (`N ran of M expected | K NEVER RAN`). A run that cannot account for its
  own tests no longer looks green.

- **`ETST:COUNTS` `run`/`skip` were wrong during resume cycles.** The count
  applied a manual `skip_count` adjustment that double-counted once resume
  skips became visible to `count_passing_filters()`, and silently did nothing
  in the `run == skip_count` case. The adjustment is removed; the reported
  counts now reflect what will actually run.

- **`etst::require_env` broke on include order.** `env.h` referred to
  `doctest::detail::TestCase` unqualified from inside `namespace etst`, which
  resolves to `etst::doctest` — the runner's own namespace — as soon as any
  header declaring it is included first, failing with
  `'etst::doctest::detail' has not been declared`. Now spelled `::doctest::`.
  Latent until `resume.h` was introduced; it would have bitten any consumer
  that included a runner header before `env.h`.

### Changed
- **`scripts/release.sh` releases one repo at a time.** It previously released
  embedded-bridge and pio-test-runner in lockstep under a single version, which
  the two repos had already outgrown (bridge at v0.2.0, runner at v0.3.1) and
  which hard-failed whenever one repo had an empty `[Unreleased]` section. Each
  repo now carries its own version and is released on its own; `--repo <dir>`
  picks the target. The dependency is still enforced, but as a check rather
  than a chain: releasing pio-test-runner stops if embedded-bridge has commits
  past its own last release tag, and says nothing when it does not. Also adds
  `--no-push`, which does the local bump/commit/tag and prints the publish
  commands instead of pushing.

### Added
- **`etst/doctest/resume.h`** — the resume-point selection (`sorted_registry()`,
  `select_resume_after()`) extracted out of `runner.h` into a header carrying no
  Arduino or ESP dependency, so the native C++ harness can test the real code
  instead of a hand-mirrored copy. `runner.h` keeps `apply_resume_after()`
  unchanged as the logging wrapper, so consumers need no changes.

- **Native regression coverage for resume selection**
  (`tests/test_doctest_internals.cpp`, six cases, run in CI). Fixture cases
  place `doctest::skip()`-attributed tests deliberately *before* the resume
  point — the exact condition under which the two index spaces diverged — and
  assert that tests after the resume point still run, that the completed prefix
  is skipped exactly, that already-skipped tests after the point are untouched,
  that an unknown resume point reports `-1` and mutates nothing, and that
  `sorted_registry()` holds its (file, line) wire ordering. A seventh case
  guards the fixture itself, failing loudly if a future edit stops reproducing
  the divergence.

  Verified discriminating: rebuilding the harness against a shadow `resume.h`
  carrying the old `first`-based selection fails exactly one case
  (`tests after the resume point still run despite skipped tests before it`)
  by exactly two tests — one per skip-attributed fixture case.

## [0.3.1] — 2026-05-04

### Fixed
- **Dependency declarations**: declare `embedded-bridge` explicitly in
  both `pyproject.toml` (PEP 508 git URL) and `library.json`
  (PlatformIO `dependencies` array). v0.3.0 left these implicit, which
  worked for the in-tree pip-install consumers (note-cpp, firmware2)
  because they install `embedded-bridge` from git themselves before
  importing `etst`, but DOA for the canonical `lib_deps`-only path
  documented in `examples/test_custom_runner.py`. After the fix, both
  `pip install embedded-test-runner @ git+…` and PlatformIO
  `lib_deps = …embedded-test-runner` resolve `embedded-bridge`
  automatically.

## [0.3.0] — 2026-05-04

### Added
- **Receiver plugin API**: packages can declare a receiver class under
  the `embedded_test_runner.receivers` entry-point group and have it
  auto-attached to the runner's router. See README "Receiver plugins"
  for the contract. Enables `pio-gcov` and similar packages to attach
  per-partition capture receivers without per-project Python.
- **Partition lifecycle hooks**: `on_partition_start()` /
  `on_partition_complete()` on `EmbeddedTestRunner`. Default
  implementations forward to plugin receivers that opt in. Subclasses
  overriding either hook should call `super()` to preserve plugin
  notification.
- **Test environment variables via `ETST:ARGS` / `--env K=V`**: host
  forwards `ETST_ENV_*` host env vars and `pio test -a --env K=V`
  arguments to the firmware before each `RUN`. New `etst::env(key)` /
  `etst::env_int(key, default)` lookups in `<etst/env.h>`, plus a
  `require_env("KEY")` doctest decorator that skips a test when the
  named env var is missing.

### Changed
- **Renamed**: pio-test-runner → embedded-test-runner, pio_test_runner → etst,
  ptr_doctest → etst::doctest. Include path: `<etst/...>`. Clean break — no
  backward-compat aliases.
- **Config struct replaces weak hooks**: `ptr_board_init`, `ptr_after_cycle`,
  `ptr_configure_context` removed. Use `etst::config` and `etst::doctest::config`.
- **Listener renamed**: `PtrTestListener` → `EtstDoctestListener`.
- **doctest_runner.h moved**: `<pio_test_runner/doctest_runner.h>` →
  `<etst/doctest/runner.h>`.

### Fixed
- **`open_serial` retry default restored**: `_open_serial` no longer
  passes `retries=1`, which had overridden the 5-retry default and
  turned transient sub-second port unavailability after USB-CDC
  re-enumeration into a hard partition failure on back-to-back
  `pio test` runs.
- **PIO doctest parser integration**: forward blank lines to PIO's
  `DoctestTestCaseParser` so it can commit accumulated `TEST CASE:`
  header tokens; collapse parser-emitted subcase entries to
  `TEST_CASE` granularity in `_ensure_test_results`. Together these
  eliminate phantom empty-name cases and subcase-iteration
  double-counting in PIO's outer summary.
- **Example shim libdeps glob**: `examples/test_custom_runner.py`
  and `tests/integration/test/test_custom_runner.py` now glob
  `*/embedded-test-runner/src` (matched the post-rename
  `library.json` name).

## [0.2.0] — 2026-04-09

### Breaking Changes
- **Protocol prefix renamed** `PTR:` → `ETST:` (Embedded Test). All protocol
  markers updated: `ETST:READY`, `ETST:DONE`, `ETST:SLEEP`, etc. Firmware
  must be rebuilt to emit the new prefix.
- **Protocol tag renamed** `ETST:TEST:START` → `ETST:CASE:START` (avoids
  "test test" stutter). `ETST:TESTS` → `ETST:COUNTS`.
- **Environment variables renamed** `PTR_*` → `ETST_*`. Old names still work
  with a deprecation warning. `ETST_TEST_CASE`, `ETST_POST_TEST`, etc.

### Added
- **`--wake` protocol flag** — host tells firmware this is a Phase 2 wake
  cycle via `RUN: --wake --tc "test name"`. Replaces RTC memory flag — no
  sleep memory consumed. `is_test_wake()` reads the protocol flag instead
  of hardware wake cause register.
- **Accurate skip/run counts** — `ETST:COUNTS` now reflects `--tc`, `--ts`,
  `--tce`, `--tse` filters, not just RESUME_AFTER skips. Uses
  `count_passing_filters()` to replicate doctest's filter matching.
- **Hang detection in line callback mode** — `on_testing_line_output()` now
  tracks the gap between lines and reports a hang if it exceeds the timeout.
  Previously only worked in orchestrated mode.
- **Aggregate run summary** — `[runner] N ran | N passed | N failed` printed
  after all sleep/wake cycles complete, counting unique tests across cycles.
- **Protocol message builders** — `msg_ready()`, `msg_done()`,
  `msg_case_start()`, `msg_counts()`, etc. in `protocol.py` so the prefix
  is defined once.
- **Deep sleep test documentation** — README section with complete example
  of two-phase sleep/wake pattern using `signal_sleep()` / `is_test_wake()`.
- **Non-suite test coverage** — integration firmware includes a test outside
  any `TEST_SUITE()` to verify filter behavior with empty suite names.
- **Roadmap** — `docs/ROADMAP.md` covering framework abstraction, host
  abstraction, bidirectional data channel, and platform expansion.

### Fixed
- **Phase 2 resume command** — send `RUN: --wake --tc "exact name"` instead
  of `RUN: *name*`. Fixes tokenizer splitting multi-word test names (all
  tests re-ran instead of just the sleeping test). Fixes wildcard substring
  collisions between similarly-named tests.
- **`is_test_wake()` across multiple sleep tests** — flag cleared after each
  `run_cycle()` so RESUME_AFTER tests don't see stale wake state from a
  previous sleep test.
- **Integration test build** — added `test/main.cpp` for header-only library
  mode (after `default_main.cpp` was excluded from build in 0.2.0).
- **PlatformIO environment isolation** — `.envrc` with separate
  `PLATFORMIO_CORE_DIR` prevents esptoolpy package conflicts.
- **CI** — install embedded-bridge from git, ignore acceptance tests
  (require hardware).

## [0.2.0-unreleased] — 2026-03-31

### Added
- **Runtime skip control** — `--unskip-tc`, `--unskip-ts`, `--skip-tc`,
  `--skip-ts` flags modify doctest's `m_skip` on the test registry before
  the filter chain runs. Compose with `--tc`/`--ts` for selective unskipping
  of crash/stress tests without running all skipped tests.
  Environment variables: `PTR_UNSKIP_TEST_CASE`, `PTR_UNSKIP_TEST_SUITE`,
  `PTR_SKIP_TEST_CASE`, `PTR_SKIP_TEST_SUITE`.
- **`--no-skip` passthrough** — doctest's global `--no-skip` flag now works
  via `-a "--no-skip"` or `PTR_NO_SKIP=1` environment variable.
- **Full doctest CLI passthrough** — `apply_run_filters()` now tokenizes
  the RUN command body into argv and passes it to `applyCommandLine()`,
  supporting all doctest native flags (comma-separated patterns, multiple
  instances of the same flag, `--no-skip`, etc.).
- **`PTR_CONFIGURE_CONTEXT` hook** — define as a function
  `void fn(doctest::Context&)` to configure the context before test execution
  (e.g., set custom options, add filters).
- **`ETST:BUSY` protocol message** — firmware signals it will be busy for
  a specified duration; host extends hang timeout accordingly.
- **`ETST:RESTART` protocol message** — firmware signals an imminent software
  restart; host handles reconnection like a sleep cycle.
- **Per-test timeout annotation** — `ETST:CASE:START` now includes
  `timeout=N` from `doctest::timeout(N)` decorators for host-side
  enforcement.
- **Test count reporting** — `ETST:COUNTS total=N skip=N run=N` emitted
  before test execution begins.
- **SLEEP command** — host sends SLEEP after test completion to prevent
  battery drain on idle devices.
- **Largest contiguous block** — `ETST:MEM:BEFORE/AFTER` markers now include
  `largest=N` (largest free heap block) on ESP-IDF builds.
- **`PTR_AFTER_CYCLE` hook** — called after each test cycle completes.

### Changed
- **Default READY timeout**: Device now waits indefinitely for runner
  instead of timing out after 5s. The old timeout predated pio-test-runner
  and caused race conditions with USB-CDC reconnection after upload.
  Set `PTR_READY_TIMEOUT_MS` to restore a finite timeout.
- **Skip control flags processed left-to-right** — later flags override
  earlier ones on the same test (`--skip-tc *foo* --unskip-tc *foo*` leaves
  foo unskipped).

### Removed
- **`pio_test_runner::wait_for_command()`** — legacy function in
  `test_runner.h` without CRC validation or READY signalling. Use
  `ptr_doctest::wait_for_command()` from `doctest_runner.h` instead.

### Fixed
- **`wait_for_command(0)`**: Now correctly waits forever instead of returning
  immediately (was: `millis() < millis()` = false)
- **`print_mem_after`**: Use `#else` instead of `return` before `#endif`

## [0.1.1] — 2026-03-18

### Added
- **Runtime test filtering** — firmware-side `apply_run_filters()` parses
  `--tc`/`--ts`/`--tce`/`--tse` flags from the `RUN:` command, enabling
  `run_tests.sh` to filter by suite or case name without rebuilding
- Backwards compatible: bare pattern (e.g. `RUN: *foo*`) still works as
  a test-case filter

## [0.1.0] — 2026-03-17

First release. PlatformIO test runner with crash detection, deep sleep
orchestration, and auto-install from GitHub.

### Added
- **EmbeddedTestRunner** — PlatformIO test runner plugin with crash
  detection, disconnect handling, and framework-agnostic result parsing
  via embedded-bridge receivers
- **PTR protocol** — bidirectional test protocol with CRC-8 checksums,
  repeated READY handshake, and host→device CRC validation
- **Ready/run protocol** — READY/RUN/DONE state machine for device
  readiness and test execution
- **RESUME_AFTER deep sleep orchestration** — multi-cycle support for
  tests that survive deep sleep, with automatic RESTART and resume
- **Disconnect handler** — manages disconnect/reconnect windows for
  devices that sleep, reset, or crash
- **Test result receiver** — parses device output for test results
- **Robust doctest parser** — fixes PIO doctest parser crash on
  lines ending with ':'
- **Timing tracker** — per-test duration measurement with slow test
  reporting
- **Firmware headers** — `doctest_runner.h`, `test_runner.h`, and
  `protocol.h` for on-device test integration with CRC-8
- **Auto-install shim** — example `test_custom_runner.py` that
  pip-installs pio-test-runner and embedded-bridge from GitHub on first
  use (opt out via `PIO_TEST_RUNNER_NO_AUTO_INSTALL=1`)
- **On-device integration tests** — ESP32-S3 test project exercising
  protocol handshake, memory tracking, timing, disconnect, and deep
  sleep with two sleep cycles
- **Release script** — `scripts/release.sh` automates version bump,
  changelog dating, tagging, pushing, and GitHub release for both repos
- Design documentation

### Fixed
- Pass exception to PIO TestCase for ERRORED status
- Teardown hang detection
- Drain stale serial bytes before waiting for runner commands
- Wait for device ack before closing serial after RESTART
- Strip leading garbage bytes before CRC validation on device
- Retry command when device re-sends READY after CRC failure

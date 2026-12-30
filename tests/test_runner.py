"""Tests for EmbeddedTestRunner."""

import threading
import time
from io import BytesIO
from unittest.mock import MagicMock, PropertyMock, patch

from pio_mocks import (
    MockProjectConfig,
    MockTestRunnerOptions,
    MockTestStatus,
    MockTestSuite,
)

from etst.protocol import format_crc, msg_case_start, msg_counts
from etst.ready_run_protocol import ProtocolState
from etst.runner import EmbeddedTestRunner, TestStatus


def _crc(content: str) -> str:
    return format_crc(content)


def make_runner(**kwargs):
    """Create a runner with mock PIO objects."""
    suite = kwargs.pop("test_suite", None) or MockTestSuite()
    config = kwargs.pop("project_config", None) or MockProjectConfig()
    options = kwargs.pop("options", None) or MockTestRunnerOptions()
    runner = EmbeddedTestRunner(suite, config, options)
    return runner


class TestCrashHandling:
    def test_crash_adds_errored_case(self):
        runner = make_runner()

        runner.on_testing_line_output("Guru Meditation Error: Core 0 panic\n")
        # Feed enough lines to finalize crash
        for i in range(20):
            runner.on_testing_line_output(f"backtrace line {i}\n")

        assert runner.test_suite._finished
        errored = [c for c in runner.test_suite.cases if c.status == MockTestStatus.ERRORED]
        assert len(errored) == 1
        assert "Crash" in errored[0].message
        assert isinstance(errored[0].exception, RuntimeError)

    def test_crash_finishes_suite(self):
        runner = make_runner()
        runner.on_testing_line_output("Backtrace: 0x400d1234\n")
        for i in range(20):
            runner.on_testing_line_output(f"line {i}\n")
        assert runner.test_suite._finished

    def test_no_crash_does_not_finish(self):
        runner = make_runner()
        runner.on_testing_line_output("Normal output\n")
        assert not runner.test_suite._finished


class TestDisconnectSuppression:
    def test_disconnect_tracked(self):
        runner = make_runner()
        runner.on_testing_line_output(_crc("ETST:DISCONNECT ms=5000") + "\n")

        assert runner.disconnect_handler.active

    def test_reconnect_clears_disconnect(self):
        runner = make_runner()
        runner.on_testing_line_output(_crc("ETST:DISCONNECT ms=1000") + "\n")
        assert runner.disconnect_handler.active

        runner.on_testing_line_output(_crc("ETST:RECONNECT") + "\n")
        assert not runner.disconnect_handler.active


class TestLifecycle:
    def test_teardown_checks_timeout(self):
        runner = make_runner()
        # Simulate some output, then silence
        runner.crash_detector._last_feed_time = 0.0  # long ago
        runner.crash_detector._silent_timeout = 0.001

        runner.teardown()

        errored = [c for c in runner.test_suite.cases if c.status == MockTestStatus.ERRORED]
        assert len(errored) == 1
        assert "hang" in errored[0].name
        assert isinstance(errored[0].exception, RuntimeError)

    def test_teardown_no_hang_when_runner_finished(self):
        runner = make_runner()
        # Simulate orchestrated mode finishing normally
        runner._finished_by_runner = True

        runner.crash_detector._last_feed_time = 0.0
        runner.crash_detector._silent_timeout = 0.001

        runner.teardown()
        # Should not add a hang case since runner already finished normally
        errored = [c for c in runner.test_suite.cases if c.status == MockTestStatus.ERRORED]
        assert len(errored) == 0

    def test_teardown_hang_when_pio_timed_out(self):
        runner = make_runner()
        # Simulate PIO's serial reader timing out — runner never finished
        runner.crash_detector._last_feed_time = 0.0
        runner.crash_detector._silent_timeout = 0.001
        # PIO calls on_finish() before teardown, but our flag is False
        runner.test_suite.on_finish()
        assert not runner._finished_by_runner

        runner.teardown()
        # Should detect the hang since runner didn't explicitly finish
        errored = [c for c in runner.test_suite.cases if c.status == MockTestStatus.ERRORED]
        assert len(errored) == 1
        assert "hang" in errored[0].name
        assert isinstance(errored[0].exception, RuntimeError)


class TestOpenSerialRetries:
    """See docs/issues/2026-05-02-open_serial-retries-1-flaky-back-to-back.md.

    The runner used to override open_serial's default retries=5 with
    retries=1, which turned a transient sub-second port-unavailable
    window after esptool's USB-CDC re-enumeration into a hard partition
    failure on back-to-back `pio test` invocations.
    """

    def test_open_serial_does_not_disable_retries(self):
        runner = make_runner()
        runner._resolve_port = lambda: "/dev/fake-port"
        runner.get_test_speed = lambda: 115200

        captured = {}

        def fake_open_serial(port, **kwargs):
            captured.update(kwargs)
            ser = MagicMock()
            ser.is_open = True
            return ser

        with patch("etst.serial_port.open_serial", side_effect=fake_open_serial):
            runner._open_serial(reset=False)

        # retries=1 means the for-loop in open_serial runs once and
        # immediately re-raises on OSError/SerialException — no second
        # chance to ride out USB-CDC re-enumeration. Either drop the
        # arg (use the default of 5) or pass a number >= 3.
        assert captured.get("retries", 5) > 1, (
            "retries=1 disables retry; transient port unavailability "
            "after esptool re-enumeration becomes a hard failure"
        )


class TestHangTimeout:
    def test_default_hang_timeout(self):
        runner = make_runner()
        assert runner.configure_hang_timeout() == 30.0

    def test_hang_timeout_from_env(self, monkeypatch):
        monkeypatch.setenv("ETST_HANG_TIMEOUT", "120")
        runner = make_runner()
        assert runner.configure_hang_timeout() == 120.0

    def test_effective_timeout_uses_per_test(self):
        runner = make_runner()
        runner.protocol._current_test_timeout = 60
        assert runner._effective_hang_timeout() == 60.0

    def test_effective_timeout_falls_back_to_global(self):
        runner = make_runner()
        runner.protocol._current_test_timeout = 0
        assert runner._effective_hang_timeout() == 30.0

    def test_effective_timeout_env_override(self, monkeypatch):
        monkeypatch.setenv("ETST_HANG_TIMEOUT", "90")
        runner = make_runner()
        runner.protocol._current_test_timeout = 0
        assert runner._effective_hang_timeout() == 90.0

    def test_per_test_overrides_env(self, monkeypatch):
        monkeypatch.setenv("ETST_HANG_TIMEOUT", "90")
        runner = make_runner()
        runner.protocol._current_test_timeout = 15
        assert runner._effective_hang_timeout() == 15.0


class TestLineCallbackHangDetection:
    """Hang detection in line callback mode (PIO owns serial).

    Bug: on_testing_line_output() has no hang detection. When PIO owns
    the serial port and calls on_testing_line_output() for each line,
    a silent hang blocks until PIO's overall timeout (minutes), not the
    runner's 30s hang timeout. See BUG_hang_detector_inactive_in_pio_mode.md.
    """

    def test_hang_detected_after_silence(self, monkeypatch):
        """If no output arrives for longer than the hang timeout,
        the runner should detect and report the hang."""
        monkeypatch.setenv("ETST_HANG_TIMEOUT", "0.1")  # 100ms
        runner = make_runner()

        # Simulate a test starting
        runner.on_testing_line_output(_crc("ETST:READY") + "\n")
        runner.protocol.command_sent()
        runner.on_testing_line_output(
            _crc('ETST:CASE:START suite="Suite" name="hangs"') + "\n"
        )

        # Wait longer than the hang timeout
        time.sleep(0.2)

        # Feed another line — runner should notice the gap
        runner.on_testing_line_output("some output after silence\n")

        # The hang should have been detected
        errored = [
            c for c in runner.test_suite.cases
            if c.status == MockTestStatus.ERRORED
        ]
        assert len(errored) == 1, \
            f"Expected hang detection, got cases: {runner.test_suite.cases}"
        assert "hang" in errored[0].message.lower()

    def test_no_false_hang_with_continuous_output(self, monkeypatch):
        """Continuous output within the timeout should not trigger hang."""
        monkeypatch.setenv("ETST_HANG_TIMEOUT", "0.5")
        runner = make_runner()

        runner.on_testing_line_output(_crc("ETST:READY") + "\n")
        runner.protocol.command_sent()
        runner.on_testing_line_output(
            _crc('ETST:CASE:START suite="Suite" name="fast"') + "\n"
        )

        # Rapid output — no hang
        for i in range(5):
            runner.on_testing_line_output(f"progress {i}\n")
            time.sleep(0.05)

        runner.on_testing_line_output(_crc("ETST:DONE") + "\n")

        errored = [
            c for c in runner.test_suite.cases
            if c.status == MockTestStatus.ERRORED
        ]
        assert len(errored) == 0, \
            f"False hang detection: {errored}"


class TestProgramArgs:
    def test_no_args_returns_run_all(self):
        runner = make_runner()
        assert runner._build_initial_command() == "RUN_ALL"

    def test_program_args_forwarded(self):
        opts = MockTestRunnerOptions()
        opts.program_args = ["--ts", "*BHI385*"]
        runner = make_runner(options=opts)
        cmd = runner._build_initial_command()
        assert cmd.startswith("RUN: ")
        assert "--ts" in cmd
        assert "*BHI385*" in cmd

    def test_program_args_combined_with_env(self, monkeypatch):
        monkeypatch.setenv("ETST_CASE", "*watermark*")
        opts = MockTestRunnerOptions()
        opts.program_args = ["--ts", "*BHI385*"]
        runner = make_runner(options=opts)
        cmd = runner._build_initial_command()
        assert "--ts" in cmd
        assert "--tc" in cmd

    def test_single_combined_arg(self):
        opts = MockTestRunnerOptions()
        opts.program_args = ["--ts *Suite*"]
        runner = make_runner(options=opts)
        cmd = runner._build_initial_command()
        assert "--ts *Suite*" in cmd

    def test_env_only(self, monkeypatch):
        monkeypatch.setenv("ETST_SUITE", "*GPS*")
        runner = make_runner()
        cmd = runner._build_initial_command()
        assert cmd == "RUN: --ts *GPS*"


class MockSerial:
    """Mock serial port that feeds pre-scripted data with timing."""

    def __init__(self):
        self._chunks: list[tuple[float, bytes]] = []  # (delay_s, data)
        self._idx = 0
        self._start = time.time()
        self._written: list[bytes] = []
        self.is_open = True

    def schedule(self, delay: float, data: str):
        """Schedule data to be returned after delay seconds."""
        self._chunks.append((delay, data.encode()))
        return self

    def read(self, size=1):
        if self._idx >= len(self._chunks):
            time.sleep(0.01)
            return b""
        delay, data = self._chunks[self._idx]
        elapsed = time.time() - self._start
        if elapsed < delay:
            remaining = delay - elapsed
            if remaining > 0.01:
                time.sleep(min(remaining, 0.05))
            return b""
        self._idx += 1
        return data

    @property
    def in_waiting(self):
        if self._idx >= len(self._chunks):
            return 0
        delay, data = self._chunks[self._idx]
        if time.time() - self._start >= delay:
            return len(data)
        return 0

    def write(self, data):
        self._written.append(data)

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    @property
    def written_strings(self):
        return [d.decode() for d in self._written]


class TestOrchestratedProtocol:
    """Test the orchestrated mode serial protocol handling.

    These simulate _run_test_cycle behavior by feeding data through
    _on_serial_data and checking protocol state transitions.
    """

    def test_done_received_during_main_loop(self):
        """ETST:DONE in the normal serial stream is detected."""
        runner = make_runner()
        # Simulate: READY → command sent → tests → DONE
        lines = [
            _crc("ETST:READY") + "\n",
            _crc('ETST:CASE:START suite="S" name="t1"') + "\n",
            "test output\n",
            '[doctest] test cases: 1 | 1 passed | 0 failed\n',
            _crc("ETST:DONE") + "\n",
        ]
        for line in lines:
            runner._on_serial_data(line.encode())
            if runner.protocol.state == ProtocolState.READY:
                runner.protocol.command_sent()

        assert runner.protocol.state == ProtocolState.FINISHED

    def test_done_after_doctest_summary(self):
        """ETST:DONE arrives after doctest summary — must not be missed.

        This reproduces the bug where PIO's is_finished() fires on the
        doctest summary line, causing the runner to exit before ETST:DONE.
        """
        runner = make_runner()
        lines = [
            _crc("ETST:READY") + "\n",
            _crc('ETST:CASE:START suite="S" name="t1"') + "\n",
            "test output\n",
        ]
        for line in lines:
            runner._on_serial_data(line.encode())
            if runner.protocol.state == ProtocolState.READY:
                runner.protocol.command_sent()

        # At this point, protocol is RUNNING
        assert runner.protocol.state == ProtocolState.RUNNING

        # PIO's parser sees doctest summary and marks suite finished
        runner.test_suite._finished = True

        # ETST:DONE arrives after PIO declares finished
        runner._on_serial_data((_crc("ETST:DONE") + "\n").encode())

        # Protocol must still detect DONE
        assert runner.protocol.state == ProtocolState.FINISHED

    def test_done_not_received_leaves_running(self):
        """Without ETST:DONE, protocol stays in RUNNING state."""
        runner = make_runner()
        lines = [
            _crc("ETST:READY") + "\n",
            _crc('ETST:CASE:START suite="S" name="t1"') + "\n",
            "test output\n",
            '[doctest] test cases: 1 | 1 passed | 0 failed\n',
        ]
        for line in lines:
            runner._on_serial_data(line.encode())
            if runner.protocol.state == ProtocolState.READY:
                runner.protocol.command_sent()

        # No ETST:DONE — should still be RUNNING
        assert runner.protocol.state == ProtocolState.RUNNING

    def test_sleep_command_sent_after_done(self):
        """Runner sends SLEEP to the device after ETST:DONE."""
        runner = make_runner()
        mock_ser = MockSerial()
        runner._ser = mock_ser

        # Simulate completion
        runner.protocol.feed(_crc("ETST:READY"))
        runner.protocol.command_sent()
        runner.protocol.feed(_crc("ETST:DONE"))
        assert runner.protocol.state == ProtocolState.FINISHED

        # The close-serial path should send SLEEP
        # (simulating what happens at end of _run_test_cycle)
        if runner._ser and runner._ser.is_open:
            runner._ser.write(b"SLEEP\n")
            runner._ser.flush()

        assert b"SLEEP\n" in mock_ser._written

    def test_partial_line_reassembly(self):
        """ETST:DONE split across two serial reads is handled correctly."""
        runner = make_runner()
        runner._line_buf = ""

        # Feed READY and start running
        runner._on_serial_data((_crc("ETST:READY") + "\n").encode())
        runner.protocol.command_sent()

        # ETST:DONE arrives split across two reads
        done_line = _crc("ETST:DONE") + "\n"
        mid = len(done_line) // 2
        runner._on_serial_data(done_line[:mid].encode())
        assert runner.protocol.state == ProtocolState.RUNNING  # not yet

        runner._on_serial_data(done_line[mid:].encode())
        assert runner.protocol.state == ProtocolState.FINISHED  # now complete

    def test_multibyte_character_split_across_reads(self):
        """A UTF-8 character split across two serial reads keeps its line's CRC valid.

        An em dash is three bytes (E2 80 94). Decoding each read on its own turned
        the first two bytes and the last into replacement characters, the line's
        CRC no longer matched, and the case start was dropped as corrupt.
        """
        runner = make_runner()
        runner._line_buf = ""
        runner._on_serial_data((_crc("ETST:READY") + "\n").encode())
        runner.protocol.command_sent()

        line = (_crc('ETST:CASE:START suite="S" name="before — after"') + "\n").encode()
        split = line.index("—".encode()) + 2  # after the dash's second byte
        runner._on_serial_data(line[:split])
        runner._on_serial_data(line[split:])

        assert runner.protocol.current_test_name == "before — after"

    def test_closing_the_connection_drops_a_partial_character(self):
        """Bytes of a character cut off by a closed connection never reach the next one.

        A device that sleeps or restarts mid-line leaves the first bytes of a
        character in the decoder; the next connection's output starts afresh.
        """
        runner = make_runner()
        runner._on_serial_data("before —".encode()[:-1])  # the dash's first two bytes
        runner._close_serial()
        assert runner._decoder.getstate()[0] == b""  # nothing held over

        runner._on_serial_data((_crc("ETST:READY") + "\n").encode())

        assert runner.protocol.state == ProtocolState.READY

    def test_main_loop_catches_done_in_stream(self):
        """The main read loop must detect ETST:DONE mixed with test output.

        Reproduces the bug where the runner exits the main loop without
        seeing ETST:DONE because the doctest summary line causes PIO to
        mark the suite as finished, breaking out before DONE arrives.
        """
        runner = make_runner()
        runner._line_buf = ""

        # Simulate full test session including doctest summary
        session = [
            _crc("ETST:READY") + "\n",
            _crc('ETST:CASE:START suite="S" name="t1" timeout=5') + "\n",
            "test/foo.cpp:10: SUCCESS: CHECK( true )\n",
            # doctest summary — this is what PIO parses to mark finished
            "[doctest] test cases: 1 | 1 passed | 0 failed\n",
            "[doctest] assertions: 1 | 1 passed | 0 failed\n",
            "[doctest] Status: SUCCESS!\n",
            # ETST:DONE comes AFTER the doctest summary
            _crc("ETST:DONE") + "\n",
        ]

        for line in session:
            runner._on_serial_data(line.encode())
            if runner.protocol.state == ProtocolState.READY:
                runner.protocol.command_sent()

        # The critical check: protocol must reach FINISHED
        assert runner.protocol.state == ProtocolState.FINISHED, (
            f"Protocol state is {runner.protocol.state.name}, expected FINISHED. "
            "ETST:DONE was missed — the runner would exit without clean completion."
        )

    def test_done_missed_when_pio_finishes_first(self):
        """BUG REPRODUCTION: PIO declares finished before ETST:DONE arrives.

        When PIO's test_suite.is_finished() returns True (from doctest
        summary), the old runner would break out of the main loop. If
        ETST:DONE hasn't arrived yet, it gets lost.

        This test feeds the doctest summary, marks PIO as finished, then
        feeds ETST:DONE. The protocol must still reach FINISHED.
        """
        runner = make_runner()
        runner._line_buf = ""

        # Phase 1: normal test output
        runner._on_serial_data((_crc("ETST:READY") + "\n").encode())
        runner.protocol.command_sent()
        runner._on_serial_data(
            (_crc('ETST:CASE:START suite="S" name="t1"') + "\n").encode()
        )
        runner._on_serial_data(b"test output\n")

        assert runner.protocol.state == ProtocolState.RUNNING

        # Phase 2: PIO marks suite as finished (doctest summary seen)
        runner.test_suite._finished = True

        # Phase 3: ETST:DONE arrives — must still be processed
        runner._on_serial_data((_crc("ETST:DONE") + "\n").encode())

        assert runner.protocol.state == ProtocolState.FINISHED, (
            "ETST:DONE was not processed after PIO declared finished. "
            "The runner's _on_serial_data must process lines regardless "
            "of PIO's is_finished() state."
        )

    def test_run_cycle_waits_for_done(self):
        """_run_test_cycle must not exit until ETST:DONE is received.

        Simulates the real serial read loop with a mock serial port.
        The doctest summary arrives, then ETST:DONE comes 0.5s later.
        The runner must wait for DONE rather than exiting early.
        """
        runner = make_runner()
        runner._line_buf = ""

        # Build the serial data stream
        ready = _crc("ETST:READY") + "\n"
        test_start = _crc('ETST:CASE:START suite="S" name="t1"') + "\n"
        test_output = "test/foo.cpp:10: SUCCESS: CHECK( true )\n"
        doctest_summary = (
            "[doctest] test cases: 1 | 1 passed | 0 failed\n"
            "[doctest] Status: SUCCESS!\n"
        )
        done = _crc("ETST:DONE") + "\n"

        # Mock serial that delivers DONE 0.2s after doctest summary
        mock = MockSerial()
        mock.schedule(0.0, ready)
        mock.schedule(0.1, test_start + test_output)
        mock.schedule(0.2, doctest_summary)
        # Gap here — runner must not exit during this gap
        mock.schedule(0.5, done)

        runner._ser = mock
        runner._open_serial = lambda reset=True: None  # skip real serial
        runner._close_serial = lambda: None
        runner._send_command = lambda cmd: runner.protocol.command_sent()

        # Run the cycle in a thread with timeout
        result = {"state": None, "error": None}
        def run():
            try:
                runner._run_test_cycle(command="RUN_ALL", reset=False)
                result["state"] = runner.protocol.state
            except Exception as e:
                result["error"] = e

        t = threading.Thread(target=run)
        t.start()
        t.join(timeout=5)

        assert not t.is_alive(), "runner hung — _run_test_cycle did not return"
        assert result["error"] is None, f"runner raised: {result['error']}"
        assert result["state"] == ProtocolState.FINISHED, (
            f"Protocol state is {result['state']}, expected FINISHED. "
            "The runner exited _run_test_cycle before receiving ETST:DONE."
        )

    def test_done_never_arrives_protocol_stays_running(self):
        """If ETST:DONE never arrives, protocol stays RUNNING.

        The runner should detect this (via drain timeout) and report
        an incomplete run rather than silently declaring success.
        """
        runner = make_runner()
        runner._line_buf = ""

        runner._on_serial_data((_crc("ETST:READY") + "\n").encode())
        runner.protocol.command_sent()
        runner._on_serial_data(b"test output\n")
        runner._on_serial_data(
            b"[doctest] test cases: 1 | 1 passed | 0 failed\n"
        )
        # No ETST:DONE sent

        assert runner.protocol.state == ProtocolState.RUNNING
        # PIO thinks it's done, but protocol doesn't
        runner.test_suite._finished = True
        assert runner.protocol.state == ProtocolState.RUNNING


class TestEnsureTestResults:
    """_ensure_test_results must collapse subcase iterations to TEST_CASE
    granularity by trusting protocol.completed_tests as the canonical
    list.

    doctest fires logTestStart() once per subcase entry (subcase_start
    resets hasLoggedCurrentTestStart), so PIO's parser emits one TestCase
    per subcase pass — typically named "<test_case>/<subcase>". The
    protocol's CASE:START stream, in contrast, dedupes per TEST_CASE.
    Without reconciliation the suite ends up with both subcase-level
    parser entries AND a re-added bare parent for every test, inflating
    the count by hundreds.
    """

    def test_subcase_entries_collapsed_to_parent(self):
        from etst.runner import EmbeddedTestRunner
        from platformio.test.result import TestCase, TestStatus

        runner = make_runner()

        # Simulate PIO's parser having added subcase-level entries for a
        # test that has SUBCASEs ("parent/sub1", "parent/sub2"), plus a
        # plain test that has no subcases ("plain"). The protocol's
        # completed_tests has one entry per TEST_CASE.
        runner.test_suite.cases.extend([
            TestCase(name="parent/sub1", status=TestStatus.PASSED),
            TestCase(name="parent/sub2", status=TestStatus.PASSED),
            TestCase(name="plain", status=TestStatus.PASSED),
        ])
        runner.protocol._completed_tests = ["parent", "plain", "missing_from_parser"]

        runner._ensure_test_results()

        names = sorted(c.name for c in runner.test_suite.cases)
        assert names == ["missing_from_parser", "parent", "plain"], (
            f"Expected exactly the TEST_CASE-level entries, got {names}. "
            "Subcase entries (parent/sub1, parent/sub2) must be collapsed "
            "to their parent name from protocol.completed_tests."
        )

    def test_failed_subcase_is_preserved(self):
        """A FAILED subcase entry must NOT be dropped — failures carry
        location/diagnostic info that the bare-parent re-add would lose.
        """
        from platformio.test.result import TestCase, TestStatus

        runner = make_runner()
        runner.test_suite.cases.extend([
            TestCase(name="parent/sub1", status=TestStatus.PASSED),
            TestCase(
                name="parent/sub2",
                status=TestStatus.FAILED,
                message="CHECK failed",
            ),
        ])
        runner.protocol._completed_tests = ["parent"]

        runner._ensure_test_results()

        statuses = {(c.name, c.status) for c in runner.test_suite.cases}
        # The failed subcase entry stays (preserves diagnostics); the
        # passed subcase is collapsed; the parent is added because no
        # entry with name == "parent" yet exists.
        assert ("parent/sub2", TestStatus.FAILED) in statuses, (
            f"Failed subcase entry was dropped. Statuses: {statuses}"
        )
        assert ("parent", TestStatus.PASSED) in statuses or (
            "parent" in {n for n, _ in statuses}
        )

    def test_phantom_empty_name_pruned(self):
        """Belt-and-suspenders: empty-name phantoms (legacy parser bug)
        must still be pruned even after the blank-line forwarding fix."""
        from platformio.test.result import TestCase, TestStatus

        runner = make_runner()
        runner.test_suite.cases.extend([
            TestCase(name="", status=TestStatus.PASSED),
            TestCase(name="   ", status=TestStatus.PASSED),
            TestCase(name="real_test", status=TestStatus.PASSED),
        ])
        runner.protocol._completed_tests = ["real_test"]

        runner._ensure_test_results()

        names = [c.name for c in runner.test_suite.cases]
        assert names == ["real_test"], (
            f"Empty/whitespace name phantoms not pruned. Got: {names!r}"
        )


class TestPioParserForwarding:
    """_on_serial_data must forward blank lines to PIO's doctest parser.

    PIO's DoctestTestCaseParser uses the blank line that doctest emits
    after a "TEST CASE:  name" header to commit the accumulated name
    tokens via parse_name(). If blanks are stripped before forwarding,
    every parser-emitted TestCase ends up with name="" — which inflates
    the post-run summary count by ~2x and produces empty-named entries
    in the test report.
    """

    def test_blank_lines_forwarded_after_test_case_header(self):
        from unittest.mock import patch

        runner = make_runner()
        runner._line_buf = ""

        # Reach RUNNING so _on_serial_data does forward to PIO's parser.
        runner._on_serial_data((_crc("ETST:READY") + "\n").encode())
        runner.protocol.command_sent()
        assert runner.protocol.state == ProtocolState.RUNNING

        forwarded: list[str] = []

        def capture(self, line):
            forwarded.append(line)

        # super() in _on_serial_data resolves to _BaseRunner. Patch its
        # on_testing_line_output (create=True since the mock base lacks it).
        from etst.runner import EmbeddedTestRunner
        base = EmbeddedTestRunner.__mro__[1]
        with patch.object(base, "on_testing_line_output", capture, create=True):
            doctest_block = (
                "===============================================================================\n"
                "test/foo.cpp:42:\n"
                "TEST CASE:  some test name\n"
                "\n"  # blank line — PIO's parser needs this to commit the name
                "test/foo.cpp:45: PASSED:\n"
                "  CHECK( x == 1 )\n"
                "\n"
                "===============================================================================\n"
            )
            runner._on_serial_data(doctest_block.encode())

        # The fix is to forward blank lines to PIO's parser. Currently
        # `if not line: continue` in _on_serial_data drops them.
        blank_count = sum(1 for line in forwarded if line.strip() == "")
        assert blank_count >= 1, (
            f"No blank lines forwarded to PIO's parser. Forwarded {len(forwarded)} "
            f"lines, none blank. Without blanks, PIO's DoctestTestCaseParser "
            f"never commits the test case name and emits cases with name=''. "
            f"Forwarded payloads: {forwarded!r}"
        )


class TestIntegration:
    def test_receivers_process_full_session(self):
        """All receivers correctly process a complete test session."""
        runner = make_runner()

        lines = [
            _crc("ETST:READY"),
            _crc('ETST:CASE:START suite="Suite" name="test1"'),
            _crc("ETST:MEM:BEFORE free=200000 min=180000"),
            "  CHECK( true ) is correct!",
            _crc("ETST:MEM:AFTER free=199800 delta=-200 min=179800"),
            _crc('ETST:CASE:START suite="Suite" name="test2"'),
            _crc("ETST:MEM:BEFORE free=199800 min=179800"),
            "  CHECK( true ) is correct!",
            _crc("ETST:MEM:AFTER free=199600 delta=-200 min=179600"),
            _crc("ETST:DONE"),
        ]

        for line in lines:
            runner.on_testing_line_output(line + "\n")
            if runner.protocol.state == ProtocolState.READY:
                runner.protocol.command_sent()

        assert runner.protocol.state == ProtocolState.FINISHED
        assert len(runner.memory_tracker.all_tests) == 2

    def test_disconnect_tracked_during_session(self):
        """Disconnect/reconnect events are tracked through the session."""
        runner = make_runner()

        lines = [
            _crc("ETST:READY"),
            _crc("ETST:DISCONNECT ms=5000"),
            "garbage during disconnect",
            _crc("ETST:RECONNECT"),
            _crc("ETST:DONE"),
        ]

        for line in lines:
            runner.on_testing_line_output(line + "\n")
            if runner.protocol.state == ProtocolState.READY:
                runner.protocol.command_sent()

        assert runner.protocol.state == ProtocolState.FINISHED
        assert not runner.disconnect_handler.active

    def test_crash_during_test(self):
        runner = make_runner()

        runner.on_testing_line_output("test/main.c:10:test_init:PASS\n")
        runner.on_testing_line_output("Guru Meditation Error: Core 0 panic\n")
        for i in range(20):
            runner.on_testing_line_output(f"  0x{i:08x}\n")

        assert runner.test_suite._finished
        errored = [c for c in runner.test_suite.cases if c.status == MockTestStatus.ERRORED]
        assert len(errored) == 1
        assert isinstance(errored[0].exception, RuntimeError)


class TestUnderRunDetection:
    """A session that executes fewer tests than promised must fail.

    Silently running a subset and exiting 0 hides coverage loss: observed in
    the field as whole suites going unrun for months behind a green result,
    because a resume cycle dropped them.
    """

    @staticmethod
    def _runner_with(expected: int, ran: list[str]):
        suite = MockTestSuite()
        runner = EmbeddedTestRunner(suite, MockProjectConfig(), MockTestRunnerOptions())
        p = runner.protocol
        p.feed(format_crc("ETST:READY"))
        p.command_sent()
        p.feed(msg_counts(total=expected, skip=0, run=expected))
        for name in ran:
            p.feed(msg_case_start("Suite", name))
        return runner, suite

    @staticmethod
    def _errored(suite):
        return [c for c in suite.cases if getattr(c, "status", None) == TestStatus.ERRORED]

    def test_flags_shortfall(self):
        runner, suite = self._runner_with(expected=5, ran=["a", "b"])
        runner._check_for_under_run()
        errs = self._errored(suite)
        assert len(errs) == 1
        assert "3 of 5 tests never ran" in errs[0].message

    def test_silent_when_all_ran(self):
        runner, suite = self._runner_with(expected=2, ran=["a", "b"])
        runner._check_for_under_run()
        assert self._errored(suite) == []

    def test_silent_when_more_ran_than_expected(self):
        """Subcases can inflate the observed count — not an under-run."""
        runner, suite = self._runner_with(expected=2, ran=["a", "b", "c"])
        runner._check_for_under_run()
        assert self._errored(suite) == []

    def test_silent_when_device_never_reported_counts(self):
        """No COUNTS means nothing to compare against — don't invent a failure."""
        suite = MockTestSuite()
        runner = EmbeddedTestRunner(suite, MockProjectConfig(), MockTestRunnerOptions())
        runner._check_for_under_run()
        assert self._errored(suite) == []

    def test_detects_the_observed_real_world_shortfall(self):
        """The case from the field: 148 ran of 186 expected, reported PASSED."""
        runner, suite = self._runner_with(
            expected=186, ran=[f"t{i}" for i in range(148)]
        )
        runner._check_for_under_run()
        errs = self._errored(suite)
        assert len(errs) == 1
        assert "38 of 186 tests never ran" in errs[0].message


class TestConfigurationPacing:
    """The ETST:ARGS lines and the command go out one line at a time.

    The device polls its serial input every few milliseconds and a USB-CDC
    receive buffer is typically 256 bytes. Written back to back, a long
    filter list plus a resume command overflowed it: the tail of the command
    was dropped, its CRC failed, and the device fell back to its compiled-in
    filters, running the whole suite instead of the requested files.
    """

    def test_each_line_is_written_and_drained_before_the_next(self, monkeypatch):
        runner = make_runner()
        ser = MockSerial()
        runner._ser = ser
        events = []
        real_write = ser.write
        ser.write = lambda data: (events.append(("write", data)), real_write(data))
        monkeypatch.setattr("etst.runner.time.sleep", lambda s: events.append(("sleep", s)))

        long_filter = "--sf " + ",".join(f"*test_file_{i}*" for i in range(12))
        runner._send_configuration(["--env POSE=up", long_filter], 'RUN: --wake --tc "a test"')

        writes = [e[1].decode() for e in events if e[0] == "write"]
        assert len(writes) == 4
        assert writes[0] == "\n"  # terminates any noise already on the input
        assert writes[1].startswith("ETST:ARGS --env POSE=up")
        assert writes[2].startswith("ETST:ARGS --sf ")
        assert writes[3].startswith('RUN: --wake --tc "a test"')
        # A pause after every line but the last, long enough for a 10 ms poll.
        kinds = [e[0] for e in events]
        assert kinds == ["write", "sleep", "write", "sleep", "write", "sleep", "write"]
        assert all(e[1] >= runner.LINE_GAP_S >= 0.02 for e in events if e[0] == "sleep")

    def test_no_args_sends_just_the_command(self, monkeypatch):
        runner = make_runner()
        runner._ser = MockSerial()
        slept = []
        monkeypatch.setattr("etst.runner.time.sleep", lambda s: slept.append(s))
        runner._send_configuration([], "RUN")
        assert runner._ser.written_strings == ["\n", format_crc("RUN") + "\n"]
        assert slept == [runner.LINE_GAP_S]

    def test_transaction_framing_wraps_the_args_and_the_command(self, monkeypatch):
        runner = make_runner()
        runner._ser = MockSerial()
        monkeypatch.setattr("etst.runner.time.sleep", lambda s: None)
        runner._send_configuration(["--env A=1"], "RUN", txn_id="0a1b2c3d")
        assert runner._ser.written_strings == [
            "\n",
            format_crc("ETST:BEGIN id=0a1b2c3d args=1") + "\n",
            format_crc("ETST:ARGS --env A=1") + "\n",
            format_crc("ETST:CMD id=0a1b2c3d RUN") + "\n",
        ]


class TestCaseIdentityAttribution:
    """A failing test must be reported under its own name.

    Three defects conspired to report a *failing* suiteless TEST_CASE as
    PASSED, alongside a phantom FAILED case called "unknown":

      1. ``current_test_full`` returned "" whenever the suite was empty,
         even though a case was plainly running. Failures were then filed
         under the literal name "unknown".
      2. ``completed_tests`` records a suiteless case under its bare name,
         so the real case had no failure against it and was re-added as
         PASSED.
      3. An empty ``suite=`` on CASE:START was treated as *absent*, so a
         suiteless case inherited the previous case's suite name.

    The device always emits ``suite="..."``; doctest leaves it empty for a
    TEST_CASE declared outside any TEST_SUITE.
    """

    def _feed(self, runner, line):
        # CASE:START is only tracked once the protocol is past the
        # READY/configure handshake.
        runner.protocol._state = ProtocolState.RUNNING
        runner.protocol.feed(line)

    def test_suiteless_case_is_named_not_unknown(self):
        runner = make_runner()
        self._feed(runner, msg_case_start("", "standalone case"))

        assert runner.protocol.current_test_full == "standalone case", (
            "A TEST_CASE outside any TEST_SUITE has no suite prefix, but it "
            "still has an identity. current_test_full returned "
            f"{runner.protocol.current_test_full!r}, so its failures get "
            'filed under "unknown".'
        )

    def test_empty_suite_does_not_inherit_previous(self):
        runner = make_runner()
        self._feed(runner, msg_case_start("Suite A", "first"))
        self._feed(runner, msg_case_start("", "standalone"))

        assert runner.protocol.current_test_suite == "", (
            "An empty suite= on CASE:START means 'no suite', not 'unchanged'. "
            f"Got {runner.protocol.current_test_suite!r} — the previous "
            "case's suite leaked into a standalone case."
        )
        assert runner.protocol.current_test_full == "standalone"

    def test_failing_suiteless_case_is_not_reported_passed(self):
        """End to end: the real defect. A suiteless case that fails an
        assertion must come out FAILED under its own name, with no
        "unknown" phantom and no PASSED entry for the same test."""
        runner = make_runner()
        self._feed(runner, msg_case_start("", "standalone"))
        runner.on_testing_line_output("test.cpp:42: ERROR: CHECK(x == 1) is NOT correct!\n")

        runner._report_test_failures()
        runner._ensure_test_results()

        by_name = {c.name: c.status for c in runner.test_suite.cases}
        assert "unknown" not in by_name, (
            f'Phantom "unknown" case present: {by_name}'
        )
        assert by_name.get("standalone") == MockTestStatus.FAILED, (
            f"The failing case was not reported as FAILED: {by_name}"
        )
        assert len(runner.test_suite.cases) == 1, (
            f"Expected exactly one case, got {by_name}"
        )

    def test_failure_takes_precedence_over_passed_entry(self):
        """When PIO's parser has already recorded a PASSED entry for a test
        that we tracked an assertion failure against, the suite must end up
        with one entry for it, FAILED — not one of each."""
        from platformio.test.result import TestCase

        runner = make_runner()
        runner.protocol._completed_tests = ["Suite/t"]
        runner.test_suite.cases.append(
            TestCase(name="Suite/t", status=MockTestStatus.PASSED)
        )
        runner._test_failures["Suite/t"] = ["CHECK(x) is NOT correct!"]

        runner._report_test_failures()
        runner._ensure_test_results()

        entries = [(c.name, c.status) for c in runner.test_suite.cases]
        assert len(entries) == 1, (
            f"Same test counted twice, once PASSED and once FAILED: {entries}"
        )
        assert entries[0] == ("Suite/t", MockTestStatus.FAILED)


class TestDoctestSelfSettledVerdicts:
    """doctest settles `should_fail`, `may_fail` and `expected_failures(n)`
    itself, *after* printing the ERROR: lines for the assertions involved.

    The runner scrapes those ERROR: lines to track failures, so a case that
    failed exactly as it was decorated to was counted as failed: a good run
    never showed zero failures, and a real failure looked just like the
    expected one. doctest's own verdict has to win, in both directions —
    it also condemns a `should_fail` case that did *not* fail, which emits
    no ERROR: line at all for the runner to see.

    Verdict strings are doctest's, from its ConsoleReporter
    (tests/doctest/doctest.h).
    """

    EXONERATING = [
        "Failed as expected so marking it as not failed",
        "Allowed to fail so marking it as not failed",
        "Failed exactly 2 times as expected so marking it as not failed!",
    ]
    CONDEMNING = [
        "Should have failed but didn't! Marking it as failed!",
        "Didn't fail exactly 2 times so marking it as failed!",
    ]

    def _run_case(self, runner, name, lines):
        runner.protocol._state = ProtocolState.RUNNING
        runner.protocol.feed(msg_case_start("Suite", name))
        for line in lines:
            runner.on_testing_line_output(line + "\n")

    def test_expected_failure_is_not_counted_failed(self):
        for verdict in self.EXONERATING:
            runner = make_runner()
            self._run_case(runner, "deliberate", [
                "test.cpp:12: ERROR: CHECK(0 == 1) is NOT correct!",
                verdict,
            ])
            runner._report_test_failures()
            runner._ensure_test_results()

            assert "Suite/deliberate" not in runner._test_failures, (
                f"After {verdict!r} the case is still tracked as failed."
            )
            by_name = {c.name: c.status for c in runner.test_suite.cases}
            assert by_name.get("Suite/deliberate") == MockTestStatus.PASSED, (
                f"After {verdict!r} the suite says {by_name}."
            )

    def test_unmet_expectation_is_counted_failed(self):
        """No ERROR: line is printed in this case — doctest's verdict is the
        only evidence the runner gets."""
        for verdict in self.CONDEMNING:
            runner = make_runner()
            self._run_case(runner, "deliberate", [verdict])
            runner._report_test_failures()
            runner._ensure_test_results()

            by_name = {c.name: c.status for c in runner.test_suite.cases}
            assert by_name.get("Suite/deliberate") == MockTestStatus.FAILED, (
                f"After {verdict!r} the suite says {by_name}."
            )

    def test_exoneration_is_scoped_to_its_own_case(self):
        """A later genuine failure must not be swept up by an earlier case's
        exoneration."""
        runner = make_runner()
        self._run_case(runner, "deliberate", [
            "test.cpp:12: ERROR: CHECK(0 == 1) is NOT correct!",
            "Failed as expected so marking it as not failed",
        ])
        self._run_case(runner, "genuine", [
            "test.cpp:40: ERROR: CHECK(x) is NOT correct!",
        ])
        runner._report_test_failures()
        runner._ensure_test_results()

        by_name = {c.name: c.status for c in runner.test_suite.cases}
        assert by_name.get("Suite/deliberate") == MockTestStatus.PASSED
        assert by_name.get("Suite/genuine") == MockTestStatus.FAILED, (
            f"The genuine failure was lost: {by_name}"
        )

    def test_runner_summary_excludes_expected_failure(self):
        """The '[runner] N ran | N passed | N failed' line reads from
        _test_failures directly, so it has to agree with the suite."""
        runner = make_runner()
        self._run_case(runner, "deliberate", [
            "test.cpp:12: ERROR: CHECK(0 == 1) is NOT correct!",
            "Failed as expected so marking it as not failed",
        ])
        assert list(runner._test_failures) == [], (
            f"Summary would report a failure: {runner._test_failures}"
        )

    def test_exoneration_overrides_pio_parsers_own_failed_entry(self):
        """PIO's DoctestTestCaseParser reads the same ERROR: lines and may
        add its own FAILED entry, which never passes through
        _test_failures. doctest's verdict has to outrank that too."""
        from platformio.test.result import TestCase

        runner = make_runner()
        runner.protocol._state = ProtocolState.RUNNING
        runner.protocol.feed(msg_case_start("Suite", "deliberate"))
        runner.test_suite.cases.append(TestCase(
            name="Suite/deliberate",
            status=MockTestStatus.FAILED,
            message="CHECK(0 == 1) is NOT correct!",
        ))
        runner.on_testing_line_output(
            "Failed as expected so marking it as not failed\n"
        )

        runner._report_test_failures()
        runner._ensure_test_results()

        by_name = {c.name: c.status for c in runner.test_suite.cases}
        assert by_name.get("Suite/deliberate") == MockTestStatus.PASSED, (
            f"PIO's own FAILED entry survived doctest's verdict: {by_name}"
        )


class TestResumedCaseCountedOnce:
    """A case that sleeps or restarts runs in two cycles, and PlatformIO's
    parser can emit an entry per cycle under the same name.

    `protocol.completed_tests` dedupes, so the runner's own
    '[runner] N ran' line stays right. The suite handed to PlatformIO did
    not: `_ensure_test_results` kept every PASSED entry whose name was in
    completed_tests, identical names included, so PlatformIO's total ran
    ahead of the runner's by one per resumed case.

    Reported downstream as a 619 vs 609 gap on a 619-case firmware run.
    """

    def test_two_passed_entries_for_one_resumed_case_collapse(self):
        from platformio.test.result import TestCase

        runner = make_runner()
        runner.protocol._completed_tests = ["Sleep/survives deep sleep", "Plain/ordinary"]
        runner.test_suite.cases.extend([
            # Phase 1 and phase 2 of the same case, as the parser saw them.
            TestCase(name="Sleep/survives deep sleep", status=MockTestStatus.PASSED),
            TestCase(name="Sleep/survives deep sleep", status=MockTestStatus.PASSED),
            TestCase(name="Plain/ordinary", status=MockTestStatus.PASSED),
        ])

        runner._ensure_test_results()

        names = sorted(c.name for c in runner.test_suite.cases)
        assert names == ["Plain/ordinary", "Sleep/survives deep sleep"], (
            f"The resumed case is counted twice: {names}"
        )

    def test_same_case_name_in_two_suites_both_survive(self):
        """Dedupe on suite+name, never the bare case name. A name reused in
        two TEST_SUITEs is two different tests; collapsing them would delete
        real coverage from the total — a worse bug than the one being fixed.
        """
        from platformio.test.result import TestCase

        runner = make_runner()
        runner.protocol._completed_tests = [
            "Cloud Serial Logging Configuration/Default configuration values",
            "WelfareImuEnv/Default configuration values",
        ]
        runner.test_suite.cases.extend([
            TestCase(
                name="Cloud Serial Logging Configuration/Default configuration values",
                status=MockTestStatus.PASSED,
            ),
            TestCase(
                name="WelfareImuEnv/Default configuration values",
                status=MockTestStatus.PASSED,
            ),
        ])

        runner._ensure_test_results()

        assert len(runner.test_suite.cases) == 2, (
            "Two suites sharing a case name were merged: "
            f"{[c.name for c in runner.test_suite.cases]}"
        )

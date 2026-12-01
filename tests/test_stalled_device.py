"""A device that stops reading its input cannot hang the host.

Seen on ESP32-S3 hardware: a case aborted, and the chip wedged with its USB
port still enumerated, no longer draining what the host sent. The runner
caught the crash and sent its end-of-run command. The port's transmit buffer
filled, and the write -- or the flush after it, which waits in ``tcdrain()``
with no timeout of its own -- never returned. Every other wait in the runner
has a deadline, but none of them runs while a write is blocked, and the run
sat there for days.

Reads were bounded by the port's 1 s timeout; writes were not bounded at all.
These tests drive the real runner against a device double that stops reading.
"""

import os
import threading
import time
from unittest.mock import patch

import pytest
import serial

from device_double import IDLE_COMMANDS, DeviceDouble
from pio_mocks import MockProjectConfig, MockTestRunnerOptions, MockTestStatus, MockTestSuite

from etst import serial_port
from etst.runner import DeviceStoppedReading, EmbeddedTestRunner

COMMAND = 'RUN: --tc "a case that aborts"'

# A blocked write or flush "never" returns: long enough that a run still
# waiting on one when its test gives up has plainly hung.
BLOCKED_S = 120


class StalledDevice(DeviceDouble):
    """A device that stops taking input, as a wedged chip with its port up does.

    @p blocks says which call hangs once it has stalled: ``"write"`` (the
    transmit buffer is full) or ``"flush"`` (the bytes fit, but ``tcdrain()``
    waits for a device that never takes them).
    """

    def __init__(self, blocks: str, stall_at_start: bool = False):
        super().__init__(proto=2)
        self.blocks = blocks
        self.stalled = stall_at_start
        self.write_timeout = None  # as pyserial leaves it unless told otherwise

    def write(self, data: bytes) -> None:
        if self.stalled and self.blocks == "write":
            # pyserial waits in select() for the port to take the bytes:
            # forever with no write_timeout, else until the timeout.
            time.sleep(BLOCKED_S if self.write_timeout is None else self.write_timeout)
            raise serial.SerialTimeoutException("Write timeout")
        if self.stalled:
            return  # the bytes sit in the host's buffer; the device never reads them
        super().write(data)

    def flush(self) -> None:
        if self.stalled and self.blocks == "flush":
            time.sleep(BLOCKED_S)  # tcdrain(): no timeout at all

    def _run(self, command: str) -> None:
        if command in IDLE_COMMANDS:
            super()._run(command)
            return
        # The case aborts and the chip wedges: it prints its panic, then
        # never reads its input again.
        self.executions.append((command, list(self._args)))
        self._emit("ETST:COUNTS total=1 skip=0 run=1")
        self._emit('ETST:CASE:START suite="S" name="a case that aborts"')
        self._print("abort() was called at PC 0x420d559e on core 1")
        self._print("Backtrace: 0x4037d87d:0x3fcec140 0x4037d845:0x3fcec160")
        for i in range(24):
            self._print(f"core dump line {i}")
        self.stalled = True


def _runner_on(device):
    runner = EmbeddedTestRunner(MockTestSuite(), MockProjectConfig(), MockTestRunnerOptions())
    runner._args_lines = []
    runner._ser = device
    runner._open_serial = lambda reset=True: None
    runner._close_serial = lambda: None
    return runner


def _cycle_in_thread(runner, skip_post_test):
    """Run one test cycle on a daemon thread: one that hangs must not hold pytest."""
    outcome = {}

    def target():
        try:
            runner._run_test_cycle(command=COMMAND, reset=False, skip_post_test=skip_post_test)
            outcome["returned"] = True
        except Exception as exc:
            outcome["raised"] = exc

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, outcome


@pytest.mark.parametrize("blocks", ["write", "flush"])
def test_a_device_that_wedges_in_a_crash_does_not_hang_the_end_of_the_run(blocks):
    """The field case: a crash, then an end-of-run command nobody reads."""
    device = StalledDevice(blocks)
    runner = _runner_on(device)
    started = time.monotonic()

    t, outcome = _cycle_in_thread(runner, skip_post_test=False)
    # The crash's 10 s drain for ETST:DONE, then the end command gives up.
    t.join(40)

    assert not t.is_alive(), (
        f"the run was still blocked {time.monotonic() - started:.0f} s after "
        f"the device stopped reading (a blocked {blocks})")
    assert device.executions == [(COMMAND, [])]
    assert "raised" not in outcome, outcome  # the crash is the result; the lost end command is not


@pytest.mark.parametrize("blocks", ["write", "flush"])
def test_a_device_that_stops_reading_before_the_command_ends_the_cycle_with_an_error(blocks):
    """A command the device never takes is an error the run reports, not a wait."""
    device = StalledDevice(blocks, stall_at_start=True)
    runner = _runner_on(device)

    t, outcome = _cycle_in_thread(runner, skip_post_test=True)
    t.join(20)

    assert not t.is_alive(), f"the cycle was still blocked on a {blocks} after 20 s"
    assert isinstance(outcome.get("raised"), DeviceStoppedReading), outcome


def test_the_run_reports_a_device_that_stopped_reading_as_an_error():
    """The suite says why it stopped: not a serial error, not a deep sleep."""
    device = StalledDevice("flush", stall_at_start=True)
    runner = _runner_on(device)
    runner._args_lines = None  # stage_testing() builds its own
    runner.options.without_testing = False

    with patch.object(runner, "configure_orchestrated", return_value=True), \
         patch.dict(os.environ, {"ETST_ON_DONE": "none"}, clear=True):
        t = threading.Thread(target=runner.stage_testing, daemon=True)
        t.start()
        t.join(20)

    assert not t.is_alive(), "the run was still blocked after 20 s"
    errored = [c.name for c in runner.test_suite.cases if c.status == MockTestStatus.ERRORED]
    assert "device_stopped_reading" in errored, errored


def test_open_serial_bounds_its_writes(monkeypatch):
    """The port itself gives a write a deadline, not just the runner's helper."""

    class FakePort:
        write_timeout = None

        def open(self):
            pass

        def reset_input_buffer(self):
            pass

    port = FakePort()
    monkeypatch.setattr(serial_port.pyserial, "serial_for_url", lambda *a, **k: port)

    assert serial_port.open_serial("/dev/fake") is port
    assert port.write_timeout is not None and port.write_timeout > 0

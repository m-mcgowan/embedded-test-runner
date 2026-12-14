"""The device's no-runner warning must not fire during a healthy resume.

These two constants live in different languages and found each other the
expensive way. After a software reset the USB port can stay up, so the host
spends ``PORT_DROP_WINDOW_S`` deciding the device never slept, while the
rebooted device is already counting unanswered ``ETST:READY`` lines toward its
own warning. Both were 10 seconds, separated only by however long the board
took to boot, and on hardware the warning duly fired on a healthy run — the
false positive the grace period exists to prevent.

Nothing in either language can see the other's number, so this test is the
only place the relationship is written down. It reads the C++ default out of
the header rather than restating it, so changing either side alone fails here
instead of on someone's board.
"""

import re
from pathlib import Path

from etst.runner import EmbeddedTestRunner

HEADER = (Path(__file__).resolve().parent.parent
          / "include" / "etst" / "doctest" / "no_runner_warning.h")

# The host's wait must fit several times over inside the device's patience.
# Boot time alone is not a margin; it is whatever the board happens to take.
REQUIRED_MARGIN = 3


def _device_grace_ms():
    match = re.search(r"grace_ms\s*=\s*(\d+)", HEADER.read_text())
    assert match, f"could not find grace_ms in {HEADER}"
    return int(match.group(1))


def test_the_device_waits_several_times_the_host_s_port_drop_window():
    grace_ms = _device_grace_ms()
    window_ms = EmbeddedTestRunner.PORT_DROP_WINDOW_S * 1000

    assert grace_ms >= window_ms * REQUIRED_MARGIN, (
        f"the device warns after {grace_ms}ms but the host can legitimately "
        f"take {window_ms}ms before sending a resume. With only "
        f"{grace_ms / window_ms:.1f}x margin the warning can fire on a healthy "
        f"run, which is how it behaved when both were {window_ms}ms."
    )


def test_the_host_window_is_still_the_longest_wait_before_a_resume():
    # If a longer pre-command wait is ever added, the margin above is measured
    # against the wrong number and this test should start failing.
    assert EmbeddedTestRunner.PORT_DROP_WINDOW_S == 10

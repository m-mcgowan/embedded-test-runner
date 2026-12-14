"""The runner on a platform with no device attached.

A native environment has no board and no serial port. Two things went wrong
there, found by building a minimal native PlatformIO project against this
library:

  * ``configure_orchestrated()`` returned True unconditionally, so the runner
    took the orchestrated path, asked the environment for its board to resolve
    a serial port, and died with ``KeyError: 'board'``.
  * In line-callback mode the override of ``on_testing_line_output()`` never
    forwarded to the base runner, although its own docstring says PlatformIO
    "handles echoing + result parsing". Nothing was echoed, so a native run
    printed no test output at all.

Not covered here, because it is not ours: PlatformIO reports a native doctest
run as ``SKIPPED`` with "0 test cases" even though doctest prints its passes.
PlatformIO's own DoctestTestRunner does the same on the same project with this
library absent, so that summary is upstream behaviour.
"""

from pio_mocks import MockProjectConfig, MockTestRunnerOptions, MockTestSuite

from etst.runner import EmbeddedTestRunner


class _NativePlatform:
    """A platform with nothing attached, as `platform = native` presents."""

    def is_embedded(self):
        return False


def _runner(embedded):
    runner = EmbeddedTestRunner(MockTestSuite(), MockProjectConfig(),
                                MockTestRunnerOptions())
    if not embedded:
        runner.platform = _NativePlatform()
    return runner


def test_a_platform_with_no_device_is_not_orchestrated():
    # Orchestration means owning a serial port. There isn't one, and asking
    # for the board to find it is what raised KeyError: 'board'.
    assert _runner(embedded=False).configure_orchestrated() is False


def test_an_embedded_platform_is_still_orchestrated():
    assert _runner(embedded=True).configure_orchestrated() is True


def test_line_callback_mode_forwards_output_to_platformio():
    """Without this the native run prints nothing at all."""
    runner = _runner(embedded=False)
    forwarded = []

    # Stand in for the base runner's handler, which echoes and parses.
    import etst.runner as runner_mod
    base = runner_mod._BaseRunner

    original = getattr(base, "on_testing_line_output", None)
    base.on_testing_line_output = lambda self, line: forwarded.append(line)
    try:
        runner.on_testing_line_output("[doctest] test cases: 3 | 3 passed")
    finally:
        if original is not None:
            base.on_testing_line_output = original
        else:
            del base.on_testing_line_output

    assert forwarded == ["[doctest] test cases: 3 | 3 passed"], (
        "the line must reach the base runner, which is what echoes it and "
        f"parses results; got {forwarded}"
    )

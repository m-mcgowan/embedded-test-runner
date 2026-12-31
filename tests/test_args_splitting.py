"""A filter too long for one protocol line is split, never truncated.

Reported from hardware: a focus run with 19 suite patterns produced a 330-byte
``ETST:ARGS --ts ...`` line. The device reads at most ``MAX_LINE_LEN`` (256)
bytes per line, so it saw a truncated line, failed its CRC
(``CRC fail (284 bytes)``) and answered ``ETST:NAK reason=crc``. The host
resent the same over-long line five times and ended the run ERRORED with zero
cases, about seven minutes after it could have known.

The host already detected the problem before sending a byte and only printed a
warning. These tests pin the two things that must be true instead: a long
filter is split at pattern boundaries so every line fits, and a payload that
cannot be split fails immediately rather than being sent in hope.

Splitting is only safe because the device coalesces repeated filter flags
(``include/etst/doctest/filter_flags.h``). doctest itself takes the LAST
``--ts`` and discards the rest, so an uncoalesced split would silently narrow
the run.
"""

import pytest

from etst.runner import split_args_payload, ArgsLineTooLong, MalformedFilter
from etst.protocol import format_crc


# The exact filter from the field report: 18 patterns, which frames to a
# 334-byte line against a 256-byte limit.
FIELD_SUITES = (
    "*IMU*Subsystem*Factory*,NullIMUSubsystem,*IMU*Guard*Elimination*,"
    "BoardDetection*,BoardSleepPorts,SleepBasic,SleepDevice,I2cSleepState,"
    "PowerSubsystem,BatteryMonitorService,CalibratedVoltageReading,"
    "NotecardVoltageSource,*USB*PHY*,*USB*wake*cycles*,GpsPowerLifecycle,"
    "RfidReadState,OrientationAwake,*Live*mode*ATTN*pin*"
)
BUDGET = 256


def _framed_len(payload):
    """Length of the wire line the device will read, including its newline."""
    return len(format_crc(f"ETST:ARGS {payload}")) + 1


def _device_tokenize(body):
    """Tokenize the way the device does, and pair each flag with its value.

    Mirrors ``tokenize_args`` in include/etst/doctest/runner.h: split on
    spaces, but take a quoted run verbatim up to its matching quote. The
    device folds every accumulated ETST:ARGS payload into one body before
    this runs, which is what turns a split-through-the-quotes filter into a
    single token that eats the following flag.
    """
    args = []
    i = 0
    while i < len(body):
        while i < len(body) and body[i] == " ":
            i += 1
        if i >= len(body):
            break
        if body[i] in "\"'":
            quote = body[i]
            i += 1
            start = i
            while i < len(body) and body[i] != quote:
                i += 1
            arg = body[start:i]
            if i < len(body):
                i += 1
        else:
            start = i
            while i < len(body) and body[i] != " ":
                i += 1
            arg = body[start:i]
        if arg:
            args.append(arg)
    return list(zip(args[::2], args[1::2]))


def test_a_payload_that_already_fits_is_returned_unchanged():
    assert split_args_payload("--env BENCH_POSE=right_side", BUDGET) == [
        "--env BENCH_POSE=right_side"
    ]


def test_the_field_filter_is_split_into_lines_that_each_fit():
    # Guard the fixture: if this ever fits on its own, the test below stops
    # exercising the split and silently proves nothing.
    assert _framed_len(f"--ts {FIELD_SUITES}") > BUDGET

    parts = split_args_payload(f"--ts {FIELD_SUITES}", BUDGET)
    assert len(parts) > 1, "a 330-byte payload must be split"
    for payload in parts:
        assert _framed_len(payload) <= BUDGET, (
            f"{_framed_len(payload)} bytes still exceeds {BUDGET}: {payload}"
        )


def test_splitting_preserves_every_pattern_in_order():
    parts = split_args_payload(f"--ts {FIELD_SUITES}", BUDGET)
    recovered = []
    for payload in parts:
        flag, _, values = payload.partition(" ")
        assert flag == "--ts"
        recovered.extend(values.split(","))
    assert recovered == FIELD_SUITES.split(",")
    assert len(recovered) == 18


def test_a_payload_with_no_split_points_fails_immediately():
    # A single --env value longer than a line can never be split.
    with pytest.raises(ArgsLineTooLong) as excinfo:
        split_args_payload("--env HUGE=" + ("x" * 400), BUDGET)
    message = str(excinfo.value)
    assert "256" in message, message


def test_one_pattern_longer_than_a_line_fails_rather_than_truncating():
    with pytest.raises(ArgsLineTooLong):
        split_args_payload("--ts " + ("a" * 400) + ",short", BUDGET)


class TestSplittingIsGatedOnDeviceSupport:
    """Never split for a device that cannot put the pieces back together.

    Splitting relies on the device coalescing repeated filter flags. doctest
    keeps only the LAST ``--ts``, so a device without that step would run a
    narrower set than asked for and report success — and the host would have
    turned a loud CRC failure into a silent wrong answer. That is a worse
    trade, so the host only splits for a device that announces it can cope.
    """

    def test_a_device_without_coalescing_is_not_sent_a_split_filter(self):
        from etst.runner import split_args_payload_for_device

        with pytest.raises(ArgsLineTooLong) as excinfo:
            split_args_payload_for_device(
                f"--ts {FIELD_SUITES}", BUDGET, device_proto=2
            )
        message = str(excinfo.value)
        assert "proto" in message.lower() or "device" in message.lower(), message

    def test_a_device_with_coalescing_gets_the_split(self):
        from etst.runner import split_args_payload_for_device

        parts = split_args_payload_for_device(
            f"--ts {FIELD_SUITES}", BUDGET, device_proto=3
        )
        assert len(parts) > 1
        for payload in parts:
            assert _framed_len(payload) <= BUDGET

    def test_a_payload_that_fits_is_unaffected_by_device_version(self):
        from etst.runner import split_args_payload_for_device

        for proto in (1, 2, 3):
            assert split_args_payload_for_device(
                "--env A=b", BUDGET, device_proto=proto
            ) == ["--env A=b"]


class TestQuotedValuesSurviveTheSplit:
    """A quoted pattern list must stay quoted in every part.

    Reported from hardware against v0.4.5: five exact ``--tc`` names framed
    to more than one line, and the host sent

        ETST:ARGS --tc "name 1,name 2,name 3,name 4
        ETST:ARGS --tc name 5"

    The run then reported "3 to run" and the cases at the cut never ran, with
    nothing saying so. The device accumulates ARGS payloads and folds them
    into one body before ``tokenize_args`` sees it, so those two lines join
    into a single quoted token that swallows the second ``--tc`` and glues
    the last two names onto the fourth: 5 names in, 3 matched, no error.

    Each line is well-framed and its CRC is computed after the split, so
    nothing downstream can notice. The quotes have to be put back per part.
    """

    # Names long enough to force a split, and containing spaces so that the
    # quoting is load-bearing rather than decorative.
    EXACT_NAMES = [
        f"Suite one: a really quite long test case name number {i} here"
        for i in range(1, 6)
    ]
    QUOTED = '--tc "' + ",".join(EXACT_NAMES) + '"'

    def test_the_fixture_actually_needs_splitting(self):
        # Without this the tests below pass by never splitting at all.
        assert _framed_len(self.QUOTED) > BUDGET

    def test_every_part_carries_its_own_balanced_quotes(self):
        parts = split_args_payload(self.QUOTED, BUDGET)
        assert len(parts) > 1
        for payload in parts:
            flag, _, values = payload.partition(" ")
            assert flag == "--tc"
            assert values.startswith('"') and values.endswith('"'), (
                f"part is not self-contained: {payload}"
            )
            assert values.count('"') == 2, (
                f"part has stray quotes: {payload}"
            )

    def test_every_requested_name_survives_the_device_tokenizer(self):
        # Stripping quotes part-by-part would pass even with the bug, because
        # it never reproduces the join. The device folds the ARGS payloads
        # into one body and tokenizes that, so the test has to do the same.
        parts = split_args_payload(self.QUOTED, BUDGET)
        recovered = []
        for flag, value in _device_tokenize(" ".join(parts)):
            assert flag == "--tc", f"a flag was swallowed by a quote: {flag}"
            recovered.extend(value.split(","))
        assert recovered == self.EXACT_NAMES

    def test_the_quotes_are_counted_against_the_budget(self):
        # Re-adding a quote pair per part must not push a part over the line.
        for payload in split_args_payload(self.QUOTED, BUDGET):
            assert _framed_len(payload) <= BUDGET, (
                f"{_framed_len(payload)} bytes exceeds {BUDGET}: {payload}"
            )

    def test_an_unquoted_list_is_still_split_unquoted(self):
        # The field report that motivated splitting sent no quotes; adding
        # them here would change what the device matches on.
        parts = split_args_payload(f"--ts {FIELD_SUITES}", BUDGET)
        for payload in parts:
            assert '"' not in payload, payload

    def test_a_single_quoted_pattern_too_long_still_fails_loudly(self):
        with pytest.raises(ArgsLineTooLong):
            split_args_payload('--tc "' + ("a" * 400) + ',short"', BUDGET)

    def test_single_quotes_are_handled_the_same_way(self):
        # tokenize_args accepts either quote character.
        payload = "--tc '" + ",".join(self.EXACT_NAMES) + "'"
        parts = split_args_payload(payload, BUDGET)
        assert len(parts) > 1
        recovered = []
        for part in parts:
            _, _, values = part.partition(" ")
            assert values.startswith("'") and values.endswith("'"), part
            recovered.extend(values.strip("'").split(","))
        assert recovered == self.EXACT_NAMES


class TestPayloadsCarryingSeveralFlags:
    """A payload is not one flag and one value.

    ``_build_args_and_run`` joins every filter part into a single ARGS line,
    so a run with a case filter and a suite exclusion arrives as

        --tc "a,b,c" --tse *DeepSleep*,*Restart*

    Splitting on the first space treats everything after ``--tc`` as its
    value, cuts through the later flag, and leaves ``--tse`` inside a quoted
    token where the device reads it as part of a test-case name. The
    exclusion is then silently not applied -- on a suite that excludes a
    sleep or restart test, that interrupts the run rather than merely
    widening it.
    """

    NAMES = ",".join(
        f"Suite one: a really quite long case name number {i} here"
        for i in range(1, 6)
    )
    MULTI = f'--tc "{NAMES}" --tse *DeepSleep*,*Restart*'

    def test_the_fixture_actually_needs_splitting(self):
        assert _framed_len(self.MULTI) > BUDGET

    def test_no_flag_is_swallowed_into_another_flags_value(self):
        parts = split_args_payload(self.MULTI, BUDGET)
        flags = [flag for part in parts for flag, _ in _device_tokenize(part)]
        assert set(flags) == {"--tc", "--tse"}, flags

    def test_every_value_reaches_the_device_under_its_own_flag(self):
        parts = split_args_payload(self.MULTI, BUDGET)
        collected = {}
        for part in parts:
            for flag, value in _device_tokenize(part):
                collected.setdefault(flag, []).extend(value.split(","))
        assert collected["--tc"] == self.NAMES.split(",")
        assert collected["--tse"] == ["*DeepSleep*", "*Restart*"]

    def test_every_line_fits_the_budget(self):
        for part in split_args_payload(self.MULTI, BUDGET):
            assert _framed_len(part) <= BUDGET, part

    def test_a_bare_flag_keeps_its_place_and_gains_no_value(self):
        # --no-skip takes no value; pairing must not eat the flag after it.
        payload = f'--no-skip --tc "{self.NAMES}" --tse *Restart*'
        parts = split_args_payload(payload, BUDGET)
        tokens = [t for part in parts for t in part.split()]
        assert "--no-skip" in tokens
        for part in parts:
            for flag, value in _device_tokenize(part):
                assert flag != "--no-skip" or value != "--tc", part


class TestUnbalancedQuotesAreRefused:
    """An unclosed quote is a malformed filter, not something to split.

    The device closes an unterminated quote at the end of the line it is
    tokenizing, so a malformed filter runs a different set of tests and
    reports success. Nothing downstream can tell. Refusing to send is what
    keeps the mistake visible, and matches how an unsplittable payload is
    already handled.
    """

    def test_an_unclosed_quote_is_refused_rather_than_split(self):
        payload = '--tc "' + ",".join(f"a long case name number {i}" for i in range(40))
        assert _framed_len(payload) > BUDGET
        with pytest.raises(MalformedFilter):
            split_args_payload(payload, BUDGET)

    def test_the_refusal_says_what_is_wrong(self):
        payload = '--tc "' + ",".join(f"a long case name number {i}" for i in range(40))
        with pytest.raises(MalformedFilter) as excinfo:
            split_args_payload(payload, BUDGET)
        assert "closed" in str(excinfo.value).lower(), str(excinfo.value)

    def test_a_balanced_payload_is_not_refused(self):
        names = ",".join(f"a long case name number {i}" for i in range(40))
        parts = split_args_payload(f'--tc "{names}"', BUDGET)
        assert len(parts) > 1

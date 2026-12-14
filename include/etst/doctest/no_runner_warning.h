#pragma once

/**
 * @file no_runner_warning.h
 * @brief Say so when no host runner ever answers the device's READY.
 *
 * A project's PlatformIO shim selects this library's runner. A shim that
 * imports it inside a `try` and falls back on ImportError binds PlatformIO's
 * own `DoctestTestRunner`, which speaks none of this protocol — and it does so
 * in silence. The device then announces `ETST:READY` to something that will
 * never reply.
 *
 * What follows depends on the project's `config.ready_timeout_ms`:
 *
 *   - `0`, the default — the device waits forever. Reproduced on ESP32-S3
 *     hardware: `ETST:READY proto=3` once a second indefinitely, with
 *     PlatformIO printing "Testing..." and never returning. Nothing anywhere
 *     reports a problem, because every component is behaving correctly in
 *     isolation; the run simply stops.
 *   - non-zero — the device gives up, runs its compiled-in filters, and the
 *     under-run check reports the shortfall. Diagnosed, but as a count rather
 *     than a cause.
 *
 * So one warning after a grace period, naming what is usually wrong. It
 * changes no behaviour: the device carries on waiting exactly as before.
 *
 * The grace period is the part that matters. A host answers on the first or
 * second READY, so the warning must be impossible to provoke on a healthy run
 * — a diagnostic that cries wolf is worse than no diagnostic, because people
 * learn to scroll past it.
 *
 * This is deliberately NOT used by the idle loop's wait. A device that has
 * finished its tests and is waiting for more commands (`ETST_ON_DONE=wait`) is
 * waiting forever on purpose, and warning there would be exactly the false
 * positive this grace period exists to prevent.
 *
 * Dependency-free like `resume.h`, `command_args.h`, `command_kind.h` and
 * `filter_flags.h`: no Arduino.h, no Serial, no millis(), so the caller
 * supplies elapsed time and the native harness tests this logic directly.
 */

#include <cstdint>

namespace etst {
namespace doctest {

/// @brief Fires once when a handshake has gone unanswered for too long.
struct NoRunnerWarning {
    /// How long an unanswered wait runs before it is worth mentioning.
    ///
    /// Comfortably longer than any wait a healthy host can impose before its
    /// first command. The binding one is the runner's port-drop window
    /// (`EmbeddedTestRunner.PORT_DROP_WINDOW_S`, 10s): after a software reset
    /// the USB port can stay up, so the host spends that window deciding the
    /// device never slept while the rebooted device is already counting
    /// unanswered READYs here. Both were 10s once, separated only by boot
    /// time, and the warning fired on a healthy run on hardware — exactly the
    /// false positive this grace period exists to prevent. A longer wait costs
    /// nothing: the case this warns about is a run that will never proceed at
    /// all, so arriving 20s later changes nothing about it.
    ///
    /// `tests/test_warning_margin.py` holds the two numbers apart; neither
    /// language can see the other's.
    uint32_t grace_ms = 30000;
    /// Whether this wait has already said its piece.
    bool warned = false;

    /// @brief Report elapsed wait time; true exactly once, when it is time to
    ///        warn. Keeps returning false afterwards for this wait.
    bool tick(uint32_t waited_ms) {
        if (warned) return false;
        if (waited_ms < grace_ms) return false;
        warned = true;
        return true;
    }

    /// @brief Re-arm for a new handshake. Each wait is its own question.
    void reset() { warned = false; }
};

}  // namespace doctest
}  // namespace etst

#!/usr/bin/env bash
set -euo pipefail

# Run at low priority so CI doesn't starve interactive work.
renice -n 10 $$ >/dev/null 2>&1 || true

ROOT="$(cd "$(dirname "$0")" && pwd)"

# ── Usage ───────────────────────────────────────────────────────────────────
#   ./ci.sh                  Quick check: host pytest + native C++ (default).
#                            This is exactly what GitHub runs.
#   ./ci.sh --full           Quick, then the hardware tiers — the integration
#                            suite and the acceptance suite. Both self-skip
#                            when no board is named, so this is safe headless.
#   ./ci.sh --hil            Hardware integration suite only (~70s).
#   ./ci.sh --acceptance     Raw-protocol acceptance suite only (~30 min).
#   ./ci.sh --host           Host pytest only.
#   ./ci.sh --native         Native C++ internals tests only.
#
#   PIO_LABGRID_DEVICE='<usb-device name>' ./ci.sh --full
#
# ── ci.sh is the source of truth ───────────────────────────────────────────
# Every check that runs in GitHub Actions must also be reachable via a single
# invocation of this script. The workflow (.github/workflows/ci.yml) is a thin
# orchestrator: each job installs its prerequisites (Python, the doctest
# header) and then calls ci.sh — it never duplicates test logic in yaml. When
# you add a check to GitHub, add the stage here first and wire the workflow to
# call it. A gap between local and remote CI is a bug.
#
# ── Why hardware cannot leak onto GitHub ───────────────────────────────────
# The hardware tiers run only when $PIO_LABGRID_DEVICE names a board. A GitHub
# runner has no board and never sets it, so `./ci.sh --full` there is
# identical to the quick tier. The guard is structural, not a convention:
# nothing in the default tier touches a device.
#
# This matters beyond tidiness. A restarting case added to the integration
# firmware in 748ec38 broke tests/acceptance/test_filtering.py for months, and
# nothing caught it: the acceptance tests skip without --port, GitHub has no
# device, and no local command ran them either. That last gap is what this
# script closes.

# Any board this script locked, so an interrupt does not leave it held.
# A lock left behind under a PID that has exited is reclaimable by any other
# session, which is a quiet way for two sessions to end up on one board.
_CI_LOCKED_DEVICE=""
release_device() {
    if [ -n "$_CI_LOCKED_DEVICE" ]; then
        usb-device checkin "$_CI_LOCKED_DEVICE" >/dev/null 2>&1 || true
        _CI_LOCKED_DEVICE=""
    fi
}
trap release_device EXIT INT TERM

_ci_stage_start=0
ci_stage() {
    local now
    now=$(date +%s)
    if [ "$_ci_stage_start" -gt 0 ]; then
        printf "  (%ds)\n" $(( now - _ci_stage_start ))
    fi
    echo
    echo "=== $1 ==="
    _ci_stage_start=$now
}

# ── Host: the Python suite ─────────────────────────────────────────────────
# No --ignore flags, deliberately. The acceptance tests skip themselves
# without a --port, and tests/test_suite_hygiene.py fails if a plain run ever
# stops collecting cleanly. Ignoring directories is what let two collection
# bugs sit unnoticed.
run_host() {
    ci_stage "Host test suite (pytest)"
    python -m pytest "$ROOT/tests/" -v
}

# ── Native C++: the dependency-free headers ────────────────────────────────
# -I../include is what makes this test the real headers rather than a copy.
run_native() {
    ci_stage "Native C++ internals tests"

    if [ ! -f "$ROOT/tests/doctest/doctest.h" ]; then
        echo "  Fetching doctest header..."
        mkdir -p "$ROOT/tests/doctest"
        curl -sL https://raw.githubusercontent.com/doctest/doctest/v2.4.11/doctest/doctest.h \
            -o "$ROOT/tests/doctest/doctest.h"
    fi

    g++ -std=c++17 \
        -I"$ROOT/tests/doctest" -I"$ROOT/include" \
        "$ROOT/tests/test_doctest_internals.cpp" \
        -o "$ROOT/tests/test_doctest_internals"
    "$ROOT/tests/test_doctest_internals" -s
}

# ── Hardware: is a board named, and can we reach it? ───────────────────────
# Returns 1 (with an explanation, not an error) when the hardware tiers
# should be skipped.
hardware_available() {
    if [ -z "${PIO_LABGRID_DEVICE:-}" ]; then
        echo "  PIO_LABGRID_DEVICE not set — skipping."
        echo "  To run on hardware:"
        echo "    PIO_LABGRID_DEVICE='MPCB 1.9 Development' $0 ${1:---full}"
        return 1
    fi
    if ! command -v usb-device >/dev/null 2>&1; then
        echo "  usb-device not on PATH — skipping."
        return 1
    fi
    if ! command -v piotest >/dev/null 2>&1; then
        echo "  piotest not on PATH — skipping."
        return 1
    fi
    return 0
}

# ── Hardware tier 1: the integration suite (~70s) ──────────────────────────
# Builds and uploads the integration firmware, then runs it through the real
# runner — the full orchestration, including the sleep and restart cycles no
# host test can reach.
#
# Go through piotest rather than `pio test` directly. A bare `pio test` does
# not work here: this project's tests/integration/platformio.ini has no
# pio-labgrid integration, so nothing resolves a port and the upload dies
# with "Could not configure port: (6, 'Device not configured')". piotest
# resolves two separate ports (the bootloader one to upload to, the normal
# one to talk to), takes the device lock, and exports ETST_ENV_* from the
# board's bench_ fields — which these tests read, so this is about
# correctness and not only convenience.
run_hil() {
    ci_stage "Hardware integration suite"
    hardware_available --hil || return 0

    echo "  Running on '$PIO_LABGRID_DEVICE'..."
    piotest -d "$ROOT/tests/integration" -e esp32s3 -v "$PIO_LABGRID_DEVICE"
}

# ── Hardware tier 2: the acceptance suite (~30 min) ────────────────────────
# Talks raw protocol straight down the serial port, with none of the runner's
# orchestration. It assumes the integration firmware is already on the board,
# which run_hil leaves there — so --full runs them in that order. Run
# --acceptance on its own only after a --hil, or the device answers as
# whatever firmware it happens to be carrying.
#
# Unlike run_hil there is no pio-labgrid in the loop to take the lock, so this
# takes one itself for the duration and releases it on any exit. The lock is
# held under $$, this script's own live PID: a lock left under a dead PID is
# reclaimable by any other session, which is a quiet way to lose a board
# mid-run.
run_acceptance() {
    ci_stage "Hardware acceptance suite (raw protocol)"
    hardware_available --acceptance || return 0

    local port
    if ! port="$(usb-device port "$PIO_LABGRID_DEVICE" 2>/dev/null)" || [ -z "$port" ]; then
        echo "  Could not resolve a port for '$PIO_LABGRID_DEVICE' — skipping."
        return 0
    fi

    if ! usb-device checkout "$PIO_LABGRID_DEVICE" --pid $$ \
            --purpose "[ci.sh] acceptance" >/dev/null 2>&1; then
        echo "  '$PIO_LABGRID_DEVICE' is locked by another session — skipping."
        echo "  This is a skip, not a failure: the board is in use elsewhere."
        return 0
    fi
    _CI_LOCKED_DEVICE="$PIO_LABGRID_DEVICE"

    echo "  Running against $port (this takes ~30 minutes)..."
    local rc=0
    python -m pytest "$ROOT/tests/acceptance" --port "$port" -v || rc=$?
    release_device
    return $rc
}

run_quick() {
    run_host
    run_native
}

run_full() {
    run_quick
    run_hil
    run_acceptance
}

# Log every run.
CI_LOG="$ROOT/ci.log"
run_and_log() {
    "$@" 2>&1 | tee "$CI_LOG"
    local rc=${PIPESTATUS[0]}
    echo "Log saved to $CI_LOG"
    return $rc
}

case "${1:-}" in
    --full)       run_and_log run_full ;;
    --hil)        run_and_log run_hil ;;
    --acceptance) run_and_log run_acceptance ;;
    --host)       run_and_log run_host ;;
    --native)     run_and_log run_native ;;
    -h|--help)    sed -n '9,20p' "$0" ;;
    *)            run_and_log run_quick ;;
esac

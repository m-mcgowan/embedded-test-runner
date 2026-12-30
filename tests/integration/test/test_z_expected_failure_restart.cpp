/**
 * @file test_z_expected_failure_restart.cpp
 * @brief A deliberate failure on the far side of a restart.
 *
 * This is the one thing reading the code cannot settle. The runner applies
 * doctest's "marking it as not failed" verdict to whichever case the last
 * ETST:CASE:START named, which is correct only if no CASE:START can land
 * between the ERROR: line and the verdict. Nothing emits one at case end, so
 * on a straight run the two are adjacent.
 *
 * A restart mid-case is the exception worth checking: the case is torn in
 * half, the device reboots, and the host resumes it with a fresh CASE:START.
 * The failing assertion and the verdict both belong to the second half, so
 * they should still be adjacent — but "should" is why this runs on hardware.
 * The report that prompted the fix came from a case shaped exactly like this.
 *
 * Expected: the assertion fails, doctest clears the case, the run reports no
 * failures.
 */

#include <doctest.h>
#include <Arduino.h>
#include <esp_system.h>
#include <etst/test_runner.h>

TEST_SUITE("ExpectedFailureRestart") {

TEST_CASE("a should_fail case that fails after a restart counts as passed"
          * doctest::should_fail() * doctest::timeout(45)) {
    if (etst::is_test_wake()) {
        Serial.println("ExpectedFailureRestart: Phase 2 — failing on purpose");
        CHECK(1 == 2);
    } else {
        Serial.println("ExpectedFailureRestart: Phase 1 — restarting");
        etst::signal_restart();
        Serial.flush();
        delay(100);

        esp_restart();
        // never reached
    }
}

TEST_CASE("runs after the restarting expected failure" * doctest::timeout(10)) {
    // Same guard as test_z_restart.cpp: if the resume went wrong, or the
    // exoneration leaked past its own case, this is where it shows.
    Serial.println("ExpectedFailureRestart: ordinary case after the restart");
    CHECK(true);
}

}

/**
 * @file test_expected_failure.cpp
 * @brief Cases doctest settles itself: should_fail, may_fail, expected_failures.
 *
 * doctest prints the ERROR: line for a failing assertion *before* it decides
 * whether the case was allowed to fail, then says which way it went. The
 * runner scrapes those ERROR: lines to track failures, so until this was
 * fixed a case that failed exactly as it was decorated to was counted as
 * failed: doctest ended with "Status: SUCCESS!" while the runner reported one
 * failure and exited 1.
 *
 * Every case here is expected to *fail its assertion* and *pass its case*. If
 * the run reports any failure at all, the verdict handling has regressed.
 *
 * Not covered here, deliberately: a should_fail case that does NOT fail, which
 * doctest condemns ("Should have failed but didn't!"). It belongs in the unit
 * tests — as an integration case it would make this suite permanently red,
 * which is the very thing being fixed.
 */

#include <doctest.h>
#include <Arduino.h>

TEST_SUITE("ExpectedFailure") {

TEST_CASE("a should_fail case that fails counts as passed"
          * doctest::should_fail() * doctest::timeout(10)) {
    Serial.println("ExpectedFailure: failing on purpose (should_fail)");
    CHECK(1 == 2);
}

TEST_CASE("a may_fail case that fails counts as passed"
          * doctest::may_fail() * doctest::timeout(10)) {
    Serial.println("ExpectedFailure: failing on purpose (may_fail)");
    CHECK(1 == 2);
}

TEST_CASE("an expected_failures case that fails that many times counts as passed"
          * doctest::expected_failures(2) * doctest::timeout(10)) {
    Serial.println("ExpectedFailure: failing twice on purpose (expected_failures)");
    CHECK(1 == 2);
    CHECK(3 == 4);
}

TEST_CASE("a normal case after the expected failures still passes"
          * doctest::timeout(10)) {
    // An exoneration must be scoped to the case it belongs to. If it leaks,
    // it leaks onto whatever runs next — so something ordinary has to follow.
    Serial.println("ExpectedFailure: ordinary case after the deliberate ones");
    CHECK(true);
}

}

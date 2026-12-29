// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/budget.rs, with a clock of their own. Every test names a change there
//! that makes it fail.

#![cfg(test)]

#[path = "../../../src/budget.rs"]
mod budget;

use budget::{Budget, Pressure};

/// Those of src/choose.rs.
const STEPS: usize = 6;
/// Nanoseconds of CPU time in one percent of what a budget of 10% has room for, which is 100 ms.
const PART: u64 = 1_000_000;
/// Any time will do.
const NOW: usize = 5_000;

fn budget() -> Budget {
    Budget::new(10).expect("10% is a budget")
}

fn at(budget: &Budget, clock: usize) -> (usize, bool) {
    let Pressure { step, full } = budget.pressure(clock, STEPS);
    (step, full)
}

/// Fails with 0% or 101% allowed, or with 1% or 100% refused.
#[test]
fn the_percentage_has_limits() {
    for percent in [0, 101, u32::MAX] {
        assert!(Budget::new(percent).is_none(), "{percent}");
    }
    for percent in [1, 100] {
        assert!(Budget::new(percent).is_some_and(|budget| budget.is_set()));
    }
}

/// Fails if a server without a budget is limited: it has no room either.
#[test]
fn without_a_budget_nothing_changes() {
    let none = Budget::default();
    none.spent(NOW, u64::MAX);
    assert!(!none.is_set());
    assert_eq!(at(&none, NOW), (0, false));
}

/// Fails with any other threshold, and with `>` for `>=`.
#[test]
fn below_at_and_above_each_threshold() {
    for (percent, step, full) in [
        (50, 1, false),
        (60, 2, false),
        (70, 3, false),
        (80, 4, false),
        (90, 5, false),
        (100, 5, true),
    ] {
        let budget = budget();
        budget.spent(NOW, percent * PART - 1);
        assert_eq!(
            at(&budget, NOW),
            (step - usize::from(!full), false),
            "below {percent}%"
        );
        budget.spent(NOW, 1);
        assert_eq!(at(&budget, NOW), (step, full), "at {percent}%");
        budget.spent(NOW, 1);
        assert_eq!(at(&budget, NOW), (step, full), "above {percent}%");
    }
}

/// Fails if the room or the rate does not follow the percentage.
#[test]
fn twice_the_budget_has_twice_the_room() {
    for percent in [1, 20, 100] {
        let budget = Budget::new(percent).expect("a budget");
        let room = u64::from(percent) * 10 * PART;
        budget.spent(NOW, room - 1);
        assert!(!at(&budget, NOW).1, "{percent}%");
        budget.spent(NOW, 1);
        assert!(at(&budget, NOW).1, "{percent}%");
        assert_eq!(at(&budget, NOW + 500), (1, false), "{percent}%");
        assert_eq!(at(&budget, NOW + 501), (0, false), "{percent}%");
    }
}

/// Fails if reading the pressure uses or frees anything by itself.
#[test]
fn looking_changes_nothing() {
    let budget = budget();
    budget.spent(NOW, 75 * PART);
    for _ in 0..1000 {
        assert_eq!(at(&budget, NOW), (3, false));
    }
}

/// Fails if it drains at another rate, or in steps that lose the rest of a division.
#[test]
fn it_recovers_at_the_rate_of_the_budget() {
    let budget = budget();
    budget.spent(NOW, 100 * PART);
    for passed in 0..=1000 {
        let left = 1000 - passed;
        let step = (left / 100 + 1_usize).saturating_sub(5).min(5);
        assert_eq!(
            at(&budget, NOW + passed),
            (step, left == 1000),
            "{passed} ms"
        );
    }
    budget.spent(NOW + 1000, 50 * PART - 1);
    assert_eq!(at(&budget, NOW + 1000), (0, false));
}

/// Fails without the limit on what is counted: a long response would keep the server plain
/// for as long as it took itself.
#[test]
fn the_longest_recovery_is_known() {
    for spent in [200 * PART, 5000 * PART, u64::MAX] {
        let budget = budget();
        budget.spent(NOW, spent);
        budget.spent(NOW, spent);
        assert!(at(&budget, NOW + 1000).1, "{spent}");
        assert_eq!(at(&budget, NOW + 1001), (5, false), "{spent}");
        assert_eq!(at(&budget, NOW + 1501), (0, false), "{spent}");
    }
}

/// Fails if `spent()` does not drain first: the time of a stream would then also drain what
/// the stream used at its end.
#[test]
fn a_stream_counts_without_new_responses() {
    let budget = budget();
    budget.spent(NOW, 100 * PART);
    budget.spent(NOW + 10_000, 100 * PART);
    assert_eq!(at(&budget, NOW + 10_000), (5, true));
}

/// Fails if a load at the rate of the budget is limited, or one above it is not.
#[test]
fn a_steady_load_is_limited_only_above_the_budget() {
    let steady = |each: u64| {
        let budget = budget();
        (0..10_000)
            .step_by(10)
            .for_each(|time| budget.spent(time, each));
        at(&budget, 10_000)
    };
    assert_eq!(steady(PART), (0, false));
    assert_eq!(steady(PART * 11 / 10), (5, true));
}

/// Fails if a clock that stands still drains anything.
#[test]
fn a_clock_that_stands_still_drains_nothing() {
    let budget = budget();
    for _ in 0..100 {
        budget.spent(NOW, PART);
    }
    assert_eq!(at(&budget, NOW), (5, true));
}

/// Fails if a step back counts as a long time, or if the old time stays: then nothing would
/// drain until the clock is there again.
#[test]
fn a_clock_that_goes_back_drains_nothing_and_goes_on() {
    let budget = budget();
    budget.spent(NOW, 100 * PART);
    assert_eq!(at(&budget, 1000), (5, true));
    assert_eq!(at(&budget, 1100), (5, false));
    assert_eq!(at(&budget, 1501), (0, false));
}

/// Fails if a large jump overflows, or if the wrap of the clock counts as a step back.
#[test]
fn a_clock_that_jumps_or_wraps() {
    let jumped = budget();
    jumped.spent(0, 200 * PART);
    assert_eq!(at(&jumped, isize::MAX as usize), (0, false));

    let wrapped = budget();
    wrapped.spent(usize::MAX - 49, 100 * PART);
    assert_eq!(at(&wrapped, 50), (5, false));
}

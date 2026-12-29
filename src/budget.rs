// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The CPU time that the compressors of one server may use in this worker, and what a new
//! response gets once they use more: `autocompress_cpu_budget`.
//!
//! It is a bucket. The compressors fill it, and it drains at the rate of the budget. It has
//! room for one second of the budget. A response that is being compressed never changes: only
//! what begins later gets a cheaper coding, and the plain body when the bucket is full.
//!
//! This knows nothing of nginx and reads no clock, so the unit tests can use it.

use core::cell::Cell;

/// Nanoseconds of CPU time in a millisecond, for each percent of the budget.
const RATE: u64 = 10_000;
/// The room of the bucket, in milliseconds of the budget.
const ROOM: u64 = 1000;
/// More than this many times the room is not counted, so that a server recovers in a time
/// that is known.
const MOST: u64 = 2;
/// The bucket is looked at in this many parts. The first half of them changes nothing, and
/// each part after that is a step.
const PARTS: u64 = 10;

/// The budget of a server and what is used of it. Zeroed memory is a server without one.
///
/// Each worker has its own copy, on its only thread.
#[derive(Clone, Debug, Default)]
pub struct Budget {
    /// Of one CPU, 0 without a budget.
    percent: u32,
    /// What is in the bucket, in nanoseconds of CPU time.
    used: Cell<u64>,
    /// The clock when it last drained, in milliseconds.
    time: Cell<usize>,
}

/// What a budget asks of a response that begins now.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Pressure {
    /// The least step of src/choose.rs.
    pub step: usize,
    /// The bucket is full: the plain body, if the client accepts it.
    pub full: bool,
}

impl Budget {
    /// A budget with nothing used, None if there is no such percentage.
    pub fn new(percent: u32) -> Option<Self> {
        (1..=100).contains(&percent).then(|| Self {
            percent,
            ..Self::default()
        })
    }

    /// Whether there is a budget.
    pub fn is_set(&self) -> bool {
        self.percent != 0
    }

    /// What a response gets that begins at this time, with `steps` steps.
    pub fn pressure(&self, clock: usize, steps: usize) -> Pressure {
        if !self.is_set() {
            return Pressure::default();
        }
        self.drain(clock);
        let room = self.rate() * ROOM;
        let part = self.used.get() * PARTS / room;
        let step = (part + 1).saturating_sub(PARTS / 2) as usize;
        Pressure {
            step: step.min(steps - 1),
            full: part >= PARTS,
        }
    }

    /// Adds CPU time that a compressor took until now.
    pub fn spent(&self, clock: usize, nanoseconds: u64) {
        // First, or the time that passed would also take away what was not there yet.
        self.drain(clock);
        let most = self.rate() * ROOM * MOST;
        self.used
            .set(self.used.get().saturating_add(nanoseconds).min(most));
    }

    /// Nanoseconds that drain in a millisecond.
    fn rate(&self) -> u64 {
        u64::from(self.percent) * RATE
    }

    /// The clock can wrap around, and it can be set back: then no time has passed.
    fn drain(&self, clock: usize) {
        let passed = clock.wrapping_sub(self.time.replace(clock)).cast_signed();
        let drained = u64::try_from(passed).map_or(0, |passed| passed.saturating_mul(self.rate()));
        self.used.set(self.used.get().saturating_sub(drained));
    }
}

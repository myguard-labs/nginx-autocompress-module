// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The load of this worker, and which step of src/choose.rs that calls for.
//!
//! The load is the share of time in which the worker wanted a CPU: running, or waiting for
//! one. Running covers every byte, handshake and script of this worker. Waiting covers the
//! rest of the machine and a CPU limit of the container.
//!
//! This knows nothing of nginx, so the unit tests can use it. src/worker.rs connects it.

use core::time::Duration;
use std::fs::File;
use std::os::unix::fs::FileExt;
use std::path::Path;
use std::time::Instant;

/// The file with the CPU time of the thread that opens it. So a worker must open it itself:
/// after a fork, the file of the master still tells about the master.
pub const SCHEDSTAT: &str = "/proc/thread-self/schedstat";

/// How long the CPU time is counted before it says something. Reading it more often costs
/// more, and the kernel only counts once in a few milliseconds.
pub const EVERY: Duration = Duration::from_millis(250);

/// The two parts of the load since the last look, each as a share of the time that passed.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Shares {
    pub running: f64,
    pub waiting: f64,
}

/// Reads how much CPU time this thread took and waited for.
pub struct Meter {
    schedstat: Option<File>,
    /// Nanoseconds that this thread ran, for when schedstat is missing.
    cpu_time: fn() -> u64,
    time: Instant,
    ran: u64,
    waited: u64,
}

impl Meter {
    /// `schedstat` is `SCHEDSTAT`, `cpu_time` reads `CLOCK_THREAD_CPUTIME_ID`.
    pub fn new(schedstat: &Path, cpu_time: fn() -> u64, now: Instant) -> Self {
        let mut meter = Self {
            // This sets O_CLOEXEC.
            schedstat: File::open(schedstat).ok(),
            cpu_time,
            time: now,
            ran: 0,
            waited: 0,
        };
        (meter.ran, meter.waited) = meter.read();
        meter
    }

    /// Whether the time spent waiting is known. If not, only this worker's own work counts,
    /// and a CPU limit is not seen: a worker that is held to half a CPU shows half a load.
    pub fn sees_waiting(&self) -> bool {
        self.schedstat.is_some()
    }

    /// The shares since the last call that returned some. None if no time has passed.
    pub fn sample(&mut self, now: Instant) -> Option<Shares> {
        let passed = now.saturating_duration_since(self.time).as_nanos() as f64;
        if passed == 0.0 {
            return None;
        }
        let (ran, waited) = self.read();
        let shares = Shares {
            running: ran.saturating_sub(self.ran) as f64 / passed,
            waiting: waited.saturating_sub(self.waited) as f64 / passed,
        };
        (self.time, self.ran, self.waited) = (now, ran, waited);
        Some(shares)
    }

    /// Nanoseconds that this thread ran and waited.
    fn read(&mut self) -> (u64, u64) {
        if let Some(times) = self.schedstat.as_ref().and_then(read) {
            return times;
        }
        // It does not come back. The time waited stays what it was: no more is seen.
        self.schedstat = None;
        ((self.cpu_time)(), self.waited)
    }
}

/// The first two fields of schedstat, in nanoseconds. The third says how often the thread
/// got a CPU. It is 0 on a kernel that does not count, as this thread is running now.
fn read(schedstat: &File) -> Option<(u64, u64)> {
    // Three numbers of at most 20 digits.
    let mut text = [0; 64];
    let length = schedstat.read_at(&mut text, 0).ok()?;
    let mut fields = core::str::from_utf8(&text[..length])
        .ok()?
        .split_ascii_whitespace();
    let mut field = || fields.next()?.parse::<u64>().ok();
    let (ran, waited, times) = (field()?, field()?, field()?);
    (times != 0).then_some((ran, waited))
}

/// The load follows a rise within a second or so and a fall within ten: quick to help,
/// slow to relax. Both are time constants, in seconds.
const RISE: f64 = 0.5;
const FALL: f64 = 5.0;
/// From this load on, two steps at once.
const FULL: f64 = 0.95;
/// The least time between a change and a step back.
const WAIT: Duration = Duration::from_secs(5);
const LONGEST_WAIT: Duration = Duration::from_secs(600);
/// How many waits a step back must stand for, to count as right.
const LASTS: u32 = 4;

/// The load that calls for a step up, and the one under which a step back may be possible.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Limits {
    pub low: f64,
    pub high: f64,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            low: 0.5,
            high: 0.8,
        }
    }
}

/// What the worker did since the last sample.
#[derive(Clone, Copy, Debug)]
pub struct Sample {
    pub time: Instant,
    /// The share of time it wanted a CPU: running and waiting together. More than 1 counts
    /// as 1: the kernel counts in ticks, so the sum of the two can be a little too high.
    pub demand: f64,
    /// The share of time it spent in the compressors. A part of the demand.
    pub own: f64,
}

/// Turns the load into a step. It reads no clock and no file: the same samples always give
/// the same steps.
#[derive(Clone, Copy, Debug)]
pub struct Controller<const STEPS: usize> {
    limits: Limits,
    /// The CPU time that compression takes at each step; only the ratios matter.
    costs: [u32; STEPS],
    step: usize,
    /// The demand and the own share, smoothed.
    demand: f64,
    own: f64,
    /// The last sample, and the last change.
    time: Instant,
    changed: Instant,
    /// The last step back, until a step up follows.
    eased: Option<Instant>,
    /// The time to wait before the next step back.
    wait: Duration,
}

impl<const STEPS: usize> Controller<STEPS> {
    pub fn new(limits: Limits, costs: [u32; STEPS], now: Instant) -> Self {
        Self {
            limits,
            costs,
            step: 0,
            demand: 0.0,
            own: 0.0,
            time: now,
            changed: now,
            eased: None,
            wait: WAIT,
        }
    }

    /// The step from this sample on. A sample brings one change at most.
    pub fn step(&mut self, sample: Sample) -> usize {
        let since = |time| sample.time.saturating_duration_since(time);
        let passed = since(self.time).as_secs_f64();
        self.time = sample.time;
        self.demand = smooth(self.demand, sample.demand.min(1.0), passed);
        self.own = smooth(self.own, sample.own, passed);

        if self.demand > self.limits.high {
            // The smoothed load falls slowly. Without the second condition a burst of less
            // than a second, of the worker or of a neighbour, would go on to the last step
            // after it is over, and a load between the limits would keep it there.
            if self.step + 1 < STEPS && sample.demand > self.limits.high {
                let steps = if self.demand > FULL { 2 } else { 1 };
                self.step = (self.step + steps).min(STEPS - 1);
                self.changed = sample.time;
                if let Some(eased) = self.eased.take() {
                    self.learn(since(eased));
                }
            }
        } else if self.step > 0
            && since(self.changed) >= self.wait
            && self.expected() < self.limits.low
        {
            self.step -= 1;
            self.changed = sample.time;
            self.eased = Some(sample.time);
        }
        self.step
    }

    /// The demand one step back, where the compressors take more time. Without this look
    /// ahead, a step back would bring the load back that the step up took away.
    fn expected(&self) -> f64 {
        let ratio = f64::from(self.costs[self.step - 1]) / f64::from(self.costs[self.step].max(1));
        self.demand + self.own * (ratio - 1.0)
    }

    /// The look ahead cannot see everything. A worker that may use only part of a CPU wants
    /// 40% of one, and at a little more it waits all the time. So a step back that did not
    /// last doubles the wait before the next one, and one that lasted long halves it.
    ///
    /// To last it must stand for `LASTS` waits, not one: with a load that varies, the
    /// overload often comes only after a while.
    fn learn(&mut self, lasted: Duration) {
        if lasted < self.wait * LASTS {
            self.wait = (self.wait * 2).min(LONGEST_WAIT);
        } else if lasted > self.wait * LASTS * 4 {
            self.wait = (self.wait / 2).max(WAIT);
        }
    }
}

/// The time between samples counts, so that after a minute without requests the old value
/// is forgotten.
fn smooth(old: f64, new: f64, passed: f64) -> f64 {
    let constant = if new > old { RISE } else { FALL };
    old + (new - old) * (1.0 - (-passed / constant).exp())
}

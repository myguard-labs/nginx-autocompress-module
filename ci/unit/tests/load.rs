// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/load.rs: what it reads, and how its steps behave in a simulated
//! worker. Every test names a change there that makes it fail.

#![cfg(test)]

// Only for the costs of the measured table.
#[allow(dead_code)]
#[path = "../../../src/accept.rs"]
mod accept;
#[allow(dead_code)]
#[path = "../../../src/choose.rs"]
mod choose;
#[path = "../../../src/load.rs"]
mod load;

use std::cell::Cell;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use choose::{STEPS, Settings, Table};
use load::{Controller, EVERY, Limits, Meter, SCHEDSTAT, Sample, Shares};

/// CPU time per step that falls at every step: Brotli 5 to zstd -1 for a page of 16 KiB.
const STEEP: [u32; STEPS] = [10_200, 6000, 3200, 1600, 1400, 1100];
/// The same at every step: with these there is no look ahead.
const FLAT: [u32; STEPS] = [1; STEPS];

/// What a worker has to do, as shares of a CPU.
#[derive(Clone, Copy, Debug)]
struct Work {
    /// What it can get of the CPU.
    share: f64,
    /// All but compression.
    other: f64,
    /// Compression, if it is done at step 0.
    compression: f64,
}

/// A worker with a controller. Below its share of the CPU its demand is its work. From
/// there on it always wants to run, and the work it does not get to waits. That is how a
/// real thread behaved, with a CPU limit and with other processes on its CPU.
struct Worker {
    /// What compression really costs at each step.
    costs: [u32; STEPS],
    /// What the controller believes that it costs.
    believed: [u32; STEPS],
    /// How far the work of one sample is from the mean, at most, and how irregular the
    /// samples come. 0 to 1.
    noise: f64,
    seed: u64,
}

impl Worker {
    fn new(costs: [u32; STEPS]) -> Self {
        Self {
            costs,
            believed: costs,
            noise: 0.0,
            seed: 1,
        }
    }

    /// Runs for so many seconds. Returns each change: the second, and the new step.
    fn run(&self, seconds: f64, work: impl Fn(f64) -> Work) -> Vec<(f64, usize)> {
        let mut seed = self.seed;
        let mut random = || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            (seed >> 32) as f64 / f64::from(u32::MAX)
        };
        let start = Instant::now();
        let mut controller = Controller::new(Limits::default(), self.believed, start);
        let (mut time, mut step, mut left, mut changes) = (0.0, 0, 0.0, Vec::new());
        while time < seconds {
            let passed = EVERY.as_secs_f64() * (1.0 + 2.0 * self.noise * random());
            time += passed;
            let Work {
                share,
                other,
                compression,
            } = work(time);
            let varies = 1.0 + self.noise * (2.0 * random() - 1.0);
            let ratio = f64::from(self.costs[step]) / f64::from(self.costs[0]);
            let compression = compression * ratio * varies;
            let needs = other * varies + compression;
            let wants = needs + left / passed;
            // Half a second of work can wait. After that, the clients do.
            left = ((wants - share) * passed).clamp(0.0, 0.5);
            let demand = if wants < share { needs } else { 1.0 };
            let next = controller.step(Sample {
                time: start + Duration::from_secs_f64(time),
                demand,
                own: demand * compression / needs.max(1e-9),
            });
            assert!(next < STEPS);
            assert!(next <= step + 2 && next + 1 >= step, "{step} to {next}");
            if next != step {
                step = next;
                changes.push((time, step));
            }
        }
        changes
    }
}

/// Every mix of compression and other work that is worth a look, for a worker with this
/// share of a CPU.
fn loads(share: f64) -> impl Iterator<Item = Work> {
    (0..12).flat_map(move |other| {
        (0..20).map(move |compression| Work {
            share,
            other: f64::from(other) * 0.08,
            compression: f64::from(compression) * 0.08,
        })
    })
}

fn measured() -> [u32; STEPS] {
    Table::new(&Settings::default()).costs()
}

/// Runs all these loads for an hour. Returns the one with the most changes after the first
/// minute, and how many that are.
fn most(worker: &Worker, share: f64) -> (usize, String) {
    let counts = loads(share).map(|work| {
        let changes = worker.run(3600.0, |_| work);
        let count = changes.iter().filter(|(time, _)| *time > 60.0).count();
        (count, format!("{work:?}: {changes:.0?}"))
    });
    counts.max_by_key(|(count, _)| *count).unwrap()
}

/// Fails without the dead band, or without the look ahead in `Controller::expected`: a step
/// back brings the load back.
#[test]
fn with_a_whole_cpu_a_constant_load_changes_nothing() {
    for costs in [STEEP, measured()] {
        let mut worker = Worker::new(costs);
        let (count, case) = most(&worker, 1.0);
        assert_eq!(count, 0, "{case}");
        // A load that varies by a fifth may still move it once each way.
        worker.noise = 0.2;
        let (count, case) = most(&worker, 1.0);
        assert!(count <= 2 * (STEPS - 1), "{count}: {case}");
    }
    // The same worker without the look ahead: these loads do need it.
    let believed = FLAT;
    let blind = Worker {
        believed,
        ..Worker::new(STEEP)
    };
    assert!(most(&blind, 1.0).0 > 2 * (STEPS - 1));
}

/// Fails if the wait does not double: a worker that may use less of a CPU than `low` sees
/// room at each step back, until it has too little and waits all the time.
///
/// The bound: 5 s doubled up to 600 s. With up to 5 steps back and up again each time,
/// that is at most 76 changes in the first hour, and then 10 an hour.
#[test]
fn with_part_of_a_cpu_a_constant_load_changes_little() {
    for share in [0.25, 0.33, 0.45, 0.5] {
        // The last one does not know what compression costs here: its clients take other
        // codings than those the table was asked for.
        for (costs, believed) in [
            (STEEP, STEEP),
            (measured(), measured()),
            (STEEP, measured()),
        ] {
            let worker = Worker {
                believed,
                ..Worker::new(costs)
            };
            let (count, case) = most(&worker, share);
            assert!(count <= 80, "{count}: {case}");
        }
    }
}

/// Fails if the wait does not double. There is no firm bound here: an overload can come at
/// any time. But a step back that stood for less than 20 seconds, four of the shortest
/// waits, makes the next ones rarer, so there is no more than one change in that time.
#[test]
fn a_load_that_varies_changes_little() {
    for share in [0.25, 0.33, 0.45, 0.5] {
        for seed in 1..=3 {
            let worker = Worker {
                noise: 0.2,
                seed,
                ..Worker::new(STEEP)
            };
            let (count, case) = most(&worker, share);
            assert!(count <= 3600 / 20, "{count}: {case}");
        }
    }
}

/// Fails if a step up waits for anything, or if the steps do not go back.
#[test]
fn a_jump_is_answered_at_once_and_forgotten_after() {
    for costs in [STEEP, measured()] {
        let changes = Worker::new(costs).run(600.0, |time| {
            let full = (60.0..360.0).contains(&time);
            Work {
                share: 1.0,
                other: 0.1,
                compression: if full { 1.5 } else { 0.1 },
            }
        });
        let case = format!("{changes:.0?}");
        let at = |second| changes.iter().take_while(|(time, _)| *time < second).last();
        assert_eq!(at(60.0), None, "{case}");
        // By then there is room: 1.5 is 0.47 at step 2 of one table, 0.56 of the other.
        assert!(at(62.0).unwrap().1 >= 2, "{case}");
        assert!(at(360.0).unwrap().1 >= 2, "{case}");
        assert_eq!(at(390.0).unwrap().1, 0, "{case}");
        assert!(changes.len() <= 2 * (STEPS - 1), "{case}");
    }
}

/// Fails without the look ahead.
#[test]
fn a_slow_rise_and_fall_takes_each_step_once() {
    for costs in [STEEP, measured()] {
        // Up for a quarter of an hour, and down again.
        let changes = Worker::new(costs).run(1800.0, |time| {
            let part = 1.0 - (time / 900.0 - 1.0).abs();
            Work {
                share: 1.0,
                other: 0.4 * part,
                compression: 1.6 * part,
            }
        });
        let case = format!("{changes:.0?}");
        let top = changes.iter().map(|(_, step)| *step).max().unwrap();
        assert!(top >= 2, "{case}");
        assert_eq!(changes.last().unwrap().1, 0, "{case}");
        assert!(changes.len() <= 2 * (STEPS - 1), "{case}");
        // Back in the order of the way up, not back and forth.
        let steps: Vec<_> = changes.iter().map(|(_, step)| *step).collect();
        let peak = steps.iter().position(|step| *step == top).unwrap();
        assert!(steps[..=peak].is_sorted(), "{case}");
        assert!(steps[peak..].is_sorted_by(|a, b| a >= b), "{case}");
    }
}

/// Fails if the wait does not double, or if a step back only counts as undone within its
/// own wait: then a fast saw-tooth moves the steps at every tooth.
#[test]
fn a_saw_tooth_is_followed_only_if_it_is_slow() {
    for costs in [STEEP, measured()] {
        for (share, height) in [0.33, 0.5, 1.0]
            .map(|s| [0.4, 0.7, 1.0].map(|h| (s, h)))
            .concat()
        {
            for period in [2.0, 5.0, 10.0, 15.0, 20.0, 60.0, 300.0] {
                let changes = Worker::new(costs).run(3600.0, |time| {
                    let part = share * height * (time / period).fract();
                    Work {
                        share,
                        other: 0.4 * part,
                        compression: 3.2 * part,
                    }
                });
                // The bound for a constant load. If a tooth takes longer than the 20
                // seconds that a step back must stand, the load is really gone in between,
                // and each tooth may take all steps up and back.
                let teeth = if period <= 20.0 { 0.0 } else { 3600.0 / period };
                let most = 80.0 + teeth * 2.0 * (STEPS - 1) as f64;
                let case = format!("{period} s, {height} of {share}: {changes:.0?}");
                assert!(changes.len() as f64 <= most, "{}: {case}", changes.len());
            }
        }
    }
}

/// Fails if the wait does not double.
#[test]
fn a_neighbour_that_takes_the_cpu_moves_the_steps() {
    for costs in [STEEP, measured()] {
        for share in [0.25, 0.33, 0.45] {
            // Quiet alone, and under `low`. With the neighbour, too much at step 0.
            let changes = Worker::new(costs).run(4500.0, |time| Work {
                share: if (300.0..900.0).contains(&time) {
                    share
                } else {
                    1.0
                },
                other: 0.15,
                compression: 0.33,
            });
            let case = format!("share {share}: {changes:.0?}");
            let first = changes[0].0;
            assert!((300.0..302.0).contains(&first), "{case}");
            assert!(changes.len() <= 80, "{}: {case}", changes.len());
            // It is over when the neighbour is gone, but the wait may still be long.
            assert_eq!(changes.last().unwrap().1, 0, "{case}");
        }
    }
}

/// Drives a controller second by second. `demand` gets the step and the seconds since the
/// last change of it.
fn drive(seconds: u32, demand: impl Fn(usize, f64) -> f64) -> Vec<(f64, usize)> {
    let start = Instant::now();
    let mut controller = Controller::new(Limits::default(), FLAT, start);
    let mut changes = vec![(0.0, 0)];
    for sample in 1..=seconds * 4 {
        let time = f64::from(sample) / 4.0;
        let (changed, before) = changes[changes.len() - 1];
        let step = controller.step(Sample {
            time: start + EVERY * sample,
            demand: demand(before, time - changed),
            own: 0.0,
        });
        if step != before {
            changes.push((time, step));
        }
    }
    changes
}

/// How long each stay at the highest step so far lasted, before the step back.
fn waits(changes: &[(f64, usize)]) -> Vec<f64> {
    let peaks = changes.windows(3).filter_map(|c| {
        let peak = c[1].1 > c[0].1 && c[2].1 < c[1].1;
        peak.then_some(c[2].0 - c[1].0)
    });
    peaks.collect()
}

/// Fails if the wait does not double, doubles at each step up instead of once, or has no
/// limit.
#[test]
fn the_wait_doubles_up_to_ten_minutes() {
    // Too much at step 0, and nothing at any other.
    let changes = drive(4 * 3600, |step, _| if step == 0 { 1.0 } else { 0.0 });
    let waits = waits(&changes);
    let expected = [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 600.0, 600.0];
    assert_eq!(waits[..expected.len()], expected, "{changes:?}");
}

/// Fails if the smoothed load alone moves the steps: it falls slowly, so a burst would go on
/// to the last step after it is over, and with this load it stays there. A neighbour on the
/// same CPU did that to a worker with a mean load of 55%.
#[test]
fn a_burst_moves_the_steps_only_while_it_lasts() {
    for length in 1..=3 {
        let samples = Cell::new(0);
        let changes = drive(60, |_, _| {
            samples.set(samples.get() + 1);
            let burst = (40..40 + length).contains(&samples.get());
            if burst { 1.0 } else { 0.55 }
        });
        // The first sample of a burst is not enough for a step.
        let last = changes.last().unwrap();
        assert!(last.1 < length, "{length}: {changes:?}");
    }
    // One that lasts does reach the last step, in less than two seconds.
    let changes = drive(60, |_, _| 1.0);
    let last = changes.last().unwrap();
    assert!(last.1 == STEPS - 1 && last.0 < 2.0, "{changes:?}");
}

/// Fails if the wait stays long for ever.
#[test]
fn a_step_back_that_lasts_makes_the_wait_shorter() {
    // After a third step back that is undone, step 0 is fine for ten minutes.
    let undone = Cell::new(0);
    let changes = drive(3600, |step, since| {
        if step != 0 {
            return 0.0;
        }
        if since == 0.25 {
            undone.set(undone.get() + 1);
        }
        let quiet = undone.get() == 4 && since < 600.0;
        if quiet { 0.0 } else { 1.0 }
    });
    let waits = waits(&changes);
    assert_eq!(waits[..5], [5.0, 10.0, 20.0, 10.0, 20.0], "{changes:?}");
}

/// Fails if the time between two samples does not count: a worker that did nothing for a
/// minute would still be at its old load.
#[test]
fn a_long_gap_is_idle_time() {
    let start = Instant::now();
    let mut controller = Controller::new(Limits::default(), STEEP, start);
    let mut at = |time, demand| {
        controller.step(Sample {
            time: start + time,
            demand,
            own: demand,
        })
    };
    for n in 1..=40 {
        at(EVERY * n, 1.0);
    }
    assert_eq!(at(EVERY * 41, 1.0), STEPS - 1);
    assert_eq!(at(Duration::from_secs(70), 0.01), STEPS - 2);
    // But that is one step, not all of them.
    assert_eq!(at(Duration::from_secs(71), 0.01), STEPS - 2);
    // One very late sample with much work moves it at once.
    assert_eq!(at(Duration::from_secs(80), 1.0), STEPS - 1);
}

/// Fails if a sum of running and waiting above 1 counts for more than a full CPU.
#[test]
fn a_demand_above_one_counts_as_one() {
    let steps = |full| drive(60, |step, _| if step < 3 { full } else { 0.3 });
    assert_eq!(steps(1.4), steps(1.0));
}

/// A file in place of schedstat, removed at the end of the test.
struct Schedstat(PathBuf);

impl Schedstat {
    fn new(test: &str, text: &str) -> Self {
        let name = format!("autocompress-{test}-{}", std::process::id());
        let path = std::env::temp_dir().join(name);
        // An earlier run with the same process ID may have left the file. Then only a new
        // file: a link that another user put there, and that cannot be removed, is not
        // written through.
        let _ = std::fs::remove_file(&path);
        std::fs::File::create_new(&path).unwrap();
        let file = Self(path);
        file.write(text);
        file
    }

    fn write(&self, text: &str) {
        std::fs::write(&self.0, text).unwrap();
    }
}

impl Drop for Schedstat {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

/// Fails if the file in place of schedstat is written through a link that lies at its name.
#[test]
fn a_link_in_place_of_schedstat_is_not_written_through() {
    let id = std::process::id();
    let target = Schedstat::new("link-target", "untouched");
    let link = std::env::temp_dir().join(format!("autocompress-link-{id}"));
    let _ = std::fs::remove_file(&link);
    std::os::unix::fs::symlink(&target.0, &link).unwrap();
    let file = Schedstat::new("link", "1 2 3");
    assert_eq!(std::fs::read_to_string(&target.0).unwrap(), "untouched");
    assert_eq!(std::fs::read_to_string(&file.0).unwrap(), "1 2 3");
}

thread_local! {
    /// What the clock of the CPU time says.
    static CPU_TIME: Cell<u64> = const { Cell::new(0) };
}

fn cpu_time() -> u64 {
    CPU_TIME.get()
}

const SECOND: Duration = Duration::from_secs(1);

/// Fails if the two fields are mixed up, if the last sample is not kept, or if the time
/// that passed does not count.
#[test]
fn the_shares_are_those_since_the_last_sample() {
    let file = Schedstat::new(
        "shares",
        "5000000000 7000000000 12
",
    );
    let start = Instant::now();
    let mut meter = Meter::new(&file.0, cpu_time, start);
    assert!(meter.sees_waiting());
    assert_eq!(meter.sample(start), None);
    for (seconds, text, running, waiting) in [
        (
            1,
            "5250000000 7500000000 13
",
            0.25,
            0.5,
        ),
        (
            3,
            "5250000000 8000000000 14
",
            0.0,
            0.25,
        ),
        (
            4,
            "6250000000 8000000000 15
",
            1.0,
            0.0,
        ),
    ] {
        file.write(text);
        let shares = Shares { running, waiting };
        assert_eq!(meter.sample(start + SECOND * seconds), Some(shares));
    }
}

/// Fails if a file that says nothing counts as an idle worker, now or later.
#[test]
fn without_schedstat_the_clock_gives_the_running_part() {
    let start = Instant::now();
    let running = Shares {
        running: 0.5,
        waiting: 0.0,
    };
    // A kernel that does not count prints zeros; the rest should not happen.
    for text in [
        "0 0 0
", "", "1 2
", "1 2 x
", "-1 2 3
",
    ] {
        let file = Schedstat::new("missing", text);
        CPU_TIME.set(1_000_000_000);
        let mut meter = Meter::new(&file.0, cpu_time, start);
        assert!(!meter.sees_waiting(), "{text:?}");
        CPU_TIME.set(1_500_000_000);
        assert_eq!(meter.sample(start + SECOND), Some(running), "{text:?}");
    }
    let mut meter = Meter::new(Path::new("/nonexistent"), cpu_time, start);
    assert!(!meter.sees_waiting());
    CPU_TIME.set(2_000_000_000);
    assert_eq!(meter.sample(start + SECOND), Some(running));

    // It can also go away, and what was read before stays right.
    let file = Schedstat::new(
        "gone",
        "2000000000 9000000000 1
",
    );
    let mut meter = Meter::new(&file.0, cpu_time, start);
    assert!(meter.sees_waiting());
    file.write("");
    CPU_TIME.set(2_500_000_000);
    assert_eq!(meter.sample(start + SECOND), Some(running));
    assert!(!meter.sees_waiting());
}

/// Fails if `SCHEDSTAT` is another file, or its numbers are not nanoseconds of this thread.
///
/// Where the kernel has no such file, or prints `0 0 0` because it does not count, it checks
/// the fallback instead. The test reads the file itself to find out, so a meter that misses
/// numbers that are there still fails.
#[test]
fn the_real_file_tells_work_from_rest() {
    let text = std::fs::read_to_string("/proc/thread-self/schedstat").unwrap_or_default();
    let counts = !matches!(text.split_whitespace().nth(2), None | Some("0"));
    let mut start = Instant::now();
    CPU_TIME.set(0);
    let mut meter = Meter::new(Path::new(SCHEDSTAT), cpu_time, start);
    assert_eq!(meter.sees_waiting(), counts, "{text:?}");
    if !counts {
        CPU_TIME.set(500_000_000);
        let (running, waiting) = (0.5, 0.0);
        let shares = Shares { running, waiting };
        assert_eq!(meter.sample(start + SECOND), Some(shares));
        return;
    }

    // Busy: on the CPU or waiting for it, however full this machine is. The clock and the
    // file are not read at the same moment, and a host can take the CPU of a virtual
    // machine unseen. So one round of some must show it; with wrong numbers none does.
    let busy = (0..20).any(|_| {
        while start.elapsed() < SECOND / 4 {
            std::hint::spin_loop();
        }
        start = Instant::now();
        let Shares { running, waiting } = meter.sample(start).unwrap();
        // This holds in each round: nothing makes a thread run for longer than it took.
        assert!(running < 1.1, "{running}");
        running + waiting >= 0.8
    });
    assert!(busy);
    // At rest. Only the running part: on a full machine it waits for a CPU to wake up.
    std::thread::sleep(SECOND / 4);
    let Shares { running, .. } = meter.sample(Instant::now()).unwrap();
    assert!(running < 0.5, "{running}");
}

// Of the C library, which std links: which CPUs a thread may use, as a set of bits.
unsafe extern "C" {
    fn sched_getaffinity(thread: i32, size: usize, cpus: *mut [u64; 16]) -> i32;
    fn sched_setaffinity(thread: i32, size: usize, cpus: *const [u64; 16]) -> i32;
}

/// The CPUs of the calling thread.
fn cpus() -> [u64; 16] {
    let mut set = [0; 16];
    // SAFETY: the set is of the size that is passed, and 0 is the calling thread.
    let done = unsafe { sched_getaffinity(0, size_of_val(&set), &mut set) };
    assert_eq!(done, 0, "{}", std::io::Error::last_os_error());
    set
}

fn set_cpus(set: &[u64; 16]) {
    // SAFETY: as in `cpus`.
    let done = unsafe { sched_setaffinity(0, size_of_val(set), set) };
    assert_eq!(done, 0, "{}", std::io::Error::last_os_error());
}

/// Sets the flag when it is dropped, also by a panic.
struct SetOnDrop<'a>(&'a AtomicBool);

impl Drop for SetOnDrop<'_> {
    fn drop(&mut self) {
        self.0.store(true, Ordering::Relaxed);
    }
}

/// Fails if the time spent waiting is lost. Two threads on one CPU: each wants it all the
/// time and gets about half, as with a neighbour or a CPU limit. What runs alone would stay
/// under the load that calls for a step.
#[test]
fn a_wait_for_the_cpu_is_part_of_the_load() {
    let before = cpus();
    let (word, bits) = (0..before.len())
        .map(|word| (word, before[word]))
        .find(|(_, bits)| *bits != 0)
        .unwrap();
    let mut one = [0; 16];
    one[word] = 1 << bits.trailing_zeros();
    set_cpus(&one);

    let over = AtomicBool::new(false);
    std::thread::scope(|scope| {
        // Also on a panic, or the scope would wait for the thread for ever.
        let _stop = SetOnDrop(&over);
        // It starts with the CPUs of this thread.
        scope.spawn(|| {
            while !over.load(Ordering::Relaxed) {
                std::hint::spin_loop();
            }
        });
        let mut start = Instant::now();
        let mut meter = Meter::new(Path::new(SCHEDSTAT), cpu_time, start);
        let mut controller = Controller::new(Limits::default(), STEEP, start);
        let mut seen = Vec::new();
        // Without the file, nothing to see: the test of the real file checks that case.
        let waited = !meter.sees_waiting()
            || (0..20).any(|_| {
                while start.elapsed() < SECOND / 4 {
                    std::hint::spin_loop();
                }
                start = Instant::now();
                let shares = meter.sample(start).unwrap();
                seen.push(shares);
                let step = controller.step(Sample {
                    time: start,
                    demand: shares.running + shares.waiting,
                    own: 0.0,
                });
                shares.waiting >= 0.25 && step > 0
            });
        assert!(waited, "{seen:?}");
    });
    set_cpus(&before);
}

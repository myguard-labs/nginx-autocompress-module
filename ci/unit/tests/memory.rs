// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Compares `NEW_SIZE` in src/codec/gzip.rs with what a new compressor takes.
//!
//! In a file of its own, because it measures the whole process: another test at the
//! same time would count too.

#![cfg(test)]

#[path = "../../../src/cache.rs"]
#[expect(dead_code, reason = "only take() is called here")]
mod cache;
#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "nothing is compressed here")]
mod codec;

use codec::gzip::NEW_SIZE;

/// The private memory of this process in bytes, also what was not written to yet.
fn private_memory() -> usize {
    let status = std::fs::read_to_string("/proc/self/status").unwrap();
    let line = status.lines().find_map(|line| line.strip_prefix("VmData:"));
    let kib = line.unwrap().trim().strip_suffix(" kB").unwrap();
    kib.parse::<usize>().unwrap() * 1024
}

/// Fails if a compressor with the largest window takes more than `NEW_SIZE`, for example
/// after an update of zlib-ng, or at least 8 KiB less. What malloc had free before makes
/// the result up to 2 KiB too low, so a change of a few KiB can go unseen.
#[test]
fn a_new_compressor_takes_new_size() {
    const COUNT: usize = 99;
    let mut compressors = Vec::with_capacity(COUNT);
    let before = private_memory();
    // Every level the same number of times.
    let levels = (1..=9).cycle().take(COUNT);
    compressors.extend(levels.map(|level| cache::take(level, 15).expect("no memory")));
    let taken = (private_memory() - before) / COUNT;
    let expected = NEW_SIZE - 8191..=NEW_SIZE;
    assert!(expected.contains(&taken), "{taken} bytes, not {expected:?}");
}

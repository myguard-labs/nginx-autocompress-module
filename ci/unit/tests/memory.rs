// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Compares the size that a compressor reports with what a new one takes.
//!
//! In a file of its own, because it measures the whole process: another test at the
//! same time would count too.

#![cfg(test)]

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "nothing is compressed here")]
mod codec;

use codec::gzip::NEW_SIZE;
use codec::{Codec, Encoder, Kind, Wrapper};

/// The private memory of this process in bytes, also what was not written to yet.
fn private_memory() -> usize {
    let status = std::fs::read_to_string("/proc/self/status").unwrap();
    let line = status.lines().find_map(|line| line.strip_prefix("VmData:"));
    let kib = line.unwrap().trim().strip_suffix(" kB").unwrap();
    kib.parse::<usize>().unwrap() * 1024
}

/// Fails if a compressor takes more than `size` says, for example after an update of
/// zlib-ng, or at least 8 KiB less. What malloc had free before makes the result up to
/// 2 KiB too low, so a change of a few KiB can go unseen.
#[test]
fn a_new_compressor_takes_its_size() {
    const COUNT: usize = 99;
    let mut compressors = Vec::with_capacity(7 * COUNT);
    // Room for the small block of each one, about 112 bytes, which `size` does not count.
    // Otherwise it depends on what the program did before whether they need new pages.
    drop(Vec::<u8>::with_capacity(7 * COUNT * 128));
    for window in 9..=15 {
        let before = private_memory();
        // Every level the same number of times.
        let levels = (1..=9).cycle().take(COUNT);
        compressors.extend(levels.map(|level| {
            let kind = Kind {
                codec: Codec::Gzip,
                wrapper: Wrapper::Gzip,
                level,
                window,
            };
            Encoder::new(kind).expect("no memory")
        }));
        let taken = (private_memory() - before) / COUNT;
        let size = compressors[compressors.len() - 1].size();
        let expected = size - 8191..=size;
        assert!(
            expected.contains(&taken),
            "window {window}: {taken} bytes, not {expected:?}"
        );
    }
    assert_eq!(compressors[compressors.len() - 1].size(), NEW_SIZE);
}

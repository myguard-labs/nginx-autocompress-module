// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/cache.rs, the one part of the module that needs no nginx.
//!
//! They are in a crate of their own, because a test program of the module itself
//! does not link: only nginx has the functions that the filters call. Every test
//! names a change to cache.rs that makes it fail.

#![cfg(test)]

#[path = "../../../src/cache.rs"]
mod cache;

use cache::{Compressor, clear, put, take};
use flate2::{Decompress, FlushCompress, FlushDecompress, Status};

/// The idle compressors are per thread, and so is each test: all start empty.
const MAX_IDLE: usize = 8;

/// Text that compresses, with enough of it for several blocks.
fn text() -> Vec<u8> {
    (0..20_000u32)
        .flat_map(|n| format!("<p>{}</p>\n", n.wrapping_mul(2_654_435_761)).into_bytes())
        .collect()
}

fn compress(compressor: &mut Compressor, plain: &[u8]) -> Vec<u8> {
    let mut packed = Vec::with_capacity(plain.len() + 1024);
    let status = compressor
        .stream
        .compress_vec(plain, &mut packed, FlushCompress::Finish);
    assert!(matches!(status, Ok(Status::StreamEnd)), "{status:?}");
    packed
}

/// Unpacks exactly one complete gzip member.
fn gunzip(packed: &[u8], size: usize) -> Vec<u8> {
    let mut decoder = Decompress::new_gzip(15);
    let mut plain = Vec::with_capacity(size + 1);
    let status = decoder.decompress_vec(packed, &mut plain, FlushDecompress::Finish);
    assert!(matches!(status, Ok(Status::StreamEnd)), "{status:?}");
    assert_eq!(
        decoder.total_in(),
        packed.len() as u64,
        "data after the member"
    );
    plain
}

/// Fails if `take` ignores the level, or `put` drops the compressor.
#[test]
fn a_compressor_is_reused_for_its_own_level_only() {
    let (first, used) = take(2);
    assert!(!used);
    assert_eq!(put(first), 1);

    let (other, used) = take(3);
    assert!(!used, "level 3 got the compressor of level 2");
    let (same, used) = take(2);
    assert!(used);
    let (_, used) = take(2);
    assert!(!used, "one compressor was handed out twice");
    assert_eq!(put(other), 1);
    assert_eq!(put(same), 2);
}

/// Fails without the `rotate_right` in `put`, or with a rotation of all slots.
#[test]
fn the_compressor_that_is_idle_longest_makes_room() {
    let levels = 1..=MAX_IDLE as u32 + 1;
    let all: Vec<_> = levels.clone().map(|level| take(level).0).collect();
    let idle: Vec<_> = all.into_iter().map(put).collect();
    assert_eq!(idle, [1, 2, 3, 4, 5, 6, 7, 8, 8]);

    for level in levels.rev() {
        let (_, used) = take(level);
        assert_eq!(used, level != 1, "level {level}");
    }
}

/// Fails without the `reset` in `take`; at level 1 also without the loop before it.
#[test]
fn a_response_that_was_cut_off_leaves_nothing_behind() {
    let plain = text();
    for level in 1..=9 {
        for flush in [FlushCompress::None, FlushCompress::Sync] {
            for (input, room) in [(0, 0), (1, 100), (70_000, 100), (plain.len(), 5000)] {
                let (mut compressor, _) = take(level);
                let mut start = Vec::with_capacity(room);
                let status = compressor
                    .stream
                    .compress_vec(&plain[..input], &mut start, flush);
                assert!(matches!(status, Ok(Status::Ok | Status::BufError)));
                put(compressor);

                let (mut compressor, used) = take(level);
                assert!(used);
                let packed = compress(&mut compressor, &plain);
                assert!(
                    gunzip(&packed, plain.len()) == plain,
                    "level {level}, {flush:?} after {input} bytes in {room}"
                );
                let fresh = compress(&mut cache_miss(level), &plain);
                assert!(packed == fresh, "level {level}: output depends on the past");
                put(compressor);
            }
        }
    }
}

/// A compressor that no response used before.
fn cache_miss(level: u32) -> Compressor {
    std::thread::spawn(move || take(level).0).join().unwrap()
}

/// Fails if `clear` does nothing: a worker would end with its compressors.
#[test]
fn clear_frees_all() {
    put(take(2).0);
    put(take(3).0);
    clear();
    assert!(!take(2).1);
    assert_eq!(put(take(3).0), 1);
}

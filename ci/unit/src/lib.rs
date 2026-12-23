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

use cache::{Compressor, clear, idle, put, take};
use flate2::{Decompress, FlushCompress, FlushDecompress, Status};

/// The idle compressors are per thread, and so is each test: all start empty.
const MAX_IDLE: usize = 16;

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
    put(first);
    assert_eq!(idle(), 1);

    let (other, used) = take(3);
    assert!(!used, "level 3 got the compressor of level 2");
    let (same, used) = take(2);
    assert!(used);
    let (_, used) = take(2);
    assert!(!used, "one compressor was handed out twice");
    put(other);
    assert_eq!(idle(), 1);
    put(same);
    assert_eq!(idle(), 2);
}

/// Fails without the `rotate_right` in `put`, or with another limit than `MAX_IDLE`.
#[test]
fn the_compressor_that_is_idle_longest_makes_room() {
    // One more than the list holds. The levels tell which of them are left: the
    // one idle longest, then the next, then the rest.
    let levels = [3, 4].into_iter().chain([2; MAX_IDLE - 1]);
    let all: Vec<_> = levels.map(|level| take(level).0).collect();
    let counts: Vec<_> = all
        .into_iter()
        .map(|compressor| {
            put(compressor);
            idle()
        })
        .collect();
    let mut expected: Vec<_> = (1..=MAX_IDLE).collect();
    expected.push(MAX_IDLE);
    assert_eq!(counts, expected);

    assert!(!take(3).1, "the oldest one is still there");
    assert!(take(4).1, "more than one made room");
    for n in 1..MAX_IDLE {
        assert!(take(2).1, "compressor {n} of level 2");
    }
    assert!(!take(2).1);
}

/// The levels that the module asks for. Level 1 is not one of them: `take` would
/// have to finish a cut-off stream before `reset`, or the next one is corrupt.
const LEVELS: core::ops::RangeInclusive<u32> = 2..=9;

/// Fails without the `reset` in `take`.
#[test]
fn a_response_that_was_cut_off_leaves_nothing_behind() {
    let plain = text();
    for level in LEVELS {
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

/// Bytes that do not compress.
fn noise(len: usize) -> Vec<u8> {
    let mut seed = 1u64;
    (0..len)
        .map(|_| {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            (seed >> 24) as u8
        })
        .collect()
}

/// One way to get a response under way: the input goes in `piece` bytes at a time,
/// into outputs of `room` bytes, and nothing happens after `calls` calls.
#[derive(Clone, Copy, Debug)]
struct Cut {
    piece: usize,
    flush: FlushCompress,
    finish: bool,
    room: usize,
    calls: usize,
}

/// Compresses as `cut` says. Returns the output, and whether the stream ended.
fn feed(compressor: &mut Compressor, plain: &[u8], cut: Cut) -> (Vec<u8>, bool) {
    let mut out = vec![0; cut.room];
    let (mut packed, mut at) = (Vec::new(), 0usize);
    for _ in 0..cut.calls {
        let end = plain.len().min(at.saturating_add(cut.piece));
        let last = cut.finish && end == plain.len();
        let flush = if last {
            FlushCompress::Finish
        } else {
            cut.flush
        };
        let stream = &mut compressor.stream;
        let before = (stream.total_in(), stream.total_out());
        let status = stream.compress(&plain[at..end], &mut out, flush);
        at += (stream.total_in() - before.0) as usize;
        let produced = (stream.total_out() - before.1) as usize;
        packed.extend_from_slice(&out[..produced]);
        match status.expect("compression failed") {
            Status::StreamEnd => return (packed, true),
            _ if !cut.finish && at == plain.len() && produced < cut.room => break,
            _ => {}
        }
    }
    (packed, false)
}

/// Cuts responses off at many places, then compresses another body with the same
/// compressor. Fails without the `reset` in `take`, and at level 1 as it is.
#[test]
fn any_cut_off_response_leaves_correct_data() {
    let text = text();
    let noise = noise(70_000);
    // Text and noise in turns, for blocks of different kinds.
    let mixed: Vec<u8> = (text.chunks(3000).zip(noise.chunks(3000)))
        .flat_map(|(a, b)| [a, b].concat())
        .collect();
    let kinds = [&text, &noise, &mixed];
    let all = usize::MAX;
    let feeds = [
        (all, FlushCompress::None, false),
        (all, FlushCompress::Sync, false),
        (777, FlushCompress::Sync, false),
        (3000, FlushCompress::None, true),
    ];
    // A flush into under 7 bytes never ends, so those have a number of calls.
    let outputs = [(0, 1), (7, 3), (100, 1), (1024, all), (1 << 17, all)];
    // The next response: in one go or in flushed pieces.
    let whole = Cut {
        piece: all,
        flush: FlushCompress::Sync,
        finish: true,
        room: 1 << 17,
        calls: all,
    };
    let pieces = Cut {
        piece: 5000,
        ..whole
    };

    for level in LEVELS {
        // A used compressor can choose a few matches differently than a new one at
        // levels 2, 7 and 8. The data is right, but the bytes are not comparable.
        let same_bytes = !matches!(level, 2 | 7 | 8);
        let next = [&text[..40_000], &noise[..40_000], &mixed[..], &[]];
        let fresh: Vec<_> = next
            .iter()
            .map(|body| [whole, pieces].map(|how| feed(&mut cache_miss(level), body, how).0))
            .collect();
        let mut count = 0;
        for (kind, plain) in kinds.iter().enumerate() {
            for length in [0, 1, 300, 4097, 32_769, 70_000] {
                for (piece, flush, finish) in feeds {
                    for (room, calls) in outputs {
                        let cut = Cut {
                            piece,
                            flush,
                            finish,
                            room,
                            calls,
                        };
                        let (mut compressor, _) = take(level);
                        feed(&mut compressor, &plain[..length], cut);
                        put(compressor);

                        let (mut compressor, used) = take(level);
                        assert!(used);
                        let (body, how) = (count % next.len(), count / next.len() % 2);
                        count += 1;
                        let (packed, ended) =
                            feed(&mut compressor, next[body], [whole, pieces][how]);
                        let case = format!("level {level}, kind {kind}, {length} bytes, {cut:?}");
                        assert!(ended, "{case}");
                        assert!(gunzip(&packed, next[body].len()) == next[body], "{case}");
                        if same_bytes {
                            assert!(packed == fresh[body][how], "{case}: depends on the past");
                        }
                        put(compressor);
                    }
                }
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
    put(take(3).0);
    assert_eq!(idle(), 1);
}

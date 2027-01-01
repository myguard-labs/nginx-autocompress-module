// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! How the responses of a worker share its budget when Brotli runs at levels 10 and 11.
//!
//! There a step can take many times what the response has for itself, and gives it back when it
//! ends. A worker does one step at a time, so that part counts once: for the response with the
//! most of it. Every test names a change that makes it fail.

#![cfg(test)]

#[path = "../../../src/cache.rs"]
#[expect(dead_code, reason = "no compressor is kept here")]
mod cache;
#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "hardly anything is compressed here")]
mod codec;

#[cfg(feature = "brotli")]
use std::collections::HashSet;

#[cfg(feature = "brotli")]
use cache::Share;
use cache::{in_use, reserve};
use codec::Need;
#[cfg(feature = "brotli")]
use codec::{Codec, Encoder, Kind, Op, Wrapper};

#[cfg(feature = "brotli")]
const MIB: usize = 1024 * 1024;
/// So much that nothing is refused.
const PLENTY: usize = usize::MAX;

/// Brotli at this level, with a window of 512 KiB as with `autocompress on`.
#[cfg(feature = "brotli")]
fn brotli(level: i32) -> Kind {
    Kind {
        codec: Codec::Brotli,
        wrapper: Wrapper::None,
        level,
        window: 19,
    }
}

/// The same for a body of a known length, which gets a window of its size.
#[cfg(feature = "brotli")]
fn need(level: i32, length: usize) -> Need {
    let mut kind = brotli(level);
    let mut known = None;
    kind.fit(&mut known, length, true);
    kind.need(known)
}

/// A body in which the encoder finds nothing to copy: no four bytes come twice, no two come
/// twice close together, and no byte begins a word of Brotli's own dictionary.
#[cfg(feature = "brotli")]
fn without_copies(length: usize) -> Vec<u8> {
    let mut seed = 1_u64;
    let mut seen = HashSet::new();
    let mut body = Vec::<u8>::with_capacity(length);
    while body.len() < length {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        let letter = (seed >> 24) as u8 % 96;
        let letter = if letter < 32 { letter } else { letter + 96 };
        let end = body.len();
        if end >= 3 {
            let near = &body[end.saturating_sub(80)..];
            let pair = [body[end - 1], letter];
            let four = [body[end - 3], body[end - 2], body[end - 1], letter];
            if near.windows(2).any(|two| two == pair) || !seen.insert(four) {
                continue;
            }
        }
        body.push(letter);
    }
    body
}

/// Fails if a body without copies counts for less than its longest meta-block. The library
/// ends one early when it has literals for an eighth of it, but it only counts literals that a
/// copy follows (`last_insert_len_` in its encode.c). Without any copy a meta-block goes on for
/// two windows, or 128 KiB if those are less: here the encoder shows how long that is.
#[test]
#[cfg(feature = "brotli")]
fn a_body_without_copies_counts_with_its_longest_meta_block() {
    /// `ClusterBlocks()` takes at most this for a byte, and the fixed tables come on top.
    const EACH: usize = 1700;
    const FIXED: usize = 512 * 1024;
    let body = without_copies(MIB + (64 << 10));
    for (level, window, longest) in [
        (10, 14, 128 << 10),
        (10, 16, 128 << 10),
        (10, 17, 256 << 10),
        (10, 19, MIB),
        (11, 16, 128 << 10),
    ] {
        let kind = Kind {
            window,
            ..brotli(level)
        };
        let case = format!("level {level}, window {window}");
        let mut encoder = Encoder::new(kind).expect("no compressor");
        let mut out = vec![0; 1 << 16];
        let mut read = 0;
        loop {
            let piece = &body[read..read + (16 << 10)];
            let step = encoder.step(piece, &mut out, Op::Run).expect("no step");
            read += step.read;
            if step.written > 0 {
                break;
            }
        }
        assert_eq!(read, longest, "{case}: where the first meta-block ends");

        let most = EACH * longest + FIXED;
        for codec in [Codec::Brotli, Codec::BrotliDictionary] {
            let kind = Kind { codec, ..kind };
            for length in [None, Some(longest), Some(longest + 1)] {
                let passing = kind.need(length.map(|n| n as u64)).passing;
                assert_eq!(passing, most, "{case}, {codec:?}, {length:?}");
            }
            let less = kind.need(Some(longest as u64 - 1)).passing;
            assert_eq!(less, most - EACH, "{case}, {codec:?}, one byte less");
        }
    }
    // The figure in bytes, for `autocompress on` and a body of unknown length.
    assert_eq!(brotli(10).need(None).passing, 1_783_103_488);
}

/// Fails if the passing part of the longest meta-block is more than a number holds on a 32-bit
/// system, and comes out as a small one.
#[test]
#[cfg(feature = "brotli")]
fn the_passing_part_never_wraps() {
    let kind = Kind {
        window: 24,
        ..brotli(10)
    };
    let most = 1700 * (16_u64 << 20) + (512 << 10);
    assert_eq!(kind.need(None).passing as u64, most.min(usize::MAX as u64));
}

/// Fails when Cargo.lock has another Brotli than the one whose source `most_passing()` in
/// src/codec/brotli.rs was derived from. Compare what its comment names with the new source
/// (brotli/c/enc: metablock.c, cluster_inc.h, block_splitter_inc.h, quality.h, encode.c), correct
/// the bound if it changed, and only then the version here and there.
#[test]
fn the_bound_is_for_this_version_of_brotli() {
    const COMPARED: &str = "0.2.5";
    let lock = concat!(env!("CARGO_MANIFEST_DIR"), "/../../Cargo.lock");
    let lock = std::fs::read_to_string(lock).expect("no Cargo.lock");
    let versions: Vec<_> = lock
        .split("[[package]]")
        .filter(|package| package.contains("\nname = \"brotlic-sys\"\n"))
        .filter_map(|package| package.split("version = \"").nth(1)?.split('"').next())
        .collect();
    assert_eq!(versions, [COMPARED], "see the comment of this test");
}

/// Fails if levels 10 and 11 take a longer body than what is sure to fit, or refuse a shorter
/// one, with the default of `autocompress_memory` and nothing else under way.
#[test]
#[cfg(feature = "brotli")]
fn the_longest_bodies_that_fit_in_64_mib() {
    for (level, longest) in [(10, 32_510), (11, 16_384)] {
        for length in 0..=2 * MIB {
            let fits = reserve(need(level, length), 64 * MIB).is_some();
            assert_eq!(fits, length <= longest, "level {level}, {length} bytes");
        }
        assert!(reserve(brotli(level).need(None), 64 * MIB).is_none());
    }
    assert_eq!(in_use(), 0);
}

/// Fails if what a step gives back counts for no response, or for each of them.
#[test]
#[cfg(feature = "brotli")]
fn two_responses_count_the_passing_part_once() {
    let (small, large) = (need(10, 8192), need(10, 32_510));
    assert!(small.own < large.own && 0 < small.passing && small.passing < large.passing);
    let both = small.own + large.own + large.passing;
    // In either order: the new one has the most of it, or the one that is there.
    for [first, second] in [[small, large], [large, small]] {
        let one = reserve(first, PLENTY).expect("plenty of room");
        assert_eq!(in_use(), first.own + first.passing);
        assert!(reserve(second, both - 1).is_none(), "a byte too few");
        assert_eq!(in_use(), first.own + first.passing);
        let two = reserve(second, both).expect("room for both");
        assert_eq!(in_use(), both);
        assert_eq!((one.get(), two.get()), (first.own, second.own));
    }
    assert_eq!(in_use(), 0);
}

/// Fails if the end of a response takes the passing part of another one with it, or leaves its
/// own behind.
#[test]
#[cfg(feature = "brotli")]
fn the_end_of_the_larger_gives_its_passing_part_back() {
    let (small, large) = (need(10, 8192), need(10, 32_510));
    let one = reserve(small, PLENTY).expect("plenty of room");
    let two = reserve(large, PLENTY).expect("plenty of room");
    let three = reserve(large, PLENTY).expect("plenty of room");
    assert_eq!(in_use(), small.own + 2 * large.own + large.passing);
    drop(two);
    // The third has as much of it.
    assert_eq!(in_use(), small.own + large.own + large.passing);
    drop(three);
    assert_eq!(in_use(), small.own + small.passing);
    // The end of one with less of it changes only what that has for itself.
    let four = reserve(large, PLENTY).expect("plenty of room");
    drop(one);
    assert_eq!(in_use(), large.own + large.passing);
    drop(four);
    assert_eq!(in_use(), 0);
}

/// Fails if a response loses its memory, or gets some of the other, when a change is refused.
#[test]
#[cfg(feature = "brotli")]
fn a_refused_change_keeps_the_share() {
    let (small, large) = (need(10, 8192), need(10, 32_510));
    let mut share = reserve(small, PLENTY).expect("plenty of room");
    let used = small.own + small.passing;
    assert!(!share.change(large, large.own + large.passing - 1));
    assert_eq!((share.get(), in_use()), (small.own, used));
    // It still has its place for the passing part: a second one adds only its own.
    let other = reserve(small, used + small.own).expect("room for its own");
    assert_eq!(in_use(), used + small.own);
    drop(other);
    // The boundary, and back to less where even that is above the budget.
    assert!(share.change(large, large.own + large.passing));
    assert_eq!(in_use(), large.own + large.passing);
    assert!(share.change(small, 0));
    assert_eq!((share.get(), in_use()), (small.own, used));
    drop(share);
    assert_eq!(in_use(), 0);
}

/// As src/filter.rs does when the body turns out to have this length and could have this level.
#[cfg(feature = "brotli")]
fn settle(kind: &mut Kind, share: &mut Share, level: i8, length: usize, budget: usize) {
    share.settle(kind, &mut None, Some(level), length, true, budget);
}

/// Fails if a body of unknown length gets level 10 without room for its passing part, or with
/// more for itself than it began with, or if it does not get it where there is room.
#[test]
#[cfg(feature = "brotli")]
fn a_short_body_gets_level_10_only_if_the_worker_has_room() {
    let (first, short) = (brotli(5), need(10, 8192));
    let before = first.need(None);
    assert!(before.passing == 0 && short.own < before.own);
    let used = short.own + short.passing;

    // Refused: it stays at its level, but counts only for a body of this length.
    let less = need(5, 8192);
    assert!(less.own < before.own);
    let mut kind = first;
    let mut share = reserve(before, PLENTY).expect("plenty of room");
    settle(&mut kind, &mut share, 10, 8192, used - 1);
    assert_eq!((kind.level, share.get()), (5, less.own), "a byte too few");
    assert_eq!(in_use(), less.own);
    drop(share);

    let mut kind = first;
    let mut share = reserve(before, PLENTY).expect("plenty of room");
    settle(&mut kind, &mut share, 10, 8192, used);
    assert_eq!((kind.level, share.get()), (10, short.own), "just enough");
    assert_eq!(in_use(), used);

    // For the next one the passing part is there already. So the worker needs less with it at
    // level 10 than before, and that is always allowed, also in a budget that is full.
    let mut kind = first;
    let mut next = reserve(before, PLENTY).expect("plenty of room");
    settle(&mut kind, &mut next, 10, 8192, used);
    assert_eq!((kind.level, next.get()), (10, short.own), "the second");
    assert_eq!(in_use(), used + short.own);

    // Room in the worker is not enough for one that would have more for itself.
    let mut kind = brotli(0);
    let least = kind.need(None);
    assert!(least.own < short.own);
    let mut last = reserve(least, PLENTY).expect("plenty of room");
    settle(&mut kind, &mut last, 10, 8192, PLENTY);
    assert_eq!(
        (kind.level, last.get()),
        (0, need(0, 8192).own),
        "more for itself"
    );

    drop((share, next, last));
    assert_eq!(in_use(), 0);
}

/// Fails if a change of a response with a small passing part leaves out the larger one of
/// another response, so that the worker gets more than its budget.
#[test]
fn a_change_counts_the_passing_part_of_a_larger_one() {
    let small = Need {
        own: 100,
        passing: 10,
    };
    let large = Need {
        own: 1000,
        passing: 500,
    };
    let mut one = reserve(small, PLENTY).expect("plenty of room");
    let two = reserve(large, PLENTY).expect("plenty of room");
    let more = Need { own: 300, ..small };
    let used = more.own + large.own + large.passing;
    assert!(!one.change(more, used - 1), "a byte too few");
    assert!(one.change(more, used));
    assert_eq!(in_use(), used);
    drop((one, two));
    assert_eq!(in_use(), 0);
}

/// Fails if the end of a worker takes the passing part of a response that is still under way.
#[test]
fn clear_keeps_the_passing_part_of_a_response_under_way() {
    let need = Need {
        own: 100,
        passing: 500,
    };
    let share = reserve(need, PLENTY).expect("plenty of room");
    cache::clear();
    assert_eq!(in_use(), need.own + need.passing);
    drop(share);
    assert_eq!(in_use(), 0);
}

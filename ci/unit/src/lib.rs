// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/cache.rs and src/codec/, which need no nginx.
//!
//! They are in a crate of their own, because a test program of the module itself
//! does not link: only nginx has the functions that the filters call. Every test
//! names a change that makes it fail.

#![cfg(test)]

#[path = "../../../src/cache.rs"]
mod cache;
#[path = "../../../src/codec/mod.rs"]
mod codec;

mod brotli;
mod contract;
mod zstd;

use cache::{Compressor, clear, idle, memory, put};
use codec::{Codec, Kind, Op, Step, Wrapper};
use flate2::{Decompress, FlushDecompress, Status};

fn take(level: u32) -> (Compressor, bool) {
    take_window(level, 15)
}

fn take_window(level: u32, window: u8) -> (Compressor, bool) {
    cache::take(gzip_kind(level, window)).expect("no memory")
}

fn gzip_kind(level: u32, window: u8) -> Kind {
    Kind {
        codec: Codec::Gzip,
        wrapper: Wrapper::Gzip,
        level,
        window,
    }
}

/// The same for deflate.
fn zlib_kind(level: u32, window: u8) -> Kind {
    Kind {
        wrapper: Wrapper::Zlib,
        ..gzip_kind(level, window)
    }
}

/// The idle compressors are per thread, and so is each test: all start empty.
const MAX_IDLE: usize = 16;
/// One compressor at most is freed per this many responses.
const FREE_EVERY: usize = 1024;

/// Text that compresses, with enough of it for several blocks.
fn text() -> Vec<u8> {
    (0..20_000u32)
        .flat_map(|n| format!("<p>{}</p>\n", n.wrapping_mul(2_654_435_761)).into_bytes())
        .collect()
}

/// One step with this much room. Returns its output too.
fn step(compressor: &mut Compressor, input: &[u8], room: usize, op: Op) -> (Step, Vec<u8>) {
    let mut out = vec![0; room];
    let result = compressor.encoder.step(input, &mut out, op);
    let step = result.expect("compression failed");
    out.truncate(step.written);
    (step, out)
}

fn compress(compressor: &mut Compressor, plain: &[u8]) -> Vec<u8> {
    // Level 1 makes up to 9 bits of a byte.
    let room = plain.len() * 9 / 8 + 1024;
    let (step, packed) = step(compressor, plain, room, Op::End);
    assert!(step.done, "{step:?}");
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
    put(first, true);
    assert_eq!(idle(), 1);

    let (other, used) = take(3);
    assert!(!used, "level 3 got the compressor of level 2");
    let (same, used) = take(2);
    assert!(used);
    let (_, used) = take(2);
    assert!(!used, "one compressor was handed out twice");
    put(other, true);
    assert_eq!(idle(), 1);
    put(same, true);
    assert_eq!(idle(), 2);
}

/// Fails if `take` ignores the window: a client could not unpack the body.
#[test]
fn a_compressor_is_reused_for_its_own_window_only() {
    for (idle_before, window) in WINDOWS.enumerate() {
        let (compressor, used) = take_window(2, window);
        assert!(!used, "window {window} got the compressor of another one");
        put(compressor, true);
        assert_eq!(idle(), idle_before + 1);
    }
    for window in WINDOWS {
        assert!(take_window(2, window).1, "window {window}");
        assert!(!take_window(2, window).1, "window {window}, twice");
    }
    assert_eq!(idle(), 0);
}

/// Fails if `take` ignores the wrapper: the client would get a gzip body as deflate, or the
/// other way round. A reset keeps the wrapper of a compressor.
#[test]
fn a_compressor_is_reused_for_its_own_wrapper_only() {
    let plain = &text()[..5000];
    let take = |kind| cache::take(kind).expect("no memory");
    for round in 0..2 {
        let (mut gzip, used) = take(gzip_kind(2, 15));
        assert_eq!(used, round == 1, "gzip, round {round}");
        assert_eq!(gunzip(&compress(&mut gzip, plain), plain.len()), plain);
        if round == 0 {
            // Idle while the other kind is asked for.
            put(gzip, true);
        }

        let (mut zlib, used) = take(zlib_kind(2, 15));
        assert_eq!(used, round == 1, "zlib, round {round}");
        let packed = compress(&mut zlib, plain);
        let mut unpacked = Vec::with_capacity(plain.len() + 1);
        let mut decoder = Decompress::new_with_window_bits(true, 15);
        let status = decoder.decompress_vec(&packed, &mut unpacked, FlushDecompress::Finish);
        assert!(matches!(status, Ok(Status::StreamEnd)), "{status:?}");
        assert_eq!(unpacked, plain);
        put(zlib, true);
    }
    // The gzip one of the second round was not given back.
    assert_eq!(idle(), 1);
    assert!(!take(gzip_kind(2, 15)).1, "deflate's compressor for gzip");
}

/// Unpacks a gzip member with a window of 2 to the power of `window` bytes, one byte at a
/// time: zlib-ng can also look back in the output of the same call, however small the
/// window. None if the member needs a larger window.
fn gunzip_in_window(packed: &[u8], window: u8) -> Option<Vec<u8>> {
    let mut decoder = Decompress::new_gzip(window);
    let (mut plain, mut byte) = (Vec::new(), [0]);
    loop {
        let rest = &packed[decoder.total_in() as usize..];
        let status = decoder.decompress(rest, &mut byte, FlushDecompress::None);
        if decoder.total_out() as usize > plain.len() {
            plain.push(byte[0]);
        }
        match status {
            Ok(Status::StreamEnd) => return Some(plain),
            Ok(Status::Ok) => {}
            Ok(Status::BufError) => panic!("the member is cut off"),
            Err(_) => return None,
        }
    }
}

/// Fails if `take` does not pass the window on, or if zlib-ng looks further back than
/// that at some level.
#[test]
fn the_output_needs_no_larger_window() {
    // For each window something that comes back just inside it, and just outside it.
    let noise = noise(33_000);
    let mut plain = text()[..20_000].to_vec();
    for window in WINDOWS {
        for distance in [(1 << window) - 300, (1 << window) + 10] {
            plain.extend_from_slice(&noise[..distance]);
            plain.extend_from_slice(&noise[..distance]);
        }
    }
    for level in LEVELS {
        let mut larger = usize::MAX;
        for window in WINDOWS {
            let (mut compressor, _) = take_window(level, window);
            for _ in 0..2 {
                let packed = compress(&mut compressor, &plain);
                let unpacked = gunzip_in_window(&packed, window);
                assert!(unpacked.as_ref() == Some(&plain), "level {level}, {window}");
                if window > 9 {
                    let unpacked = gunzip_in_window(&packed, window - 1);
                    assert!(unpacked.is_none(), "level {level}: {window} is not used");
                }
                compressor.encoder.reset();
                assert!(packed.len() <= larger, "level {level}, {window}");
                larger = packed.len();
            }
        }
    }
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
            put(compressor, true);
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

/// Has one response of each level under way at once. Returns how many compressors
/// were created for them.
fn at_once(levels: &[u32]) -> usize {
    let taken: Vec<_> = levels.iter().map(|&level| take(level)).collect();
    let created = taken.iter().filter(|(_, used)| !used).count();
    for (compressor, _) in taken {
        put(compressor, true);
    }
    created
}

/// Fails if nothing is freed, if more than one is freed at once, or if one is freed
/// that was in use during the last `FREE_EVERY` responses.
#[test]
fn compressors_of_a_peak_are_freed_one_at_a_time() {
    assert_eq!(at_once(&[2; MAX_IDLE]), MAX_IDLE);
    let mut freed_at = Vec::new();
    for response in MAX_IDLE + 1..=(MAX_IDLE + 2) * FREE_EVERY {
        let before = idle();
        assert_eq!(at_once(&[2]), 0, "response {response}");
        match before - idle() {
            0 => {}
            1 => freed_at.push(response),
            n => panic!("response {response} freed {n}"),
        }
    }
    // The peak is part of the first FREE_EVERY, so those free nothing.
    let expected: Vec<_> = (2..=MAX_IDLE).map(|n| n * FREE_EVERY).collect();
    assert_eq!(freed_at, expected);
    assert_eq!(idle(), 1);
}

/// Fails if `put` frees a compressor without a look at when it was last used.
#[test]
fn a_steady_load_creates_no_more_compressors() {
    let mut created = 0;
    for _ in 0..4 * FREE_EVERY / MAX_IDLE {
        created += at_once(&[2; MAX_IDLE]);
    }
    assert_eq!(created, MAX_IDLE);
}

/// Fails if a compressor is freed that was idle for less than `FREE_EVERY` responses.
#[test]
fn a_load_that_goes_up_and_down_creates_no_more_compressors() {
    let mut created = 0;
    let mut responses = 0;
    // 4 at once, and 16 at once every 900 responses or so.
    while responses < 20 * FREE_EVERY {
        created += at_once(&[2; MAX_IDLE]);
        responses += MAX_IDLE;
        for _ in 0..220 {
            created += at_once(&[2; 4]);
            responses += 4;
        }
    }
    assert_eq!(created, MAX_IDLE);
}

/// Fails if only compressors of the level in use are freed, or not the one idle longest.
#[test]
fn compressors_of_a_level_out_of_use_are_freed_first() {
    let mut peak = [3; MAX_IDLE];
    peak[MAX_IDLE / 2..].fill(2);
    // Both levels in use: nothing is freed.
    let rounds = 4 * FREE_EVERY / MAX_IDLE;
    let created: usize = (0..rounds).map(|_| at_once(&peak)).sum();
    assert_eq!(created, MAX_IDLE);

    // Then only level 2, as many at once as before: all of level 3 go, none of level 2.
    let half = &peak[MAX_IDLE / 2..];
    let rounds = (MAX_IDLE / 2 + 1) * FREE_EVERY / half.len();
    let created: usize = (0..rounds).map(|_| at_once(half)).sum();
    assert_eq!(created, 0);
    assert_eq!(idle(), half.len());
    assert!(!take(3).1, "a compressor of level 3 is still there");
}

/// Fails if `put` makes room in a full list before it frees one: two would go.
#[test]
fn a_full_list_loses_only_one() {
    at_once(&[2; MAX_IDLE]);
    for _ in MAX_IDLE..2 * FREE_EVERY - 1 {
        at_once(&[2]);
    }
    assert_eq!(idle(), MAX_IDLE);
    // The response that frees one, with a compressor that is not from the list.
    assert_eq!(at_once(&[3]), 1);
    assert_eq!(idle(), MAX_IDLE);
}

/// Fails if `memory` counts compressors instead of their bytes, or one that is in use.
#[test]
fn the_memory_of_idle_compressors_is_counted_in_bytes() {
    assert_eq!(memory(), 0);
    let (small, large) = (take_window(2, 9).0, take_window(2, 15).0);
    let sizes = (small.encoder.size(), large.encoder.size());
    assert_eq!(memory(), 0);
    put(small, true);
    assert_eq!(memory(), sizes.0);
    put(large, true);
    assert_eq!(memory(), sizes.0 + sizes.1);
    let _small = take_window(2, 9);
    assert_eq!(memory(), sizes.1);
    // A full list: the large one makes room.
    let all: Vec<_> = (0..MAX_IDLE).map(|_| take_window(3, 9).0).collect();
    all.into_iter().for_each(|c| put(c, true));
    assert_eq!(memory(), MAX_IDLE * sizes.0);
    clear();
    assert_eq!(memory(), 0);
}

const LEVELS: core::ops::RangeInclusive<u32> = 1..=9;
/// What nginx allows for `gzip_window`: 512 bytes to 32 KiB.
const WINDOWS: core::ops::RangeInclusive<u8> = 9..=15;

/// Whether `put` keeps a compressor of this level: at level 1, `reset` is not enough
/// after a stream that did not end.
fn kept(level: u32, ended: bool) -> bool {
    level != 1 || ended
}

/// Fails without the `reset` in `take`.
#[test]
fn a_response_that_was_cut_off_leaves_nothing_behind() {
    let plain = text();
    for (level, window) in LEVELS.flat_map(|level| [9, 12, 15].map(|w| (level, w))) {
        for op in [Op::Run, Op::Flush] {
            for (input, room) in [(0, 0), (1, 100), (70_000, 100), (plain.len(), 5000)] {
                let (mut compressor, _) = take_window(level, window);
                step(&mut compressor, &plain[..input], room, op);
                put(compressor, false);

                let (mut compressor, used) = take_window(level, window);
                assert_eq!(used, kept(level, false));
                let packed = compress(&mut compressor, &plain);
                assert!(
                    gunzip(&packed, plain.len()) == plain,
                    "level {level}, window {window}, {op:?} after {input} bytes in {room}"
                );
                let fresh = compress(&mut cache_miss(level, window), &plain);
                assert!(
                    packed == fresh,
                    "level {level}, window {window}: output depends on the past"
                );
                put(compressor, true);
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
    op: Op,
    finish: bool,
    room: usize,
    calls: usize,
}

/// Compresses as `cut` says. Returns the output, and whether the stream ended.
fn feed(compressor: &mut Compressor, plain: &[u8], cut: Cut) -> (Vec<u8>, bool) {
    let (mut packed, mut at) = (Vec::new(), 0usize);
    let mut end = plain.len().min(cut.piece);
    for _ in 0..cut.calls {
        let last = cut.finish && end == plain.len();
        let op = if last { Op::End } else { cut.op };
        let (step, out) = step(compressor, &plain[at..end], cut.room, op);
        at += step.read;
        packed.extend_from_slice(&out);
        if step.done && op == Op::End {
            return (packed, true);
        }
        if step.done {
            if !cut.finish && at == plain.len() {
                break;
            }
            end = plain.len().min(at.saturating_add(cut.piece));
        }
    }
    (packed, false)
}

/// Cuts responses off at many places, then compresses another body with the same
/// compressor. Fails without the `reset` in `take`, and if `put` ignores `ended`.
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
        (all, Op::Run, false),
        (all, Op::Flush, false),
        (777, Op::Flush, false),
        (3000, Op::Run, true),
    ];
    // The room for the output of a step, and the number of steps.
    let outputs = [(0, 1), (7, 3), (100, 1), (1024, all), (1 << 17, all)];
    // The next response: in one go or in flushed pieces.
    let whole = Cut {
        piece: all,
        op: Op::Flush,
        finish: true,
        room: 1 << 17,
        calls: all,
    };
    let pieces = Cut {
        piece: 5000,
        ..whole
    };

    for (level, window) in LEVELS.flat_map(|level| [9, 15].map(|w| (level, w))) {
        // A used compressor can choose a few matches differently than a new one at
        // levels 2, 7 and 8. The data is right, but the bytes are not comparable.
        let same_bytes = !matches!(level, 2 | 7 | 8);
        let next = [&text[..40_000], &noise[..40_000], &mixed[..], &[]];
        let fresh: Vec<_> = next
            .iter()
            .map(|body| {
                [whole, pieces].map(|how| feed(&mut cache_miss(level, window), body, how).0)
            })
            .collect();
        let mut count = 0;
        for (kind, plain) in kinds.iter().enumerate() {
            for length in [0, 1, 300, 4097, 32_769, 70_000] {
                for (piece, op, finish) in feeds {
                    for (room, calls) in outputs {
                        let cut = Cut {
                            piece,
                            op,
                            finish,
                            room,
                            calls,
                        };
                        let (mut compressor, _) = take_window(level, window);
                        let (_, ended) = feed(&mut compressor, &plain[..length], cut);
                        put(compressor, ended);

                        let (mut compressor, used) = take_window(level, window);
                        assert_eq!(used, kept(level, ended));
                        let (body, how) = (count % next.len(), count / next.len() % 2);
                        count += 1;
                        let (packed, ended) =
                            feed(&mut compressor, next[body], [whole, pieces][how]);
                        let case = format!(
                            "level {level}, window {window}, kind {kind}, {length} bytes, {cut:?}"
                        );
                        assert!(ended, "{case}");
                        assert!(gunzip(&packed, next[body].len()) == next[body], "{case}");
                        if same_bytes {
                            assert!(packed == fresh[body][how], "{case}: depends on the past");
                        }
                        put(compressor, true);
                    }
                }
            }
        }
    }
}

/// Cuts a level 1 stream off after every byte of a small body, and after every byte
/// of its output, then compresses another body with what `take` gives. Fails if `put`
/// ignores `ended`: the next body does not unpack.
#[test]
fn a_level_1_stream_cut_off_anywhere_leaves_correct_data() {
    let text = text();
    let (body, next) = (&text[..1024], &text[5000..6024]);
    let size = compress(&mut cache_miss(1, 15), body).len();
    // The input, what to do with it, and the room for the output.
    let inputs =
        (0..=body.len()).flat_map(|n| [Op::Run, Op::Flush].map(|op| (&body[..n], op, 4096)));
    let outputs = (0..size).map(|room| (body, Op::End, room));
    let mut reused = 0;
    for (input, op, room) in inputs.chain(outputs) {
        let case = format!("{op:?} after {} bytes in {room}", input.len());
        let (mut compressor, _) = take(1);
        let (cut, _) = step(&mut compressor, input, room, op);
        assert!(op != Op::End || !cut.done, "{case}");
        put(compressor, false);

        let (mut compressor, used) = take(1);
        let packed = compress(&mut compressor, next);
        assert!(gunzip(&packed, next.len()) == next, "{case}");
        reused += u32::from(used);
        // This one did end, so the next round starts with it.
        put(compressor, true);
        assert_eq!(idle(), 1);
    }
    assert_eq!(reused, 0, "a compressor was kept");
}

/// A compressor that no response used before.
fn cache_miss(level: u32, window: u8) -> Compressor {
    std::thread::spawn(move || take_window(level, window).0)
        .join()
        .unwrap()
}

/// Fails if `clear` does nothing: a worker would end with its compressors.
#[test]
fn clear_frees_all() {
    put(take(2).0, true);
    put(take(3).0, true);
    clear();
    assert!(!take(2).1);
    put(take(3).0, true);
    assert_eq!(idle(), 1);
}

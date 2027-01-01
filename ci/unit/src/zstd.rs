// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/codec/zstd.rs. The decoder is that of libzstd.

use std::cell::RefCell;

use zstd_safe::{DCtx, DParameter, InBuffer, OutBuffer, get_error_name, get_frame_content_size};

use crate::cache::{self, Compressor, idle};
use crate::codec::{Codec, CodecError, Encoder, Kind, Op, Wrapper};
use crate::contract::{AMPLE, Outcome, check};
use crate::{Cut, feed, finish, noise, put, step, text};

/// Of each way that libzstd has to search, one level.
const LEVELS: [i32; 9] = [-7, -1, 1, 3, 5, 7, 13, 17, 19];

fn kind(level: i32, window: u8) -> Kind {
    Kind {
        codec: Codec::Zstd,
        wrapper: Wrapper::None,
        level,
        window,
    }
}

fn take(level: i32, window: u8) -> (Compressor, bool) {
    cache::take(kind(level, window), usize::MAX).expect("no compressor")
}

fn encoder(level: i32, window: u8) -> Encoder {
    Encoder::new(kind(level, window)).expect("no compressor")
}

#[test]
fn reuse_obeys_the_context_limit() {
    let kind = kind(3, 19);
    let (mut warm, reused) = cache::take(kind, usize::MAX).expect("no compressor");
    assert!(!reused);
    finish(&mut warm.encoder, &text(), 1024);
    let retained = warm.encoder.size();
    put(warm, true);

    let (fresh, reused) = cache::take(kind, retained - 1).expect("no compressor");
    assert!(!reused);
    assert!(fresh.encoder.size() < retained);
    assert_eq!(cache::memory(), retained);
    drop(fresh);

    let (cached, reused) = cache::take(kind, retained).expect("no compressor");
    assert!(reused);
    assert_eq!(cached.encoder.size(), retained);
    assert_eq!(cache::memory(), 0);
}

/// Unpacks as much of a frame as there is, as a client that keeps no more than 2 to the
/// power of `window` bytes. Also gives whether the frame is complete.
fn unpack_in_window(packed: &[u8], window: u8) -> Result<(Vec<u8>, bool), &'static str> {
    let mut decoder = DCtx::create();
    decoder
        .set_parameter(DParameter::WindowLogMax(window.into()))
        .map_err(get_error_name)?;
    unpack_with(decoder, packed)
}

pub fn unpack_with(mut decoder: DCtx, packed: &[u8]) -> Result<(Vec<u8>, bool), &'static str> {
    let mut input = InBuffer::around(packed);
    let (mut plain, mut piece) = (Vec::new(), vec![0; AMPLE]);
    loop {
        let mut output = OutBuffer::around(&mut piece[..]);
        let left = decoder
            .decompress_stream(&mut output, &mut input)
            .map_err(get_error_name)?;
        let written = output.pos();
        plain.extend_from_slice(&piece[..written]);
        if left == 0 {
            assert_eq!(input.pos(), packed.len(), "data after the frame");
            return Ok((plain, true));
        }
        if input.pos() == packed.len() && written < piece.len() {
            return Ok((plain, false));
        }
    }
}

fn unpack(packed: &[u8]) -> (Vec<u8>, bool) {
    unpack_in_window(packed, 23).expect("damaged output")
}

/// Fails if `step` takes a flush or an end for done while output is waiting.
#[test]
fn zstd_keeps_the_rules() {
    for (level, window) in LEVELS
        .iter()
        .flat_map(|level| [10, 19].map(|w| (*level, w)))
    {
        let new = || {
            let mut encoder = encoder(level, window);
            move |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op)
        };
        check(new, unpack);
    }
}

/// The same with one compressor for all bodies, after one that was cut off in a flush.
/// Fails without the reset of libzstd.
#[test]
fn a_reused_compressor_keeps_the_rules() {
    let text = text();
    for level in LEVELS {
        let encoder = RefCell::new(encoder(level, 23));
        let new = || {
            let mut used = encoder.borrow_mut();
            assert!(!used.step(&text, &mut [0; 9], Op::Flush).unwrap().done);
            used.reset();
            |input: &[u8], out: &mut [u8], op| -> Outcome {
                encoder.borrow_mut().step(input, out, op)
            }
        };
        check(new, unpack);
    }
}

/// Fails if `new` does not pass the window on.
#[test]
fn the_output_needs_no_larger_window() {
    for window in 10..=23 {
        // Something that comes back from just inside the window.
        let distance = (1 << window) - 300;
        let plain = noise(distance).repeat(2);
        for level in [-1, 1, 6] {
            let mut encoder = encoder(level, window);
            let mut packed = vec![0; AMPLE];
            // In two steps, or libzstd knows the length and may take a smaller window.
            let first = encoder.step(&plain[..1], &mut packed, Op::Run).unwrap();
            assert!(first.done);
            packed.truncate(first.written);
            packed.extend(finish(&mut encoder, &plain[1..], AMPLE));

            let case = format!("level {level}, window {window}");
            let unpacked = unpack_in_window(&packed, window);
            assert!(unpacked == Ok((plain.clone(), true)), "{case}");
            if window > 10 {
                let unpacked = unpack_in_window(&packed, window - 1);
                assert!(unpacked.is_err(), "{case}: the window is not used");
            }
        }
    }
}

/// Fails without the test in `new`: libzstd would take the nearest level, and a window that
/// RFC 9659 forbids.
#[test]
fn other_levels_and_windows_are_refused() {
    for (level, window) in [(-8, 19), (20, 19), (3, 9), (3, 24), (3, 255)] {
        assert!(
            Encoder::new(kind(level, window)).is_err(),
            "level {level}, window {window}"
        );
    }
    for (level, window) in [(-7, 10), (19, 23)] {
        assert!(
            Encoder::new(kind(level, window)).is_ok(),
            "level {level}, window {window}"
        );
    }
    assert!(Encoder::new(kind(i32::MIN, 19)).is_err());
    let gzip = Kind {
        wrapper: Wrapper::Gzip,
        ..kind(3, 19)
    };
    assert!(Encoder::new(gzip).is_err(), "zstd in a gzip wrapper");
}

/// Compresses a body in pieces of 1000 bytes. The end is a step of its own.
fn in_pieces(encoder: &mut Encoder, plain: &[u8]) -> Result<Vec<u8>, CodecError> {
    let (mut packed, mut out) = (Vec::new(), vec![0; AMPLE]);
    let pieces = plain.chunks(1000).map(|piece| (piece, Op::Run));
    for (piece, op) in pieces.chain([(&[][..], Op::End)]) {
        let step = encoder.step(piece, &mut out, op)?;
        assert!(step.done, "{step:?}");
        packed.extend_from_slice(&out[..step.written]);
    }
    Ok(packed)
}

/// The length of the body that the header of the frame gives.
fn length_in(packed: &[u8]) -> Option<u64> {
    get_frame_content_size(packed).expect("no header")
}

/// Fails if `set_length` does nothing, or if a reset keeps the length for the next body.
#[test]
fn an_announced_length_is_for_one_body() {
    let text = text();
    let mut encoder = encoder(3, 19);
    for length in [0, 1, 999, 5000, 100_000] {
        let plain = &text[..length];
        encoder.set_length(length as u64).unwrap();
        let packed = in_pieces(&mut encoder, plain).unwrap();
        assert_eq!(length_in(&packed), Some(length as u64));
        assert!(unpack(&packed) == (plain.to_vec(), true));

        encoder.reset();
        let plain = &text[..7000];
        let packed = in_pieces(&mut encoder, plain).unwrap();
        assert_eq!(length_in(&packed), None, "after {length}");
        assert!(unpack(&packed) == (plain.to_vec(), true));
        encoder.reset();
    }
}

/// Fails if an error of libzstd is dropped, or if a compressor cannot be used after one.
#[test]
fn a_wrong_length_gives_an_error() {
    let text = text();
    let plain = &text[..50_000];
    let mut encoder = encoder(3, 19);
    let expected = in_pieces(&mut encoder, plain).unwrap();
    for length in [0, 1, 1000, 49_999, 50_001, 1 << 20, 1 << 40] {
        encoder.reset();
        encoder.set_length(length).unwrap();
        let result = in_pieces(&mut encoder, plain);
        assert_eq!(result, Err(CodecError("Src size is incorrect")), "{length}");
        let mut out = [0; 100];
        assert!(encoder.step(plain, &mut out, Op::Run).is_err());

        encoder.reset();
        assert!(in_pieces(&mut encoder, plain).as_ref() == Ok(&expected));
    }

    // All of the body is here: its real length counts.
    encoder.reset();
    encoder.set_length(3).unwrap();
    let mut out = vec![0; AMPLE];
    let step = encoder.step(plain, &mut out, Op::End).unwrap();
    assert!(step.done && unpack(&out[..step.written]) == (plain.to_vec(), true));

    // Too late.
    encoder.reset();
    encoder.step(b"x", &mut out, Op::Run).unwrap();
    assert!(encoder.set_length(1).is_err());
}

/// Cuts responses off at many places, then compresses another body with the same
/// compressor. The output must be that of a new one, to the byte. Fails without the reset
/// of libzstd.
#[test]
fn a_response_that_was_cut_off_leaves_nothing_behind() {
    let text = text();
    let noise = noise(300_000);
    let next = [&text[..40_000], &noise[..40_000], &text[..200_000], &[]];
    let all = usize::MAX;
    let whole = Cut {
        piece: all,
        op: Op::Run,
        finish: true,
        room: 1 << 18,
        calls: all,
    };
    let pieces = Cut {
        piece: 5000,
        op: Op::Flush,
        ..whole
    };
    for (level, window) in [1, 3, 5, 7, 13, 19].map(|level| (level, 17 + level as u8 % 3)) {
        let fresh = next.map(|body| {
            [whole, pieces].map(|how| cache_miss(level, window, |fresh| feed(fresh, body, how).0))
        });
        let mut count = 0;
        for plain in [&text[..300_000], &noise] {
            for length in [0, 1, 4097, 131_072, 300_000] {
                for (piece, op, finish) in [
                    (all, Op::Run, false),
                    (777, Op::Flush, false),
                    (3000, Op::Run, true),
                ] {
                    for (room, calls) in [(0, 1), (7, 3), (1024, all), (1 << 18, all)] {
                        let cut = Cut {
                            piece,
                            op,
                            finish,
                            room,
                            calls,
                        };
                        let (mut compressor, _) = take(level, window);
                        let (_, ended) = feed(&mut compressor, &plain[..length], cut);
                        put(compressor, ended);
                        let (mut compressor, used) = take(level, window);
                        assert!(used, "a compressor was dropped");

                        let (body, how) = (count % next.len(), count / next.len() % 2);
                        count += 1;
                        let (packed, ended) =
                            feed(&mut compressor, next[body], [whole, pieces][how]);
                        let case =
                            format!("level {level}, {length} bytes, {cut:?}, body {body}, {how}");
                        assert!(ended && unpack(&packed).0 == next[body], "{case}");
                        assert!(packed == fresh[body][how], "{case}: depends on the past");
                        put(compressor, true);
                    }
                }
            }
        }
    }
}

/// Gives this work a compressor that no response used before: every thread has its own idle ones.
/// The compressor stays in its thread, because one for dcb may not go to another.
fn cache_miss<T: Send>(
    level: i32,
    window: u8,
    work: impl FnOnce(&mut Compressor) -> T + Send,
) -> T {
    let fresh = move || work(&mut take(level, window).0);
    std::thread::scope(|scope| scope.spawn(fresh).join()).unwrap()
}

/// Fails if `take` looks at the level and the window only.
#[test]
fn zstd_and_gzip_do_not_share_a_compressor() {
    put(crate::take_window(3, 15).0, true);
    let (mut zstd, used) = take(3, 15);
    assert!(!used, "zstd got the compressor of gzip");
    let (_, packed) = step(&mut zstd, b"text", AMPLE, Op::End);
    assert_eq!(unpack(&packed), (b"text".to_vec(), true));
    put(zstd, true);
    assert_eq!(idle(), 2);
    assert!(crate::take_window(3, 15).1);
    assert!(take(3, 15).1);
    assert_eq!(idle(), 0);
}

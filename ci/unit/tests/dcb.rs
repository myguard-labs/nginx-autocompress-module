// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Brotli with a dictionary: src/codec/brotli_dictionary.rs and src/codec/shared_brotli.rs. The
//! decoder is Google's.
//!
//! In a file of its own, because it also has to pass in a build without zstd. The rules for a
//! compressor are in ci/unit/src/brotli.rs, and the memory is in allocation.rs.

#![cfg(all(test, feature = "brotli"))]

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "only Brotli is here")]
mod codec;
#[path = "../src/undcb.rs"]
mod undcb;

use std::sync::{Arc, Weak};

use brotlic::encode::BrotliOperation;
use brotlic::{BrotliEncoderOptions, Quality, WindowSize};
use codec::brotli_dictionary::{Dictionary, LEVELS, WithDictionary};
use codec::{Codec, Encoder, Kind, Op, Step, Wrapper};
use sha2::{Digest, Sha256};
use undcb::{undcb, unpack};

/// Bytes that Brotli cannot shrink without a dictionary.
fn noise(length: usize) -> Vec<u8> {
    let mut seed = 1u64;
    let next = |_| {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        (seed >> 24) as u8
    };
    (0..length).map(next).collect()
}

/// Lines that are all different.
fn text(length: usize) -> Vec<u8> {
    let lines = (0..u32::MAX).flat_map(|n| {
        let number = n.wrapping_mul(2_654_435_761);
        format!("<p>{number}</p>\n").into_bytes()
    });
    lines.take(length).collect()
}

fn prepare(bytes: &Arc<Vec<u8>>) -> Dictionary {
    let hash = Sha256::digest(&bytes[..]).into();
    let made = Dictionary::prepare(bytes.clone(), hash, usize::MAX);
    made.expect("not prepared").expect("no room")
}

fn dictionary(bytes: &[u8]) -> Dictionary {
    prepare(&Arc::new(bytes.to_vec()))
}

fn encoder(dictionary: &Dictionary, level: i32, window: u8) -> WithDictionary {
    let mut encoder = WithDictionary::new(level, window).expect("no compressor");
    encoder.set_dictionary(dictionary).expect("no dictionary");
    encoder
}

/// Compresses all that is left of a body.
fn end(encoder: &mut WithDictionary, plain: &[u8]) -> Vec<u8> {
    finish(plain, |input, out, op| encoder.step(input, out, op))
}

fn finish(
    plain: &[u8],
    mut step: impl FnMut(&[u8], &mut [u8], Op) -> Result<Step, codec::CodecError>,
) -> Vec<u8> {
    let mut out = vec![0; plain.len() + plain.len() / 256 + 200];
    let (mut read, mut written) = (0, 0);
    loop {
        let step = step(&plain[read..], &mut out[written..], Op::End).expect("it fails");
        read += step.read;
        written += step.written;
        if step.done {
            assert_eq!(read, plain.len());
            out.truncate(written);
            return out;
        }
        assert!(step.read + step.written != 0, "no progress");
    }
}

fn br(plain: &[u8], level: i32, window: u8) -> Vec<u8> {
    let kind = Kind {
        codec: Codec::Brotli,
        wrapper: Wrapper::None,
        level,
        window,
    };
    let mut encoder = Encoder::new(kind).expect("no compressor");
    finish(plain, |input, out, op| encoder.step(input, out, op))
}

/// Fails if the prologue is wrong, if the encoder does not get the dictionary, or if a level
/// makes no use of it.
#[test]
fn a_body_has_the_hash_and_needs_the_dictionary() {
    let old = noise(100_000);
    let new = [&old[60_000..90_000], b"something new", &old[10_000..40_000]].concat();
    let shared = dictionary(&old);
    // Another one with the same length.
    let other: Vec<u8> = old.iter().map(|byte| !byte).collect();
    for (level, window) in LEVELS.flat_map(|level| [10, 16, 24].map(|w| (level, w))) {
        let case = format!("level {level}, window {window}");
        let packed = end(&mut encoder(&shared, level, window), &new);
        assert_eq!(packed[..4], [0xff, 0x44, 0x43, 0x42]);
        assert_eq!(packed[4..36], Sha256::digest(&old)[..]);
        assert!(packed.len() < 600, "{case}: {} bytes", packed.len());
        assert!(undcb(&packed, &old) == Ok((new.clone(), true)), "{case}");

        assert_eq!(undcb(&packed, &other), Err("another dictionary"));
        // Brotli itself has no checksum: it makes something else of it, or an error.
        for wrong in [&other[..], &old[1..], &[]] {
            let unpacked = unpack(&packed[36..], wrong);
            assert!(unpacked != Ok((new.clone(), true)), "{case}");
        }
    }
}

/// Fails if the encoder reaches only as far back as its window, or if the client does.
#[test]
fn a_small_window_reaches_the_whole_dictionary() {
    let old = noise(5 << 20);
    let shared = dictionary(&old);
    for level in LEVELS {
        // Its start, when the window is already full of something else.
        let new = [&old[old.len() - 3000..], &old[..3000]].concat();
        let packed = end(&mut encoder(&shared, level, 10), &new);
        assert!(packed.len() < 100, "level {level}: {} bytes", packed.len());
        assert!(undcb(&packed, &old) == Ok((new, true)), "level {level}");
    }
}

/// The least and the most that it takes. Eight bytes are the first that the library can look up.
#[test]
fn dictionaries_of_any_size_are_safe() {
    let new = text(3000);
    for length in [1, 7, 8, 9, 3000] {
        let shared = dictionary(&new[..length]);
        for level in LEVELS {
            let packed = end(&mut encoder(&shared, level, 16), &new);
            let unpacked = undcb(&packed, &new[..length]);
            assert!(
                unpacked == Ok((new.clone(), true)),
                "level {level}, {length} bytes"
            );
        }
    }
    let most = 48 << 20;
    for length in [0, most + 1] {
        let refused = Dictionary::prepare(Arc::new(vec![0; length]), [0; 32], usize::MAX);
        assert!(refused.is_err(), "{length} bytes");
    }
    let mut old = vec![0; most];
    let start = noise(3000);
    old[..3000].copy_from_slice(&start);
    let packed = end(&mut encoder(&dictionary(&old), 5, 24), &start);
    assert!(packed.len() < 100, "{} bytes", packed.len());
    assert!(undcb(&packed, &old) == Ok((start, true)));
}

/// Fails if the table can take more than it may, or if there has to be much more room than it
/// takes. The library makes other tables from 2 MiB on.
#[test]
fn a_dictionary_without_room_is_left_out() {
    let noise = noise((4 << 20) + 1);
    for length in [100, 50_000, 2 << 20, (2 << 20) + 1, 4 << 20, (4 << 20) + 1] {
        let bytes = Arc::new(noise[..length].to_vec());
        let size = prepare(&bytes).size();
        let with = |room| Dictionary::prepare(bytes.clone(), [0; 32], room).unwrap();
        assert!(with(size - 1).is_none(), "{length} bytes");
        assert!(with(size + (16 << 10)).is_some(), "{length} bytes");
    }
}

#[test]
fn other_levels_and_windows_are_refused() {
    for (level, window) in [
        (4, 19),
        (0, 19),
        (-5, 19),
        (11, 19),
        (12, 19),
        (i32::MIN, 19),
        (5, 9),
        (5, 25),
    ] {
        let result = WithDictionary::new(level, window);
        assert!(result.is_err(), "level {level}, window {window}");
    }
}

/// One table for all: the encoders run at the same time, at every level. Fails if one of them
/// changes it.
#[test]
fn encoders_share_a_dictionary() {
    let old = text(200_000);
    let shared = dictionary(&old);
    let bodies: Vec<_> = LEVELS
        .map(|level| {
            let start = 10_000 * level as usize;
            (level, old[start..start + 40_000].to_vec())
        })
        .collect();
    let mut encoders: Vec<_> = LEVELS.map(|level| encoder(&shared, level, 18)).collect();
    let mut packed = vec![Vec::new(); bodies.len()];
    for at in (0..30_000).step_by(10_000) {
        for (n, (_, body)) in bodies.iter().enumerate() {
            let mut out = vec![0; 20_000];
            let step = encoders[n].step(&body[at..at + 10_000], &mut out, Op::Flush);
            let step = step.unwrap();
            assert!(step.done);
            packed[n].extend_from_slice(&out[..step.written]);
        }
    }
    for (n, (level, body)) in bodies.iter().enumerate() {
        packed[n].extend(end(&mut encoders[n], &body[30_000..]));
        assert!(
            undcb(&packed[n], &old) == Ok((body.clone(), true)),
            "level {level}"
        );
    }
}

/// Google's decoder can ask for more input while it still has output. Fails if `undcb` stops
/// there, or if the flush itself is not complete: more goes in than one step reads, and more
/// comes out than `undcb` has room for at a time.
#[test]
fn a_large_flush_can_be_unpacked() {
    let old = text(1000);
    let plain = old.repeat(140);
    for level in LEVELS {
        for window in [10, 14, 24] {
            let mut encoder = encoder(&dictionary(&old), level, window);
            let mut out = vec![0; plain.len()];
            let (mut read, mut written, mut done) = (0, 0, false);
            while !done {
                let step = encoder.step(&plain[read..], &mut out[written..], Op::Flush);
                let step = step.unwrap();
                (read, written) = (read + step.read, written + step.written);
                done = step.done;
            }
            let unpacked = undcb(&out[..written], &old).unwrap();
            assert!(
                unpacked == (plain.clone(), false),
                "level {level}, window {window}: {} bytes",
                unpacked.0.len()
            );
        }
    }
}

/// nginx can drop a configuration while a response still runs. Fails if an encoder does not
/// keep the dictionary, or keeps it for longer than its body.
#[test]
fn a_dictionary_stays_until_the_last_body_ends() {
    let old = Arc::new(noise(100_000));
    let new = old[20_000..80_000].to_vec();
    let users = |weak: &Weak<Vec<u8>>| weak.strong_count();
    let begin = || {
        let bytes = Arc::new(old.to_vec());
        let weak = Arc::downgrade(&bytes);
        let shared = prepare(&bytes);
        let mut encoder = encoder(&shared, 5, 16);
        let step = encoder.step(&new[..100], &mut [0; 10], Op::Run).unwrap();
        assert_eq!((step.read, step.written, step.done), (100, 10, false));
        (weak, shared, encoder)
    };

    // The dictionary goes first.
    let (weak, shared, mut encoder) = begin();
    drop(shared);
    assert_eq!(users(&weak), 1);
    let rest = end(&mut encoder, &new[100..]);
    assert_eq!(users(&weak), 0, "still there after the end");
    let packed = [
        &[0xff, 0x44, 0x43, 0x42][..],
        &Sha256::digest(&old[..])[..6],
        &rest,
    ]
    .concat();
    assert!(undcb(&packed, &old) == Ok((new.clone(), true)));

    // The encoder goes first.
    let (weak, shared, encoder) = begin();
    drop(encoder);
    assert_eq!(users(&weak), 1);
    drop(shared);
    assert_eq!(users(&weak), 0);

    // In the middle of a body: dropped, reset, or after an error.
    let (weak, shared, encoder) = begin();
    drop(shared);
    drop(encoder);
    assert_eq!(users(&weak), 0);

    let (weak, shared, mut encoder) = begin();
    drop(shared);
    encoder.reset();
    assert_eq!(users(&weak), 0);

    let (weak, shared, mut encoder) = begin();
    drop(shared);
    // The encoder takes no new input while a flush waits for room.
    assert!(!encoder.step(&new, &mut [0; 30], Op::Flush).unwrap().done);
    assert!(encoder.step(&new, &mut [0; 30], Op::Run).is_err());
    assert_eq!(users(&weak), 0);
}

/// Fails if a body can go without a dictionary, or get the one of the last body.
#[test]
fn every_body_needs_its_own_dictionary() {
    let old = noise(10_000);
    let shared = dictionary(&old);
    let mut encoder = WithDictionary::new(5, 16).unwrap();
    let mut out = [0; 1000];
    assert!(encoder.step(&old, &mut out, Op::End).is_err());
    for _ in 0..2 {
        encoder.set_dictionary(&shared).unwrap();
        assert!(encoder.set_dictionary(&shared).is_err(), "two for a body");
        let packed = end(&mut encoder, &old);
        assert!(undcb(&packed, &old) == Ok((old.clone(), true)));
        assert!(encoder.step(&old, &mut out, Op::End).is_err());
    }
    encoder.set_dictionary(&shared).unwrap();
    assert!(encoder.step(&old, &mut out, Op::Run).unwrap().done);
    encoder.reset();
    assert!(encoder.step(&old, &mut out, Op::Run).is_err());
    encoder.set_dictionary(&shared).unwrap();
    let packed = end(&mut encoder, &old);
    assert!(undcb(&packed, &old) == Ok((old.clone(), true)));
}

/// Fails if `drop_dictionary()` leaves a compressor its dictionary, which it would then keep in
/// memory while it waits for another body.
#[cfg(feature = "zstd")]
#[test]
fn a_waiting_compressor_has_no_dictionary() {
    let old = noise(10_000);
    let shared = codec::dictionary::Dictionary::dcz(old.clone(), Sha256::digest(&old).into());
    assert!(shared.prepare_brotli(usize::MAX).unwrap().is_some());
    for (codec, wrapper) in [
        (Codec::ZstdDictionary, Wrapper::Dcz),
        (Codec::BrotliDictionary, Wrapper::Dcb),
    ] {
        let kind = Kind {
            codec,
            wrapper,
            level: 5,
            window: 16,
        };
        let mut encoder = Encoder::new(kind).expect("no memory");
        encoder.set_dictionary(&shared).expect("no dictionary");
        let mut out = [0; 1000];
        let step = encoder.step(&old[..100], &mut out, Op::Flush).unwrap();
        assert!(step.done && step.read == 100, "{codec:?}: {step:?}");
        encoder.drop_dictionary();
        let step = encoder.step(&old[100..200], &mut out, Op::Flush);
        assert!(step.is_err(), "{codec:?}: the dictionary is still there");
    }
}

/// br without a dictionary is what brotlic makes, to the byte.
#[test]
fn plain_brotli_is_not_changed() {
    let bodies = [text(50_000), noise(3000), Vec::new()];
    for (level, window) in (0..=11).flat_map(|level| [10, 19, 24].map(|w| (level, w))) {
        for plain in &bodies {
            let mut encoder = BrotliEncoderOptions::new()
                .quality(Quality::new(level).unwrap())
                .window_size(WindowSize::new(window).unwrap())
                .build()
                .unwrap();
            let mut out = vec![0; 60_000];
            let result = encoder.compress(plain, &mut out, BrotliOperation::Finish);
            assert!(encoder.is_finished());
            out.truncate(result.unwrap().bytes_written);
            assert!(
                br(plain, level.into(), window) == out,
                "level {level}, window {window}"
            );
        }
    }
}

/// Fails if a compressor of `Encoder` for dcb does not count less for an announced short body,
/// or if a reset leaves its dictionary or its body behind.
#[cfg(feature = "zstd")]
#[test]
fn an_encoder_takes_a_length_and_a_reset() {
    let old = text(100_000);
    let shared = codec::dictionary::Dictionary::dcz(old.clone(), Sha256::digest(&old).into());
    shared.prepare_brotli(usize::MAX).unwrap().unwrap();
    let kind = Kind {
        codec: Codec::BrotliDictionary,
        wrapper: Wrapper::Dcb,
        level: 6,
        window: 19,
    };
    let mut encoder = Encoder::new(kind).expect("no compressor");
    let any = encoder.size();
    encoder.set_length(1000).expect("refused");
    assert_eq!(encoder.size(), kind.need(Some(1000)).own);
    assert!(encoder.size() < any, "{} of {any}", encoder.size());

    encoder.set_dictionary(&shared).expect("no dictionary");
    let mut out = vec![0; 4096];
    let step = encoder.step(&old[..500], &mut out, Op::Flush);
    assert!(step.expect("it fails").done);
    encoder.reset();
    let without = encoder.step(&old[..500], &mut out, Op::End);
    assert_eq!(
        without,
        Err(codec::CodecError("brotli: this body has no dictionary"))
    );
    encoder.set_dictionary(&shared).expect("no dictionary");
    let body = &old[2000..3000];
    let packed = finish(body, |input, out, op| encoder.step(input, out, op));
    assert!(undcb(&packed, &old).is_ok_and(|(plain, done)| done && plain == body));
}

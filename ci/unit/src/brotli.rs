// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/codec/brotli.rs. The decoder is Google's.

use std::sync::Arc;

use brotlic::{BrotliDecoder, decode::DecoderInfo};
use sha2::{Digest, Sha256};

use crate::cache::{self, Compressor, idle};
use crate::codec::brotli_dictionary::{self, Dictionary, PROLOGUE, WithDictionary};
use crate::codec::{Codec, Encoder, Kind, Op, Wrapper};
use crate::contract::{AMPLE, check, check_behind};
use crate::undcb::undcb;
use crate::{noise, put, step, text};

const LEVELS: core::ops::RangeInclusive<i32> = 0..=11;

fn kind(level: i32, window: u8) -> Kind {
    Kind {
        codec: Codec::Brotli,
        wrapper: Wrapper::None,
        level,
        window,
    }
}

fn encoder(level: i32, window: u8) -> Encoder {
    Encoder::new(kind(level, window)).expect("no compressor")
}

/// Unpacks as much of a body as there is, and gives whether it is complete.
fn unpack(packed: &[u8]) -> (Vec<u8>, bool) {
    let mut decoder = BrotliDecoder::new();
    let (mut plain, mut piece) = (Vec::new(), vec![0; AMPLE]);
    let mut rest = packed;
    loop {
        let result = decoder
            .decompress(rest, &mut piece)
            .expect("damaged output");
        rest = &rest[result.bytes_read..];
        plain.extend_from_slice(&piece[..result.bytes_written]);
        if result.info == DecoderInfo::Finished {
            assert!(rest.is_empty(), "data after the body");
            return (plain, true);
        }
        // It can ask for more input while it still has output.
        if rest.is_empty() && !decoder.has_output() {
            return (plain, false);
        }
    }
}

/// Fails if `step` takes a flush or an end for done while output is waiting: the encoder
/// refuses new input then.
#[test]
fn brotli_keeps_the_rules() {
    for (level, window) in LEVELS.flat_map(|level| [10, 19].map(|window| (level, window))) {
        let new = || {
            let mut encoder = encoder(level, window);
            move |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op)
        };
        check(new, unpack);
    }
}

/// The same with a dictionary, which has half of each body. Fails if a step is done while a
/// part of the prologue is waiting.
#[test]
fn brotli_with_a_dictionary_keeps_the_rules() {
    let old = [&text()[1000..3000], &noise(2500)].concat();
    let hash = Sha256::digest(&old).into();
    let shared = Dictionary::prepare(Arc::new(old.clone()), hash, usize::MAX);
    let shared = shared.unwrap().unwrap();
    for (level, window) in
        brotli_dictionary::LEVELS.flat_map(|level| [10, 19].map(|window| (level, window)))
    {
        let new = || {
            let mut encoder = WithDictionary::new(level, window).unwrap();
            encoder.set_dictionary(&shared).unwrap();
            move |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op)
        };
        check_behind(PROLOGUE, new, |packed| {
            undcb(packed, &old).expect("damaged output")
        });
    }
}

/// The window in the header of a body, RFC 7932, section 9.1.
fn window_in(packed: &[u8]) -> u8 {
    match packed[0] {
        byte if byte & 1 == 0 => 16,
        byte if byte & 0b1110 != 0 => 17 + (byte >> 1 & 7),
        byte if byte & 0b111_0000 != 0 => 8 + (byte >> 4 & 7),
        _ => 17,
    }
}

/// Fails if `new` does not pass the window or the level on.
#[test]
fn the_output_has_the_window_and_the_level() {
    let text = &text()[..60_000];
    let pack = |level, window| {
        let mut out = vec![0; AMPLE];
        let step = encoder(level, window).step(text, &mut out, Op::End);
        let step = step.unwrap();
        assert!(step.done);
        out.truncate(step.written);
        out
    };
    for window in 10..=24 {
        for level in [2, 5] {
            assert_eq!(window_in(&pack(level, window)), window);
        }
        for level in [0, 1] {
            assert_eq!(window_in(&pack(level, window)), window.max(18));
        }
    }
    let mut sizes = [0, 1, 2, 4, 5, 9, 11].map(|level| pack(level, 19).len());
    sizes.sort();
    assert!(
        sizes.is_sorted_by(|a, b| a < b),
        "{sizes:?}: two are the same"
    );
}

#[test]
fn other_levels_and_windows_are_refused() {
    for (level, window) in [
        (12, 19),
        (-1, 19),
        (i32::MIN, 19),
        (i32::MAX, 19),
        (5, 9),
        (5, 25),
        (256, 19),
    ] {
        let result = Encoder::new(kind(level, window));
        assert!(result.is_err(), "level {level}, window {window}");
    }
    let gzip = Kind {
        wrapper: Wrapper::Gzip,
        ..kind(5, 19)
    };
    assert!(Encoder::new(gzip).is_err(), "Brotli in a gzip wrapper");
}

/// A flush into little room. Fails if `step` says that it is done while output is waiting,
/// or takes it for a success when the encoder then refuses the rest of the body.
#[test]
fn a_flush_goes_on_until_all_output_is_out() {
    let plain = &text()[..20_000];
    let (first, rest) = plain.split_at(15_000);
    for level in LEVELS {
        let mut encoder = encoder(level, 19);
        let mut out = vec![0; AMPLE];
        let step = encoder.step(first, &mut out[..10], Op::Flush).unwrap();
        assert_eq!((step.read, step.written), (first.len(), 10));
        assert!(!step.done);
        assert!(encoder.step(rest, &mut [0; 10], Op::Run).is_err());

        let mut at = 10;
        while {
            let step = encoder.step(&[], &mut out[at..][..100], Op::Flush).unwrap();
            at += step.written;
            !step.done
        } {}
        assert!(
            unpack(&out[..at]) == (first.to_vec(), false),
            "level {level}"
        );

        let step = encoder.step(rest, &mut out[at..], Op::End).unwrap();
        assert!(step.done);
        at += step.written;
        assert!(
            unpack(&out[..at]) == (plain.to_vec(), true),
            "level {level}"
        );
    }
}

/// More than one call of the encoder takes. Fails if `step` loses what is left, or says too
/// early that it is done.
#[test]
fn a_large_input_takes_more_than_one_step() {
    let plain = [text(), noise(300_000)].concat();
    for (level, op) in [0, 1, 5]
        .into_iter()
        .flat_map(|level| [(level, Op::Flush), (level, Op::End)])
    {
        let mut encoder = encoder(level, 22);
        let mut out = vec![0; 2 * plain.len()];
        let (mut read, mut written, mut steps) = (0, 0, 0);
        loop {
            let step = encoder
                .step(&plain[read..], &mut out[written..], op)
                .unwrap();
            read += step.read;
            written += step.written;
            steps += 1;
            if step.done {
                break;
            }
        }
        assert_eq!(steps, plain.len().div_ceil(64 * 1024));
        assert!(
            unpack(&out[..written]) == (plain.clone(), op == Op::End),
            "level {level}"
        );
    }
}

/// Fails if a wrong length changes the body.
#[test]
fn a_wrong_length_does_no_harm() {
    let plain = &text()[..50_000];
    let packed = [None, Some(0), Some(10), Some(50_000), Some(u64::MAX)].map(|length| {
        let mut encoder = encoder(5, 19);
        if let Some(length) = length {
            encoder.set_length(length).unwrap();
        }
        let mut out = vec![0; AMPLE];
        assert!(encoder.step(&plain[..9], &mut out, Op::Run).unwrap().done);
        let step = encoder.step(&plain[9..], &mut out, Op::End).unwrap();
        assert!(step.done);
        out.truncate(step.written);
        out
    });
    assert!(unpack(&packed[0]) == (plain.to_vec(), true));
    assert!(packed.iter().all(|other| *other == packed[0]));
}

/// Google's encoder has no reset. Fails if `can_reset` says that it has.
#[test]
fn a_compressor_is_used_once() {
    let take =
        || -> (Compressor, bool) { cache::take(kind(5, 19), usize::MAX).expect("no compressor") };
    for ended in [true, false] {
        let (mut compressor, used) = take();
        assert!(!used);
        let op = if ended { Op::End } else { Op::Run };
        let (_, packed) = step(&mut compressor, b"text", AMPLE, op);
        assert!(!ended || unpack(&packed) == (b"text".to_vec(), true));
        put(compressor, ended);
        assert_eq!(idle(), 0);
    }
}

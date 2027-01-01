// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Gives a body that can be anything to src/decode/, in pieces and with room that the input
//! chooses. What this looks for: another outcome than for the same body in one piece or for
//! the library in one call, a step without an end, and more memory or output than the limits
//! allow.
//!
//! The input: a byte for the format and the window that the decoder may have, one for the
//! number of steps that are described, one for each of those, and the body.

#![no_main]

use decode::{Decoder, Error, Format, LARGEST_WINDOW, LEAST_WINDOW, MAX_OUTPUT, State};
use libfuzzer_sys::fuzz_target;

#[path = "../../../src/decode/mod.rs"]
#[expect(dead_code, reason = "the text of errors is for the log")]
mod decode;

/// A few of these bodies become very large. Those are followed up to here.
const ENOUGH: usize = 1 << 17;

/// The bytes that a step gets, and the room.
const SIZES: [usize; 16] = [
    0,
    1,
    2,
    3,
    5,
    8,
    13,
    18,
    64,
    100,
    255,
    512,
    1000,
    4096,
    MAX_OUTPUT,
    MAX_OUTPUT + 1,
];

/// What became of a body.
#[derive(Debug, PartialEq)]
enum End {
    Whole,
    Failed(Error),
    /// More than `ENOUGH`, and not looked at any further.
    Large,
}

fuzz_target!(|data: &[u8]| {
    let [first, count, rest @ ..] = data else {
        return;
    };
    let format = [Format::Brotli, Format::Zstd][usize::from(first & 1)];
    let window = LEAST_WINDOW + (first >> 1) % (LARGEST_WINDOW - LEAST_WINDOW + 1);
    let count = usize::from(count % 32).min(rest.len());
    let (steps, packed) = rest.split_at(count);

    let (plain, end) = unpack(format, window, packed, steps);
    let (whole, whole_end) = unpack(format, window, packed, &[]);
    let what = format!("{format:?}, window {window}: {end:?} in pieces, {whole_end:?} whole");
    if end == End::Whole || whole_end == End::Whole {
        assert_eq!(end, whole_end, "{what}");
        assert!(plain == whole, "{what}");
    } else if end == whole_end && end == End::Failed(Error::CutOff) {
        // No step failed, so all output of what there is must be out.
        assert!(plain == whole, "{what}: {}, {}", plain.len(), whole.len());
    } else {
        // The output of the step with the error is lost, and that depends on the pieces.
        assert!(
            plain.starts_with(&whole) || whole.starts_with(&plain),
            "{what}"
        );
        if end != End::Large && whole_end != End::Large {
            assert_eq!(end, whole_end, "{what}");
        }
    }
    compare(format, packed, &plain, &end);
    refuse(format, window, packed);
});

/// Fails if a decoder that may not take memory does so, or goes on without it.
fn refuse(format: Format, window: u8, packed: &[u8]) {
    let mut decoder = Decoder::new(format, window).expect("no decoder");
    let (size, mut asked) = (decoder.size(), false);
    let result = decoder.step(packed, &mut [0; 64], &mut |_| {
        asked = true;
        false
    });
    assert_eq!(
        result == Err(Error::NoRoom),
        asked,
        "{format:?}: {result:?}"
    );
    assert!(decoder.size() <= size, "{format:?}: {result:?}");
    if format == Format::Zstd {
        let written = result.map_or(0, |step| step.written);
        assert_eq!(written, 0, "output without a frame");
    }
}

/// Unpacks a body with these steps, again and again. Without them it goes in at once.
fn unpack(format: Format, window: u8, packed: &[u8], steps: &[u8]) -> (Vec<u8>, End) {
    let mut decoder = Decoder::new(format, window).expect("no decoder");
    let most = decode::most_memory(format, window);
    // What it said that it takes.
    let mut told = decoder.size();
    let (mut plain, mut out) = (Vec::new(), vec![0; MAX_OUTPUT + 1]);
    let (mut rest, mut piece) = (packed, &packed[..0]);
    let mut turn = 0;
    loop {
        let (mut length, mut room) = (packed.len(), out.len());
        if !steps.is_empty() {
            let step = usize::from(steps[turn % steps.len()]);
            // Nothing at all only the first time, or there is no end.
            let least = usize::from(turn >= steps.len());
            (length, room) = (SIZES[step & 15].max(least), SIZES[step >> 4].max(least));
        }
        turn += 1;
        if piece.is_empty() {
            (piece, rest) = rest.split_at(length.min(rest.len()));
        }
        let given = piece.len();
        let step = decoder.step(piece, &mut out[..room], &mut |bytes| {
            told = bytes;
            true
        });
        let step = match step {
            Ok(step) => step,
            Err(error) => {
                let again = decoder.step(&[], &mut out, &mut |_| true);
                assert_eq!(again, Err(error), "it goes on");
                assert_eq!(decoder.finish(), Err(error));
                assert!(
                    !matches!(error, Error::TooLarge | Error::NoMemory | Error::NoRoom),
                    "{error:?} after {} bytes",
                    plain.len()
                );
                return (plain, End::Failed(error));
            }
        };
        assert!(step.written <= room.min(MAX_OUTPUT), "{step:?}");
        let size = decoder.size();
        assert!(size <= told && told <= most, "{size} of {told} of {most}");
        plain.extend_from_slice(&out[..step.written]);
        piece = &piece[step.read..];
        if plain.len() > ENOUGH {
            return (plain, End::Large);
        }
        if step.state == State::OutputFull {
            assert_eq!(step.written, room.min(MAX_OUTPUT), "{step:?} with room");
            continue;
        }
        assert!(piece.is_empty(), "{step:?} of {given} bytes left input");
        assert_eq!(decoder.finish().is_ok(), step.state == State::Done);
        if rest.is_empty() {
            let end = decoder.finish().map_or_else(End::Failed, |()| End::Whole);
            return (plain, end);
        }
    }
}

/// Fails if one call of the library itself finds something else in this body.
fn compare(format: Format, packed: &[u8], plain: &[u8], end: &End) {
    // It has no limit on the window here.
    if matches!(end, End::Failed(Error::Window) | End::Large) {
        return;
    }
    let mut out = vec![0; ENOUGH + 1];
    let length = match format {
        Format::Brotli => brotli(packed, &mut out),
        Format::Zstd => {
            // To it, nothing is a body without frames.
            let length = zstd_safe::decompress(&mut out[..], packed).ok();
            let length = length.filter(|_| !packed.is_empty());
            // It has all output at hand, and so accepts what refers to something before the
            // window. No window is smaller than 1 KiB. A step that fails gives none of its
            // output, so `plain` alone does not tell how long the body is.
            let failed = matches!(end, End::Failed(_));
            if plain.len() > 1024 || (failed && length.is_some_and(|length| length > 1024)) {
                return;
            }
            length
        }
    };
    match (length, end) {
        (Some(length), End::Whole) => assert!(out[..length] == *plain, "{format:?}: not the same"),
        (None, End::Failed(_)) => {}
        _ => panic!("{format:?}: {end:?}, but {length:?} in one call"),
    }
}

/// The length of the output, if this is a whole body and no more than that.
fn brotli(packed: &[u8], out: &mut [u8]) -> Option<usize> {
    use brotlic::{BrotliDecoder, decode::DecoderInfo};
    let result = BrotliDecoder::new().decompress(packed, out).ok()?;
    let whole = result.info == DecoderInfo::Finished && result.bytes_read == packed.len();
    whole.then_some(result.bytes_written)
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/decode/. What the decoders take of memory is in allocation.rs.

#![cfg(test)]
#![cfg(any(feature = "brotli", feature = "zstd"))]

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "only makes the bodies here")]
mod codec;
#[path = "../../../src/decode/mod.rs"]
mod decode;

use codec::{Codec, Encoder, Kind, Op, Wrapper};
use decode::{
    ALLOWANCE, Decoder, Error, Format, LARGEST_WINDOW, MAX_OUTPUT, RATIO, State, most_memory,
};

const FORMATS: &[Format] = &[
    #[cfg(feature = "brotli")]
    Format::Brotli,
    #[cfg(feature = "zstd")]
    Format::Zstd,
];

/// Gives the pieces to a decoder as src/decode/mod.rs says, with this much room each time.
/// Returns the output, and whether it is a whole body.
fn unpack_with<'a>(
    mut decoder: Decoder,
    pieces: impl IntoIterator<Item = &'a [u8]>,
    room: usize,
) -> (Vec<u8>, Result<(), Error>) {
    let (mut plain, mut out) = (Vec::new(), vec![0; room]);
    for mut piece in pieces {
        loop {
            let step = match decoder.step(piece, &mut out, &mut |_| true) {
                Ok(step) => step,
                Err(error) => {
                    // Nothing brings it back, and it is never a whole body.
                    assert_eq!(decoder.step(&[], &mut out, &mut |_| true), Err(error));
                    assert_eq!(decoder.finish(), Err(error));
                    return (plain, Err(error));
                }
            };
            assert!(step.written <= MAX_OUTPUT, "{step:?}");
            plain.extend_from_slice(&out[..step.written]);
            piece = &piece[step.read..];
            if step.state != State::OutputFull {
                assert!(piece.is_empty(), "{step:?} left input");
                assert_eq!(decoder.finish().is_ok(), step.state == State::Done);
                break;
            }
            assert_eq!(step.written, room.min(MAX_OUTPUT), "{step:?} with room");
        }
    }
    let end = decoder.finish();
    (plain, end)
}

fn unpack<'a>(
    format: Format,
    pieces: impl IntoIterator<Item = &'a [u8]>,
    room: usize,
) -> (Vec<u8>, Result<(), Error>) {
    let decoder = Decoder::new(format, LARGEST_WINDOW).expect("no decoder");
    unpack_with(decoder, pieces, room)
}

/// The levels that the compressor of this format has.
fn levels(format: Format) -> core::ops::RangeInclusive<i32> {
    match format {
        #[cfg(feature = "brotli")]
        Format::Brotli => 0..=11,
        #[cfg(feature = "zstd")]
        Format::Zstd => -7..=19,
    }
}

fn pack(format: Format, level: i32, window: u8, plain: &[u8]) -> Vec<u8> {
    let codec = match format {
        #[cfg(feature = "brotli")]
        Format::Brotli => Codec::Brotli,
        #[cfg(feature = "zstd")]
        Format::Zstd => Codec::Zstd,
    };
    let kind = Kind {
        codec,
        wrapper: Wrapper::None,
        level,
        window,
    };
    let mut encoder = Encoder::new(kind).expect("no compressor");
    let (mut rest, mut packed) = (plain, Vec::new());
    let mut out = vec![0; 1 << 16];
    loop {
        let step = encoder.step(rest, &mut out, Op::End).expect("not packed");
        rest = &rest[step.read..];
        packed.extend_from_slice(&out[..step.written]);
        if step.done {
            return packed;
        }
    }
}

/// Text that compresses, in lines that differ.
fn text(length: usize) -> Vec<u8> {
    let line = |n: u32| format!("<p>{}</p>\n", n.wrapping_mul(2_654_435_761)).into_bytes();
    (0..).flat_map(line).take(length).collect()
}

/// Fails if a decoder loses or repeats a byte where the input or the room ends, or takes a
/// body for complete too early.
#[test]
fn every_split_gives_the_body() {
    let plain = text(400);
    for &format in FORMATS {
        let packed = pack(format, 5, 16, &plain);
        for room in [1, 7, 4096] {
            for cut in 0..=packed.len() {
                let (one, two) = packed.split_at(cut);
                let (got, end) = unpack(format, [one, two], room);
                assert!(got == plain, "{format:?}, cut at {cut}, room {room}");
                assert_eq!(end, Ok(()), "{format:?}, cut at {cut}, room {room}");
            }
            let (got, end) = unpack(format, packed.chunks(1), room);
            assert!(got == plain && end.is_ok(), "{format:?}, one at a time");
        }
    }
}

/// Fails if a decoder asks for more input while it still has output: a body that comes slowly
/// would reach the client later than it could.
#[test]
fn output_does_not_wait_for_more_input() {
    let plain = text(3000);
    for &format in FORMATS {
        // zstd gives a block at a time, and none is larger than the window.
        let packed = pack(format, 5, 10, &plain);
        let mut early = 0;
        for cut in 0..packed.len() {
            let (right, _) = unpack(format, [&packed[..cut]], 4096);
            let (got, _) = unpack(format, [&packed[..cut]], 1);
            assert!(got == right, "{format:?}, cut at {cut}: {}", got.len());
            early += usize::from(!got.is_empty());
        }
        assert!(early > 0, "{format:?}: nothing comes before the end");
    }
}

#[test]
fn every_level_gives_the_body() {
    let plain = text(300_000);
    for &format in FORMATS {
        for level in levels(format) {
            for window in [10, 19] {
                let packed = pack(format, level, window, &plain);
                let (got, end) = unpack(format, packed.chunks(4093), 32 * 1024);
                assert!(got == plain, "{format:?}, level {level}, window {window}");
                assert_eq!(end, Ok(()), "{format:?}, level {level}, window {window}");
            }
        }
    }
}

/// Fails if a step gives more than `MAX_OUTPUT`: `unpack()` looks at that.
#[test]
fn a_large_buffer_is_not_filled_at_once() {
    let plain = text(5 * MAX_OUTPUT + 1);
    for &format in FORMATS {
        let packed = pack(format, 3, 19, &plain);
        let (got, end) = unpack(format, [&packed[..]], 10 * MAX_OUTPUT);
        assert!(got == plain && end.is_ok(), "{format:?}: {end:?}");
    }
}

#[test]
fn an_empty_body_is_complete_and_no_body_is_not() {
    for &format in FORMATS {
        let packed = pack(format, 5, 16, &[]);
        assert_eq!(unpack(format, [&packed[..]], 100), (vec![], Ok(())));
        let nothing: [&[u8]; 2] = [&[], &[]];
        assert_eq!(unpack(format, nothing, 100), (vec![], Err(Error::CutOff)));
        assert_eq!(unpack(format, [], 100), (vec![], Err(Error::CutOff)));
    }
}

/// Fails if a body tells its window too early, before the memory for it is there, or only
/// later than its first output. The filter then counts too little, or too much for long.
#[test]
fn the_size_stays_once_the_window_is_known() {
    let plain = text(200_000);
    for &format in FORMATS {
        let packed = pack(format, 5, 16, &plain);
        let mut decoder = Decoder::new(format, LARGEST_WINDOW).expect("no decoder");
        let mut out = vec![0; MAX_OUTPUT];
        decoder
            .step(&[], &mut out, &mut |_| true)
            .expect("nothing yet");
        assert!(!decoder.has_window(), "{format:?} without a byte");
        let (mut known, mut written) = (None, 0);
        for piece in packed.chunks(1) {
            let step = decoder
                .step(piece, &mut out, &mut |_| true)
                .expect("a good body");
            assert_eq!(step.read, 1);
            written += step.written;
            if decoder.has_window() {
                let size = *known.get_or_insert(decoder.size());
                assert_eq!(decoder.size(), size, "{format:?} after {written} bytes");
            } else {
                assert_eq!(written, 0, "{format:?}");
            }
        }
        assert_eq!(written, plain.len(), "{format:?}");
        let size = known.expect("the window is never known");
        assert!(
            size < most_memory(format, LARGEST_WINDOW),
            "{format:?}: {size}"
        );
    }
}

#[test]
fn a_buffer_without_room_changes_nothing() {
    let plain = text(400);
    for &format in FORMATS {
        let packed = pack(format, 5, 16, &plain);
        let mut decoder = Decoder::new(format, LARGEST_WINDOW).expect("no decoder");
        let mut out = [0; 1000];
        // More often than libzstd accepts a call that does nothing.
        let mut read = 0;
        for _ in 0..40 {
            let step = decoder
                .step(&packed[read..], &mut [], &mut |_| true)
                .expect("no room");
            assert_eq!((step.written, step.state), (0, State::OutputFull));
            read += step.read;
        }
        let step = decoder
            .step(&packed[read..], &mut out, &mut |_| true)
            .expect("room");
        assert!(out[..step.written] == plain, "{format:?}: {step:?}");
        assert_eq!(step.state, State::Done);
        for _ in 0..40 {
            let step = decoder
                .step(&[], &mut out, &mut |_| true)
                .expect("nothing more");
            assert_eq!((step.written, step.state), (0, State::Done));
        }
    }
}

/// Fails if a body that is cut off passes for a whole one, at any byte.
#[test]
fn a_body_that_is_cut_off_is_an_error() {
    let plain = text(400);
    for &format in FORMATS {
        let packed = pack(format, 5, 16, &plain);
        for length in 0..packed.len() {
            let packed = &packed[..length];
            for (got, end) in [
                unpack(format, [packed], 4096),
                unpack(format, packed.chunks(1), 5),
            ] {
                assert_eq!(end, Err(Error::CutOff), "{format:?}, {length} bytes");
                assert!(plain.starts_with(&got), "{format:?}, {length} bytes");
            }
        }
    }
}

/// Also if the output of the body was already complete.
#[test]
fn data_after_the_body_is_an_error() {
    let plain = text(400);
    for &format in FORMATS {
        let packed = pack(format, 5, 16, &plain);
        for after in [&b"\0"[..], b"\n", b"<!-- served by -->", &[0xff; 40]] {
            let whole = [&packed[..], after].concat();
            let (_, end) = unpack(format, [&whole[..]], 4096);
            assert_eq!(end, Err(Error::Trailing), "{format:?}, {after:?}");
            let (got, end) = unpack(format, [&packed[..], after], 4096);
            assert!(got == plain, "{format:?}, {after:?}");
            assert_eq!(end, Err(Error::Trailing), "{format:?}, {after:?}");
            let (_, end) = unpack(format, whole.chunks(1), 3);
            assert_eq!(end, Err(Error::Trailing), "{format:?}, {after:?}");
        }
    }
}

/// What the error log says about each error.
#[test]
fn every_error_has_its_own_text() {
    for (error, text) in [
        (Error::Damaged, "the body is damaged"),
        (Error::CutOff, "the body is cut off"),
        (Error::Trailing, "there is data after the body"),
        (Error::Window, "the body needs too large a window"),
        (Error::TooLarge, "the body becomes too large"),
        (
            Error::NoRoom,
            "the body needs more memory than there is room for",
        ),
        (Error::NoMemory, "no memory for a decoder"),
    ] {
        assert_eq!(error.text(), text, "{error:?}");
    }
}

#[test]
fn other_windows_are_refused() {
    for &format in FORMATS {
        for window in [0, 9, 24, 255] {
            let refused = Decoder::new(format, window).err();
            assert_eq!(refused, Some(Error::Window), "{format:?}, {window}");
        }
    }
}

/// Fails if the limit is not kept, or if it depends on how the body is split.
#[test]
fn a_body_with_a_larger_window_than_allowed_is_an_error() {
    // Larger than 128 KiB, or the compressors make a smaller window.
    let plain = text(300_000);
    for &format in FORMATS {
        let packed = pack(format, 5, 18, &plain);
        for (window, right) in [(18, Ok(())), (17, Err(Error::Window))] {
            for piece in [1, packed.len()] {
                let decoder = Decoder::new(format, window).expect("no decoder");
                let (got, end) = unpack_with(decoder, packed.chunks(piece), 4096);
                assert_eq!(end, right, "{format:?}, {window}, pieces of {piece}");
                assert_eq!(got.is_empty(), right.is_err());
            }
        }
    }
}

/// Every wrong byte in a body gives what the decoder of the format itself says of it in one
/// call: the same body, or an error in both.
#[test]
fn a_damaged_body_is_an_error_where_it_is_for_the_reference() {
    let plain = text(700);
    let (mut same, mut errors) = (0, 0);
    for &format in FORMATS {
        for (level, window) in [(1, 18), (5, 16), (9, 10)] {
            let mut packed = pack(format, level, window, &plain);
            for place in 0..packed.len() {
                for flip in [1, 2, 4, 8, 16, 32, 64, 128, 255] {
                    packed[place] ^= flip;
                    let right = reference(format, &packed);
                    for piece in [1, 11, packed.len()] {
                        let (got, end) = unpack(format, packed.chunks(piece), 1000);
                        let what = format!("{format:?}, byte {place} ^ {flip}, by {piece}");
                        match (&right, end) {
                            // The reference has another limit here.
                            (_, Err(Error::Window)) => assert!(place < 6, "{what}"),
                            (Some(right), Ok(())) => {
                                assert!(got == *right, "{what}");
                                same += 1;
                            }
                            (None, Err(_)) => errors += 1,
                            _ => panic!("{what}: {end:?}, not {}", right.is_some()),
                        }
                    }
                    packed[place] ^= flip;
                }
            }
        }
    }
    assert!(
        same > 0 && errors > 1000,
        "{same} the same, {errors} errors"
    );
}

/// Fails if a step asks for more room while it has some left. src/decompress.rs relies on that,
/// whatever the body is: a step that does nothing and wants to be called again would keep a
/// worker of nginx busy for ever. `unpack_with()` looks at each step.
#[test]
fn only_a_full_buffer_asks_for_more_room() {
    // Longer than the window. The words are in Brotli's dictionary, and one of those can go past
    // the end of the window, which the rest of a body cannot.
    let words = b"The international government information about their different development. ";
    let plain: Vec<u8> = text(3000)
        .chunks(60)
        .flat_map(|line| [line, words])
        .flatten()
        .copied()
        .collect();
    let mut errors = 0;
    for &format in FORMATS {
        for level in [5, 11] {
            let mut packed = pack(format, level, 10, &plain);
            for room in [1, 100] {
                let (got, end) = unpack(format, packed.chunks(1), room);
                assert!(got == plain, "{format:?}, level {level}, room {room}");
                assert_eq!(end, Ok(()), "{format:?}, level {level}, room {room}");
            }
            for place in 0..packed.len() {
                for flip in [1, 255] {
                    packed[place] ^= flip;
                    for (piece, room) in [(1, 100), (packed.len(), 100), (packed.len(), 3)] {
                        let (_, end) = unpack(format, packed.chunks(piece), room);
                        errors += usize::from(end.is_err());
                    }
                    packed[place] ^= flip;
                }
            }
        }
    }
    assert!(errors > 1000, "{errors} errors");
}

/// One call of the library itself for a whole body. None if that refuses it.
fn reference(format: Format, packed: &[u8]) -> Option<Vec<u8>> {
    // No flip makes more of these small bodies.
    let mut plain = vec![0; 1 << 20];
    let length = match format {
        #[cfg(feature = "brotli")]
        Format::Brotli => {
            use brotlic::{BrotliDecoder, decode::DecoderInfo};
            let result = BrotliDecoder::new().decompress(packed, &mut plain).ok()?;
            assert_ne!(result.info, DecoderInfo::NeedsMoreOutput, "a larger body");
            let whole = result.info == DecoderInfo::Finished && result.bytes_read == packed.len();
            whole.then_some(result.bytes_written)?
        }
        #[cfg(feature = "zstd")]
        Format::Zstd => zstd_safe::decompress(&mut plain[..], packed).ok()?,
    };
    plain.truncate(length);
    Some(plain)
}

/// Takes no more of a body that grows without end than the limits say.
fn check_bomb(format: Format, packed: &[u8]) {
    let mut decoder = Decoder::new(format, LARGEST_WINDOW).expect("no decoder");
    let mut out = vec![0; 1 << 20];
    let (mut read, mut written) = (0, 0);
    let error = loop {
        match decoder.step(&packed[read..], &mut out, &mut |_| true) {
            Ok(step) => {
                // It has the whole body. If it could want more, this would never end.
                assert_eq!(step.state, State::OutputFull, "after {written} bytes");
                assert_eq!(step.written, MAX_OUTPUT, "{step:?} with room");
                read += step.read;
                written += step.written as u64;
            }
            Err(error) => break error,
        }
    };
    assert_eq!(error, Error::TooLarge, "{format:?} after {written} bytes");
    let most = ALLOWANCE + RATIO * packed.len() as u64;
    println!("{format:?}: {read} bytes became {written}, at most {most}");
    assert!((ALLOWANCE..=most).contains(&written), "{written}, {most}");
}

#[cfg(feature = "brotli")]
mod brotli {
    use super::*;

    #[test]
    fn the_library_has_the_fixes_of_1_2_1() {
        let version = brotlic::BrotliDecoder::version();
        assert!(version >= 1 << 24 | 2 << 12 | 1, "Brotli {version:#x}");
    }

    /// 1 MiB of zeros at a time, 200 times.
    #[test]
    fn a_bomb_is_stopped() {
        check_bomb(
            Format::Brotli,
            &pack(Format::Brotli, 5, 22, &vec![0; 200 << 20]),
        );
    }

    /// The compressor has no window of 16 MiB for a short body, so this is only its first byte.
    /// The next one is not a window of Brotli, but the start of a larger one than in the RFC.
    #[test]
    fn a_window_over_8_mib_is_an_error() {
        let mut packed = pack(Format::Brotli, 5, 23, b"text");
        assert_eq!(unpack(Format::Brotli, [&packed[..]], 9).1, Ok(()));
        // 23 is 0b1101 in the lowest bits, and 24 is 0b1111.
        assert_eq!(packed[0] & 15, 0b1101);
        packed[0] |= 0b10;
        for piece in [1, 100] {
            let end = unpack(Format::Brotli, packed.chunks(piece), 9);
            assert_eq!(end, (vec![], Err(Error::Window)));
        }
        let end = unpack(Format::Brotli, [&[0x11, 0x16, 0][..]], 9);
        assert_eq!(end, (vec![], Err(Error::Damaged)));
    }

    /// Fails if a window in the first byte is taken for another one: the size tells it.
    #[test]
    fn the_size_follows_the_window_of_the_body() {
        for window in 10..=23 {
            let packed = pack(Format::Brotli, 5, window, b"text");
            let mut decoder = Decoder::new(Format::Brotli, LARGEST_WINDOW).expect("no decoder");
            let most = decode::most_memory(Format::Brotli, LARGEST_WINDOW);
            assert_eq!(decoder.size(), most);
            decoder
                .step(&packed[..1], &mut [0; 9], &mut |_| true)
                .expect("damaged");
            let right = decode::most_memory(Format::Brotli, window);
            assert_eq!(decoder.size(), right, "window {window}");
        }
    }
}

#[cfg(feature = "zstd")]
mod zstd {
    use super::*;

    const MAGIC: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];
    /// A frame that a decoder skips, with 3 bytes in it.
    const SKIPPED: [u8; 11] = [0x5a, 0x2a, 0x4d, 0x18, 3, 0, 0, 0, 1, 2, 3];

    /// A block with these bytes as they are, or (`times`) one byte that many times.
    fn block(last: bool, bytes: &[u8], times: Option<usize>) -> Vec<u8> {
        let (size, kind) = times.map_or((bytes.len(), 0), |times| (times, 1));
        let header = (size << 3 | kind << 1 | usize::from(last)) as u32;
        [&header.to_le_bytes()[..3], bytes].concat()
    }

    /// Whole, and byte by byte.
    fn both(packed: &[u8]) -> (Vec<u8>, Result<(), Error>) {
        let whole = unpack(Format::Zstd, [packed], 4096);
        let bytes = unpack(Format::Zstd, packed.chunks(1), 4096);
        assert_eq!(whole.1, bytes.1);
        // An error can come before the output of the same step.
        assert!(whole.0 == bytes.0 || whole.1.is_err());
        whole
    }

    /// Fails if a frame that comes whole escapes the limit: libzstd has a short cut for it.
    #[test]
    fn a_window_over_8_mib_is_an_error() {
        let bytes = [b'x'; 256];
        // The length follows in 2 bytes, less 256. The window is 2^(10 + n / 8), and n % 8
        // eighths of that more.
        let frame = |window: u8| {
            let header = [&MAGIC[..], &[0x40, window, 0, 0]].concat();
            [header, block(true, &bytes, None)].concat()
        };
        assert_eq!(both(&frame(13 << 3)), (bytes.to_vec(), Ok(())));
        for window in [13 << 3 | 1, 14 << 3, 17 << 3, 21 << 3, 255] {
            assert_eq!(both(&frame(window)).1, Err(Error::Window), "{window:#x}");
        }
        // Without a window, the length of the data is one. Here in 4 bytes.
        let frame = |length: u32| [&MAGIC[..], &[0xa0], &length.to_le_bytes()].concat();
        assert_eq!(both(&frame(8 << 20)).1, Err(Error::CutOff));
        assert_eq!(both(&frame((8 << 20) + 1)).1, Err(Error::Window));
        // The second frame has the same limit.
        let two = [pack(Format::Zstd, 3, 19, b"text"), frame(9 << 20)].concat();
        assert_eq!(both(&two).1, Err(Error::Window));
    }

    /// Gives this to the decoder in two parts. The answer to its questions is `yes`. Returns
    /// those, and what became of the second part.
    fn ask(
        decoder: &mut Decoder,
        parts: (&[u8], &[u8]),
        yes: bool,
    ) -> (Vec<usize>, Result<State, Error>) {
        let mut asked = Vec::new();
        let mut may_take = |bytes| {
            asked.push(bytes);
            yes
        };
        let mut out = [0; 4096];
        let step = decoder.step(parts.0, &mut out, &mut may_take);
        assert_eq!(step.expect("the first part").read, parts.0.len());
        let step = decoder.step(parts.1, &mut out, &mut may_take);
        (asked, step.map(|step| step.state))
    }

    /// Fails if libzstd has the memory before the decoder asks for it, or takes more than
    /// that, for any header and wherever it is split.
    #[test]
    fn it_asks_before_it_takes_memory() {
        let new = || Decoder::new(Format::Zstd, LARGEST_WINDOW).expect("no decoder");
        let mut headers = vec![
            // The length alone, in 1, 2, 4 and 8 bytes. It is the window too.
            vec![0x20, 0],
            vec![0x20, 200],
            vec![0x60, 0, 9],
            [&[0xa0][..], &(8_u32 << 20).to_le_bytes()].concat(),
            [&[0xe0][..], &(3_u64 << 20).to_le_bytes()].concat(),
        ];
        for window in 0..=(23 - 10) << 3 {
            headers.push(vec![0, window]);
            headers.push([&[0x40, window][..], &44_u16.to_le_bytes()].concat());
            headers.push([&[0xc0, window][..], &u64::MAX.to_le_bytes()].concat());
        }
        for header in headers {
            let header = [&MAGIC[..], &header].concat();
            for cut in 0..header.len() {
                let what = format!("{header:02x?}, cut at {cut}");
                let parts = header.split_at(cut);
                let mut decoder = new();
                let before = decoder.size();
                let (refused, end) = ask(&mut decoder, parts, false);
                assert_eq!(end, Err(Error::NoRoom), "{what}");
                assert_eq!(decoder.size(), before, "{what}");

                let mut decoder = new();
                let (asked, end) = ask(&mut decoder, parts, true);
                assert_eq!(end, Ok(State::NeedInput), "{what}");
                assert_eq!(asked, [decoder.size()], "{what}");
                assert_eq!(asked, refused, "{what}");
                assert!(
                    asked[0] <= most_memory(Format::Zstd, LARGEST_WINDOW),
                    "{what}"
                );
            }
        }
        // One that it skips, with and without something in it. This may ask for a little more.
        for length in [0, 9, 1 << 30] {
            let header = [&SKIPPED[..4], &u32::to_le_bytes(length)].concat();
            let mut decoder = new();
            let (asked, end) = ask(&mut decoder, header.split_at(5), true);
            let right = if length == 0 {
                State::Done
            } else {
                State::NeedInput
            };
            assert_eq!(end, Ok(right), "{length} bytes to skip");
            let [asked] = asked[..] else {
                panic!("{asked:?}")
            };
            assert!(
                (decoder.size()..=decoder.size() + 2048).contains(&asked),
                "{asked}"
            );
        }
        // There is nothing to ask for one that is refused.
        let header = [&MAGIC[..], &[0, (23 - 10) << 3 | 1]].concat();
        for yes in [true, false] {
            let (asked, end) = ask(&mut new(), header.split_at(0), yes);
            assert_eq!((asked, end), (vec![], Err(Error::Window)));
        }
    }

    /// Fails if it asks only for the first frame, or for less than what it keeps from there.
    #[test]
    fn it_asks_again_for_each_frame() {
        let frame = |window: u8| {
            let header = [&MAGIC[..], &[0, (window - 10) << 3]].concat();
            [header, block(true, &[b'x'; 3000], None)].concat()
        };
        let (small, large) = (frame(12), frame(20));
        let mut decoder = Decoder::new(Format::Zstd, LARGEST_WINDOW).expect("no decoder");
        let (first, end) = ask(&mut decoder, (&small, &[]), true);
        assert_eq!((&first[..], end), (&[decoder.size()][..], Ok(State::Done)));
        let (second, end) = ask(&mut decoder, (&[], &large), true);
        assert_eq!((&second[..], end), (&[decoder.size()][..], Ok(State::Done)));
        assert!(
            second[0] > first[0] + (1 << 20),
            "{second:?} after {first:?}"
        );
        // It keeps the memory of the large one.
        let (third, end) = ask(&mut decoder, (&[], &small), true);
        assert_eq!((third, end), (second, Ok(State::Done)));

        let mut decoder = Decoder::new(Format::Zstd, LARGEST_WINDOW).expect("no decoder");
        let mut out = [0; 4096];
        let step = decoder.step(&small, &mut out, &mut |_| true);
        assert_eq!(step.expect("a good frame").written, 3000);
        let (_, end) = ask(&mut decoder, (&[], &large), false);
        assert_eq!((end, decoder.size()), (Err(Error::NoRoom), first[0]));
    }

    /// RFC 8878, section 3.1: the output of several frames is one body. Fails if the decoder
    /// stops after the first, or takes the start of a frame for a whole one.
    #[test]
    fn frames_after_each_other_are_one_body() {
        let (one, two) = (text(400), text(90));
        let packed = [
            &pack(Format::Zstd, 5, 16, &one)[..],
            &SKIPPED,
            &pack(Format::Zstd, 1, 19, &[]),
            &pack(Format::Zstd, 1, 19, &two),
        ];
        let ends: Vec<usize> = packed
            .iter()
            .scan(0, |end, frame| {
                *end += frame.len();
                Some(*end)
            })
            .collect();
        let packed = packed.concat();
        let plain = [one, two].concat();
        for cut in 0..=packed.len() {
            let (first, second) = packed.split_at(cut);
            for room in [1, 4096] {
                let (got, end) = unpack(Format::Zstd, [first, second], room);
                assert!(got == plain, "cut at {cut}, room {room}");
                assert_eq!(end, Ok(()), "cut at {cut}, room {room}");
            }
            let right = if ends.contains(&cut) {
                Ok(())
            } else {
                Err(Error::CutOff)
            };
            let (_, end) = unpack(Format::Zstd, [first], 4096);
            assert_eq!(end, right, "only {cut} bytes");
        }
    }

    /// A frame of 128 KiB blocks, of 4 bytes each.
    fn zeros(blocks: usize) -> Vec<u8> {
        let mut packed = [&MAGIC[..], &[0, 13 << 3]].concat();
        for n in 1..=blocks {
            packed.extend(block(n == blocks, &[0], Some(128 << 10)));
        }
        packed
    }

    /// Fails if there is no limit, or if a long body with little in it is refused too.
    #[test]
    fn a_bomb_is_stopped() {
        check_bomb(Format::Zstd, &zeros(2000));
        let (plain, end) = unpack(Format::Zstd, [&zeros(512)[..]], MAX_OUTPUT);
        assert_eq!((plain.len() as u64, end), (ALLOWANCE, Ok(())));
    }

    /// Fails if the checksum is not compared, or a missing dictionary is not noticed.
    #[test]
    fn a_wrong_checksum_and_a_dictionary_are_errors() {
        let frame = |sum: &[u8]| {
            let header = [&MAGIC[..], &[4, 13 << 3]].concat();
            [&header, &block(true, b"text", None)[..], sum].concat()
        };
        // The lower half of XXH64 of "text".
        let right = zstd_checksum(b"text");
        assert_eq!(both(&frame(&right)), (b"text".to_vec(), Ok(())));
        assert_eq!(both(&frame(&[1, 2, 3, 4])).1, Err(Error::Damaged));
        // One byte with the number of a dictionary.
        let header = [&MAGIC[..], &[1, 13 << 3, 7]].concat();
        let packed = [header, block(true, b"text", None)].concat();
        assert_eq!(both(&packed).1, Err(Error::Damaged));
    }

    /// What libzstd's own compressor puts at the end of a frame.
    fn zstd_checksum(plain: &[u8]) -> [u8; 4] {
        let mut context = zstd_safe::CCtx::create();
        let set = context.set_parameter(zstd_safe::CParameter::ChecksumFlag(true));
        set.expect("no checksum");
        let mut packed = [0; 100];
        let length = context.compress2(&mut packed[..], plain).expect("no room");
        *packed[..length].last_chunk().expect("too short")
    }
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The memory that zstd and Brotli take to pack and unpack, and what happens if there is none.
//!
//! In a file of its own, because this program has its own malloc. That counts what the C
//! library takes, and can refuse one request.

#![cfg(test)]

#[path = "../../../src/cache.rs"]
#[expect(
    dead_code,
    reason = "only the list of passing parts is refused memory here"
)]
mod cache;
#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "nothing is made with gzip here")]
mod codec;
#[path = "../../../src/decode/mod.rs"]
#[expect(dead_code, reason = "tests/decode.rs looks at what is decoded")]
mod decode;
#[path = "../../../src/dictionaries.rs"]
#[expect(dead_code, reason = "tests/dictionary.rs reads the files")]
mod dictionaries;

use core::cell::Cell;
use core::ffi::c_void;
use std::io::{Read, Write};
use std::panic::catch_unwind;
use std::sync::Arc;

use codec::brotli_dictionary::{self, WithDictionary};
use codec::dictionary::Dictionary;
use codec::{Codec, Encoder, Kind, Need, Op, Wrapper};
use decode::{Decoder, Error, Format, LARGEST_WINDOW, State};

unsafe extern "C" {
    // glibc's own malloc and free, under their other names.
    fn __libc_malloc(size: usize) -> *mut c_void;
    fn __libc_free(block: *mut c_void);
    fn malloc_usable_size(block: *mut c_void) -> usize;
}

/// What `malloc` and `free` saw on this thread while `watch()` ran.
#[derive(Clone, Copy)]
struct Seen {
    on: bool,
    /// Bytes taken and not given back.
    now: isize,
    /// The most that `now` has been.
    peak: isize,
    /// How many requests are granted before one is refused.
    refuse_after: Option<usize>,
    refused: bool,
}

thread_local! {
    static SEEN: Cell<Seen> = const {
        Cell::new(Seen { on: false, now: 0, peak: 0, refuse_after: None, refused: false })
    };
}

/// Replaces malloc in this program, also for the C code in it.
///
/// # Safety
///
/// As for malloc.
#[unsafe(no_mangle)]
unsafe extern "C" fn malloc(size: usize) -> *mut c_void {
    let mut seen = SEEN.get();
    if seen.on {
        let refuse = seen.refuse_after == Some(0);
        // Only one: after that, it is None.
        seen.refuse_after = seen.refuse_after.and_then(|n| n.checked_sub(1));
        seen.refused |= refuse;
        SEEN.set(seen);
        if refuse {
            return core::ptr::null_mut();
        }
    }
    // SAFETY: the caller keeps the rules of malloc, and these are the same functions.
    let (block, usable) = unsafe {
        let block = __libc_malloc(size);
        (block, malloc_usable_size(block))
    };
    if seen.on {
        seen.now += usable as isize;
        seen.peak = seen.peak.max(seen.now);
        SEEN.set(seen);
    }
    block
}

/// # Safety
///
/// As for free.
#[unsafe(no_mangle)]
unsafe extern "C" fn free(block: *mut c_void) {
    let mut seen = SEEN.get();
    if seen.on {
        // SAFETY: the block is null or from malloc, and is still there.
        seen.now -= unsafe { malloc_usable_size(block) } as isize;
        SEEN.set(seen);
    }
    // SAFETY: the caller keeps the rules of free, and this is the same function.
    unsafe { __libc_free(block) }
}

/// Lets `malloc` count from here on, and refuse the request after the next `n`, if any.
fn start(refuse_after: Option<usize>) {
    SEEN.set(Seen {
        on: true,
        now: 0,
        peak: 0,
        refuse_after,
        refused: false,
    });
}

/// Does this with `malloc` counting. All that a test does outside this is not seen.
fn watch<T>(work: impl FnOnce() -> T) -> T {
    let on = |on| SEEN.set(Seen { on, ..SEEN.get() });
    on(true);
    let result = work();
    on(false);
    result
}

/// Text that compresses, in lines that differ.
fn text(length: usize) -> Vec<u8> {
    let line = |n: u32| format!("<p>{}</p>\n", n.wrapping_mul(2_654_435_761)).into_bytes();
    (0..).flat_map(line).take(length).collect()
}

/// Bytes that do not compress.
fn noise(length: usize) -> Vec<u8> {
    let mut seed = 1u64;
    let mut byte = || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        (seed >> 24) as u8
    };
    (0..length).map(|_| byte()).collect()
}

fn zstd(level: i32, window: u8) -> Kind {
    Kind {
        codec: Codec::Zstd,
        wrapper: Wrapper::None,
        level,
        window,
    }
}

fn brotli(level: i32, window: u8) -> Kind {
    Kind {
        codec: Codec::Brotli,
        ..zstd(level, window)
    }
}

/// As much as a buffer from a file has.
const PIECE: usize = 32 * 1024;

/// Compresses the body in pieces of this size, and gives the output.
fn compress(
    encoder: &mut Encoder,
    plain: &[u8],
    piece: usize,
) -> Result<Vec<u8>, codec::CodecError> {
    let mut out = vec![0; plain.len() * 5 / 4 + 4096];
    let mut written = 0;
    let mut pieces = plain.chunks(piece).peekable();
    while let Some(piece) = pieces.next() {
        let op = if pieces.peek().is_some() {
            Op::Run
        } else {
            Op::End
        };
        let step = watch(|| encoder.step(piece, &mut out[written..], op))?;
        assert!(step.done, "{step:?}");
        written += step.written;
    }
    out.truncate(written);
    Ok(out)
}

fn unzstd(packed: &[u8], length: usize) -> Vec<u8> {
    let mut plain = vec![0; length + 1];
    let size = zstd_safe::decompress(&mut plain[..], packed).expect("damaged output");
    plain.truncate(size);
    plain
}

/// Fails if `size` leaves something out, or counts what is not there.
#[test]
fn zstd_takes_its_size() {
    let plain = text(1 << 20);
    for (level, window) in [
        (1, 10),
        (1, 19),
        (3, 19),
        (3, 23),
        (6, 21),
        (12, 19),
        (19, 23),
    ] {
        start(None);
        let mut encoder = watch(|| Encoder::new(zstd(level, window))).expect("no compressor");
        let mut sizes = Vec::new();
        // A short body that is announced, a longer one, and the short one again.
        for length in [0, 4096, 65_536, 1 << 20, 4096] {
            if length != 0 {
                encoder.set_length(length as u64).unwrap();
                compress(&mut encoder, &plain[..length], PIECE).unwrap();
                encoder.reset();
            }
            let (size, taken) = (encoder.size(), SEEN.get().now as usize);
            // Two blocks, for which malloc gives up to a page more.
            assert!(
                (size..size + 8192).contains(&taken),
                "level {level}, window {window}, {length} bytes: {taken} bytes, not {size}"
            );
            sizes.push(size);
        }
        // Little before the first step, and less for a short body than for a long one.
        assert!(sizes[0] < 16 * 1024, "{sizes:?}");
        assert!(sizes[1] < sizes[3] || window == 10, "{sizes:?}");
        watch(|| drop(encoder));
        assert_eq!(SEEN.get().now, 0, "not all is given back");
    }
}

/// The same with a dictionary, prepared or not. What was prepared is not part of the size.
#[test]
fn zstd_with_a_dictionary_takes_its_size() {
    let plain = text(1 << 20);
    for (level, is_prepared) in [(1, true), (3, false), (3, true), (6, true), (12, true)] {
        let dictionary = Dictionary::dcz(plain[..300_000].to_vec(), [0; 32]);
        if is_prepared {
            dictionary.prepare(level, usize::MAX).unwrap().unwrap();
        }
        start(None);
        let kind = Kind {
            codec: Codec::ZstdDictionary,
            wrapper: Wrapper::Dcz,
            ..zstd(level, 20)
        };
        let mut encoder = watch(|| Encoder::new(kind)).expect("no compressor");
        for length in [4096, 1 << 20, 65_536] {
            encoder.set_length(length as u64).unwrap();
            watch(|| encoder.set_dictionary(&dictionary)).unwrap();
            compress(&mut encoder, &plain[..length], PIECE).unwrap();
            let (size, taken) = (encoder.size(), SEEN.get().now as usize);
            assert!(
                (size..size + 8192).contains(&taken),
                "level {level}, {is_prepared}, {length} bytes: {taken} bytes, not {size}"
            );
            watch(|| encoder.reset());
        }

        // Fails if a reset keeps the dictionary: this one is gone from the configuration.
        let last = watch(|| {
            let dictionary = Dictionary::dcz(plain[..300_000].to_vec(), [0; 32]);
            if is_prepared {
                dictionary.prepare(level, usize::MAX).unwrap().unwrap();
            }
            encoder.set_dictionary(&dictionary).unwrap();
            dictionary
        });
        watch(|| drop(last));
        let size = encoder.size();
        assert!(SEEN.get().now as usize > size + 300_000, "not in use");
        watch(|| encoder.reset());
        let taken = SEEN.get().now as usize;
        assert!(
            (size..size + 8192).contains(&taken),
            "{taken} bytes, not {size}"
        );
        watch(|| drop(encoder));
        assert_eq!(SEEN.get().now, 0, "not all is given back");
    }
}

/// Fails if `Dictionary::most_memory` is less than a new compressor takes for a first body:
/// responses with a dictionary could use more than the budget of the worker.
#[test]
fn a_dictionary_takes_no_more_than_was_foreseen() {
    let plain = text(1 << 20);
    for level in [-1, 1, 3, 5, 6, 9, 10, 12, 15, 19] {
        for size in [2_000, 15_000, 110_000, 300_000, 1 << 20] {
            for is_prepared in [false, true] {
                let dictionary = Dictionary::dcz(plain[..size].to_vec(), [0; 32]);
                if is_prepared {
                    dictionary.prepare(level, usize::MAX).unwrap().unwrap();
                }
                for (length, known) in [
                    (1000, true),
                    (60_000, true),
                    (1 << 20, true),
                    (1 << 20, false),
                ] {
                    let announced = known.then_some(length as u64);
                    let window = dictionary.window(announced, 23);
                    let kind = Kind {
                        codec: Codec::ZstdDictionary,
                        wrapper: Wrapper::Dcz,
                        ..zstd(level, window)
                    };
                    let mut encoder = Encoder::new(kind).expect("no compressor");
                    if let Some(length) = announced {
                        encoder.set_length(length).unwrap();
                    }
                    encoder.set_dictionary(&dictionary).unwrap();
                    compress(&mut encoder, &plain[..length], PIECE).unwrap();
                    let foreseen = dictionary.most_memory(level, window, announced);
                    assert!(
                        encoder.size() <= foreseen,
                        "level {level}, dictionary {size}, {is_prepared}, {announced:?}: {} bytes, \
                         not {foreseen}",
                        encoder.size()
                    );
                }
            }
        }
    }
}

/// Fails if `most_memory` is less than a new compressor has after its first step, for example
/// after an update of libzstd, or more than about twice as much.
#[test]
fn zstd_takes_no_more_than_was_foreseen() {
    let plain = text(300_000);
    for (level, window) in (-7..=19).flat_map(|level| (10..=23).map(move |w| (level, w))) {
        for length in [100, 4096, 20_000, 70_000, 200_000, 300_000] {
            // Announced, or longer than what comes first.
            for announced in [Some(length as u64), None] {
                if announced.is_none() && length != 300_000 {
                    continue;
                }
                let kind = zstd(level, window);
                let mut encoder = Encoder::new(kind).expect("no compressor");
                if let Some(length) = announced {
                    encoder.set_length(length).unwrap();
                }
                let mut out = vec![0; length + 4096];
                let first = &plain[..length.min(PIECE)];
                encoder.step(first, &mut out, Op::Run).unwrap();
                let (size, foreseen) = (encoder.size(), kind.most_memory(announced));
                let case = format!("level {level}, window {window}, {announced:?}");
                assert!(size <= foreseen, "{case}: {size} bytes, not {foreseen}");
                let too_much = foreseen > 2 * size + 150 * 1024;
                assert!(!too_much, "{case}: only {size} bytes, not {foreseen}");
            }
        }
    }
}

/// Refuses each request of a response in turn. Fails if one is not noticed, or if a
/// compressor does not work again after it.
#[test]
fn zstd_without_memory_gives_an_error() {
    let plain = text(200_000);
    let mut refused = 0;
    for n in 0.. {
        start(Some(n));
        let result = watch(|| Encoder::new(zstd(3, 19))).and_then(|mut encoder| {
            let result = compress(&mut encoder, &plain, PIECE);
            if result.is_err() {
                encoder.reset();
                let packed = compress(&mut encoder, &plain, PIECE).expect("there is memory again");
                assert!(unzstd(&packed, plain.len()) == plain, "request {n}");
            }
            result
        });
        if !SEEN.get().refused {
            assert!(unzstd(&result.unwrap(), plain.len()) == plain);
            break;
        }
        assert!(result.is_err(), "request {n}: not noticed");
        refused += 1;
    }
    assert!(refused >= 2, "malloc is not replaced");
}

/// The same with a dictionary that is prepared. One that is not takes a few bytes from Rust
/// too, and without those the program ends.
#[test]
fn zstd_with_a_dictionary_but_without_memory_gives_an_error() {
    let plain = text(200_000);
    let dictionary = Dictionary::dcz(plain[..100_000].to_vec(), [0; 32]);
    dictionary.prepare(3, usize::MAX).unwrap().unwrap();
    let kind = Kind {
        codec: Codec::ZstdDictionary,
        wrapper: Wrapper::Dcz,
        ..zstd(3, 19)
    };
    let mut encoder = Encoder::new(kind).unwrap();
    encoder.set_dictionary(&dictionary).unwrap();
    let expected = compress(&mut encoder, &plain, PIECE).unwrap();
    let mut refused = 0;
    for n in 0.. {
        start(Some(n));
        let result = watch(|| Encoder::new(kind)).and_then(|mut encoder| {
            watch(|| encoder.set_dictionary(&dictionary))?;
            let result = compress(&mut encoder, &plain, PIECE);
            if result.is_err() {
                encoder.reset();
                encoder.set_dictionary(&dictionary).unwrap();
                let packed = compress(&mut encoder, &plain, PIECE).expect("there is memory again");
                assert!(packed == expected, "request {n}");
            }
            result
        });
        if !SEEN.get().refused {
            assert!(result.unwrap() == expected);
            break;
        }
        assert!(result.is_err(), "request {n}: not noticed");
        refused += 1;
    }
    assert!(refused >= 2, "malloc is not replaced");
}

/// The most that Brotli has while it compresses this, and its `size` for the length.
fn brotli_takes(kind: Kind, plain: &[u8], piece: usize) -> (usize, usize) {
    start(None);
    let mut encoder = watch(|| Encoder::new(kind)).expect("no compressor");
    let any = encoder.size();
    encoder.set_length(plain.len() as u64).unwrap();
    let size = encoder.size();
    compress(&mut encoder, plain, piece).unwrap();
    watch(|| drop(encoder));
    let Seen { now, peak, .. } = SEEN.get();
    assert_eq!(now, 0, "not all is given back");
    assert!(size <= any, "less for any length than for this one");
    (peak as usize, size)
}

/// Fails if `size` is less than what a body takes, for example after an update of Brotli,
/// or more than about twice as much.
#[test]
fn brotli_takes_no_more_than_its_size() {
    let text = text(1 << 22);
    let noise = noise(1 << 22);
    let digit = |byte: &u8| b"0123456789abcdef"[usize::from(byte & 15)];
    let digits: Vec<u8> = noise.iter().map(digit).collect();
    let unlike = unlike_before(1 << 22, 18);
    for (level, window) in (0..=11).flat_map(|level| [10, 16, 17, 19, 22].map(|w| (level, w))) {
        // The high levels take long, and 4 MiB does so at any level.
        let most = match level {
            0..=8 if window == 22 => 1 << 22,
            0..=8 => 1 << 20,
            9 => 262_144,
            _ => 65_536,
        };
        for length in [1000, 9000, 65_536, 262_144, 1 << 20, 1 << 22] {
            if length > most {
                break;
            }
            // Digits take the most at many levels, two letters at level 11, and noise at the
            // others. A body in several small pieces takes a whole window at once.
            let few = (length / 3 + 1).min(PIECE);
            let ways = [
                (&digits, PIECE),
                (&noise, 2 * PIECE),
                (&digits, few),
                (&text, few),
                (&unlike, PIECE),
            ];
            let taken = ways
                .map(|(body, piece)| brotli_takes(brotli(level, window), &body[..length], piece));
            let (peak, size) = taken.into_iter().max().unwrap();
            let case = format!("level {level}, window {window}, {length} bytes");
            assert!(peak <= size, "{case}: {peak} bytes, not {size}");
            // Below level 2 there is little to be wrong about.
            let too_much = size > 2 * peak + 150 * 1024;
            assert!(!too_much, "{case}: only {peak} bytes, not {size}");
        }
    }
}

/// As `brotli_takes`, with a flush after the first bytes.
fn brotli_takes_flushed(kind: Kind, plain: &[u8], first: usize) -> (usize, usize) {
    start(None);
    let mut encoder = watch(|| Encoder::new(kind)).expect("no compressor");
    encoder.set_length(plain.len() as u64).unwrap();
    let size = encoder.size();
    let mut out = vec![0; plain.len() * 5 / 4 + 4096];
    let step = watch(|| encoder.step(&plain[..first], &mut out, Op::Flush)).unwrap();
    assert!(step.done, "{step:?}");
    compress(&mut encoder, &plain[first..], PIECE).unwrap();
    watch(|| drop(encoder));
    let Seen { now, peak, .. } = SEEN.get();
    assert_eq!(now, 0, "not all is given back");
    (peak as usize, size)
}

/// A list of zeros and ones, as JSON has it.
fn zeros_and_ones(length: usize) -> Vec<u8> {
    let item = |byte: &u8| [b'0' + (byte & 1), b','];
    let items = noise(length / 2 + 1);
    items.iter().flat_map(item).take(length).collect()
}

/// Two letters, each the one that came least after what is before it: of its last 3 to `most`
/// letters, most were followed by the other one. So there are many matches everywhere.
fn unlike_before(length: usize, most: usize) -> Vec<u8> {
    // For each context, with a one before it: which letter came last, 0 for none.
    let mut last = vec![0_i8; 2 << most];
    let mut before = 0;
    let mut letter = |at: usize| {
        let contexts = (3..=at.min(most)).map(|n| (1 << n) | (before & ((1 << n) - 1)));
        let sum: i32 = contexts.clone().map(|c| i32::from(last[c])).sum();
        let is_b = sum < 0;
        for context in contexts {
            last[context] = if is_b { 1 } else { -1 };
        }
        before = (before << 1) | usize::from(is_b);
        b'a' + u8::from(is_b)
    };
    (0..length).map(&mut letter).collect()
}

/// Blocks of 256 KiB with the beginnings of many strings, and then one with the strings. The
/// long beginnings come first, so the library notes a longer match with each one it looks at.
fn beginnings(blocks: usize, is_noise: bool) -> Vec<u8> {
    const BLOCK: usize = 1 << 18;
    let mut strings = noise(BLOCK);
    if !is_noise {
        strings.iter_mut().for_each(|b| *b = b'a' + (*b >> 3 & 1));
    }
    let mut body = Vec::with_capacity((blocks + 1) * BLOCK);
    'full: for end in (1..126).rev() {
        for string in strings.as_chunks::<126>().0 {
            if body.len() + end + 1 > blocks * BLOCK {
                break 'full;
            }
            body.extend_from_slice(&string[..end]);
            // An a for a b, and a b for an a.
            body.push(string[end] ^ 3);
        }
    }
    body.resize(blocks * BLOCK, b'.');
    body.extend_from_slice(&strings);
    body
}

/// Level 11 notes every match of a block, in an array that it doubles when that is full. Fails
/// if `size` counts fewer doublings than there are: two for these bodies in windows up to
/// 1 MiB, and more if a larger window has laid out matches for a whole block.
#[test]
fn brotli_11_takes_no_more_than_its_size_with_many_matches() {
    let json = zeros_and_ones(1 << 20);
    let unlike = unlike_before(140_000, 18);
    let with_flush = |body: &[u8], first| brotli_takes_flushed(brotli(11, 18), body, first);
    let whole = |window, body: &[u8]| brotli_takes(brotli(11, window), body, PIECE);
    let taken = [
        ("14 bits, 64 KiB", whole(14, &unlike_before(1 << 16, 12))),
        ("16 bits, 64 KiB", whole(16, &unlike[..1 << 16])),
        ("18 bits, JSON", whole(18, &json)),
        ("19 bits, JSON", whole(19, &json)),
        ("a flush", with_flush(&json[..16_384 + 262_144], 16_384)),
        // Then the encoder does not know how short the body is, and has tables for 256 KiB.
        ("an early flush", with_flush(&unlike, 64)),
        ("22 bits", whole(22, &beginnings(9, false))),
        ("24 bits", whole(24, &beginnings(35, true))),
    ];
    for (case, (peak, size)) in taken {
        assert!(peak <= size, "{case}: {peak} bytes, not {size}");
        assert!(size < peak + peak / 4, "{case}: only {peak} bytes");
    }
}

/// As the early flush at level 11. Fails if `size` takes it that the encoder knows the length:
/// after a flush, it has room in its tree for a full window.
#[test]
fn brotli_10_takes_no_more_than_its_size_after_a_flush() {
    let digit = |byte: &u8| b"0123456789abcdef"[usize::from(byte & 15)];
    let digits: Vec<u8> = noise(140_000).iter().map(digit).collect();
    for (window, length, first) in [(17, 66_000, 2062), (18, 131_073, 4096), (18, 140_000, 4375)] {
        let (peak, size) = brotli_takes_flushed(brotli(10, window), &digits[..length], first);
        assert!(peak <= size, "{length} bytes: {peak} bytes, not {size}");
        assert!(size < peak + peak / 4, "{length} bytes: only {peak} bytes");
    }
}

/// The same for level 10 and the windows above 512 KiB, which `brotli_window` allows. Fails if
/// `size` leaves out what waits for a large meta-block. A dictionary makes no difference.
#[test]
fn brotli_10_takes_no_more_than_its_size_in_a_large_window() {
    let digit = |byte: &u8| b"0123456789abcdef"[usize::from(byte & 15)];
    let digits: Vec<u8> = noise(1 << 21).iter().map(digit).collect();
    let dictionary = dcb(&digits[..100_000]);
    // About where the encoder has the most for each window.
    for (window, length) in [
        (20, 600_000),
        (21, 800_000),
        (22, 3 << 19),
        (23, 1 << 21),
        (24, 1 << 21),
    ] {
        let body = &digits[..length];
        let (peak, size) = brotli_takes(brotli(10, window), body, PIECE);
        assert!(peak <= size, "window {window}: {peak} bytes, not {size}");
        assert!(size < peak + peak / 4, "window {window}: only {peak} bytes");
        if window == 20 {
            let (peak, size) = dcb_takes((10, window), &dictionary, body, PIECE);
            assert!(peak <= size, "with a dictionary: {peak} bytes, not {size}");
        }
    }
}

/// Refuses each request of a response in turn. Fails without the define in
/// .cargo/config.toml: the program ends. Fails without `check` in src/codec/brotli.rs: a
/// body that comes in one step is empty then, and that is reported as a success.
#[test]
fn brotli_without_memory_gives_an_error() {
    let ways = [
        (0, 60_000, 60_000),
        (0, 60_000, 7000),
        (1, 60_000, 60_000),
        (1, 60_000, 7000),
        (5, 60_000, 60_000),
        (5, 60_000, 7000),
        (9, 60_000, 60_000),
        // This one is slow.
        (11, 9000, 9000),
        (11, 9000, 2000),
    ];
    for (level, length, piece) in ways {
        let plain = text(length);
        let mut refused = 0;
        for n in 0.. {
            start(Some(n));
            let Ok(encoder) = catch_unwind(|| watch(|| Encoder::new(brotli(level, 19)))) else {
                // Only if malloc refuses less than it just gave. The filter ends the
                // request on a panic, and the worker goes on.
                assert_eq!(n, 1, "level {level}");
                refused += 1;
                continue;
            };
            let result = encoder.and_then(|mut encoder| compress(&mut encoder, &plain, piece));
            if !SEEN.get().refused {
                let mut unpacked = Vec::new();
                let packed = result.unwrap();
                let mut reader = brotlic::DecompressorReader::new(&packed[..]);
                reader.read_to_end(&mut unpacked).expect("damaged output");
                assert!(unpacked == plain, "level {level}");
                break;
            }
            assert!(result.is_err(), "level {level}, request {n}: not noticed");
            refused += 1;
        }
        assert!(refused > 3, "malloc is not replaced");
    }
}

fn dcb(bytes: &[u8]) -> brotli_dictionary::Dictionary {
    let bytes = Arc::new(bytes.to_vec());
    let made = brotli_dictionary::Dictionary::prepare(bytes, [7; 32], usize::MAX);
    made.expect("not prepared").expect("no room")
}

/// As `compress`.
fn compress_dcb(
    encoder: &mut WithDictionary,
    plain: &[u8],
    piece: usize,
) -> Result<Vec<u8>, codec::CodecError> {
    let mut out = vec![0; plain.len() * 5 / 4 + 4096];
    let (mut read, mut written) = (0, 0);
    loop {
        let next = plain.len().min(read + piece);
        let op = if next < plain.len() { Op::Run } else { Op::End };
        let step = watch(|| encoder.step(&plain[read..next], &mut out[written..], op))?;
        assert!(step.done, "{step:?}");
        read = next;
        written += step.written;
        if op == Op::End {
            out.truncate(written);
            return Ok(out);
        }
    }
}

/// Refuses each request in turn: of a table, and then of a response. Fails without the define in
/// .cargo/config.toml: the program ends. Fails if `Shared::new` takes a null pointer for an
/// encoder, or without `check` in src/codec/brotli.rs.
#[test]
fn brotli_with_a_dictionary_but_without_memory_gives_an_error() {
    let plain = text(60_000);
    let bytes = Arc::new(plain[20_000..].to_vec());
    let prepare = || {
        let bytes = bytes.clone();
        watch(|| brotli_dictionary::Dictionary::prepare(bytes, [7; 32], usize::MAX))
    };
    // What the library notes about its own memory, a table to make the other one from, and that
    // one. The next is Rust's, which ends the program.
    for n in 0..3 {
        start(Some(n));
        let made = prepare();
        assert!(SEEN.get().refused, "malloc is not replaced");
        assert!(made.is_err(), "request {n}: not noticed");
        assert_eq!(SEEN.get().now, 0, "request {n}: not all is given back");
    }
    let dictionary = prepare().unwrap().unwrap();

    for (level, length, piece) in [
        (5, 60_000, 60_000),
        (5, 60_000, 7000),
        (9, 60_000, 60_000),
        (10, 9000, 9000),
        (10, 9000, 2000),
    ] {
        let plain = &plain[..length];
        // The last request of the case before was not reached, and is still to be refused.
        start(None);
        let mut encoder = WithDictionary::new(level, 19).unwrap();
        encoder.set_dictionary(&dictionary).unwrap();
        let expected = compress_dcb(&mut encoder, plain, piece).unwrap();
        let mut refused = 0;
        for n in 0.. {
            start(Some(n));
            let result = watch(|| encoder.set_dictionary(&dictionary))
                .and_then(|()| compress_dcb(&mut encoder, plain, piece));
            // The body is over, with or without an error.
            assert_eq!(SEEN.get().now, 0, "level {level}, request {n}");
            if !SEEN.get().refused {
                assert!(result.unwrap() == expected, "level {level}");
                break;
            }
            assert!(result.is_err(), "level {level}, request {n}: not noticed");
            refused += 1;
        }
        assert!(refused > 3, "malloc is not replaced");
    }
}

/// The most that a body takes with this dictionary, and its `size` for the length.
fn dcb_takes(
    (level, window): (i32, u8),
    dictionary: &brotli_dictionary::Dictionary,
    plain: &[u8],
    piece: usize,
) -> (usize, usize) {
    start(None);
    let mut encoder = WithDictionary::new(level, window).unwrap();
    let any = encoder.size();
    encoder.set_length(plain.len() as u64);
    let size = encoder.size();
    watch(|| encoder.set_dictionary(dictionary)).unwrap();
    compress_dcb(&mut encoder, plain, piece).unwrap();
    let Seen { now, peak, .. } = SEEN.get();
    assert_eq!(now, 0, "not all is given back");
    assert!(size <= any, "less for any length than for this one");
    (peak as usize, size)
}

/// A dictionary with as many matches as the library looks at, and a body that has them nearly
/// everywhere. The dictionary has the start of each block with 32 different ends, the short
/// ones last. The library begins with the last one, and notes each that is longer.
fn stairs(length: usize) -> (Vec<u8>, Vec<u8>) {
    const BLOCK: usize = 96;
    let blocks = noise(64 * BLOCK);
    let mut dictionary = Vec::new();
    for block in blocks.chunks(BLOCK) {
        for end in (48..80).rev() {
            dictionary.extend_from_slice(&block[..end]);
            dictionary.push(!block[end]);
        }
    }
    let order = noise(length / 80 + 1);
    let start = |n: &u8| usize::from(n % 64) * BLOCK;
    let body = order.iter().flat_map(|n| &blocks[start(n)..][..80]);
    (dictionary, body.copied().take(length).collect())
}

/// As `brotli_takes_no_more_than_its_size`. Fails at level 11, which is why that has no
/// dictionary: it keeps every match, and this one gives 32 more at each place of "stairs".
#[test]
fn brotli_with_a_dictionary_takes_no_more_than_its_size() {
    const MOST: usize = 1 << 20;
    let noise = noise(MOST);
    let digit = |byte: &u8| b"0123456789abcdef"[usize::from(byte & 15)];
    let digits: Vec<u8> = noise.iter().map(digit).collect();
    let (steps, stairs) = stairs(MOST);
    // It has the end of each long body, and nothing of the others.
    let [of_digits, of_noise] = [&digits, &noise].map(|body| dcb(&body[MOST - 300_000..]));
    let of_stairs = dcb(&steps);
    for (level, window) in
        brotli_dictionary::LEVELS.flat_map(|level| [10, 16, 17, 19, 22].map(|w| (level, w)))
    {
        for length in [1000, 9000, 65_536, 262_144, MOST] {
            // As there: these take long.
            if (level > 8 && length > 262_144) || (level > 9 && length > 65_536 && window != 19) {
                break;
            }
            let few = (length / 3 + 1).min(PIECE);
            let ways = [
                (&of_digits, &digits, PIECE),
                (&of_digits, &digits, few),
                (&of_noise, &noise, 2 * PIECE),
                (&of_stairs, &stairs, 2 * PIECE),
                (&of_stairs, &stairs, few),
            ];
            let taken = ways.map(|(dictionary, body, piece)| {
                dcb_takes((level, window), dictionary, &body[..length], piece)
            });
            let (peak, size) = taken.into_iter().max().unwrap();
            let case = format!("level {level}, window {window}, {length} bytes");
            assert!(peak <= size, "{case}: {peak} bytes, not {size}");
            let too_much = size > 2 * peak + 150 * 1024;
            assert!(!too_much, "{case}: only {peak} bytes, not {size}");
        }
    }
}

/// Parts of 80 bytes, each with 8 letters of its own, so that the encoder finds many types.
fn unlike_parts(length: usize) -> Vec<u8> {
    let noise = noise(length + 4096);
    let letter = |i: usize| noise[i / 80 * 13 % 4000 + usize::from(noise[i + 4095] % 8)];
    (0..length).map(letter).collect()
}

/// Fails if `Need::passing` leaves out the histograms that levels 10 and 11 take for the types of
/// a body with many unlike parts, or if `Need::own` leaves out what is there between two steps.
#[test]
fn brotli_takes_no_more_than_its_need_with_many_types() {
    for (level, window, length) in [
        (10, 10, 24_000),
        (10, 14, 9000),
        (10, 15, 24_000),
        (11, 10, 9000),
        (11, 14, 9000),
    ] {
        let kind = brotli(level, window);
        let body = unlike_parts(length);
        let case = format!("level {level}, window {window}, {length} bytes");
        let (peak, own) = brotli_takes(kind, &body, PIECE);
        let need = kind.need(Some(length as u64));
        assert_eq!(need.own, own, "{case}");
        let most = own + need.passing;
        assert!(peak <= most, "{case}: {peak} bytes, not {most}");

        start(None);
        let mut encoder = watch(|| Encoder::new(kind)).expect("no compressor");
        let mut most = 0;
        let mut out = vec![0; 1 << 16];
        for (piece, op) in [(&body[..5000], Op::Run), (&body[5000..], Op::End)] {
            let mut read = 0;
            loop {
                let step = watch(|| encoder.step(&piece[read..], &mut out, op)).unwrap();
                read += step.read;
                most = most.max(SEEN.get().now as usize);
                if step.done {
                    break;
                }
            }
        }
        watch(|| drop(encoder));
        assert!(
            most <= own,
            "{case}: {most} bytes between two steps, not {own}"
        );
        assert!(peak > own, "{case}: {peak} bytes do not show the types");
    }
}

/// The kind of compressor that makes a body for this decoder.
fn packer(format: Format, level: i32, window: u8) -> Kind {
    match format {
        Format::Brotli => brotli(level, window),
        Format::Zstd => zstd(level, window),
    }
}

/// Unpacks a body that comes in pieces of this size, and gives the output. `size` is asked
/// after every step.
fn unpack(packed: &[u8], format: Format, piece: usize) -> Result<Vec<u8>, Error> {
    let mut decoder = watch(|| Decoder::new(format, LARGEST_WINDOW))?;
    // What it said that it takes.
    let mut told = decoder.size();
    let (mut plain, mut out) = (Vec::new(), vec![0; PIECE]);
    for mut piece in packed.chunks(piece) {
        loop {
            let step = watch(|| {
                decoder.step(piece, &mut out, &mut |bytes| {
                    let now = SEEN.get().now as usize;
                    assert!(
                        now <= told + 16 * 1024,
                        "{format:?}: {now} bytes, not {told}"
                    );
                    told = bytes;
                    true
                })
            })?;
            plain.extend_from_slice(&out[..step.written]);
            piece = &piece[step.read..];
            let (size, now) = (decoder.size(), SEEN.get().now as usize);
            // malloc rounds each block up, and has page-sized ones of its own.
            assert!(
                now <= size + 16 * 1024,
                "{format:?}: {now} bytes, not {size}"
            );
            assert!(size <= told, "{format:?}: {size} bytes, but it said {told}");
            if step.state != State::OutputFull {
                break;
            }
        }
    }
    decoder.finish()?;
    watch(|| drop(decoder));
    Ok(plain)
}

/// Fails if a decoder takes more than `most_memory()` says, for example after an update of
/// a library, or if that is far more than a body can need.
#[test]
fn a_decoder_takes_no_more_than_its_most() {
    // Parts that differ, so that Brotli has many codes, in more than the largest window.
    let parts = [text(300_000), noise(300_000), text(9000), vec![7; 100_000]];
    let plain: Vec<u8> = parts.concat().into_iter().cycle().take(9 << 20).collect();
    for format in [Format::Brotli, Format::Zstd] {
        for (level, window) in [(5, 10), (5, 16), (9, 19), (5, 22), (9, 23)] {
            let kind = packer(format, level, window);
            let packed = compress(&mut Encoder::new(kind).unwrap(), &plain, PIECE).unwrap();
            for piece in [1000, packed.len()] {
                start(None);
                let got = unpack(&packed, format, piece).expect("damaged");
                assert!(got == plain, "{format:?}, window {window}");
                let Seen { now, peak, .. } = SEEN.get();
                assert_eq!(now, 0, "{format:?}: not all is given back");
                let most = decode::most_memory(format, window);
                let peak = peak as usize;
                println!("{format:?}, window {window}: {peak} bytes, at most {most}");
                let case = format!("{format:?}, window {window}: {peak} bytes, not {most}");
                assert!(peak <= most + 16 * 1024, "{case}");
                // Brotli counts the largest codes, which need 2.6 MiB.
                assert!(most < peak + peak / 2 + (3 << 20), "{case}");
            }
        }
    }
}

/// Fails if a body that is refused for its window can make the decoder take that window.
#[test]
fn a_refused_window_takes_no_memory() {
    // Brotli with 16 MiB, and a frame of zstd with 128 MiB.
    for (format, packed) in [
        (Format::Brotli, &[0x0f, 0, 0, 0, 0, 0, 0][..]),
        (Format::Zstd, &[0x28, 0xb5, 0x2f, 0xfd, 0, 17 << 3, 1, 0, 0]),
    ] {
        start(None);
        assert_eq!(unpack(packed, format, 100), Err(Error::Window));
        let peak = SEEN.get().peak;
        println!("{format:?}: {peak} bytes");
        assert!(peak < 200 * 1024, "{format:?}: {peak} bytes");
    }
}

/// Fails if a frame gets memory although the caller says that there is no room for it.
#[test]
fn a_frame_without_room_takes_no_memory() {
    let plain = text(100_000);
    let mut encoder = Encoder::new(zstd(3, 22)).unwrap();
    let packed = compress(&mut encoder, &plain, PIECE).unwrap();
    drop(encoder);
    start(None);
    let mut decoder = watch(|| Decoder::new(Format::Zstd, LARGEST_WINDOW)).unwrap();
    let before = SEEN.get().peak;
    let result = watch(|| decoder.step(&packed, &mut [0; 100], &mut |_| false));
    assert_eq!(result, Err(Error::NoRoom));
    assert_eq!(SEEN.get().peak, before);
}

/// Refuses each request of a decoder in turn: that is an error, not a panic or a body.
#[test]
fn a_decoder_without_memory_gives_an_error() {
    // Large enough for Brotli to make its window larger on the way.
    let plain = [text(200_000), noise(100_000)].concat();
    // libzstd has one request for the decoder, and one for the window and the input together.
    for (format, least) in [(Format::Brotli, 5), (Format::Zstd, 2)] {
        let kind = packer(format, 9, 19);
        // Or what the last round did not come to refuse is refused here.
        start(None);
        let packed = compress(&mut Encoder::new(kind).unwrap(), &plain, PIECE).unwrap();
        let mut refused = 0;
        for n in 0.. {
            start(Some(n));
            let result = unpack(&packed, format, 7000);
            if !SEEN.get().refused {
                assert!(result.as_ref() == Ok(&plain), "{format:?}");
                break;
            }
            assert_eq!(result, Err(Error::NoMemory), "{format:?}, request {n}");
            refused += 1;
        }
        println!("{format:?}: {refused} requests refused");
        assert!(refused >= least, "malloc is not replaced");
    }
}

/// Fails if a response is let in when there is no memory to note its passing part, or if a
/// share that could not be noted counts for something.
#[test]
fn no_memory_for_the_list_of_passing_parts_refuses_the_response() {
    let need = Need {
        own: 100,
        passing: 500,
    };
    assert_eq!(cache::in_use(), 0);
    start(Some(0));
    let refused = watch(|| cache::reserve(need, usize::MAX));
    assert!(SEEN.get().refused, "malloc is not replaced");
    assert!(refused.is_none(), "not noticed");
    assert_eq!(cache::in_use(), 0);
    let share = cache::reserve(need, usize::MAX).expect("there is memory again");
    assert_eq!(cache::in_use(), need.own + need.passing);
    drop(share);
    assert_eq!(cache::in_use(), 0);
}

/// Fails if a dictionary that cannot be prepared for a level is taken as prepared, or as one
/// that only has no room, and the error does not name its file.
#[test]
fn no_memory_to_prepare_a_dictionary_is_an_error() {
    let path = std::env::temp_dir().join(format!("autocompress-alloc-{}", std::process::id()));
    // An earlier run with the same process ID may have left the file. Then only a new file: a
    // link that another user put there, and that cannot be removed, is not written through.
    let _ = std::fs::remove_file(&path);
    let mut file = std::fs::File::create_new(&path).unwrap();
    file.write_all(&text(10_000)).unwrap();
    drop(file);
    let mut loader = dictionaries::Loader::default();
    let mut list = dictionaries::Dictionaries::default();
    list.add(&mut loader, &path, None).unwrap();
    std::fs::remove_file(&path).unwrap();
    // The first request is Rust's, which would end the program. The next is libzstd's.
    start(Some(1));
    let made = watch(|| list.prepare(&mut loader, 3).map(|left_out| left_out.len()));
    assert!(SEEN.get().refused, "malloc is not replaced");
    let error = made.expect_err("not noticed");
    assert!(error.contains(path.to_str().unwrap()), "{error}");
    assert!(list.prepare(&mut loader, 3).unwrap().is_empty());
}

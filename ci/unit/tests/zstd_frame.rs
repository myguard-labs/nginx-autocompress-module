// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/static_files/zstd_frame.rs. Every test names a change that makes it
//! fail.

#![cfg(test)]

#[path = "../../../src/static_files/zstd_frame.rs"]
mod zstd_frame;

use std::io;

use zstd_frame::{HEADER, LARGEST_WINDOW, MOST_SKIPPED, Problem, check};
use zstd_safe::{CCtx, CParameter};

/// What verdict() gives for a file that needs a dictionary. No window is this small.
const DICTIONARY: u64 = 1;

/// The verdict on these bytes as a whole file: 0 if it is good, the window if that is too
/// large, `DICTIONARY` if it needs one, `None` if it is not zstd.
fn verdict(file: &[u8]) -> Option<u64> {
    let result = check(|place, header| {
        let rest = usize::try_from(place)
            .ok()
            .and_then(|place| file.get(place..));
        let rest = rest.unwrap_or_default();
        let there = rest.len().min(HEADER);
        header[..there].copy_from_slice(&rest[..there]);
        Ok(there)
    });
    match result {
        Ok(()) => Some(0),
        Err(Problem::Window(window)) => Some(window),
        Err(Problem::Dictionary(_)) => Some(DICTIONARY),
        Err(Problem::NotZstd) => None,
        Err(Problem::Read(error)) => panic!("{error}"),
    }
}

/// A frame header with this descriptor and what follows it.
fn header(descriptor: u8, rest: &[u8]) -> Vec<u8> {
    let magic = 0xfd2f_b528_u32.to_le_bytes();
    [&magic[..], &[descriptor], rest].concat()
}

fn skipped(kind: u32, length: usize) -> Vec<u8> {
    let magic = (0x184d_2a50 + kind).to_le_bytes();
    let size = u32::try_from(length).unwrap().to_le_bytes();
    [&magic[..], &size, &vec![0; length]].concat()
}

/// Fails if the window of a frame without a length is read wrong, or the limit moves.
#[test]
fn the_window_byte() {
    // Exponent 13 is 8 MiB, and each step of the lowest three bits is an eighth more.
    assert_eq!(verdict(&header(0, &[13 << 3])), Some(0));
    assert_eq!(verdict(&header(0, &[12 << 3 | 7])), Some(0));
    assert_eq!(
        verdict(&header(0, &[13 << 3 | 1])),
        Some(LARGEST_WINDOW * 9 / 8)
    );
    assert_eq!(verdict(&header(0, &[17 << 3])), Some(128 << 20));
    assert_eq!(verdict(&header(0, &[0xff])), Some((1 << 41) / 8 * 15));
}

/// Fails if the length of a frame in one segment, which is its window, is read from the wrong
/// place or with the wrong size.
#[test]
fn one_segment() {
    let limit = LARGEST_WINDOW.to_le_bytes();
    let above = (LARGEST_WINDOW + 1).to_le_bytes();
    for (dictionary, size) in [(0_u8, 0), (1, 1), (2, 2), (3, 4)] {
        let id = vec![0xff; size];
        let file = |flag: u8, length: &[u8]| {
            header(flag << 6 | 0x20 | dictionary, &[&id, length].concat())
        };
        let good = if size == 0 { 0 } else { DICTIONARY };
        assert_eq!(verdict(&file(0, &[0xff])), Some(good));
        assert_eq!(verdict(&file(1, &[0xff, 0xff])), Some(good));
        assert_eq!(verdict(&file(2, &limit[..4])), Some(good));
        assert_eq!(verdict(&file(2, &above[..4])), Some(LARGEST_WINDOW + 1));
        assert_eq!(verdict(&file(3, &limit)), Some(good));
        assert_eq!(verdict(&file(3, &above)), Some(LARGEST_WINDOW + 1));
        assert_eq!(verdict(&file(3, &[0xff; 8])), Some(u64::MAX));
        // Cut off in the length.
        assert_eq!(verdict(&file(0, &[])), None);
        assert_eq!(verdict(&file(1, &limit[..1])), None);
        assert_eq!(verdict(&file(2, &limit[..3])), None);
        assert_eq!(verdict(&file(3, &limit[..7])), None);
    }
}

/// Fails if a file passes that no browser can unpack without a dictionary, or if its number
/// is read from the wrong place. The number 0 says that there is none.
#[test]
fn a_dictionary() {
    let number = |file: &[u8]| {
        let result = check(|_, header| {
            header[..file.len()].copy_from_slice(file);
            Ok(file.len())
        });
        match result {
            Ok(()) => None,
            Err(Problem::Dictionary(number)) => Some(number),
            Err(problem) => panic!("{problem:?}"),
        }
    };
    for (kind, bytes, expected) in [
        (1_u8, &[7][..], Some(7)),
        (2, &[1, 2], Some(0x0201)),
        (3, &[1, 2, 3, 4], Some(0x0403_0201)),
        (1, &[0], None),
        (2, &[0; 2], None),
        (3, &[0; 4], None),
        // Any byte that is not 0 counts.
        (3, &[0, 0, 0, 1], Some(1 << 24)),
    ] {
        // The window byte, or the length of one segment, is around it.
        assert_eq!(number(&header(kind, &[&[8], bytes].concat())), expected);
        assert_eq!(
            number(&header(0x20 | kind, &[bytes, &[9]].concat())),
            expected
        );
    }
}

/// Fails if another file passes, or a header that ends too early.
#[test]
fn not_zstd() {
    let good = header(0, &[13 << 3]);
    for length in 0..good.len() {
        assert_eq!(verdict(&good[..length]), None, "{length} bytes");
    }
    assert_eq!(verdict(b"<html><body>hello</body></html>"), None);
    assert_eq!(verdict(&[0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 3]), None);
    // The bit that no version of the format uses yet.
    assert_eq!(verdict(&header(0x08, &[0])), None);
    // Other bits that say nothing about the window.
    assert_eq!(verdict(&header(0x10 | 0x04, &[0])), Some(0));
}

/// Fails if a header with a window passes without the dictionary or the length that it
/// announces.
#[test]
fn cut_off_after_the_window() {
    for (dictionary, size) in [(0_u8, 0), (1, 1), (2, 2), (3, 4)] {
        for (flag, bytes) in [(0_u8, 0), (1, 2), (2, 4), (3, 8)] {
            let whole = header(flag << 6 | dictionary, &vec![0; 1 + size + bytes]);
            assert_eq!(verdict(&whole), Some(0));
            assert_eq!(
                verdict(&whole[..whole.len() - 1]),
                None,
                "{flag}, {dictionary}"
            );
        }
    }
}

/// Fails if such a frame counts as data, hides what comes after it, or is searched past
/// without end.
#[test]
fn frames_without_data() {
    let good = header(0, &[0]);
    let wide = header(0, &[17 << 3]);
    for (kind, length) in [(0, 0), (15, 1), (7, 32), (3, 100_000)] {
        let first = skipped(kind, length);
        assert_eq!(verdict(&[&first[..], &good].concat()), Some(0));
        assert_eq!(verdict(&[&first[..], &wide].concat()), Some(128 << 20));
        assert_eq!(verdict(&first), None);
        assert_eq!(verdict(&first[..7]), None);
        let most = first.repeat(MOST_SKIPPED);
        assert_eq!(verdict(&[&most[..], &good].concat()), Some(0));
        assert_eq!(verdict(&[&most[..], &first, &good].concat()), None);
    }
    // It says that it goes on past the end of the file.
    let mut longer = skipped(0, 8);
    longer[4..8].fill(0xff);
    assert_eq!(verdict(&longer), None);
}

/// Fails if a read error is taken for a bad file.
#[test]
fn a_read_error() {
    let result = check(|_, _| Err(io::Error::from_raw_os_error(5)));
    assert!(matches!(result, Err(Problem::Read(error)) if error.raw_os_error() == Some(5)));
}

/// Fails if the module and libzstd read the header in another way.
#[test]
fn what_libzstd_writes() {
    for (length, known) in [
        (0, true),
        (200, true),
        (300, true),
        (70_000, true),
        (300, false),
    ] {
        for window in [10, 17, 23, 24, 27] {
            let plain = vec![b'a'; length];
            let mut context = CCtx::create();
            context
                .set_parameter(CParameter::WindowLog(window))
                .unwrap();
            if known {
                context.set_pledged_src_size(Some(length as u64)).unwrap();
            }
            let mut packed = vec![0; 1000];
            let mut output = zstd_safe::OutBuffer::around(&mut packed[..]);
            let mut input = zstd_safe::InBuffer::around(&plain);
            while input.pos() < length {
                context.compress_stream(&mut output, &mut input).unwrap();
            }
            assert_eq!(context.end_stream(&mut output).unwrap(), 0);
            // A known length makes the window smaller.
            let wide = !known && window > 23;
            let expected = if wide { 1 << window } else { 0 };
            assert_eq!(
                verdict(output.as_slice()),
                Some(expected),
                "{length}, {window}"
            );
        }
    }
}

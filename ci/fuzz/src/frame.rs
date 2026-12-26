// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Any bytes as a `.zst` file, through src/static_files/zstd_frame.rs, compared with libzstd.
//!
//! What the module calls good, libzstd must start to decode with the window of a browser. What
//! the module refuses, libzstd must refuse for the same reason. Where the two may differ, the
//! code below says why. Only the headers are compared: what comes after them can be damaged,
//! and the module does not look at it.

#![no_main]

use libfuzzer_sys::fuzz_target;
use zstd_frame::{HEADER, LARGEST_WINDOW, MOST_SKIPPED, Problem, check};
use zstd_safe::{
    DCtx, DParameter, FrameHeader, FrameHeaderStatus, FrameType, InBuffer, OutBuffer,
    find_frame_compressed_size, get_error_name, get_frame_header,
};

#[path = "../../../src/static_files/zstd_frame.rs"]
mod zstd_frame;

/// The window log of LARGEST_WINDOW.
const BROWSER: u32 = 23;
/// The largest window that libzstd knows, on 64 bits.
const LIBZSTD_WINDOW: u64 = 15 << (31 - 3);
const TOO_LARGE: &str = "Frame requires too much memory for decoding";
const WRONG_DICTIONARY: &str = "Dictionary mismatch";

fuzz_target!(|file: &[u8]| {
    assert_eq!(1 << BROWSER, LARGEST_WINDOW);
    let verdict = check(|place, header: &mut [u8; HEADER]| {
        let rest = usize::try_from(place)
            .ok()
            .and_then(|place| file.get(place..));
        let rest = rest.unwrap_or_default();
        let there = rest.len().min(HEADER);
        header[..there].copy_from_slice(&rest[..there]);
        Ok(there)
    });
    let first = first_with_data(file);
    match (verdict, first.found) {
        // Each frame without data costs a read, so the module gives up after a few of them,
        // whatever comes next. This must be the first arm, or a file that passes after more
        // of them would not be noticed.
        (verdict, _) if first.skipped > MOST_SKIPPED => {
            assert!(matches!(verdict, Err(Problem::NotZstd)), "{verdict:?}");
        }
        (Ok(()), Found::Data(header)) => {
            assert!(header.windowSize <= LARGEST_WINDOW, "{header:?}");
            // With everything before it, as a client gets it.
            let end = first.place + header.headerSize as usize;
            if let Err(reason) = start(&file[..end]) {
                panic!("called good, but libzstd says: {reason}, {header:?}");
            }
        }
        (Err(Problem::Window(window)), Found::Data(header)) => {
            assert!(window > LARGEST_WINDOW);
            assert_eq!(window, header.windowSize);
            let end = first.place + header.headerSize as usize;
            // libzstd checks the dictionary before the streaming window limit.
            let reason = if header.dictID == 0 {
                TOO_LARGE
            } else {
                WRONG_DICTIONARY
            };
            assert_eq!(start(&file[..end]), Err(reason), "{header:?}");
        }
        // For a window that it cannot make at all, libzstd does not give the size.
        (Err(Problem::Window(window)), Found::Error(reason)) => {
            assert_eq!(reason, TOO_LARGE);
            assert!(window > LIBZSTD_WINDOW, "{window}");
        }
        (Err(Problem::Dictionary(number)), Found::Data(header)) => {
            assert!(number > 0 && header.windowSize <= LARGEST_WINDOW);
            assert_eq!(number, u64::from(header.dictID));
            let end = first.place + header.headerSize as usize;
            assert_eq!(start(&file[..end]), Err(WRONG_DICTIONARY), "{header:?}");
        }
        (Err(Problem::NotZstd), Found::Error(reason)) => assert_ne!(reason, TOO_LARGE),
        // For libzstd a file that ends here only needs more input, or is a complete one
        // without any data if it ends after a frame without data. Neither is a page.
        (Err(Problem::NotZstd), Found::End) => {}
        (Err(Problem::Read(error)), _) => panic!("{error}"),
        (verdict, found) => panic!("{verdict:?}, but libzstd: {found:?}"),
    }
});

/// What libzstd finds after the frames that it skips.
struct First {
    place: usize,
    skipped: usize,
    found: Found,
}

#[derive(Debug)]
enum Found {
    Data(FrameHeader),
    /// The file ends before there is a complete header of a frame with data.
    End,
    Error(&'static str),
}

fn first_with_data(file: &[u8]) -> First {
    let (mut place, mut skipped) = (0, 0);
    let found = loop {
        let rest = &file[place..];
        match get_frame_header(rest) {
            Err(code) => break Found::Error(get_error_name(code)),
            Ok(FrameHeaderStatus::Incomplete { .. }) => break Found::End,
            Ok(FrameHeaderStatus::Complete(header)) => {
                if header.frameType == FrameType::ZSTD_frame {
                    break Found::Data(header);
                }
                // It fails if the frame goes on past the end of the file.
                let Ok(length) = find_frame_compressed_size(rest) else {
                    break Found::End;
                };
                place += length;
                skipped += 1;
            }
        }
    };
    First {
        place,
        skipped,
        found,
    }
}

/// Starts to decode as a browser does. The data ends with the header of the first frame with
/// data, so an error is about that header.
fn start(data: &[u8]) -> Result<(), &'static str> {
    let mut decoder = DCtx::create();
    let set = decoder.set_parameter(DParameter::WindowLogMax(BROWSER));
    set.expect("no such window");
    let mut input = InBuffer::around(data);
    let mut plain = [0; 64];
    while input.pos() < data.len() {
        let mut output = OutBuffer::around(&mut plain[..]);
        let result = decoder.decompress_stream(&mut output, &mut input);
        result.map_err(get_error_name)?;
        assert_eq!(output.pos(), 0, "data out of a header");
    }
    Ok(())
}

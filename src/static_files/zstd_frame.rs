// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Whether a browser can unpack a `.zst` file, from the headers at its start (RFC 8878,
//! section 3.1). A build tool that does not know the length of what it compresses often
//! writes a file that needs a window of up to 128 MiB, which every browser refuses. A file
//! that was made with a dictionary has its number, and no browser has that dictionary. An
//! encoder can leave the number out: such a file cannot be told from a good one here.
//!
//! A file can hold several frames, one after the other. Only the first one with data is
//! looked at: to find the next, every block of the file would have to be read for each
//! request. The tools that write more frames give them all the same window.
//!
//! This knows nothing of nginx, so the unit tests can use it.

use std::io;

/// The longest header: magic number, descriptor, window, dictionary and length.
pub const HEADER: usize = 18;
/// The largest window that a browser accepts, in bytes (RFC 9659).
pub const LARGEST_WINDOW: u64 = 8 << 20;
/// How many frames without data may come first. Each one costs a read.
pub const MOST_SKIPPED: usize = 4;

#[derive(Debug)]
pub enum Problem {
    Read(io::Error),
    /// Not zstd, cut off in the header, or only frames without data.
    NotZstd,
    /// The window that the file needs.
    Window(u64),
    /// The number of the dictionary that the file needs.
    Dictionary(u64),
}

/// Looks at the first frame with data. `read` fills the buffer from this place in the file
/// and returns how much there was.
pub fn check(
    mut read: impl FnMut(u64, &mut [u8; HEADER]) -> io::Result<usize>,
) -> Result<(), Problem> {
    let mut place = 0;
    for _ in 0..=MOST_SKIPPED {
        let mut header = [0; HEADER];
        let there = read(place, &mut header).map_err(Problem::Read)?;
        match frame(header.get(..there).unwrap_or(&header)) {
            None => return Err(Problem::NotZstd),
            Some(Frame::Skipped { length }) => place += length,
            Some(Frame::Data { window, .. }) if window > LARGEST_WINDOW => {
                return Err(Problem::Window(window));
            }
            Some(Frame::Data { dictionary: 0, .. }) => return Ok(()),
            Some(Frame::Data { dictionary, .. }) => return Err(Problem::Dictionary(dictionary)),
        }
    }
    Err(Problem::NotZstd)
}

enum Frame {
    Data {
        window: u64,
        /// Its number. 0 is no dictionary, or one that the file does not tell about.
        dictionary: u64,
    },
    /// A frame that a decoder skips, with its length in the file.
    Skipped { length: u64 },
}

/// Reads the header of a frame. `None` if it is not one of zstd or is cut off.
fn frame(header: &[u8]) -> Option<Frame> {
    let magic = number(header, 0, 4)?;
    if magic & 0xffff_fff0 == 0x184d_2a50 {
        let length = 8 + number(header, 4, 4)?;
        return Some(Frame::Skipped { length });
    }
    let descriptor = *header.get(4)?;
    // Bit 3 must be 0: a later version of the format could give it a meaning.
    if magic != 0xfd2f_b528 || descriptor & 0x08 != 0 {
        return None;
    }
    let one_segment = descriptor & 0x20 != 0;
    // After the descriptor come the window, the number of the dictionary and the length.
    let dictionary_at = 5 + usize::from(!one_segment);
    let dictionary_size = [0, 1, 2, 4][usize::from(descriptor & 3)];
    let length_at = dictionary_at + dictionary_size;
    let length_size = match descriptor >> 6 {
        0 => usize::from(one_segment),
        flag => 1 << flag,
    };
    let dictionary = number(header, dictionary_at, dictionary_size)?;
    let length = number(header, length_at, length_size)?;
    let window = if one_segment {
        // The window is the length of the data. If that has 2 bytes it is 256 more, which is
        // far from the limit.
        length
    } else {
        let byte = number(header, 5, 1)?;
        let base = 1 << (10 + (byte >> 3));
        base + base / 8 * (byte & 7)
    };
    Some(Frame::Data { window, dictionary })
}

/// A little-endian number of `size` bytes, or `None` if the header ends before it does.
fn number(header: &[u8], place: usize, size: usize) -> Option<u64> {
    let bytes = header.get(place..place + size)?;
    Some(
        bytes
            .iter()
            .rev()
            .fold(0, |number, byte| number << 8 | u64::from(*byte)),
    )
}

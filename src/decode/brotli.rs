// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Brotli (RFC 7932) with Google's decoder. That refuses the windows over 16 MiB, which are not
//! in the RFC.

use core::hint::black_box;

use brotlic::BrotliDecoder;
use brotlic::decode::{DecodeError, DecoderInfo};

use super::{Error, State, Step};

pub struct Brotli {
    decoder: BrotliDecoder,
    /// The largest window that the body can have, and once it has begun, the one it has.
    window: u8,
    begun: bool,
    ended: bool,
}

impl Brotli {
    pub fn new(window: u8) -> Result<Self, Error> {
        check_memory()?;
        Ok(Self {
            decoder: BrotliDecoder::new(),
            window,
            begun: false,
            ended: false,
        })
    }

    pub fn size(&self) -> usize {
        most_memory(self.window)
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8]) -> Result<Step, Error> {
        if let (false, Some(first)) = (self.begun, input.first()) {
            let window = window(*first).ok_or(Error::Damaged)?;
            if window > self.window {
                return Err(Error::Window);
            }
            (self.window, self.begun) = (window, true);
        }
        let mut step = Step {
            read: 0,
            written: 0,
            state: State::Done,
        };
        if !self.ended {
            let result = self.decoder.decompress(input, out).map_err(error)?;
            (step.read, step.written) = (result.bytes_read, result.bytes_written);
            step.state = match result.info {
                DecoderInfo::Finished => State::Done,
                // It can ask for more input while it still has output.
                DecoderInfo::NeedsMoreInput if !self.decoder.has_output() => State::NeedInput,
                _ => State::OutputFull,
            };
            self.ended = step.state == State::Done;
        }
        if self.ended && step.read < input.len() {
            return Err(Error::Trailing);
        }
        Ok(step)
    }
}

/// The window in the first byte of a body, as a power of two (RFC 7932, section 9.1). None for
/// the value that the RFC does not have.
fn window(first: u8) -> Option<u8> {
    match (first & 1, first >> 1 & 7, first >> 4 & 7) {
        (0, ..) => Some(16),
        (_, 0, 0) => Some(17),
        (_, 0, 1) => None,
        (_, 0, n) => Some(8 + n),
        (_, n, _) => Some(17 + n),
    }
}

/// The most that a body with this window can make the decoder take, which does not tell what
/// it has. These are the sizes in its source, c/dec/decode.c and state.c of 1.2.1.
/// ci/unit/tests/allocation.rs compares.
pub fn most_memory(window: u8) -> usize {
    /// The decoder itself, and the smaller tables: 12 KiB for the types of blocks, and 17 KiB
    /// for which code follows which.
    const STATE: usize = 48 << 10;
    /// 256 codes for each of the three alphabets, of 256, 704 and 520 symbols. A code has 4
    /// bytes for each symbol and for 376 more, and a pointer.
    const CODES: usize = 256 * (4 * (256 + 704 + 520 + 3 * 376) + 3 * 8);
    // The window begins small. It is copied to one that is at least twice as large, so for a
    // moment there is half of it more. Each has 542 bytes besides.
    let window = 1 << window;
    STATE + CODES + window + window / 2 + 2 * 542
}

#[cold]
fn error(error: DecodeError) -> Error {
    match error {
        DecodeError::AllocContextModes
        | DecodeError::AllocTreeGroups
        | DecodeError::AllocContextMap
        | DecodeError::AllocRingBuffer1
        | DecodeError::AllocRingBuffer2
        | DecodeError::AllocBlockTypeTrees => Error::NoMemory,
        _ => Error::Damaged,
    }
}

/// An error if there is no memory for a new decoder, for which brotlic panics. As for the
/// compressor in src/codec/brotli.rs: this asks for more than it needs and gives it back.
fn check_memory() -> Result<(), Error> {
    let mut block = Vec::<u8>::new();
    block
        .try_reserve_exact(16 * 1024)
        .map_err(|_| Error::NoMemory)?;
    // Or the compiler can leave the allocation out.
    black_box(&mut block);
    Ok(())
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Brotli (RFC 7932) with Google's decoder. That refuses the windows over 16 MiB, which are not
//! in the RFC.
//!
//! This calls the library itself, and not brotlic's decoder: that one panics if there is no
//! memory for a new decoder, which takes two requests, so no check before it can tell.

use core::ptr::{self, NonNull};

use brotlic_sys::{
    BrotliDecoderCreateInstance, BrotliDecoderDecompressStream, BrotliDecoderDestroyInstance,
    BrotliDecoderErrorCode,
    BrotliDecoderErrorCode_BROTLI_DECODER_ERROR_ALLOC_BLOCK_TYPE_TREES as NO_BLOCK_TYPE_TREES,
    BrotliDecoderErrorCode_BROTLI_DECODER_ERROR_ALLOC_CONTEXT_MAP as NO_CONTEXT_MAP,
    BrotliDecoderErrorCode_BROTLI_DECODER_ERROR_ALLOC_CONTEXT_MODES as NO_CONTEXT_MODES,
    BrotliDecoderErrorCode_BROTLI_DECODER_ERROR_ALLOC_RING_BUFFER_1 as NO_RING_BUFFER_1,
    BrotliDecoderErrorCode_BROTLI_DECODER_ERROR_ALLOC_RING_BUFFER_2 as NO_RING_BUFFER_2,
    BrotliDecoderErrorCode_BROTLI_DECODER_ERROR_ALLOC_TREE_GROUPS as NO_TREE_GROUPS,
    BrotliDecoderGetErrorCode, BrotliDecoderHasMoreOutput,
    BrotliDecoderResult_BROTLI_DECODER_RESULT_NEEDS_MORE_INPUT as NEEDS_INPUT,
    BrotliDecoderResult_BROTLI_DECODER_RESULT_NEEDS_MORE_OUTPUT as NEEDS_OUTPUT,
    BrotliDecoderResult_BROTLI_DECODER_RESULT_SUCCESS as SUCCESS, BrotliDecoderState,
};

use super::{Error, State, Step};

pub struct Brotli {
    decoder: NonNull<BrotliDecoderState>,
    /// The largest window that the body can have, and once it has begun, the one it has.
    window: u8,
    begun: bool,
    ended: bool,
}

impl Brotli {
    pub fn new(window: u8) -> Result<Self, Error> {
        // SAFETY: without functions of our own it uses malloc and free, and no third argument.
        let decoder = unsafe { BrotliDecoderCreateInstance(None, None, ptr::null_mut()) };
        Ok(Self {
            decoder: NonNull::new(decoder).ok_or(Error::NoMemory)?,
            window,
            begun: false,
            ended: false,
        })
    }

    pub fn size(&self) -> usize {
        most_memory(self.window)
    }

    /// Whether the window is known.
    pub fn begun(&self) -> bool {
        self.begun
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
            (step.read, step.written, step.state) = self.decompress(input, out)?;
            self.ended = step.state == State::Done;
        }
        if self.ended && step.read < input.len() {
            return Err(Error::Trailing);
        }
        Ok(step)
    }

    /// Gives what it read, what it wrote, and what it waits for.
    fn decompress(&mut self, input: &[u8], out: &mut [u8]) -> Result<(usize, usize, State), Error> {
        let (mut unread, mut from) = (input.len(), input.as_ptr());
        let (mut room, mut to) = (out.len(), out.as_mut_ptr());
        let decoder = self.decoder.as_ptr();
        // SAFETY: the decoder is there until `drop()`. It reads no more than the length of
        // `input` and writes no more than that of `out`. The total may be null.
        let result = unsafe {
            BrotliDecoderDecompressStream(
                decoder,
                &mut unread,
                &mut from,
                &mut room,
                &mut to,
                ptr::null_mut(),
            )
        };
        let state = match result {
            SUCCESS => State::Done,
            // It can ask for more input while it still has output.
            // SAFETY: as above.
            NEEDS_INPUT if unsafe { BrotliDecoderHasMoreOutput(decoder) } == 0 => State::NeedInput,
            NEEDS_INPUT | NEEDS_OUTPUT => State::OutputFull,
            // SAFETY: as above.
            _ => return Err(error(unsafe { BrotliDecoderGetErrorCode(decoder) })),
        };
        Ok((input.len() - unread, out.len() - room, state))
    }
}

impl Drop for Brotli {
    fn drop(&mut self) {
        // SAFETY: it is from `BrotliDecoderCreateInstance()`, and nothing uses it after this.
        unsafe { BrotliDecoderDestroyInstance(self.decoder.as_ptr()) }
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
fn error(code: BrotliDecoderErrorCode) -> Error {
    match code {
        NO_CONTEXT_MODES | NO_TREE_GROUPS | NO_CONTEXT_MAP | NO_RING_BUFFER_1
        | NO_RING_BUFFER_2 | NO_BLOCK_TYPE_TREES => Error::NoMemory,
        _ => Error::Damaged,
    }
}

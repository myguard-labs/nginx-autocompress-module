// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The compressors behind one interface, so that the body filter does not know which one
//! it runs. So far there is one, for gzip and deflate.
//!
//! The rules between a caller and `Encoder::step()`:
//!
//! 1. Until a step is `done`, the caller repeats the same `Op`, with the input that is
//!    left, nothing added, and room for more output. Only the compressor knows when an operation is done:
//!    a buffer that is full, or not full, says nothing.
//! 2. No step follows an `Op::End` that is done, also if its output filled the buffer
//!    to the last byte.
//! 3. A step that is not done has read or written something, if there was room. If not,
//!    the caller must stop: another call would change nothing.
//! 4. An `Op::Flush` with nothing new to compress is allowed, and writes one empty block
//!    at most.
//!
//! Every compressor passes the tests of ci/unit/src/contract.rs.

pub mod gzip;

use std::collections::TryReserveError;

use gzip::Gzip;

/// What a step has to do with its input.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Op {
    /// Compress it. The compressor may keep some of it until a later step.
    Run,
    /// Write out all that it can be unpacked from so far.
    Flush,
    /// Write out all that is left, and the end of the body.
    End,
}

/// What a step did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Step {
    /// Bytes of the input that it used.
    pub read: usize,
    /// Bytes at the start of the buffer that it filled.
    pub written: usize,
    /// All input is read, and nothing that the operation has to write is waiting.
    pub done: bool,
}

/// Why a compressor cannot go on.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CodecError(pub &'static str);

/// Which compressor makes the data.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Codec {
    Gzip,
}

/// What goes around the data.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wrapper {
    Gzip,
    /// That of RFC 1950, which HTTP calls deflate.
    Zlib,
}

/// All that is fixed when a compressor is made: one of another kind will not do.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Kind {
    pub codec: Codec,
    pub wrapper: Wrapper,
    pub level: u32,
    /// The window is 2 to the power of this many bytes, for gzip from 9 to 15. A client
    /// that keeps no more than that could not unpack what a larger window makes.
    pub window: u8,
}

/// A compressor. An enum and not a trait object: the compiler sees the whole call.
pub enum Encoder {
    Gzip(Gzip),
}

impl Encoder {
    /// A new compressor, at the start of a body. An error if there is no memory for it.
    pub fn new(kind: Kind) -> Result<Self, TryReserveError> {
        match (kind.codec, kind.wrapper) {
            (Codec::Gzip, Wrapper::Gzip) => Gzip::new(kind.level, kind.window).map(Self::Gzip),
            (Codec::Gzip, Wrapper::Zlib) => Gzip::new_zlib(kind.level, kind.window).map(Self::Gzip),
        }
    }

    /// The memory that it takes, in bytes.
    pub fn size(&self) -> usize {
        match self {
            Self::Gzip(gzip) => gzip.size(),
        }
    }

    /// Compresses `input` into `out`, as far as there is room.
    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        match self {
            Self::Gzip(gzip) => gzip.step(input, out, op),
        }
    }

    /// Whether `reset()` leaves nothing of the last body behind; if not, a new body needs
    /// a new compressor. `ended` is whether an `Op::End` was done.
    pub fn can_reset(&self, ended: bool) -> bool {
        match self {
            Self::Gzip(gzip) => gzip.can_reset(ended),
        }
    }

    /// Goes back to the start of a body, with the same settings.
    pub fn reset(&mut self) {
        match self {
            Self::Gzip(gzip) => gzip.reset(),
        }
    }
}

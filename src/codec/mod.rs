// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The compressors behind one interface, so that the body filter does not know which one
//! it runs. gzip and deflate have the same one. zstd and Brotli are cargo features, on by
//! default.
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

#[cfg(feature = "brotli")]
pub mod brotli;
pub mod gzip;
#[cfg(feature = "zstd")]
pub mod zstd;

#[cfg(feature = "brotli")]
use brotli::Brotli;
use gzip::Gzip;
#[cfg(feature = "zstd")]
use zstd::Zstd;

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

const NO_MEMORY: CodecError = CodecError("no memory for a compressor");

/// Which compressor makes the data.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Codec {
    Gzip,
    Zstd,
    Brotli,
}

/// What goes around the data.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wrapper {
    Gzip,
    /// That of RFC 1950, which HTTP calls deflate.
    Zlib,
    /// Nothing: the format of the compressor is that of the body.
    None,
}

/// All that is fixed when a compressor is made: one of another kind will not do. The length
/// of the body is not in it, because a compressor can be used again for any length.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Kind {
    pub codec: Codec,
    pub wrapper: Wrapper,
    /// For gzip from 1 to 9, for zstd from -7 to 19, for Brotli from 0 to 11.
    pub level: i32,
    /// The window is 2 to the power of this many bytes: for gzip from 9 to 15, for zstd
    /// from 10 to 23, for Brotli from 10 to 24. A client that keeps no more than that could
    /// not unpack what a larger window makes. Brotli has at least 18 at levels 0 and 1.
    pub window: u8,
}

/// The most input for one call of a compressor. It decides how long a step can take, and
/// between two steps the filter can let other connections go first. And Brotli takes memory for
/// all that it is given: at level 1 eleven times as much, up to 128 KiB of input, and at levels
/// 5 and 6 twice as large tables from 1 MiB, which make the output less than 1% smaller.
const MAX_INPUT: usize = 64 * 1024;

impl Kind {
    /// The memory that a new compressor takes for a body of this length, or of any length:
    /// `Encoder::size()` after the first step, or somewhat more.
    #[cfg_attr(
        not(any(feature = "brotli", feature = "zstd")),
        expect(unused_variables)
    )]
    pub fn most_memory(self, length: Option<u64>) -> usize {
        let body = length.map_or(usize::MAX, |n| n.try_into().unwrap_or(usize::MAX));
        match self.codec {
            Codec::Gzip => gzip::size(self.window),
            #[cfg(feature = "zstd")]
            Codec::Zstd => zstd::most_memory(self.level, self.window, body),
            #[cfg(feature = "brotli")]
            Codec::Brotli => brotli::most_memory(self.level, self.window, body),
            #[cfg(not(all(feature = "brotli", feature = "zstd")))]
            _ => 0,
        }
    }

    /// Makes the compressor of a body smaller that has this length, and probably no more.
    /// `certain` is whether that is sure. If it is wrong the output is only larger.
    pub fn fit(&mut self, known: &mut Option<u64>, length: usize, certain: bool) {
        if certain {
            *known = Some(length as u64);
            // libzstd does the rest, and one compressor can serve all lengths then.
            if self.codec == Codec::Zstd {
                return;
            }
        }
        // A window of Brotli has 16 bytes less than its power of two. 1 KiB is the least.
        let bits = (length.saturating_add(15) | 1023).ilog2() + 1;
        self.window = self.window.min(bits as u8);
    }

    /// As `fit()`, for a body that began with an unknown length and `most` bytes of memory.
    /// It also gets this level, if that takes no more than those: a short body can have a
    /// higher level than a long one, and its tables can be larger than its window saves.
    pub fn settle(
        &mut self,
        known: &mut Option<u64>,
        level: Option<i8>,
        length: usize,
        certain: bool,
        most: usize,
    ) {
        self.fit(known, length, certain);
        if let Some(level) = level {
            let other = Self {
                level: level.into(),
                ..*self
            };
            if other.most_memory(*known) <= most {
                *self = other;
            }
        }
    }

    /// The room that a body of this length should need at most.
    pub fn most_output(self, length: usize) -> usize {
        /// For the header and trailer of a body: 18 bytes in gzip, less in the others.
        const MARGIN: usize = 64;
        let growth = match (self.codec, self.level) {
            // zlib-ng's level 1 does not store what it cannot shrink: a byte takes up to 9
            // bits. The rest is gzip's frame and a second block, if the end comes later.
            (Codec::Gzip, 1) => (length / 8 + 22).max(MARGIN),
            // What cannot shrink is stored in blocks, which are smaller with a small window:
            // zlib-ng adds up to 1 byte in 455 then. zstd has 3 bytes for every block, which
            // is at least 1 KiB; Brotli has less.
            _ => length / 256 + MARGIN,
        };
        length.saturating_add(growth)
    }
}

/// A compressor. An enum and not a trait object: the compiler sees the whole call.
pub enum Encoder {
    Gzip(Gzip),
    #[cfg(feature = "zstd")]
    Zstd(Zstd),
    #[cfg(feature = "brotli")]
    Brotli(Brotli),
}

impl Encoder {
    /// A new compressor, at the start of a body. An error if there is no memory for it, or
    /// no such kind.
    pub fn new(kind: Kind) -> Result<Self, CodecError> {
        match (kind.codec, kind.wrapper) {
            (Codec::Gzip, Wrapper::Gzip) => Gzip::new(kind.level, kind.window)
                .map(Self::Gzip)
                .map_err(|_| NO_MEMORY),
            (Codec::Gzip, Wrapper::Zlib) => Gzip::new_zlib(kind.level, kind.window)
                .map(Self::Gzip)
                .map_err(|_| NO_MEMORY),
            #[cfg(feature = "zstd")]
            (Codec::Zstd, Wrapper::None) => Zstd::new(kind.level, kind.window).map(Self::Zstd),
            #[cfg(feature = "brotli")]
            (Codec::Brotli, Wrapper::None) => {
                Brotli::new(kind.level, kind.window).map(Self::Brotli)
            }
            _ => Err(CodecError("no such kind of compressor")),
        }
    }

    /// Announces how long the body is, in bytes: before its first step, and only if that is
    /// certain. It makes the body smaller, or the compressor.
    ///
    /// If it is wrong, a step can fail, but no complete body has wrong data. A short body that
    /// comes whole in one `Op::End` needs no announcement.
    #[cfg_attr(
        not(any(feature = "brotli", feature = "zstd")),
        expect(unused_variables)
    )]
    pub fn set_length(&mut self, length: u64) -> Result<(), CodecError> {
        match self {
            Self::Gzip(_) => Ok(()),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.set_length(length),
            #[cfg(feature = "brotli")]
            Self::Brotli(brotli) => {
                brotli.set_length(length);
                Ok(())
            }
        }
    }

    /// The memory that it takes, in bytes. For zstd that is now, and most of it comes with
    /// the first step. For Brotli it is the most that it can become.
    pub fn size(&self) -> usize {
        match self {
            Self::Gzip(gzip) => gzip.size(),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.size(),
            #[cfg(feature = "brotli")]
            Self::Brotli(brotli) => brotli.size(),
        }
    }

    /// Compresses `input` into `out`, as far as there is room.
    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        match self {
            Self::Gzip(gzip) => gzip.step(input, out, op),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.step(input, out, op),
            #[cfg(feature = "brotli")]
            Self::Brotli(brotli) => brotli.step(input, out, op),
        }
    }

    /// Whether `reset()` leaves nothing of the last body behind; if not, a new body needs
    /// a new compressor. `ended` is whether an `Op::End` was done.
    pub fn can_reset(&self, ended: bool) -> bool {
        match self {
            Self::Gzip(gzip) => gzip.can_reset(ended),
            #[cfg(feature = "zstd")]
            Self::Zstd(_) => true,
            #[cfg(feature = "brotli")]
            Self::Brotli(_) => false,
        }
    }

    /// Goes back to the start of a body, with the same settings.
    pub fn reset(&mut self) {
        match self {
            Self::Gzip(gzip) => gzip.reset(),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.reset(),
            // Google's encoder has no reset, and `can_reset()` says so.
            #[cfg(feature = "brotli")]
            Self::Brotli(_) => {}
        }
    }
}

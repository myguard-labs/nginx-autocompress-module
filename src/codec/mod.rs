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
#[cfg(feature = "brotli")]
#[cfg_attr(
    not(feature = "zstd"),
    allow(dead_code, reason = "dcb needs the directives for zstd's dictionaries")
)]
pub mod brotli_dictionary;
#[cfg(feature = "zstd")]
pub mod dictionary;
pub mod gzip;
#[cfg(feature = "brotli")]
#[cfg_attr(
    not(feature = "zstd"),
    allow(dead_code, reason = "as brotli_dictionary")
)]
mod shared_brotli;
#[cfg(feature = "zstd")]
pub mod with_dictionary;
#[cfg(feature = "zstd")]
pub mod zstd;

#[cfg(feature = "brotli")]
use brotli::Brotli;
#[cfg(feature = "zstd")]
use dictionary::Dictionary;
use gzip::Gzip;
#[cfg(feature = "zstd")]
use with_dictionary::WithDictionary;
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
    /// zstd with a dictionary. Another one than `Zstd`, so that a compressor of the one never
    /// serves the other.
    ZstdDictionary,
    Brotli,
    /// Brotli with a dictionary, at the levels of `brotli_dictionary::LEVELS`.
    #[cfg_attr(
        not(feature = "zstd"),
        allow(dead_code, reason = "only a dictionary needs it")
    )]
    BrotliDictionary,
}

/// What goes around the data.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wrapper {
    Gzip,
    /// That of RFC 1950, which HTTP calls deflate.
    Zlib,
    /// Nothing: the format of the compressor is that of the body.
    None,
    /// The hash of the dictionary goes first: the coding dcz.
    #[cfg_attr(
        not(feature = "zstd"),
        allow(dead_code, reason = "only a dictionary needs it")
    )]
    Dcz,
    /// The same for the coding dcb, with another start.
    #[cfg_attr(
        not(feature = "zstd"),
        allow(dead_code, reason = "only a dictionary needs it")
    )]
    Dcb,
}

impl Wrapper {
    /// The bytes that go before the data and are not from the compressor: RFC 9842, sections 4
    /// and 5.
    pub fn prologue(self) -> usize {
        match self {
            Self::Dcz => PROLOGUE,
            #[cfg(feature = "brotli")]
            Self::Dcb => brotli_dictionary::PROLOGUE,
            _ => 0,
        }
    }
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
    /// from 10 to 23, for Brotli from 10 to 24, also with a dictionary. A client that keeps no
    /// more than that could not unpack what a larger window makes. Brotli has at least 18 at
    /// levels 0 and 1.
    pub window: u8,
}

/// The memory for a compressor, in bytes.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Need {
    /// What the response has for itself until it ends.
    pub own: usize,
    /// What a step can take besides, and has given back when it ends. A worker does one step at
    /// a time, so all its responses together need no more of this than the one with the most.
    pub passing: usize,
}

/// A compressor that gives nothing back after a step: any but Brotli at levels 10 and 11.
impl From<usize> for Need {
    fn from(own: usize) -> Self {
        Self { own, passing: 0 }
    }
}

/// The bytes that go before a dcz body: RFC 9842, section 5.
pub const PROLOGUE: usize = 40;

/// The most input for one call of a compressor. It decides how long a step can take, and
/// between two steps the filter can let other connections go first. And Brotli takes memory for
/// all that it is given: at level 1 eleven times as much, up to 128 KiB of input, and at levels
/// 5 and 6 twice as large tables from 1 MiB, which make the output less than 1% smaller.
const MAX_INPUT: usize = 64 * 1024;

impl Kind {
    /// The memory that a new compressor takes for a body of this length, or of any length.
    pub fn need(self, length: Option<u64>) -> Need {
        Need {
            own: self.most_own(length),
            passing: self.most_passing(length),
        }
    }

    /// Both parts of `need()`: the most that one compressor has at any moment.
    pub fn most_memory(self, length: Option<u64>) -> usize {
        let Need { own, passing } = self.need(length);
        own.saturating_add(passing)
    }

    /// `Encoder::size()` after the first step, or somewhat more.
    #[cfg_attr(
        not(any(feature = "brotli", feature = "zstd")),
        expect(unused_variables)
    )]
    fn most_own(self, length: Option<u64>) -> usize {
        let body = length.map_or(usize::MAX, |n| n.try_into().unwrap_or(usize::MAX));
        match self.codec {
            Codec::Gzip => gzip::size(self.window),
            #[cfg(feature = "zstd")]
            Codec::Zstd => zstd::most_memory(self.level, self.window, body),
            // With any dictionary. `Dictionary::most_memory()` knows how large it is.
            #[cfg(feature = "zstd")]
            Codec::ZstdDictionary => zstd::most_memory(self.level, self.window, usize::MAX),
            #[cfg(feature = "brotli")]
            Codec::Brotli => brotli::most_own(self.level, self.window, body),
            #[cfg(feature = "brotli")]
            Codec::BrotliDictionary => brotli_dictionary::most_own(self.level, self.window, body),
            #[cfg(not(all(feature = "brotli", feature = "zstd")))]
            _ => 0,
        }
    }

    #[cfg_attr(not(feature = "brotli"), expect(unused_variables))]
    fn most_passing(self, length: Option<u64>) -> usize {
        match self.codec {
            #[cfg(feature = "brotli")]
            Codec::Brotli | Codec::BrotliDictionary => {
                let body = length.map_or(usize::MAX, |n| n.try_into().unwrap_or(usize::MAX));
                brotli::most_passing(self.level, self.window, body)
            }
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
        self.settle_if(known, level, length, certain, |other, known| {
            other.most_memory(known) <= most
        });
    }

    /// As `settle()`, where `fits` tells whether there is memory for the other level.
    pub fn settle_if(
        &mut self,
        known: &mut Option<u64>,
        level: Option<i8>,
        length: usize,
        certain: bool,
        fits: impl FnOnce(Self, Option<u64>) -> bool,
    ) {
        self.fit(known, length, certain);
        if let Some(level) = level {
            let other = Self {
                level: level.into(),
                ..*self
            };
            if fits(other, *known) {
                *self = other;
            }
        }
    }

    /// As `settle()`, for a body with a dictionary: `window` is the one for this length, and
    /// `memory` tells what a compressor takes with that dictionary. `length` is None if it is
    /// not certain. One that is announced can make the tables about four times as large here:
    /// without it, libzstd takes the body for a short one. So it is only announced if that
    /// takes no more than `most` either.
    pub fn settle_with(
        &mut self,
        window: u8,
        memory: impl Fn(Self, Option<u64>) -> usize,
        known: &mut Option<u64>,
        level: Option<i8>,
        length: Option<u64>,
        most: usize,
    ) {
        let own = Self {
            window: self.window.min(window),
            ..*self
        };
        let other = Self {
            level: level.map_or(own.level, i32::from),
            ..own
        };
        // The level goes first: 5 without the length makes a body 5% smaller than 3 with it.
        let ways = [(other, length), (other, None), (own, length), (own, None)];
        let fits = |(kind, length): &(Self, Option<u64>)| memory(*kind, *length) <= most;
        if let Some((kind, length)) = ways.into_iter().find(fits) {
            (*self, *known) = (kind, length);
        }
    }

    /// The memory to count for a body of unknown length with a dictionary, with `memory` as
    /// for `settle_with()`: what it takes, or up to a third more if that is enough to announce
    /// the length of a body that fills this window. At levels 5 and 6 a small dictionary needs a
    /// quarter more for that, and without it a page of 128 to 512 KiB gets up to 13.5% larger.
    pub fn reserve_with(self, memory: impl Fn(Self, Option<u64>) -> usize, window: u8) -> usize {
        let least = memory(self, None);
        let short = Self {
            window: self.window.min(window),
            ..self
        };
        let more = memory(short, Some(1 << window));
        if more <= least.saturating_add(least / 3) {
            least.max(more)
        } else {
            least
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
        length.saturating_add(growth + self.wrapper.prologue())
    }
}

/// A compressor. An enum and not a trait object: the compiler sees the whole call.
pub enum Encoder {
    Gzip(Gzip),
    #[cfg(feature = "zstd")]
    Zstd(Zstd),
    #[cfg(feature = "zstd")]
    ZstdDictionary(WithDictionary),
    #[cfg(feature = "brotli")]
    Brotli(Brotli),
    #[cfg(all(feature = "brotli", feature = "zstd"))]
    BrotliDictionary(brotli_dictionary::WithDictionary),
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
            #[cfg(feature = "zstd")]
            (Codec::ZstdDictionary, Wrapper::None | Wrapper::Dcz) => {
                WithDictionary::new(kind.level, kind.window, kind.wrapper == Wrapper::Dcz)
                    .map(Self::ZstdDictionary)
            }
            #[cfg(feature = "brotli")]
            (Codec::Brotli, Wrapper::None) => {
                Brotli::new(kind.level, kind.window).map(Self::Brotli)
            }
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            (Codec::BrotliDictionary, Wrapper::Dcb) => {
                brotli_dictionary::WithDictionary::new(kind.level, kind.window)
                    .map(Self::BrotliDictionary)
            }
            _ => Err(CodecError("no such kind of compressor")),
        }
    }

    /// Announces how long the body is, in bytes: before its first step, and only if that is
    /// certain. It makes the body smaller, or the compressor.
    ///
    /// If it is wrong, a step can fail, but no complete body has wrong data. A short body that
    /// comes whole in one `Op::End` needs no announcement, except with a dictionary: that
    /// compressor takes the memory for an unknown length then.
    #[cfg_attr(
        not(any(feature = "brotli", feature = "zstd")),
        expect(unused_variables)
    )]
    pub fn set_length(&mut self, length: u64) -> Result<(), CodecError> {
        match self {
            Self::Gzip(_) => Ok(()),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.set_length(length),
            #[cfg(feature = "zstd")]
            Self::ZstdDictionary(zstd) => zstd.set_length(length),
            #[cfg(feature = "brotli")]
            Self::Brotli(brotli) => {
                brotli.set_length(length);
                Ok(())
            }
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            Self::BrotliDictionary(brotli) => {
                brotli.set_length(length);
                Ok(())
            }
        }
    }

    /// The dictionary for the next body, which must be there before its first step. A reset
    /// takes it away. An error if the dictionary is for another kind of compressor.
    #[cfg(feature = "zstd")]
    pub fn set_dictionary(&mut self, dictionary: &Dictionary) -> Result<(), CodecError> {
        match self {
            Self::ZstdDictionary(zstd) => zstd.set_dictionary(dictionary),
            #[cfg(feature = "brotli")]
            Self::BrotliDictionary(brotli) => brotli.set_dictionary(
                dictionary
                    .brotli()
                    .ok_or(CodecError("brotli: the dictionary is not prepared"))?,
            ),
            _ => Err(CodecError("this compressor takes no dictionary")),
        }
    }

    /// Before it waits for another body, maybe for long: lets go of the dictionary, or it would
    /// keep that in memory after nginx has dropped the configuration.
    pub fn drop_dictionary(&mut self) {
        match self {
            #[cfg(feature = "zstd")]
            Self::ZstdDictionary(zstd) => zstd.reset(),
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            Self::BrotliDictionary(brotli) => brotli.reset(),
            _ => {}
        }
    }

    /// The memory that it takes, in bytes. For zstd that is now, and most of it comes with
    /// the first step. For Brotli it is the most that it can become, without
    /// `Need::passing`.
    pub fn size(&self) -> usize {
        match self {
            Self::Gzip(gzip) => gzip.size(),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.size(),
            #[cfg(feature = "zstd")]
            Self::ZstdDictionary(zstd) => zstd.size(),
            #[cfg(feature = "brotli")]
            Self::Brotli(brotli) => brotli.size(),
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            Self::BrotliDictionary(brotli) => brotli.size(),
        }
    }

    /// Compresses `input` into `out`, as far as there is room.
    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        match self {
            Self::Gzip(gzip) => gzip.step(input, out, op),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.step(input, out, op),
            #[cfg(feature = "zstd")]
            Self::ZstdDictionary(zstd) => zstd.step(input, out, op),
            #[cfg(feature = "brotli")]
            Self::Brotli(brotli) => brotli.step(input, out, op),
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            Self::BrotliDictionary(brotli) => brotli.step(input, out, op),
        }
    }

    /// Whether `reset()` leaves nothing of the last body behind; if not, a new body needs
    /// a new compressor. `ended` is whether an `Op::End` was done.
    pub fn can_reset(&self, ended: bool) -> bool {
        match self {
            Self::Gzip(gzip) => gzip.can_reset(ended),
            #[cfg(feature = "zstd")]
            Self::Zstd(_) | Self::ZstdDictionary(_) => true,
            #[cfg(feature = "brotli")]
            Self::Brotli(_) => false,
            // It takes all its memory again for every body, so there is nothing to keep.
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            Self::BrotliDictionary(_) => false,
        }
    }

    /// Goes back to the start of a body, with the same settings.
    pub fn reset(&mut self) {
        match self {
            Self::Gzip(gzip) => gzip.reset(),
            #[cfg(feature = "zstd")]
            Self::Zstd(zstd) => zstd.reset(),
            #[cfg(feature = "zstd")]
            Self::ZstdDictionary(zstd) => zstd.reset(),
            // Google's encoder has no reset, and `can_reset()` says so.
            #[cfg(feature = "brotli")]
            Self::Brotli(_) => {}
            #[cfg(all(feature = "brotli", feature = "zstd"))]
            Self::BrotliDictionary(brotli) => brotli.reset(),
        }
    }
}

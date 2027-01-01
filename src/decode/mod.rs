// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The decoders of br and zstd bodies behind one interface, for a client that accepts
//! neither. The bodies come from elsewhere and can be damaged, or made to do harm.
//!
//! The rules between a caller and `Decoder::step()`:
//!
//! 1. A step reads from the input and writes to the buffer. After `State::OutputFull` the
//!    caller comes back with the input that is left, also if that is none, and more room.
//! 2. After `State::NeedInput` and `State::Done` all input is read and all output is out.
//! 3. Where the input ends, `finish()` says whether the body is complete. Without its `Ok`
//!    the output must not pass for a whole body.
//! 4. A step that fails does not tell what it wrote. After an error, every other call gives
//!    the same one.
//!
//! What a body can cost:
//!
//! - Memory: `most_memory()`, which depends on the window. The start of a body tells the
//!   window, and one that is too large is refused before there is memory for it. A later part
//!   of a zstd body can need more than the first, and `step()` asks before it takes that.
//! - Output: `MAX_OUTPUT` for each step, and `ALLOWANCE` and `RATIO` for all steps together.

#[cfg(feature = "brotli")]
mod brotli;
#[cfg(feature = "zstd")]
mod zstd;

#[cfg(feature = "brotli")]
use brotli::Brotli;
#[cfg(feature = "zstd")]
use zstd::Zstd;

/// The largest window that a decoder takes, as a power of two: 8 MiB. RFC 9659 has this limit
/// for zstd. Brotli can have 16 MiB, which is refused here.
pub const LARGEST_WINDOW: u8 = 23;
/// The least that a decoder can be limited to.
pub const LEAST_WINDOW: u8 = 10;

/// The most output of one step. Between two steps the caller can let other connections go
/// first.
pub const MAX_OUTPUT: usize = 64 * 1024;

/// A body can become this many times as large as what was read of it, after the first
/// `ALLOWANCE` bytes. This is the most that deflate can do, so nginx's gunzip has the same
/// limit without looking. Without one, a few hundred bytes of Brotli can keep a worker at
/// work for gigabytes. Each step looks at this once, after its output. So for a body that
/// passes the limit by less than one step, the pieces of the input can decide.
pub const RATIO: u64 = 1032;
/// The output that is always allowed: long bodies with little in them exist.
pub const ALLOWANCE: u64 = 64 << 20;

/// What the body is made with. The other one is not there without its cargo feature.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Format {
    /// RFC 7932: one stream, and nothing after it.
    #[cfg(feature = "brotli")]
    Brotli,
    /// RFC 8878: one frame, or several, one after the other. Those that a decoder skips can be
    /// among them.
    #[cfg(feature = "zstd")]
    Zstd,
}

/// What a step waits for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    /// The body goes on, and all input is read.
    NeedInput,
    /// The buffer is full, or has `MAX_OUTPUT` bytes. There can be more.
    OutputFull,
    /// The body is complete if the input ends here. More input is an error after Brotli, and
    /// the next frame after zstd.
    Done,
}

/// What a step did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Step {
    /// Bytes of the input that it used.
    pub read: usize,
    /// Bytes at the start of the buffer that it filled.
    pub written: usize,
    pub state: State,
}

/// Why there is no body, or no more of it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    /// It is not of this format, or a dictionary is missing.
    Damaged,
    /// The input ended before the body did, or there was none.
    CutOff,
    /// Something else comes after the end.
    Trailing,
    /// It needs a larger window than the decoder may have.
    Window,
    /// It is larger than `ALLOWANCE` and `RATIO` allow.
    TooLarge,
    /// The caller of `Decoder::step()` did not let it have the memory.
    NoRoom,
    NoMemory,
}

impl Error {
    /// For the log.
    pub fn text(self) -> &'static str {
        match self {
            Self::Damaged => "the body is damaged",
            Self::CutOff => "the body is cut off",
            Self::Trailing => "there is data after the body",
            Self::Window => "the body needs too large a window",
            Self::TooLarge => "the body becomes too large",
            Self::NoRoom => "the body needs more memory than there is room for",
            Self::NoMemory => "no memory for a decoder",
        }
    }
}

/// The most memory that a decoder with this limit on the window takes, in bytes.
pub fn most_memory(format: Format, window: u8) -> usize {
    match format {
        #[cfg(feature = "brotli")]
        Format::Brotli => brotli::most_memory(window),
        #[cfg(feature = "zstd")]
        Format::Zstd => zstd::most_memory(window),
    }
}

enum Inner {
    #[cfg(feature = "brotli")]
    Brotli(Brotli),
    #[cfg(feature = "zstd")]
    Zstd(Zstd),
}

/// Unpacks one body.
pub struct Decoder {
    inner: Inner,
    /// Bytes of the whole body so far.
    read: u64,
    written: u64,
    /// Whether the last step was `State::Done`.
    done: bool,
    failed: Option<Error>,
}

impl Decoder {
    /// `window` is the largest one that a body can have, as a power of two.
    pub fn new(format: Format, window: u8) -> Result<Self, Error> {
        if !(LEAST_WINDOW..=LARGEST_WINDOW).contains(&window) {
            return Err(Error::Window);
        }
        let inner = match format {
            #[cfg(feature = "brotli")]
            Format::Brotli => Inner::Brotli(Brotli::new(window)?),
            #[cfg(feature = "zstd")]
            Format::Zstd => Inner::Zstd(Zstd::new(window)?),
        };
        Ok(Self {
            inner,
            read: 0,
            written: 0,
            done: false,
            failed: None,
        })
    }

    /// The memory that it takes, in bytes. For zstd that is now, and most of it comes once the
    /// header of a frame is read. For Brotli it is the most that it can become: it is lower
    /// than `most_memory()` once the first byte tells that the window is smaller.
    pub fn size(&self) -> usize {
        match &self.inner {
            #[cfg(feature = "brotli")]
            Inner::Brotli(brotli) => brotli.size(),
            #[cfg(feature = "zstd")]
            Inner::Zstd(zstd) => zstd.size(),
        }
    }

    /// Whether the body has told its window, so that `size()` is what this part of it takes.
    /// Until then it can still grow to `most_memory()`.
    pub fn has_window(&self) -> bool {
        match &self.inner {
            #[cfg(feature = "brotli")]
            Inner::Brotli(brotli) => brotli.begun(),
            // With the header of a frame libzstd takes its memory, before the first output.
            #[cfg(feature = "zstd")]
            Inner::Zstd(_) => self.written != 0,
        }
    }

    /// Unpacks `input` into `out`, as far as there is room. Before a zstd decoder takes memory
    /// for the next frame, `may_take` gets the most that `size()` can be then. If it says no,
    /// nothing is taken, and the error is `NoRoom`. The one for Brotli never asks.
    pub fn step(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        may_take: &mut dyn FnMut(usize) -> bool,
    ) -> Result<Step, Error> {
        if let Some(error) = self.failed {
            return Err(error);
        }
        let result = self.unpack(input, out, may_take);
        match result {
            Ok(step) => self.done = step.state == State::Done,
            Err(error) => self.failed = Some(error),
        }
        result
    }

    fn unpack(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        #[cfg_attr(
            not(feature = "zstd"),
            expect(unused_variables, reason = "Brotli never asks")
        )]
        may_take: &mut dyn FnMut(usize) -> bool,
    ) -> Result<Step, Error> {
        let room = out.len().min(MAX_OUTPUT);
        let out = &mut out[..room];
        let step = match &mut self.inner {
            #[cfg(feature = "brotli")]
            Inner::Brotli(brotli) => brotli.step(input, out),
            #[cfg(feature = "zstd")]
            Inner::Zstd(zstd) => zstd.step(input, out, may_take),
        }?;
        self.read += step.read as u64;
        self.written += step.written as u64;
        if self.written > ALLOWANCE.saturating_add(self.read.saturating_mul(RATIO)) {
            return Err(Error::TooLarge);
        }
        Ok(step)
    }

    /// Whether the body is complete, now that there is no more input.
    pub fn finish(&self) -> Result<(), Error> {
        match self.failed {
            Some(error) => Err(error),
            None if self.done => Ok(()),
            None => Err(Error::CutOff),
        }
    }
}

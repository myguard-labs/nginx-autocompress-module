// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Brotli with a dictionary: the coding dcb of RFC 9842.
//!
//! The library first makes a table of what is in the dictionary. That is done once, when nginx
//! reads its configuration, and it serves every level. The worker processes only read it, so
//! they share the memory of the master process, and no response makes a copy.

use std::rc::Rc;
use std::sync::Arc;

use super::shared_brotli::{Prepared, Shared};
use super::{CodecError, Op, Step, brotli};

/// How a dcb body starts, before the SHA-256 of the dictionary: RFC 9842, section 4.
const MAGIC: [u8; 4] = [0xff, 0x44, 0x43, 0x42];
/// The bytes that go before a dcb body.
pub const PROLOGUE: usize = MAGIC.len() + 32;

/// The levels for a dictionary. The library accepts one below 5 too, and then makes no use of
/// it. At level 11 it keeps every match that it finds, and a dictionary can give 32 more for
/// each byte: one body of 256 KiB took 104 MiB, more than all that a worker has by default. The
/// output of level 10 is 3% to 4% larger.
pub const LEVELS: core::ops::RangeInclusive<i32> = 5..=10;
/// The windows, as powers of two. The largest is 16 MiB, and RFC 9842, section 4, has every
/// client of dcb allow that. The window is only for the body: Brotli reaches the whole
/// dictionary behind it, however small it is.
const WINDOWS: core::ops::RangeInclusive<u8> = 10..=24;

/// A dictionary, prepared for all levels.
pub struct Dictionary {
    prologue: [u8; PROLOGUE],
    prepared: Rc<Prepared>,
}

impl Dictionary {
    /// Prepares it. A client knows it by this SHA-256. None if the table could take more
    /// than `room`; `size()` tells what it took. While it is made, it takes about twice as much.
    pub fn prepare(
        bytes: Arc<Vec<u8>>,
        hash: [u8; 32],
        room: usize,
    ) -> Result<Option<Self>, CodecError> {
        if Prepared::most_memory(bytes.len()) > room {
            return Ok(None);
        }
        let mut prologue = [0; PROLOGUE];
        prologue[..MAGIC.len()].copy_from_slice(&MAGIC);
        prologue[MAGIC.len()..].copy_from_slice(&hash);
        let prepared = Rc::new(Prepared::new(bytes)?);
        Ok(Some(Self { prologue, prepared }))
    }

    /// The memory that the table takes, in bytes: once for all worker processes together, and
    /// without the dictionary itself, which can be in use for dcz too.
    pub fn size(&self) -> usize {
        self.prepared.size()
    }
}

/// What a body has from `set_dictionary()` until it ends or fails.
struct Body {
    encoder: Shared,
    prologue: [u8; PROLOGUE],
    /// How much of the prologue is still to be written.
    waiting: usize,
}

/// A compressor for dcb. Every body needs a new `set_dictionary()`, and a step without it is an
/// error: a body without its dictionary would go unnoticed.
pub struct WithDictionary {
    level: i32,
    window: u8,
    /// The announced length, or the largest number.
    length: u64,
    body: Option<Body>,
}

impl WithDictionary {
    pub fn new(level: i32, window: u8) -> Result<Self, CodecError> {
        if !LEVELS.contains(&level) || !WINDOWS.contains(&window) {
            return Err(CodecError(
                "brotli: no such level or window with a dictionary",
            ));
        }
        Ok(Self {
            level,
            window,
            length: u64::MAX,
            body: None,
        })
    }

    /// Only for `size()`, as without a dictionary.
    pub fn set_length(&mut self, length: u64) {
        self.length = length;
    }

    /// The most that it takes for a body of the announced length, or of any length, without
    /// `brotli::most_passing()`. What `Dictionary::prepare()` made is not in it, because all
    /// compressors share that.
    pub fn size(&self) -> usize {
        let body = usize::try_from(self.length).unwrap_or(usize::MAX);
        most_own(self.level, self.window, body)
    }

    /// Takes the memory for the compressor too: it goes with the body.
    pub fn set_dictionary(&mut self, dictionary: &Dictionary) -> Result<(), CodecError> {
        if self.body.is_some() {
            return Err(CodecError("brotli: this body has a dictionary already"));
        }
        // `new` has looked at both numbers.
        let level = self.level.unsigned_abs();
        self.body = Some(Body {
            encoder: Shared::new(level, self.window.into(), &dictionary.prepared)?,
            prologue: dictionary.prologue,
            waiting: PROLOGUE,
        });
        Ok(())
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        let Some(body) = &mut self.body else {
            return Err(CodecError("brotli: this body has no dictionary"));
        };
        let result = body.step(input, out, op);
        let over = match &result {
            Ok(step) => step.done && op == Op::End,
            Err(_) => true,
        };
        if over {
            self.reset();
        }
        result
    }

    /// Lets go of the dictionary, and of the memory of this body. Google's encoder has no reset,
    /// so nothing is left to use again.
    pub fn reset(&mut self) {
        self.body = None;
    }
}

impl Body {
    fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        let first = self.waiting.min(out.len());
        let (start, out) = out.split_at_mut(first);
        start.copy_from_slice(&self.prologue[PROLOGUE - self.waiting..][..first]);
        self.waiting -= first;
        // While a part of the prologue is waiting, the encoder has no room. A step without output
        // is done for the encoder even then, but not for the caller.
        let step = brotli::step(&mut self.encoder, input, out, op)?;
        Ok(Step {
            written: first + step.written,
            done: step.done && self.waiting == 0,
            ..step
        })
    }
}

/// `WithDictionary::size()` for a body of this length, with any dictionary. At these levels one
/// makes no difference of note, which ci/unit/tests/allocation.rs measures.
pub fn most_own(level: i32, window: u8, body: usize) -> usize {
    brotli::most_own(level, window, body)
}

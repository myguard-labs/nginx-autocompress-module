// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Brotli (RFC 7932) with Google's encoder.

use core::hint::black_box;

use brotlic::encode::BrotliOperation;
use brotlic::{BrotliEncoder, BrotliEncoderOptions, Quality, WindowSize};

use super::{CodecError, MAX_INPUT, NO_MEMORY, Op, Step};

pub struct Brotli {
    encoder: BrotliEncoder,
    level: i32,
    window: u8,
    /// The announced length, or the largest number.
    length: u64,
}

impl Brotli {
    pub fn new(level: i32, window: u8) -> Result<Self, CodecError> {
        let quality = Quality::new(level.try_into().unwrap_or(u8::MAX));
        let (Ok(quality), Ok(window_size)) = (quality, WindowSize::new(window)) else {
            return Err(CodecError("brotli: no such level or window"));
        };
        check_memory()?;
        let encoder = BrotliEncoderOptions::new()
            .quality(quality)
            .window_size(window_size)
            .build()
            .map_err(|_| CodecError("brotli: wrong settings"))?;
        Ok(Self {
            encoder,
            level,
            window,
            length: u64::MAX,
        })
    }

    /// Only for `size()`: the encoder has no use for the length.
    pub fn set_length(&mut self, length: u64) {
        self.length = length;
    }

    /// The most that it takes for a body of the announced length, or of any length. The
    /// encoder does not tell what it has, and it takes more as the body goes on.
    pub fn size(&self) -> usize {
        let body = usize::try_from(self.length).unwrap_or(usize::MAX);
        most_memory(self.level, self.window, body)
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        step(&mut self.encoder, input, out, op)
    }
}

/// Google's encoder: that of brotlic, or the one with a dictionary.
pub(super) trait Google {
    /// Gives how much it read and how much it wrote.
    fn compress(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        operation: BrotliOperation,
    ) -> Result<(usize, usize), CodecError>;

    /// Whether output is waiting for room.
    fn has_output(&self) -> bool;

    /// Whether the end of the body is out.
    fn is_finished(&self) -> bool;
}

impl Google for BrotliEncoder {
    fn compress(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        operation: BrotliOperation,
    ) -> Result<(usize, usize), CodecError> {
        // Its own method, not this one.
        let result = BrotliEncoder::compress(self, input, out, operation).map_err(|_| FAILED)?;
        Ok((result.bytes_read, result.bytes_written))
    }

    fn has_output(&self) -> bool {
        BrotliEncoder::has_output(self)
    }

    fn is_finished(&self) -> bool {
        BrotliEncoder::is_finished(self)
    }
}

/// `Encoder::step()` with either of them.
pub(super) fn step(
    encoder: &mut impl Google,
    input: &[u8],
    out: &mut [u8],
    op: Op,
) -> Result<Step, CodecError> {
    let (part, operation) = match (input.get(..MAX_INPUT), op) {
        (Some(part), _) if part.len() < input.len() => (part, BrotliOperation::Process),
        (_, Op::Run) => (input, BrotliOperation::Process),
        (_, Op::Flush) => (input, BrotliOperation::Flush),
        (_, Op::End) => (input, BrotliOperation::Finish),
    };
    let (read, written) = encoder.compress(part, out, operation)?;
    let done = read == input.len()
        && match op {
            // It has finished a flush when all output is out.
            Op::Run | Op::Flush => !encoder.has_output(),
            Op::End => encoder.is_finished(),
        };
    if done {
        check(encoder)?;
    }
    Ok(Step {
        read,
        written,
        done,
    })
}

/// An error if an allocation failed. The encoder can hide that: without memory for the
/// first input it drops the input, reports success, and at the end writes an empty body.
/// Only the next call fails, so here is one that does nothing else.
fn check(encoder: &mut impl Google) -> Result<(), CodecError> {
    encoder
        .compress(&[], &mut [], BrotliOperation::Process)
        .map(drop)
}

/// `Brotli::size()` for a body of this length.
///
/// These are measured numbers, a little above the body that took the most: random hex
/// digits, or at level 11 one with many matches. A usual page takes about two thirds, and
/// less than half at level 11. ci/unit/tests/allocation.rs compares. A body of many short
/// parts that share no letters takes more at levels 10 and 11, up to 37 MB: each part gets
/// tables of its own at the end, and those are not counted.
pub fn most_memory(level: i32, window: u8, body: usize) -> usize {
    const KIB: usize = 1024;
    let window = 1 << window;
    if level < 2 {
        // No copy of the window, only a buffer for each piece.
        let piece = body.min(window).min(MAX_INPUT);
        return match level {
            0 => 150 * KIB + 2 * piece,
            _ => 50 * KIB + 11 * piece,
        };
    }
    // Large tables only pay off in a large window.
    let large = window > 64 * KIB;
    let tables = match level {
        2 | 3 => 390,
        5 if large => 1400,
        6 if large => 2680,
        7 if large => 8350,
        8 if large => 16_540,
        9 if large => 32_990,
        4..=8 => 600,
        9 => 1370,
        _ => 790,
    };
    // What it needs for each byte that it holds back, and besides for the first ones.
    let each = if level < 4 { 2 } else { 7 };
    let (first, up_to) = match level {
        2 | 3 => (6, 64 * KIB),
        4..=8 => (10, 64 * KIB),
        9 => (10, 256 * KIB),
        10 => (25, 256 * KIB),
        _ => (matches(window, body), window.clamp(64 * KIB, 256 * KIB)),
    };
    let (block, tree) = match level {
        2 | 3 => (16 * KIB, 0),
        4..=9 => (64 * KIB, 0),
        // After a flush it has room for a full window, which can be twice the body.
        _ if body <= 256 * KIB => (64 * KIB, 8 * window.min(2 * body)),
        _ => (64 * KIB, 8 * window),
    };
    let kept = 2 * window.max(block);
    let ahead = window.clamp(64 * KIB, 256 * KIB);
    let held = body.min(kept).min(1 << 24);
    // In a large window it writes nothing until it has literals for an eighth of a meta-block,
    // and level 10 needs more for each byte after its first 256 KiB. Level 11 has room enough.
    let waiting = if level == 10 && window > 512 * KIB {
        10 * held.saturating_sub(up_to).min(kept.min(1 << 24) / 8)
    } else {
        0
    };
    tables * KIB + kept + ahead + each * held + first * held.min(up_to) + waiting + tree
}

/// What level 11 takes for each byte of a block of up to 256 KiB, besides the usual.
///
/// It notes all matches of a block, 8 bytes for each, in an array with room for 4 at each byte.
/// That doubles when it is full, and the old one is there until the new one has its contents:
/// 96 bytes the first time, 192 the second, 384 the third and 768 the fourth. The other 9 are
/// for the number of matches and for the commands.
///
/// How often it doubles was measured, with bodies made for it. Two random letters are enough
/// for the second time. For the third and the fourth, a body must lay out its matches in the
/// blocks before, and each of those gives at most about one more at each byte. The library
/// only stops at 128 matches for a byte, or 1536 bytes. No body that needs them is known, and
/// no budget has room for them.
fn matches(window: usize, body: usize) -> usize {
    const KIB: usize = 1024;
    let array = match window.min(body).div_ceil(KIB) {
        _ if window <= 8 * KIB || body <= 16 * KIB => 96,
        0..=1024 => 192,
        1025..=8192 => 384,
        _ => 768,
    };
    array + 9
}

pub(super) const FAILED: CodecError = CodecError("brotli: no memory, or a wrong call");

/// An error if there is no memory for a new encoder, for which brotlic panics. That needs
/// 9 KiB in one block. This asks for more and gives it back at once, so a panic can only
/// come if malloc has this much and then not that; the filter ends the request on one.
fn check_memory() -> Result<(), CodecError> {
    let mut block = Vec::<u8>::new();
    block.try_reserve_exact(16 * 1024).map_err(|_| NO_MEMORY)?;
    // Or the compiler can leave the allocation out.
    black_box(&mut block);
    Ok(())
}

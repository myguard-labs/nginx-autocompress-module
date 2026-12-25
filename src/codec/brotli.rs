// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Brotli (RFC 7932) with Google's encoder.

use core::hint::black_box;

use brotlic::encode::BrotliOperation;
use brotlic::{BrotliEncoder, BrotliEncoderOptions, Quality, WindowSize};

use super::{CodecError, NO_MEMORY, Op, Step};

/// The most input for one call. The encoder takes memory for all that it is given: at level
/// 1 eleven times as much, up to 128 KiB of input, and at levels 5 and 6 twice as large
/// tables from 1 MiB, which make the output less than 1% smaller.
const MAX_INPUT: usize = 64 * 1024;

pub struct Brotli {
    encoder: BrotliEncoder,
    level: u8,
    window: u8,
    /// The announced length, or the largest number.
    length: u64,
}

impl Brotli {
    pub fn new(level: u8, window: u8) -> Result<Self, CodecError> {
        let (Ok(quality), Ok(window_size)) = (Quality::new(level), WindowSize::new(window)) else {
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
    ///
    /// These are measured numbers, a little above the body that took the most: random hex
    /// digits. A usual page takes about two thirds. ci/unit/tests/allocation.rs compares.
    pub fn size(&self) -> usize {
        const KIB: usize = 1024;
        let window = 1 << self.window;
        let body = usize::try_from(self.length).unwrap_or(usize::MAX);
        if self.level < 2 {
            // No copy of the window, only a buffer for each piece.
            let piece = body.min(window).min(MAX_INPUT);
            return match self.level {
                0 => 150 * KIB + 2 * piece,
                _ => 50 * KIB + 11 * piece,
            };
        }
        // Large tables only pay off in a large window.
        let large = window > 64 * KIB;
        let tables = match self.level {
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
        let each = if self.level < 4 { 2 } else { 7 };
        let (first, up_to) = match self.level {
            2 | 3 => (6, 64 * KIB),
            4..=8 => (10, 64 * KIB),
            9 => (10, 256 * KIB),
            10 => (25, 256 * KIB),
            _ => (105, 256 * KIB),
        };
        let (block, tree) = match self.level {
            2 | 3 => (16 * KIB, 0),
            4..=9 => (64 * KIB, 0),
            _ if body <= 256 * KIB => (64 * KIB, 8 * body.min(window)),
            _ => (64 * KIB, 8 * window),
        };
        let kept = 2 * window.max(block);
        let ahead = window.clamp(64 * KIB, 256 * KIB);
        let held = body.min(kept).min(1 << 24);
        tables * KIB + kept + ahead + each * held + first * held.min(up_to) + tree
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        let (part, operation) = match (input.get(..MAX_INPUT), op) {
            (Some(part), _) if part.len() < input.len() => (part, BrotliOperation::Process),
            (_, Op::Run) => (input, BrotliOperation::Process),
            (_, Op::Flush) => (input, BrotliOperation::Flush),
            (_, Op::End) => (input, BrotliOperation::Finish),
        };
        let result = self.encoder.compress(part, out, operation);
        let result = result.map_err(|_| FAILED)?;
        let done = result.bytes_read == input.len()
            && match op {
                // It has finished a flush when all output is out.
                Op::Run | Op::Flush => !self.encoder.has_output(),
                Op::End => self.encoder.is_finished(),
            };
        if done {
            self.check()?;
        }
        Ok(Step {
            read: result.bytes_read,
            written: result.bytes_written,
            done,
        })
    }

    /// An error if an allocation failed. The encoder can hide that: without memory for the
    /// first input it drops the input, reports success, and at the end writes an empty body.
    /// Only the next call fails, so here is one that does nothing else.
    fn check(&mut self) -> Result<(), CodecError> {
        let nothing = self
            .encoder
            .compress(&[], &mut [], BrotliOperation::Process);
        nothing.map(drop).map_err(|_| FAILED)
    }
}

const FAILED: CodecError = CodecError("brotli: no memory, or a wrong call");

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

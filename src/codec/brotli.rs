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

    /// The most that it takes for a body of the announced length, or of any length, without
    /// `most_passing()`. The encoder does not tell what it has, and it takes more as the body
    /// goes on.
    pub fn size(&self) -> usize {
        let body = usize::try_from(self.length).unwrap_or(usize::MAX);
        most_own(self.level, self.window, body)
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

/// `Brotli::size()` for a body of this length, which a response needs for itself until it ends:
/// all that the encoder holds between two steps, and what it takes within a step besides
/// `most_passing()`.
///
/// These are measured numbers, a little above the body that took the most: random hex
/// digits, or at level 11 one with many matches. A usual page takes about two thirds, and less
/// than half at level 11. ci/unit/tests/allocation.rs compares.
pub fn most_own(level: i32, window: u8, body: usize) -> usize {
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
        // The matches, which every body has, their number and the commands.
        _ => (matches(window, body) + 9, block_of_matches(window)),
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

/// What an encoder can take for a part of one step, and has given back when that step ends. It
/// comes on top of `most_own()`. A worker does one step at a time, so all its encoders
/// together never have more of this than the one with the most.
///
/// Only levels 10 and 11 have it. There the library divides a meta-block into up to 256 types,
/// where the letters, commands or distances differ, and only it finds out how many. An ordinary
/// page has few and takes far less. The number is not measured but follows from the source of the
/// library (brotli/c/enc in brotlic-sys 0.2.5), so it holds for any body. A test in
/// ci/unit/tests/share.rs fails with another version, until somebody has compared its source:
///
/// - `BrotliBuildMetaBlock()` in metablock.c takes 64 histograms of 1040 bytes for each type of
///   literals, twice. A type of distances has 4 of 2192 bytes, and one of commands has 1 of 2832.
/// - `BrotliClusterHistograms()` in cluster_inc.h looks for alike ones among them. Its array of
///   pairs, 24 bytes each, has room for 2048, doubled until there are 64 for each histogram
///   that is left of the first pass, and one more. That pass takes the 64 of one type, and joins
///   two of them when that is cheaper. It always is while both have only one letter, or one of
///   them has one and the other two. So all that are left but one have two letters or more.
/// - Before that, `ClusterBlocks()` in block_splitter_inc.h does the same with the parts of the
///   body, 64 at a time. For one that is left it takes up to three histograms while its array
///   grows, or two and 64 pairs. A part of the literals has two letters or more, as a shorter one
///   does not pay for the change of type; only the first 2000 letters of a very long body can. A
///   distance belongs to a copy, so to two bytes or more. Distances take the most: 1669 bytes for
///   each byte of the body, and the lists beside them 11.
///
/// This is more than any known body takes, as no proof for less is known.
pub fn most_passing(level: i32, window: u8, body: usize) -> usize {
    const KIB: usize = 1024;
    /// The most types of each kind.
    const TYPES: usize = 256;
    const HISTOGRAMS: usize = TYPES * (2 * 64 * 1040 + 4 * 2192 + 2832);
    /// The tables that do not depend on the body.
    const FIXED: usize = 512 * KIB;
    if level < 10 {
        return 0;
    }
    let window = 1 << window;
    let block = block_of_matches(window);
    // The longest meta-block, `MaxMetablockSize()` in quality.h. Most end earlier, after the
    // block in which they get an eighth of that in literals or in commands. But the library
    // counts literals only when a copy follows them (`last_insert_len_` in encode.c), so one
    // without copies does get this long.
    let whole = (2 * window.max(block)).min(1 << 24);
    let bytes = body.min(whole);
    // Shorter ones are not divided.
    let types = if bytes < 530 {
        0
    } else {
        let left = (bytes + TYPES).div_ceil(2).min(64 * TYPES);
        let pairs = (64 * left + 1).next_power_of_two().max(2048);
        HISTOGRAMS + 24 * pairs + 5 * bytes
    };
    // On a 32-bit system this can be more than a number holds. Then no budget has room for it.
    let parts = bytes.saturating_mul(1700);
    types.max(parts).saturating_add(FIXED)
}

/// The most bytes for which level 11 notes the matches at once.
fn block_of_matches(window: usize) -> usize {
    window.clamp(64 * 1024, 256 * 1024)
}

/// What the matches of such a block take at level 11, for each byte of it.
///
/// They are in an array, 8 bytes for each, with room for 4 at each byte. That doubles when it is
/// full, and the old one is there until the new one has its contents: 96 bytes the first time,
/// 192 the second, 384 the third and 768 the fourth.
///
/// How often it doubles was measured, with bodies made for it. Two random letters are enough
/// for the second time. For the third and the fourth, a body must lay out its matches in the
/// blocks before, and each of those gives at most about one more at each byte. The library
/// only stops at 128 matches for a byte, or 1536 bytes. No body that needs them is known, and
/// no budget has room for them.
fn matches(window: usize, body: usize) -> usize {
    const KIB: usize = 1024;
    match window.min(body).div_ceil(KIB) {
        _ if window <= 8 * KIB || body <= 16 * KIB => 96,
        0..=1024 => 192,
        1025..=8192 => 384,
        _ => 768,
    }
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

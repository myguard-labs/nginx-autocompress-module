// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! zstd (RFC 8878) with libzstd.

use zstd_safe::zstd_sys::ZSTD_EndDirective;
use zstd_safe::{CCtx, CParameter, InBuffer, OutBuffer, ResetDirective, get_error_name};

use super::{CodecError, MAX_INPUT, NO_MEMORY, Op, Step};

/// The levels below 1 are faster and compress less. libzstd has more at both ends, but
/// those above 19 are for windows that a browser refuses.
const LEVELS: core::ops::RangeInclusive<i32> = -7..=19;

/// The windows, as powers of two. The least is libzstd's. libzstd also takes larger ones,
/// but RFC 9659 forbids more than 8 MiB in HTTP, and a client refuses the body then.
const WINDOWS: core::ops::RangeInclusive<u8> = 10..=23;

pub struct Zstd(pub(super) CCtx<'static>);

impl Zstd {
    pub fn new(level: i32, window: u8) -> Result<Self, CodecError> {
        // libzstd would quietly take the nearest level, and any window up to 2 GiB.
        if !LEVELS.contains(&level) || !WINDOWS.contains(&window) {
            return Err(CodecError("zstd: no such level or window"));
        }
        let mut context = CCtx::try_create().ok_or(NO_MEMORY)?;
        for parameter in [
            CParameter::CompressionLevel(level),
            CParameter::WindowLog(window.into()),
        ] {
            context.set_parameter(parameter).map_err(error)?;
        }
        Ok(Self(context))
    }

    /// A few KiB until the first step, which takes the rest. That depends on the level, the
    /// window and the announced length, and a reset does not give it back.
    pub fn size(&self) -> usize {
        self.0.sizeof()
    }

    /// libzstd puts the length in the header, and takes less memory for a short body.
    pub fn set_length(&mut self, length: u64) -> Result<(), CodecError> {
        self.0
            .set_pledged_src_size(Some(length))
            .map(drop)
            .map_err(error)
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        let (part, directive) = match (input.get(..MAX_INPUT), op) {
            (Some(part), _) if part.len() < input.len() => {
                (part, ZSTD_EndDirective::ZSTD_e_continue)
            }
            (_, Op::Run) => (input, ZSTD_EndDirective::ZSTD_e_continue),
            (_, Op::Flush) => (input, ZSTD_EndDirective::ZSTD_e_flush),
            (_, Op::End) => (input, ZSTD_EndDirective::ZSTD_e_end),
        };
        let mut from = InBuffer::around(part);
        let mut to = OutBuffer::around(out);
        let waiting = self
            .0
            .compress_stream2(&mut to, &mut from, directive)
            .map_err(error)?;
        Ok(Step {
            read: from.pos(),
            written: to.pos(),
            done: from.pos() == input.len() && waiting == 0,
        })
    }

    /// The level and the window stay, the announced length does not. Also right after an
    /// error, and wherever the last body was cut off.
    pub fn reset(&mut self) {
        // This part of a reset cannot fail. If it did, the next step would.
        _ = self.0.reset(ResetDirective::SessionOnly);
    }
}

/// What `Zstd::size()` is after the first step, or somewhat more, for a new compressor and a
/// body of this length, or of any length if that is the largest number. libzstd tells it only once it has the memory.
///
/// These are measured numbers. ci/unit/tests/allocation.rs compares.
pub fn most_memory(level: i32, window: u8, body: usize) -> usize {
    // Tables that the body cannot fill are smaller, but only if libzstd knows the length.
    let filled = (body != usize::MAX).then(|| window_for(window, body));
    memory(level, window, body, filled)
}

/// The window in bytes. What a body cannot fill is not made.
fn window_for(window: u8, body: usize) -> usize {
    body.checked_next_power_of_two()
        .map_or(1 << window, |all| all.clamp(1 << 10, 1 << window))
}

/// `most_memory()`, with the tables for `filled` bytes, or as large as the level has them.
pub(super) fn memory(level: i32, window: u8, body: usize, filled: Option<usize>) -> usize {
    const KIB: usize = 1024;
    let window = window_for(window, body);
    let tables = match level {
        // 0 is another name for 3.
        0 | 3 => 740,
        ..0 => 0,
        1 => 40,
        2 => 230,
        4 => 2030,
        5 | 6 => 3060,
        7 | 8 => 6130,
        9 => 12_300,
        10 | 11 => 24_580,
        12 => 49_150,
        13 => 32_800,
        14 => 49_200,
        15 => 65_600,
        16 => 32_800,
        17 | 18 => 49_200,
        _ => 82_000,
    } * KIB;
    // For each byte that they are for.
    let each = match level {
        ..=4 => 12,
        5..=10 => 10,
        11 | 12 => 16,
        _ => 21,
    };
    let tables = filled.map_or(tables, |filled| tables.min(filled.saturating_mul(each)));
    // Room for the best way through a block, which the high levels look for.
    let ways = if level > 10 { 118 * KIB } else { 0 };
    // The input and output that wait, and the parts found in a block.
    let block = window.min(128 * KIB);
    let waiting = window + 6 * block + if level > 17 { 5 * block } else { 0 };
    72 * KIB + ways + waiting + tables
}

#[cold]
pub(super) fn error(code: usize) -> CodecError {
    CodecError(get_error_name(code))
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! zstd (RFC 8878) with libzstd.

use zstd_safe::zstd_sys::ZSTD_EndDirective;
use zstd_safe::{CCtx, CParameter, InBuffer, OutBuffer, ResetDirective, get_error_name};

use super::{CodecError, NO_MEMORY, Op, Step};

/// The levels below 1 are faster and compress less. libzstd has more at both ends, but
/// those above 19 are for windows that a browser refuses.
const LEVELS: core::ops::RangeInclusive<i32> = -7..=19;

/// The windows, as powers of two. The least is libzstd's. libzstd also takes larger ones,
/// but RFC 9659 forbids more than 8 MiB in HTTP, and a client refuses the body then.
const WINDOWS: core::ops::RangeInclusive<u8> = 10..=23;

pub struct Zstd(CCtx<'static>);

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
        let directive = match op {
            Op::Run => ZSTD_EndDirective::ZSTD_e_continue,
            Op::Flush => ZSTD_EndDirective::ZSTD_e_flush,
            Op::End => ZSTD_EndDirective::ZSTD_e_end,
        };
        let mut from = InBuffer::around(input);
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

#[cold]
fn error(code: usize) -> CodecError {
    CodecError(get_error_name(code))
}

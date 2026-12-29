// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! zstd (RFC 8878) with libzstd. It compares the checksum of a frame that has one.

use zstd_safe::zstd_sys::{ZSTD_ErrorCode, ZSTD_estimateDStreamSize, ZSTD_getErrorCode};
use zstd_safe::{DCtx, DParameter, InBuffer, OutBuffer};

use super::{Error, State, Step};

pub struct Zstd {
    context: DCtx<'static>,
    /// No frame has begun, or the last one is complete.
    between: bool,
    /// At least one frame is complete.
    ended: bool,
    /// The last call filled the buffer, so there can be more output.
    waiting: bool,
}

impl Zstd {
    pub fn new(window: u8) -> Result<Self, Error> {
        let mut context = DCtx::try_create().ok_or(Error::NoMemory)?;
        context
            .set_parameter(DParameter::WindowLogMax(window.into()))
            .map_err(|_| Error::Window)?;
        Ok(Self {
            context,
            between: true,
            ended: false,
            waiting: false,
        })
    }

    pub fn size(&self) -> usize {
        self.context.sizeof()
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8]) -> Result<Step, Error> {
        let (mut read, mut written) = (0, 0);
        loop {
            let (rest, room) = (&input[read..], &mut out[written..]);
            let state = if rest.is_empty() && !self.waiting {
                if self.between && self.ended {
                    State::Done
                } else {
                    State::NeedInput
                }
            } else if room.is_empty() {
                State::OutputFull
            } else {
                // The first byte of a frame goes alone. If libzstd gets a whole frame at once
                // and there is room for all of it, it takes a short cut without a look at the
                // window: the same body would be right or wrong by how it is split.
                let part = if self.between { &rest[..1] } else { rest };
                let mut from = InBuffer::around(part);
                let mut to = OutBuffer::around(&mut *room);
                let result = self.context.decompress_stream(&mut to, &mut from);
                let (used, made) = (from.pos(), to.pos());
                let left = result.map_err(|code| self.error(code))?;
                self.waiting = left != 0 && made == room.len();
                self.between = left == 0;
                self.ended |= left == 0;
                read += used;
                written += made;
                continue;
            };
            return Ok(Step {
                read,
                written,
                state,
            });
        }
    }

    #[cold]
    fn error(&self, code: usize) -> Error {
        // SAFETY: it only calculates with this number.
        match unsafe { ZSTD_getErrorCode(code) } {
            ZSTD_ErrorCode::ZSTD_error_memory_allocation => Error::NoMemory,
            ZSTD_ErrorCode::ZSTD_error_frameParameter_windowTooLarge => Error::Window,
            // What comes after a frame is not another one.
            ZSTD_ErrorCode::ZSTD_error_prefix_unknown if self.ended => Error::Trailing,
            _ => Error::Damaged,
        }
    }
}

/// The most that a body with this window can make the decoder take. A little of malloc's own
/// comes on top.
pub fn most_memory(window: u8) -> usize {
    // SAFETY: it only calculates with this number.
    unsafe { ZSTD_estimateDStreamSize(1 << window) }
}

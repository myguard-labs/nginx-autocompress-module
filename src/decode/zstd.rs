// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! zstd (RFC 8878) with libzstd. It compares the checksum of a frame that has one.

use core::mem::MaybeUninit;

use zstd_safe::zstd_sys::{
    ZSTD_ErrorCode, ZSTD_FrameHeader, ZSTD_decodingBufferSize_min, ZSTD_estimateDCtxSize,
    ZSTD_estimateDStreamSize, ZSTD_getErrorCode, ZSTD_getFrameHeader, ZSTD_isError,
};
use zstd_safe::{DCtx, DParameter, InBuffer, OutBuffer};

use super::{Error, LEAST_WINDOW, State, Step};

/// No header of a frame is longer.
const LONGEST_HEADER: usize = 18;

pub struct Zstd {
    context: DCtx<'static>,
    /// The largest window, in bytes.
    window: u64,
    /// The first `known` bytes of a frame, until its header is complete. libzstd gets them
    /// after that.
    header: [u8; LONGEST_HEADER],
    known: usize,
    /// libzstd has the header of a frame, and not yet its end.
    inside: bool,
    /// At least one frame is complete.
    ended: bool,
    /// The last call filled the buffer, so there can be more output.
    waiting: bool,
}

impl Zstd {
    pub fn new(window: u8) -> Result<Self, Error> {
        let mut context = DCtx::try_create().ok_or(Error::NoMemory)?;
        // Decoder::new() has checked the range, so libzstd takes every value that comes here.
        context
            .set_parameter(DParameter::WindowLogMax(window.into()))
            .or(Err(Error::Window))?;
        Ok(Self {
            context,
            window: 1 << window,
            header: [0; LONGEST_HEADER],
            known: 0,
            inside: false,
            ended: false,
            waiting: false,
        })
    }

    pub fn size(&self) -> usize {
        self.context.sizeof()
    }

    pub fn step(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        may_take: &mut dyn FnMut(usize) -> bool,
    ) -> Result<Step, Error> {
        let (mut read, mut written) = (0, 0);
        loop {
            let (rest, room) = (&input[read..], &mut out[written..]);
            let state = if rest.is_empty() && !self.waiting {
                if !self.inside && self.known == 0 && self.ended {
                    State::Done
                } else {
                    State::NeedInput
                }
            } else if room.is_empty() {
                State::OutputFull
            } else if !self.inside {
                read += self.begin(rest, may_take)?;
                continue;
            } else {
                let mut from = InBuffer::around(rest);
                let mut to = OutBuffer::around(&mut *room);
                let result = self.context.decompress_stream(&mut to, &mut from);
                let (used, made) = (from.pos(), to.pos());
                let left = result.map_err(|code| self.error(code))?;
                self.waiting = left != 0 && made == room.len();
                self.inside = left != 0;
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

    /// Reads the header of a frame, as far as it is there. libzstd takes the memory for a frame
    /// once it has the whole header, so that waits until `may_take` agrees. Returns how many
    /// bytes it used, and that is at least one.
    ///
    /// The header goes to libzstd without what follows it. If that gets a whole frame at once
    /// and there is room for all of it, it takes a short cut without a look at the window: the
    /// same body would be right or wrong by how it is split.
    fn begin(
        &mut self,
        input: &[u8],
        may_take: &mut dyn FnMut(usize) -> bool,
    ) -> Result<usize, Error> {
        let mut read = 0;
        let frame = loop {
            let mut frame = MaybeUninit::<ZSTD_FrameHeader>::uninit();
            // SAFETY: the header has `known` bytes. This returns an error, how many bytes there
            // must be, which is more, or 0. Then it has written the whole frame header.
            let least = unsafe {
                ZSTD_getFrameHeader(frame.as_mut_ptr(), self.header.as_ptr().cast(), self.known)
            };
            // SAFETY: it only looks at this number.
            if unsafe { ZSTD_isError(least) } != 0 {
                return Err(self.error(least));
            }
            if least == 0 {
                // SAFETY: see above.
                break unsafe { frame.assume_init() };
            }
            let rest = &input[read..];
            if rest.is_empty() {
                return Ok(read);
            }
            let used = rest.len().min(least - self.known);
            self.header[self.known..self.known + used].copy_from_slice(&rest[..used]);
            self.known += used;
            read += used;
        };
        // libzstd refuses a larger one before it takes memory.
        if frame.windowSize <= self.window && !may_take(self.size_for(&frame)) {
            return Err(Error::NoRoom);
        }
        let mut from = InBuffer::around(&self.header[..self.known]);
        let mut to = OutBuffer::around(&mut [][..]);
        let result = self.context.decompress_stream(&mut to, &mut from);
        let left = result.map_err(|code| self.error(code))?;
        self.known = 0;
        // One that is skipped can be empty.
        self.inside = left != 0;
        self.ended |= left == 0;
        Ok(read)
    }

    /// The most that `size()` can be during this frame. libzstd keeps what it has if that is
    /// enough. If not, it frees that before it takes more.
    fn size_for(&self, frame: &ZSTD_FrameHeader) -> usize {
        // One block of input or a checksum, and the output that a block can refer to. libzstd
        // counts at least 1 KiB for the window. For a frame that it skips, this is up to 2 KiB
        // too much.
        let input = (frame.blockSizeMax as usize).max(4);
        let window = frame.windowSize.max(1 << LEAST_WINDOW);
        // SAFETY: they only calculate with these numbers. The window is no larger than
        // `self.window`, so the size is not an error.
        let new = unsafe {
            ZSTD_estimateDCtxSize()
                + input
                + ZSTD_decodingBufferSize_min(window, frame.frameContentSize)
        };
        new.max(self.size())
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

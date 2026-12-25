// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! gzip (RFC 1952) and deflate with zlib-ng. HTTP's deflate is not the bare data of RFC
//! 1951: it has the zlib header and checksum of RFC 1950 around it.

use core::hint::black_box;
use std::collections::TryReserveError;

use flate2::{Compress, Compression, FlushCompress, Status};

use super::{CodecError, MAX_INPUT, Op, Step};

/// What a new compressor with the largest window takes from malloc. It asks for 350,448
/// bytes in two blocks, at every level: 104 bytes for flate2 and the rest for zlib-ng. The
/// other 1808 bytes are for what malloc adds. ci/unit/tests/memory.rs measures it.
pub const NEW_SIZE: usize = 344 * 1024;

/// The largest window, as a power of two.
const MAX_WINDOW: u8 = 15;

/// With less room than this, a flush goes through `Tail`. zlib-ng does not tell whether
/// a flush that filled its buffer is complete, and if it was, the next call writes
/// another empty block. That never ends in buffers under 7 bytes. The header and one
/// empty block, 15 bytes, fit with a byte to spare, so an empty flush writes no more.
const TAIL: usize = 16;

pub struct Gzip {
    stream: Compress,
    /// The rest of a flush that found too little room.
    tail: Option<Tail>,
    level: i32,
    window: u8,
}

struct Tail {
    bytes: [u8; TAIL],
    /// Which of them still have to go out.
    start: u8,
    end: u8,
    /// They are the last ones of the flush.
    last: bool,
}

impl Gzip {
    /// With gzip's header and checksum around the data.
    pub fn new(level: i32, window: u8) -> Result<Self, TryReserveError> {
        Self::with(level, window, Compress::new_gzip)
    }

    /// With zlib's around it.
    pub fn new_zlib(level: i32, window: u8) -> Result<Self, TryReserveError> {
        Self::with(level, window, |level, window| {
            Compress::new_with_window_bits(level, true, window)
        })
    }

    fn with(
        level: i32,
        window: u8,
        stream: impl FnOnce(Compression, u8) -> Compress,
    ) -> Result<Self, TryReserveError> {
        check_memory()?;
        Ok(Self {
            stream: stream(Compression::new(level.unsigned_abs()), window),
            tail: None,
            level,
            window,
        })
    }

    pub fn size(&self) -> usize {
        size(self.window)
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        if self.tail.is_some() || (op == Op::Flush && out.len() < TAIL) {
            return self.step_through_tail(input, out, op);
        }
        self.run(input, out, op)
    }

    /// One call of zlib-ng.
    fn run(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        let (part, flush) = match (input.get(..MAX_INPUT), op) {
            (Some(part), _) if part.len() < input.len() => (part, FlushCompress::None),
            (_, Op::Run) => (input, FlushCompress::None),
            (_, Op::Flush) => (input, FlushCompress::Sync),
            (_, Op::End) => (input, FlushCompress::Finish),
        };
        let stream = &mut self.stream;
        let before = (stream.total_in(), stream.total_out());
        let status = stream
            .compress(part, out, flush)
            .map_err(|_| CodecError("zlib-ng: stream error"))?;
        let read = (stream.total_in() - before.0) as usize;
        let written = (stream.total_out() - before.1) as usize;
        let done = match op {
            Op::End => matches!(status, Status::StreamEnd),
            // zlib-ng has more to write only if it used up the room.
            Op::Run | Op::Flush => read == input.len() && written < out.len(),
        };
        Ok(Step {
            read,
            written,
            done,
        })
    }

    /// `step()` for a flush into little room, and for what is left of one.
    #[cold]
    fn step_through_tail(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        op: Op,
    ) -> Result<Step, CodecError> {
        let (read, mut tail) = match self.tail.take() {
            Some(tail) => (0, tail),
            None => {
                let mut bytes = [0; TAIL];
                let step = self.run(input, &mut bytes, op)?;
                let tail = Tail {
                    bytes,
                    start: 0,
                    end: step.written as u8,
                    last: step.done,
                };
                (step.read, tail)
            }
        };
        let waiting = &tail.bytes[usize::from(tail.start)..usize::from(tail.end)];
        let written = waiting.len().min(out.len());
        out[..written].copy_from_slice(&waiting[..written]);
        let all = written == waiting.len();
        let done = all && tail.last;
        if !all {
            tail.start += written as u8;
            self.tail = Some(tail);
        }
        Ok(Step {
            read,
            written,
            done,
        })
    }

    /// zlib-ng's level 1 keeps an open block across a reset, and the next body would be
    /// corrupt. Only the end of the stream closes it for sure. A reset is enough at
    /// levels 2 to 9, wherever the last body was cut off.
    pub fn can_reset(&self, ended: bool) -> bool {
        self.level != 1 || ended
    }

    pub fn reset(&mut self) {
        self.stream.reset();
        self.tail = None;
    }
}

/// What a compressor with this window takes. zlib-ng has 4 bytes for each one of the window:
/// the window twice, and an index of two bytes. All the rest is the same for every window.
/// malloc gives whole pages.
pub fn size(window: u8) -> usize {
    let less = 4 * ((1 << MAX_WINDOW) - (1 << window));
    (NEW_SIZE - less).next_multiple_of(4096)
}

/// An error if there is no memory for a new compressor. flate2 cannot report that: it
/// panics without the large block, and without the small one it aborts the worker. So
/// this asks for as much in one block, and gives it back at once. An abort is still
/// possible, if malloc has this much but then not the small block.
///
/// The block is made small before it is freed. If glibc frees one this large, it no
/// longer gives blocks of that size pages of their own, and then the compressors of a
/// peak do not go back to the system. The first compressor that is freed has the same
/// effect, so this helps for the first peak; memory of later ones goes back only in part.
fn check_memory() -> Result<(), TryReserveError> {
    let mut block = Vec::<u8>::new();
    block.try_reserve_exact(NEW_SIZE)?;
    // Or the compiler can leave the allocation out.
    black_box(&mut block).push(0);
    block.shrink_to_fit();
    black_box(&block);
    Ok(())
}

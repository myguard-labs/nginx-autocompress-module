// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! How the fuzzers of the compressors read their input.

use crate::codec::{CodecError, Op, Step};

/// As in src/lib.rs.
const MIN_BUFFER_SIZE: usize = 1024;

/// The plan for the responses; at the end of the input it gives zeros.
pub struct Plan<'a>(pub &'a [u8]);

/// A part of a body, and what to do with it.
pub struct Piece {
    pub input: Vec<u8>,
    pub op: Op,
    /// The room in the output buffer that is there.
    room: usize,
}

impl Plan<'_> {
    pub fn byte(&mut self) -> u8 {
        self.0.split_off_first().copied().unwrap_or(0)
    }

    /// The next piece, or None if the client is gone.
    pub fn piece(&mut self) -> Option<Piece> {
        let step = self.byte();
        let bytes = usize::from(step >> 3).min(self.0.len());
        let bytes = self.0.split_off(..bytes).unwrap_or(&[]);
        // A repeated piece compresses, and makes more input than the plan has bytes. The
        // longest is more than the 64 KiB that one step reads.
        let input = bytes.repeat(1 << (self.byte() % 13));
        let op = match step & 7 {
            0 => Op::End,
            1 | 2 => Op::Flush,
            3 => return None,
            _ => Op::Run,
        };
        let room = usize::from(self.byte()) * 17 + 1;
        Some(Piece { input, op, room })
    }
}

impl Piece {
    /// Compresses it the way the body filter does: again until the operation is done, in a
    /// new output buffer when one is full. The first one can have any room left, but a new
    /// one has at least 1 KiB.
    pub fn feed(
        self,
        mut step: impl FnMut(&[u8], &mut [u8], Op) -> Result<Step, CodecError>,
        packed: &mut Vec<u8>,
    ) -> Result<(), CodecError> {
        let mut input = &self.input[..];
        let mut room = self.room;
        let mut buffer = vec![0; room.max(MIN_BUFFER_SIZE)];
        loop {
            let step = step(input, &mut buffer[..room], self.op)?;
            input = &input[step.read..];
            packed.extend_from_slice(&buffer[..step.written]);
            if step.done {
                assert!(input.is_empty(), "done with input left");
                return Ok(());
            }
            assert!(step.read + step.written != 0, "no progress");
            room -= step.written;
            if room == 0 {
                room = buffer.len();
            }
        }
    }
}

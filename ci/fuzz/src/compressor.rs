// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Several responses in a row through src/cache.rs and src/codec/, in the
//! pieces, flushes and buffer sizes that the input asks for. Some are cut off.
//! Whatever came before, a complete response must unpack to its own body.
//!
//! The filters are not in here: they need a running nginx, see ci/t/.

#![no_main]

use codec::{Codec, Kind, Op, Wrapper};
use flate2::{Decompress, FlushDecompress, Status};
use libfuzzer_sys::fuzz_target;

#[path = "../../../src/cache.rs"]
mod cache;
#[path = "../../../src/codec/mod.rs"]
mod codec;

/// As in src/lib.rs.
const MIN_BUFFER_SIZE: usize = 1024;

/// Reads the plan for the responses; at the end of the input it reads zeros.
struct Plan<'a>(&'a [u8]);

impl<'a> Plan<'a> {
    fn byte(&mut self) -> u8 {
        self.0.split_off_first().copied().unwrap_or(0)
    }

    fn bytes(&mut self, most: usize) -> &'a [u8] {
        self.0.split_off(..most.min(self.0.len())).unwrap_or(&[])
    }
}

fuzz_target!(|data: &[u8]| {
    let mut plan = Plan(data);
    while !plan.0.is_empty() {
        response(&mut plan);
    }
    cache::clear();
    assert_eq!(cache::idle(), 0, "clear() left a compressor");
    assert_eq!(cache::memory(), 0, "clear() left memory");
});

fn response(plan: &mut Plan) {
    // One of the 9 levels, one of the 7 windows that nginx allows, and mostly gzip.
    let byte = plan.byte();
    let kind = Kind {
        codec: Codec::Gzip,
        wrapper: if byte < 189 {
            Wrapper::Gzip
        } else {
            Wrapper::Zlib
        },
        level: u32::from(byte % 9 + 1),
        window: 15 - byte / 9 % 7,
    };
    let (mut compressor, _) = cache::take(kind).expect("no memory");
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    let ended = loop {
        let step = plan.byte();
        // A repeated piece compresses, and makes more input than the plan has bytes.
        let piece = plan
            .bytes(usize::from(step >> 3))
            .repeat(1 << (plan.byte() % 12));
        let op = match step & 7 {
            0 => Op::End,
            1 | 2 => Op::Flush,
            // The client is gone.
            3 => break false,
            _ => Op::Run,
        };
        plain.extend_from_slice(&piece);
        let room = usize::from(plan.byte()) * 17 + 1;
        feed(&mut compressor, &piece, op, room, &mut packed);
        if op == Op::End {
            assert!(unpack(&packed, kind) == plain, "{kind:?}");
            break true;
        }
    };
    cache::put(compressor, ended);
}

/// Compresses one piece the way the body filter does: again until the operation is done,
/// in a new output buffer when one is full. The first one can have any room left, but a
/// new one has at least 1 KiB.
fn feed(
    compressor: &mut cache::Compressor,
    mut input: &[u8],
    op: Op,
    mut room: usize,
    packed: &mut Vec<u8>,
) {
    let mut buffer = vec![0; room.max(MIN_BUFFER_SIZE)];
    loop {
        let result = compressor.encoder.step(input, &mut buffer[..room], op);
        let step = result.expect("compression failed");
        input = &input[step.read..];
        packed.extend_from_slice(&buffer[..step.written]);
        if step.done {
            assert!(input.is_empty(), "done with input left");
            return;
        }
        assert!(step.read + step.written != 0, "no progress");
        room -= step.written;
        if room == 0 {
            room = buffer.len();
        }
    }
}

/// Unpacks exactly one complete body with the window of its compressor. In small pieces:
/// zlib-ng can also look back in the output of the same call, however small the window.
fn unpack(packed: &[u8], kind: Kind) -> Vec<u8> {
    let mut decoder = match kind.wrapper {
        Wrapper::Gzip => Decompress::new_gzip(kind.window),
        Wrapper::Zlib => Decompress::new_with_window_bits(true, kind.window),
    };
    let (mut plain, mut piece) = (Vec::new(), [0; 128]);
    loop {
        let before = (decoder.total_in(), decoder.total_out());
        let rest = &packed[before.0 as usize..];
        let status = decoder.decompress(rest, &mut piece, FlushDecompress::None);
        plain.extend_from_slice(&piece[..(decoder.total_out() - before.1) as usize]);
        match status {
            Ok(Status::StreamEnd) => break,
            Ok(Status::Ok) => {}
            _ => panic!("{kind:?}: {status:?}"),
        }
    }
    assert_eq!(
        decoder.total_in(),
        packed.len() as u64,
        "data after the end"
    );
    plain
}

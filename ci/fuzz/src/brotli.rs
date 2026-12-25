// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! As compressor.rs, but with Brotli. That has a new compressor for every response, so what
//! this looks for is a flush or an end that is not complete.

#![no_main]

use brotlic::BrotliDecoder;
use brotlic::decode::DecoderInfo;
use codec::{Codec, Encoder, Kind, Op, Wrapper};
use libfuzzer_sys::fuzz_target;
use plan::Plan;

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "only Brotli is used here")]
mod codec;
mod plan;

const WINDOWS: [u8; 4] = [10, 14, 17, 19];

fuzz_target!(|data: &[u8]| {
    let mut plan = Plan(data);
    while !plan.0.is_empty() {
        response(&mut plan);
    }
});

fn response(plan: &mut Plan) {
    // Levels 10 and 11 are too slow for many runs.
    let byte = plan.byte();
    let kind = Kind {
        codec: Codec::Brotli,
        wrapper: Wrapper::None,
        level: i32::from(byte % 10),
        window: WINDOWS[usize::from(byte / 10) % WINDOWS.len()],
    };
    let mut encoder = Encoder::new(kind).expect("no compressor");
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    // Until the client is gone.
    while let Some(piece) = plan.piece() {
        plain.extend_from_slice(&piece.input);
        let op = piece.op;
        piece
            .feed(&mut encoder, &mut packed)
            .expect("compression failed");
        if op != Op::Run {
            let ended = op == Op::End;
            assert!(
                unpack(&packed) == (plain.clone(), ended),
                "{kind:?}, {op:?}"
            );
            if ended {
                return;
            }
        }
    }
}

/// Unpacks as much of a body as there is, and gives whether it is complete.
fn unpack(packed: &[u8]) -> (Vec<u8>, bool) {
    let mut decoder = BrotliDecoder::new();
    let (mut plain, mut piece) = (Vec::new(), [0; 1024]);
    let mut rest = packed;
    loop {
        let result = decoder.decompress(rest, &mut piece);
        let result = result.expect("damaged output");
        rest = &rest[result.bytes_read..];
        plain.extend_from_slice(&piece[..result.bytes_written]);
        if result.info == DecoderInfo::Finished {
            assert!(rest.is_empty(), "data after the body");
            return (plain, true);
        }
        // It can ask for more input while it still has output.
        if rest.is_empty() && !decoder.has_output() {
            return (plain, false);
        }
    }
}

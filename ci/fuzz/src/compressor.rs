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
use plan::Plan;

#[path = "../../../src/cache.rs"]
#[expect(dead_code, reason = "the unit tests have the budget")]
mod cache;
#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "only gzip is used here")]
mod codec;
mod plan;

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
        level: i32::from(byte % 9 + 1),
        window: 15 - byte / 9 % 7,
    };
    let (mut compressor, _) = cache::take(kind, usize::MAX).expect("no memory");
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    let ended = loop {
        let Some(piece) = plan.piece() else {
            break false;
        };
        plain.extend_from_slice(&piece.input);
        let op = piece.op;
        piece
            .feed(
                |input, out, op| compressor.encoder.step(input, out, op),
                &mut packed,
            )
            .expect("compression failed");
        if op == Op::End {
            assert!(unpack(&packed, kind) == plain, "{kind:?}");
            break true;
        }
    };
    cache::put(compressor, ended, 64 << 20);
}

/// Unpacks exactly one complete body with the window of its compressor. In small pieces:
/// zlib-ng can also look back in the output of the same call, however small the window.
fn unpack(packed: &[u8], kind: Kind) -> Vec<u8> {
    let mut decoder = match kind.wrapper {
        Wrapper::Gzip => Decompress::new_gzip(kind.window),
        Wrapper::Zlib => Decompress::new_with_window_bits(true, kind.window),
        #[allow(
            unreachable_patterns,
            reason = "the other fuzzers have the other codecs"
        )]
        _ => unreachable!("{kind:?}"),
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

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! As compressor.rs, but with zstd, and with a length that is announced for some of the
//! responses. If that is wrong, the compressor may fail, but not make a wrong body.

#![no_main]

use codec::{Codec, Kind, Op, Wrapper};
use libfuzzer_sys::fuzz_target;
use plan::Plan;
use zstd_safe::{DCtx, DParameter, InBuffer, OutBuffer, get_error_name};

#[path = "../../../src/cache.rs"]
#[expect(dead_code, reason = "the unit tests have the budget")]
mod cache;
#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "gzip is not used here")]
mod codec;
mod plan;

/// Not the highest ones, which take 80 MiB: a run would do little else than clear that.
const LEVELS: [i32; 9] = [-5, 0, 1, 2, 3, 5, 6, 9, 13];
const WINDOWS: [u8; 4] = [10, 14, 17, 19];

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
    let byte = usize::from(plan.byte());
    let kind = Kind {
        codec: Codec::Zstd,
        wrapper: Wrapper::None,
        level: LEVELS[byte % LEVELS.len()],
        window: WINDOWS[byte / LEVELS.len() % WINDOWS.len()],
    };
    let (mut compressor, _) = cache::take(kind, usize::MAX).expect("no compressor");
    // As the length of a piece, so that it is right now and then.
    let announced = plan.byte() & 1 == 1;
    let length = announced.then(|| u64::from(plan.byte() & 31) << (plan.byte() % 12));
    if let Some(length) = length {
        compressor.encoder.set_length(length).expect("too late");
    }
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    let mut alone = true;
    let ended = loop {
        let Some(piece) = plan.piece() else {
            break false;
        };
        plain.extend_from_slice(&piece.input);
        let op = piece.op;
        let result = piece.feed(&mut compressor.encoder, &mut packed);
        let right = length.is_none_or(|length| length == plain.len() as u64);
        if let Err(error) = result {
            let too_long = length.is_some_and(|length| length < plain.len() as u64);
            assert!(too_long || (op == Op::End && !right), "{kind:?}: {error:?}");
            break false;
        }
        if op == Op::End {
            // Of a body that comes in one piece, the real length counts.
            assert!(right || alone, "{kind:?}: {length:?} was accepted");
            assert!(unpack(&packed, kind.window) == plain, "{kind:?}");
            break true;
        }
        alone = false;
    };
    cache::put(compressor, ended, 64 << 20);
}

/// Unpacks exactly one complete frame, as a client with this window.
fn unpack(packed: &[u8], window: u8) -> Vec<u8> {
    let mut decoder = DCtx::create();
    let set = decoder.set_parameter(DParameter::WindowLogMax(window.into()));
    set.expect("no such window");
    let mut input = InBuffer::around(packed);
    let (mut plain, mut piece) = (Vec::new(), [0; 1024]);
    loop {
        let mut output = OutBuffer::around(&mut piece[..]);
        let result = decoder.decompress_stream(&mut output, &mut input);
        let left = result.unwrap_or_else(|code| panic!("{}", get_error_name(code)));
        let written = output.pos();
        plain.extend_from_slice(&piece[..written]);
        if left == 0 {
            break;
        }
        assert!(input.pos() < packed.len() || written != 0, "cut off");
    }
    assert_eq!(input.pos(), packed.len(), "data after the frame");
    plain
}

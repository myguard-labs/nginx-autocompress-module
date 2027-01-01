// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! As compressor.rs, but with Brotli. That has a new compressor for every response, so what
//! this looks for is a flush or an end that is not complete. About half of the responses have a
//! dictionary, and with ASan this also finds one that goes away too early.

#![no_main]

use core::fmt::Debug;
use std::sync::Arc;

use brotlic::BrotliDecoder;
use brotlic::decode::DecoderInfo;
use codec::brotli_dictionary::{Dictionary, WithDictionary};
use codec::{Codec, CodecError, Encoder, Kind, Op, Step, Wrapper};
use libfuzzer_sys::fuzz_target;
use plan::Plan;
use sha2::{Digest, Sha256};
use undcb::undcb;

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "only Brotli is used here")]
mod codec;
mod plan;
#[path = "../../unit/src/undcb.rs"]
mod undcb;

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
    let window = WINDOWS[usize::from(byte / 10) % WINDOWS.len()];
    if byte >= 120 {
        return with_dictionary(plan, 5 + i32::from(byte % 5), window);
    }
    let kind = Kind {
        codec: Codec::Brotli,
        wrapper: Wrapper::None,
        level: i32::from(byte % 10),
        window,
    };
    let mut encoder = Encoder::new(kind).expect("no compressor");
    let step = |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op);
    body(plan, kind, step, unpack);
}

/// As a response, with the first piece as its dictionary: of one byte, or of up to 124 KiB. The
/// configuration that has it goes away before the first step.
fn with_dictionary(plan: &mut Plan, level: i32, window: u8) {
    let bytes = plan.piece().map_or(Vec::new(), |piece| piece.input);
    let hash = Sha256::digest(&bytes).into();
    let dictionary = Dictionary::prepare(Arc::new(bytes.clone()), hash, usize::MAX);
    if bytes.is_empty() {
        assert!(dictionary.is_err(), "an empty dictionary");
        return;
    }
    let dictionary = dictionary.expect("not prepared").expect("no room");
    let mut encoder = WithDictionary::new(level, window).expect("no compressor");
    encoder.set_dictionary(&dictionary).expect("no dictionary");
    drop(dictionary);
    let step = |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op);
    body(plan, (level, window, bytes.len()), step, |packed| {
        undcb(packed, &bytes).expect("damaged output")
    });
}

/// Compresses a body, and unpacks it after each flush and at its end.
fn body(
    plan: &mut Plan,
    case: impl Debug,
    mut step: impl FnMut(&[u8], &mut [u8], Op) -> Result<Step, CodecError>,
    unpack: impl Fn(&[u8]) -> (Vec<u8>, bool),
) {
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    // Until the client is gone.
    while let Some(piece) = plan.piece() {
        plain.extend_from_slice(&piece.input);
        let op = piece.op;
        piece
            .feed(&mut step, &mut packed)
            .expect("compression failed");
        if op != Op::Run {
            let ended = op == Op::End;
            assert!(
                unpack(&packed) == (plain.clone(), ended),
                "{case:?}, {op:?}"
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

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! As compressor.rs, but with zstd, and with a length that is announced for some of the
//! responses. If that is wrong, the compressor may fail, but not make a wrong body. Some
//! responses have a dictionary, and the next one for the same compressor another one: only
//! the right one may be in the body.

#![no_main]

use codec::dictionary::Dictionary;
use codec::{Codec, Kind, Op, PROLOGUE, Wrapper};
use libfuzzer_sys::fuzz_target;
use plan::Plan;
use zstd_safe::{DCtx, DParameter, DictContentType, InBuffer, OutBuffer, get_error_name};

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

/// 1 KiB, made with `zstd --train`.
const TRAINED: &[u8] = include_bytes!("../../unit/trained.dict");

/// A dictionary, and what a client has of it.
struct Known {
    dictionary: Dictionary,
    bytes: Vec<u8>,
    content: DictContentType,
}

thread_local! {
    /// What a response can have, by the number in its plan. Those of the same kind differ in
    /// every byte, and are of the same size: only their contents tell them apart. One is not
    /// prepared.
    static KNOWN: Vec<Known> = {
        let part = |n: u8| (0..=255).flat_map(|byte: u8| [byte ^ n; 5]).collect::<Vec<u8>>();
        let raw = DictContentType::RawContent;
        [
            (part(0), true, raw, true),
            (part(1), true, raw, true),
            (part(2), true, raw, false),
            (TRAINED.to_vec(), true, raw, true),
            (part(0), false, raw, true),
            (part(1), false, raw, true),
            (TRAINED.to_vec(), false, DictContentType::FullDict, true),
        ]
        .into_iter()
        .zip(1..)
        .map(|((bytes, dcz, content, prepare), hash)| {
            let dictionary = if dcz {
                Dictionary::dcz(bytes.clone(), [hash; 32])
            } else {
                Dictionary::plain(bytes.clone())
            };
            for level in LEVELS.iter().filter(|_| prepare) {
                let made = dictionary.prepare(*level, usize::MAX);
                made.expect("not prepared").expect("no room");
            }
            Known { dictionary, bytes, content }
        })
        .collect()
    };
}

fuzz_target!(|data: &[u8]| {
    let mut plan = Plan(data);
    KNOWN.with(|known| {
        while !plan.0.is_empty() {
            response(&mut plan, known);
        }
    });
    cache::clear();
    assert_eq!(cache::idle(), 0, "clear() left a compressor");
    assert_eq!(cache::memory(), 0, "clear() left memory");
});

fn response(plan: &mut Plan, known: &[Known]) {
    let byte = usize::from(plan.byte());
    let options = plan.byte();
    let known = match usize::from(options >> 1) % (known.len() + 1) {
        0 => None,
        n => Some(&known[n - 1]),
    };
    let dcz = known.is_some_and(|known| known.dictionary.hash().is_some());
    let kind = Kind {
        codec: known.map_or(Codec::Zstd, |_| Codec::ZstdDictionary),
        wrapper: if dcz { Wrapper::Dcz } else { Wrapper::None },
        level: LEVELS[byte % LEVELS.len()],
        window: WINDOWS[byte / LEVELS.len() % WINDOWS.len()],
    };
    let (mut compressor, _) = cache::take(kind, usize::MAX).expect("no compressor");
    if let Some(known) = known {
        let set = compressor.encoder.set_dictionary(&known.dictionary);
        set.expect("no dictionary");
    }
    // As the length of a piece, so that it is right now and then.
    let announced = options & 1 == 1;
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
        let result = piece.feed(
            |input, out, op| compressor.encoder.step(input, out, op),
            &mut packed,
        );
        let right = length.is_none_or(|length| length == plain.len() as u64);
        if let Err(error) = result {
            let too_long = length.is_some_and(|length| length < plain.len() as u64);
            assert!(too_long || (op == Op::End && !right), "{kind:?}: {error:?}");
            break false;
        }
        if op == Op::End {
            // Of a body that comes in one piece, the real length counts.
            assert!(right || alone, "{kind:?}: {length:?} was accepted");
            assert!(unpack(&packed, kind.window, known) == plain, "{kind:?}");
            break true;
        }
        alone = false;
    };
    cache::put(compressor, ended, 64 << 20);
}

/// Unpacks exactly one complete frame, as a client with this window and dictionary.
fn unpack(mut packed: &[u8], window: u8, known: Option<&Known>) -> Vec<u8> {
    let mut decoder = DCtx::create();
    if let Some(known) = known {
        let loaded = decoder.load_dictionary_advanced(&known.bytes, known.content);
        loaded.expect("the client refuses the dictionary");
        if let Some(hash) = known.dictionary.hash() {
            let prologue = packed.split_off(..PROLOGUE).expect("cut off");
            let named = prologue.strip_prefix(b"\x5e\x2a\x4d\x18\x20\0\0\0");
            assert_eq!(named, Some(hash), "the prologue of another dictionary");
        }
    }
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

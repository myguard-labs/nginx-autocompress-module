// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Any bytes as Accept-Encoding lines, one per line of the input, through src/accept.rs, and
//! each line as Available-Dictionary through src/dcz.rs.
//!
//! What a header must give is in ci/unit/tests/accept.rs and dcz.rs. Here two headers that mean the
//! same must give the same, whatever is in them.

#![no_main]

use accept::{HIGHEST, Weights, weights};
use base64::Engine;
use base64::prelude::BASE64_STANDARD;
use dcz::available_dictionary;
use libfuzzer_sys::fuzz_target;

#[path = "../../../src/accept.rs"]
mod accept;
#[path = "../../../src/dcz.rs"]
#[expect(dead_code, reason = "the unit tests go through every kind of request")]
mod dcz;

fuzz_target!(|data: &[u8]| {
    let lines = || data.split(|byte| *byte == b'\n');
    let result = weights(lines());
    let Weights {
        gzip,
        deflate,
        zstd,
        br,
        dcz,
        dcb,
        identity,
    } = result;
    for weight in [gzip, deflate, zstd, br, dcz, dcb, identity] {
        assert!(weight <= HIGHEST, "{result:?}");
    }

    let joined = lines().collect::<Vec<_>>().join(&b',');
    assert_eq!(weights([&joined[..]]), result, "as one line");
    assert_eq!(
        weights([&joined.to_ascii_uppercase()[..]]),
        result,
        "in upper case"
    );
    let mut spaced = Vec::new();
    for byte in &joined {
        match byte {
            b',' | b';' => spaced.extend([b'\t', b' ', *byte, b' ', b'\t']),
            _ => spaced.push(*byte),
        }
    }
    assert_eq!(weights([&spaced[..]]), result, "with white space");

    // The first entry counts, and changes nothing for another coding.
    let first = weights([&b"gzip;q=0.123"[..], &joined]);
    assert_eq!(
        first,
        Weights {
            gzip: 123,
            ..result
        },
        "after another gzip"
    );

    for line in lines() {
        let Some(hash) = available_dictionary([line]) else {
            continue;
        };
        // The way back gives the same text, apart from its end.
        let mut text = [0; 44];
        let written = BASE64_STANDARD.encode_slice(hash, &mut text);
        assert_eq!(written, Ok(44));
        assert_eq!(line[1..43], text[..42], "{line:?}");
        assert!(matches!(line.len(), 45 | 46), "{line:?}");
        assert_eq!(available_dictionary([line, line]), None);
    }
});

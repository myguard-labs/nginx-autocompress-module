// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Any bytes as Accept-Encoding lines, one per line of the input, through src/accept.rs.
//!
//! What a header must give is in ci/unit/tests/accept.rs. Here two headers that mean the
//! same must give the same, whatever is in them.

#![no_main]

use accept::{HIGHEST, Weights, weights};
use libfuzzer_sys::fuzz_target;

#[path = "../../../src/accept.rs"]
mod accept;

fuzz_target!(|data: &[u8]| {
    let lines = || data.split(|byte| *byte == b'\n');
    let result = weights(lines());
    let Weights {
        gzip,
        deflate,
        zstd,
        br,
        identity,
    } = result;
    for weight in [gzip, deflate, zstd, br, identity] {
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
});

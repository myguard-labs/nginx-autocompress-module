// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/dcz.rs. Every test names a change to it that makes the test fail.

#![cfg(test)]

#[path = "../../../src/dcz.rs"]
mod dcz;

use dcz::{Hash, Request, available_dictionary};

/// The header in the examples of RFC 9842, and the SHA-256 in it, which is of "Hello World".
const HEADER: &str = ":pZGm1Av0IEBKARczz7exkNYsZb8LzaMrV7J32a2fFG4=:";
const HASH: Hash = [
    0xa5, 0x91, 0xa6, 0xd4, 0x0b, 0xf4, 0x20, 0x40, 0x4a, 0x01, 0x17, 0x33, 0xcf, 0xb7, 0xb1, 0x90,
    0xd6, 0x2c, 0x65, 0xbf, 0x0b, 0xcd, 0xa3, 0x2b, 0x57, 0xb2, 0x77, 0xd9, 0xad, 0x9f, 0x14, 0x6e,
];

fn parse(header: &str) -> Option<Hash> {
    available_dictionary([header.as_bytes()])
}

/// Fails if optional padding, unused trailing bits, or the full base64 alphabet are refused.
#[test]
fn a_header_has_the_hash_of_one_dictionary() {
    assert_eq!(parse(HEADER), Some(HASH));
    // Without the `=`, and with bits at the end that mean nothing.
    assert_eq!(parse(&HEADER.replace('=', "")), Some(HASH));
    assert_eq!(parse(&HEADER.replace("4=", "5=")), Some(HASH));
    assert_eq!(
        parse(&format!(":{}:", "/".repeat(43))),
        Some([255, 255].repeat(16).try_into().unwrap())
    );
    // All 64 characters, in two headers.
    assert_eq!(
        parse(":ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopq=:"),
        Some([
            0x00, 0x10, 0x83, 0x10, 0x51, 0x87, 0x20, 0x92, 0x8b, 0x30, 0xd3, 0x8f, 0x41, 0x14,
            0x93, 0x51, 0x55, 0x97, 0x61, 0x96, 0x9b, 0x71, 0xd7, 0x9f, 0x82, 0x18, 0xa3, 0x92,
            0x59, 0xa7, 0xa2, 0x9a,
        ])
    );
    let mut rest = [0; 32];
    rest[..16].copy_from_slice(&[
        0xae, 0xcb, 0x6e, 0xbf, 0x0c, 0x72, 0xcf, 0x4d, 0x76, 0xdf, 0x8e, 0x7a, 0xef, 0xcf, 0x7e,
        0xfc,
    ]);
    assert_eq!(
        parse(":rstuvwxyz0123456789+/AAAAAAAAAAAAAAAAAAAAAA=:"),
        Some(rest)
    );
}

/// Fails if the parser takes one of two headers, a hash of another length, the other base64
/// alphabet, or a part of the value.
#[test]
fn anything_else_is_no_dictionary() {
    let line = HEADER.as_bytes();
    assert_eq!(available_dictionary([]), None);
    assert_eq!(available_dictionary([line, line]), None);
    assert_eq!(available_dictionary([line, b""]), None);
    assert_eq!(available_dictionary([b"", line]), None);
    let text = HEADER.trim_matches(':');
    for header in [
        String::new(),
        ":".into(),
        "::".into(),
        ":=:".into(),
        text.into(),
        format!(":{text}"),
        format!("{text}:"),
        format!("::{text}:"),
        format!(":{text}::"),
        format!(" {HEADER}"),
        format!("{HEADER} "),
        format!("{HEADER};a=1"),
        format!("{HEADER}, {HEADER}"),
        format!("\"{text}\""),
        // 31, 33 and 34 bytes, and more.
        format!(":{}==:", &text[..42]),
        format!(":{}A:", &text[..43]),
        format!(":{}AAA==:", &text[..43]),
        format!(":{}:", "A".repeat(4000)),
        format!(":{}==:", &text[..43]),
        HEADER.replace('A', "-"),
        HEADER.replace('A', "_"),
        HEADER.replace('A', " "),
        HEADER.replace('A', "\0"),
        HEADER.replace('A', "="),
        format!(":{}\u{e9}:", &text[..text.len() - 2]),
        // In hexadecimal, and as another type of RFC 8941.
        format!(":{}:", "a5".repeat(32)),
        "?1".into(),
    ] {
        assert_eq!(parse(&header), None, "{header:?}");
    }
}

/// What the zstd module does, `ngx_http_zstd_dcz_decode_digest()` with nginx's
/// `ngx_decode_base64()`.
fn as_the_zstd_module(value: &[u8]) -> Option<Hash> {
    let [b':', text @ .., b':'] = value else {
        return None;
    };
    if text.len() > 44 {
        return None;
    }
    let text = text.split(|byte| *byte == b'=').next()?;
    let (mut bits, mut bytes) = (0u32, Vec::new());
    for (n, byte) in text.iter().enumerate() {
        let digit = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        };
        bits = bits << 6 | u32::from(digit);
        if n % 4 != 0 {
            bytes.push((bits >> (6 - 2 * (n % 4))) as u8);
        }
    }
    if text.len() % 4 == 1 {
        return None;
    }
    bytes.try_into().ok()
}

/// Changes a good header at random. Fails if the parser panics, or if a header that the zstd
/// module takes is refused, or the other way round.
#[test]
fn broken_headers_give_what_the_zstd_module_gives() {
    // Good enough to pick from, and always the same.
    let mut state = 1u64;
    let mut below = |limit: usize| {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state as usize % limit
    };
    let (mut taken, mut refused) = (0, 0);
    for _ in 0..200_000 {
        let mut header = HEADER.as_bytes().to_vec();
        for _ in 0..below(4) {
            let at = below(header.len());
            let byte = match below(4) {
                0 => below(256) as u8,
                _ => b":=AZaz09+/-_ "[below(13)],
            };
            match below(5) {
                0 => header.insert(at, byte),
                1 if header.len() > 1 => drop(header.remove(at)),
                2 => header.truncate(at + 1),
                _ => header[at] = byte,
            }
        }
        let hash = available_dictionary([&header[..]]);
        assert_eq!(hash, as_the_zstd_module(&header), "{header:?}");
        match hash {
            Some(_) => taken += 1,
            None => refused += 1,
        }
    }
    assert!(taken > 50_000 && refused > 50_000, "{taken}, {refused}");
}

/// Goes through all combinations. Fails if one of the conditions is dropped or turned round,
/// or if a Sec-Fetch-Site other than the two is let through.
#[test]
fn a_dictionary_is_for_a_secure_main_request_of_the_same_origin() {
    let good: [&[&str]; 4] = [&[], &["same-origin"], &["none"], &["Same-Origin"]];
    let bad: [&[&str]; 9] = [
        &["same-site"],
        &["cross-site"],
        &[""],
        &["same-origin "],
        &["same-origin, none"],
        &["none;"],
        &["same-origin", "same-origin"],
        &["none", "cross-site"],
        &["cross-site", "none"],
    ];
    let sites = good.map(|site| (site, true)).into_iter();
    for (site, good) in sites.chain(bad.map(|site| (site, false))) {
        for bits in 0..8 {
            let [main, tls, assume_tls] = [1, 2, 4].map(|bit| bits & bit != 0);
            let request = Request {
                main,
                tls,
                assume_tls,
            };
            for weight in [0, 1, 1000] {
                let ask = |available: &[&str]| {
                    request.dictionary(
                        weight,
                        available.iter().map(|line| line.as_bytes()),
                        site.iter().map(|line| line.as_bytes()),
                    )
                };
                let allowed = main && (tls || assume_tls) && good && weight != 0;
                let expected = allowed.then_some(HASH);
                assert_eq!(ask(&[HEADER]), expected, "{request:?}, {site:?}, {weight}");
                assert_eq!(ask(&[]), None);
                assert_eq!(ask(&[HEADER, HEADER]), None);
                assert_eq!(ask(&["x"]), None);
            }
        }
    }
}

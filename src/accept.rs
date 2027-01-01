// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Which codings a client accepts, and which it prefers: the Accept-Encoding header of
//! RFC 9110, section 12.5.3.
//!
//! This does not decide what the client gets. It knows nothing of nginx, so the unit tests
//! and the fuzzer can use it. It takes one pass over the header and allocates nothing.
//!
//! Automatic selection, legacy Brotli/zstd selection and ready-made files use it.
//! For legacy `gzip on`, nginx uses its own rule.

/// The weight of a coding without `q=`, and the highest there is.
pub const HIGHEST: u16 = 1000;
/// The lowest weight that still accepts a coding: `q=0.001`.
pub const LOWEST: u16 = 1;

/// The client's weight for each coding, in thousandths: 0 to `HIGHEST`. It does not accept
/// a coding with weight 0.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Weights {
    pub gzip: u16,
    pub deflate: u16,
    pub zstd: u16,
    pub br: u16,
    /// zstd with a dictionary that the client has (RFC 9842). `*` does not mean this one:
    /// only a client that names it can unpack it.
    pub dcz: u16,
    /// Brotli with such a dictionary. `*` does not mean this one either.
    pub dcb: u16,
    /// The plain body. A client that does not mention it accepts it, but has not asked for
    /// it. That is `LOWEST` here, so that no accepted coding weighs less.
    pub identity: u16,
}

/// Reads the values of all Accept-Encoding lines of a request, which count as one list.
///
/// Of a coding that is named twice, the first entry counts; `x-gzip` is another name for
/// `gzip`. `*` is for every coding without an entry, except dcz and dcb. An entry with anything but
/// a valid weight after its name has weight 0.
///
/// Without a header the client accepts no coding here, as in nginx. RFC 9110 allows any
/// coding then, but such clients often cannot decode one.
pub fn weights<'a>(lines: impl IntoIterator<Item = &'a [u8]>) -> Weights {
    let (mut gzip, mut deflate, mut zstd, mut br) = (None, None, None, None);
    let (mut dcz, mut dcb, mut identity, mut others) = (None, None, None, None);
    let entries = lines
        .into_iter()
        .flat_map(|line| line.split(|byte| *byte == b','));
    for entry in entries {
        let mut parts = entry.splitn(2, |byte| *byte == b';');
        let name = trim(parts.next().unwrap_or_default());
        let is = |coding: &str| name.eq_ignore_ascii_case(coding.as_bytes());
        let coding = if is("gzip") || is("x-gzip") {
            &mut gzip
        } else if is("deflate") {
            &mut deflate
        } else if is("br") {
            &mut br
        } else if is("zstd") {
            &mut zstd
        } else if is("dcz") {
            &mut dcz
        } else if is("dcb") {
            &mut dcb
        } else if is("identity") {
            &mut identity
        } else if is("*") {
            &mut others
        } else {
            continue;
        };
        coding.get_or_insert_with(|| parts.next().map_or(HIGHEST, weight));
    }
    let weight_of = |coding: Option<u16>| coding.or(others).unwrap_or(0);
    Weights {
        gzip: weight_of(gzip),
        deflate: weight_of(deflate),
        zstd: weight_of(zstd),
        br: weight_of(br),
        dcz: dcz.unwrap_or(0),
        dcb: dcb.unwrap_or(0),
        identity: identity.or(others).unwrap_or(LOWEST),
    }
}

/// The weight in what follows the `;` of an entry: `q=` and 0 to 1 with at most three
/// decimals. 0 for anything else.
fn weight(text: &[u8]) -> u16 {
    let [b'q' | b'Q', b'=', whole @ (b'0' | b'1'), rest @ ..] = trim(text) else {
        return 0;
    };
    let decimals = match rest {
        [] => rest,
        [b'.', decimals @ ..] if decimals.len() <= 3 => decimals,
        _ => return 0,
    };
    let mut weight = u16::from(whole - b'0');
    for place in 0..3 {
        let digit = decimals.get(place).unwrap_or(&b'0');
        if !digit.is_ascii_digit() {
            return 0;
        }
        weight = weight * 10 + u16::from(digit - b'0');
    }
    if weight > HIGHEST { 0 } else { weight }
}

/// Without the spaces and tabs at both ends, the only white space that the RFC allows.
fn trim(mut text: &[u8]) -> &[u8] {
    while let [b' ' | b'\t', rest @ ..] | [rest @ .., b' ' | b'\t'] = text {
        text = rest;
    }
    text
}

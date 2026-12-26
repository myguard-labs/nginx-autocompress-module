// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Which dictionary a request asks for, if it may have a body compressed with one: `dcz` of
//! RFC 9842. The rules are those of the zstd module that this one replaces.
//!
//! This knows nothing of nginx and of the dictionaries that there are, so the unit tests and
//! the fuzzer can use it. It allocates nothing.

use base64::Engine;
use base64::alphabet::STANDARD;
use base64::engine::{DecodePaddingMode, GeneralPurpose, GeneralPurposeConfig};

/// The SHA-256 of a dictionary, which is its name in HTTP.
pub type Hash = [u8; 32];

/// The `=` at the end can be missing, and the last character can have bits that mean
/// nothing: RFC 8941, section 4.2.7, wants neither refused.
const BASE64: GeneralPurpose = GeneralPurpose::new(
    &STANDARD,
    GeneralPurposeConfig::new()
        .with_decode_padding_mode(DecodePaddingMode::Indifferent)
        .with_decode_allow_trailing_bits(true),
);

/// What a request is, apart from its headers.
#[derive(Clone, Copy, Debug)]
pub struct Request {
    /// Not a subrequest.
    pub main: bool,
    /// The connection to nginx has TLS.
    pub tls: bool,
    /// The configuration says that the client has TLS, up to a proxy before nginx. No header
    /// can say so: a client could send it too.
    pub assume_tls: bool,
}

impl Request {
    /// The dictionary that the client has, if the body may be compressed with it.
    ///
    /// `weight` is the one of dcz in Accept-Encoding. The others are the values of all
    /// Available-Dictionary and Sec-Fetch-Site headers.
    pub fn dictionary<'a>(
        self,
        weight: u16,
        available: impl IntoIterator<Item = &'a [u8]>,
        site: impl IntoIterator<Item = &'a [u8]>,
    ) -> Option<Hash> {
        // The weight first: it is 0 for almost every request.
        if weight == 0 || !self.main || !(self.tls || self.assume_tls) || !same_origin(site) {
            return None;
        }
        available_dictionary(available)
    }
}

/// Whether the page that asks may see how well the body compresses with the dictionary: RFC
/// 9842, section 8.3. A browser always sends the header. Without it this is another client,
/// which has no pages to protect from each other.
fn same_origin<'a>(lines: impl IntoIterator<Item = &'a [u8]>) -> bool {
    let mut lines = lines.into_iter();
    let Some(site) = lines.next() else {
        return true;
    };
    let is = |value: &str| site.eq_ignore_ascii_case(value.as_bytes());
    lines.next().is_none() && (is("same-origin") || is("none"))
}

/// The hash in the values of all Available-Dictionary headers: a byte sequence of RFC 8941,
/// which is base64 between colons. None if it is anything else than 32 bytes, or if there
/// are two headers.
pub fn available_dictionary<'a>(lines: impl IntoIterator<Item = &'a [u8]>) -> Option<Hash> {
    let mut lines = lines.into_iter();
    let line = lines.next()?;
    if lines.next().is_some() {
        return None;
    }
    let text = line.strip_prefix(b":")?.strip_suffix(b":")?;
    // The decoder wants room for whole groups, and refuses a text that needs more.
    let mut bytes = [0; 33];
    let length = BASE64.decode_slice(text, &mut bytes).ok()?;
    bytes[..length].try_into().ok()
}

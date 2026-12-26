// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The types that `autocompress on` compresses without being told: those of text and of
//! data like it. Never images other than SVG, sound, video, archives or WOFF2, which are
//! compressed already: that takes CPU time, and at best saves nothing.
//!
//! This knows nothing of nginx, so the unit tests can use it. nginx's own lists would need
//! a hash for each location, and cannot say "ends in +json".

/// Whether a body of this type gets smaller. `text` is a Content-Type without parameters,
/// in any case.
pub fn compresses_well(text: &[u8]) -> bool {
    let Some(slash) = text.iter().position(|byte| *byte == b'/') else {
        return false;
    };
    let (kind, name) = (&text[..slash], &text[slash + 1..]);
    if kind.eq_ignore_ascii_case(b"image") {
        return name.eq_ignore_ascii_case(b"svg+xml");
    }
    if kind.eq_ignore_ascii_case(b"audio") || kind.eq_ignore_ascii_case(b"video") {
        return false;
    }
    let names: &[&str] = if kind.eq_ignore_ascii_case(b"text") {
        TEXT
    } else if kind.eq_ignore_ascii_case(b"application") {
        APPLICATION
    } else if kind.eq_ignore_ascii_case(b"font") {
        FONT
    } else {
        &[]
    };
    let is = |known: &&str| name.eq_ignore_ascii_case(known.as_bytes());
    names.iter().any(is) || ends_in(name, b"+json") || ends_in(name, b"+xml")
}

fn ends_in(name: &[u8], suffix: &[u8]) -> bool {
    let start = name.len().checked_sub(suffix.len());
    start.is_some_and(|start| name[start..].eq_ignore_ascii_case(suffix))
}

/// Not `event-stream`: each of its responses would hold a compressor for as long as the
/// client stays, and use up the memory for the others.
const TEXT: &[&str] = &[
    "html",
    "css",
    "javascript",
    "plain",
    "xml",
    "csv",
    "markdown",
    "calendar",
    "vcard",
    "vtt",
    "yaml",
    "x-component",
    "cache-manifest",
    "x-cross-domain-policy",
];

const APPLICATION: &[&str] = &[
    "javascript",
    "json",
    "xml",
    "wasm",
    "x-javascript",
    "x-ndjson",
    "yaml",
    "graphql",
    "rtf",
    "vnd.ms-fontobject",
    "x-font-ttf",
    "x-font-opentype",
    "x-font-truetype",
];

/// Without `woff` and `woff2`.
const FONT: &[&str] = &["ttf", "otf", "sfnt", "collection"];

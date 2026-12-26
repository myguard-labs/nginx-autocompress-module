// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/types.rs. Every test names a change there that makes it fail.

#![cfg(test)]

#[path = "../../../src/types.rs"]
mod types;

use types::compresses_well;

/// Fails if a common type of text is missing, or if the case matters.
#[test]
fn text_and_data_like_it() {
    for text in [
        "text/html",
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "application/json",
        "application/ld+json",
        "application/manifest+json",
        "text/xml",
        "application/xml",
        "application/rss+xml",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/plain",
        "text/csv",
        "application/wasm",
        "font/ttf",
        "font/otf",
        "application/vnd.ms-fontobject",
        "Text/HTML",
        "IMAGE/SVG+XML",
        "Application/Problem+JSON",
    ] {
        assert!(compresses_well(text.as_bytes()), "{text}");
    }
}

/// Fails if a type that is compressed already gets in, or if a part of a name is enough.
#[test]
fn nothing_that_is_compressed_already() {
    for text in [
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/avif",
        "image/gif",
        "image/x-icon",
        "image/vnd.example+xml",
        "video/mp4",
        "VIDEO/vnd.example+XML",
        "audio/mpeg",
        "audio/vnd.example+json",
        "font/woff",
        "font/woff2",
        "application/zip",
        "application/gzip",
        "application/zstd",
        "application/pdf",
        "application/octet-stream",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        // It would hold a compressor for hours.
        "text/event-stream",
        "text/htmlx",
        "text/htm",
        "xtext/html",
        "text",
        "text/",
        "/html",
        "html",
        "+json",
        "",
        "text/html; charset=utf-8",
    ] {
        assert!(!compresses_well(text.as_bytes()), "{text}");
    }
}

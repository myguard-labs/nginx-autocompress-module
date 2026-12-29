// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/hint.rs. Every test names a change there that makes it fail.

#![cfg(test)]

#[path = "../../../src/hint.rs"]
mod hint;

use hint::{Hint, Reader, is_name};

/// The hint of a response with these headers, each with its value and whether it is trusted.
fn read(headers: &[(&str, bool)]) -> Hint {
    let mut reader = Reader::default();
    for (value, trusted) in headers {
        reader.add(value.as_bytes(), *trusted);
    }
    reader.hint()
}

/// Fails if the two values are swapped, or if the letter case counts.
#[test]
fn both_values() {
    for value in ["low-latency", "Low-Latency", "LOW-LATENCY"] {
        assert_eq!(read(&[(value, true)]), Hint::LowLatency, "{value}");
    }
    for value in ["bypass", "Bypass", "BYPASS"] {
        assert_eq!(read(&[(value, true)]), Hint::Bypass, "{value}");
    }
}

/// Fails if parse() looks only at the start or the end of the value, trims it, or reads a list.
#[test]
fn malformed() {
    for value in [
        "",
        " ",
        "low",
        "low_latency",
        "low-latency;q=1",
        "low-latency, bypass",
        "bypass,",
        "bypass ",
        " bypass",
        "\"bypass\"",
        "bypass\0",
        "bypassed",
        "no-bypass",
        "on",
        "1",
    ] {
        assert_eq!(read(&[(value, true)]), Hint::None, "{value:?}");
    }
    assert_eq!(read(&[]), Hint::None);
}

/// Fails if add() takes the first or the last of more than one header, or if a third one
/// counts after two that did not.
#[test]
fn only_one_header_counts() {
    for headers in [
        &["bypass", "bypass"][..],
        &["low-latency", "low-latency"],
        &["low-latency", "bypass"],
        &["bypass", "low-latency"],
        &["other", "bypass"],
        &["bypass", "other"],
        &["", "bypass"],
        &["bypass", "bypass", "bypass"],
        &["bypass", "other", "low-latency"],
    ] {
        let headers: Vec<_> = headers.iter().map(|value| (*value, true)).collect();
        assert_eq!(read(&headers), Hint::None, "{headers:?}");
    }
}

/// Fails if add() does not look at `trusted`, or if it skips the headers that are not.
#[test]
fn only_the_upstream_counts() {
    for headers in [
        &[("bypass", false)][..],
        &[("low-latency", false)],
        &[("bypass", false), ("bypass", true)],
        &[("bypass", true), ("bypass", false)],
    ] {
        assert_eq!(read(headers), Hint::None, "{headers:?}");
    }
}

/// Fails if is_name() is about the letter case, or takes a longer or a shorter name.
#[test]
fn the_name() {
    for name in ["X-Autocompress-Hint", "x-autocompress-hint"] {
        assert!(is_name(name.as_bytes()), "{name}");
    }
    for name in [
        "",
        "X-Autocompress",
        "X-Autocompress-Hints",
        "X-Autocompress_Hint",
        "-Autocompress-Hint",
        "X-Accel-Buffering",
    ] {
        assert!(!is_name(name.as_bytes()), "{name}");
    }
}

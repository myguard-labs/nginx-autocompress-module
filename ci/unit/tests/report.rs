// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/report/json.rs. Every test names a change that makes it fail.

#![cfg(test)]

#[path = "../../../src/report/json.rs"]
mod json;

fn string(bytes: &[u8]) -> String {
    let mut out = "before ".to_owned();
    json::string(&mut out, bytes);
    out.strip_prefix("before ")
        .expect("it only adds")
        .to_owned()
}

/// Fails if a quote or a backslash is written as it is.
#[test]
fn what_ends_a_string_is_escaped() {
    assert_eq!(string(b""), r#""""#);
    assert_eq!(string(br"\.php$"), r#""\\.php$""#);
    assert_eq!(string(br#"a","b":"\"#), r#""a\",\"b\":\"\\""#);
}

/// Fails if only the characters below a space are escaped, or a newline is not.
#[test]
fn control_characters_are_escaped() {
    assert_eq!(string(b"a\nb\0\x1b[1m"), r#""a\u000ab\u0000\u001b[1m""#);
    assert_eq!(string("\x7f\u{9b}".as_bytes()), r#""\u007f\u009b""#);
}

/// Fails if bytes that are not UTF-8 are left out or written as they are, or if letters
/// outside ASCII are escaped.
#[test]
fn it_is_utf8() {
    assert_eq!(string("\u{e9}t\u{e9}".as_bytes()), "\"\u{e9}t\u{e9}\"");
    assert_eq!(string(b"/\xe9/"), "\"/\u{fffd}/\"");
}

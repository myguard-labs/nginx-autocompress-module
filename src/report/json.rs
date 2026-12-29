// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Strings for JSON.
//!
//! This knows nothing of nginx, so the unit tests can use it.

use core::fmt::Write;

/// Adds these bytes as a string. What is not UTF-8 becomes U+FFFD, which every reader of JSON
/// takes.
pub fn string(out: &mut String, bytes: &[u8]) {
    out.push('"');
    for c in String::from_utf8_lossy(bytes).chars() {
        match c {
            '"' | '\\' => {
                out.push('\\');
                out.push(c);
            }
            // Also those that JSON allows, so that a terminal does nothing with them.
            _ if c.is_control() => {
                write!(out, "\\u{:04x}", u32::from(c)).expect("a String takes all");
            }
            _ => out.push(c),
        }
    }
    out.push('"');
}

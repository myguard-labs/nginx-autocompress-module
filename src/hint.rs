// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What the upstream of a location asks for one response, with `autocompress_upstream_hint`.
//!
//! This only reads the header. It knows nothing of nginx, so the unit tests can use it.
//! src/filter.rs takes the header out of the response and knows where it came from.

/// The header.
const NAME: &[u8] = b"X-Autocompress-Hint";

/// What a response asks for. It can only make the compression cheaper or leave it out.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
#[repr(u8)]
pub enum Hint {
    /// Nothing, or nothing that counts: the configuration decides.
    #[default]
    None,
    /// The cheapest level, and what there is of the body goes out at once.
    LowLatency,
    /// The plain body.
    Bypass,
}

/// Whether this is the header.
pub fn is_name(name: &[u8]) -> bool {
    // Most names have another length.
    name.len() == NAME.len() && name.eq_ignore_ascii_case(NAME)
}

/// Reads all headers of that name in one response.
#[derive(Default)]
pub struct Reader {
    seen: bool,
    hint: Hint,
}

impl Reader {
    /// Adds the next one. `trusted` is whether the upstream of the location has sent it.
    pub fn add(&mut self, value: &[u8], trusted: bool) {
        self.hint = if self.seen || !trusted {
            // Two headers contradict each other or are a mistake, even with the same value.
            Hint::None
        } else {
            parse(value)
        };
        self.seen = true;
    }

    /// What they ask for together.
    pub fn hint(self) -> Hint {
        self.hint
    }
}

fn parse(value: &[u8]) -> Hint {
    if value.eq_ignore_ascii_case(b"low-latency") {
        Hint::LowLatency
    } else if value.eq_ignore_ascii_case(b"bypass") {
        Hint::Bypass
    } else {
        Hint::None
    }
}

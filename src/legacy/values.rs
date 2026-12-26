// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What the directives of the Brotli module and of the zstd module mean: their limits, how
//! a block takes them over from the one around it, and which `off` counts.
//!
//! This knows nothing of nginx, so the unit tests can use it.

use core::ffi::CStr;
use core::fmt;
use core::ops::RangeInclusive;

/// The limits of libzstd, which the zstd module asks it for. The unit tests compare them.
pub const ZSTD_LEVELS: RangeInclusive<isize> = -131_072..=22;
/// What level 0 means.
pub const ZSTD_LEVEL: i32 = 3;
pub const ZSTD_WINDOWS: RangeInclusive<isize> = 10..=if usize::BITS == 32 { 30 } else { 31 };
pub const ZSTD_BLOCKS: RangeInclusive<isize> = 1340..=1 << 17;
/// `ZSTD_CStreamOutSize()`, the size of its two buffers if there is no directive.
pub const ZSTD_BUFFER: usize = 131_591;

/// Where the value of a directive comes from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Origin {
    /// There is no directive, here or in a block around this one.
    Default,
    /// The directive is in a block around this one.
    Above,
    /// The directive is in this very block.
    Here,
}

/// The value of a directive in a block.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Set<T> {
    pub value: T,
    pub origin: Origin,
}

impl<T: Copy> Set<T> {
    pub const fn default(value: T) -> Self {
        Self {
            value,
            origin: Origin::Default,
        }
    }

    /// What holds in a block inside the one of `self`, which has the directive if `here` is
    /// something.
    pub fn inside(self, here: Option<T>) -> Self {
        match (here, self.origin) {
            (Some(value), _) => Self {
                value,
                origin: Origin::Here,
            },
            (None, Origin::Default) => self,
            (None, Origin::Above | Origin::Here) => Self {
                origin: Origin::Above,
                ..self
            },
        }
    }

    /// The same for a value that is made of this one.
    pub fn map<U>(self, change: impl FnOnce(T) -> U) -> Set<U> {
        Set {
            value: change(self.value),
            origin: self.origin,
        }
    }

    /// The value if there is a directive, in this block or in one around it.
    pub fn given(self) -> Option<T> {
        (self.origin != Origin::Default).then_some(self.value)
    }

    /// The value if the directive is in this very block.
    pub fn here(self) -> Option<T> {
        (self.origin == Origin::Here).then_some(self.value)
    }
}

/// The value, and where it comes from.
impl<T: fmt::Display> fmt::Display for Set<T> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let origin = match self.origin {
            Origin::Default => "default",
            Origin::Above => "above",
            Origin::Here => "here",
        };
        write!(f, "{} {origin}", self.value)
    }
}

/// Whether an `off` takes a coding out of `autocompress on` in a block: for `gzip off` all
/// codings, for `brotli off` and `zstd off` their own. The nearest block that says anything
/// decides. If one block has both, `autocompress` does.
///
/// `above` is the answer for the block around this one, false for the http block;
/// `autocompress` and `coding` are what the two directives in this very block say.
pub fn taken_out(above: bool, autocompress: Option<bool>, coding: Option<bool>) -> bool {
    match (autocompress, coding) {
        (Some(_), _) => false,
        (None, Some(on)) => !on,
        (None, None) => above,
    }
}

/// The levels and the windows of our zstd compressor, and so of what a browser takes: RFC 9659
/// forbids a window of more than 8 MiB in HTTP, and the levels above 19 are for larger ones.
/// Those below -7 only make the output larger.
const POSSIBLE_LEVELS: RangeInclusive<i32> = -7..=19;
const LARGEST_WINDOW: u8 = 23;

/// What our compressor makes of `zstd_comp_level` and `zstd_window_log`: the nearest level and
/// window, for a body of any length. A window of 0 is that of the level.
pub fn possible(level: i32, window: u8) -> (i8, u8) {
    let level = level.clamp(*POSSIBLE_LEVELS.start(), *POSSIBLE_LEVELS.end());
    let window = match (window, level) {
        // What libzstd takes for a body of which it does not know the length.
        (0, ..=1) => 19,
        (0, 2) => 20,
        (0, 3..=8) => 21,
        (0, 9..=16) => 22,
        (0, _) => LARGEST_WINDOW,
        _ => window.min(LARGEST_WINDOW),
    };
    (level as i8, window)
}

/// The directives that only tune, which `autocompress on` does by itself.
const TUNING: [&str; 14] = [
    "gzip_comp_level",
    "gzip_window",
    "gzip_buffers",
    "gzip_no_buffer",
    "brotli_comp_level",
    "brotli_window",
    "brotli_buffers",
    "zstd_comp_level",
    "zstd_window_log",
    "zstd_long",
    "zstd_buffers",
    "zstd_buffers_unsafe",
    "zstd_target_cblock_size",
    "zstd_max_cctx_memory",
];

/// Some of the directives in `TUNING`, one bit for each.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Tuning(u16);

impl Tuning {
    pub const NONE: Self = Self(0);

    /// Those for which `written` is true.
    pub fn from_fn(mut written: impl FnMut(&str) -> bool) -> Self {
        let bits = TUNING.iter().enumerate();
        Self(bits.fold(0, |all, (place, name)| {
            all | u16::from(written(name)) << place
        }))
    }

    /// Those of both.
    pub fn and(self, other: Self) -> Self {
        Self(self.0 | other.0)
    }
}

/// The names, with commas.
impl fmt::Display for Tuning {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let mut comma = "";
        for (place, name) in TUNING.iter().enumerate() {
            if self.0 & 1 << place != 0 {
                write!(f, "{comma}{name}")?;
                comma = ", ";
            }
        }
        Ok(())
    }
}

/// The number in `zstd_comp_level`, which can be negative. None if it is not a number.
pub fn number(text: &[u8]) -> Option<isize> {
    let digits = text.strip_prefix(b"-").unwrap_or(text);
    if !digits.iter().all(u8::is_ascii_digit) {
        // Rust would also take "+1".
        return None;
    }
    core::str::from_utf8(text).ok()?.parse().ok()
}

/// What to say about `zstd_buffers`, of which every response can take all.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Buffers {
    Fine,
    /// More than 8 MiB: a warning.
    Large(usize),
    /// More than 256 MiB, which needs `zstd_buffers_unsafe on`.
    Excessive(usize),
    /// More than there are addresses.
    Impossible,
}

impl Buffers {
    pub fn new(number: usize, size: usize) -> Self {
        match number.checked_mul(size) {
            None => Self::Impossible,
            Some(total) if total > 256 << 20 => Self::Excessive(total),
            Some(total) if total > 8 << 20 => Self::Large(total),
            Some(_) => Self::Fine,
        }
    }
}

/// Whether `zstd_bypass_vary` can have this value: the name of one header, RFC 9110, section
/// 5.1. The error completes the sentence "directive ...".
pub fn header_name(name: &[u8]) -> Result<(), &'static CStr> {
    match name {
        b"" => return Err(c"empty value"),
        b"*" => return Err(c"invalid value: bare wildcard '*' disables shared caching"),
        _ => {}
    }
    for byte in name {
        match byte {
            b',' | b';' => return Err(c"invalid value: comma or semicolon (not a token)"),
            b'"' => return Err(c"invalid value: quoted string (not a token)"),
            byte if byte.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(byte) => {}
            _ => return Err(c"invalid value: not a valid field-name token (RFC 9110)"),
        }
    }
    Ok(())
}

/// The request-header bindings in the native variable registries of the pinned nginx
/// and Angie versions. The module requires nginx's gzip support, which registers http_via.
const NATIVE_HEADER_VARIABLES: &[(&[u8], &[u8])] = &[
    (b"http_host", b"host"),
    (b"http_user_agent", b"user-agent"),
    (b"http_referer", b"referer"),
    (b"http_via", b"via"),
    (b"http_cookie", b"cookie"),
    (b"content_type", b"content-type"),
];

/// Whether a directly named request header is missing from the configured Vary field.
/// nginx normalizes dashes to underscores in generic header variables. If literal underscores
/// are accepted too, one field name cannot cover both spellings. Dedicated variables read only
/// the canonical header. Map results are opaque.
pub fn has_uncovered_header(
    condition: &[u8],
    vary: &[u8],
    underscore_aliases: bool,
    dedicated_xff: bool,
    custom: impl Fn(&[u8], usize) -> bool,
) -> bool {
    condition.split(|byte| *byte == b'$').skip(1).any(|name| {
        let name = name.strip_prefix(b"{").unwrap_or(name);
        let length = name
            .iter()
            .take_while(|byte| byte.is_ascii_alphanumeric() || **byte == b'_')
            .count();
        let name = &name[..length];
        if dedicated_xff && name.eq_ignore_ascii_case(b"http_x_forwarded_for") {
            return !vary.eq_ignore_ascii_case(b"x-forwarded-for");
        }
        if let Some((_, header)) = NATIVE_HEADER_VARIABLES
            .iter()
            .find(|(variable, _)| name.eq_ignore_ascii_case(variable))
        {
            return !vary.eq_ignore_ascii_case(header);
        }
        if name.len() > 5 && name[..5].eq_ignore_ascii_case(b"http_") && !custom(name, 5) {
            let header = &name[5..];
            (underscore_aliases && header.contains(&b'_'))
                || !header
                    .iter()
                    .map(|&byte| {
                        if byte == b'_' {
                            b'-'
                        } else {
                            byte.to_ascii_lowercase()
                        }
                    })
                    .eq(vary.iter().map(u8::to_ascii_lowercase))
        } else {
            name.len() > 7
                && name[..7].eq_ignore_ascii_case(b"cookie_")
                && !custom(name, 7)
                && !vary.eq_ignore_ascii_case(b"cookie")
        }
    })
}

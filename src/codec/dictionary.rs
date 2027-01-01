// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The dictionaries that zstd compresses with, and what libzstd makes of them beforehand.
//!
//! Compressing with a dictionary starts with a table of what is in it. For 8 MiB that takes
//! 2 to 9 ms at levels 3 to 6 and over a second at level 15, so it is done once, when nginx
//! reads its configuration. The worker processes only read the result, so they share the
//! memory of the master process.
//!
//! In KiB, apart from the dictionary itself (libzstd 1.6.0):
//!
//! | Dictionary | Level 1 | 3 | 5, 6 | 9 | 12 | 15 | 19 |
//! | --- | --- | --- | --- | --- | --- | --- | --- |
//! | 16 KiB | 46 | 398 | 334 | 334 | 526 | 526 | 526 |
//! | 110 KiB | 46 | 398 | 654 | 654 | 1550 | 1550 | 1550 |
//! | 1 MiB | 78 | 782 | 2574 | 10254 | 20494 | 32782 | 32782 |
//! | 8 MiB | 78 | 782 | 2574 | 10254 | 40974 | 65550 | 81934 |

#[cfg(feature = "brotli")]
use std::cell::OnceCell;
use std::cell::RefCell;
use std::ops::Deref;
use std::sync::Arc;

use zstd_safe::zstd_sys::ZSTD_estimateCDictSize;
use zstd_safe::{CCtx, CDict};

#[cfg(feature = "brotli")]
use super::brotli_dictionary;
use super::zstd::{error, memory};
use super::{CodecError, PROLOGUE, Wrapper};

/// How a dcz body starts, before the hash of the dictionary (RFC 9842, section 5): a frame
/// that a decoder of zstd skips, with 32 bytes in it.
const MAGIC: [u8; 8] = [0x5e, 0x2a, 0x4d, 0x18, 32, 0, 0, 0];
const _: () = assert!(PROLOGUE == MAGIC.len() + 32);

/// How a dictionary starts that `zstd --train` made.
const TRAINED: [u8; 4] = [0x37, 0xa4, 0x30, 0xec];

/// The windows for dcz, as powers of two: from libzstd's least to the 8 MiB that every client
/// has to allow.
const WINDOWS: (u8, u8) = (10, 23);
/// What a body of unknown length counts for.
const UNKNOWN_LENGTH: u64 = 1 << 20;

pub struct Dictionary {
    bytes: Arc<Vec<u8>>,
    /// The start of a dcz body with this dictionary. None if it is for a plain zstd body,
    /// which only a client of the site itself can unpack.
    prologue: Option<[u8; PROLOGUE]>,
    /// For each level that was asked for.
    prepared: RefCell<Vec<(i32, CDict<'static>)>>,
    /// What Brotli makes of the same bytes, for the coding dcb: one for all levels.
    #[cfg(feature = "brotli")]
    brotli: OnceCell<brotli_dictionary::Dictionary>,
}

/// A dictionary for dcz without its first bytes.
struct Tail(Arc<Vec<u8>>, usize);

impl Deref for Tail {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        &self.0[self.1..]
    }
}

impl Dictionary {
    /// For dcz. A client knows it by this SHA-256.
    pub fn dcz(bytes: Vec<u8>, hash: [u8; 32]) -> Self {
        let mut prologue = [0; PROLOGUE];
        prologue[..MAGIC.len()].copy_from_slice(&MAGIC);
        prologue[MAGIC.len()..].copy_from_slice(&hash);
        Self::new(bytes, Some(prologue))
    }

    /// For a plain zstd body.
    pub fn plain(bytes: Vec<u8>) -> Self {
        Self::new(bytes, None)
    }

    fn new(bytes: Vec<u8>, prologue: Option<[u8; PROLOGUE]>) -> Self {
        Self {
            bytes: Arc::new(bytes),
            prologue,
            prepared: RefCell::default(),
            #[cfg(feature = "brotli")]
            brotli: OnceCell::new(),
        }
    }

    /// The SHA-256, for dcz.
    pub fn hash(&self) -> Option<&[u8]> {
        self.prologue
            .as_ref()
            .map(|prologue| &prologue[MAGIC.len()..])
    }

    /// What goes around a body with this dictionary.
    pub fn wrapper(&self) -> Wrapper {
        match self.prologue {
            Some(_) => Wrapper::Dcz,
            None => Wrapper::None,
        }
    }

    /// The start of a dcz body. None if the dictionary is not for dcz.
    pub(super) fn prologue(&self) -> Option<&[u8; PROLOGUE]> {
        self.prologue.as_ref()
    }

    /// Has the next frame use it, and no other. The context keeps what it needs of it, also
    /// if this is dropped.
    pub(super) fn attach(&self, context: &mut CCtx<'static>, level: i32) -> Result<(), CodecError> {
        let prepared = self.prepared.borrow();
        let attached = match prepared.iter().find(|(other, _)| *other == level) {
            Some((_, made)) => context.ref_cdict(made),
            // libzstd takes these bytes as they are.
            None if self.prologue.is_some() => context.set_prefix(self.bytes.clone()),
            None => return Err(CodecError("zstd: the dictionary is not prepared")),
        };
        attached.map(drop).map_err(error)
    }

    /// Prepares it for responses of this level, and gives the memory that this took. None if
    /// that would be more than `room`. `Dictionary::size()` counts it too.
    ///
    /// dcz works without it, but then every response pays for it.
    pub fn prepare(&self, level: i32, room: usize) -> Result<Option<usize>, CodecError> {
        if self.is_prepared(level) {
            return Ok(Some(0));
        }
        // SAFETY: it only calculates with these two numbers.
        let estimate = unsafe { ZSTD_estimateCDictSize(self.bytes.len(), level) };
        // That has a copy of the dictionary in it, which is not made here.
        if estimate.saturating_sub(self.bytes.len()) > room {
            return Ok(None);
        }
        // For dcz the client takes all bytes as they are. libzstd would take what
        // `zstd --train` made for something else, but not without its first byte. A frame
        // counts back from the end of the dictionary, so the client does not notice.
        let skipped = self.prologue.is_some() && self.bytes.starts_with(&TRAINED);
        let bytes = Tail(self.bytes.clone(), skipped.into());
        let made = CDict::try_create_by_reference_owned(bytes, level).ok_or(CodecError(
            "libzstd refuses the dictionary: its header is damaged, or there is no memory",
        ))?;
        let size = made.sizeof();
        self.prepared.borrow_mut().push((level, made));
        Ok(Some(size))
    }

    /// Prepares it for dcb too, for every level, and gives the memory that this took: 0 if it
    /// was done before. None if that could be more than `room`, or if the dictionary has no hash
    /// that a client could name.
    #[cfg(feature = "brotli")]
    pub fn prepare_brotli(&self, room: usize) -> Result<Option<usize>, CodecError> {
        if self.brotli.get().is_some() {
            return Ok(Some(0));
        }
        let Some(hash) = self.hash().and_then(|hash| hash.try_into().ok()) else {
            return Ok(None);
        };
        let made = brotli_dictionary::Dictionary::prepare(self.bytes.clone(), hash, room)?;
        Ok(made.map(|made| self.brotli.get_or_init(|| made).size()))
    }

    /// The one for dcb. None if `prepare_brotli()` has not made it: no response does that.
    #[cfg(feature = "brotli")]
    pub fn brotli(&self) -> Option<&brotli_dictionary::Dictionary> {
        self.brotli.get()
    }

    /// The memory that it takes, in bytes: once for all worker processes together, and without
    /// the table for dcb.
    #[allow(dead_code, reason = "only the unit tests ask")]
    pub fn size(&self) -> usize {
        let prepared = self.prepared.borrow();
        let tables: usize = prepared.iter().map(|(_, made)| made.sizeof()).sum();
        self.bytes.len() + tables
    }

    /// The memory that a new compressor takes for a body of this length with this dictionary,
    /// as `Kind::most_memory()`: mostly less than twice what it is.
    pub fn most_memory(&self, level: i32, window: u8, length: Option<u64>) -> usize {
        /// Up to this length libzstd searches the prepared tables where they are. For a longer
        /// body it can copy them.
        const SHARED: usize = 8 << 10;
        /// For more than this, libzstd takes the tables as large as the level has them.
        const LARGE: usize = 256 << 10;
        let body = length.map_or(usize::MAX, |n| n.try_into().unwrap_or(usize::MAX));
        // What the tables of the compressor are for. Without a length libzstd takes the body
        // for a short one, if there is a dictionary.
        let all = |body: usize| self.bytes.len().saturating_add(body);
        let (filled, times) = match length {
            Some(_) if body <= SHARED && self.is_prepared(level) => (body, 1),
            Some(_) => (all(body), 2),
            None if all(513) > LARGE => (usize::MAX, 1),
            None => (all(513).max(16 << 10), 4),
        };
        let filled = filled.checked_next_power_of_two().map(|n| n.max(1 << 10));
        let filled = filled.and_then(|n| n.checked_mul(times));
        let more = if level > 17 { 200 << 10 } else { 44 << 10 };
        memory(level, window, body, filled) + more
    }

    fn is_prepared(&self, level: i32) -> bool {
        self.prepared
            .borrow()
            .iter()
            .any(|(other, _)| *other == level)
    }

    /// Whether it is larger than any window, so that zstd never uses its start.
    pub fn exceeds_window(&self) -> bool {
        self.bytes.len() > 1 << WINDOWS.1
    }

    /// The window for a dcz body of this length, as a power of two: zstd can use the
    /// dictionary only as long as the window holds all of it and the body so far. But no more
    /// than `most`, a limit from the configuration, and never more than 8 MiB.
    pub fn window(&self, length: Option<u64>, most: u8) -> u8 {
        let (least, limit) = WINDOWS;
        let all = length
            .unwrap_or(UNKNOWN_LENGTH)
            .saturating_add(self.bytes.len() as u64)
            .min(1 << limit);
        let window = all.next_power_of_two().trailing_zeros() as u8;
        window.min(most).max(least)
    }
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Idle compressors, kept for the next response: creating one costs time and memory, about
//! 340 KiB for gzip. A worker keeps up to 16, in at most a quarter of its budget, and frees
//! those that were only needed for a peak, one at a time.
//!
//! And that budget: the memory of all compressors of the worker, idle or in use. A response
//! asks for its part with `reserve()` before it promises the client a coding.
//!
//! A worker runs all filters on one thread, so a thread-local list is one list
//! per worker without a lock.

use core::cell::{Cell, RefCell};
use core::mem::ManuallyDrop;

use crate::codec::{CodecError, Encoder, Kind};

/// The most idle compressors a worker keeps. Those of zlib-ng take 5.3 MiB then. Those of zstd
/// can be far larger, so for them the bytes count.
const MAX_IDLE: usize = 16;

/// The part of the budget that idle compressors can take.
const IDLE_PART: usize = 4;

/// Once in this many responses, a compressor that none of them needed is freed. So a
/// load that goes up and down creates at most one more per 1024 responses, and all but
/// one of 16 are gone about 16,000 responses after a peak.
const FREE_EVERY: u32 = 1024;

pub struct Compressor {
    pub encoder: Encoder,
    kind: Kind,
    /// `Idle::returned` when it came back.
    returned: u32,
    /// What it takes while it is idle.
    size: usize,
}

struct Idle {
    /// The most recent one comes first.
    list: [Option<Compressor>; MAX_IDLE],
    /// How many compressors came back so far. It may wrap around.
    returned: u32,
    /// What all of them take, in bytes.
    memory: usize,
}

impl Idle {
    /// Frees the one idle longest.
    fn free_oldest(&mut self) {
        if let Some(oldest) = self.list.iter_mut().rfind(|slot| slot.is_some()) {
            self.memory -= oldest.take().map_or(0, |c| c.size);
        }
    }
}

thread_local! {
    // ManuallyDrop, because a thread-local destructor would keep the module
    // loaded after nginx unloads it. exit_process frees the compressors.
    static IDLE: ManuallyDrop<RefCell<Idle>> = const {
        ManuallyDrop::new(RefCell::new(Idle {
            list: [const { None }; MAX_IDLE],
            returned: 0,
            memory: 0,
        }))
    };
    /// The sum of every `Share`.
    static IN_USE: Cell<usize> = const { Cell::new(0) };
}

/// What a response counts for, in bytes. Until it has a compressor that is an estimate.
#[derive(Default)]
pub struct Share(usize);

impl Share {
    pub fn get(&self) -> usize {
        self.0
    }

    pub fn set(&mut self, bytes: usize) {
        IN_USE.set(IN_USE.get() - self.0 + bytes);
        self.0 = bytes;
    }

    /// Counts for this many bytes, unless it already counts for more. False and no change if
    /// that does not stay within the budget. Idle compressors make room for it, as in
    /// `reserve()`.
    pub fn grow(&mut self, bytes: usize, budget: usize) -> bool {
        if bytes <= self.0 {
            return true;
        }
        let others = in_use() - self.0;
        if !make_room(others.saturating_add(bytes), budget) {
            return false;
        }
        self.set(bytes);
        true
    }
}

impl Drop for Share {
    fn drop(&mut self) {
        self.set(0);
    }
}

/// Whether the responses under way can count for this much in all. Idle compressors that are
/// in the way are freed, those idle longest before the others.
fn make_room(used: usize, budget: usize) -> bool {
    if used > budget {
        return false;
    }
    IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        while used + idle.memory > budget {
            idle.free_oldest();
        }
    });
    true
}

/// Counts this many bytes for a response, if that stays within the budget, without the idle
/// compressors if need be.
pub fn reserve(bytes: usize, budget: usize) -> Option<Share> {
    let mut share = Share::default();
    share.grow(bytes, budget).then_some(share)
}

/// A compressor at the start of a body, and whether it was used before. An idle
/// compressor with more retained memory than the response allows stays idle.
/// An error if a new one is needed and there is no memory for it.
pub fn take(kind: Kind, reuse_limit: usize) -> Result<(Compressor, bool), CodecError> {
    let idle = IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        let fits = |slot: &&mut Option<Compressor>| {
            matches!(slot, Some(c) if c.kind == kind && c.size <= reuse_limit)
        };
        let found = idle.list.iter_mut().find(fits).and_then(Option::take);
        idle.memory -= found.as_ref().map_or(0, |c| c.size);
        found
    });
    match idle {
        Some(mut compressor) => {
            compressor.encoder.reset();
            Ok((compressor, true))
        }
        None => {
            let compressor = Compressor {
                encoder: Encoder::new(kind)?,
                kind,
                returned: 0,
                size: 0,
            };
            Ok((compressor, false))
        }
    }
}

/// Keeps a compressor, if its size allows that. If there are enough, it replaces the one idle
/// longest, or more of them.
/// `ended` is whether an `Op::End` was done. If it was not, the response was cut off, and
/// a compressor that a reset does not clean is freed.
pub fn put(mut compressor: Compressor, ended: bool, budget: usize) {
    let most = budget / IDLE_PART;
    compressor.encoder.drop_dictionary();
    compressor.size = compressor.encoder.size();
    if !compressor.encoder.can_reset(ended) || compressor.size > most {
        return;
    }
    IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        idle.returned = idle.returned.wrapping_add(1);
        compressor.returned = idle.returned;
        if idle.returned % FREE_EVERY == 0 {
            // First, so that a full list does not lose another one below.
            free_unneeded(&mut idle);
        }
        while idle.memory + compressor.size > most {
            idle.free_oldest();
        }
        if idle.list.iter().all(Option::is_some) {
            idle.free_oldest();
        }
        idle.memory += compressor.size;
        let list = &mut idle.list;
        let free = list.iter().position(Option::is_none);
        list[..=free.unwrap_or(MAX_IDLE - 1)].rotate_right(1);
        list[0] = Some(compressor);
    });
}

/// Frees the compressor idle longest, if the last `FREE_EVERY` responses did not need it.
#[cold]
fn free_unneeded(idle: &mut Idle) {
    let now = idle.returned;
    let oldest = idle.list.iter().rev().flatten().next();
    if oldest.is_some_and(|c| now.wrapping_sub(c.returned) >= FREE_EVERY) {
        idle.free_oldest();
    }
}

/// How many are idle. Only for the debug line and the tests.
pub fn idle() -> usize {
    IDLE.with(|idle| idle.borrow().list.iter().flatten().count())
}

/// The memory that they take, in bytes. Only for the debug line and the tests.
pub fn memory() -> usize {
    IDLE.with(|idle| idle.borrow().memory)
}

/// What the responses under way count for, in bytes.
pub fn in_use() -> usize {
    IN_USE.get()
}

/// Frees the idle compressors, when the worker ends.
pub fn clear() {
    IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        idle.list.fill_with(|| None);
        idle.memory = 0;
    });
}

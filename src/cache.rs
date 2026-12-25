// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Idle compressors, kept for the next response: creating one costs time and
//! about 340 KiB, less with a smaller window. A worker keeps up to 16, at most about
//! 5.4 MiB, and frees those that were only needed for a peak, one at a time.
//!
//! A worker runs all filters on one thread, so a thread-local list is one list
//! per worker without a lock.

use core::cell::RefCell;
use core::mem::ManuallyDrop;
use std::collections::TryReserveError;

use crate::codec::Encoder;

const MAX_IDLE: usize = 16;

/// Once in this many responses, a compressor that none of them needed is freed. So a
/// load that goes up and down creates at most one more per 1024 responses, and all but
/// one of 16 are gone about 16,000 responses after a peak.
const FREE_EVERY: u32 = 1024;

pub struct Compressor {
    pub encoder: Encoder,
    level: u32,
    window: u8,
    /// `Idle::returned` when it came back.
    returned: u32,
}

struct Idle {
    /// The most recent one comes first.
    list: [Option<Compressor>; MAX_IDLE],
    /// How many compressors came back so far. It may wrap around.
    returned: u32,
}

thread_local! {
    // ManuallyDrop, because a thread-local destructor would keep the module
    // loaded after nginx unloads it. exit_process frees the compressors.
    static IDLE: ManuallyDrop<RefCell<Idle>> = const {
        ManuallyDrop::new(RefCell::new(Idle {
            list: [const { None }; MAX_IDLE],
            returned: 0,
        }))
    };
}

/// A compressor at the start of a body, and whether it was used before.
/// An error if a new one is needed and there is no memory for it.
///
/// Its window is 2 to the power of `window` bytes, from 9 to 15. One with a larger window
/// will not do: a client that keeps no more than that could not unpack the body.
pub fn take(level: u32, window: u8) -> Result<(Compressor, bool), TryReserveError> {
    let idle = IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        let same_kind = |slot: &&mut Option<Compressor>| {
            matches!(slot, Some(c) if c.level == level && c.window == window)
        };
        idle.list.iter_mut().find(same_kind).and_then(Option::take)
    });
    match idle {
        Some(mut compressor) => {
            compressor.encoder.reset();
            Ok((compressor, true))
        }
        None => {
            let compressor = Compressor {
                encoder: Encoder::new(level, window)?,
                level,
                window,
                returned: 0,
            };
            Ok((compressor, false))
        }
    }
}

/// Keeps a compressor. If there are enough, it replaces the one idle longest.
/// `ended` is whether an `Op::End` was done. If it was not, the response was cut off, and
/// a compressor that a reset does not clean is freed.
pub fn put(mut compressor: Compressor, ended: bool) {
    if !compressor.encoder.can_reset(ended) {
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
    if let Some(oldest) = idle.list.iter_mut().rfind(|slot| slot.is_some()) {
        oldest.take_if(|c| now.wrapping_sub(c.returned) >= FREE_EVERY);
    }
}

/// How many are idle. Only for the debug line and the tests.
pub fn idle() -> usize {
    IDLE.with(|idle| idle.borrow().list.iter().flatten().count())
}

/// Frees the idle compressors, when the worker ends.
pub fn clear() {
    IDLE.with(|idle| idle.borrow_mut().list.fill_with(|| None));
}

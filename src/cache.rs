// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Idle compressors, kept for the next response: creating one costs time and
//! about 340 KiB. A worker keeps up to 16, about 5.4 MiB.
//!
//! A worker runs all filters on one thread, so a thread-local list is one list
//! per worker without a lock.

use core::cell::RefCell;
use core::mem::ManuallyDrop;

use flate2::{Compress, Compression};

const MAX_IDLE: usize = 16;

pub struct Compressor {
    pub stream: Compress,
    level: u32,
}

thread_local! {
    // ManuallyDrop, because a thread-local destructor would keep the module
    // loaded after nginx unloads it. exit_process frees the compressors.
    static IDLE: ManuallyDrop<RefCell<[Option<Compressor>; MAX_IDLE]>> =
        const { ManuallyDrop::new(RefCell::new([const { None }; MAX_IDLE])) };
}

/// A compressor at the start of a gzip stream, and whether it was used before.
/// Panics if a new one is needed and there is no memory for it.
pub fn take(level: u32) -> (Compressor, bool) {
    let idle = IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        let same_level =
            |slot: &&mut Option<Compressor>| matches!(slot, Some(c) if c.level == level);
        idle.iter_mut().find(same_level).and_then(Option::take)
    });
    match idle {
        Some(mut compressor) => {
            // The last response may have been cut off anywhere. reset() is enough for
            // that at levels 2 to 9, and put() keeps no such compressor of level 1.
            compressor.stream.reset();
            (compressor, true)
        }
        None => {
            let stream = Compress::new_gzip(Compression::new(level), 15);
            (Compressor { stream, level }, false)
        }
    }
}

/// Keeps a compressor. If there are enough, it replaces the one idle longest.
/// `ended` is whether it has reported the end of its stream.
pub fn put(compressor: Compressor, ended: bool) {
    // zlib-ng's level 1 keeps an open block across reset(), and the next response
    // would be corrupt. Only the end of the stream closes it for sure.
    if compressor.level == 1 && !ended {
        return;
    }
    IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        // The most recent one comes first.
        let free = idle.iter().position(Option::is_none);
        idle[..=free.unwrap_or(MAX_IDLE - 1)].rotate_right(1);
        idle[0] = Some(compressor);
    });
}

/// How many are idle. Only for the debug line and the tests.
pub fn idle() -> usize {
    IDLE.with(|idle| idle.borrow().iter().flatten().count())
}

/// Frees the idle compressors, when the worker ends.
pub fn clear() {
    IDLE.with(|idle| idle.borrow_mut().fill_with(|| None));
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Idle compressors, kept for the next response: creating one costs time and
//! about 340 KiB.
//!
//! A worker runs all filters on one thread, so a thread-local list is one list
//! per worker without a lock.

use core::cell::RefCell;
use core::mem::{ManuallyDrop, MaybeUninit};

use flate2::{Compress, Compression, FlushCompress, Status};

const MAX_IDLE: usize = 8;

pub struct Compressor {
    pub stream: Compress,
    level: u32,
}

thread_local! {
    // ManuallyDrop, because nginx may unload the module before the thread ends;
    // a destructor would then run code that is gone.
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
            // The last response may have been cut off anywhere, and zlib-ng's
            // reset keeps level 1's open block: only finishing closes it.
            let mut rest = [const { MaybeUninit::uninit() }; 4096];
            while matches!(
                compressor
                    .stream
                    .compress_uninit(&[], &mut rest, FlushCompress::Finish),
                Ok(Status::Ok)
            ) {}
            compressor.stream.reset();
            (compressor, true)
        }
        None => {
            let stream = Compress::new_gzip(Compression::new(level), 15);
            (Compressor { stream, level }, false)
        }
    }
}

/// Keeps a compressor unless there are enough. Returns how many are idle now.
pub fn put(compressor: Compressor) -> usize {
    IDLE.with(|idle| {
        let mut idle = idle.borrow_mut();
        if let Some(slot) = idle.iter_mut().find(|slot| slot.is_none()) {
            *slot = Some(compressor);
        }
        idle.iter().flatten().count()
    })
}

/// Frees the idle compressors, when the worker ends.
pub fn clear() {
    IDLE.with(|idle| idle.borrow_mut().fill_with(|| None));
}

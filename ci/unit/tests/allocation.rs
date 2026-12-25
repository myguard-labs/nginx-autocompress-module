// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The memory that zstd takes, and what happens if there is none.
//!
//! In a file of its own, because this program has its own malloc. That counts what the C
//! library takes, and can refuse one request.

#![cfg(test)]

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "nothing is made with gzip here")]
mod codec;

use core::cell::Cell;
use core::ffi::c_void;

use codec::{Codec, Encoder, Kind, Op, Wrapper};

unsafe extern "C" {
    // glibc's own malloc and free, under their other names.
    fn __libc_malloc(size: usize) -> *mut c_void;
    fn __libc_free(block: *mut c_void);
    fn malloc_usable_size(block: *mut c_void) -> usize;
}

/// What `malloc` and `free` saw on this thread while `watch()` ran.
#[derive(Clone, Copy)]
struct Seen {
    on: bool,
    /// Bytes taken and not given back.
    now: isize,
    /// The most that `now` has been.
    peak: isize,
    /// How many requests are granted before one is refused.
    refuse_after: Option<usize>,
    refused: bool,
}

thread_local! {
    static SEEN: Cell<Seen> = const {
        Cell::new(Seen { on: false, now: 0, peak: 0, refuse_after: None, refused: false })
    };
}

/// Replaces malloc in this program, also for the C code in it.
///
/// # Safety
///
/// As for malloc.
#[unsafe(no_mangle)]
unsafe extern "C" fn malloc(size: usize) -> *mut c_void {
    let mut seen = SEEN.get();
    if seen.on {
        let refuse = seen.refuse_after == Some(0);
        // Only one: after that, it is None.
        seen.refuse_after = seen.refuse_after.and_then(|n| n.checked_sub(1));
        seen.refused |= refuse;
        SEEN.set(seen);
        if refuse {
            return core::ptr::null_mut();
        }
    }
    // SAFETY: the caller keeps the rules of malloc, and these are the same functions.
    let (block, usable) = unsafe {
        let block = __libc_malloc(size);
        (block, malloc_usable_size(block))
    };
    if seen.on {
        seen.now += usable as isize;
        seen.peak = seen.peak.max(seen.now);
        SEEN.set(seen);
    }
    block
}

/// # Safety
///
/// As for free.
#[unsafe(no_mangle)]
unsafe extern "C" fn free(block: *mut c_void) {
    let mut seen = SEEN.get();
    if seen.on {
        // SAFETY: the block is null or from malloc, and is still there.
        seen.now -= unsafe { malloc_usable_size(block) } as isize;
        SEEN.set(seen);
    }
    // SAFETY: the caller keeps the rules of free, and this is the same function.
    unsafe { __libc_free(block) }
}

/// Lets `malloc` count from here on, and refuse the request after the next `n`, if any.
fn start(refuse_after: Option<usize>) {
    SEEN.set(Seen {
        on: true,
        now: 0,
        peak: 0,
        refuse_after,
        refused: false,
    });
}

/// Does this with `malloc` counting. All that a test does outside this is not seen.
fn watch<T>(work: impl FnOnce() -> T) -> T {
    let on = |on| SEEN.set(Seen { on, ..SEEN.get() });
    on(true);
    let result = work();
    on(false);
    result
}

/// Text that compresses, in lines that differ.
fn text(length: usize) -> Vec<u8> {
    let line = |n: u32| format!("<p>{}</p>\n", n.wrapping_mul(2_654_435_761)).into_bytes();
    (0..).flat_map(line).take(length).collect()
}

fn zstd(level: u32, window: u8) -> Kind {
    Kind {
        codec: Codec::Zstd,
        wrapper: Wrapper::None,
        level,
        window,
    }
}

/// Compresses the body in pieces as they come from a file, and gives the output.
fn compress(encoder: &mut Encoder, plain: &[u8]) -> Result<Vec<u8>, codec::CodecError> {
    let mut out = vec![0; plain.len() + 4096];
    let mut written = 0;
    let mut pieces = plain.chunks(32 * 1024).peekable();
    while let Some(piece) = pieces.next() {
        let op = if pieces.peek().is_some() {
            Op::Run
        } else {
            Op::End
        };
        let step = watch(|| encoder.step(piece, &mut out[written..], op))?;
        assert!(step.done, "{step:?}");
        written += step.written;
    }
    out.truncate(written);
    Ok(out)
}

fn unzstd(packed: &[u8], length: usize) -> Vec<u8> {
    let mut plain = vec![0; length + 1];
    let size = zstd_safe::decompress(&mut plain[..], packed).expect("damaged output");
    plain.truncate(size);
    plain
}

/// Fails if `size` leaves something out, or counts what is not there.
#[test]
fn zstd_takes_its_size() {
    let plain = text(1 << 20);
    for (level, window) in [
        (1, 10),
        (1, 19),
        (3, 19),
        (3, 23),
        (6, 21),
        (12, 19),
        (19, 23),
    ] {
        start(None);
        let mut encoder = watch(|| Encoder::new(zstd(level, window))).expect("no compressor");
        let mut sizes = Vec::new();
        // A short body that is announced, a longer one, and the short one again.
        for length in [0, 4096, 65_536, 1 << 20, 4096] {
            if length != 0 {
                encoder.set_length(length as u64).unwrap();
                compress(&mut encoder, &plain[..length]).unwrap();
                encoder.reset();
            }
            let (size, taken) = (encoder.size(), SEEN.get().now as usize);
            // Two blocks, for which malloc gives up to a page more.
            assert!(
                (size..size + 8192).contains(&taken),
                "level {level}, window {window}, {length} bytes: {taken} bytes, not {size}"
            );
            sizes.push(size);
        }
        // Little before the first step, and less for a short body than for a long one.
        assert!(sizes[0] < 16 * 1024, "{sizes:?}");
        assert!(sizes[1] < sizes[3] || window == 10, "{sizes:?}");
        watch(|| drop(encoder));
        assert_eq!(SEEN.get().now, 0, "not all is given back");
    }
}

/// Refuses each request of a response in turn. Fails if one is not noticed, or if a
/// compressor does not work again after it.
#[test]
fn zstd_without_memory_gives_an_error() {
    let plain = text(200_000);
    let mut refused = 0;
    for n in 0.. {
        start(Some(n));
        let result = watch(|| Encoder::new(zstd(3, 19))).and_then(|mut encoder| {
            let result = compress(&mut encoder, &plain);
            if result.is_err() {
                encoder.reset();
                let packed = compress(&mut encoder, &plain).expect("there is memory again");
                assert!(unzstd(&packed, plain.len()) == plain, "request {n}");
            }
            result
        });
        if !SEEN.get().refused {
            assert!(unzstd(&result.unwrap(), plain.len()) == plain);
            break;
        }
        assert!(result.is_err(), "request {n}: not noticed");
        refused += 1;
    }
    assert!(refused >= 2, "malloc is not replaced");
}

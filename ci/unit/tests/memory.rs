// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Compares the size that a compressor reports with what a new one takes.
//!
//! In a file of its own, because it measures the whole process: another test at the
//! same time would count too.

#![cfg(test)]

#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "only a part of the compressors is used here")]
mod codec;

use codec::gzip::NEW_SIZE;
use codec::{Codec, Encoder, Kind, Op, Wrapper};

/// The private memory of this process in bytes, also what was not written to yet.
fn private_memory() -> usize {
    let status = std::fs::read_to_string("/proc/self/status").unwrap();
    let line = status.lines().find_map(|line| line.strip_prefix("VmData:"));
    let kib = line.unwrap().trim().strip_suffix(" kB").unwrap();
    kib.parse::<usize>().unwrap() * 1024
}

/// Fails if a compressor takes more than `size` says, for example after an update of
/// zlib-ng, or at least 8 KiB less. What malloc had free before makes the result up to
/// 2 KiB too low, so a change of a few KiB can go unseen.
#[test]
fn a_new_compressor_takes_its_size() {
    const COUNT: usize = 99;
    let mut compressors = Vec::with_capacity(7 * COUNT);
    // Room for the small block of each one, about 112 bytes, which `size` does not count.
    // Otherwise it depends on what the program did before whether they need new pages.
    drop(Vec::<u8>::with_capacity(7 * COUNT * 128));
    for window in 9..=15 {
        let before = private_memory();
        // Every level the same number of times.
        let levels = (1..=9).cycle().take(COUNT);
        compressors.extend(levels.map(|level| {
            let kind = Kind {
                codec: Codec::Gzip,
                wrapper: Wrapper::Gzip,
                level,
                window,
            };
            Encoder::new(kind).expect("no memory")
        }));
        let taken = (private_memory() - before) / COUNT;
        let size = compressors[compressors.len() - 1].size();
        let expected = size - 8191..=size;
        assert!(
            expected.contains(&taken),
            "window {window}: {taken} bytes, not {expected:?}"
        );
    }
    assert_eq!(compressors[compressors.len() - 1].size(), NEW_SIZE);
    drop(compressors);
    // Here and not in tests of their own, which would run while the memory is measured.
    a_gzip_compressor_takes_every_call();
    #[cfg(not(all(feature = "brotli", feature = "zstd")))]
    a_codec_that_is_not_built_needs_nothing();
}

/// Compresses a whole body in one step.
fn pack(encoder: &mut Encoder, plain: &[u8]) -> Vec<u8> {
    let mut out = vec![0; plain.len() + 100];
    let step = encoder.step(plain, &mut out, Op::End).expect("it fails");
    assert!(step.done && step.read == plain.len(), "{step:?}");
    out.truncate(step.written);
    out
}

/// Fails if one of the calls that src/filter.rs and src/cache.rs make for any coding changes
/// what a gzip compressor does, in a build with every codec or without.
fn a_gzip_compressor_takes_every_call() {
    let kind = Kind {
        codec: Codec::Gzip,
        wrapper: Wrapper::Gzip,
        level: 5,
        window: 15,
    };
    let need = kind.need(Some(1000));
    assert_eq!((need.own, need.passing), (NEW_SIZE, 0));
    let plain = b"the same words, the same words, the same words".repeat(20);
    let mut encoder = Encoder::new(kind).expect("no memory");
    encoder.set_length(plain.len() as u64).expect("refused");
    let first = pack(&mut encoder, &plain);
    assert!(first.len() < plain.len());
    assert!(encoder.can_reset(true));
    encoder.reset();
    assert!(pack(&mut encoder, &plain) == first, "not a fresh start");

    // What there is no dictionary for has nothing to let go of: the body goes on.
    let mut halves = |let_go: bool| {
        encoder.reset();
        let mut out = vec![0; plain.len() + 200];
        let (start, rest) = plain.split_at(plain.len() / 2);
        let one = encoder.step(start, &mut out, Op::Flush).expect("it fails");
        assert!(one.done, "{one:?}");
        if let_go {
            encoder.drop_dictionary();
        }
        let two = encoder.step(rest, &mut out[one.written..], Op::End);
        let two = two.expect("it fails");
        assert!(two.done, "{two:?}");
        out.truncate(one.written + two.written);
        out
    };
    assert!(halves(true) == halves(false), "the body started again");
}

/// Fails if a codec that this build does not have is given memory, or a compressor.
#[cfg(not(all(feature = "brotli", feature = "zstd")))]
fn a_codec_that_is_not_built_needs_nothing() {
    let absent = [
        (!cfg!(feature = "zstd"), Codec::Zstd),
        (!cfg!(feature = "zstd"), Codec::ZstdDictionary),
        (!cfg!(feature = "brotli"), Codec::Brotli),
        (!cfg!(feature = "brotli"), Codec::BrotliDictionary),
    ];
    for (_, codec) in absent.into_iter().filter(|(absent, _)| *absent) {
        let kind = Kind {
            codec,
            wrapper: Wrapper::None,
            level: 5,
            window: 19,
        };
        let need = kind.need(None);
        assert_eq!((need.own, need.passing), (0, 0), "{codec:?}");
        assert!(Encoder::new(kind).is_err(), "{codec:?}");
    }
}

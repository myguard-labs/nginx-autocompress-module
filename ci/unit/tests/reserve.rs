// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! A response of unknown length counts its memory before its first byte. If its body is short
//! after all, src/filter.rs gives it another level, and that must not take more.

#![cfg(test)]

#[path = "../../../src/accept.rs"]
#[expect(dead_code, reason = "no header is read here")]
mod accept;
#[path = "../../../src/choose.rs"]
#[expect(dead_code, reason = "only the costs count here")]
mod choose;
#[path = "../../../src/codec/mod.rs"]
#[expect(dead_code, reason = "nothing is compressed here")]
mod codec;

use choose::{COSTS, Coding, STEPS, Settings, Table};
use codec::{Codec, Kind, Wrapper};

/// What `autocompress on` uses for zstd and Brotli, `WINDOW` in src/lib.rs. No body that is
/// longer gets another level.
const WINDOW: u8 = 19;

fn kind(coding: Coding, level: i8, window: u8) -> Kind {
    let (codec, wrapper) = match coding {
        Coding::Gzip => (Codec::Gzip, Wrapper::Gzip),
        Coding::Deflate => (Codec::Gzip, Wrapper::Zlib),
        Coding::Zstd => (Codec::Zstd, Wrapper::None),
        Coding::Br => (Codec::Brotli, Wrapper::None),
    };
    Kind {
        codec,
        wrapper,
        level: level.into(),
        window: window.min(if codec == Codec::Gzip { 15 } else { 24 }),
    }
}

/// Both sides of each power of two: what a compressor takes changes there and nowhere else.
fn lengths() -> impl Iterator<Item = usize> {
    (0..=WINDOW).flat_map(|bits| {
        let power = 1_usize << bits;
        [power - 1, power, power + 1, power + power / 2]
    })
}

/// Fails if a body gets the level of its length without a look at the memory it began with.
/// `raised` counts how often the level goes up, and `refused` how often it would take too much.
#[test]
fn a_short_body_takes_no_more_than_was_reserved() {
    let (mut raised, mut refused) = (0, 0);
    let mut check = |first: Kind, level: Option<i8>, what: &str| {
        let most = first.most_memory(None);
        for length in lengths() {
            for certain in [false, true] {
                let (mut kind, mut known) = (first, None);
                kind.settle(&mut known, level, length, certain, most);
                let takes = kind.most_memory(known);
                let case = format!("{what}: {first:?}, {length} bytes, {certain}: {kind:?}");
                assert!(takes <= most, "{case} takes {takes}, not {most}");
                // Its own level, or the one that it had.
                let level = level.map_or(first.level, i32::from);
                if kind.level == level {
                    raised += usize::from(level > first.level);
                } else {
                    assert_eq!(kind.level, first.level, "{case}");
                    let mut other = Kind { level, ..first };
                    let mut known = None;
                    other.fit(&mut known, length, certain);
                    assert!(other.most_memory(known) > most, "{case}");
                    refused += 1;
                }
            }
        }
    };
    for window in [10, 14, WINDOW] {
        // Every pair of rows of one coding.
        for first in COSTS {
            let coding = first.choice.coding;
            let kind = kind(coding, first.choice.level, window);
            check(kind, None, "no level");
            for next in COSTS.iter().filter(|next| next.choice.coding == coding) {
                check(kind, Some(next.choice.level), "rows");
            }
        }
    }
    assert!(raised > 0 && refused > 0, "{raised} {refused}");
}

/// Fails if no table of the module chooses such a level: then the check in `Kind::settle`
/// guards against something that cannot happen.
#[test]
fn the_tables_do_choose_levels_that_take_more() {
    let table = Table::new(&Settings::default());
    let over = |coding: Coding, step: usize, length: usize| {
        let level = |size| table.level(coding, size, step).unwrap();
        let first = kind(coding, level(None), WINDOW);
        let mut other = kind(coding, level(Some(length as u64)), WINDOW);
        let mut known = None;
        other.fit(&mut known, length, true);
        other.most_memory(known) > first.most_memory(None)
    };
    let any = |coding| (0..STEPS).any(|step| lengths().any(|length| over(coding, step, length)));
    assert!(any(Coding::Zstd));
    // gzip takes the same at every level.
    assert!(!any(Coding::Gzip));
}

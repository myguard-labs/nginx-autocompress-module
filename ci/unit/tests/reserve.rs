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
#[expect(dead_code, reason = "only some of it is asked here")]
mod codec;

use choose::{COSTS, Coding, STEPS, Settings, Table};
use codec::dictionary::Dictionary;
use codec::{Codec, Encoder, Kind, Op, Wrapper};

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

/// The same for dcb, at every level that it runs at and every window of Brotli.
#[test]
fn a_short_dcb_body_takes_no_more_than_was_reserved() {
    let (mut raised, mut refused) = (0, 0);
    for window in 10..=24 {
        for (level, next) in (5..=10).flat_map(|level| (5..=10).map(move |next| (level, next))) {
            let first = Kind {
                codec: Codec::BrotliDictionary,
                wrapper: Wrapper::Dcb,
                level,
                window,
            };
            let most = first.most_memory(None);
            for length in lengths() {
                for certain in [false, true] {
                    let (mut kind, mut known) = (first, None);
                    kind.settle(&mut known, Some(next), length, certain, most);
                    let takes = kind.most_memory(known);
                    let case = format!("{first:?}, {next}, {length} bytes, {certain}: {kind:?}");
                    assert!(takes <= most, "{case} takes {takes}, not {most}");
                    if kind.level == i32::from(next) {
                        raised += usize::from(kind.level > level);
                    } else {
                        assert_eq!(kind.level, level, "{case}");
                        let mut other = Kind {
                            level: next.into(),
                            ..first
                        };
                        let mut known = None;
                        other.fit(&mut known, length, certain);
                        assert!(other.most_memory(known) > most, "{case}");
                        refused += 1;
                    }
                }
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

/// Text that is not all the same, and has something in common with every other part of it.
fn text(length: usize) -> Vec<u8> {
    let line = |n: u32| format!("<p>{}</p>\n", n.wrapping_mul(2_654_435_761)).into_bytes();
    (0..).flat_map(line).take(length).collect()
}

/// What a new compressor takes for this body, which is all here at its first step. `ended` is
/// whether its end is here too.
fn taken(
    dictionary: &Dictionary,
    kind: Kind,
    known: Option<u64>,
    body: &[u8],
    ended: bool,
) -> usize {
    let mut encoder = Encoder::new(kind).expect("no compressor");
    if let Some(length) = known {
        encoder.set_length(length).unwrap();
    }
    encoder.set_dictionary(dictionary).unwrap();
    let mut out = vec![0; body.len() * 2 + 4096];
    let op = if ended { Op::End } else { Op::Run };
    encoder.step(body, &mut out, op).unwrap();
    encoder.size()
}

/// Levels of the tables, and from `zstd_comp_level`, each with one for a short body.
const LEVELS: [(i32, i32); 8] = [
    (-1, 3),
    (1, 5),
    (3, 9),
    (5, 6),
    (6, 5),
    (9, 12),
    (14, 14),
    (16, 19),
];

/// Dictionaries of several sizes, prepared for these two levels or not.
fn dictionaries(plain: &[u8], levels: (i32, i32)) -> impl Iterator<Item = (String, Dictionary)> {
    let sizes = [2_000, 15_000, 110_000, 300_000].into_iter();
    let ways = sizes.flat_map(|size| [(size, false), (size, true)]);
    ways.map(move |(size, is_prepared)| {
        let dictionary = Dictionary::dcz(plain[..size].to_vec(), [0; 32]);
        if is_prepared {
            for level in [levels.0, levels.1] {
                dictionary.prepare(level, usize::MAX).unwrap().unwrap();
            }
        }
        (format!("{size} bytes, {is_prepared}"), dictionary)
    })
}

/// The compressor for a body of unknown length, with this limit for the window.
fn first(dictionary: &Dictionary, level: i32, limit: u8) -> Kind {
    Kind {
        codec: Codec::ZstdDictionary,
        wrapper: Wrapper::Dcz,
        level,
        window: dictionary.window(None, limit),
    }
}

/// Fails if a body with a dictionary gets a length or a level without a look at the memory it
/// began with, or if libzstd takes the length of a body by itself, or if a body does without its
/// length when there is memory for it. It asks the compressor what it has, not only the estimate.
#[test]
fn a_short_body_with_a_dictionary_takes_no_more_than_was_reserved() {
    let plain = text(1 << 20);
    let (mut announced, mut refused, mut raised, mut lower) = (0, 0, 0, 0);
    let mut check = |name: &str, dictionary: &Dictionary, (level, next), limit, reserved| {
        let first = first(dictionary, level, limit);
        let memory = |kind: Kind, length| dictionary.most_memory(kind.level, kind.window, length);
        // The second is a whole step, the last the longest that gets another level.
        for length in [1_000, 1 << 16, 200_000, 1 << WINDOW] {
            for ended in [false, true] {
                let (mut kind, mut known) = (first, None);
                let window = dictionary.window(Some(length as u64), limit);
                let certain = ended.then_some(length as u64);
                kind.settle_with(window, memory, &mut known, Some(next), certain, reserved);
                let takes = taken(dictionary, kind, known, &plain[300_000..][..length], ended);
                let case = format!(
                    "dictionary {name}, {first:?}, body {length}, {ended}: {kind:?}, {known:?}"
                );
                assert!(takes <= reserved, "{case} takes {takes}, not {reserved}");
                raised += usize::from(kind.level > level);
                announced += usize::from(known.is_some());
                // What it does without would have taken too much.
                let level = next.into();
                let other = Kind {
                    level,
                    window,
                    ..first
                };
                if known != certain {
                    assert!(memory(kind, certain) > reserved, "{case}");
                    assert!(memory(other, certain) > reserved, "{case}");
                    refused += 1;
                }
                if kind.level != level {
                    assert!(memory(other, None) > reserved, "{case}");
                    lower += 1;
                }
            }
        }
    };
    for levels in LEVELS {
        for (name, dictionary) in dictionaries(&plain, levels) {
            // From a limit in the configuration, or because memory was short.
            for limit in [10, 16, 19, 23] {
                let first = first(&dictionary, levels.0, limit);
                let memory =
                    |kind: Kind, length| dictionary.most_memory(kind.level, kind.window, length);
                let least = memory(first, None);
                let next = (levels.0, levels.1 as i8);
                check(&name, &dictionary, next, limit, least);
                let more = first.reserve_with(memory, WINDOW);
                if more != least {
                    check(&name, &dictionary, next, limit, more);
                }
            }
        }
    }
    let counts = [announced, refused, raised, lower];
    assert!(counts.iter().all(|count| *count > 0), "{counts:?}");
}

/// Fails if a page of up to 512 KiB with its dictionary does without its length at a level that
/// the tables choose, or if the memory for that is more than a third extra.
#[test]
fn a_dictionary_leaves_room_for_the_length_of_a_page() {
    let plain = text(1 << 20);
    let mut more = 0;
    for levels in LEVELS {
        for (name, dictionary) in dictionaries(&plain, levels) {
            let first = first(&dictionary, levels.0, 23);
            let memory =
                |kind: Kind, length| dictionary.most_memory(kind.level, kind.window, length);
            let (least, reserved) = (memory(first, None), first.reserve_with(memory, WINDOW));
            let case = format!("dictionary {name}, {first:?}: {reserved}, not {least}");
            assert!((least..=least + least / 3).contains(&reserved), "{case}");
            more += usize::from(reserved > least);
            if levels.0 > 6 {
                continue;
            }
            for length in [1_000, 100_000, 200_000, 512 << 10] {
                let (mut kind, mut known) = (first, None);
                let window = dictionary.window(Some(length), 23);
                kind.settle_with(window, memory, &mut known, None, Some(length), reserved);
                assert_eq!(known, Some(length), "{case}");
            }
        }
    }
    assert!(more > 0, "nothing takes more");
}

/// Fails if the length of a page may cost more than a third extra, or if exactly a third is too
/// much. No dictionary above is at that limit, so these sizes are made up.
#[test]
fn a_third_more_is_the_limit() {
    let first = kind(Coding::Zstd, 3, WINDOW);
    for least in [300_000, 300_001, 300_002] {
        let reserved = |more| {
            first.reserve_with(
                |_, length| if length.is_some() { more } else { least },
                WINDOW,
            )
        };
        let limit = least + least / 3;
        assert_eq!(reserved(limit), limit, "{least}");
        assert_eq!(reserved(limit + 1), least, "{least}");
    }
}

/// Fails if the calculation for a very long body overflows. The tables are never larger than
/// the level has them.
#[test]
fn a_very_long_body_takes_no_more_than_the_level_has() {
    let dictionary = Dictionary::dcz(text(2_000), [0; 32]);
    for level in [-1, 3, 7, 11, 19] {
        let memory = |length| dictionary.most_memory(level, 19, Some(length));
        for length in [1 << 61, u64::MAX] {
            assert_eq!(
                memory(length),
                memory(1 << 40),
                "level {level}, {length} bytes"
            );
        }
    }
}

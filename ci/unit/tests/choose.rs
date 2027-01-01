// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/choose.rs. Every test names a change there that makes it fail.

#![cfg(test)]

#[path = "../../../src/accept.rs"]
mod accept;
#[path = "../../../src/choose.rs"]
mod choose;

use accept::{HIGHEST, LOWEST, Weights, weights};
use choose::Coding::{self, Br, Deflate, Gzip, Zstd};
use choose::{COSTS, Choice, Cost, Prefer, STEPS, Settings, Table};

const CODINGS: [Coding; 4] = [Gzip, Deflate, Zstd, Br];
const PREFER: [(Prefer, u32); 3] = [
    (Prefer::Smaller, 1),
    (Prefer::Balanced, 2),
    (Prefer::Faster, 8),
];
/// A body of each size class, in the order of the cost table.
const BODIES: [Option<u64>; 6] = [
    Some(1000),
    Some(4000),
    Some(20_000),
    Some(100_000),
    Some(1 << 30),
    None,
];

/// A client with this Accept-Encoding header.
fn client(header: &str) -> Weights {
    weights([header.as_bytes()])
}

/// A client that gives these codings the same weight.
fn takes(codings: &[Coding]) -> Weights {
    let weight = |coding| {
        if codings.contains(&coding) {
            HIGHEST
        } else {
            0
        }
    };
    Weights {
        gzip: weight(Gzip),
        deflate: weight(Deflate),
        zstd: weight(Zstd),
        br: weight(Br),
        dcz: 0,
        dcb: 0,
        identity: LOWEST,
    }
}

/// Every selection of codings, the empty one too, in every order.
fn orders() -> Vec<Vec<Coding>> {
    let mut orders = vec![vec![]];
    let mut at = 0;
    while at < orders.len() {
        for coding in CODINGS {
            if !orders[at].contains(&coding) {
                orders.push([&orders[at][..], &[coding]].concat());
            }
        }
        at += 1;
    }
    assert_eq!(orders.len(), 1 + 4 + 12 + 24 + 24);
    orders
}

/// Every selection of codings, the empty one too.
fn sets() -> impl Iterator<Item = Vec<Coding>> {
    let all = CODINGS.into_iter().enumerate();
    (0..16).map(move |set| {
        (all.clone().filter(|(n, _)| set >> n & 1 == 1))
            .map(|(_, c)| c)
            .collect()
    })
}

struct Random(u64);

impl Random {
    /// A number under `end`.
    fn below(&mut self, end: u32) -> u32 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        ((self.0 >> 24) % u64::from(end)) as u32
    }

    /// A cost table without any order in it.
    fn costs(&mut self) -> Vec<Cost> {
        let mut costs = Vec::new();
        for (coding, level) in CODINGS.iter().flat_map(|c| (1..=5).map(move |l| (*c, l))) {
            costs.push(Cost {
                choice: Choice { coding, level },
                nanoseconds: [(); 6].map(|()| 1 + self.below(300_000)),
                bytes: [(); 6].map(|()| 1 + self.below(8_000)),
            });
        }
        costs
    }
}

/// The bytes and nanoseconds of a choice.
fn cost(costs: &[Cost], choice: Choice, class: usize) -> (f64, f64) {
    let cost = costs.iter().find(|cost| cost.choice == choice).unwrap();
    (
        f64::from(cost.bytes[class]),
        f64::from(cost.nanoseconds[class]),
    )
}

/// Checks each row of the table for these costs: more load, or a preference for speed,
/// never chooses more CPU time, and each choice is within 3% of the lowest total.
fn check(costs: &[Cost], codings: &[Coding], levels: [core::ops::RangeInclusive<i8>; 3]) {
    let [gzip, zstd, br] = levels;
    let settings = |prefer| Settings {
        codings,
        dcz: false,
        dcb: false,
        gzip: gzip.clone(),
        zstd: zstd.clone(),
        br: br.clone(),
        prefer,
    };
    let tables = PREFER.map(|(p, base)| (Table::with_costs(&settings(p), costs), base));
    let limits = settings(Prefer::Balanced);
    for set in sets() {
        let client = takes(&set);
        let mut options: Vec<_> = (costs.iter().map(|cost| cost.choice))
            .filter(|c| set.contains(&c.coding) && codings.contains(&c.coding))
            .filter(|choice| {
                let levels = match choice.coding {
                    Gzip | Deflate => &limits.gzip,
                    Zstd => &limits.zstd,
                    Br => &limits.br,
                };
                levels.contains(&choice.level)
            })
            .collect();
        // This client likes gzip as much.
        if set.contains(&Gzip) {
            options.retain(|choice| choice.coding != Deflate);
        }
        if options.is_empty() {
            continue;
        }
        for (class, body) in BODIES.into_iter().enumerate() {
            // From the lowest price to the highest, whatever the preference.
            let mut rows: Vec<_> = tables
                .iter()
                .flat_map(|(table, base)| (0..STEPS).map(move |step| (base << step, table, step)))
                .collect();
            rows.sort_by_key(|(price, ..)| *price);
            let mut last = (0, f64::MAX);
            for (price, table, step) in rows {
                let case = format!("{codings:?} for {set:?}, {body:?}, price {price}");
                let choice = table.choose(&client, body, step).expect(&case);
                assert!(options.contains(&choice), "{case}: {choice:?}");
                let (_, time) = cost(costs, choice, class);
                assert!(time <= last.1, "{case}: {choice:?} takes more CPU time");
                assert!(price != last.0 || time == last.1, "{case}: two choices");
                last = (price, time);

                let total = |choice| {
                    let (bytes, time) = cost(costs, choice, class);
                    bytes + f64::from(price) * time / 1000.0
                };
                let lowest = options.iter().map(|c| total(*c)).fold(f64::MAX, f64::min);
                assert!(total(choice) <= lowest * 1.030_001, "{case}: {choice:?}");
            }
        }
    }
}

/// Fails if a coding has another name than the registered one, as `Deflate => "zlib"`.
#[test]
fn a_coding_has_its_registered_name() {
    let names = Coding::ALL.map(Coding::name);
    assert_eq!(names, ["zstd", "br", "gzip", "deflate"]);
}

/// Fails without the condition on the CPU time in `pick`, or if `NEAR` is larger.
#[test]
fn a_higher_price_never_chooses_more_cpu_time() {
    let ranges = [
        [1..=6, -1..=6, 1..=6],
        [1..=9, -7..=19, 0..=11],
        [2..=4, 1..=3, 4..=5],
    ];
    for codings in orders() {
        for range in &ranges {
            check(COSTS, &codings, range.clone());
        }
    }
    let mut random = Random(1);
    for _ in 0..300 {
        let costs = random.costs();
        check(&costs, &[Zstd, Br, Gzip, Deflate], [1..=5, 1..=5, 1..=5]);
        check(&costs, &[Deflate, Gzip, Br], [1..=3, 1..=5, 2..=5]);
    }
}

/// Fails if a price is not doubled per step, or if every step has the same one.
#[test]
fn load_moves_an_ordinary_page_to_less_cpu_time() {
    let costs = Table::new(&Settings::default()).costs();
    assert!(costs.is_sorted_by(|a, b| a >= b), "{costs:?}");
    assert!(costs[0] >= 2 * costs[STEPS - 1], "{costs:?}");
}

/// Fails if `Table::costs` takes the measured costs for a table made from others, or if the
/// table grows by more than that needs.
#[test]
fn a_table_tells_the_costs_that_it_was_made_from() {
    let mut random = Random(3);
    for _ in 0..50 {
        let costs = random.costs();
        let table = Table::with_costs(&Settings::default(), &costs);
        let expected = core::array::from_fn(|step| {
            let choice = table.choose(&takes(&CODINGS), Some(20_000), step).unwrap();
            let cost = costs.iter().find(|cost| cost.choice == choice).unwrap();
            cost.nanoseconds[2]
        });
        assert_eq!(table.costs(), expected);
    }
    assert_eq!(size_of::<Table>(), 608);
}

/// Fails if `pick` leaves out the levels that were not measured, or prefers another level
/// than the fixed one, or if `pack` has no room for a level.
#[test]
fn a_fixed_level_always_holds() {
    let settings = Settings::default();
    let of = |coding, level: i8| {
        let mut settings = settings.clone();
        match coding {
            Gzip | Deflate => settings.gzip = level..=level,
            Zstd => settings.zstd = level..=level,
            Br => settings.br = level..=level,
        }
        settings
    };
    for (coding, levels) in [
        (Gzip, 1..=9),
        (Deflate, 1..=9),
        (Zstd, -7..=19),
        (Br, 0..=11),
    ] {
        for level in levels {
            let table = Table::new(&of(coding, level));
            let choice = Choice { coding, level };
            let measured = COSTS.iter().any(|cost| cost.choice == choice);
            for (body, step) in BODIES.iter().flat_map(|b| (0..STEPS).map(move |s| (*b, s))) {
                let alone = table.choose(&takes(&[coding]), body, step);
                assert_eq!(alone, Some(choice));
                let any = table.choose(&takes(&CODINGS), body, step).unwrap();
                assert!(any.coding != coding || any == choice, "{any:?}");
                assert!(measured || any.coding != coding, "{any:?} has no cost");
            }
        }
    }
    // No level at all was measured: the site's order decides.
    let mut fixed = of(Gzip, 5);
    (fixed.zstd, fixed.br) = (10..=11, 11..=11);
    let any = Table::new(&fixed).choose(&takes(&CODINGS), None, 0);
    let level = 10;
    assert_eq!(
        any,
        Some(Choice {
            coding: Zstd,
            level
        })
    );
}

/// Fails if a set of codings, a size or a step has no answer, or one that the client or the
/// site does not allow.
#[test]
fn every_accepted_set_has_an_answer() {
    for codings in orders() {
        let settings = Settings {
            codings: &codings,
            ..Settings::default()
        };
        let table = Table::new(&settings);
        for set in sets() {
            // deflate is not for a client that likes gzip as much.
            let counts = |c: &Coding| set.contains(c) && (*c != Deflate || !set.contains(&Gzip));
            let both = codings.iter().any(counts);
            for body in BODIES {
                for step in 0..STEPS {
                    let choice = table.choose(&takes(&set), body, step);
                    let case = format!("{codings:?} for {set:?}: {choice:?}");
                    assert_eq!(choice.is_some(), both, "{case}");
                    if let Some(Choice { coding, .. }) = choice {
                        assert!(codings.contains(&coding) && set.contains(&coding), "{case}");
                    }
                }
            }
        }
    }
}

/// Fails if a dictionary needs its plain coding in the list, if that coding is offered with it, or
/// if one of the two dictionary codings gets the levels of the other.
#[test]
fn a_dictionary_level_needs_no_plain_offer() {
    let plain = Table::new(&Settings {
        codings: &[Gzip, Zstd, Br],
        ..Settings::default()
    });
    for (coding, other) in [(Zstd, Br), (Br, Zstd)] {
        let dictionary = Table::new(&Settings {
            codings: &[Gzip],
            dcz: coding == Zstd,
            dcb: coding == Br,
            ..Settings::default()
        });
        for size in BODIES {
            for step in 0..STEPS {
                let level = plain.level(coding, size, step).unwrap();
                assert_eq!(dictionary.dictionary_level(coding, size, step), Some(level));
                assert_eq!(dictionary.dictionary_level(other, size, step), None);
                assert_eq!(dictionary.level(coding, size, step), None);
                assert_eq!(dictionary.choose(&takes(&[coding]), size, step), None);
            }
        }
    }
}

/// Fails if a coding with a lower weight competes, if one that the site forbids counts, or
/// if the client's wish for the plain body is ignored.
#[test]
fn only_the_highest_weight_competes() {
    let all = Table::new(&Settings::default());
    let few = Table::new(&Settings {
        codings: &[Br, Gzip],
        ..Settings::default()
    });
    let coding = |table: &Table, header| {
        let choices = (0..STEPS).map(|step| table.choose(&client(header), Some(20_000), step));
        let mut codings: Vec<_> = choices.map(|c| c.map(|c| c.coding)).collect();
        codings.dedup();
        codings
    };
    for (header, expected) in [
        ("gzip, br;q=0.999, zstd;q=0.5", Some(Gzip)),
        ("gzip;q=0.1, br;q=0.2, zstd;q=0.1", Some(Br)),
        ("zstd;q=0.001", Some(Zstd)),
        ("gzip;q=0.5, identity;q=0.6", None),
        ("gzip;q=0.5, identity;q=0.5", Some(Gzip)),
        ("gzip;q=0, identity;q=0", None),
        ("*;q=0", None),
        ("", None),
    ] {
        assert_eq!(coding(&all, header), [expected], "{header:?}");
    }
    for (header, expected) in [
        ("zstd, gzip;q=0.5", Some(Gzip)),
        ("zstd, gzip;q=0.5, identity;q=0.6", None),
        ("zstd, deflate", None),
    ] {
        assert_eq!(coding(&few, header), [expected], "{header:?}");
    }
}

/// Fails if deflate competes with gzip, or is missing where gzip is not possible.
#[test]
fn deflate_is_only_for_clients_that_do_not_prefer_gzip() {
    let coding = |codings: &[Coding], header| {
        let settings = Settings {
            codings,
            ..Settings::default()
        };
        let choice = Table::new(&settings).choose(&client(header), None, 0);
        choice.map(|choice| choice.coding)
    };
    let both = [Deflate, Gzip];
    assert_eq!(coding(&both, "deflate, gzip"), Some(Gzip));
    assert_eq!(coding(&both, "deflate;q=0.9, gzip"), Some(Gzip));
    assert_eq!(coding(&both, "deflate, gzip;q=0.9"), Some(Deflate));
    assert_eq!(coding(&both, "deflate"), Some(Deflate));
    // Also if the site has no gzip, or it costs less than what the client gets.
    assert_eq!(coding(&[Deflate], "deflate, gzip"), None);
    assert_eq!(coding(&[Deflate], "deflate, gzip;q=0.9"), Some(Deflate));
    assert_eq!(coding(&[Deflate, Br], "deflate, gzip, br"), Some(Br));
}

/// Fails if the level for a coding that is fixed already is not that of a client which takes
/// nothing else, or if the site's choice of codings does not count.
#[test]
fn a_known_coding_gets_the_level_for_it_alone() {
    let table = Table::new(&Settings {
        codings: &[Br, Gzip, Deflate],
        ..Settings::default()
    });
    for (body, step) in BODIES.iter().flat_map(|b| (0..STEPS).map(move |s| (*b, s))) {
        for coding in CODINGS {
            let alone = table.choose(&takes(&[coding]), body, step);
            let level = table.level(coding, body, step);
            assert_eq!(level, alone.map(|choice| choice.level));
            assert_eq!(level.is_some(), coding != Zstd);
        }
    }
}

/// Fails if `options` has a coding that `choose` never gives this client, or misses one.
#[test]
fn the_options_are_the_codings_of_the_highest_weight() {
    let table = Table::new(&Settings {
        codings: &[Zstd, Br, Gzip, Deflate],
        ..Settings::default()
    });
    for (header, expected) in [
        ("gzip, br, zstd", &[Zstd, Br, Gzip][..]),
        ("deflate, gzip", &[Gzip]),
        ("deflate, gzip;q=0.9", &[Deflate]),
        ("gzip, br;q=0.9, zstd", &[Zstd, Gzip]),
        ("deflate;q=0.9, br", &[Br]),
        ("br;q=0.5, identity", &[]),
        ("", &[]),
    ] {
        let options: Vec<_> = table.options(&client(header)).collect();
        assert_eq!(options, expected, "{header:?}");
    }
}

/// Fails if a coding can win below the weight of an available coding or identity.
#[test]
fn a_coding_outside_the_table_needs_the_highest_weight() {
    let every = Table::new(&Settings::default());
    let no_br = Table::new(&Settings {
        codings: &[Zstd, Gzip],
        ..Settings::default()
    });
    for (header, with_br, without) in [
        ("gzip, br, zstd, dcz", true, true),
        ("gzip, br, zstd;q=0.5, dcz;q=0.9", false, false),
        ("gzip;q=0.5, br, dcz;q=0.9", false, true),
        ("dcz;q=0.1", true, true),
        ("dcz;q=0.1, identity;q=0.2", false, false),
        ("gzip, zstd", false, false),
        ("dcz;q=0", false, false),
        ("", false, false),
    ] {
        let client = client(header);
        assert_eq!(every.is_highest(client.dcz, &client), with_br, "{header}");
        assert_eq!(no_br.is_highest(client.dcz, &client), without, "{header}");
    }
}

/// Fails if a response can get a level that is not in the list: no dictionary is prepared for it.
#[test]
fn every_level_of_a_table_is_known() {
    for prefer in [Prefer::Smaller, Prefer::Balanced, Prefer::Faster] {
        let table = Table::new(&Settings {
            prefer,
            ..Settings::default()
        });
        for coding in Coding::ALL {
            let levels: Vec<i8> = table.levels(coding).collect();
            for set in sets() {
                for (body, step) in BODIES.iter().flat_map(|b| (0..STEPS).map(move |s| (*b, s))) {
                    if let Some(choice) = table.choose(&takes(&set), body, step) {
                        assert!(choice.coding != coding || levels.contains(&choice.level));
                    }
                    let alone = table.level(coding, body, step).expect("no level");
                    assert!(levels.contains(&alone));
                }
            }
        }
    }
    let table = Table::new(&Settings {
        codings: &[Br, Gzip],
        ..Settings::default()
    });
    assert_eq!(table.levels(Zstd).count(), 0);
}

/// Fails if a size is in another class than the one it was measured for.
#[test]
fn each_size_class_has_its_own_costs() {
    // In each class another level is the only cheap one.
    let costs: Vec<_> = (0..6)
        .map(|cheap| Cost {
            choice: Choice {
                coding: Gzip,
                level: cheap as i8,
            },
            nanoseconds: [1000; 6],
            bytes: core::array::from_fn(|class| if class == cheap { 100 } else { 200 }),
        })
        .collect();
    let settings = Settings {
        gzip: 0..=5,
        ..Settings::default()
    };
    let table = Table::with_costs(&settings, &costs);
    let class = |size| table.choose(&takes(&[Gzip]), size, 0).unwrap().level;
    for (class_, size) in [
        (0, 0),
        (0, 2048),
        (1, 2049),
        (1, 8192),
        (2, 8193),
        (2, 32 << 10),
        (3, (32 << 10) + 1),
        (3, 128 << 10),
        (4, (128 << 10) + 1),
        (4, u64::MAX),
    ] {
        assert_eq!(class(Some(size)), class_, "{size}");
    }
    assert_eq!(class(None), 5);
}

/// Fails if the lowest total wins without a look at how near the others are: which coding
/// that is changes with every measurement.
#[test]
fn near_ties_go_by_the_order_of_the_site() {
    let mut random = Random(2);
    for codings in [[Zstd, Br, Gzip], [Br, Gzip, Zstd], [Gzip, Zstd, Br]] {
        let settings = Settings {
            codings: &codings,
            ..Settings::default()
        };
        for _ in 0..200 {
            // The same cost for each coding, give or take 1.4%.
            let costs = codings.map(|coding| Cost {
                choice: Choice { coding, level: 1 },
                nanoseconds: [(); 6].map(|()| 9_860 + random.below(281)),
                bytes: [(); 6].map(|()| 9_860 + random.below(281)),
            });
            let table = Table::with_costs(&settings, &costs);
            let first = table.choose(&takes(&codings), None, 0).unwrap();
            assert_eq!(first.coding, codings[0], "{costs:?}");
        }
    }
}

/// Fails if the table is not the one that the script makes of the measurements.
#[test]
fn the_cost_table_is_up_to_date() {
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/../tools/cost-table.py");
    let output = std::process::Command::new("python3")
        .args([script, "--check"])
        .output()
        .expect("python3 did not start");
    let error = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{error}");
}

/// Fails if a dictionary coding that the site offers without a dictionary too gets other
/// levels, or loses them.
#[test]
fn a_dictionary_for_an_offered_coding_changes_nothing() {
    let plain = Settings::default();
    let both = Settings {
        dcz: true,
        dcb: true,
        ..Settings::default()
    };
    assert!(plain.codings.contains(&Zstd) && plain.codings.contains(&Br));
    let (with, without) = (Table::new(&both), Table::new(&plain));
    assert_eq!(with, without);
    for coding in [Zstd, Br] {
        for body in BODIES {
            let level = with.dictionary_level(coding, body, 0);
            assert!(level.is_some(), "{coding:?}, {body:?}");
            assert_eq!(level, with.level(coding, body, 0), "{coding:?}, {body:?}");
        }
    }
}

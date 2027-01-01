// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Which coding and level a response gets, by what the client accepts, the size of the
//! body, the load of the worker and the settings of the site.
//!
//! The option with the lowest total wins: bytes sent, plus a price times the CPU time. The
//! price is what a microsecond is worth in bytes, and more load doubles it, step by step.
//! All of that is worked out once per location, into a table of 608 bytes. A response only
//! compares the client's weights and reads one byte.
//!
//! This knows nothing of nginx, so the unit tests can use it.

use core::ops::RangeInclusive;

use crate::accept::Weights;
use Coding::{Br, Deflate, Gzip, Zstd};

/// The steps of the load, from a quiet worker to a full one.
pub const STEPS: usize = 6;
/// The largest body of each size class. Two more classes follow: larger, and unknown.
const SIZES: [u64; 4] = [2 << 10, 8 << 10, 32 << 10, 128 << 10];
const CLASSES: usize = SIZES.len() + 2;
/// The class of `Table::costs`: up to 32 KiB, an ordinary page.
const ORDINARY: usize = 2;
/// Each combination of codings, one bit for each.
const SETS: usize = 1 << 4;
/// Totals this close to the lowest, in percent, count as equal to it.
const NEAR: u64 = 3;

/// A content coding that this module can make.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Coding {
    Gzip,
    /// The zlib format of RFC 1950, never the bare data that its name suggests.
    Deflate,
    Zstd,
    Br,
}

impl Coding {
    /// In the order for near-ties, if the site gives none.
    pub const ALL: [Self; 4] = [Zstd, Br, Gzip, Deflate];

    /// The name in HTTP and in the configuration.
    pub fn name(self) -> &'static str {
        match self {
            Gzip => "gzip",
            Deflate => "deflate",
            Zstd => "zstd",
            Br => "br",
        }
    }
}

/// What a response gets.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Choice {
    pub coding: Coding,
    pub level: i8,
}

/// What CPU time is worth on a quiet worker.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Prefer {
    Smaller,
    Balanced,
    Faster,
}

/// The limits that a site sets. They only take options away.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Settings<'a> {
    /// The codings that may be used. The first one wins if the totals are about equal.
    pub codings: &'a [Coding],
    /// dcz needs zstd levels even when plain zstd is absent from the list.
    pub dcz: bool,
    /// The same for dcb and the levels of br.
    pub dcb: bool,
    /// The lowest and the highest level, for deflate too. One level is a fixed one.
    pub gzip: RangeInclusive<i8>,
    pub zstd: RangeInclusive<i8>,
    pub br: RangeInclusive<i8>,
    pub prefer: Prefer,
}

impl Default for Settings<'_> {
    fn default() -> Self {
        Self {
            codings: &Coding::ALL,
            dcz: false,
            dcb: false,
            gzip: 1..=6,
            zstd: -1..=6,
            br: 1..=6,
            prefer: Prefer::Balanced,
        }
    }
}

impl Settings<'_> {
    fn levels(&self, coding: Coding) -> &RangeInclusive<i8> {
        match coding {
            Gzip | Deflate => &self.gzip,
            Zstd => &self.zstd,
            Br => &self.br,
        }
    }
}

/// What an option costs for a body of each size class.
#[derive(Clone, Copy, Debug)]
pub struct Cost {
    pub choice: Choice,
    pub nanoseconds: [u32; CLASSES],
    pub bytes: [u32; CLASSES],
}

const fn cost(
    coding: Coding,
    level: i8,
    nanoseconds: [u32; CLASSES],
    bytes: [u32; CLASSES],
) -> Cost {
    Cost {
        choice: Choice { coding, level },
        nanoseconds,
        bytes,
    }
}

impl Cost {
    /// Thousandths of a byte.
    fn total(&self, class: usize, price: u64) -> u64 {
        u64::from(self.bytes[class]) * 1000 + price * u64::from(self.nanoseconds[class])
    }
}

/// The choices of one location.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Table {
    /// Per set of codings, size class and step: a choice as `pack` makes it.
    picks: [[[u8; STEPS]; CLASSES]; SETS],
    /// What `costs` returns.
    costs: [u32; STEPS],
    /// The set of codings that the site allows.
    codings: usize,
}

impl Table {
    pub fn new(settings: &Settings) -> Self {
        Self::with_costs(settings, COSTS)
    }

    /// The table for other costs than the measured ones.
    pub fn with_costs(settings: &Settings, costs: &[Cost]) -> Self {
        let bits = settings.codings.iter().map(|coding| bit(*coding));
        let codings = bits.fold(0, |set, bit| set | bit);
        let mut picks = [[[0; STEPS]; CLASSES]; SETS];
        for (set, classes) in picks.iter_mut().enumerate() {
            // `set` never returns a set with a coding that the site does not allow.
            if set & !codings == 0 {
                *classes = core::array::from_fn(|class| pick(settings, costs, set, class));
            }
        }
        for (wanted, coding) in [(settings.dcz, Zstd), (settings.dcb, Br)] {
            let set = bit(coding);
            if wanted && codings & set == 0 {
                // Only the dictionary path uses this row. The plain coding still has no weight.
                let dictionary = Settings {
                    codings: &[coding],
                    ..settings.clone()
                };
                picks[set] = core::array::from_fn(|class| pick(&dictionary, costs, set, class));
            }
        }
        let ordinary = picks[codings][ORDINARY].map(|pick| {
            let cost = costs.iter().find(|cost| Some(cost.choice) == unpack(pick));
            // A level without a measurement is the same one at every step.
            cost.map_or(1, |cost| cost.nanoseconds[ORDINARY])
        });
        Self {
            picks,
            costs: ordinary,
            codings,
        }
    }

    /// The choice for a body of this size, None if that is unknown, at a step under `STEPS`.
    /// Without a choice the client gets the plain body.
    pub fn choose(&self, client: &Weights, size: Option<u64>, step: usize) -> Option<Choice> {
        unpack(self.picks[self.set(client)][class(size)][step])
    }

    /// The level for a body that has this coding already. None if the site does not allow it.
    pub fn level(&self, coding: Coding, size: Option<u64>, step: usize) -> Option<i8> {
        unpack(self.picks[bit(coding) & self.codings][class(size)][step]).map(|pick| pick.level)
    }

    /// The level of a dictionary response in this coding, zstd or br, whether or not the site
    /// offers it without a dictionary.
    pub fn dictionary_level(&self, coding: Coding, size: Option<u64>, step: usize) -> Option<i8> {
        unpack(self.picks[bit(coding)][class(size)][step]).map(|pick| pick.level)
    }

    /// The codings that `choose` chooses from for this client.
    pub fn options(&self, client: &Weights) -> impl Iterator<Item = Coding> + use<> {
        let set = self.set(client);
        let codings = Coding::ALL.into_iter();
        codings.filter(move |coding| set & bit(*coding) != 0)
    }

    /// The codings that the client gives the highest weight, of those that the site allows.
    /// None if it would rather have the plain body.
    ///
    /// deflate counts only for a client that likes it better than gzip, which can also mean
    /// that it takes no gzip. That holds on a site without gzip too: a client that takes both
    /// as much gets the plain body there. Clients have long disagreed on the format of deflate:
    /// some take the name for the bare data without zlib's header.
    fn set(&self, client: &Weights) -> usize {
        let highest = self.highest(client);
        if highest == 0 || client.identity > highest {
            return 0;
        }
        let equal = self
            .weights(client)
            .filter(|(_, weight)| *weight == highest);
        equal.fold(0, |set, (coding, _)| set | bit(coding))
    }

    /// Whether a client likes a coding with this weight, which is not in the table, at least
    /// as much as all that the table has for it.
    pub fn is_highest(&self, weight: u16, client: &Weights) -> bool {
        weight != 0 && weight >= self.highest(client) && weight >= client.identity
    }

    fn highest(&self, client: &Weights) -> u16 {
        self.weights(client)
            .map(|(_, weight)| weight)
            .max()
            .unwrap_or(0)
    }

    /// The client's weight for each coding that the site allows, see `set`.
    fn weights(&self, client: &Weights) -> impl Iterator<Item = (Coding, u16)> + use<> {
        let deflate = if client.deflate > client.gzip {
            client.deflate
        } else {
            0
        };
        let weights = [
            (Gzip, client.gzip),
            (Deflate, deflate),
            (Zstd, client.zstd),
            (Br, client.br),
        ];
        let codings = self.codings;
        weights
            .into_iter()
            .filter(move |(coding, _)| codings & bit(*coding) != 0)
    }

    /// Every level at which a response can get this coding, some more than once.
    pub fn levels(&self, coding: Coding) -> impl Iterator<Item = i8> {
        let picks = self.picks.as_flattened().as_flattened();
        let choices = picks.iter().filter_map(|pick| unpack(*pick));
        choices
            .filter(move |choice| choice.coding == coding)
            .map(|choice| choice.level)
    }

    /// The CPU time of an ordinary page at each step, for a client that accepts all that
    /// the site allows. Only the ratios matter: they tell what a step saves.
    pub fn costs(&self) -> [u32; STEPS] {
        self.costs
    }
}

/// The size class of a body, None if its length is unknown.
fn class(size: Option<u64>) -> usize {
    match size {
        Some(size) => SIZES.iter().take_while(|largest| size > **largest).count(),
        None => SIZES.len() + 1,
    }
}

/// The choice at each step, for these codings and this size class.
fn pick(settings: &Settings, costs: &[Cost], set: usize, class: usize) -> [u8; STEPS] {
    let order = |coding| settings.codings.iter().position(|c| *c == coding);
    // deflate is the same data as gzip in a smaller wrapper, so it would always win. No
    // client gets to choose between the two, see `set`; this is for `costs`.
    let set = match set & bit(Gzip) {
        0 => set,
        _ => set & !bit(Deflate),
    };
    let competes = |coding| set & bit(coding) != 0;
    let options: Vec<_> = costs
        .iter()
        .filter(|cost| competes(cost.choice.coding))
        .filter(|cost| {
            settings
                .levels(cost.choice.coding)
                .contains(&cost.choice.level)
        })
        .collect();
    if options.is_empty() {
        // Levels that were not measured cannot be compared, so they are only for a client
        // that takes nothing else.
        let first = settings.codings.iter().find(|coding| competes(**coding));
        return first.map_or([0; STEPS], |&coding| {
            let level = *settings.levels(coding).start();
            [pack(Choice { coding, level }); STEPS]
        });
    }

    let first_step = match settings.prefer {
        Prefer::Smaller => 0,
        Prefer::Balanced => 1,
        Prefer::Faster => 3,
    };
    let mut steps = [0; STEPS];
    let mut nanoseconds = u32::MAX;
    // From the lowest price of all, so that the same price gives every site the same choice.
    for doubled in 0..first_step + STEPS {
        let total = |cost: &Cost| cost.total(class, 1 << doubled);
        let lowest = options.iter().map(|cost| total(cost)).min().unwrap_or(0);
        // A higher price must never choose more CPU time. The lowest totals alone keep to
        // that; with the near ones it takes the second condition. There is always an
        // option left: if the lowest one takes more CPU time than the last choice, then
        // that choice was near it at the lower price, and is nearer at this one.
        let near = options.iter().filter(|cost| {
            total(cost) * 100 <= lowest * (100 + NEAR) && cost.nanoseconds[class] <= nanoseconds
        });
        let best = near.min_by_key(|cost| (order(cost.choice.coding), total(cost)));
        if let Some(best) = best {
            nanoseconds = best.nanoseconds[class];
            if let Some(step) = doubled.checked_sub(first_step) {
                steps[step] = pack(best.choice);
            }
        }
    }
    steps
}

/// The set of only this coding.
fn bit(coding: Coding) -> usize {
    1 << coding as usize
}

/// The lowest level that `pack` has room for; the highest is 31 more. zstd's go from -7
/// to 19.
const LOWEST_LEVEL: i8 = -7;

/// A choice in one byte, never 0: that is the plain body.
fn pack(choice: Choice) -> u8 {
    0x80 | (choice.coding as u8) << 5 | (choice.level - LOWEST_LEVEL) as u8 & 0x1f
}

fn unpack(pick: u8) -> Option<Choice> {
    let coding = [Gzip, Deflate, Zstd, Br][usize::from(pick >> 5 & 3)];
    let level = (pick & 0x1f) as i8 + LOWEST_LEVEL;
    (pick != 0).then_some(Choice { coding, level })
}

// Made by ci/tools/cost-table.py: do not edit.
/// Measured 2026-12-25 on: Intel Core i9-14900HX, one P-core.
/// Nanoseconds of CPU time, then bytes sent, for a body of each size class.
#[rustfmt::skip]
pub const COSTS: &[Cost] = &[
    cost(Gzip, 1, [4018, 7322, 20338, 94452, 274173, 20338], [405, 1220, 4131, 14305, 32215, 4131]),
    cost(Gzip, 2, [7208, 12182, 31833, 155567, 387091, 31833], [341, 994, 3344, 11641, 26695, 3344]),
    cost(Gzip, 3, [7900, 14793, 50532, 231711, 579187, 50532], [331, 946, 3141, 10712, 24463, 3141]),
    cost(Gzip, 4, [7980, 15515, 59487, 275050, 692138, 59487], [331, 937, 3076, 10291, 23223, 3076]),
    cost(Gzip, 6, [8333, 17062, 73173, 415090, 1097166, 73173], [329, 923, 2995, 9859, 21362, 2995]),
    cost(Gzip, 9, [9948, 25617, 144814, 843850, 2570704, 144814], [326, 918, 2972, 9689, 20439, 2972]),
    cost(Deflate, 1, [4018, 7322, 20338, 94452, 274173, 20338], [392, 1207, 4118, 14292, 32202, 4118]),
    cost(Deflate, 2, [7208, 12182, 31833, 155567, 387091, 31833], [328, 982, 3331, 11628, 26682, 3331]),
    cost(Deflate, 3, [7900, 14793, 50532, 231711, 579187, 50532], [319, 933, 3128, 10699, 24451, 3128]),
    cost(Deflate, 4, [7980, 15515, 59487, 275050, 692138, 59487], [319, 924, 3063, 10278, 23211, 3063]),
    cost(Deflate, 6, [8333, 17062, 73173, 415090, 1097166, 73173], [317, 910, 2982, 9845, 21350, 2982]),
    cost(Deflate, 9, [9948, 25617, 144814, 843850, 2570704, 144814], [313, 905, 2959, 9676, 20427, 2959]),
    cost(Zstd, -7, [1649, 4207, 13535, 58114, 173095, 11872], [546, 1688, 5339, 17772, 39973, 5563]),
    cost(Zstd, -3, [1882, 4965, 15929, 66680, 182703, 14116], [460, 1361, 4392, 14720, 31715, 4554]),
    cost(Zstd, -1, [2117, 5506, 17420, 70796, 193746, 16762], [406, 1216, 3889, 13062, 27137, 4042]),
    cost(Zstd, 1, [3871, 7710, 22233, 74954, 197604, 20204], [338, 998, 3265, 11283, 23244, 3374]),
    cost(Zstd, 2, [3947, 8096, 23511, 81102, 249241, 20727], [339, 996, 3279, 11204, 22875, 3306]),
    cost(Zstd, 3, [4314, 9007, 25262, 97083, 259596, 25590], [336, 976, 3198, 10849, 22996, 3217]),
    cost(Zstd, 4, [5683, 13442, 51478, 98001, 743939, 25960], [332, 945, 3046, 10833, 20852, 3217]),
    cost(Zstd, 5, [6667, 16131, 67309, 272571, 848286, 67848], [324, 926, 2979, 10147, 20423, 3084]),
    cost(Zstd, 6, [7208, 18579, 90318, 377844, 1043536, 83564], [324, 922, 2950, 9720, 19672, 3003]),
    cost(Zstd, 7, [7315, 21736, 131214, 454519, 1182994, 89702], [324, 920, 2934, 9614, 19380, 2994]),
    cost(Zstd, 9, [10036, 35893, 293749, 617994, 1808292, 110257], [324, 921, 2930, 9437, 18836, 2982]),
    cost(Zstd, 12, [23709, 162569, 915717, 2003592, 7337114, 182633], [325, 918, 2927, 9332, 18305, 2967]),
    cost(Br, 0, [3438, 7992, 25534, 61314, 180681, 25534], [414, 1126, 3694, 12679, 29568, 3694]),
    cost(Br, 1, [5190, 10407, 28337, 102014, 275204, 28337], [360, 1045, 3507, 11758, 25040, 3507]),
    cost(Br, 2, [4911, 19264, 55573, 259162, 601559, 55573], [343, 1013, 3207, 10816, 22795, 3207]),
    cost(Br, 3, [11222, 25215, 80128, 305876, 717370, 80128], [321, 953, 3121, 10503, 21651, 3121]),
    cost(Br, 4, [16819, 38498, 124270, 456276, 969312, 124270], [308, 903, 2991, 10050, 20690, 2991]),
    cost(Br, 5, [17991, 41813, 175838, 663229, 1637884, 175838], [288, 848, 2787, 9234, 18862, 2787]),
    cost(Br, 6, [18317, 43207, 191222, 726873, 1817581, 191222], [288, 846, 2771, 9139, 18591, 2771]),
    cost(Br, 7, [18950, 45253, 212822, 815333, 2008160, 212822], [288, 844, 2744, 9014, 18352, 2744]),
    cost(Br, 9, [337520, 981680, 2556948, 5851193, 9149661, 2556948], [287, 843, 2733, 8954, 18126, 2733]),
];
// End of what ci/tools/cost-table.py makes.

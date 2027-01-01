// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/accept.rs, and how it differs from nginx's own test for gzip. Every
//! test names a change to accept.rs that makes it fail.

#![cfg(test)]

#[path = "../../../src/accept.rs"]
mod accept;

use accept::{HIGHEST, LOWEST, Weights, weights};

/// The weights for these header lines: gzip, deflate, zstd, br, identity.
fn parse(lines: &[&str]) -> [u16; 5] {
    let Weights {
        gzip,
        deflate,
        zstd,
        br,
        identity,
        ..
    } = weights(lines.iter().map(|line| line.as_bytes()));
    [gzip, deflate, zstd, br, identity]
}

fn gzip(line: &str) -> u16 {
    parse(&[line])[0]
}

#[track_caller]
fn check(cases: &[(&[&str], [u16; 5])]) {
    for (lines, expected) in cases {
        assert_eq!(parse(lines), *expected, "{lines:?}");
    }
}

/// Fails if a missing or empty header allows a coding, or forbids the plain body.
#[test]
fn without_an_entry_there_is_only_the_plain_body() {
    let nothing = [0, 0, 0, 0, LOWEST];
    check(&[
        (&[], nothing),
        (&[""], nothing),
        (&["", ""], nothing),
        (&[" \t "], nothing),
        (&[", ,\t,"], nothing),
        (&[";q=1"], nothing),
        (&["compress, dcb, *x, gzipx, xgzip, x-br"], nothing),
        (&["zstdx, xzstd, zstd-x, x-zstd, brr, gzip-x"], nothing),
    ]);
}

/// Fails if `*` counts for dcz or dcb, if one of the two takes the weight of the other or of
/// another coding, or if they are not read as the other codings are.
#[test]
fn only_its_own_name_accepts_a_dictionary() {
    let both = |lines: &[&str]| {
        let weights = weights(lines.iter().map(|line| line.as_bytes()));
        [weights.dcz, weights.dcb]
    };
    // For dcb the same lines with the names of the two exchanged.
    let exchanged = |lines: &[&str]| -> Vec<String> {
        let line = |line: &&str| {
            line.to_lowercase()
                .replace("dcz", "\0")
                .replace("dcb", "dcz")
        };
        lines
            .iter()
            .map(|text| line(text).replace('\0', "dcb"))
            .collect()
    };
    let dcz = |lines: &[&str]| {
        let [dcz, dcb] = both(lines);
        let other = exchanged(lines);
        let other: Vec<_> = other.iter().map(String::as_str).collect();
        assert_eq!(both(&other), [dcb, dcz], "{other:?}");
        dcz
    };
    for lines in [
        &[][..],
        &["*"],
        &["*;q=1, zstd"],
        &["zstd, dcb, xdcz, dczx, dc"],
        &["*, dcz;q=0"],
        &["dcz;q=0.000"],
        &["dcz;q=2"],
        &["dcz;level=1"],
        &["dcz;q=0, dcz"],
        &["dcz;q=0", "dcz;q=1"],
    ] {
        assert_eq!(dcz(lines), 0, "{lines:?}");
    }
    for (lines, weight) in [
        (&["dcz"][..], HIGHEST),
        (&["gzip, deflate, br, zstd, dcb, dcz"], HIGHEST),
        (&["zstd", "*;q=0", "DCZ ; q=0.5"], 500),
        (&["\tdcz;q=0.001 ,zstd"], LOWEST),
        (&["dcz;q=0.2, dcz"], 200),
    ] {
        assert_eq!(dcz(lines), weight, "{lines:?}");
    }
    assert_eq!(both(&["dcz;q=0.4, dcb;q=0.7", "dcb;q=0.9"]), [400, 700]);
    assert_eq!(both(&["br, dcb, *"]), [0, HIGHEST]);
    check(&[
        (&["dcz"], [0, 0, 0, 0, LOWEST]),
        (&["dcz;q=0, zstd;q=0.7"], [0, 0, 700, 0, LOWEST]),
        (&["dcz;q=0.3, *;q=0.6"], [600; 5]),
        (&["dcb"], [0, 0, 0, 0, LOWEST]),
        (&["dcb;q=0, br;q=0.7"], [0, 0, 0, 700, LOWEST]),
        (&["dcb;q=0.3, *;q=0.6"], [600; 5]),
    ]);
}

/// Fails if a coding gets the weight of another one, or if a line, the case or white space
/// matters.
#[test]
fn each_coding_has_its_own_weight() {
    check(&[
        (&["gzip"], [1000, 0, 0, 0, 1]),
        (&["deflate"], [0, 1000, 0, 0, 1]),
        (&["zstd"], [0, 0, 1000, 0, 1]),
        (&["br"], [0, 0, 0, 1000, 1]),
        (&["identity"], [0, 0, 0, 0, 1000]),
        (&["gzip, deflate, br, zstd"], [1000, 1000, 1000, 1000, 1]),
        // The examples of RFC 9110, section 12.5.3; the first has "compress" too.
        (&["compress, gzip"], [1000, 0, 0, 0, 1]),
        (&["compress;q=0.5, gzip;q=1.0"], [1000, 0, 0, 0, 1]),
        (
            &["gzip;q=1.0, identity; q=0.5, *;q=0"],
            [1000, 0, 0, 0, 500],
        ),
        (
            &["gzip;q=0.1", "br;q=0.2,zstd;q=0.3", "", "deflate;q=0.4"],
            [100, 400, 300, 200, 1],
        ),
        (
            &["GZip;Q=0.5, DEFLATE, ZStd, bR, Identity"],
            [500, 1000, 1000, 1000, 1000],
        ),
        (
            &["\t gzip \t;\t q=0.5\t ,\tbr ;q=0.25 ,, zstd\t"],
            [500, 0, 1000, 250, 1],
        ),
    ]);
}

/// Fails if `*` counts for a coding that has an entry, or not for the plain body.
#[test]
fn a_star_is_for_what_has_no_entry() {
    check(&[
        (&["*"], [1000, 1000, 1000, 1000, 1000]),
        (&["*;q=0"], [0, 0, 0, 0, 0]),
        (&["*;q=0.2, gzip"], [1000, 200, 200, 200, 200]),
        (&["gzip;q=0", "*"], [0, 1000, 1000, 1000, 1000]),
        (&["br, *;q=0, identity;q=0.1"], [0, 0, 0, 1000, 100]),
        // Not valid, so 0 as for any entry.
        (&["*;q=2, gzip"], [1000, 0, 0, 0, 0]),
    ]);
}

/// Fails if the last entry counts, or the best one, or if `x-gzip` is another coding.
#[test]
fn the_first_entry_of_a_coding_counts() {
    check(&[
        (&["gzip;q=0.3, gzip"], [300, 0, 0, 0, 1]),
        (&["gzip;q=0", "gzip"], [0, 0, 0, 0, 1]),
        (&["gzip;q=x, gzip"], [0, 0, 0, 0, 1]),
        (&["x-gzip"], [1000, 0, 0, 0, 1]),
        (&["X-GZIP;q=0.4, gzip"], [400, 0, 0, 0, 1]),
        (&["gzip;q=0.4, x-gzip;q=0"], [400, 0, 0, 0, 1]),
        (&["*;q=0.6, *"], [600, 600, 600, 600, 600]),
        (&["identity;q=0, identity"], [0, 0, 0, 0, 0]),
    ]);
}

/// Fails if a weight that the grammar does not have accepts the coding, or if a valid one
/// is read wrongly.
#[test]
fn only_a_valid_weight_accepts() {
    for thousandths in 0..=1000 {
        let weight = format!("{}.{:03}", thousandths / 1000, thousandths % 1000);
        assert_eq!(gzip(&format!("gzip;q={weight}")), thousandths, "{weight}");
    }
    let valid = [
        ("0", 0),
        ("0.", 0),
        ("0.0", 0),
        ("0.1", 100),
        ("0.01", 10),
        ("1", 1000),
        ("1.", 1000),
        ("1.0", 1000),
        ("1.00", 1000),
    ];
    for (weight, expected) in valid {
        assert_eq!(gzip(&format!("gzip;q={weight}")), expected, "{weight}");
    }
    let invalid = "gzip; gzip;; gzip;q gzip;q= gzip;1 gzip;=1 gzip;q=. gzip;q=.5 gzip;q=-1 \
        gzip;q=+1 gzip;q=01 gzip;q=2 gzip;q=9 gzip;q=10 gzip;q=1.001 gzip;q=1.1 gzip;q=1.999 \
        gzip;q=0.1234 gzip;q=0.0000 gzip;q=1.0000 gzip;q=0.x gzip;q=0.5x gzip;q=0.-1 gzip;q=0..1 \
        gzip;q=1e0 gzip;q=\"1\" gzip;qq=1 gzip;x=1 gzip;x=1;q=1 gzip;q=1;x=1 gzip;q=1; gzip;;q=1 \
        gzip;q=65536 gzip;q=4294967297";
    for header in invalid.split(' ') {
        assert_eq!(gzip(header), 0, "{header}");
    }
    // White space inside the weight or after it, and other white space around it.
    for header in ["gzip;q =1", "gzip;q= 1", "gzip;q=1 1", "gzip;q=0. 5"] {
        assert_eq!(gzip(header), 0, "{header}");
    }
    for space in ["\r", "\n", "\x0b", "\x0c", "\0", "\u{a0}"] {
        assert_eq!(gzip(&format!("gzip{space}")), 0, "{space:?} after the name");
        assert_eq!(gzip(&format!("gzip;{space}q=1")), 0, "{space:?} before q");
        assert_eq!(gzip(&format!("gzip;q=1{space}")), 0, "{space:?} at the end");
    }
}

/// Does not end in practice if the parser goes over the header again for each entry or
/// each space.
#[test]
fn a_very_long_header_is_read_to_its_end() {
    const LEN: usize = 8 << 20;
    for piece in [
        ",", " ", "\t", ";", "g", "gzi", "x,", "x;q=1,", ";,", "q=", "\0", "\u{ff}",
    ] {
        let long = piece.repeat(LEN / piece.len());
        assert_eq!(
            parse(&[&long, "br;q=0.7"]),
            [0, 0, 0, 700, LOWEST],
            "{piece:?}"
        );
    }
    let space = " ".repeat(LEN);
    assert_eq!(
        gzip(&format!("{space}gzip{space};{space}q=0.5{space}")),
        500
    );
    assert_eq!(gzip(&format!("gzip;q=0.{}", "0".repeat(LEN))), 0);
    let lines = vec!["x"; LEN / 8];
    assert_eq!(parse(&lines), [0, 0, 0, 0, LOWEST]);
}

/// xorshift64: the same numbers in each run.
struct Random(u64);

impl Random {
    fn below(&mut self, end: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 >> 24) as usize % end
    }

    fn of<T: Copy>(&mut self, from: &[T]) -> T {
        from[self.below(from.len())]
    }

    fn space(&mut self) -> &'static str {
        self.of(&["", "", " ", "\t", " \t "])
    }

    fn case(&mut self, text: &str) -> String {
        let change = |char: char| match self.below(3) {
            0 => char.to_ascii_uppercase(),
            _ => char,
        };
        text.chars().map(change).collect()
    }
}

/// Writes headers from weights that it chooses itself, in every way that means the same,
/// and expects those weights back. Fails with any mistake in accept.rs that the tests
/// above find.
#[test]
fn a_header_gives_the_weights_that_it_was_made_from() {
    // In the order of `parse`, then "*" and names that are to be ignored.
    const NAMES: [&[&str]; 7] = [
        &["gzip", "x-gzip"],
        &["deflate"],
        &["zstd"],
        &["br"],
        &["identity"],
        &["*"],
        &[
            "compress", "gzip2", "x-br", "dcz", "**", "gzip br", "", "\u{e9}",
        ],
    ];
    let mut random = Random(1);
    for _ in 0..50_000 {
        let mut first = [None; 7];
        let mut lines = vec![String::new()];
        for _ in 0..random.below(9) {
            let coding = random.below(NAMES.len());
            let thousandths = random.of(&[0, 1, 10, 500, 999, 1000, random.0 as u16 % 1001]);
            let decimals = format!("{}.{:03}", thousandths / 1000, thousandths % 1000);
            let (weight, text) = match random.below(8) {
                0 => (HIGHEST, String::new()),
                1 => (0, random.of(&[";q=2", ";", ";q=0.0001", ";q=1;q=1"]).into()),
                2 => (thousandths / 100 * 100, format!(";q={}", &decimals[..3])),
                _ => (thousandths, format!(";q={decimals}")),
            };
            first[coding].get_or_insert(weight);

            let entry = random.of(NAMES[coding]).to_owned() + &text;
            let entry = random.case(&entry);
            let line = lines.last_mut().unwrap();
            for part in entry.split_inclusive(';') {
                *line += random.space();
                match part.strip_suffix(';') {
                    Some(name) => *line += &format!("{name}{};", random.space()),
                    None => *line += part,
                }
            }
            *line += random.space();
            match random.below(4) {
                0 => lines.push(String::new()),
                _ => *line += ",",
            }
        }
        let mut expected = [0; 5];
        for (coding, expected) in expected.iter_mut().enumerate() {
            let unnamed = if coding == 4 { LOWEST } else { 0 };
            *expected = first[coding].or(first[5]).unwrap_or(unnamed);
        }
        let lines: Vec<&str> = lines.iter().map(String::as_str).collect();
        assert_eq!(parse(&lines), expected, "{lines:?}");
    }
}

/// Fails if some bytes make the parser panic, or give a weight above `HIGHEST`.
#[test]
fn any_bytes_give_weights() {
    let mut random = Random(2);
    for _ in 0..200_000 {
        let header: Vec<u8> = (0..random.below(24))
            .map(|_| match random.below(4) {
                0 => random.0 as u8,
                _ => random.of(b"gzipbr*,;q=01.5 \t"),
            })
            .collect();
        let Weights { gzip, br, .. } = weights([&header[..]]);
        assert!(gzip <= HIGHEST && br <= HIGHEST, "{header:?}");
    }
}

/// nginx's `ngx_http_gzip_accept_encoding` and `ngx_http_gzip_quantity`, which are the same
/// from 1.26.3 to 1.31.11. nginx gives it the first header line only.
fn nginx_accepts_gzip(lines: &[&str]) -> bool {
    let Some(line) = lines.first() else {
        return false;
    };
    let line = line.to_ascii_lowercase();
    // The first "gzip" at the start, or after a comma or a space, or right after one that
    // did not count.
    let mut start = 0;
    let at = loop {
        let Some(found) = line[start..].find("gzip") else {
            return false;
        };
        let at = start + found;
        if found == 0 || matches!(line.as_bytes()[at - 1], b',' | b' ') {
            break at;
        }
        start = at + 4;
    };
    let rest = line[at + 4..].trim_start_matches(' ');
    let Some(rest) = rest.strip_prefix(';') else {
        return rest.is_empty() || rest.starts_with(',');
    };
    let rest = rest.trim_start_matches(' ');
    if rest.is_empty() {
        return true;
    }
    let Some(rest) = rest.strip_prefix("q=") else {
        return false;
    };
    let number = rest.split([',', ' ']).next().unwrap();
    let (whole, decimals) = match number.split_at_checked(1) {
        Some((whole, "")) => (whole, ""),
        Some((whole, rest)) if rest.starts_with('.') => (whole, &rest[1..]),
        _ => return false,
    };
    if !matches!(whole, "0" | "1") || !decimals.bytes().all(|byte| byte.is_ascii_digit()) {
        return false;
    }
    // It adds the digits up: only 0 and more than 1 matter.
    let sum: u32 = decimals.bytes().map(|digit| u32::from(digit - b'0')).sum();
    decimals.len() <= 3 && (1..=100).contains(&(sum + if whole == "1" { 100 } else { 0 }))
}

/// Every way in which nginx and accept.rs do not agree on gzip. Fails if one of them goes
/// away.
#[test]
fn differences_with_nginx() {
    let differ = |lines: &[&str], nginx: bool, weight: u16| {
        assert_eq!(nginx_accepts_gzip(lines), nginx, "nginx: {lines:?}");
        assert_eq!(parse(lines)[0], weight, "accept.rs: {lines:?}");
        assert_ne!(nginx, weight > 0, "no difference: {lines:?}");
    };
    // accept.rs follows RFC 9110 in these, and nginx does not.
    // Section 12.5.3: "*" matches any coding that is not listed.
    differ(&["*"], false, 1000);
    differ(&["br, *;q=0.5"], false, 500);
    // Section 8.4.1.3: x-gzip is equivalent to gzip.
    differ(&["x-gzip"], false, 1000);
    // Section 5.6.3: a tab is white space, like a space.
    differ(&["br,\tgzip"], false, 1000);
    differ(&["gzip\t"], false, 1000);
    differ(&["gzip;\tq=1"], false, 1000);
    differ(&["gzip;q=1\t, br"], false, 1000);
    // Section 5.3: the lines of a header are one list.
    differ(&["br", "gzip"], false, 1000);
    // Section 5.6.1: only a comma ends an entry. nginx looks no further than the first
    // text "gzip" after a comma or a space, also if that is the start of another name.
    differ(&["gzip2, gzip"], false, 1000);

    // The grammar of section 12.5.3 has none of these headers, and the RFC does not say
    // what to do with one. accept.rs takes only what the grammar has, and nginx more.
    differ(&["br gzip"], true, 0);
    differ(&["br;x= gzip"], true, 0);
    differ(&["xgzipgzip"], true, 0);
    differ(&["gzip;"], true, 0);
    differ(&["gzip; "], true, 0);
    differ(&["gzip;q=1 x"], true, 0);
    differ(&["gzip;q=1 ;x=1"], true, 0);
    // The RFC does not say which entry of two counts. Both take the first, but to nginx
    // x-gzip is not one.
    differ(&["x-gzip;q=0, gzip"], true, 0);

    // Both accept gzip here, but RFC 9110 prefers the highest weight, and nginx does not
    // look at another entry.
    let lines = ["gzip;q=0.5, identity"];
    assert!(nginx_accepts_gzip(&lines));
    assert_eq!(parse(&lines), [500, 0, 0, 0, 1000]);
    // Neither follows the RFC here: any coding is acceptable without a header.
    assert!(!nginx_accepts_gzip(&[]));
    assert_eq!(parse(&[])[0], 0);
}

/// Tries all headers of up to five of these pieces. Fails if accept.rs or the list above
/// changes: a header on which the two do not agree must have one of the causes there.
#[test]
fn there_are_no_other_differences_with_nginx() {
    const PIECES: [&str; 12] = [
        "gzip", "x-gzip", "br", "*", ",", ";", " ", "\t", "q=1", "q=0", ".5", "x",
    ];
    const LONGEST: u32 = 5;

    fn agree(line: &str) -> bool {
        nginx_accepts_gzip(&[line]) == (gzip(line) > 0)
    }

    fn has_known_cause(line: &str) -> bool {
        // Without tabs, x-gzip and "*", does nginx agree?
        let line = line
            .replace('\t', " ")
            .replace("x-gzip", "gzip")
            .replace('*', "x");
        if agree(&line) {
            return true;
        }
        // The first entry with "gzip" where nginx looks for it.
        let entry = line
            .split(',')
            .find(|entry| {
                entry.starts_with("gzip") || entry.contains(" gzip") || entry.contains("gzipgzip")
            })
            .unwrap();
        let (name, weight) = entry.split_once(';').unwrap_or((entry, "q=1"));
        name.trim() != "gzip"
            || weight.trim().is_empty()
            || weight.trim().split_once(' ').is_some_and(|(weight, _)| {
                // What comes before the space is a weight that both accept.
                let entry = format!("gzip;{weight}");
                agree(&entry) && gzip(&entry) > 0
            })
    }

    let mut differences = 0;
    for length in 0..=LONGEST {
        for mut number in 0..PIECES.len().pow(length) {
            let mut line = String::new();
            for _ in 0..length {
                line += PIECES[number % PIECES.len()];
                number /= PIECES.len();
            }
            if !agree(&line) {
                differences += 1;
                assert!(has_known_cause(&line), "{line:?}");
            }
        }
    }
    assert!(differences > 1000, "{differences}");
}

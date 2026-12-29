// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What tools/offline-replay.py asks: the choice of src/choose.rs for a bucket of requests.
//!
//! This holds no rule of its own. The modules below are those of the server, so the replay
//! follows a change of the table by itself. It has no dependencies, so plain rustc builds it.
//!
//! The first line of the output names the load steps, the second the codings in the order
//! for near-ties. Then every line of the input is one question, of fields with a tab between:
//! prefer, the codings of the site, those of the client (both with commas, or "-" for none),
//! the size in bytes or "unknown", the step and the Content-Type. The answer is
//! "plain type", "plain client" or "coding level class nanoseconds bytes".

#[path = "../../../src/accept.rs"]
#[expect(dead_code, reason = "only the weights of a header are needed")]
mod accept;
#[path = "../../../src/choose.rs"]
#[expect(dead_code, reason = "only the table and its costs are needed")]
mod choose;
#[path = "../../../src/types.rs"]
mod types;

use std::io::{self, BufRead, Write};
use std::process::ExitCode;

use choose::{COSTS, Choice, Coding, Cost, Prefer, STEPS, Settings, Table};

/// A table that answers the size class of a body as its gzip level, less one. So the
/// boundaries of the classes are those of src/choose.rs and not a copy of them.
fn classes() -> Table {
    let count = COSTS.first().map_or(0, |cost| cost.bytes.len());
    let probes: Vec<Cost> = (0..count)
        .map(|class| {
            let mut probe = Cost {
                choice: Choice {
                    coding: Coding::Gzip,
                    level: class as i8 + 1,
                },
                nanoseconds: COSTS[0].nanoseconds,
                bytes: COSTS[0].bytes,
            };
            probe.nanoseconds.fill(1);
            probe.bytes.fill(1_000_000);
            probe.bytes[class] = 1;
            probe
        })
        .collect();
    let settings = Settings {
        codings: &[Coding::Gzip],
        gzip: 1..=count as i8,
        ..Settings::default()
    };
    Table::with_costs(&settings, &probes)
}

fn coding(name: &str) -> Option<Coding> {
    Coding::ALL.into_iter().find(|coding| coding.name() == name)
}

fn list(field: &str) -> Vec<&str> {
    field.split(',').filter(|name| *name != "-").collect()
}

fn answer(line: &str, classes: &Table) -> Option<String> {
    let fields: Vec<&str> = line.split('\t').collect();
    let [prefer, site, client, size, step, kind] = fields[..] else {
        return None;
    };
    if !types::compresses_well(kind.as_bytes()) {
        return Some("plain type".into());
    }
    let prefer = match prefer {
        "smaller" => Prefer::Smaller,
        "balanced" => Prefer::Balanced,
        "faster" => Prefer::Faster,
        _ => return None,
    };
    let codings = list(site)
        .into_iter()
        .map(coding)
        .collect::<Option<Vec<_>>>()?;
    let size = match size {
        "unknown" => None,
        size => Some(size.parse::<u64>().ok()?),
    };
    let step = step.parse::<usize>().ok().filter(|step| *step < STEPS)?;
    let header = list(client).join(", ");
    let weights = if header.is_empty() {
        accept::weights([b"identity".as_slice()])
    } else {
        accept::weights([header.as_bytes()])
    };
    let table = Table::new(&Settings {
        codings: &codings,
        prefer,
        ..Settings::default()
    });
    let Some(choice) = table.choose(&weights, size, step) else {
        return Some("plain client".into());
    };
    let gzip = accept::weights([b"gzip".as_slice()]);
    let class = usize::try_from(classes.choose(&gzip, size, 0)?.level - 1).ok()?;
    let cost = COSTS.iter().find(|cost| cost.choice == choice)?;
    Some(format!(
        "{} {} {class} {} {}",
        choice.coding.name(),
        choice.level,
        cost.nanoseconds[class],
        cost.bytes[class],
    ))
}

fn main() -> ExitCode {
    let mut output = io::stdout().lock();
    let names: Vec<&str> = Coding::ALL.into_iter().map(Coding::name).collect();
    let mut ok = writeln!(output, "steps {STEPS}\ncodings {}", names.join(" ")).is_ok();
    let classes = classes();
    for line in io::stdin().lock().lines() {
        let Some(found) = line.ok().and_then(|line| answer(&line, &classes)) else {
            eprintln!("replay-choose: a question that it cannot answer");
            return ExitCode::FAILURE;
        };
        ok &= writeln!(output, "{found}").is_ok();
    }
    if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

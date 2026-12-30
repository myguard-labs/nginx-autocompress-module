// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What one body costs with each coding and level, with the module's own compressors.
//! ci/tools/measure-costs.py builds and runs it, and writes what belongs to the figures.
//!
//!     codec-costs RUNS MILLISECONDS DIR CODING:LEVEL...
//!
//! DIR has a directory for each class with its documents. As in src/filter.rs,
//! the window fits the length of the body if that is known, and a compressor is used again if
//! it can be. The buffers are not those of nginx: the compressor gets a body of known length
//! whole and one of unknown length in two halves, and it writes into a buffer of 16 KiB, where
//! the filter has buffers of 4 KiB by default. The time is the CPU time of this thread, the
//! best of RUNS runs of at least MILLISECONDS, after two bodies to warm up.

#[path = "../../src/codec/mod.rs"]
#[allow(dead_code, reason = "only the compressors are used")]
mod codec;

use std::fs;
use std::hint::black_box;
use std::path::PathBuf;

use codec::{Codec, Encoder, Kind, Op, Wrapper};
use rustix::time::{ClockId, clock_gettime};

/// The room for the output of one step.
const PIECE: usize = 16 * 1024;
const SIZES: [usize; 5] = [1024, 4096, 16384, 65536, 262144];
/// The body of unknown length, which only zstd is told about differently.
const UNKNOWN: usize = 16384;

fn seconds() -> f64 {
    let time = clock_gettime(ClockId::ThreadCPUTime);
    time.tv_sec as f64 + time.tv_nsec as f64 * 1e-9
}

struct Body<'a> {
    kind: Kind,
    data: &'a [u8],
    known: bool,
    encoder: Encoder,
    piece: Vec<u8>,
}

impl Body<'_> {
    /// Compresses the body once and returns the bytes that it takes.
    fn compress(&mut self) -> usize {
        if self.encoder.can_reset(true) {
            self.encoder.reset();
        } else {
            self.encoder = Encoder::new(self.kind).expect("no compressor");
        }
        let mut written = 0;
        let data = self.data;
        if self.known {
            let length = data.len() as u64;
            self.encoder.set_length(length).expect("length refused");
            written += self.feed(data, Op::End);
        } else {
            // A part without the end, as an upstream delivers it.
            let (first, rest) = data.split_at(data.len() / 2);
            written += self.feed(first, Op::Run);
            written += self.feed(rest, Op::End);
        }
        written
    }

    fn feed(&mut self, mut input: &[u8], op: Op) -> usize {
        let mut written = 0;
        loop {
            let step = self
                .encoder
                .step(input, &mut self.piece, op)
                .expect("compression failed");
            black_box(&self.piece[..step.written]);
            written += step.written;
            input = &input[step.read..];
            if step.done {
                return written;
            }
        }
    }
}

/// Microseconds of CPU time and the bytes.
fn measure(body: &mut Body, runs: u32, milliseconds: f64) -> (f64, usize) {
    let bytes = body.compress();
    body.compress();
    let mut best = f64::MAX;
    for _ in 0..runs {
        let start = seconds();
        let mut bodies = 0u32;
        let took = loop {
            black_box(body.compress());
            bodies += 1;
            let took = seconds() - start;
            if took >= milliseconds / 1000.0 {
                break took;
            }
        };
        best = best.min(took / f64::from(bodies));
    }
    (best * 1e6, bytes)
}

fn kind(coding: &str, level: i32) -> Kind {
    let (codec, wrapper, window) = match coding {
        "gzip" => (Codec::Gzip, Wrapper::Gzip, 15),
        "zstd" => (Codec::Zstd, Wrapper::None, 19),
        "br" => (Codec::Brotli, Wrapper::None, 19),
        _ => panic!("no such coding: {coding}"),
    };
    Kind {
        codec,
        wrapper,
        level,
        window,
    }
}

fn entries(path: &PathBuf) -> Vec<PathBuf> {
    let mut found: Vec<_> = fs::read_dir(path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()))
        .map(|entry| entry.expect("unreadable directory").path())
        .collect();
    found.sort();
    found
}

fn main() {
    let mut arguments = std::env::args().skip(1);
    let mut next = || arguments.next().expect("too few arguments");
    let runs: u32 = next().parse().expect("RUNS is a number");
    let milliseconds: f64 = next().parse().expect("MILLISECONDS is a number");
    let root = PathBuf::from(next());
    let options: Vec<(String, i32)> = arguments
        .map(|option| {
            let (coding, level) = option.split_once(':').expect("CODING:LEVEL");
            (coding.to_owned(), level.parse().expect("LEVEL is a number"))
        })
        .collect();

    println!("coding,level,known,class,file,size,us,out,mem");
    for class in entries(&root) {
        let name = class.file_name().expect("a name").to_string_lossy();
        for file in entries(&class) {
            let document = fs::read(&file).expect("unreadable document");
            let file = file.file_name().expect("a name").to_string_lossy();
            for size in SIZES {
                let at = (document
                    .len()
                    .checked_sub(size)
                    .expect("document too short")
                    / 3)
                .min(8192);
                let data = &document[at..at + size];
                for (coding, level) in &options {
                    let unknown = coding == "zstd" && size == UNKNOWN;
                    for known in [true, false] {
                        if !known && !unknown {
                            continue;
                        }
                        let mut fitted = kind(coding, *level);
                        let mut length = None;
                        if known {
                            fitted.fit(&mut length, size, true);
                        }
                        let mut body = Body {
                            kind: fitted,
                            data,
                            known,
                            encoder: Encoder::new(fitted).expect("no compressor"),
                            piece: vec![0; PIECE],
                        };
                        let (us, out) = measure(&mut body, runs, milliseconds);
                        println!(
                            "{coding},{level},{},{name},{file},{size},{us:.2},{out},{}",
                            u8::from(known),
                            body.encoder.size()
                        );
                    }
                }
            }
        }
    }
}

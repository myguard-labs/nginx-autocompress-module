// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The rules at the head of src/codec/mod.rs, as tests that every compressor goes
//! through. `check()` is the test; broken compressors prove that it notices.

use flate2::{Decompress, FlushDecompress, Status};

use crate::codec::{CodecError, Encoder, Kind, Op, Step};
use crate::{LEVELS, WINDOWS, gzip_kind, noise, text, zlib_kind};

/// More than an empty flush may write: a header and one empty block.
const EMPTY_FLUSH: usize = 16;
/// Room for all that an operation in these tests writes.
pub const AMPLE: usize = 1 << 17;
/// More steps than any of them takes, also at one byte each.
const MOST_STEPS: usize = 100_000;

pub type Outcome = Result<Step, CodecError>;

/// `Encoder::step()`, or a broken one.
pub trait Codec: FnMut(&[u8], &mut [u8], Op) -> Outcome {}
impl<F: FnMut(&[u8], &mut [u8], Op) -> Outcome> Codec for F {}

/// Repeats one operation until it is done, as a caller must, with a new buffer of `room`
/// bytes for every step. Adds the output to `packed`; returns the number of steps.
fn run(
    codec: &mut impl Codec,
    mut input: &[u8],
    room: usize,
    op: Op,
    packed: &mut Vec<u8>,
) -> usize {
    let mut out = vec![0; room];
    for steps in 1..=MOST_STEPS {
        let step = match codec(input, &mut out, op) {
            Ok(step) => step,
            Err(error) => panic!("the compressor fails: {error:?}"),
        };
        assert!(step.written <= room, "more written than there is room");
        assert!(step.read <= input.len(), "more read than there is input");
        input = &input[step.read..];
        packed.extend_from_slice(&out[..step.written]);
        if step.done {
            assert!(input.is_empty(), "done with input left");
            return steps;
        }
        assert!(step.read + step.written != 0, "no progress");
    }
    panic!("never done");
}

/// A body in pieces, each with the operation on it.
type Plan<'a> = &'a [(&'a [u8], Op)];

/// Goes through the plan with a buffer of `room(n)` bytes for operation n. `unpack` gives
/// what there is in the output so far, and whether it is complete. Returns for each
/// operation the length of its output and the number of steps.
fn go_through(
    codec: &mut impl Codec,
    unpack: impl Fn(&[u8]) -> (Vec<u8>, bool),
    prologue: usize,
    plan: Plan,
    room: impl Fn(usize) -> usize,
) -> Vec<(usize, usize)> {
    let (mut plain, mut packed) = (Vec::new(), Vec::new());
    let mut flushed = true;
    let mut results = Vec::new();
    for (n, &(input, op)) in plan.iter().enumerate() {
        let before = packed.len();
        let steps = run(codec, input, room(n), op, &mut packed);
        plain.extend_from_slice(input);
        let written = packed.len() - before;
        // Also when a step only reads: done says that nothing is waiting.
        assert!(packed.len() >= prologue, "done without all of the prologue");
        if op != Op::Run {
            let ended = op == Op::End;
            assert!(
                unpack(&packed) == (plain.clone(), ended),
                "{op:?} is incomplete"
            );
        }
        if op == Op::Flush && flushed && input.is_empty() {
            let first = if before == 0 { prologue } else { 0 };
            assert!(
                written < first + EMPTY_FLUSH,
                "an empty flush wrote {written} bytes"
            );
        }
        flushed = op == Op::Flush || (flushed && input.is_empty());
        results.push((written, steps));
    }
    results
}

/// Fails if the compressors that `new` makes break a rule.
pub fn check<C: Codec>(new: impl Fn() -> C, unpack: impl Fn(&[u8]) -> (Vec<u8>, bool)) {
    check_behind(0, new, unpack);
}

/// The same for a compressor that starts with a prologue of this many bytes.
pub fn check_behind<C: Codec>(
    prologue: usize,
    new: impl Fn() -> C,
    unpack: impl Fn(&[u8]) -> (Vec<u8>, bool),
) {
    let (text, noise) = (text(), noise(5000));
    for body in [&text[..0], &text[..1], &text[..5000], &noise] {
        let (first, rest) = body.split_at(body.len() / 3);
        let plans: [Plan; 4] = [
            &[(body, Op::End)],
            &[
                (first, Op::Run),
                (rest, Op::Run),
                (&[], Op::Run),
                (&[], Op::End),
            ],
            &[
                (first, Op::Flush),
                (&[], Op::Flush),
                (rest, Op::Flush),
                (&[], Op::End),
            ],
            &[
                (&[], Op::Flush),
                (first, Op::Run),
                (&[], Op::Flush),
                (rest, Op::End),
            ],
        ];
        for plan in plans {
            let ample = go_through(&mut new(), &unpack, prologue, plan, |_| AMPLE);
            for room in [1, 7] {
                go_through(&mut new(), &unpack, prologue, plan, |_| room);
            }
            // Every buffer as large as the output that goes into it. With less room than
            // before, libzstd can write a few bytes more: then another round.
            let last = plan.len() - 1;
            let mut sizes = ample;
            let (size, steps) = loop {
                let exact = go_through(&mut new(), &unpack, prologue, plan, |n| sizes[n].0.max(1));
                if exact[last].0 <= sizes[last].0 {
                    break exact[last];
                }
                sizes = exact;
            };
            assert!(
                steps == 1,
                "{steps} steps for the end, which fits in {size} bytes"
            );
        }
    }
}

/// Unpacks as much of a gzip member as there is.
fn gunzip_so_far(packed: &[u8]) -> (Vec<u8>, bool) {
    unpack_so_far(Decompress::new_gzip(15), packed)
}

/// The same for deflate, with zlib's header and checksum.
fn unzlib_so_far(packed: &[u8]) -> (Vec<u8>, bool) {
    unpack_so_far(Decompress::new_with_window_bits(true, 15), packed)
}

fn unpack_so_far(mut decoder: Decompress, packed: &[u8]) -> (Vec<u8>, bool) {
    let mut plain = Vec::with_capacity(AMPLE);
    let status = decoder.decompress_vec(packed, &mut plain, FlushDecompress::Sync);
    let status = status.expect("damaged output");
    assert_eq!(
        decoder.total_in(),
        packed.len() as u64,
        "data after the end"
    );
    (plain, status == Status::StreamEnd)
}

fn gzip(level: i32, window: u8) -> impl Codec {
    encoder(gzip_kind(level, window))
}

fn encoder(kind: Kind) -> impl Codec {
    let mut encoder = Encoder::new(kind).expect("no memory");
    move |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op)
}

/// Fails without `Tail` in src/codec/gzip.rs: a flush into 1 byte never ends.
#[test]
fn gzip_and_deflate_keep_the_rules() {
    for level in LEVELS {
        for window in WINDOWS {
            check(|| gzip(level, window), gunzip_so_far);
        }
        // The same compressor with another wrapper: the ends of the range will do.
        for window in [9, 15] {
            check(|| encoder(zlib_kind(level, window)), unzlib_so_far);
        }
    }
}

/// Fails if `reset` keeps the end of a flush that found too little room.
#[test]
fn a_reset_forgets_an_unfinished_flush() {
    let plain = &text()[..5000];
    let mut encoder = Encoder::new(gzip_kind(6, 15)).expect("no memory");
    let mut out = [0];
    let step = encoder.step(plain, &mut out, Op::Flush).unwrap();
    assert!(!step.done);
    encoder.reset();
    let mut codec = |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op);
    go_through(&mut codec, gunzip_so_far, 0, &[(plain, Op::End)], |_| AMPLE);
}

/// Writes one byte at every step, and says no more about it.
#[test]
#[should_panic(expected = "never done")]
fn a_compressor_that_is_never_done_is_noticed() {
    let step = |input: &[u8], out: &mut [u8], _| {
        out[0] = 0;
        Ok(Step {
            read: input.len(),
            written: 1,
            done: false,
        })
    };
    check(|| step, gunzip_so_far);
}

#[test]
#[should_panic(expected = "no progress")]
fn a_compressor_that_makes_no_progress_is_noticed() {
    let step = |_: &[u8], _: &mut [u8], _| {
        Ok(Step {
            read: 0,
            written: 0,
            done: false,
        })
    };
    check(|| step, gunzip_so_far);
}

#[test]
#[should_panic(expected = "the compressor fails: CodecError(\"broken\")")]
fn a_compressor_that_fails_is_noticed() {
    check(
        || |_: &[u8], _: &mut [u8], _| Err(CodecError("broken")),
        gunzip_so_far,
    );
}

/// gzip with another opinion on when an operation is done.
fn gzip_but(done: impl Fn(Op, Step, usize) -> bool) -> impl Codec {
    let mut codec = gzip(6, 15);
    move |input: &[u8], out: &mut [u8], op| {
        let step = codec(input, out, op)?;
        let done = done(op, step, out.len());
        Ok(Step { done, ..step })
    }
}

#[test]
#[should_panic(expected = "is incomplete")]
fn a_flush_that_is_done_too_early_is_noticed() {
    check(
        || gzip_but(|op, step, _| step.done || (op == Op::Flush && step.read == 0)),
        gunzip_so_far,
    );
}

/// Ends every operation after one byte, and has a prologue of two.
#[test]
#[should_panic(expected = "done without all of the prologue")]
fn a_prologue_that_is_still_waiting_is_noticed() {
    let step = |input: &[u8], out: &mut [u8], _| {
        out[0] = 0;
        Ok(Step {
            read: input.len(),
            written: 1,
            done: true,
        })
    };
    check_behind(2, || step, |_| (Vec::new(), true));
}

#[test]
#[should_panic(expected = "steps for the end")]
fn an_end_that_needs_a_step_too_many_is_noticed() {
    check(
        || gzip_but(|op, step, room| step.done && (op != Op::End || step.written < room)),
        gunzip_so_far,
    );
}

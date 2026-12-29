// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/codec/with_dictionary.rs, and of the windows in
//! src/codec/dictionary.rs. The decoder is that of libzstd.

use std::cell::RefCell;

use sha2::{Digest, Sha256};
use zstd_safe::zstd_sys::{
    ZSTD_CCtx_refCDict, ZSTD_CCtx_setParameter, ZSTD_cParameter, ZSTD_compress2, ZSTD_createCCtx,
    ZSTD_createCDict_advanced, ZSTD_customMem, ZSTD_dictContentType_e, ZSTD_dictLoadMethod_e,
    ZSTD_estimateCDictSize, ZSTD_freeCCtx, ZSTD_freeCDict, ZSTD_getCParams, ZSTD_isError,
};
use zstd_safe::{
    DCtx, DParameter, DictContentType, FrameHeader, FrameHeaderStatus, get_error_name,
    get_frame_header,
};

use crate::cache::{self, Compressor, idle};
use crate::codec::dictionary::Dictionary;
use crate::codec::{Codec, CodecError, Encoder, Kind, Op, PROLOGUE, Wrapper};
use crate::contract::{AMPLE, Outcome, check, check_behind};
use crate::undcb::undcb;
use crate::zstd::unpack_with;
use crate::{Cut, feed, finish, noise, put, step, text};

/// 1 KiB, made with `zstd --train`.
const TRAINED: &[u8] = include_bytes!("../trained.dict");

/// Representative levels from the libzstd range.
const LEVELS: [i32; 9] = [-7, -1, 1, 3, 5, 7, 13, 17, 19];

fn kind(wrapper: Wrapper, level: i32, window: u8) -> Kind {
    Kind {
        codec: Codec::ZstdDictionary,
        wrapper,
        level,
        window,
    }
}

fn encoder(dictionary: &Dictionary, level: i32, window: u8) -> Encoder {
    let wrapper = match dictionary.hash() {
        Some(_) => Wrapper::Dcz,
        None => Wrapper::None,
    };
    Encoder::new(kind(wrapper, level, window)).expect("no compressor")
}

fn dcz(bytes: &[u8]) -> Dictionary {
    Dictionary::dcz(bytes.to_vec(), Sha256::digest(bytes).into())
}

fn prepared(dictionary: Dictionary, levels: &[i32]) -> Dictionary {
    for level in levels {
        let made = dictionary.prepare(*level, usize::MAX);
        assert!(matches!(made, Ok(Some(_))), "{made:?}");
    }
    dictionary
}

/// Unpacks as much of a dcz body as there is, as a browser that has this dictionary.
fn try_dcz(packed: &[u8], dictionary: &[u8]) -> Result<(Vec<u8>, bool), &'static str> {
    let mut prologue = b"\x5e\x2a\x4d\x18\x20\0\0\0".to_vec();
    prologue.extend_from_slice(&Sha256::digest(dictionary));
    let (start, frame) = packed.split_at(packed.len().min(PROLOGUE));
    if !prologue.starts_with(start) {
        return Err("another dictionary");
    }
    unpack_with(decoder(dictionary, DictContentType::RawContent), frame)
}

fn undcz(packed: &[u8], dictionary: &[u8]) -> (Vec<u8>, bool) {
    try_dcz(packed, dictionary).expect("damaged output")
}

/// One prepared for dcb.
fn dcb(bytes: &[u8]) -> Dictionary {
    let dictionary = dcz(bytes);
    let made = dictionary.prepare_brotli(usize::MAX);
    assert!(matches!(made, Ok(Some(1..))), "{made:?}");
    dictionary
}

fn dcb_kind(level: i32, window: u8) -> Kind {
    Kind {
        codec: Codec::BrotliDictionary,
        ..kind(Wrapper::Dcb, level, window)
    }
}

/// The same for a plain zstd body.
fn unzstd(packed: &[u8], dictionary: &[u8]) -> (Vec<u8>, bool) {
    let decoder = decoder(dictionary, DictContentType::Auto);
    unpack_with(decoder, packed).expect("damaged output")
}

fn decoder(dictionary: &[u8], content: DictContentType) -> DCtx<'static> {
    let mut decoder = DCtx::create();
    decoder.set_parameter(DParameter::WindowLogMax(23)).unwrap();
    decoder
        .load_dictionary_advanced(dictionary, content)
        .unwrap();
    decoder
}

fn header(frame: &[u8]) -> FrameHeader {
    match get_frame_header(frame) {
        Ok(FrameHeaderStatus::Complete(header)) => header,
        other => panic!("{other:?}"),
    }
}

/// Fails if `step` writes a part of the prologue a second time, or takes the end for done
/// while there is more of it.
#[test]
fn a_body_with_a_dictionary_keeps_the_rules() {
    let words = &text()[..30_000];
    for (level, window) in LEVELS
        .iter()
        .flat_map(|level| [10, 19].map(|w| (*level, w)))
    {
        let new = |dictionary| {
            let mut encoder = encoder(dictionary, level, window);
            encoder.set_dictionary(dictionary).unwrap();
            move |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op)
        };
        let not_prepared = dcz(words);
        check_behind(PROLOGUE, || new(&not_prepared), |out| undcz(out, words));
        let of_words = prepared(dcz(words), &[level]);
        check_behind(PROLOGUE, || new(&of_words), |out| undcz(out, words));
        let trained = prepared(Dictionary::plain(TRAINED.into()), &[level]);
        check(|| new(&trained), |out| unzstd(out, TRAINED));
    }
}

/// The same for dcb. Fails if `Encoder` gives a call to the wrong compressor, too.
#[test]
fn a_dcb_body_keeps_the_rules() {
    let words = &text()[..30_000];
    let dictionary = dcb(words);
    for (level, window) in [(5, 10), (6, 19), (10, 10), (10, 19)] {
        let new = || {
            let mut encoder = Encoder::new(dcb_kind(level, window)).unwrap();
            encoder.set_dictionary(&dictionary).unwrap();
            move |input: &[u8], out: &mut [u8], op| encoder.step(input, out, op)
        };
        check_behind(36, new, |out| undcb(out, words).expect("damaged output"));
    }
}

/// Fails if a dictionary without a table for dcb gives a body, one that no client could read, or
/// if a compressor takes the dictionary of the other coding or a start that is not its own.
#[test]
fn dcb_needs_its_own_preparation() {
    let bytes = noise(5000);
    let mut encoder = Encoder::new(dcb_kind(5, 19)).unwrap();
    for other in [
        dcz(&bytes),
        prepared(dcz(&bytes), &[5]),
        Dictionary::plain(bytes.clone()),
    ] {
        assert!(other.brotli().is_none());
        assert!(encoder.set_dictionary(&other).is_err());
        assert!(encoder.step(&bytes, &mut [0; 100], Op::End).is_err());
    }
    let plain = Dictionary::plain(bytes.clone());
    assert_eq!(plain.prepare_brotli(usize::MAX), Ok(None), "it has no hash");
    assert_eq!(dcz(&bytes).prepare_brotli(20_000), Ok(None), "no room");
    let once = dcb(&bytes);
    assert_eq!(once.prepare_brotli(0), Ok(Some(0)), "made twice");
    for wrapper in [Wrapper::Dcz, Wrapper::None] {
        let wrong = Kind {
            wrapper,
            ..dcb_kind(5, 19)
        };
        assert!(Encoder::new(wrong).is_err());
    }
    assert!(Encoder::new(kind(Wrapper::Dcb, 5, 19)).is_err());
}

/// Fails if an idle compressor for dcb is kept, which would hold the dictionary of a
/// configuration that is gone.
#[test]
fn a_compressor_for_dcb_is_not_kept() {
    let bytes = noise(5000);
    let dictionary = dcb(&bytes);
    for ended in [false, true] {
        let (mut compressor, used) = take(dcb_kind(5, 19));
        assert!(!used);
        compressor.encoder.set_dictionary(&dictionary).unwrap();
        let op = if ended { Op::End } else { Op::Run };
        let (step, packed) = step(&mut compressor, &bytes, AMPLE, op);
        assert!(step.done);
        let expected = if ended { &bytes[..] } else { &[] };
        assert_eq!(undcb(&packed, &bytes), Ok((expected.to_vec(), ended)));
        put(compressor, ended);
        assert_eq!((idle(), cache::memory()), (0, 0));
    }
}

/// Fails if the room for a dcb body leaves out the 36 bytes before the data (RFC 9842,
/// section 4: four bytes and the SHA-256).
#[test]
fn the_room_for_a_dcb_body_has_its_prologue() {
    for length in [0, 1, 1000, 100_000] {
        let brotli = Kind {
            codec: Codec::Brotli,
            wrapper: Wrapper::None,
            ..dcb_kind(5, 19)
        };
        let room = dcb_kind(5, 19).most_output(length);
        assert_eq!(room - brotli.most_output(length), 4 + 32, "{length} bytes");

        let body = noise(length);
        let mut encoder = Encoder::new(dcb_kind(5, 19)).unwrap();
        encoder.set_dictionary(&dcb(TRAINED)).unwrap();
        let packed = finish(&mut encoder, &body, 1024);
        assert!(packed.len() <= room, "{length} bytes: {}", packed.len());
        assert_eq!(undcb(&packed, TRAINED), Ok((body, true)));
    }
}

/// Fails if `step` takes a flush for done while a part of the prologue is waiting. libzstd
/// does: with nothing to compress it has nothing to write, however small the room is. The
/// test above cannot see that, because a cut prologue unpacks to nothing too.
#[test]
fn an_empty_flush_is_done_after_the_prologue() {
    let words = &text()[..30_000];
    let magic = b"\x5e\x2a\x4d\x18\x20\0\0\0";
    let prologue = [&magic[..], &Sha256::digest(words)].concat();
    for dictionary in [dcz(words), prepared(dcz(words), &[3])] {
        for room in [0, 1, 7, 39] {
            let mut encoder = encoder(&dictionary, 3, 17);
            encoder.set_dictionary(&dictionary).unwrap();
            let (mut packed, mut out) = (Vec::new(), [0; PROLOGUE]);
            // The last step is for the case without room, which gets no further.
            for (turn, room) in [room; PROLOGUE].into_iter().chain([PROLOGUE]).enumerate() {
                let step = encoder.step(&[], &mut out[..room], Op::Flush).unwrap();
                packed.extend_from_slice(&out[..step.written]);
                let case = format!("room {room}, step {turn}: {step:?}");
                assert_eq!(step.done, packed.len() >= PROLOGUE, "{case}");
                if step.done {
                    break;
                }
                assert_eq!(step.written, room, "{case}");
            }
            assert_eq!(packed, prologue, "room {room}");
        }
    }
}

/// The rules with one compressor for all bodies, and with another dictionary each time.
#[test]
fn a_reused_compressor_with_a_dictionary_keeps_the_rules() {
    let text = text();
    let (words, other) = (&text[..30_000], noise(20_000));
    for level in LEVELS {
        let dictionary = prepared(dcz(words), &[level]);
        let others = [dcz(&other), prepared(dcz(&other), &[level])];
        let encoder = RefCell::new(encoder(&dictionary, level, 19));
        let count = RefCell::new(0);
        let new = || {
            let mut used = encoder.borrow_mut();
            used.reset();
            used.set_dictionary(&others[*count.borrow() % 2]).unwrap();
            *count.borrow_mut() += 1;
            // Cut off in the prologue, or behind it.
            for room in [9, 100].into_iter().take(1 + *count.borrow() / 2 % 2) {
                assert!(
                    !used
                        .step(&text, &mut vec![0; room], Op::Flush)
                        .unwrap()
                        .done
                );
            }
            used.reset();
            used.set_dictionary(&dictionary).unwrap();
            |input: &[u8], out: &mut [u8], op| -> Outcome {
                encoder.borrow_mut().step(input, out, op)
            }
        };
        check_behind(PROLOGUE, new, |out| undcz(out, words));
    }
}

fn take(kind: Kind) -> (Compressor, bool) {
    cache::take(kind, usize::MAX).expect("no compressor")
}

/// The output of a compressor that no response used before.
fn fresh(kind: Kind, dictionary: &Dictionary, body: &[u8], how: Cut) -> Vec<u8> {
    let (mut compressor, used) = take(kind);
    assert!(!used);
    compressor.encoder.set_dictionary(dictionary).unwrap();
    let (packed, ended) = feed(&mut compressor, body, how);
    assert!(ended);
    packed
}

const WHOLE: Cut = Cut {
    piece: usize::MAX,
    op: Op::Run,
    finish: true,
    room: 1 << 18,
    calls: usize::MAX,
};

/// Two bodies in turn through one compressor, each with a dictionary of its own, and between
/// them a step without one, which must fail. For all pairs of three dictionaries, and with the
/// first body cut off at many places. The output of the second must be that of a new
/// compressor to the byte, and only the right dictionary may unpack it.
///
/// Fails without `disable_dictionary` and `ready` in `reset`, or if `set_dictionary` leaves
/// an old dictionary where it is.
#[test]
fn a_dictionary_is_never_used_for_another_body() {
    let noise = noise(90_000);
    let text = text();
    // Of the same size, so that a wrong one does not fail by its length.
    let parts: Vec<&[u8]> = noise.chunks(30_000).collect();
    // From every dictionary something, or a wrong one would do no harm.
    let mut body = text[..20_000].to_vec();
    for part in &parts {
        body.extend_from_slice(&part[7000..12_000]);
    }
    let cuts = [
        (0, usize::MAX, Op::Run, false, 0, 1),
        (0, usize::MAX, Op::Run, true, 1 << 18, 9),
        (5000, usize::MAX, Op::Run, false, 7, 3),
        (5000, 777, Op::Flush, false, 1 << 18, usize::MAX),
        (35_000, 3000, Op::Run, false, 1024, usize::MAX),
        (35_000, 3000, Op::Flush, false, 1024, 12),
        (35_000, 3000, Op::Run, true, 1 << 18, usize::MAX),
    ];
    for level in [1, 3, 5, 7, 13, 19] {
        for wrapper in [Wrapper::Dcz, Wrapper::None] {
            let is_dcz = wrapper == Wrapper::Dcz;
            let dictionaries: Vec<_> = parts
                .iter()
                .enumerate()
                .map(|(n, part)| match (is_dcz, n) {
                    // Not prepared, for the other way that libzstd has.
                    (true, 2) => dcz(part),
                    (true, _) => prepared(dcz(part), &[level]),
                    _ => prepared(Dictionary::plain(part.to_vec()), &[level]),
                })
                .collect();
            let kind = kind(wrapper, level, 17);
            let expected: Vec<_> = dictionaries
                .iter()
                .map(|dictionary| fresh(kind, dictionary, &body, WHOLE))
                .collect();
            for (n, packed) in expected.iter().enumerate() {
                for (other, part) in parts.iter().enumerate() {
                    let frame = &packed[if is_dcz { PROLOGUE } else { 0 }..];
                    let decoder = decoder(part, DictContentType::RawContent);
                    let unpacked = unpack_with(decoder, frame);
                    let right = unpacked == Ok((body.clone(), true));
                    assert_eq!(right, n == other, "level {level}, {n}, {other}");
                    // Only dcz has a checksum, and a plain frame of raw content has
                    // nothing that tells.
                    assert!(right || !is_dcz || unpacked.is_err());
                }
            }

            let mut rounds = 0;
            for (first, before) in dictionaries.iter().enumerate() {
                for (next, after) in dictionaries.iter().enumerate() {
                    for (length, piece, op, finish, room, calls) in cuts {
                        let cut = Cut {
                            piece,
                            op,
                            finish,
                            room,
                            calls,
                        };
                        let case = format!("level {level}, {wrapper:?}, {first}, {next}, {cut:?}");
                        let (mut compressor, used) = take(kind);
                        assert_eq!(used, rounds != 0, "{case}");
                        rounds += 1;
                        compressor.encoder.set_dictionary(before).unwrap();
                        let (_, ended) = feed(&mut compressor, &body[..length], cut);
                        put(compressor, ended);

                        // Without a dictionary there is no body at all.
                        let (mut compressor, used) = take(kind);
                        assert!(used, "a compressor was dropped");
                        let mut out = [0; 100];
                        let result = compressor.encoder.step(&body, &mut out, Op::Run);
                        assert!(result.is_err() && out == [0; 100], "{case}: the old one");

                        compressor.encoder.set_dictionary(after).unwrap();
                        let (packed, _) = feed(&mut compressor, &body, WHOLE);
                        assert!(packed == expected[next], "{case}: depends on the past");
                        put(compressor, true);
                    }
                }
            }
            cache::clear();
        }
    }
}

/// Fails if a compressor with a dictionary has the `Codec` of one without, or if `take`
/// ignores the wrapper.
#[test]
fn a_compressor_with_a_dictionary_is_not_used_without() {
    let text = &text()[..20_000];
    let plain = Kind {
        codec: Codec::Zstd,
        ..kind(Wrapper::None, 3, 17)
    };
    let kinds = [plain, kind(Wrapper::None, 3, 17), kind(Wrapper::Dcz, 3, 17)];
    let dictionaries = [
        None,
        Some(prepared(Dictionary::plain(text.into()), &[3])),
        Some(dcz(text)),
    ];
    for (kind, dictionary) in kinds.iter().zip(&dictionaries) {
        let (mut compressor, used) = take(*kind);
        assert!(!used, "{kind:?}");
        // Only the right kind.
        for other in dictionaries.iter().flatten() {
            let same = dictionary
                .as_ref()
                .is_some_and(|own| own.hash() == other.hash());
            assert!(same || compressor.encoder.set_dictionary(other).is_err());
        }
        if let Some(dictionary) = dictionary {
            compressor.encoder.set_dictionary(dictionary).unwrap();
        }
        let (_, packed) = step(&mut compressor, text, AMPLE, Op::End);
        assert_eq!(packed.len() < 200, dictionary.is_some(), "{kind:?}");
        put(compressor, true);
    }
    assert_eq!(idle(), 3);
    let (mut compressor, used) = take(plain);
    let (_, packed) = step(&mut compressor, text, AMPLE, Op::End);
    let unpacked = unpack_with(DCtx::create(), &packed);
    assert!(used && unpacked == Ok((text.to_vec(), true)));
}

/// Fails if a second dictionary silently takes the place of the first one, if a body goes on
/// after its end or after an error, or if a plain body goes without its dictionary.
#[test]
fn a_dictionary_is_for_one_whole_body() {
    let text = &text()[..20_000];
    let dictionary = prepared(dcz(text), &[3]);
    let mut compressor = encoder(&dictionary, 3, 17);
    let mut out = vec![0; AMPLE];
    let none = Err(CodecError("zstd: this body has no dictionary"));
    for length in [None, Some(20_000), Some(3)] {
        assert_eq!(compressor.step(b"", &mut out, Op::End), none);
        compressor.set_dictionary(&dictionary).unwrap();
        assert!(compressor.set_dictionary(&dictionary).is_err());
        if let Some(length) = length {
            compressor.set_length(length).unwrap();
        }
        compressor.step(&text[..1], &mut out, Op::Run).unwrap();
        assert!(compressor.set_dictionary(&dictionary).is_err());
        let result = compressor.step(&text[1..], &mut out, Op::End);
        assert_eq!(result.is_err(), length == Some(3), "{result:?}");
        // The frame is over, so the next one has no dictionary, also without the help of a reset.
        assert_eq!(compressor.step(b"", &mut out, Op::End), none);
        compressor.reset();
    }

    let plain = prepared(Dictionary::plain(text.into()), &[4]);
    let mut compressor = encoder(&plain, 3, 17);
    let expected = Err(CodecError("zstd: the dictionary is not prepared"));
    assert_eq!(compressor.set_dictionary(&plain), expected);
    assert_eq!(compressor.step(b"", &mut out, Op::End), none);

    for wrapper in [Wrapper::Gzip, Wrapper::Zlib] {
        assert!(Encoder::new(kind(wrapper, 3, 17)).is_err());
    }
    for (level, window) in [(20, 17), (3, 9), (3, 24)] {
        assert!(Encoder::new(kind(Wrapper::Dcz, level, window)).is_err());
    }
}

/// Fails if a compressor keeps only a pointer: it is still in use when nginx has dropped
/// the configuration that the dictionary is from. Valgrind and ASan would see it too.
#[test]
fn a_dictionary_can_go_before_the_compressor() {
    let body = &text()[..20_000];
    for levels in [&[][..], &[3]] {
        let dictionary = prepared(dcz(body), levels);
        let mut compressor = encoder(&dictionary, 3, 17);
        compressor.set_dictionary(&dictionary).unwrap();
        drop(dictionary);
        // Takes the place of what was freed.
        let _other: Vec<_> = (0..20).map(|_| noise(20_000)).collect();
        let mut out = vec![0; AMPLE];
        let step = compressor.step(body, &mut out, Op::End).unwrap();
        assert!(step.written < 200, "{levels:?}: {step:?}");
        assert!(undcz(&out[..step.written], body) == (body.to_vec(), true));
    }
}

/// An idle compressor can have larger tables than its next body needs, so more than that
/// response reserved. Fails if the worker takes more than its budget by that, with or without
/// a dictionary: the idle one counts until it is used again.
#[test]
fn a_larger_idle_compressor_stays_within_the_budget() {
    const BUDGET: usize = 12 << 20;
    let small = dcz(&noise(2000));
    let body = noise(300_000);
    for dictionary in [None, Some(&small)] {
        let wrapper = dictionary.map_or(Wrapper::None, Dictionary::wrapper);
        let codec = dictionary.map_or(Codec::Zstd, |_| Codec::ZstdDictionary);
        let (mut larger, mut most) = (0, 0);
        let mut open = Vec::new();
        for turn in 0..200 {
            // Two of three bodies are short. All of a level can have the same compressor.
            let length = [300_000, 1000, 20_000][turn % 3];
            let known = (turn % 4 != 0).then_some(length as u64);
            let kind = Kind {
                codec,
                ..kind(wrapper, [3, 5][turn / 7 % 2], 19)
            };
            let reserved = match dictionary {
                Some(dictionary) => dictionary.most_memory(kind.level, kind.window, known),
                None => kind.most_memory(known),
            };
            let Some(mut share) = cache::reserve(reserved, BUDGET) else {
                open.clear();
                continue;
            };
            let (mut compressor, used) = cache::take(kind, usize::MAX).expect("no compressor");
            let encoder = &mut compressor.encoder;
            if let Some(length) = known {
                encoder.set_length(length).expect("no length");
            }
            if let Some(dictionary) = dictionary {
                encoder.set_dictionary(dictionary).expect("no dictionary");
            }
            encoder
                .step(&body[..length.min(1000)], &mut [0; 4096], Op::Run)
                .expect("compression failed");
            let size = encoder.size();
            share.set(size);
            assert!(used || size <= reserved, "{size} bytes, not {reserved}");
            larger += usize::from(size > reserved);
            let all = cache::in_use() + cache::memory();
            assert!(all <= BUDGET, "turn {turn}: {all} bytes");
            most = most.max(all);
            if turn % 2 == 0 {
                open.push((share, compressor));
            } else {
                drop(share);
                cache::put(compressor, false, BUDGET);
            }
            if open.len() > 2 {
                let (share, compressor) = open.remove(0);
                drop(share);
                cache::put(compressor, false, BUDGET);
            }
        }
        assert!(larger > 0, "no idle compressor was larger");
        assert!(most > BUDGET / 4 * 3, "the budget was never full");
        drop(open);
        cache::clear();
    }
}

/// One dcz body with the window for it, in two steps.
fn pack_dcz(dictionary: &Dictionary, level: i32, body: &[u8], known: bool) -> Vec<u8> {
    let length = known.then_some(body.len() as u64);
    let mut encoder = encoder(dictionary, level, dictionary.window(length, 23));
    if let Some(length) = length {
        encoder.set_length(length).unwrap();
    }
    encoder.set_dictionary(dictionary).unwrap();
    let mut out = vec![0; body.len() + AMPLE];
    let (start, rest) = body.split_at(body.len() / 2);
    let first = encoder.step(start, &mut out, Op::Run).unwrap();
    let second = encoder
        .step(rest, &mut out[first.written..], Op::End)
        .unwrap();
    assert!(first.done && second.done);
    out.truncate(first.written + second.written);
    out
}

/// The window that the module http-zstd takes for a dcz body: `ngx_http_zstd_dcz_window_log`,
/// with `zstd_window_log` or 0.
fn old_window(dictionary: usize, length: Option<u64>, window_log: u8) -> u8 {
    let length = length.map_or(1 << 20, |n| usize::try_from(n).unwrap_or(usize::MAX));
    let required = dictionary.saturating_add(length);
    let mut window = 10;
    while window < 23 && (1 << window) < required {
        window += 1;
    }
    match window_log {
        0 => window,
        most => window.min(most).max(10),
    }
}

/// Fails if the window is another one than that of http-zstd, or not the one in the frame.
#[test]
fn the_window_holds_the_dictionary_and_the_body() {
    let bytes = noise((8 << 20) + 1);
    for size in [
        1,
        1000,
        1024,
        65_535,
        1 << 20,
        (8 << 20) - 1,
        8 << 20,
        (8 << 20) + 1,
    ] {
        let dictionary = Dictionary::dcz(bytes[..size].to_vec(), [0; 32]);
        for length in [0, 1, 24, 25, 1 << 20, 7 << 20, u64::MAX]
            .map(Some)
            .into_iter()
            .chain([None])
        {
            for most in 0..=23 {
                let ours = dictionary.window(length, if most == 0 { 23 } else { most });
                let case = format!("{size} bytes, {length:?}, at most {most}");
                assert_eq!(ours, old_window(size, length, most), "{case}");
            }
        }
    }
    // The body is the start of the dictionary, the farthest that it has to reach.
    for size in [3000, 65_536, 1 << 20, (1 << 20) + 1] {
        let body = &bytes[..2000];
        for dictionary in [dcz(&bytes[..size]), prepared(dcz(&bytes[..size]), &[3])] {
            for known in [true, false] {
                let packed = pack_dcz(&dictionary, 3, body, known);
                let case = format!("{size} bytes, {known}");
                assert!(packed.len() < 150, "{case}: {} bytes", packed.len());
                assert!(undcz(&packed, &bytes[..size]) == (body.to_vec(), true));
                let header = header(&packed[PROLOGUE..]);
                let length = known.then_some(2000);
                // Of a body that fits in the window, the header has the length instead.
                let window = length.unwrap_or(1 << dictionary.window(None, 23));
                assert_eq!(header.windowSize, window, "{case}");
                let content = length.unwrap_or(u64::MAX);
                assert_eq!(header.frameContentSize, content, "{case}");
                assert_eq!((header.checksumFlag, header.dictID), (1, 0), "{case}");
            }
        }
    }
}

/// Fails if libzstd takes a dictionary for dcz as what `zstd --train` meant with it: a
/// browser takes the bytes as they are.
#[test]
fn any_file_is_a_dictionary_for_dcz() {
    let body = &text()[..30_000];
    let noise = noise(10 << 20);
    let mixed = [TRAINED, body, TRAINED].concat();
    for bytes in [
        &noise[..1],
        &noise[..8],
        &TRAINED[..4],
        &TRAINED[..9],
        TRAINED,
        &mixed,
    ] {
        for level in LEVELS {
            for dictionary in [dcz(bytes), prepared(dcz(bytes), &[level])] {
                for known in [true, false] {
                    let packed = pack_dcz(&dictionary, level, body, known);
                    let unpacked = undcz(&packed, bytes);
                    assert!(unpacked == (body.to_vec(), true), "{} bytes", bytes.len());
                }
            }
        }
    }
    // Larger than any window.
    let body = &noise[noise.len() - 5000..];
    let dictionary = prepared(dcz(&noise), &[1]);
    let packed = pack_dcz(&dictionary, 1, body, true);
    assert!(packed.len() < 300 && undcz(&packed, &noise) == (body.to_vec(), true));
}

/// Fails if a plain body does not name its dictionary: a client with another one would not
/// notice, as there is no checksum either.
#[test]
fn a_plain_body_names_its_dictionary() {
    let dictionary = prepared(Dictionary::plain(TRAINED.into()), &[3]);
    let mut encoder = encoder(&dictionary, 3, 17);
    encoder.set_dictionary(&dictionary).unwrap();
    let body = b"<li class=\"item\"><a href=\"/river/1\">garden</a></li>\n".repeat(3);
    let mut out = [0; 300];
    let step = encoder.step(&body, &mut out, Op::End).unwrap();
    let packed = &out[..step.written];
    let header = header(packed);
    assert_eq!((header.dictID, header.checksumFlag), (1_000_001, 0));
    assert_eq!(unzstd(packed, TRAINED), (body, true));
    assert!(unpack_with(DCtx::create(), packed).is_err());
}

/// A frame as http-zstd makes it when it knows the length: with the same calls, and a
/// dictionary that is prepared for this window.
fn old_frame(dictionary: &[u8], level: i32, body: &[u8]) -> Vec<u8> {
    let window = old_window(dictionary.len(), Some(body.len() as u64), 0).into();
    let mut out = vec![0; body.len() + AMPLE];
    // SAFETY: all that libzstd gets is there until both are freed, with its real size.
    let size = unsafe {
        let mut parameters = ZSTD_getCParams(level, 0, dictionary.len());
        parameters.windowLog = window;
        let prepared = ZSTD_createCDict_advanced(
            dictionary.as_ptr().cast(),
            dictionary.len(),
            ZSTD_dictLoadMethod_e::ZSTD_dlm_byRef,
            ZSTD_dictContentType_e::ZSTD_dct_rawContent,
            parameters,
            ZSTD_customMem {
                customAlloc: None,
                customFree: None,
                opaque: core::ptr::null_mut(),
            },
        );
        let context = ZSTD_createCCtx();
        assert!(!prepared.is_null() && !context.is_null());
        for (parameter, value) in [
            (ZSTD_cParameter::ZSTD_c_compressionLevel, level),
            (ZSTD_cParameter::ZSTD_c_windowLog, window as i32),
            (ZSTD_cParameter::ZSTD_c_checksumFlag, 1),
        ] {
            let result = ZSTD_CCtx_setParameter(context, parameter, value);
            assert_eq!(ZSTD_isError(result), 0, "{}", get_error_name(result));
        }
        let result = ZSTD_CCtx_refCDict(context, prepared);
        assert_eq!(ZSTD_isError(result), 0, "{}", get_error_name(result));
        let to = out.as_mut_ptr().cast();
        let size = ZSTD_compress2(context, to, out.len(), body.as_ptr().cast(), body.len());
        ZSTD_freeCCtx(context);
        ZSTD_freeCDict(prepared);
        size
    };
    assert!(size <= out.len(), "{}", get_error_name(size));
    out.truncate(size);
    out
}

/// Fails if our frames are not as those of http-zstd: the same header, and about as small.
/// It prepares a dictionary for every window, and this module once for all of them.
#[test]
fn a_dcz_frame_is_as_that_of_http_zstd() {
    let text = text();
    let mixed = [&text[10_000..60_000], &noise(20_000), &text[..30_000]].concat();
    for (size, level) in [1000, 110_000, text.len()]
        .iter()
        .flat_map(|size| [-7, 1, 3, 6, 9, 13].map(|level| (*size, level)))
    {
        let bytes = &text[text.len() - size..];
        let dictionary = prepared(dcz(bytes), &[level]);
        for body in [&mixed[..0], &mixed[..100], &mixed[..5000], &mixed] {
            let old = old_frame(bytes, level, body);
            let packed = pack_dcz(&dictionary, level, body, true);
            let ours = &packed[PROLOGUE..];
            let case = format!("{size} bytes, level {level}, body {}", body.len());
            assert!(undcz(&packed, bytes) == (body.to_vec(), true), "{case}");
            // The prologue is a frame that zstd skips, so the whole body is good for it too.
            let mut whole = vec![0; body.len() + 1];
            let size = DCtx::create()
                .decompress_using_dict(&mut whole[..], &packed, bytes)
                .expect("not for zstd");
            assert!(whole[..size] == *body, "{case}");
            let [a, b] = [ours, &old].map(|frame| {
                let header = header(frame);
                let size = (header.frameContentSize, header.windowSize);
                (size, header.checksumFlag, header.dictID, header.headerSize)
            });
            assert_eq!(a, b, "{case}");
            let most = old.len() * 102 / 100 + 8;
            assert!(
                ours.len() <= most,
                "{case}: {}, not {}",
                ours.len(),
                old.len()
            );
        }
    }
}

/// Fails if the room for a dcz body leaves out the 40 bytes before the frame (RFC 9842,
/// section 5: a skippable frame of 8 bytes and the SHA-256).
#[test]
fn the_room_for_a_dcz_body_has_its_prologue() {
    for length in [0, 1, 1000, 100_000] {
        let plain = kind(Wrapper::None, 3, 19).most_output(length);
        let dcz_room = kind(Wrapper::Dcz, 3, 19).most_output(length);
        assert_eq!(dcz_room - plain, 8 + 32, "{length} bytes");

        let body = noise(length);
        let dictionary = dcz(TRAINED);
        let mut encoder = encoder(&dictionary, 3, 19);
        encoder.set_dictionary(&dictionary).unwrap();
        let mut out = vec![0; dcz_room + 1024];
        let (mut read, mut written) = (0, 0);
        loop {
            // One step takes no more than a part of a long body.
            let step = encoder
                .step(&body[read..], &mut out[written..], Op::End)
                .unwrap();
            (read, written) = (read + step.read, written + step.written);
            if step.done {
                break;
            }
            assert!(step.read > 0 || step.written > 0);
        }
        assert!(written <= dcz_room, "{length} bytes: {written}");
        assert_eq!(undcz(&out[..written], TRAINED), (body, true));
    }
}

/// Fails if `prepare` refuses what takes exactly the room that is left, or takes more.
#[test]
fn a_dictionary_is_prepared_if_it_takes_no_more_than_the_room() {
    let bytes = noise(30_000);
    // SAFETY: it only calculates with these two numbers.
    let estimate = unsafe { ZSTD_estimateCDictSize(bytes.len(), 3) };
    let room = estimate - bytes.len();
    let dictionary = dcz(&bytes);
    assert_eq!(dictionary.prepare(3, room - 1), Ok(None));
    assert!(matches!(dictionary.prepare(3, room), Ok(Some(_))));
}

/// Fails if `most_memory` takes a body of 8 KiB for one that libzstd copies the prepared
/// tables for: it searches them where they are up to that length.
#[test]
fn prepared_tables_are_searched_in_place_up_to_8_kib() {
    let dictionary = prepared(dcz(&noise(30_000)), &[19]);
    let at = |length| dictionary.most_memory(19, 23, Some(length));
    assert_eq!(at(8192), at(8191));
    assert!(at(8192) < at(8193), "{} {}", at(8192), at(8193));
}

/// Fails if the large tables are foreseen already for a dictionary that, with the 513 bytes
/// that libzstd adds for an unknown length, is 256 KiB and no more.
#[test]
fn a_dictionary_of_256_kib_has_the_small_tables_for_an_unknown_length() {
    let at = |size| dcz(&noise(size)).most_memory(19, 23, None);
    let largest = (256 << 10) - 513;
    assert!(at(largest) < at(largest + 1));
}

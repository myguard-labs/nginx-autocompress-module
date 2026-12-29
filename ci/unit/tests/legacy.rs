// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/legacy. Every test names a change that makes it fail.

#![cfg(test)]

#[path = "../../../src/legacy/descriptor.rs"]
mod descriptor;
#[path = "../../../src/legacy/values.rs"]
mod values;

use values::{Buffers, Origin, Set, Tuning, possible};

/// Fails if a custom setter is accepted with metadata different from the pinned Zstd wrapper.
#[test]
fn enable_setter_requires_pinned_zstd_wrapper_metadata() {
    use descriptor::zstd_wrapper_matches;

    assert!(zstd_wrapper_matches("zstd", 0, true, true));
    assert!(!zstd_wrapper_matches("brotli", 0, true, true), "name");
    assert!(
        !zstd_wrapper_matches("zstd", size_of::<usize>(), true, true),
        "offset"
    );
    assert!(!zstd_wrapper_matches("zstd", 0, false, true), "flags");
    assert!(!zstd_wrapper_matches("zstd", 0, true, false), "post");
}

/// Fails if the Vary field can be read without the pinned policy slots and setter metadata.
#[test]
fn bypass_vary_requires_pinned_policy_slots() {
    use descriptor::bypass_vary_matches;

    let expected = (72, 80);
    assert!(bypass_vary_matches(
        Some(72),
        80,
        expected,
        true,
        true,
        || true
    ));
    assert!(!bypass_vary_matches(None, 80, expected, true, true, || {
        true
    }));
    assert!(!bypass_vary_matches(
        Some(64),
        80,
        expected,
        true,
        true,
        || true
    ));
    assert!(!bypass_vary_matches(
        Some(72),
        88,
        expected,
        true,
        true,
        || true
    ));
    assert!(!bypass_vary_matches(
        Some(72),
        80,
        expected,
        false,
        true,
        || true
    ));
    assert!(!bypass_vary_matches(
        Some(72),
        80,
        expected,
        true,
        false,
        || true
    ));
    assert!(!bypass_vary_matches(
        Some(72),
        80,
        expected,
        true,
        true,
        || false
    ));
}

/// Fails if a value from above counts as one of the block itself, or if the default does.
#[test]
fn a_value_knows_where_it_comes_from() {
    let default = Set::default(6);
    assert_eq!(default.inside(None), default);
    let here = default.inside(Some(6));
    // The same number, but somebody wrote it.
    assert_eq!((here.value, here.origin), (6, Origin::Here));
    assert_eq!((default.here(), here.here()), (None, Some(6)));
    assert_eq!((default.given(), here.given()), (None, Some(6)));
    let below = here.inside(None);
    assert_eq!((below.value, below.origin), (6, Origin::Above));
    assert_eq!(below.inside(None), below);
    assert_eq!((below.here(), below.given()), (None, Some(6)));
    let own = below.inside(Some(9));
    assert_eq!((own.value, own.origin), (9, Origin::Here));
    assert_eq!(
        own.map(|level| level > 6).inside(None).to_string(),
        "true above"
    );
}

/// Fails if an `off` below `autocompress on` is lost, or one above it or beside it counts.
#[test]
fn the_nearest_block_decides_about_an_off() {
    const ON: Option<bool> = Some(true);
    const OFF: Option<bool> = Some(false);
    // From the http block inwards: what autocompress says, and what gzip says.
    for (blocks, expected) in [
        (&[(ON, None)][..], false),
        (&[(ON, None), (None, OFF)], true),
        (&[(ON, None), (None, OFF), (None, None)], true),
        (&[(ON, None), (None, OFF), (None, ON)], false),
        (&[(ON, None), (None, OFF), (ON, None)], false),
        (&[(None, OFF), (ON, None)], false),
        (&[(ON, OFF)], false),
        (&[(ON, OFF), (None, None)], false),
        (&[(ON, ON), (None, OFF)], true),
        (&[(None, None), (None, None)], false),
    ] {
        let out = blocks.iter().fold(false, |above, (autocompress, gzip)| {
            values::taken_out(above, *autocompress, *gzip)
        });
        assert_eq!(out, expected, "{blocks:?}");
    }
}

/// Fails if a name is missing, or if two directives share a bit.
#[test]
fn tuning_directives_are_named_once() {
    let mut names = Vec::new();
    Tuning::from_fn(|name| {
        names.push(name.to_owned());
        true
    });
    assert_eq!(names.len(), 14);
    for name in &names {
        let alone = Tuning::from_fn(|other| other == name);
        assert_eq!(alone.to_string(), *name);
    }
    let window = Tuning::from_fn(|name| name == "gzip_window");
    let level = Tuning::from_fn(|name| name == "zstd_comp_level");
    assert_eq!(window.to_string(), "gzip_window");
    assert_eq!(
        window.and(level).and(window).to_string(),
        "gzip_window, zstd_comp_level"
    );
    assert_eq!(Tuning::from_fn(|_| false), Tuning::NONE);
    assert_eq!(Tuning::NONE.to_string(), "");
    let all = Tuning::from_fn(|_| true).to_string();
    assert_eq!(all, names.join(", "));
    names.sort_unstable();
    names.dedup();
    assert_eq!(names.len(), 14);
    // They say what to compress, or for whom, and still count.
    for kept in ["types", "length", "bypass", "dict"] {
        assert!(!all.contains(kept), "{kept}");
    }
}

/// Fails if a number is read in another way than by nginx's `ngx_atoi()` after a minus sign.
#[test]
fn numbers_can_be_negative() {
    for (text, expected) in [
        ("0", Some(0)),
        ("-1", Some(-1)),
        ("-131072", Some(-131_072)),
        ("022", Some(22)),
        ("", None),
        ("-", None),
        ("+1", None),
        ("--1", None),
        ("1k", None),
        (" 1", None),
        ("99999999999999999999", None),
    ] {
        assert_eq!(values::number(text.as_bytes()), expected, "{text:?}");
    }
}

/// Fails if a limit moves: 8 MiB is still fine, and 256 MiB only gives a warning.
#[test]
fn buffers_have_limits() {
    for (number, size, expected) in [
        (2, values::ZSTD_BUFFER, Buffers::Fine),
        (8, 1 << 20, Buffers::Fine),
        (1, (8 << 20) + 1, Buffers::Large((8 << 20) + 1)),
        (256, 1 << 20, Buffers::Large(256 << 20)),
        (1, (256 << 20) + 1, Buffers::Excessive((256 << 20) + 1)),
        (257, 1 << 20, Buffers::Excessive(257 << 20)),
        (usize::MAX, 1, Buffers::Excessive(usize::MAX)),
        (usize::MAX / 2 + 1, 2, Buffers::Impossible),
    ] {
        assert_eq!(Buffers::new(number, size), expected, "{number} {size}");
    }
}

/// Fails if a header gets into `Vary` that breaks it, or a good one is refused.
#[test]
fn only_one_header_name() {
    for good in [
        "X-No-Compression",
        "cookie",
        "X-Foo*Bar",
        "!#$%&'*+-.^_`|~09",
    ] {
        assert_eq!(values::header_name(good.as_bytes()), Ok(()), "{good}");
    }
    for (bad, reason) in [
        ("", "empty"),
        ("*", "wildcard"),
        ("A, B", "comma"),
        ("A;q=1", "semicolon"),
        ("\"A\"", "quoted"),
        ("A B", "field-name"),
        ("A:", "field-name"),
        ("\u{e9}", "field-name"),
    ] {
        let error = values::header_name(bad.as_bytes()).unwrap_err();
        assert!(
            error.to_str().unwrap().contains(reason),
            "{bad:?}: {error:?}"
        );
    }
}

/// Fails if a header of the client is missed, or the result of a `map` is taken for one.
#[test]
fn conditions_with_a_header() {
    for yes in [
        "$http_x",
        "${http_x}y",
        "a$cookie_a",
        "$arg_a$http_x",
        "$HTTP_X",
        "${Cookie_a}",
        "$content_type",
    ] {
        assert!(
            values::has_uncovered_header(yes.as_bytes(), b"", false, false, |_, _| false),
            "{yes}"
        );
    }
    for no in [
        "",
        "http_x",
        "$arg_http_x",
        "$no_zstd",
        "$https",
        "$HTTPS",
        "$http",
        "$content_length",
        "$host",
        "1",
    ] {
        assert!(
            !values::has_uncovered_header(no.as_bytes(), b"", false, false, |_, _| false),
            "{no}"
        );
    }
}

#[test]
fn configured_vary_covers_direct_bypass_dependencies() {
    for (condition, vary, aliases, dedicated_xff, uncovered) in [
        ("${HTTP_X_PLAIN}suffix", "x-Plain", false, false, false),
        ("$http_x_plain$http_X_PLAIN", "X-Plain", false, false, false),
        ("$http_a$http_b", "A", false, false, true),
        ("$http_x_plain", "X_Plain", false, false, true),
        ("$http_x_plain", "X-Plain", true, false, true),
        ("$http_user_agent", "User-Agent", true, false, false),
        ("$http_user_agent", "User_Agent", true, false, true),
        ("$content_type", "CONTENT-TYPE", true, false, false),
        ("$content_type", "X-Type", false, false, true),
        (
            "$http_x_forwarded_for",
            "X-Forwarded-For",
            true,
            true,
            false,
        ),
        (
            "$http_x_forwarded_for",
            "X-Forwarded-For",
            true,
            false,
            true,
        ),
        (
            "${cookie_first}$COOKIE_other",
            "Cookie",
            false,
            false,
            false,
        ),
        ("$cookie_example$http_other", "cookie", false, false, true),
        ("$opaque_map", "X-Plain", false, false, false),
    ] {
        assert_eq!(
            values::has_uncovered_header(
                condition.as_bytes(),
                vary.as_bytes(),
                aliases,
                dedicated_xff,
                |_, _| false,
            ),
            uncovered,
            "{condition} with Vary: {vary}"
        );
    }
}

#[test]
fn dedicated_request_headers_keep_their_canonical_vary_name() {
    for (variable, header) in [
        ("$http_host", "Host"),
        ("$http_user_agent", "User-Agent"),
        ("$http_referer", "Referer"),
        ("$http_via", "Via"),
        ("$http_cookie", "Cookie"),
        ("$content_type", "Content-Type"),
        ("$http_x_forwarded_for", "X-Forwarded-For"),
    ] {
        assert!(
            !values::has_uncovered_header(
                variable.as_bytes(),
                header.as_bytes(),
                true,
                true,
                |_, _| false
            ),
            "{variable} with Vary: {header}"
        );
        assert!(
            values::has_uncovered_header(variable.as_bytes(), b"x-other", true, true, |_, _| false),
            "{variable}"
        );
    }
}

#[test]
fn custom_bindings_with_header_prefixes_stay_opaque() {
    let custom = |name: &[u8], _| name == b"http_custom" || name == b"cookie_custom";
    assert!(!values::has_uncovered_header(
        b"$http_custom$cookie_custom",
        b"",
        true,
        false,
        custom,
    ));
    assert!(values::has_uncovered_header(
        b"$http_custom$http_other",
        b"",
        true,
        false,
        custom,
    ));
}

/// Fails if libzstd has other limits than the module: then it would refuse what the zstd
/// module took, or the other way round.
#[test]
fn the_limits_are_those_of_libzstd() {
    use zstd_safe::zstd_sys::{ZSTD_cParam_getBounds, ZSTD_cParameter};
    let bounds = |parameter| {
        // SAFETY: it only looks the parameter up.
        let bounds = unsafe { ZSTD_cParam_getBounds(parameter) };
        assert_eq!(bounds.error, 0);
        bounds.lowerBound as isize..=bounds.upperBound as isize
    };
    let levels = zstd_safe::min_c_level() as isize..=zstd_safe::max_c_level() as isize;
    assert_eq!(values::ZSTD_LEVELS, levels);
    assert_eq!(values::ZSTD_LEVEL, zstd_safe::CLEVEL_DEFAULT);
    assert_eq!(
        values::ZSTD_WINDOWS,
        bounds(ZSTD_cParameter::ZSTD_c_windowLog)
    );
    assert_eq!(
        values::ZSTD_BLOCKS,
        bounds(ZSTD_cParameter::ZSTD_c_targetCBlockSize)
    );
    assert_eq!(values::ZSTD_BUFFER, zstd_safe::CCtx::out_size());
}

/// Fails if a level without `zstd_window_log` gets another window than libzstd gives it.
#[test]
fn a_level_has_its_own_window() {
    use zstd_safe::zstd_sys::ZSTD_EndDirective::ZSTD_e_flush;
    use zstd_safe::{CCtx, CParameter, InBuffer, OutBuffer};

    // The directive gives 3 for level 0.
    for level in (-7..=19).filter(|level| *level != 0) {
        let mut context = CCtx::create();
        context
            .set_parameter(CParameter::CompressionLevel(level))
            .unwrap();
        let mut frame = [0; 64];
        let mut out = OutBuffer::around(&mut frame[..]);
        context
            .compress_stream2(&mut out, &mut InBuffer::around(b"a"), ZSTD_e_flush)
            .unwrap();
        // RFC 8878, section 3.1.1: after the magic number and the descriptor comes the
        // window, its exponent in the upper five bits. Without a length it is always there.
        assert_eq!(frame[5] & 7, 0);
        let window = 10 + (frame[5] >> 3);
        assert_eq!(possible(level, 0), (level as i8, window), "level {level}");
    }
}

/// Fails if a compressor is asked for a level or a window that it refuses, or that a browser
/// cannot unpack.
#[test]
fn what_is_not_possible_gets_the_nearest() {
    for (level, window, expected) in [
        (22, 31, (19, 23)),
        (20, 0, (19, 23)),
        (19, 24, (19, 23)),
        (3, 23, (3, 23)),
        (3, 10, (3, 10)),
        (-8, 0, (-7, 19)),
        (-131_072, 12, (-7, 12)),
    ] {
        assert_eq!(possible(level, window), expected);
    }
}

/// Fails if the text of a value, which the debug log shows, names another origin.
#[test]
fn a_value_prints_its_origin() {
    let default = Set::default(6);
    let here = default.inside(Some(7));
    for (value, expected) in [
        (default, "6 default"),
        (here, "7 here"),
        (here.inside(None), "7 above"),
    ] {
        assert_eq!(value.to_string(), expected);
    }
}

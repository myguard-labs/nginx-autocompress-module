// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of the nginx options that build.rs passes to src/request.c, and of how it
//! sees link-time optimisation and the defines of the compressors in the C compiler's options.
//!
//! They run the code of build.rs itself, so a change there reaches them.

#![cfg(test)]

// build.rs is a build script: its main() is never called here.
#[allow(dead_code)]
mod build_script {
    include!("../../../build.rs");
}

use build_script::{defines_have, has_lto, parse_defines};

#[test]
fn accepts_options_as_nginx_gives_them() {
    assert_eq!(parse_defines("-DA"), vec!["-DA"]);
    assert_eq!(parse_defines("-DA=1"), vec!["-DA=1"]);
    assert_eq!(parse_defines(r#"-DA="x=y""#), vec![r#"-DA="x=y""#]);
    assert_eq!(
        parse_defines(r#"-DA="O'Reilly""#),
        vec![r#"-DA="O'Reilly""#]
    );
    assert_eq!(parse_defines(r#"-DA="a\"b""#), vec![r#"-DA="a\"b""#]);
    assert_eq!(parse_defines(r#"-DA='"'"#), vec![r#"-DA='"'"#]);
    assert_eq!(parse_defines("-UA"), vec!["-UA"]);
}

#[test]
fn keeps_several_options_in_order() {
    assert_eq!(
        parse_defines(r#"-DA -UB -DC="x=y" -DD=1"#),
        vec!["-DA", "-UB", r#"-DC="x=y""#, "-DD=1"]
    );
}

#[test]
fn empty_text_gives_no_options() {
    assert_eq!(parse_defines(""), Vec::<String>::new());
}

#[test]
#[should_panic(expected = "cannot pass nginx's option")]
fn refuses_value_with_space_and_double_quote() {
    parse_defines(r#"-DA="a -Db""#);
}

#[test]
#[should_panic(expected = "cannot pass nginx's option")]
fn refuses_value_with_space_and_single_quote() {
    parse_defines("-DA='a -Db'");
}

#[test]
#[should_panic(expected = "cannot pass nginx's option")]
fn refuses_quoted_value_with_space() {
    parse_defines(r#"-DA="a b""#);
}

#[test]
#[should_panic(expected = "cannot pass nginx's option")]
fn refuses_unquoted_value_with_space() {
    parse_defines("-DA=a b");
}

#[test]
fn sees_lto_in_the_options_of_the_compiler() {
    assert!(has_lto(&["-O3", "-flto", "-fPIC"]));
    assert!(has_lto(&["-flto=auto", "-ffat-lto-objects"]));
    assert!(has_lto(&["-fno-lto", "-flto=4"]));
}

#[test]
fn sees_no_lto_without_the_option_or_when_a_later_one_ends_it() {
    assert!(!has_lto::<&str>(&[]));
    // Options that only look like it.
    assert!(!has_lto(&[
        "-O2",
        "-ffat-lto-objects",
        "-flto-partition=none"
    ]));
    assert!(!has_lto(&["-flto=auto", "-fno-lto"]));
}

#[test]
fn sees_a_define_in_the_options_of_the_compiler() {
    assert!(defines_have(&["-O3", "-DA", "-DB=0", "-fPIC"], "A"));
    assert!(defines_have(&["-DA", "-DB=0"], "B=0"));
    assert!(defines_have(&["-UB", "-DB=1", "-DB=0"], "B=0"));
    // For the compiler these are the same.
    assert!(defines_have(&["-DA=1"], "A"));
    assert!(defines_have(&["-DA"], "A=1"));
    // The name as an argument of its own.
    assert!(defines_have(&["-D", "B=0", "-fPIC"], "B=0"));
    assert!(defines_have(&["-UA", "-D", "A"], "A"));
}

#[test]
fn sees_no_define_without_the_option_or_when_a_later_one_changes_it() {
    assert!(!defines_have::<&str>(&[], "A"));
    // Options that only look like it.
    // One at a time, or a later one would hide a wrong match of an earlier one.
    for option in ["-DAB", "-DA=0", "-DA=", "-fA", "A", "-D", ""] {
        assert!(!defines_have(&[option], "A"), "{option:?}");
    }
    // Nor does a look-alike take a define away.
    for option in ["-DAB", "-DAB=0", "-UAB", "-fA", "A", ""] {
        assert!(defines_have(&["-DA", option], "A"), "{option:?}");
    }
    assert!(!defines_have(&["-DB", "-DB=1"], "B=0"));
    assert!(!defines_have(&["-DB=0", "-DB=1"], "B=0"));
    assert!(!defines_have(&["-DA", "-UA"], "A"));
    assert!(!defines_have(&["-DA", "-U", "A"], "A"));
    assert!(!defines_have(&["-DB=0", "-D", "B=1"], "B=0"));
}

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of the nginx options that build.rs passes to src/request.c.
//!
//! They run the code of build.rs itself, so a change there reaches them.

#![cfg(test)]

// build.rs is a build script: its main() is never called here.
#[allow(dead_code)]
mod build_script {
    include!("../../../build.rs");
}

use build_script::parse_defines;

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

// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

/// Zstd 9847dddf wraps the stock setter and keeps the enable flag at offset zero.
/// Check the pinned descriptor's metadata after checking the known module and location slot.
pub(super) fn zstd_wrapper_matches(
    name: &str,
    offset: usize,
    has_expected_flags: bool,
    no_post_handler: bool,
) -> bool {
    name == "zstd" && offset == 0 && has_expected_flags && no_post_handler
}

/// Require the pinned pair of policy slots before accepting the private Vary setter.
pub(super) fn bypass_vary_matches(
    bypass_offset: Option<usize>,
    vary_offset: usize,
    (expected_bypass, expected_vary): (usize, usize),
    has_expected_flags: bool,
    no_post_handler: bool,
    setter_in_module: impl FnOnce() -> bool,
) -> bool {
    bypass_offset == Some(expected_bypass)
        && vary_offset == expected_vary
        && has_expected_flags
        && no_post_handler
        && setter_in_module()
}

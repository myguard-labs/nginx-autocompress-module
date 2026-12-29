// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What a test takes out of the automatic choice. Only a build with the cargo feature
//! `test-directive` has the directive that sets it, `autocompress_test`, and that build is
//! for the tests alone. In every other one `NONE` is all there is.

/// None is what `autocompress on` does by itself.
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct Forced {
    /// The step of the load.
    pub step: Option<u8>,
    /// The level, for every coding.
    pub level: Option<i8>,
    /// The largest window, as a power of two.
    pub window: Option<u8>,
    /// The CPU time that every response counts for, in microseconds, and the time that it is
    /// then, in milliseconds. Both are for `autocompress_cpu_budget`.
    pub cpu: Option<u32>,
    pub clock: Option<u32>,
    /// `gzip_buffers` and `gzip_no_buffer` count.
    pub buffers: bool,
}

impl Forced {
    pub const NONE: Self = Self {
        step: None,
        level: None,
        window: None,
        cpu: None,
        clock: None,
        buffers: false,
    };

    /// Reads one argument of `autocompress_test`. None if it is wrong. The level and the
    /// window are for the tests to get right.
    #[cfg(feature = "test-directive")]
    pub fn read(&mut self, argument: &[u8]) -> Option<()> {
        let argument = core::str::from_utf8(argument).ok()?;
        match argument.split_once('=') {
            None if argument == "gzip_buffers" => self.buffers = true,
            Some(("step", step)) => {
                let step = step.parse().ok()?;
                self.step = (usize::from(step) < crate::choose::STEPS).then_some(step);
                self.step?;
            }
            Some(("level", level)) => self.level = Some(level.parse().ok()?),
            Some(("window", window)) => self.window = Some(window.parse().ok()?),
            Some(("cpu", cpu)) => self.cpu = Some(cpu.parse().ok()?),
            Some(("clock", clock)) => self.clock = Some(clock.parse().ok()?),
            _ => return None,
        }
        Some(())
    }
}

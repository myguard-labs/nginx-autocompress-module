// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! zstd with a dictionary: for dcz (RFC 9842), and for clients that have the dictionary of
//! the site from elsewhere.
//!
//! The compressor is reused, the dictionary is not: every body needs a new
//! `set_dictionary()`, and a step without it is an error. A body made with the dictionary of
//! an earlier response would be unreadable, and one made without any would go unnoticed.

use zstd_safe::CParameter;

use super::dictionary::Dictionary;
use super::zstd::{Zstd, error};
use super::{CodecError, Op, PROLOGUE, Step};

pub struct WithDictionary {
    zstd: Zstd,
    level: i32,
    /// For dcz, or for a plain zstd body.
    dcz: bool,
    /// Whether this body has its dictionary, and has not ended or failed.
    ready: bool,
    /// Whether libzstd has the length of this body, or has begun without it.
    begun: bool,
    prologue: [u8; PROLOGUE],
    /// How much of the prologue is still to be written.
    waiting: usize,
}

impl WithDictionary {
    pub fn new(level: i32, window: u8, dcz: bool) -> Result<Self, CodecError> {
        let mut zstd = Zstd::new(level, window)?;
        // It tells a client that the dictionary was another one. RFC 9842 does not ask for it.
        let checksum = CParameter::ChecksumFlag(dcz);
        zstd.0.set_parameter(checksum).map_err(error)?;
        Ok(Self {
            zstd,
            level,
            dcz,
            ready: false,
            begun: false,
            prologue: [0; PROLOGUE],
            waiting: 0,
        })
    }

    /// That of the compressor alone. What `Dictionary::prepare()` made is not in it, because
    /// all compressors share that.
    pub fn size(&self) -> usize {
        self.zstd.size()
    }

    pub fn set_length(&mut self, length: u64) -> Result<(), CodecError> {
        self.zstd.set_length(length)?;
        self.begun = true;
        Ok(())
    }

    pub fn set_dictionary(&mut self, dictionary: &Dictionary) -> Result<(), CodecError> {
        if self.ready {
            return Err(CodecError("zstd: this body has a dictionary already"));
        }
        let prologue = dictionary.prologue();
        if prologue.is_some() != self.dcz {
            return Err(CodecError("zstd: a dictionary for another coding"));
        }
        dictionary.attach(&mut self.zstd.0, self.level)?;
        if let Some(prologue) = prologue {
            self.prologue = *prologue;
            self.waiting = PROLOGUE;
        }
        self.ready = true;
        Ok(())
    }

    pub fn step(&mut self, input: &[u8], out: &mut [u8], op: Op) -> Result<Step, CodecError> {
        if !self.ready {
            return Err(CodecError("zstd: this body has no dictionary"));
        }
        if !self.begun {
            // libzstd would take the length of a body that comes whole, and then more memory
            // than `Dictionary::most_memory()` says for an unknown length. An empty step has it
            // begin without.
            if op == Op::End {
                self.ready = false;
                self.zstd.step(&[], &mut [], Op::Run)?;
                self.ready = true;
            }
            self.begun = true;
        }
        let first = self.waiting.min(out.len());
        let (start, out) = out.split_at_mut(first);
        start.copy_from_slice(&self.prologue[PROLOGUE - self.waiting..][..first]);
        self.waiting -= first;
        // While a part of the prologue is waiting, zstd has no room. A flush with nothing to
        // compress is done for zstd even then, but not for the caller.
        let result = self.zstd.step(input, out, op).map(|step| Step {
            written: first + step.written,
            done: step.done && self.waiting == 0,
            ..step
        });
        self.ready = matches!(result, Ok(step) if !(step.done && op == Op::End));
        result
    }

    /// Also takes the dictionary away, and with it the memory if nginx no longer has it.
    /// libzstd keeps it when only the body is reset.
    pub fn reset(&mut self) {
        self.zstd.reset();
        // Right after a reset it cannot fail. If it did, `ready` still asks for a new one,
        // which replaces the old one.
        _ = self.zstd.0.disable_dictionary();
        self.ready = false;
        self.begun = false;
        self.waiting = 0;
    }
}

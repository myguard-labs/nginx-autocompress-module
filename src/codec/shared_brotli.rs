// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Google's Brotli encoder with a dictionary that many encoders share. brotlic cannot do
//! that, so this calls the C library itself. All unsafe code for it is in this file.
//!
//! The library copies nothing here. What it prepares points to the bytes of the dictionary, an
//! encoder points to both, and it frees neither. The types below keep them for as long as
//! something points to them, also when nginx drops the configuration before the last response
//! ends.

use core::ptr::{NonNull, null_mut};
use std::rc::Rc;
use std::sync::Arc;

use brotlic::encode::BrotliOperation;
use brotlic_sys::{
    BrotliEncoderAttachPreparedDictionary, BrotliEncoderCompressStream,
    BrotliEncoderCreateInstance, BrotliEncoderDestroyInstance,
    BrotliEncoderDestroyPreparedDictionary, BrotliEncoderGetPreparedDictionarySize,
    BrotliEncoderHasMoreOutput, BrotliEncoderIsFinished,
    BrotliEncoderParameter_BROTLI_PARAM_LGWIN as WINDOW,
    BrotliEncoderParameter_BROTLI_PARAM_QUALITY as LEVEL, BrotliEncoderPrepareDictionary,
    BrotliEncoderPreparedDictionary, BrotliEncoderSetParameter, BrotliEncoderState,
    BrotliSharedDictionaryType_BROTLI_SHARED_DICTIONARY_RAW as RAW,
};

use super::brotli::{FAILED, Google};
use super::{CodecError, NO_MEMORY};

/// The largest dictionary. A distance in Brotli is less than 64 MiB, and the start of the
/// dictionary is behind a window of at most 16 MiB. It also keeps every number in the library
/// far from the end of its 31 bits.
const MOST_BYTES: usize = 48 << 20;

/// A dictionary with the library's table of what is in it, the same for all levels.
pub struct Prepared {
    /// Has a pointer into `_bytes`.
    table: NonNull<BrotliEncoderPreparedDictionary>,
    /// As long as this is here, nobody can change or move what the vector holds.
    _bytes: Arc<Vec<u8>>,
}

impl Prepared {
    /// An error if it is empty or too large, or if there is no memory.
    pub fn new(bytes: Arc<Vec<u8>>) -> Result<Self, CodecError> {
        if !(1..=MOST_BYTES).contains(&bytes.len()) {
            return Err(CodecError("brotli: the dictionary is empty or too large"));
        }
        // SAFETY: the pointer and the length are those of a vector. The library reads it now,
        // and later through the table, which goes before the vector (see `drop`). Without
        // functions for memory it uses malloc and free. The number is a level, which it
        // ignores for this type.
        let table = unsafe {
            BrotliEncoderPrepareDictionary(
                RAW,
                bytes.len(),
                bytes.as_ptr(),
                0,
                None,
                None,
                null_mut(),
            )
        };
        let table = NonNull::new(table).ok_or(NO_MEMORY)?;
        Ok(Self {
            table,
            _bytes: bytes,
        })
    }

    /// The memory that the table takes, in bytes: without that of the dictionary itself.
    pub fn size(&self) -> usize {
        // SAFETY: the table is there until `drop`, and this only reads it.
        unsafe { BrotliEncoderGetPreparedDictionarySize(self.table.as_ptr()) }
    }

    /// The most that `size()` can be for so many bytes. compound_dictionary.c has a number of
    /// 32 bits for every position, and two tables that grow with the dictionary.
    pub fn most_memory(length: usize) -> usize {
        let doubled = (17..22).filter(|bits| 16 << bits < length).count();
        // The rest is what the library notes about its own memory.
        length * 4 + (2 << (17 + doubled)) + (4 << (7 + doubled)) + 8192
    }
}

impl Drop for Prepared {
    fn drop(&mut self) {
        // SAFETY: the table is from `new`, and this is the only place that frees it. Every
        // encoder that points to it holds an `Rc` of this, so there is none left. The bytes
        // are still there, because fields go after this.
        unsafe { BrotliEncoderDestroyPreparedDictionary(self.table.as_ptr()) }
    }
}

/// An encoder for one body, with its dictionary.
pub struct Shared {
    /// Has pointers to the table and the bytes of `prepared`.
    state: NonNull<BrotliEncoderState>,
    /// Only here to outlive `state`.
    _prepared: Rc<Prepared>,
}

impl Shared {
    /// The library would take a wrong level or window for the nearest one, or for none at all:
    /// the caller has to look.
    pub fn new(level: u32, window: u32, prepared: &Rc<Prepared>) -> Result<Self, CodecError> {
        // SAFETY: without functions for memory it uses malloc and free. It gives null if there
        // is no memory.
        let state = unsafe { BrotliEncoderCreateInstance(None, None, null_mut()) };
        let encoder = Self {
            state: NonNull::new(state).ok_or(NO_MEMORY)?,
            _prepared: prepared.clone(),
        };
        // SAFETY: the state is new, which is when it takes settings and a dictionary. The table
        // is there for as long as `encoder` has its `Rc`, and nobody writes to it.
        let set = unsafe {
            BrotliEncoderSetParameter(state, LEVEL, level)
                & BrotliEncoderSetParameter(state, WINDOW, window)
                & BrotliEncoderAttachPreparedDictionary(state, prepared.table.as_ptr())
        };
        // The library refuses a setting only after it has compressed, and a dictionary only as
        // the 16th: neither can be so for a new state.
        debug_assert_eq!(set, 1);
        Ok(encoder)
    }
}

impl Google for Shared {
    fn compress(
        &mut self,
        input: &[u8],
        out: &mut [u8],
        operation: BrotliOperation,
    ) -> Result<(usize, usize), CodecError> {
        let (mut left, mut next) = (input.len(), input.as_ptr());
        let (mut room, mut to) = (out.len(), out.as_mut_ptr());
        // SAFETY: each pointer goes with the length of its own slice, and the library moves both
        // by what it read or wrote. It copies the input and keeps no pointer to either slice.
        // It does not have to give the sum of all output.
        let result = unsafe {
            BrotliEncoderCompressStream(
                self.state.as_ptr(),
                operation as _,
                &mut left,
                &mut next,
                &mut room,
                &mut to,
                null_mut(),
            )
        };
        if result == 0 {
            return Err(FAILED);
        }
        Ok((input.len() - left, out.len() - room))
    }

    fn has_output(&self) -> bool {
        // SAFETY: the state is there until `drop`, and this only reads it.
        unsafe { BrotliEncoderHasMoreOutput(self.state.as_ptr()) != 0 }
    }

    fn is_finished(&self) -> bool {
        // SAFETY: as above.
        unsafe { BrotliEncoderIsFinished(self.state.as_ptr()) != 0 }
    }
}

impl Drop for Shared {
    fn drop(&mut self) {
        // SAFETY: the state is from `new`, and this is the only place that frees it. What it
        // points to is still there, because fields go after this.
        unsafe { BrotliEncoderDestroyInstance(self.state.as_ptr()) }
    }
}

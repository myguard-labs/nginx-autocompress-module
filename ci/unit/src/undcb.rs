// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unpacks a dcb body with Google's decoder, for the unit tests. brotlic cannot give that a
//! dictionary.

use core::ptr::null_mut;

use brotlic_sys::{
    BrotliDecoderAttachDictionary, BrotliDecoderCreateInstance, BrotliDecoderDecompressStream,
    BrotliDecoderDestroyInstance, BrotliDecoderHasMoreOutput,
    BrotliDecoderResult_BROTLI_DECODER_RESULT_ERROR as ERROR,
    BrotliDecoderResult_BROTLI_DECODER_RESULT_SUCCESS as SUCCESS, BrotliDecoderState,
    BrotliSharedDictionaryType_BROTLI_SHARED_DICTIONARY_RAW as RAW,
};
use sha2::{Digest, Sha256};

struct Decoder(*mut BrotliDecoderState);

impl Drop for Decoder {
    fn drop(&mut self) {
        // SAFETY: this owner holds the decoder returned by CreateInstance exactly once.
        unsafe { BrotliDecoderDestroyInstance(self.0) }
    }
}

/// As much of a dcb body as there is, as a client that has this dictionary, and whether it is
/// complete.
pub fn undcb(packed: &[u8], dictionary: &[u8]) -> Result<(Vec<u8>, bool), &'static str> {
    let mut prologue = b"\xffDCB".to_vec();
    prologue.extend_from_slice(&Sha256::digest(dictionary));
    let (start, stream) = packed.split_at(packed.len().min(prologue.len()));
    if !prologue.starts_with(start) {
        return Err("another dictionary");
    }
    unpack(stream, dictionary)
}

/// The same for what follows the prologue. An empty dictionary is none.
pub fn unpack(stream: &[u8], dictionary: &[u8]) -> Result<(Vec<u8>, bool), &'static str> {
    let mut piece = vec![0; 1 << 16];
    let mut plain = Vec::new();
    // SAFETY: malloc and free are for the memory. The dictionary is there until the end of this
    // function, and the decoder until the end of this block.
    unsafe {
        let decoder = BrotliDecoderCreateInstance(None, None, null_mut());
        assert!(!decoder.is_null(), "no decoder");
        let _owner = Decoder(decoder);
        if !dictionary.is_empty() {
            let (length, bytes) = (dictionary.len(), dictionary.as_ptr());
            let attached = BrotliDecoderAttachDictionary(decoder, RAW, length, bytes);
            assert_eq!(attached, 1, "the decoder refuses the dictionary");
        }
        let (mut left, mut next) = (stream.len(), stream.as_ptr());
        let result = loop {
            let (mut room, mut to) = (piece.len(), piece.as_mut_ptr());
            // Each pointer goes with what is left of its own slice.
            let result = BrotliDecoderDecompressStream(
                decoder,
                &mut left,
                &mut next,
                &mut room,
                &mut to,
                null_mut(),
            );
            plain.extend_from_slice(&piece[..piece.len() - room]);
            // It can ask for more input while it still has output.
            if BrotliDecoderHasMoreOutput(decoder) == 0 {
                break result;
            }
        };
        match result {
            ERROR => Err("damaged output"),
            _ if left != 0 => Err("data after the body"),
            result => Ok((plain, result == SUCCESS)),
        }
    }
}

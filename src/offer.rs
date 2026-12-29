// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The dictionaries of a configuration, and which one a response gets: for the codings dcz and
//! dcb that of `zstd_dcz_dict_file` which the client has, and for zstd that of `zstd_dict_file`.
//!
//! src/dictionaries.rs reads the files and src/dcz.rs the headers. This connects them to
//! nginx. A build without zstd has src/no_offer.rs in its place.
//!
//! **Who owns them.** A `Store` has all dictionaries of one configuration, in the memory of
//! the master process, which the workers share. It goes when nginx destroys the memory of that
//! configuration: after a reload, or if nginx refuses the new configuration. A compressor has a
//! reference of its own for as long as it uses a dictionary.

use core::ffi::c_void;
use core::ptr::{self, NonNull};
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

use nginx_sys::{
    NGX_LOG_WARN, ngx_conf_t, ngx_http_request_t, ngx_list_push, ngx_pool_cleanup_add, ngx_pool_t,
    ngx_str_t, ngx_table_elt_t, ngx_uint_t,
};
use ngx::http::list_iterator;
use ngx::{ngx_conf_log_error, ngx_string};

use crate::choose::Coding;
use crate::codec::dictionary::Dictionary;
use crate::codec::{Codec, CodecError, Encoder, Kind, Wrapper};
use crate::dcz::Request;
use crate::dictionaries::{Dictionaries, Loader};
use crate::filter::has_response_header;
use crate::legacy::DictionaryLine;

// src/request.c
unsafe extern "C" {
    fn autocompress_tls(r: *mut ngx_http_request_t) -> ngx_uint_t;
}

/// The largest window for dcz, as a power of two: every client has to allow 8 MiB.
pub const WINDOW: u8 = 23;

/// The dictionaries for dcz and dcb that the directives in one block name.
#[derive(Default)]
pub struct List {
    dictionaries: Dictionaries,
    /// How many they are.
    #[cfg(feature = "brotli")]
    files: usize,
}

/// All dictionaries of one configuration.
#[derive(Default)]
pub struct Store {
    loader: Loader,
    /// In boxes, because the locations point to them.
    #[expect(clippy::vec_box, reason = "see above")]
    lists: Vec<Box<List>>,
    /// That of `zstd_dict_file`, once a location needs it.
    plain: Option<Box<Dictionary>>,
    /// A line in the log says that some are not prepared.
    warned: bool,
    /// The same for dcb.
    #[cfg(feature = "brotli")]
    warned_brotli: bool,
}

/// The path of a directive, for as long as the configuration.
fn path(name: &ngx_str_t) -> &Path {
    Path::new(OsStr::from_bytes(name.as_bytes()))
}

impl Store {
    /// The one in `place`, which is made if there is none. None if there is no memory.
    ///
    /// # Safety
    /// `pool` must be the live pool of the configuration that `place` belongs to, and `place`
    /// null or from an earlier call. No reference to that Store may be left.
    unsafe fn get<'a>(place: &mut *mut Self, pool: *mut ngx_pool_t) -> Option<&'a mut Self> {
        // SAFETY: see above. The cleanup needs no memory for data, which is elsewhere.
        unsafe {
            if place.is_null() {
                let cleanup = ngx_pool_cleanup_add(pool, 0).as_mut()?;
                *place = Box::into_raw(Box::default());
                cleanup.data = place.cast();
                cleanup.handler = Some(free);
            }
            place.as_mut()
        }
    }

    /// Does what a directive for the dictionaries says. The error is for the log, which adds the
    /// file and the line.
    ///
    /// # Safety
    /// As for `get()`. `cf` must be live, and `line` of this configuration.
    pub unsafe fn read(
        place: &mut *mut Self,
        cf: *mut ngx_conf_t,
        line: DictionaryLine<'_>,
    ) -> Result<(), String> {
        // SAFETY: see above. A list is one of this Store, which nothing else uses now.
        unsafe {
            let store = Self::get(place, (*cf).pool).ok_or("no memory")?;
            match line {
                DictionaryLine::StrictPath => store.loader.set_strict_path(),
                DictionaryLine::TrustHashes => store.loader.set_trust_hashes(),
                DictionaryLine::File(file, list) => {
                    if list.is_null() {
                        store.lists.push(Box::default());
                        if let Some(new) = store.lists.last_mut() {
                            *list = &raw mut **new;
                        }
                    }
                    let hash = (!file.hash.is_empty()).then(|| file.hash.as_bytes());
                    let list = list.as_mut().ok_or("no memory")?;
                    let dictionaries = &mut list.dictionaries;
                    let added = dictionaries.add(&mut store.loader, path(&file.path), hash)?;
                    if added.exceeds_window() {
                        ngx_conf_log_error!(
                            NGX_LOG_WARN,
                            cf,
                            "the dictionary \"{}\" exceeds this module's 8 MiB dcz window: \
                             its start is never used",
                            file.path
                        );
                    }
                    #[cfg(feature = "brotli")]
                    {
                        list.files += 1;
                    }
                    Ok(())
                }
            }
        }
    }

    /// How many files were hashed: `$zstd_dcz_dicts_hashed`.
    pub fn hashed(&self) -> usize {
        self.loader.hashed()
    }

    /// Prepares the dictionaries of a location for dcb, unless another location did. Whether
    /// Brotli has one of them now.
    #[cfg(feature = "brotli")]
    fn prepare_brotli(&mut self, cf: *mut ngx_conf_t, list: &List) -> Result<bool, String> {
        let left_out = list.dictionaries.prepare_brotli(&mut self.loader)?;
        if let Some(path) = left_out.first().filter(|_| !self.warned_brotli) {
            self.warned_brotli = true;
            ngx_conf_log_error!(
                NGX_LOG_WARN,
                cf,
                "the dictionaries for dcb take more than 64 MiB once they are prepared, so \
                 \"{}\" is not, and maybe others: no response is dcb with it. Fewer or \
                 smaller dictionaries need less",
                path.display()
            );
        }
        Ok(left_out.len() < list.files)
    }

    /// A build without Brotli has no dcb.
    #[cfg(not(feature = "brotli"))]
    fn prepare_brotli(&mut self, _: *mut ngx_conf_t, _: &List) -> Result<bool, String> {
        Ok(false)
    }

    /// Prepares the dictionaries of a location for every level that its responses can have, and
    /// reads that of `zstd_dict_file` if the location is the first one that uses it.
    ///
    /// # Safety
    /// As for `read()`, before nginx starts the worker processes. `list` must be null or from
    /// `read()`.
    pub unsafe fn prepare(
        place: &mut *mut Self,
        cf: *mut ngx_conf_t,
        rules: Rules<'_>,
    ) -> Result<Location, String> {
        let Rules {
            list,
            dcz,
            dcb,
            dcb_first,
            plain,
            levels,
            window,
            assume_tls,
        } = rules;
        let mut location = Location {
            list: None,
            dcz: false,
            dcb: false,
            dcb_first,
            brotli: false,
            plain: None,
            assume_tls,
            window,
        };
        let dcz = dcz && !levels.is_empty();
        let list = if dcz || dcb { list } else { ptr::null_mut() };
        if list.is_null() && (levels.is_empty() || plain.is_empty()) {
            return Ok(location);
        }
        // SAFETY: see above. The list is one of this Store, which nothing changes now, and
        // both are where they are until the Store goes.
        unsafe {
            let store = Self::get(place, (*cf).pool).ok_or("no memory")?;
            if let Some(list) = list.as_ref() {
                for level in levels.iter().filter(|_| dcz) {
                    let loader = &mut store.loader;
                    let left_out = list.dictionaries.prepare(loader, (*level).into())?;
                    if let Some(path) = left_out.first().filter(|_| !store.warned) {
                        store.warned = true;
                        ngx_conf_log_error!(
                            NGX_LOG_WARN,
                            cf,
                            "the dictionaries for dcz take more than 64 MiB once they are \
                             prepared, so \"{}\" is not, and maybe others: that costs every \
                             response with it a lot of time. A lower \"zstd_comp_level\" or \
                             fewer dictionaries need less",
                            path.display()
                        );
                    }
                }
                if dcb {
                    location.brotli = store.prepare_brotli(cf, list)?;
                }
                location.list = Some(NonNull::from(list));
                (location.dcz, location.dcb) = (dcz, dcb);
            }
            if !levels.is_empty() && !plain.is_empty() {
                let dictionary = match &store.plain {
                    Some(dictionary) => dictionary,
                    None => {
                        let read = store.loader.plain(path(plain))?;
                        store.plain.insert(Box::new(read))
                    }
                };
                for level in levels {
                    store
                        .loader
                        .prepare(path(plain), dictionary, (*level).into())?;
                }
                location.plain = Some(NonNull::from(&**dictionary));
            }
        }
        Ok(location)
    }
}

/// Runs when nginx destroys the pool of the configuration.
unsafe extern "C" fn free(store: *mut c_void) {
    // SAFETY: Store::get() made this box, and nginx runs a cleanup once. The locations that
    // point into it are in the same pool, and no request is left that uses one.
    drop(unsafe { Box::from_raw(store.cast::<Store>()) });
}

/// What a location needs of the dictionaries.
pub struct Rules<'a> {
    /// Those of `zstd_dcz_dict_file`, null without one.
    pub list: *mut List,
    /// Whether responses can get dcz, and dcb.
    pub dcz: bool,
    pub dcb: bool,
    /// dcb goes before dcz for a client that likes both as much.
    pub dcb_first: bool,
    /// That of `zstd_dict_file`, with its full path. Empty if it is not for this location.
    pub plain: &'a ngx_str_t,
    /// All levels at which a response can get zstd or dcz. Empty if neither is offered.
    pub levels: &'a [i8],
    /// The largest window, as a power of two.
    pub window: u8,
    /// `zstd_dcz_assume_secure_transport`.
    pub assume_tls: bool,
}

/// What a location has. Zeroed memory is a location without a dictionary.
#[derive(Clone, Copy)]
pub struct Location {
    /// Only if a response here can be dcz or dcb.
    list: Option<NonNull<List>>,
    dcz: bool,
    dcb: bool,
    dcb_first: bool,
    /// Whether Brotli has one of the dictionaries in `list`.
    brotli: bool,
    plain: Option<NonNull<Dictionary>>,
    assume_tls: bool,
    window: u8,
}

/// A dictionary for one response.
#[derive(Clone, Copy)]
pub struct Offer {
    dictionary: NonNull<Dictionary>,
    /// The largest window, as a power of two. Only zstd needs to have the dictionary in it.
    window: u8,
    /// For Brotli and the coding dcb. If not, it is for zstd.
    brotli: bool,
}

impl Location {
    /// Whether a response can be dcz or dcb here, for some client.
    pub fn has_named(&self) -> bool {
        self.list.is_some()
    }

    /// Whether zstd has the dictionaries for dcz here.
    pub fn has_dcz(&self) -> bool {
        self.dcz
    }

    pub fn has_dcb(&self) -> bool {
        self.dcb
    }

    /// Whether some client can get dcb here: not if Brotli has none of the dictionaries, see
    /// `Offer::for_brotli()`.
    pub fn can_dcb(&self) -> bool {
        self.dcb && self.brotli
    }

    /// Whether dcb goes before dcz for a client that likes both as much.
    pub fn dcb_first(&self) -> bool {
        self.dcb_first
    }

    /// The dictionary for the coding that the client likes best of dcz and dcb, by their
    /// weights: 0 for one that is out of the question.
    ///
    /// # Safety
    /// As for `named()`.
    pub unsafe fn best(&self, r: *mut ngx_http_request_t, dcz: u16, dcb: u16) -> Option<Offer> {
        // SAFETY: see above.
        let [with_zstd, with_brotli] = unsafe { self.named(r, dcz, dcb) };
        if dcb > dcz || (dcb == dcz && self.dcb_first()) {
            with_brotli.or(with_zstd)
        } else {
            with_zstd.or(with_brotli)
        }
    }

    /// The dictionary for dcz and that for dcb, if the client has one of this location and may
    /// have the body with it. It is the same one. The weights are those in its Accept-Encoding.
    ///
    /// # Safety
    /// `r` must be live, in the location of `self`.
    pub unsafe fn named(
        &self,
        r: *mut ngx_http_request_t,
        dcz: u16,
        dcb: u16,
    ) -> [Option<Offer>; 2] {
        let dcz = if self.dcz { dcz } else { 0 };
        let dcb = if self.dcb { dcb } else { 0 };
        // SAFETY: see above.
        let offer = unsafe { self.find(r, dcz.max(dcb)) };
        [
            offer.filter(|_| dcz != 0),
            offer.filter(|_| dcb != 0).and_then(Offer::for_brotli),
        ]
    }

    /// The dictionary that the client names, for zstd. `weight` is the highest of the codings
    /// that can use it.
    ///
    /// # Safety
    /// As for `named()`.
    unsafe fn find(&self, r: *mut ngx_http_request_t, weight: u16) -> Option<Offer> {
        // Before anything else, because the weight is 0 for almost every request.
        let list = self.list.filter(|_| weight != 0)?;
        // SAFETY: r is live, and this is nginx's list of request headers. The list of
        // dictionaries lives as long as the configuration, and nothing changes it.
        unsafe {
            let request = Request {
                main: ptr::eq((*r).main, r),
                tls: autocompress_tls(r) != 0,
                assume_tls: self.assume_tls,
            };
            let headers = &(*r).headers_in.headers;
            let lines = |name: &'static str| {
                list_iterator(headers)
                    .filter(|(key, _)| key.as_bytes().eq_ignore_ascii_case(name.as_bytes()))
                    .map(|(_, value)| value.as_bytes())
            };
            let hash = request.dictionary(
                weight,
                lines("Available-Dictionary"),
                lines("Sec-Fetch-Site"),
            )?;
            let dictionary = list.as_ref().dictionaries.find(&hash)?;
            Some(Offer {
                dictionary: NonNull::from(dictionary),
                window: self.window,
                brotli: false,
            })
        }
    }

    /// The dictionary for every zstd body here, if there is one.
    pub fn plain(&self) -> Option<Offer> {
        self.plain.map(|dictionary| Offer {
            dictionary,
            window: self.window,
            brotli: false,
        })
    }

    /// Tells caches that the client's dictionary decides, and the site that asks: on every
    /// response that could have been dcz or dcb for some client. None if there is no memory.
    ///
    /// # Safety
    /// `r` must be live, and its header not sent.
    pub unsafe fn vary(&self, r: *mut ngx_http_request_t) -> Option<()> {
        const VALUE: ngx_str_t = ngx_string!("Available-Dictionary, Sec-Fetch-Site");
        if !self.has_named() {
            return Some(());
        }
        // SAFETY: r is live; ngx_list_push() returns room for one header or null.
        unsafe {
            let there = has_response_header(r, |header| {
                header.key.as_bytes().eq_ignore_ascii_case(b"Vary")
                    && header.value.as_bytes() == VALUE.as_bytes()
            });
            if !there {
                let headers = &raw mut (*r).headers_out.headers;
                let header = NonNull::new(ngx_list_push(headers).cast::<ngx_table_elt_t>())?;
                header.write(ngx_table_elt_t {
                    hash: 1,
                    key: ngx_string!("Vary"),
                    value: VALUE,
                    lowcase_key: ptr::null_mut(),
                    next: ptr::null_mut(),
                });
            }
        }
        Some(())
    }
}

impl Offer {
    fn dictionary(&self) -> &Dictionary {
        // SAFETY: it is in the Store of the configuration of a request, which nginx keeps for as
        // long as the request, and an Offer is never kept longer.
        unsafe { self.dictionary.as_ref() }
    }

    /// The same dictionary for Brotli, if it was prepared for that.
    #[cfg(feature = "brotli")]
    fn for_brotli(self) -> Option<Self> {
        self.dictionary().brotli()?;
        Some(Self {
            brotli: true,
            ..self
        })
    }

    #[cfg(not(feature = "brotli"))]
    fn for_brotli(self) -> Option<Self> {
        None
    }

    /// The coding without a dictionary that has the same compressor.
    pub fn coding(self) -> Coding {
        if self.brotli {
            Coding::Br
        } else {
            Coding::Zstd
        }
    }

    pub fn codec(self) -> Codec {
        if self.brotli {
            Codec::BrotliDictionary
        } else {
            Codec::ZstdDictionary
        }
    }

    pub fn wrapper(self) -> Wrapper {
        if self.brotli {
            Wrapper::Dcb
        } else {
            self.dictionary().wrapper()
        }
    }

    /// The level for this one, or the nearest that Brotli has with a dictionary.
    pub fn level(self, level: i8) -> i8 {
        #[cfg(feature = "brotli")]
        if self.brotli {
            use crate::codec::brotli_dictionary::LEVELS;
            return i32::from(level).clamp(*LEVELS.start(), *LEVELS.end()) as i8;
        }
        level
    }

    /// The window of zstd for a body of this length, as a power of two.
    pub fn window(self, length: Option<u64>) -> u8 {
        self.dictionary().window(length, self.window)
    }

    /// The memory for a compressor of this kind and a body of this length: `Need::own`.
    pub fn memory(self, kind: Kind, length: Option<u64>) -> usize {
        if self.brotli {
            return kind.need(length).own;
        }
        self.dictionary()
            .most_memory(kind.level, kind.window, length)
    }

    /// The same dictionary with a smaller window.
    pub fn with_window(self, window: u8) -> Self {
        Self { window, ..self }
    }

    /// Gives it to the compressor, for its next body.
    pub fn attach(self, encoder: &mut Encoder) -> Result<(), CodecError> {
        encoder.set_dictionary(self.dictionary())
    }
}

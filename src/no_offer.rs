// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! src/offer.rs for a build without zstd: the directives for the dictionaries do nothing, and
//! no location has one. nginx refuses `zstd on` there.

use nginx_sys::{ngx_conf_t, ngx_http_request_t, ngx_str_t};

use crate::choose::Coding;
use crate::codec::{Codec, CodecError, Encoder, Kind, Wrapper};
use crate::legacy::DictionaryLine;

pub const WINDOW: u8 = 23;

/// There is none.
pub enum List {}

/// There is none.
pub enum Store {}

impl Store {
    /// # Safety
    /// None are needed here.
    pub unsafe fn read(
        _: &mut *mut Self,
        _: *mut ngx_conf_t,
        _: DictionaryLine<'_>,
    ) -> Result<(), String> {
        Ok(())
    }

    pub fn hashed(&self) -> usize {
        match *self {}
    }

    /// # Safety
    /// None are needed here.
    pub unsafe fn prepare(
        _: &mut *mut Self,
        _: *mut ngx_conf_t,
        _: Rules<'_>,
    ) -> Result<Location, String> {
        Ok(Location)
    }
}

#[expect(dead_code, reason = "nothing reads them here")]
pub struct Rules<'a> {
    pub list: *mut List,
    pub dcz: bool,
    pub dcb: bool,
    pub dcb_first: bool,
    pub plain: &'a ngx_str_t,
    pub levels: &'a [i8],
    pub window: u8,
    pub assume_tls: bool,
}

#[derive(Clone, Copy)]
pub struct Location;

/// There is none.
#[derive(Clone, Copy)]
pub enum Offer {}

impl Location {
    pub fn has_named(&self) -> bool {
        false
    }

    pub fn has_dcz(&self) -> bool {
        false
    }

    pub fn has_dcb(&self) -> bool {
        false
    }

    pub fn can_dcb(&self) -> bool {
        false
    }

    pub fn dcb_first(&self) -> bool {
        false
    }

    /// # Safety
    /// None are needed here.
    pub unsafe fn best(&self, _: *mut ngx_http_request_t, _: u16, _: u16) -> Option<Offer> {
        None
    }

    /// # Safety
    /// None are needed here.
    pub unsafe fn named(&self, _: *mut ngx_http_request_t, _: u16, _: u16) -> [Option<Offer>; 2] {
        [None, None]
    }

    pub fn plain(&self) -> Option<Offer> {
        None
    }

    /// # Safety
    /// None are needed here.
    pub unsafe fn vary(&self, _: *mut ngx_http_request_t) -> Option<()> {
        Some(())
    }
}

impl Offer {
    pub fn coding(self) -> Coding {
        match self {}
    }

    pub fn codec(self) -> Codec {
        match self {}
    }

    pub fn level(self, _: i8) -> i8 {
        match self {}
    }

    pub fn wrapper(self) -> Wrapper {
        match self {}
    }

    pub fn window(self, _: Option<u64>) -> u8 {
        match self {}
    }

    pub fn memory(self, _: Kind, _: Option<u64>) -> usize {
        match self {}
    }

    pub fn with_window(self, _: u8) -> Self {
        match self {}
    }

    pub fn attach(self, _: &mut Encoder) -> Result<(), CodecError> {
        match self {}
    }
}

// Copyright (C) Igor Sysoev
// Copyright (C) Nginx, Inc.
// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause
//
// The header filter is ported from ngx_http_gzip_filter_module.c.

//! The header filter.
//!
//! Safety, for every function here that takes a request: nginx calls the
//! filters on the worker's only thread with a live request, so the request and
//! everything nginx hangs off it (connection, pool, configuration) is valid for
//! the whole call.

use core::mem::{offset_of, size_of_val};
use std::panic::{AssertUnwindSafe, catch_unwind};

use nginx_sys::{
    NGX_ERROR, NGX_HTTP_FORBIDDEN, NGX_HTTP_NOT_FOUND, NGX_HTTP_OK, NGX_LOG_ALERT, NGX_OK,
    ngx_http_gzip_ok, ngx_http_output_header_filter_pt, ngx_http_request_t,
    ngx_http_test_content_type, ngx_http_top_header_filter, ngx_http_weak_etag, ngx_int_t,
    ngx_list_push, ngx_table_elt_t,
};
use ngx::{ngx_log_error, ngx_string};

use crate::{LocConf, ngx_http_zlibng_filter_module};

const ERROR: ngx_int_t = NGX_ERROR as ngx_int_t;

/// The request cannot go on; nginx gets `NGX_ERROR`.
struct Failed;

/// The next filter in nginx's chain, written only while nginx configures itself.
static mut NEXT_HEADER: ngx_http_output_header_filter_pt = None;

/// Where nginx keeps the request flags this module uses, as bit numbers in
/// `_bitfield_1`.
///
/// The generated accessors are wrong for `ngx_http_request_t`: bindgen 0.72
/// assumes that a group of bit-fields starts on a 32-bit boundary, but this one
/// shares its first word with `port`. The compiler therefore moves
/// `uri_changes` to the next word and every later flag along with it.
#[derive(Clone, Copy)]
struct Flags {
    gzip_tested: usize,
    gzip_ok: usize,
    gzip_vary: usize,
    header_only: usize,
    need_in_memory: usize,
    allow_ranges: usize,
}

static mut FLAGS: Option<Flags> = None;

impl Flags {
    /// Lets nginx show where it keeps `gzip_tested`; the others follow it.
    fn locate() -> Option<Self> {
        type Request = ngx_http_request_t;
        let position = |set: &dyn Fn(&mut Request)| {
            // SAFETY: all zeroes is a valid request structure: integers, null
            // pointers and absent callbacks.
            let mut r: Request = unsafe { core::mem::zeroed() };
            set(&mut r);
            (0..8 * size_of_val(&r._bitfield_1)).find(|&bit| r._bitfield_1.get_bit(bit))
        };

        // SAFETY: for a request that is not its own main request,
        // ngx_http_gzip_ok only sets gzip_tested and returns.
        let actual = position(&|r| _ = unsafe { ngx_http_gzip_ok(r) })?;
        let shift = actual.checked_sub(position(&|r| r.set_gzip_tested(1))?)?;

        // Only a field wider than one bit can cause another move.
        let start = 8 * offset_of!(Request, _bitfield_1) + shift;
        let crosses = |set, width| Some((start + position(set)?) % 32 + width > 32);
        if crosses(&|r| r.set_limit_conn_status(3), 2)?
            || crosses(&|r| r.set_limit_req_status(7), 3)?
            || crosses(&|r| r.set_buffered(15), 4)?
        {
            return None;
        }

        Some(Self {
            gzip_tested: actual,
            gzip_ok: shift + position(&|r| r.set_gzip_ok(1))?,
            gzip_vary: shift + position(&|r| r.set_gzip_vary(1))?,
            header_only: shift + position(&|r| r.set_header_only(1))?,
            need_in_memory: shift + position(&|r| r.set_main_filter_need_in_memory(1))?,
            allow_ranges: shift + position(&|r| r.set_allow_ranges(1))?,
        })
    }
}

/// Puts the filters at the head of nginx's chain. False if this nginx keeps its
/// request flags in a way the module does not understand.
///
/// # Safety
/// Only for the module's postconfiguration callback: nothing else runs then.
pub unsafe fn install() -> bool {
    let flags = Flags::locate();
    // SAFETY: see above; no request is served while these are changed.
    unsafe {
        FLAGS = flags;
        NEXT_HEADER = ngx_http_top_header_filter;
        ngx_http_top_header_filter = Some(header_filter);
    }
    flags.is_some()
}

/// Runs a filter so that a panic ends this request, not the worker. The panic
/// message goes to stderr, which nginx points at its error log.
unsafe fn contained(
    r: *mut ngx_http_request_t,
    place: &str,
    filter: impl FnOnce() -> Result<ngx_int_t, Failed>,
) -> ngx_int_t {
    match catch_unwind(AssertUnwindSafe(filter)) {
        Ok(Ok(rc)) => return rc,
        Ok(Err(Failed)) => {}
        Err(_) => {
            // SAFETY: r is live, see the module comment.
            let log = unsafe { (*(*r).connection).log };
            ngx_log_error!(
                NGX_LOG_ALERT,
                log,
                "zlibng: panic in the {place}, request ended"
            );
        }
    }
    ERROR
}

unsafe fn next_header(r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_HEADER was set by install() before any request.
    unsafe { NEXT_HEADER.map(|next| next(r)).ok_or(Failed) }
}

unsafe extern "C" fn header_filter(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment.
    unsafe {
        contained(r, "header filter", || {
            let flags = FLAGS.ok_or(Failed)?;
            if eligible(r, &flags) {
                start(r, &flags)?;
            }
            next_header(r)
        })
    }
}

/// Stock gzip's rules, in stock gzip's order.
unsafe fn eligible(r: *mut ngx_http_request_t, flags: &Flags) -> bool {
    // SAFETY: r is live; its location configuration for this module was made by
    // create_loc_conf.
    unsafe {
        let conf: *mut LocConf =
            (*(*r).loc_conf.add(ngx_http_zlibng_filter_module.ctx_index)).cast();
        let out = &raw mut (*r).headers_out;
        let encoding = (*out).content_encoding;

        if (*conf).enable == 0
            || !matches!(
                (*out).status as u32,
                NGX_HTTP_OK | NGX_HTTP_FORBIDDEN | NGX_HTTP_NOT_FOUND
            )
            || (!encoding.is_null() && (*encoding).value.len != 0)
            || ((*out).content_length_n != -1
                && (*out).content_length_n < (*conf).min_length as i64)
            || ngx_http_test_content_type(r, &raw mut (*conf).types).is_null()
            || (*r)._bitfield_1.get_bit(flags.header_only)
        {
            return false;
        }

        // From here on the answer depends on the client, so nginx sends Vary
        // when gzip_vary is on, even if this client gets the plain body.
        (*r)._bitfield_1.set_bit(flags.gzip_vary, true);

        if (*r)._bitfield_1.get_bit(flags.gzip_tested) {
            (*r)._bitfield_1.get_bit(flags.gzip_ok)
        } else {
            ngx_http_gzip_ok(r) == NGX_OK as ngx_int_t
        }
    }
}

/// Marks the response as gzip.
unsafe fn start(r: *mut ngx_http_request_t, flags: &Flags) -> Result<(), Failed> {
    // SAFETY: r is live; ngx_list_push returns room for one header or null.
    unsafe {
        let out = &raw mut (*r).headers_out;
        let header: *mut ngx_table_elt_t = ngx_list_push(&raw mut (*out).headers).cast();
        if header.is_null() {
            return Err(Failed);
        }
        header.write(ngx_table_elt_t {
            hash: 1,
            key: ngx_string!("Content-Encoding"),
            value: ngx_string!("gzip"),
            lowcase_key: core::ptr::null_mut(),
            next: core::ptr::null_mut(),
        });
        (*out).content_encoding = header;

        // zlib-ng reads the body from memory, so files must be read, not sent.
        (*r)._bitfield_1.set_bit(flags.need_in_memory, true);

        // ngx_http_clear_content_length() and ngx_http_clear_accept_ranges()
        // are macros without a binding.
        (*out).content_length_n = -1;
        (*r)._bitfield_1.set_bit(flags.allow_ranges, false);
        for field in [
            &raw mut (*out).content_length,
            &raw mut (*out).accept_ranges,
        ] {
            if !(*field).is_null() {
                (**field).hash = 0;
                *field = core::ptr::null_mut();
            }
        }
        ngx_http_weak_etag(r);
    }
    Ok(())
}

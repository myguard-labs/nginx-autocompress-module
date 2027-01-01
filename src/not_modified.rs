// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What a page looked like before nginx made a 304 of it. A separate module in the same
//! shared object, because it needs a place of its own in the chain of header filters.
//!
//! A 304 needs the headers that the page would have had (RFC 9110, section 15.4.5): `Vary`,
//! and the weak `ETag` if the client gets the page compressed or unpacked. nginx compares the
//! client's conditions first and takes type, length and coding out of the header, so that the
//! filters of `filter.rs` and `decompress.rs`, which come later, could not tell what the page
//! was. This one comes just before nginx does that. It saves the coding, the content type and
//! the length of the body while nginx compares the original validators.
//!
//! Safety, for every function here that takes a request: nginx calls the header filters on
//! the worker's only thread with a live request.

use core::cell::Cell;
use core::ffi::{CStr, c_void};
use core::ptr;

use nginx_sys::{
    NGX_DECLINED, NGX_ERROR, NGX_HTTP_MODULE, NGX_HTTP_NOT_MODIFIED, NGX_HTTP_OK, NGX_OK,
    ngx_conf_t, ngx_http_module_t, ngx_http_output_header_filter_pt, ngx_http_request_t,
    ngx_http_top_header_filter, ngx_int_t, ngx_module_t, ngx_str_t, ngx_table_elt_t, ngx_uint_t,
    off_t,
};

unsafe extern "C" {
    fn autocompress_save_bypass_state(r: *mut ngx_http_request_t) -> *mut c_void;
    fn autocompress_cache_turbo_page(
        r: *mut ngx_http_request_t,
        var: *const nginx_sys::ngx_http_variable_t,
        length: *mut off_t,
        content_type: *mut ngx_str_t,
    ) -> ngx_int_t;
    fn autocompress_probe_headers(
        r: *mut ngx_http_request_t,
        headers_filter: ngx_http_output_header_filter_pt,
        inspect: unsafe extern "C" fn(*mut ngx_http_request_t) -> ngx_uint_t,
        result: *mut ngx_uint_t,
        bypass_state: *mut c_void,
    ) -> ngx_int_t;
}

/// The next filter in nginx's chain, written only while nginx configures itself.
static mut NEXT: ngx_http_output_header_filter_pt = None;
static mut HEADERS: ngx_http_output_header_filter_pt = None;
static mut AFTER_HEADERS: ngx_http_output_header_filter_pt = None;
static mut BRACKETS_HEADERS: bool = false;

static CTX: ngx_http_module_t = ngx_http_module_t {
    preconfiguration: None,
    postconfiguration: Some(postconfiguration),
    create_main_conf: None,
    init_main_conf: None,
    create_srv_conf: None,
    merge_srv_conf: None,
    create_loc_conf: None,
    merge_loc_conf: None,
};

#[unsafe(no_mangle)]
pub static mut ngx_http_autocompress_not_modified_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    type_: NGX_HTTP_MODULE as _,
    ..ngx_module_t::default()
};

// Bracket nginx's headers filter so a probe uses the same merged add_header and expires
// configuration as the 200. Its headers must never reach the rest of the filter chain.
static BEFORE_HEADERS_CTX: ngx_http_module_t = ngx_http_module_t {
    postconfiguration: Some(before_headers_init),
    ..CTX
};

static AFTER_HEADERS_CTX: ngx_http_module_t = ngx_http_module_t {
    postconfiguration: Some(after_headers_init),
    ..CTX
};

#[unsafe(no_mangle)]
pub static mut ngx_http_autocompress_before_headers_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(BEFORE_HEADERS_CTX).cast_mut().cast(),
    type_: NGX_HTTP_MODULE as _,
    ..ngx_module_t::default()
};

#[unsafe(no_mangle)]
pub static mut ngx_http_autocompress_after_headers_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(AFTER_HEADERS_CTX).cast_mut().cast(),
    type_: NGX_HTTP_MODULE as _,
    ..ngx_module_t::default()
};

unsafe extern "C" fn before_headers_init(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: nginx is configuring the filters before serving requests.
    unsafe {
        BRACKETS_HEADERS = brackets_headers(cf);
        HEADERS = ngx_http_top_header_filter;
        ngx_http_top_header_filter = Some(before_headers);
    }
    NGX_OK as ngx_int_t
}

unsafe extern "C" fn after_headers_init(_: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: nginx is configuring the filters before serving requests.
    unsafe {
        AFTER_HEADERS = ngx_http_top_header_filter;
        ngx_http_top_header_filter = Some(after_headers);
    }
    NGX_OK as ngx_int_t
}

/// A separately loaded HTTP module can insert another filter inside the bracket. Only
/// call the probe when both neighbours of nginx's headers module are ours.
unsafe fn brackets_headers(cf: *mut ngx_conf_t) -> bool {
    // SAFETY: configuration is live, and nginx's module array and names are initialized.
    unsafe {
        let cycle = &*(*cf).cycle;
        let modules = core::slice::from_raw_parts(cycle.modules, cycle.modules_n);
        modules.windows(3).any(|entries| {
            ptr::eq(
                entries[0],
                &raw const ngx_http_autocompress_after_headers_module,
            ) && ptr::eq(
                entries[2],
                &raw const ngx_http_autocompress_before_headers_module,
            ) && CStr::from_ptr((*entries[1]).name) == c"ngx_http_headers_filter_module"
        })
    }
}

unsafe fn headers_probe_slot(r: *mut ngx_http_request_t) -> *mut *mut c_void {
    // SAFETY: r is live and the trailing filter owns this context slot.
    unsafe {
        (*r).ctx
            .add(ngx_http_autocompress_after_headers_module.ctx_index)
    }
}

/// The headers of the 200 allow no other body, see `filter::has_fixed_header()`.
const FIXED: ngx_uint_t = 1;
const CACHE_TURBO_VETO: ngx_uint_t = 2;

/// All that the choice of a coding reads from the headers of a 200, as bits.
unsafe extern "C" fn read_header_policy(r: *mut ngx_http_request_t) -> ngx_uint_t {
    // SAFETY: the probe calls this with the replayed 200 headers still installed.
    unsafe {
        let fixed = crate::filter::has_fixed_header(r);
        let cache_turbo_veto = (*crate::filter::loc_conf(r)).mode == crate::Mode::On
            && crate::filter::cache_turbo_header_veto(r);
        (FIXED * ngx_uint_t::from(fixed)) | (CACHE_TURBO_VETO * ngx_uint_t::from(cache_turbo_veto))
    }
}

unsafe extern "C" fn before_headers(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live. A local 304 has a snapshot while nginx runs the header chain.
    unsafe {
        let result =
            if BRACKETS_HEADERS && (*r).headers_out.status == NGX_HTTP_NOT_MODIFIED as ngx_uint_t {
                with_page(r, || {
                    let slot = headers_probe_slot(r);
                    slot.write(ptr::without_provenance_mut(1));
                    let mut policy = 0;
                    let result = autocompress_probe_headers(
                        r,
                        HEADERS,
                        read_header_policy,
                        &mut policy,
                        bypass_state(r),
                    );
                    slot.write(ptr::null_mut());
                    if result == NGX_OK as ngx_int_t {
                        (*(*place(r)).cast::<Page>())
                            .header_policy
                            .set(Some(policy));
                    }
                    result
                })
                .unwrap_or(NGX_OK as ngx_int_t)
            } else {
                NGX_OK as ngx_int_t
            };
        if result != NGX_OK as ngx_int_t {
            return result;
        }
        HEADERS.map_or(NGX_ERROR as ngx_int_t, |next| next(r))
    }
}

unsafe extern "C" fn after_headers(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live. A probe must end here, before any filter can send the header.
    unsafe {
        if !(*headers_probe_slot(r)).is_null() {
            return NGX_OK as ngx_int_t;
        }
        AFTER_HEADERS.map_or(NGX_ERROR as ngx_int_t, |next| next(r))
    }
}

unsafe extern "C" fn postconfiguration(_: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the postconfiguration callback: no request is served now.
    unsafe {
        NEXT = ngx_http_top_header_filter;
        ngx_http_top_header_filter = Some(header_filter);
    }
    NGX_OK as ngx_int_t
}

/// The request context holds a pointer to the snapshot only during the synchronous filter call.
unsafe fn place(r: *mut ngx_http_request_t) -> *mut *mut c_void {
    // SAFETY: r is live, and nginx has a place for every module's context.
    unsafe {
        (*r).ctx
            .add(ngx_http_autocompress_not_modified_module.ctx_index)
    }
}

/// Every response comes through here, so the first test is the one that most of them fail.
unsafe extern "C" fn header_filter(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment, and postconfiguration() has set NEXT.
    // Nothing here can panic.
    unsafe {
        let input = &raw const (*r).headers_in;
        if (*r).headers_out.status == NGX_HTTP_NOT_MODIFIED as ngx_uint_t
            || !((*input).if_none_match.is_null() && (*input).if_modified_since.is_null())
        {
            let out = &raw const (*r).headers_out;
            let encoding = (*out).content_encoding;
            // A page that has a coding already is only for this module if it may unpack it.
            let wanted = if encoding.is_null() || (*encoding).value.len == 0 {
                crate::filter::enabled(r)
            } else {
                (*crate::filter::loc_conf(r)).own.decompress == 1
            };
            if ptr::eq((*r).main, r) && wanted {
                let mut page = Page::read(r);
                match (*out).status as ngx_int_t {
                    NGX_HTTP_OK => {}
                    NGX_HTTP_NOT_MODIFIED
                        if (*crate::filter::loc_conf(r)).mode != crate::Mode::On =>
                    {
                        return NEXT.map_or(NGX_ERROR, |next| next(r));
                    }
                    NGX_HTTP_NOT_MODIFIED => {
                        let source = (*crate::request_main_conf(r)).cache_turbo_page;
                        match autocompress_cache_turbo_page(
                            r,
                            source,
                            page.length.as_ptr(),
                            &raw mut page.content_type,
                        ) {
                            NGX_OK => page.type_len = page.content_type.len,
                            NGX_DECLINED => return NEXT.map_or(NGX_ERROR, |next| next(r)),
                            _ => return NGX_ERROR,
                        }
                    }
                    _ => return NEXT.map_or(NGX_ERROR, |next| next(r)),
                }
                if crate::filter::has_bypass(r) {
                    page.bypass_state = autocompress_save_bypass_state(r);
                }
                let slot = place(r);
                let saved = slot.replace((&raw const page).cast_mut().cast());
                let result = NEXT.map_or(NGX_ERROR as ngx_int_t, |next| next(r));
                slot.write(saved);
                return result;
            }
        }
        NEXT.map_or(NGX_ERROR as ngx_int_t, |next| next(r))
    }
}

struct Page {
    /// The page's own coding, or null.
    encoding: Cell<*mut ngx_table_elt_t>,
    /// That of `encoding`. nginx makes it 0, so that it does not send the header.
    encoding_hash: ngx_uint_t,
    length: Cell<off_t>,
    content_type: ngx_str_t,
    type_len: usize,
    bypass_state: *mut c_void,
    /// From `read_header_policy()`. None before the probe, or if there is none.
    header_policy: Cell<Option<ngx_uint_t>>,
}

impl Page {
    unsafe fn read(r: *mut ngx_http_request_t) -> Self {
        // SAFETY: r is live, and so are its headers.
        unsafe {
            let encoding = (*r).headers_out.content_encoding;
            let encoding_hash = encoding.as_ref().map_or(0, |header| header.hash);
            Self {
                encoding: Cell::new(encoding),
                encoding_hash,
                length: Cell::new((*r).headers_out.content_length_n),
                content_type: (*r).headers_out.content_type,
                type_len: (*r).headers_out.content_type_len,
                bypass_state: ptr::null_mut(),
                header_policy: Cell::new(None),
            }
        }
    }

    unsafe fn write(&self, r: *mut ngx_http_request_t) {
        // SAFETY: r is live, and so are its headers: they are in the request pool.
        unsafe {
            (*r).headers_out.content_encoding = self.encoding.get();
            if let Some(header) = self.encoding.get().as_mut() {
                header.hash = self.encoding_hash;
            }
            (*r).headers_out.content_length_n = self.length.get();
            (*r).headers_out.content_type = self.content_type;
            (*r).headers_out.content_type_len = self.type_len;
        }
    }
}

struct Restore {
    request: *mut ngx_http_request_t,
    page: Page,
}

impl Drop for Restore {
    fn drop(&mut self) {
        // SAFETY: the guard stays within with_page() with a live request.
        unsafe {
            let out = &raw mut (*self.request).headers_out;
            (*out).status = NGX_HTTP_NOT_MODIFIED as ngx_uint_t;
            if let Some(header) = (*out).content_encoding.as_mut() {
                header.hash = 0;
            }
            self.page.write(self.request);
        }
    }
}

/// Runs `test` with the status, coding, type and length of the page of which nginx has made
/// this 304. `None` if it is not such a response, for example the 304 of an upstream.
pub unsafe fn with_page<T>(r: *mut ngx_http_request_t, test: impl FnOnce() -> T) -> Option<T> {
    // SAFETY: r is live. The snapshot lives in header_filter() for this call, and
    // the content type bytes are still live when nginx clears the type length.
    unsafe {
        let out = &raw mut (*r).headers_out;
        if (*out).status != NGX_HTTP_NOT_MODIFIED as ngx_uint_t {
            return None;
        }
        let page = (*place(r)).cast::<Page>().as_ref()?;
        let _restore = Restore {
            request: r,
            page: Page::read(r),
        };
        (*out).status = NGX_HTTP_OK as ngx_uint_t;
        page.write(r);
        Some(test())
    }
}

/// From here on with_page() shows the page of this 304 without its coding and its length. That
/// is how the filters after the one that unpacks see the 200. Only for a 304 for which with_page()
/// has run its test.
#[cfg(any(feature = "brotli", feature = "zstd"))]
pub unsafe fn unpacked(r: *mut ngx_http_request_t) {
    // SAFETY: r is live, and with_page() has seen the snapshot, which lives in header_filter()
    // for this call.
    unsafe {
        let page = &*(*place(r)).cast::<Page>();
        page.encoding.set(ptr::null_mut());
        page.length.set(-1);
    }
}

/// The variables and captures for the bypass of the 200, for use within with_page(): from
/// before conditional processing, and after the probe as nginx's headers filter leaves them.
/// Null without a bypass, or without the memory for this.
pub unsafe fn bypass_state(r: *mut ngx_http_request_t) -> *mut c_void {
    // SAFETY: r is live and with_page() uses the snapshot in the synchronous header chain.
    unsafe { (*(*place(r)).cast::<Page>()).bypass_state }
}

/// Whether a header of the replayed 200 forbids compression, used within with_page(). None
/// if there was no replay.
pub unsafe fn fixed(r: *mut ngx_http_request_t) -> Option<bool> {
    // SAFETY: r is live and with_page() uses the snapshot in the synchronous header chain.
    unsafe { header_policy(r).map(|policy| policy & FIXED != 0) }
}

/// Whether the replayed 200 headers disallow compression on a Cache Turbo route.
pub unsafe fn cache_turbo_veto(r: *mut ngx_http_request_t) -> Option<bool> {
    // SAFETY: r is live and with_page() uses the snapshot in the synchronous header chain.
    unsafe { header_policy(r).map(|policy| policy & CACHE_TURBO_VETO != 0) }
}

unsafe fn header_policy(r: *mut ngx_http_request_t) -> Option<ngx_uint_t> {
    // SAFETY: callers are within with_page() and the snapshot is still live.
    unsafe { (*(*place(r)).cast::<Page>()).header_policy.get() }
}

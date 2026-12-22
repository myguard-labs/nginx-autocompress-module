// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! nginx dynamic module: gzip responses with zlib-ng.

use core::ffi::c_char;
use core::ptr;
use std::panic;

use flate2::{Compress, Compression};
use nginx_sys::{
    NGX_ERROR, NGX_HTTP_MODULE, NGX_LOG_EMERG, NGX_OK, ngx_command_t, ngx_conf_t,
    ngx_http_module_t, ngx_int_t, ngx_module_t,
};
use ngx::ngx_conf_log_error;

// nginx defines NGX_HTTP_GZIP only with its gzip code; without it there is no
// ngx_http_gzip_ok() and no gzip_vary. The glob import below shadows this
// fallback whenever the generated bindings have the macro.
#[allow(dead_code)]
const NGX_HTTP_GZIP: u32 = 0;
const _: () = {
    use nginx_sys::*;
    assert!(
        NGX_HTTP_GZIP != 0,
        "this module needs nginx with http_gzip: reconfigure nginx without --without-http_gzip_module"
    );
};

static mut COMMANDS: [ngx_command_t; 1] = [ngx_command_t::empty()];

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

/// Fails the configuration test if zlib-ng cannot set up a compressor.
/// flate2 panics on that failure, so the panic is caught here.
unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    let probe = panic::catch_unwind(|| drop(Compress::new_gzip(Compression::new(2), 15)));
    if probe.is_err() {
        ngx_conf_log_error!(NGX_LOG_EMERG, cf, "zlibng: cannot initialize zlib-ng");
        return NGX_ERROR as ngx_int_t;
    }
    NGX_OK as ngx_int_t
}

#[unsafe(no_mangle)]
pub static mut ngx_http_zlibng_filter_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    commands: (&raw mut COMMANDS).cast(),
    type_: NGX_HTTP_MODULE as _,
    ..ngx_module_t::default()
};

// The three tables nginx looks up with dlsym(). `ngx::ngx_modules!` is not used
// because it exports an empty order table.

#[unsafe(no_mangle)]
pub static mut ngx_modules: [*const ngx_module_t; 2] =
    [&raw const ngx_http_zlibng_filter_module, ptr::null()];

#[unsafe(no_mangle)]
pub static mut ngx_module_names: [*const c_char; 2] =
    [c"ngx_http_zlibng_filter_module".as_ptr(), ptr::null()];

/// Filters later in this list run before this one on a response: zstd and
/// brotli win, and SSI, sub_filter, charset and friends see plain text.
#[unsafe(no_mangle)]
pub static mut ngx_module_order: [*const c_char; 19] = [
    c"ngx_http_zlibng_filter_module".as_ptr(),
    c"ngx_http_zstd_filter_module".as_ptr(),
    c"ngx_http_brotli_filter_module".as_ptr(),
    c"ngx_pagespeed".as_ptr(),
    c"ngx_http_postpone_filter_module".as_ptr(),
    c"ngx_http_ssi_filter_module".as_ptr(),
    c"ngx_http_charset_filter_module".as_ptr(),
    c"ngx_http_xslt_filter_module".as_ptr(),
    c"ngx_http_image_filter_module".as_ptr(),
    c"ngx_http_sub_filter_module".as_ptr(),
    c"ngx_http_addition_filter_module".as_ptr(),
    c"ngx_http_gunzip_filter_module".as_ptr(),
    c"ngx_http_userid_filter_module".as_ptr(),
    c"ngx_http_headers_filter_module".as_ptr(),
    c"ngx_http_copy_filter_module".as_ptr(),
    c"ngx_http_range_body_filter_module".as_ptr(),
    c"ngx_http_not_modified_filter_module".as_ptr(),
    c"ngx_http_slice_filter_module".as_ptr(),
    ptr::null(),
];

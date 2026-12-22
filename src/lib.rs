// Copyright (C) Igor Sysoev
// Copyright (C) Nginx, Inc.
// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause
//
// The directive table and the configuration merge are ported from
// ngx_http_gzip_filter_module.c.

//! nginx dynamic module: gzip responses with zlib-ng.

mod filter;

use core::ffi::{c_char, c_void};
use core::mem::{offset_of, size_of};
use core::ptr;
use std::panic;

use flate2::{Compress, Compression};
use nginx_sys::{
    NGX_CONF_1MORE, NGX_CONF_FLAG, NGX_CONF_TAKE1, NGX_ERROR, NGX_HTTP_LOC_CONF,
    NGX_HTTP_LOC_CONF_OFFSET, NGX_HTTP_MAIN_CONF, NGX_HTTP_MODULE, NGX_HTTP_SRV_CONF,
    NGX_LOG_DEBUG, NGX_LOG_EMERG, NGX_LOG_NOTICE, NGX_OK, ngx_array_t, ngx_command_t,
    ngx_conf_check_num_bounds, ngx_conf_num_bounds_t, ngx_conf_set_flag_slot,
    ngx_conf_set_num_slot, ngx_conf_set_size_slot, ngx_conf_t, ngx_flag_t, ngx_hash_t,
    ngx_http_html_default_types, ngx_http_merge_types, ngx_http_module_t, ngx_http_types_slot,
    ngx_int_t, ngx_module_t, ngx_pcalloc, ngx_str_t, ngx_uint_t,
};
use ngx::http::{HttpModuleLocationConf, NgxHttpCoreModule};
use ngx::{ngx_conf_log_error, ngx_string};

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

const UNSET: isize = -1;
const DEFAULT_LEVEL: ngx_int_t = 2;
const DEFAULT_MIN_LENGTH: isize = 20;

/// `NGX_CONF_ERROR`, which is a cast macro and so has no binding.
const CONF_ERROR: *mut c_char = usize::MAX as *mut c_char;

/// Location configuration. nginx's slot handlers write these fields by offset.
#[repr(C)]
struct LocConf {
    enable: ngx_flag_t,
    level: ngx_int_t,
    min_length: isize,
    types: ngx_hash_t,
    types_keys: *mut ngx_array_t,
}

static mut LEVEL_BOUNDS: ngx_conf_num_bounds_t = ngx_conf_num_bounds_t {
    post_handler: Some(ngx_conf_check_num_bounds),
    low: 1,
    high: 9,
};

/// A directive valid in http, server and location that fills one `LocConf` field.
const fn directive(
    name: ngx_str_t,
    args: u32,
    set: unsafe extern "C" fn(*mut ngx_conf_t, *mut ngx_command_t, *mut c_void) -> *mut c_char,
    offset: usize,
    post: *mut c_void,
) -> ngx_command_t {
    ngx_command_t {
        name,
        type_: (NGX_HTTP_MAIN_CONF | NGX_HTTP_SRV_CONF | NGX_HTTP_LOC_CONF | args) as ngx_uint_t,
        set: Some(set),
        conf: NGX_HTTP_LOC_CONF_OFFSET,
        offset,
        post,
    }
}

static mut COMMANDS: [ngx_command_t; 5] = [
    directive(
        ngx_string!("zlibng"),
        NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(LocConf, enable),
        ptr::null_mut(),
    ),
    directive(
        ngx_string!("zlibng_comp_level"),
        NGX_CONF_TAKE1,
        ngx_conf_set_num_slot,
        offset_of!(LocConf, level),
        (&raw mut LEVEL_BOUNDS).cast(),
    ),
    directive(
        ngx_string!("zlibng_min_length"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        offset_of!(LocConf, min_length),
        ptr::null_mut(),
    ),
    directive(
        ngx_string!("zlibng_types"),
        NGX_CONF_1MORE,
        ngx_http_types_slot,
        offset_of!(LocConf, types_keys),
        (&raw mut ngx_http_html_default_types).cast(),
    ),
    ngx_command_t::empty(),
];

static CTX: ngx_http_module_t = ngx_http_module_t {
    preconfiguration: None,
    postconfiguration: Some(postconfiguration),
    create_main_conf: None,
    init_main_conf: None,
    create_srv_conf: None,
    merge_srv_conf: None,
    create_loc_conf: Some(create_loc_conf),
    merge_loc_conf: Some(merge_loc_conf),
};

unsafe extern "C" fn create_loc_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory
    // is a valid LocConf: integers, null pointers and an empty hash.
    unsafe {
        let conf: *mut LocConf = ngx_pcalloc((*cf).pool, size_of::<LocConf>()).cast();
        if !conf.is_null() {
            (*conf).enable = UNSET as ngx_flag_t;
            (*conf).level = UNSET as ngx_int_t;
            (*conf).min_length = UNSET;
        }
        conf.cast()
    }
}

fn merge_value<T: Copy + PartialEq + From<i8>>(conf: &mut T, prev: T, default: T) {
    let unset = T::from(-1);
    if *conf == unset {
        *conf = if prev == unset { default } else { prev };
    }
}

unsafe extern "C" fn merge_loc_conf(
    cf: *mut ngx_conf_t,
    parent: *mut c_void,
    child: *mut c_void,
) -> *mut c_char {
    // SAFETY: both pointers come from create_loc_conf and are distinct.
    let (prev, conf) = unsafe {
        (
            &mut *parent.cast::<LocConf>(),
            &mut *child.cast::<LocConf>(),
        )
    };

    merge_value(&mut conf.enable, prev.enable, 0);
    merge_value(&mut conf.level, prev.level, DEFAULT_LEVEL);
    merge_value(&mut conf.min_length, prev.min_length, DEFAULT_MIN_LENGTH);

    // SAFETY: the pointers are the fields nginx expects, and the default type
    // list is a null-terminated array owned by nginx.
    let rc = unsafe {
        ngx_http_merge_types(
            cf,
            &mut conf.types_keys,
            &mut conf.types,
            &mut prev.types_keys,
            &mut prev.types,
            (&raw mut ngx_http_html_default_types).cast(),
        )
    };
    if !rc.is_null() {
        return CONF_ERROR;
    }

    // SAFETY: cf and its cycle are live for the whole merge.
    unsafe { log_merged(cf, conf) };
    ptr::null_mut()
}

/// Reports the merged values when the main `error_log` is at debug level. The
/// log used while parsing stops at notice, so that is the level written.
///
/// # Safety
/// `cf` must be the configuration nginx passed to the merge callback.
unsafe fn log_merged(cf: *mut ngx_conf_t, conf: &LocConf) {
    // SAFETY: cf, its cycle and, during a merge, the core location
    // configuration are valid.
    unsafe {
        if (*(*cf).cycle).new_log.log_level < NGX_LOG_DEBUG as ngx_uint_t {
            return;
        }
        let Some(core) = NgxHttpCoreModule::location_conf(&*cf) else {
            return;
        };
        ngx_conf_log_error!(
            NGX_LOG_NOTICE,
            cf,
            "zlibng: location \"{}\": enable={} level={} min_length={} types={}",
            core.name,
            conf.enable,
            conf.level,
            conf.min_length,
            type_names(&conf.types)
        );
    }
}

/// The MIME types in a merged types hash, sorted; `*` when every type matches.
///
/// # Safety
/// `types` must be a hash built by nginx, or zeroed.
unsafe fn type_names(types: &ngx_hash_t) -> String {
    let mut names = Vec::new();
    for bucket in 0..types.size {
        // SAFETY: an nginx hash has `size` buckets, each null or a run of
        // pointer-aligned elements ended by one with a null value.
        unsafe {
            let mut element = *types.buckets.add(bucket);
            while !element.is_null() && !(*element).value.is_null() {
                let name = (&raw const (*element).name).cast::<u8>();
                let len = usize::from((*element).len);
                names.push(String::from_utf8_lossy(core::slice::from_raw_parts(
                    name, len,
                )));
                let end = name.add(len);
                element = end.add(end.align_offset(size_of::<*mut c_void>())) as *mut _;
            }
        }
    }
    if types.size == 0 {
        return "*".into();
    }
    names.sort();
    names.join(",")
}

/// Fails the configuration test if zlib-ng cannot set up a compressor.
/// flate2 panics on that failure, so the panic is caught here.
unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    let probe = panic::catch_unwind(|| drop(Compress::new_gzip(Compression::new(2), 15)));
    if probe.is_err() {
        ngx_conf_log_error!(NGX_LOG_EMERG, cf, "zlibng: cannot initialize zlib-ng");
        return NGX_ERROR as ngx_int_t;
    }
    // SAFETY: this is the postconfiguration callback.
    if !unsafe { filter::install() } {
        ngx_conf_log_error!(
            NGX_LOG_EMERG,
            cf,
            "zlibng: this nginx has an unsupported request layout"
        );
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

// Copyright (C) Igor Sysoev
// Copyright (C) Nginx, Inc.
// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause
//
// open() and send() are ported from ngx_http_gzip_static_module.c.

//! `brotli_static` and `zstd_static`: files that were compressed before, next to the
//! original. A second nginx module in the same shared object.
//!
//! The combined selector takes over the merged `gzip_static` setting in each location
//! where `brotli_static` or `zstd_static` is enabled. It handles the `.gz` file there too.
//! Without this module's directives in a location, `gzip_static` does its work there alone.
//!
//! Safety, for every function here that takes a request: nginx calls the handler on the
//! worker's only thread with a live request, so the request and everything nginx hangs off
//! it (connection, pool, configuration) is valid for the whole call.

mod zstd_frame;

use core::cmp::Reverse;
use core::ffi::{CStr, c_char, c_void};
use core::mem::{ManuallyDrop, MaybeUninit, offset_of, size_of, zeroed};
use core::{fmt, ptr, slice};
use std::fs::File;
use std::io;
use std::os::fd::FromRawFd;
use std::os::unix::fs::FileExt;

use nginx_sys::{
    NGX_CONF_FLAG, NGX_CONF_TAKE1, NGX_CONF_UNSET, NGX_CONF_UNSET_UINT, NGX_DECLINED, NGX_EACCES,
    NGX_ELOOP, NGX_EMLINK, NGX_ENAMETOOLONG, NGX_ENOENT, NGX_ENOTDIR, NGX_ERROR, NGX_HTTP_GET,
    NGX_HTTP_HEAD, NGX_HTTP_INTERNAL_SERVER_ERROR, NGX_HTTP_LOC_CONF_OFFSET, NGX_HTTP_MODULE,
    NGX_HTTP_NOT_FOUND, NGX_HTTP_OK, NGX_LOG_CRIT, NGX_LOG_ERR, NGX_OK, ngx_array_push, ngx_buf_t,
    ngx_chain_t, ngx_command_t, ngx_conf_enum_t, ngx_conf_set_enum_slot, ngx_conf_set_flag_slot,
    ngx_conf_t, ngx_err_t, ngx_file_t, ngx_flag_t, ngx_http_conf_ctx_t, ngx_http_core_loc_conf_t,
    ngx_http_core_main_conf_t, ngx_http_core_module, ngx_http_discard_request_body,
    ngx_http_gzip_ok, ngx_http_handler_pt, ngx_http_map_uri_to_path, ngx_http_module_t,
    ngx_http_output_filter, ngx_http_phases_NGX_HTTP_CONTENT_PHASE, ngx_http_request_t,
    ngx_http_send_header, ngx_http_set_content_type, ngx_http_set_disable_symlinks,
    ngx_http_set_etag, ngx_int_t, ngx_list_push, ngx_module_t, ngx_open_cached_file,
    ngx_open_file_info_t, ngx_pcalloc, ngx_pmemalign, ngx_pnalloc, ngx_pool_cleanup_t, ngx_str_t,
    ngx_table_elt_t, ngx_uint_t,
};
use ngx::log::{LOG_BUFFER_SIZE, write_fmt};
use ngx::ngx_string;

use crate::accept::Weights;
use crate::filter::{client_weights, loc_conf, named_dictionary};
use crate::{BLOCKS, Handler, current_conf, directive, ngx_http_autocompress_filter_module};
use zstd_frame::{HEADER, Problem};

const OK: ngx_int_t = NGX_OK as ngx_int_t;
const ERROR: ngx_int_t = NGX_ERROR as ngx_int_t;
const DECLINED: ngx_int_t = NGX_DECLINED as ngx_int_t;

// The values of the three directives, the same as in nginx's gzip_static.
const OFF: ngx_uint_t = 0;
const ON: ngx_uint_t = 1;
const ALWAYS: ngx_uint_t = 2;

/// What autocompress_file_kind() in src/request.c returns, bit by bit.
const DIRECTORY: ngx_uint_t = 1;
const REGULAR: ngx_uint_t = 2;
const DIRECTIO: ngx_uint_t = 4;

/// For a file that is read directly, whole blocks at places that are a multiple of this. No
/// disk has larger ones.
const BLOCK: usize = 4096;

// src/request.c
unsafe extern "C" {
    fn autocompress_gzip_policy(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_mark_static_gzip(r: *mut ngx_http_request_t);
    fn autocompress_vary(r: *mut ngx_http_request_t);
    fn autocompress_header_only(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_open_rules(
        core: *mut ngx_http_core_loc_conf_t,
        info: *mut ngx_open_file_info_t,
    );
    fn autocompress_file_kind(info: *mut ngx_open_file_info_t) -> ngx_uint_t;
    fn autocompress_mark_file(r: *mut ngx_http_request_t);
    fn autocompress_file_body(
        r: *mut ngx_http_request_t,
        info: *mut ngx_open_file_info_t,
        b: *mut ngx_buf_t,
    );
}

/// Whether some location of this configuration has one of the directives on. Without one
/// there is no handler, and no request does any work for this module.
struct MainConf {
    used: bool,
}

/// What the directives say in a location. `NGX_CONF_UNSET_UINT` before the merge.
struct LocConf {
    zstd: ngx_uint_t,
    brotli: ngx_uint_t,
    /// nginx's own directive. Only set if one of the other two is on.
    gzip: ngx_uint_t,
    /// Whether two clients can get another answer.
    varies: bool,
    /// Let a matching client reach the dynamic dictionary filter.
    dict_bypass: ngx_flag_t,
}

static mut VALUES: [ngx_conf_enum_t; 4] = [
    value(ngx_string!("off"), OFF),
    value(ngx_string!("on"), ON),
    value(ngx_string!("always"), ALWAYS),
    value(ngx_str_t::empty(), 0),
];

const fn value(name: ngx_str_t, value: ngx_uint_t) -> ngx_conf_enum_t {
    ngx_conf_enum_t { name, value }
}

static mut COMMANDS: [ngx_command_t; 4] = [
    ngx_command_t {
        post: (&raw mut VALUES).cast(),
        ..directive(
            ngx_string!("brotli_static"),
            BLOCKS | NGX_CONF_TAKE1,
            ngx_conf_set_enum_slot,
            offset_of!(LocConf, brotli),
        )
    },
    ngx_command_t {
        post: (&raw mut VALUES).cast(),
        ..directive(
            ngx_string!("zstd_static"),
            BLOCKS | NGX_CONF_TAKE1,
            ngx_conf_set_enum_slot,
            offset_of!(LocConf, zstd),
        )
    },
    directive(
        ngx_string!("zstd_static_dict_bypass"),
        BLOCKS | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(LocConf, dict_bypass),
    ),
    ngx_command_t::empty(),
];

static CTX: ngx_http_module_t = ngx_http_module_t {
    preconfiguration: None,
    postconfiguration: Some(postconfiguration),
    create_main_conf: Some(create_main_conf),
    init_main_conf: None,
    create_srv_conf: None,
    merge_srv_conf: None,
    create_loc_conf: Some(create_loc_conf),
    merge_loc_conf: Some(merge_loc_conf),
};

#[unsafe(no_mangle)]
pub static mut ngx_http_autocompress_static_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    commands: (&raw mut COMMANDS).cast(),
    type_: NGX_HTTP_MODULE as _,
    ..ngx_module_t::default()
};

unsafe extern "C" fn create_main_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory is a valid
    // MainConf, and null makes nginx stop.
    unsafe { ngx_pcalloc((*cf).pool, size_of::<MainConf>()) }
}

unsafe extern "C" fn create_loc_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: as in create_main_conf(), for a LocConf.
    unsafe {
        let conf: *mut LocConf = ngx_pcalloc((*cf).pool, size_of::<LocConf>()).cast();
        if let Some(conf) = conf.as_mut() {
            conf.zstd = NGX_CONF_UNSET_UINT;
            conf.brotli = NGX_CONF_UNSET_UINT;
            conf.dict_bypass = NGX_CONF_UNSET;
        }
        conf.cast()
    }
}

/// The configuration of a module for the whole http block.
///
/// # Safety
/// `cf` must be live and inside the http block, `module` an http module, and `T` what it has.
unsafe fn main_conf<T>(cf: *mut ngx_conf_t, module: *const ngx_module_t) -> *mut T {
    // SAFETY: see above; every block has the main configurations in its context.
    unsafe {
        let ctx: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        (*(*ctx).main_conf.add((*module).ctx_index)).cast()
    }
}

/// nginx merges module by module, and those that are built in come before this one, so the
/// values of `gzip_static` are final here.
unsafe extern "C" fn merge_loc_conf(
    cf: *mut ngx_conf_t,
    parent: *mut c_void,
    child: *mut c_void,
) -> *mut c_char {
    let inherited = |own, parent| match (own, parent) {
        (NGX_CONF_UNSET_UINT, NGX_CONF_UNSET_UINT) => OFF,
        (NGX_CONF_UNSET_UINT, parent) => parent,
        (own, _) => own,
    };
    // SAFETY: nginx passes a live configuration and two from create_loc_conf(). Angie can
    // pass the same one twice, so there is only ever one reference.
    unsafe {
        let parent: *mut LocConf = parent.cast();
        let (zstd, brotli, dict_bypass) = ((*parent).zstd, (*parent).brotli, (*parent).dict_bypass);
        let conf = &mut *child.cast::<LocConf>();
        conf.zstd = inherited(conf.zstd, zstd);
        conf.brotli = inherited(conf.brotli, brotli);
        if conf.dict_bypass == NGX_CONF_UNSET {
            conf.dict_bypass = ngx_flag_t::from(dict_bypass == 1);
        }
        if (conf.zstd, conf.brotli) == (OFF, OFF) {
            return ptr::null_mut();
        }
        conf.gzip = take_gzip_static(cf);
        let values = [conf.zstd, conf.brotli, conf.gzip];
        conf.varies =
            values.contains(&ON) || values.iter().filter(|value| **value != OFF).count() > 1;
        // The dynamic filter module has already merged this location.
        let dynamic: *const crate::LocConf =
            current_conf(cf, &raw const ngx_http_autocompress_filter_module).cast();
        if conf.varies || (conf.dict_bypass == 1 && (*dynamic).dictionaries.has_named()) {
            // nginx sends Vary only if gzip_vary is on, and the core module's own merge is
            // done.
            let core = current_conf(cf, &raw const ngx_http_core_module);
            (*core.cast::<ngx_http_core_loc_conf_t>()).gzip_vary = 1;
        }
        let main: *mut MainConf = main_conf(cf, &raw const ngx_http_autocompress_static_module);
        (*main).used = true;
    }
    ptr::null_mut()
}

/// Takes the merged `gzip_static` value for this location and turns off the stock handler
/// here. The stock module has already merged all its locations, including children that
/// inherit this value. Without the stock module, there is no gzip sidecar to select.
///
/// # Safety
/// `cf` must be live and inside the http block, and the gzip_static module merged.
unsafe fn take_gzip_static(cf: *mut ngx_conf_t) -> ngx_uint_t {
    // SAFETY: see above. The list of modules ends with a null pointer and that of directives
    // with an empty name. The handler of the directive writes an ngx_uint_t at this offset.
    unsafe {
        let mut modules = (*(*cf).cycle).modules;
        while let Some(module) = (*modules).as_ref() {
            modules = modules.add(1);
            if CStr::from_ptr(module.name) != c"ngx_http_gzip_static_module" {
                continue;
            }
            let mut command = module.commands;
            while (*command).name.len != 0 {
                if (*command).name.as_bytes() == b"gzip_static"
                    && (*command).conf == NGX_HTTP_LOC_CONF_OFFSET
                    && (*command)
                        .set
                        .is_some_and(|set| ptr::fn_addr_eq(set, ngx_conf_set_enum_slot as Handler))
                {
                    let conf = current_conf(cf, module);
                    let mode = conf.byte_add((*command).offset).cast::<ngx_uint_t>();
                    return ptr::replace(mode, OFF);
                }
                command = command.add(1);
            }
        }
    }
    OFF
}

/// All blocks are merged now.
unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the postconfiguration callback, with a live configuration; the core
    // module made the list of handlers before.
    unsafe {
        let main: *mut MainConf = main_conf(cf, &raw const ngx_http_autocompress_static_module);
        if !(*main).used {
            return OK;
        }
        let core: *mut ngx_http_core_main_conf_t = main_conf(cf, &raw const ngx_http_core_module);
        let phase = &raw mut (*core).phases[ngx_http_phases_NGX_HTTP_CONTENT_PHASE as usize];
        let place: *mut ngx_http_handler_pt = ngx_array_push(&raw mut (*phase).handlers).cast();
        if place.is_null() {
            return ERROR;
        }
        place.write(Some(handler));
    }
    OK
}

/// What a handler returns if it has to stop: an HTTP status or an nginx code.
struct Stop(ngx_int_t);

const NO_MEMORY: Stop = Stop(NGX_HTTP_INTERNAL_SERVER_ERROR as ngx_int_t);

/// The codings of the files.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Coding {
    Zstd,
    Brotli,
    Gzip,
}

impl Coding {
    /// The name in HTTP.
    const fn name(self) -> ngx_str_t {
        match self {
            Self::Zstd => ngx_string!("zstd"),
            Self::Brotli => ngx_string!("br"),
            Self::Gzip => ngx_string!("gzip"),
        }
    }

    /// What comes after the name of the original. `LONGEST_SUFFIX` at most.
    const fn suffix(self) -> &'static CStr {
        match self {
            Self::Zstd => c".zst",
            Self::Brotli => c".br",
            Self::Gzip => c".gz",
        }
    }
}

const LONGEST_SUFFIX: usize = 4;

unsafe extern "C" fn handler(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment, and create_loc_conf() made this module's
    // entry. Nothing here can panic.
    unsafe {
        let conf: *mut LocConf = (*(*r)
            .loc_conf
            .add(ngx_http_autocompress_static_module.ctx_index))
        .cast();
        if ((*conf).zstd, (*conf).brotli) == (OFF, OFF) {
            return DECLINED;
        }
        answer(r, &*conf).unwrap_or_else(|Stop(rc)| rc)
    }
}

/// Sends the file that suits the client best, or returns `NGX_DECLINED`: then nginx goes on
/// with the plain file, which a filter can still compress. What needs the plain file for
/// another reason has to be decided at the top of this function.
unsafe fn answer(r: *mut ngx_http_request_t, conf: &LocConf) -> Result<ngx_int_t, Stop> {
    // SAFETY: r is live, see the module comment. The path has room for each of the suffixes.
    unsafe {
        if (*r).method & (NGX_HTTP_GET | NGX_HTTP_HEAD) as ngx_uint_t == 0
            || (*r).uri.as_bytes().ends_with(b"/")
        {
            return Ok(DECLINED);
        }

        let client = client_weights((*r).headers_in.accept_encoding);
        if conf.dict_bypass == 1 && ptr::eq(r, (*r).main) {
            let dynamic = &*loc_conf(r);
            if dynamic.dictionaries.has_named() {
                // Include misses and pre-encoded sidecars in the same Vary contract.
                autocompress_vary(r);
                dynamic.dictionaries.vary(r).ok_or(NO_MEMORY)?;
                if named_dictionary(r, dynamic, &client).is_some() {
                    return stock_gzip(r, conf.gzip);
                }
            }
        }

        let mut path = ngx_str_t::empty();
        let mut root = 0;
        let end = ngx_http_map_uri_to_path(r, &mut path, &mut root, LONGEST_SUFFIX);
        if end.is_null() {
            return Err(NO_MEMORY);
        }
        let original = end.offset_from(path.data) as usize;

        let mut preferred = None;
        let mut varies = false;
        for (coding, rank) in ranked(r, conf, &client).into_iter().flatten() {
            if preferred.is_some() && !rank.sends_alone() {
                continue;
            }
            set_suffix(&mut path, end, original, coding);
            // Zero is a valid initial value for the open-file fields.
            let mut info: ngx_open_file_info_t = zeroed();
            let probe = match open(r, coding, &mut path, &mut info) {
                Ok(Some(probe)) => probe,
                Err(stop) if rank.sends_alone() => return Err(stop),
                Ok(None) | Err(_) => continue,
            };
            varies = conf.varies;
            match rank {
                Rank::No => break,
                Rank::Fallback { forced: false, .. } => {
                    // This file only replaces an actual forced file of lower weight.
                    preferred = Some((coding, info, probe));
                    continue;
                }
                _ => {}
            }
            let (coding, mut info, probe) = match preferred {
                Some(file @ (coding, ..)) => {
                    drop(probe);
                    set_suffix(&mut path, end, original, coding);
                    file
                }
                None => (coding, info, probe),
            };
            if varies {
                autocompress_vary(r);
            }
            probe.keep_for_response();
            return send(r, coding, path, &mut info, conf.gzip, true);
        }
        if varies {
            autocompress_vary(r);
        }
    }
    Ok(DECLINED)
}

/// Serve a gzip sidecar with the stock admission and validator on a dictionary hit.
/// The stock location slot stays off. A clone can inherit it while output filters run.
unsafe fn stock_gzip(r: *mut ngx_http_request_t, mode: ngx_uint_t) -> Result<ngx_int_t, Stop> {
    // SAFETY: answer() checks the method, URI and main request before entering here.
    unsafe {
        match mode {
            ON if ngx_http_gzip_ok(r) == OK => {}
            ALWAYS => {}
            _ => return Ok(DECLINED),
        }
        let mut path = ngx_str_t::empty();
        let mut root = 0;
        let end =
            ngx_http_map_uri_to_path(r, &mut path, &mut root, Coding::Gzip.suffix().count_bytes());
        if end.is_null() {
            return Err(NO_MEMORY);
        }
        let original = end.offset_from(path.data) as usize;
        set_suffix(&mut path, end, original, Coding::Gzip);
        let mut info = zeroed();
        let Some(probe) = open(r, Coding::Gzip, &mut path, &mut info)? else {
            return Ok(DECLINED);
        };
        probe.keep_for_response();
        send(r, Coding::Gzip, path, &mut info, mode, false)
    }
}

/// # Safety
/// `end` must point into `path` at offset `original`, with room for a suffix and NUL.
unsafe fn set_suffix(path: &mut ngx_str_t, end: *mut u8, original: usize, coding: Coding) {
    let suffix = coding.suffix().to_bytes_with_nul();
    // SAFETY: the URI path allocation reserves space for the suffix.
    unsafe { ptr::copy_nonoverlapping(suffix.as_ptr(), end, suffix.len()) };
    path.len = original + suffix.len() - 1;
}

/// How much a client likes a coding, the worst first.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Rank {
    /// It gets another file. If this one is there, the answer depends on the client.
    No,
    /// Below identity. Readable files can take the place of lower-weight forced files.
    Fallback { weight: u16, forced: bool },
    /// With this weight.
    Weight(u16),
}

impl Rank {
    fn sends_alone(self) -> bool {
        matches!(self, Self::Weight(_) | Self::Fallback { forced: true, .. })
    }
}

/// The codings that the site has on, ranked best first. For equal ranks: zstd, Brotli, gzip.
unsafe fn ranked(
    r: *mut ngx_http_request_t,
    conf: &LocConf,
    client: &Weights,
) -> [Option<(Coding, Rank)>; 3] {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let main = ptr::eq(r, (*r).main);
        let has_always = [conf.zstd, conf.brotli, conf.gzip].contains(&ALWAYS);
        let mut files = [
            (Coding::Zstd, conf.zstd, client.zstd),
            (Coding::Brotli, conf.brotli, client.br),
            (Coding::Gzip, conf.gzip, client.gzip),
        ]
        .map(|(coding, value, weight)| {
            // Only a main response has headers, so a part of a page can have no coding.
            if value == OFF || (value == ON && !main) {
                return None;
            }
            let readable = weight > 0
                && (weight >= client.identity || has_always)
                // gzip_static has these rules; the two others never had them.
                && (value == ALWAYS || coding != Coding::Gzip || autocompress_gzip_policy(r) != 0);
            let rank = match (value, readable) {
                (_, true) if weight >= client.identity => Rank::Weight(weight),
                (ALWAYS, _) => Rank::Fallback {
                    weight,
                    forced: true,
                },
                (_, true) => Rank::Fallback {
                    weight,
                    forced: false,
                },
                _ => Rank::No,
            };
            Some((coding, rank))
        });
        files.sort_by_key(|file| Reverse(file.map(|(_, rank)| rank)));
        files
    }
}

/// Writes a line to the error log of the request. `ngx_log_error!` takes no error number, and
/// its buffer of 2 KiB would be in the stack frame of every request.
#[cold]
#[inline(never)]
unsafe fn log_error(
    r: *mut ngx_http_request_t,
    level: ngx_uint_t,
    error: ngx_err_t,
    text: fmt::Arguments<'_>,
) {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let log = (*(*r).connection).log;
        if (*log).log_level >= level {
            let mut buffer = [const { MaybeUninit::uninit() }; LOG_BUFFER_SIZE];
            ngx::log::log_error(level, log, error, write_fmt(&mut buffer, text));
        }
    }
}

/// Owns the request pool cleanup for one open-file probe until it is selected.
struct Probe(*mut ngx_pool_cleanup_t);

impl Probe {
    /// The output path can use the file until the request pool runs the cleanup.
    fn keep_for_response(mut self) {
        self.0 = ptr::null_mut();
    }
}

impl Drop for Probe {
    fn drop(&mut self) {
        // SAFETY: a non-null entry was added by this probe to the live request pool.
        // Take its handler before running it so pool teardown cannot run it a second time.
        unsafe {
            if let Some(cleanup) = self.0.as_mut() {
                if let Some(handler) = cleanup.handler.take() {
                    handler(cleanup.data);
                }
            }
        }
    }
}

/// Opens a file as the location says, through nginx's cache of open files. `None` if it is not
/// there or cannot be used.
unsafe fn open(
    r: *mut ngx_http_request_t,
    coding: Coding,
    path: &mut ngx_str_t,
    info: &mut ngx_open_file_info_t,
) -> Result<Option<Probe>, Stop> {
    // SAFETY: r is live, see the module comment, and path ends with a 0.
    unsafe {
        let core: *mut ngx_http_core_loc_conf_t =
            (*(*r).loc_conf.add(ngx_http_core_module.ctx_index)).cast();
        autocompress_open_rules(core, info);
        if ngx_http_set_disable_symlinks(r, core, path, info) != OK {
            return Err(NO_MEMORY);
        }

        // nginx prepends at most one cleanup here. Its own callback closes an
        // uncached file or releases the request's reference to a cached file.
        let pool = (*r).pool;
        let before = (*pool).cleanup;
        let rc = ngx_open_cached_file((*core).open_file_cache, path, info, pool);
        let after = (*pool).cleanup;
        let probe = Probe(if after == before {
            ptr::null_mut()
        } else {
            after
        });
        if rc != OK {
            let level = match info.err {
                0 => return Err(NO_MEMORY),
                NGX_ENOENT | NGX_ENOTDIR | NGX_ENAMETOOLONG => return Ok(None),
                NGX_EACCES | NGX_EMLINK | NGX_ELOOP => NGX_LOG_ERR,
                _ => NGX_LOG_CRIT,
            };
            let failed = CStr::from_ptr(info.failed).to_string_lossy();
            log_error(
                r,
                level as ngx_uint_t,
                info.err,
                format_args!("{failed} \"{path}\" failed"),
            );
            return Ok(None);
        }

        let kind = autocompress_file_kind(info);
        if kind & DIRECTORY != 0 {
            return Ok(None);
        }
        if kind & REGULAR == 0 {
            log_error(
                r,
                NGX_LOG_CRIT as ngx_uint_t,
                0,
                format_args!("\"{path}\" is not a regular file"),
            );
            return Err(Stop(NGX_HTTP_NOT_FOUND as ngx_int_t));
        }
        if coding == Coding::Zstd && !unpacks(r, path, info, kind & DIRECTIO != 0)? {
            return Ok(None);
        }
        Ok(Some(probe))
    }
}

/// Whether a browser can unpack this `.zst` file. If not, the error log says why.
unsafe fn unpacks(
    r: *mut ngx_http_request_t,
    path: &ngx_str_t,
    info: &ngx_open_file_info_t,
    directio: bool,
) -> Result<bool, Stop> {
    // SAFETY: r is live, see the module comment, and the file is open for as long. It is not
    // this function's to close. The blocks are in the request's pool and filled with zeros.
    unsafe {
        let file = ManuallyDrop::new(File::from_raw_fd(info.fd));
        let mut blocks: &mut [u8] = &mut [];
        if directio {
            let memory: *mut u8 = ngx_pmemalign((*r).pool, 2 * BLOCK, BLOCK).cast();
            if memory.is_null() {
                return Err(NO_MEMORY);
            }
            memory.write_bytes(0, 2 * BLOCK);
            blocks = slice::from_raw_parts_mut(memory, 2 * BLOCK);
        }
        let result = zstd_frame::check(|place, header| {
            if !directio {
                return read_at(&file, header, place);
            }
            let skip = place % BLOCK as u64;
            let end = read_at(&file, blocks, place - skip)?;
            let there = blocks.get(skip as usize..end).unwrap_or_default();
            let there = &there[..there.len().min(HEADER)];
            header[..there.len()].copy_from_slice(there);
            Ok(there.len())
        });
        let error = NGX_LOG_ERR as ngx_uint_t;
        match result {
            Ok(()) => return Ok(true),
            Err(Problem::Read(reason)) => log_error(
                r,
                NGX_LOG_CRIT as ngx_uint_t,
                reason.raw_os_error().unwrap_or(0),
                format_args!("pread() \"{path}\" failed"),
            ),
            Err(Problem::NotZstd) => log_error(
                r,
                error,
                0,
                format_args!("autocompress: \"{path}\" does not start with a complete zstd frame"),
            ),
            Err(Problem::Window(window)) => log_error(
                r,
                error,
                0,
                format_args!(
                    "autocompress: \"{path}\" needs a window of {window} bytes, but browsers \
                     take at most 8 MB: compress it with a window log of 23 or less"
                ),
            ),
            Err(Problem::Dictionary(dictionary)) => log_error(
                r,
                error,
                0,
                format_args!(
                    "autocompress: \"{path}\" needs dictionary {dictionary}, which browsers do \
                     not have: compress it without one"
                ),
            ),
        }
        Ok(false)
    }
}

/// Reads without moving the place in the file: other requests can be sending the same one.
fn read_at(file: &File, buffer: &mut [u8], place: u64) -> io::Result<usize> {
    loop {
        match file.read_at(buffer, place) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            result => return result,
        }
    }
}

/// Adds the coding to the core's quoted mtime-and-length tag before the header filters.
unsafe fn set_etag(r: *mut ngx_http_request_t, coding: ngx_str_t) -> Result<(), Stop> {
    // SAFETY: r and its pool are live. On success nginx either leaves etag unchanged
    // (etag off) or adds a new quoted value in that pool. The coding name has static storage.
    unsafe {
        let previous = (*r).headers_out.etag;
        if ngx_http_set_etag(r) != OK {
            return Err(NO_MEMORY);
        }
        let etag = (*r).headers_out.etag;
        if etag == previous {
            return Ok(());
        }
        let value = (*etag).value;
        let len = value.len + 1 + coding.len;
        let data: *mut u8 = ngx_pnalloc((*r).pool, len).cast();
        if data.is_null() {
            return Err(NO_MEMORY);
        }
        let closing_quote = value.len - 1;
        data.copy_from_nonoverlapping(value.data, closing_quote);
        data.add(closing_quote).write(b'-');
        data.add(value.len)
            .copy_from_nonoverlapping(coding.data, coding.len);
        data.add(len - 1).write(b'"');
        (*etag).value = ngx_str_t { len, data };
        Ok(())
    }
}

/// Sends the file as it is.
unsafe fn send(
    r: *mut ngx_http_request_t,
    coding: Coding,
    path: ngx_str_t,
    info: &mut ngx_open_file_info_t,
    gzip_mode: ngx_uint_t,
    coding_etag: bool,
) -> Result<ngx_int_t, Stop> {
    // SAFETY: r is live, see the module comment. The header and the body are in its pool, and
    // zeroed memory is a valid buffer and a valid file.
    unsafe {
        autocompress_mark_file(r);
        let rc = ngx_http_discard_request_body(r);
        if rc != OK {
            return Err(Stop(rc));
        }
        let log = (*(*r).connection).log;
        (*log).action = c"sending response to client".as_ptr().cast_mut();

        let headers = &raw mut (*r).headers_out;
        (*headers).status = NGX_HTTP_OK as ngx_uint_t;
        (*headers).content_length_n = info.size;
        (*headers).last_modified_time = info.mtime;
        let encoding = coding.name();
        if coding_etag {
            set_etag(r, encoding)?;
        } else if ngx_http_set_etag(r) != OK {
            return Err(NO_MEMORY);
        }
        // The type is that of the name in the request, without the suffix.
        if ngx_http_set_content_type(r) != OK {
            return Err(NO_MEMORY);
        }
        let header: *mut ngx_table_elt_t = ngx_list_push(&raw mut (*headers).headers).cast();
        if header.is_null() {
            return Err(NO_MEMORY);
        }
        header.write(ngx_table_elt_t {
            hash: 1,
            key: ngx_string!("Content-Encoding"),
            value: encoding,
            lowcase_key: ptr::null_mut(),
            next: ptr::null_mut(),
        });
        (*headers).content_encoding = header;

        // Before the headers go out, because after them there can be no error page.
        let b: *mut ngx_buf_t = ngx_pcalloc((*r).pool, size_of::<ngx_buf_t>()).cast();
        let file: *mut ngx_file_t = ngx_pcalloc((*r).pool, size_of::<ngx_file_t>()).cast();
        if b.is_null() || file.is_null() {
            return Err(NO_MEMORY);
        }
        (*file).name = path;
        (*file).log = log;
        (*b).file = file;
        autocompress_file_body(r, info, b);

        if coding == Coding::Gzip && gzip_mode == ON {
            autocompress_mark_static_gzip(r);
        }
        let rc = ngx_http_send_header(r);
        if rc == ERROR || rc > OK || autocompress_header_only(r) != 0 {
            return Ok(rc);
        }
        let mut body = ngx_chain_t {
            buf: b,
            next: ptr::null_mut(),
        };
        Ok(ngx_http_output_filter(r, &mut body))
    }
}

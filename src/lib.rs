// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! nginx dynamic module for adaptive, resource-aware HTTP compression. It has four codings:
//! zstd, Brotli, and with zlib-ng gzip and deflate.
//!
//! With `gzip on` it does what nginx's gzip directives say. `autocompress on` replaces
//! that by the module's own directives, for which the gzip directives are the defaults.

mod accept;
mod cache;
mod codec;
mod filter;
mod static_files;

use core::ffi::{c_char, c_void};
use core::mem::{offset_of, size_of};
use core::{fmt, ptr};

use nginx_sys::{
    NGX_CONF_1MORE, NGX_CONF_FLAG, NGX_CONF_TAKE1, NGX_CONF_TAKE12, NGX_CONF_UNSET, NGX_ERROR,
    NGX_HTTP_LIF_CONF, NGX_HTTP_LOC_CONF, NGX_HTTP_LOC_CONF_OFFSET, NGX_HTTP_MAIN_CONF,
    NGX_HTTP_MAIN_CONF_OFFSET, NGX_HTTP_MODULE, NGX_HTTP_SRV_CONF, NGX_LOG_EMERG, NGX_OK,
    ngx_array_t, ngx_bufs_t, ngx_command_t, ngx_conf_set_bufs_slot, ngx_conf_set_flag_slot,
    ngx_conf_set_num_slot, ngx_conf_set_off_slot, ngx_conf_set_size_slot, ngx_conf_t, ngx_cycle_t,
    ngx_flag_t, ngx_hash_key_t, ngx_hash_t, ngx_http_conf_ctx_t, ngx_http_core_loc_conf_t,
    ngx_http_core_main_conf_t, ngx_http_core_module, ngx_http_html_default_types,
    ngx_http_merge_types, ngx_http_module_t, ngx_http_set_predicate_slot, ngx_http_types_slot,
    ngx_http_variable_t, ngx_int_t, ngx_module_t, ngx_parse_size, ngx_pcalloc, ngx_str_t,
    ngx_uint_t,
};
use ngx::core::NGX_CONF_ERROR;
use ngx::{ngx_conf_log_error, ngx_string};

const _: () = assert!(
    nginx_sys::nginx_version >= 1_026_003,
    "this module needs nginx 1.26.3 or later"
);

/// nginx's default level is 1, and a default looks the same as a 1 in the
/// configuration. zlib-ng's level 1 would make the output 21 to 28% larger, so it
/// is only for bodies of at most `filter::SMALL_BODY` bytes: they usually fit in one
/// packet all the same.
const MIN_LEVEL: i32 = 2;
const MIN_BUFFER_SIZE: usize = 1024;

/// What zstd and Brotli run with if there is no directive.
const ZSTD: Settings = Settings {
    level: 3,
    window: 19,
};
const BR: Settings = Settings {
    level: 4,
    window: 19,
};
/// `autocompress_memory`, if there is no directive, and the least that it takes.
const MEMORY: usize = 64 << 20;
const MIN_MEMORY: usize = 1 << 20;

unsafe extern "C" {
    /// nginx's gzip module, whose directives this module uses.
    static mut ngx_http_gzip_filter_module: ngx_module_t;
}

/// A content coding that this module can make.
#[derive(Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
enum Coding {
    Zstd,
    Br,
    Gzip,
    /// The zlib format of RFC 1950, never the bare data that its name suggests.
    Deflate,
}

impl Coding {
    /// The default of `autocompress_codings`, in its order, but for what is not built in.
    const ALL: [Self; 4] = [Self::Zstd, Self::Br, Self::Gzip, Self::Deflate];

    /// The name in HTTP and in the configuration.
    fn name(self) -> &'static str {
        match self {
            Self::Zstd => "zstd",
            Self::Br => "br",
            Self::Gzip => "gzip",
            Self::Deflate => "deflate",
        }
    }

    fn built_in(self) -> bool {
        match self {
            Self::Zstd => cfg!(feature = "zstd"),
            Self::Br => cfg!(feature = "brotli"),
            Self::Gzip | Self::Deflate => true,
        }
    }
}

/// The codings of a location, the preferred one first. Zeroed memory is an empty list.
#[derive(Clone, Copy)]
struct Codings {
    list: [Coding; Coding::ALL.len()],
    len: usize,
}

impl Codings {
    fn as_slice(&self) -> &[Coding] {
        &self.list[..self.len]
    }

    fn push(&mut self, coding: Coding) {
        self.list[self.len] = coding;
        self.len += 1;
    }
}

/// Whose rules a location follows.
#[derive(Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
enum Mode {
    /// Nothing is compressed. Zeroed memory says this.
    Off,
    /// `gzip on` without `autocompress on`: the rules are those of nginx's gzip.
    Gzip,
    /// `autocompress on`, with `gzip on` or without.
    On,
}

/// What the directives of this module say, in a block or in one around it.
struct Directives {
    /// `NGX_CONF_UNSET`, 0 or 1, as in the other flag.
    autocompress: ngx_flag_t,
    breach_guard: ngx_flag_t,
    /// Empty if there is no directive.
    codings: Codings,
    /// `UNSET_LEVEL` if there is no directive.
    gzip_level: i32,
    zstd_level: i32,
    br_level: i32,
    /// Powers of two; 0 if there is no directive.
    zstd_window: u8,
    br_window: u8,
    /// `NGX_CONF_UNSET` if there is no directive, as in the next one.
    min_length: isize,
    max_length: i64,
    /// Null if there is no directive, -1 for every type.
    types_keys: *mut ngx_array_t,
    types: ngx_hash_t,
    /// `UNSET_LIST` if there is no directive.
    bypass: *mut ngx_array_t,
}

/// nginx's `NGX_CONF_UNSET_PTR`.
const UNSET_LIST: *mut ngx_array_t = ptr::without_provenance_mut(usize::MAX);
const UNSET_LEVEL: i32 = i32::MIN;

/// What holds for all of a worker.
struct MainConf {
    /// `autocompress_memory`, 0 if there is no directive.
    memory: usize,
}

/// How zstd or Brotli runs, whoever decides that.
#[derive(Clone, Copy)]
struct Settings {
    level: i32,
    /// The largest window, as a power of two. A short body gets a smaller one.
    window: u8,
}

/// Location configuration: what holds there, from the gzip module's settings for the same
/// location and the directives of this module.
struct LocConf {
    /// The gzip module's own configuration, of a type it keeps private.
    gzip: *mut c_void,
    mode: Mode,
    /// `MainConf::memory`, or its default.
    memory: usize,
    /// For gzip and deflate. At least `MIN_LEVEL`, except if `autocompress_gzip_level` says 1.
    level: i32,
    /// The level for a small body: what the configuration says.
    small_level: i32,
    /// `gzip_window`, for which the gzip module stores the power of two: 9 to 15.
    window: u8,
    zstd: Settings,
    br: Settings,
    min_length: i64,
    max_length: i64,
    no_buffer: ngx_flag_t,
    buffers: ngx_bufs_t,
    types: ngx_hash_t,
    /// Those of `gzip_types`, which a block in this one can inherit.
    gzip_types: ngx_hash_t,
    own: Directives,
}

/// Where a directive can be.
const BLOCKS: ngx_uint_t = NGX_HTTP_MAIN_CONF | NGX_HTTP_SRV_CONF | NGX_HTTP_LOC_CONF;

/// A directive of which `set` stores the value at this offset in the `LocConf`.
const fn directive(
    name: ngx_str_t,
    type_: ngx_uint_t,
    set: Handler,
    offset: usize,
) -> ngx_command_t {
    ngx_command_t {
        name,
        type_,
        set: Some(set),
        conf: NGX_HTTP_LOC_CONF_OFFSET,
        offset,
        post: ptr::null_mut(),
    }
}

static mut COMMANDS: [ngx_command_t; 14] = [
    directive(
        ngx_string!("gzip_breach_guard"),
        BLOCKS | NGX_HTTP_LIF_CONF | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(LocConf, own.breach_guard),
    ),
    directive(
        ngx_string!("autocompress"),
        BLOCKS | NGX_HTTP_LIF_CONF | NGX_CONF_TAKE1,
        set_autocompress,
        0,
    ),
    directive(
        ngx_string!("autocompress_codings"),
        BLOCKS | NGX_CONF_1MORE,
        set_codings,
        0,
    ),
    directive(
        ngx_string!("autocompress_gzip_level"),
        BLOCKS | NGX_CONF_TAKE12,
        set_level::<1, 9>,
        offset_of!(LocConf, own.gzip_level),
    ),
    directive(
        ngx_string!("autocompress_zstd_level"),
        BLOCKS | NGX_CONF_TAKE12,
        set_level::<-7, 19>,
        offset_of!(LocConf, own.zstd_level),
    ),
    directive(
        ngx_string!("autocompress_br_level"),
        BLOCKS | NGX_CONF_TAKE12,
        set_level::<0, 11>,
        offset_of!(LocConf, own.br_level),
    ),
    directive(
        ngx_string!("autocompress_zstd_window"),
        BLOCKS | NGX_CONF_TAKE1,
        // RFC 9659 forbids more, and a browser refuses the body then.
        set_window::<8>,
        offset_of!(LocConf, own.zstd_window),
    ),
    directive(
        ngx_string!("autocompress_br_window"),
        BLOCKS | NGX_CONF_TAKE1,
        set_window::<16>,
        offset_of!(LocConf, own.br_window),
    ),
    ngx_command_t {
        conf: NGX_HTTP_MAIN_CONF_OFFSET,
        ..directive(
            ngx_string!("autocompress_memory"),
            NGX_HTTP_MAIN_CONF | NGX_CONF_TAKE1,
            set_memory,
            0,
        )
    },
    ngx_command_t {
        post: (&raw mut ngx_http_html_default_types).cast(),
        ..directive(
            ngx_string!("autocompress_types"),
            BLOCKS | NGX_CONF_1MORE,
            ngx_http_types_slot,
            offset_of!(LocConf, own.types_keys),
        )
    },
    directive(
        ngx_string!("autocompress_min_length"),
        BLOCKS | NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        offset_of!(LocConf, own.min_length),
    ),
    directive(
        ngx_string!("autocompress_max_length"),
        BLOCKS | NGX_CONF_TAKE1,
        ngx_conf_set_off_slot,
        offset_of!(LocConf, own.max_length),
    ),
    directive(
        ngx_string!("autocompress_bypass"),
        BLOCKS | NGX_CONF_1MORE,
        ngx_http_set_predicate_slot,
        offset_of!(LocConf, own.bypass),
    ),
    ngx_command_t::empty(),
];

/// The arguments of the directive that nginx is reading, without its name.
///
/// # Safety
/// `cf` must be that of a directive's handler, and the result must not outlive the call.
unsafe fn arguments<'a>(cf: *mut ngx_conf_t) -> &'a [ngx_str_t] {
    // SAFETY: see above; nginx has at least the name in this array of strings.
    unsafe { &(*(*cf).args).as_slice()[1..] }
}

/// What a handler returns for a second directive in one block, as nginx's own do.
const DUPLICATE: *mut c_char = c"is duplicate".as_ptr().cast_mut();

/// Logs why a directive is wrong, with its file and line. Returns what makes nginx stop.
///
/// # Safety
/// `cf` must be live.
unsafe fn refuse(cf: *mut ngx_conf_t, text: fmt::Arguments<'_>) -> *mut c_char {
    ngx_conf_log_error!(NGX_LOG_EMERG, cf, "{text}");
    NGX_CONF_ERROR
}

/// `autocompress off | on`.
unsafe extern "C" fn set_autocompress(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: nginx calls this for a directive with one argument, with the LocConf of its
    // block, which nothing else uses now.
    unsafe {
        let own = &mut (*conf.cast::<LocConf>()).own;
        if own.autocompress != NGX_CONF_UNSET {
            return DUPLICATE;
        }
        let value = &arguments(cf)[0];
        let is = |word: &str| value.as_bytes().eq_ignore_ascii_case(word.as_bytes());
        if is("on") || is("off") {
            own.autocompress = is("on").into();
            return ptr::null_mut();
        }
        if is("auto") {
            return refuse(
                cf,
                format_args!("\"autocompress auto\" is not available yet, use \"autocompress on\""),
            );
        }
        refuse(
            cf,
            format_args!(
                "invalid value \"{value}\" in \"autocompress\", it must be \"on\" or \"off\""
            ),
        )
    }
}

/// `autocompress_codings <coding>...`.
unsafe extern "C" fn set_codings(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress(), with one argument or more.
    unsafe {
        let codings = &mut (*conf.cast::<LocConf>()).own.codings;
        if codings.len != 0 {
            return DUPLICATE;
        }
        for value in arguments(cf) {
            let is = |name: &str| value.as_bytes().eq_ignore_ascii_case(name.as_bytes());
            let problem = match Coding::ALL.into_iter().find(|coding| is(coding.name())) {
                Some(coding) if !coding.built_in() => "is not built in",
                Some(coding) if codings.as_slice().contains(&coding) => "is there twice",
                Some(coding) => {
                    codings.push(coding);
                    continue;
                }
                None => "is unknown",
            };
            return refuse(
                cf,
                format_args!("coding \"{value}\" in \"autocompress_codings\" {problem}"),
            );
        }
    }
    ptr::null_mut()
}

/// `autocompress_gzip_level <level>`, and the same for the other codings: a number from `LOW`
/// to `HIGH`, for the i32 at the offset of the directive.
unsafe extern "C" fn set_level<const LOW: i32, const HIGH: i32>(
    cf: *mut ngx_conf_t,
    command: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress(), with one argument or two.
    unsafe {
        let level = &mut *conf.byte_add((*command).offset).cast::<i32>();
        if *level != UNSET_LEVEL {
            return DUPLICATE;
        }
        let name = (*command).name;
        let [value] = arguments(cf) else {
            return refuse(
                cf,
                format_args!(
                    "\"{name}\" takes one level: a range is for \"autocompress auto\", which \
                     is not available yet"
                ),
            );
        };
        let number = core::str::from_utf8(value.as_bytes()).ok();
        // Rust would also take "+1".
        let number = number.filter(|text| !text.starts_with('+'));
        match number.and_then(|text| text.parse().ok()) {
            Some(number) if (LOW..=HIGH).contains(&number) => *level = number,
            _ => {
                return refuse(
                    cf,
                    format_args!(
                        "invalid level \"{value}\" in \"{name}\", it must be {LOW} to {HIGH}"
                    ),
                );
            }
        }
    }
    ptr::null_mut()
}

/// `autocompress_zstd_window <size>` and `autocompress_br_window <size>`: a power of two from
/// 1 KiB to `MIB` MiB. The u8 at the offset of the directive gets which power.
unsafe extern "C" fn set_window<const MIB: usize>(
    cf: *mut ngx_conf_t,
    command: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress().
    unsafe {
        let window = &mut *conf.byte_add((*command).offset).cast::<u8>();
        if *window != 0 {
            return DUPLICATE;
        }
        let value = &arguments(cf)[0];
        let size = ngx_parse_size(ptr::from_ref(value).cast_mut());
        let size = usize::try_from(size).unwrap_or(0);
        if !size.is_power_of_two() || !(1 << 10..=MIB << 20).contains(&size) {
            let name = (*command).name;
            return refuse(
                cf,
                format_args!(
                    "invalid window \"{value}\" in \"{name}\", it must be a power of two from \
                     1k to {MIB}m"
                ),
            );
        }
        *window = size.trailing_zeros() as u8;
    }
    ptr::null_mut()
}

/// `autocompress_memory <size>`.
unsafe extern "C" fn set_memory(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress(), but with the MainConf.
    unsafe {
        let memory = &mut (*conf.cast::<MainConf>()).memory;
        if *memory != 0 {
            return DUPLICATE;
        }
        let value = &arguments(cf)[0];
        match usize::try_from(ngx_parse_size(ptr::from_ref(value).cast_mut())) {
            Ok(size) if size >= MIN_MEMORY => *memory = size,
            _ => {
                return refuse(
                    cf,
                    format_args!(
                        "invalid size \"{value}\" in \"autocompress_memory\", it must be 1m or \
                         more"
                    ),
                );
            }
        }
    }
    ptr::null_mut()
}

static CTX: ngx_http_module_t = ngx_http_module_t {
    preconfiguration: Some(preconfiguration),
    postconfiguration: Some(postconfiguration),
    create_main_conf: Some(create_main_conf),
    init_main_conf: Some(init_main_conf),
    create_srv_conf: None,
    merge_srv_conf: None,
    create_loc_conf: Some(create_loc_conf),
    merge_loc_conf: Some(merge_loc_conf),
};

unsafe extern "C" fn create_main_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory is a valid
    // MainConf.
    unsafe { ngx_pcalloc((*cf).pool, size_of::<MainConf>()) }
}

unsafe extern "C" fn create_loc_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory
    // is a valid LocConf: integers, enums with a 0, null pointers and empty hashes.
    unsafe {
        let conf: *mut LocConf = ngx_pcalloc((*cf).pool, size_of::<LocConf>()).cast();
        if let Some(conf) = conf.as_mut() {
            conf.own.autocompress = NGX_CONF_UNSET;
            conf.own.breach_guard = NGX_CONF_UNSET;
            conf.own.min_length = NGX_CONF_UNSET;
            conf.own.max_length = NGX_CONF_UNSET as i64;
            conf.own.bypass = UNSET_LIST;
            conf.own.gzip_level = UNSET_LEVEL;
            conf.own.zstd_level = UNSET_LEVEL;
            conf.own.br_level = UNSET_LEVEL;
        }
        conf.cast()
    }
}

/// A module's location configuration for the block that nginx is working on.
///
/// # Safety
/// `cf` must be live and inside the http block, and `module` an http module.
unsafe fn current_conf(cf: *mut ngx_conf_t, module: *const ngx_module_t) -> *mut c_void {
    // SAFETY: see above; the context of a block has an entry for every module.
    unsafe {
        let ctx: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        *(*ctx).loc_conf.add((*module).ctx_index)
    }
}

/// Runs just before nginx merges this module's configurations. That never fills
/// in the one of the http block itself, which is only a parent.
unsafe extern "C" fn init_main_conf(cf: *mut ngx_conf_t, _: *mut c_void) -> *mut c_char {
    // SAFETY: nginx passes a live configuration, now in the http block itself,
    // and this module's entry comes from create_loc_conf.
    unsafe {
        let conf: *mut LocConf =
            current_conf(cf, &raw const ngx_http_autocompress_filter_module).cast();
        (*conf).gzip = current_conf(cf, &raw const ngx_http_gzip_filter_module);
    }
    ptr::null_mut()
}

type Handler =
    unsafe extern "C" fn(*mut ngx_conf_t, *mut ngx_command_t, *mut c_void) -> *mut c_char;

/// Reads a setting from a configuration of the gzip module. Its directive table
/// is public and tells where nginx's handler `set` stores the value. If that has
/// no such directive, logs an error and returns `None`.
///
/// # Safety
/// `cf` must be live, `gzip` a configuration of the gzip module, and `T` the type
/// of value that `set` stores.
unsafe fn setting<T>(
    cf: *mut ngx_conf_t,
    gzip: *mut c_void,
    name: &str,
    set: Handler,
) -> Option<T> {
    // SAFETY: an empty name ends the table. The handler of the directive writes a
    // T at this offset, so there is one, and it was initialised with the rest.
    unsafe {
        let mut command = ngx_http_gzip_filter_module.commands;
        while (*command).name.len != 0 {
            if (*command).name.as_bytes() == name.as_bytes()
                && (*command).conf == NGX_HTTP_LOC_CONF_OFFSET
                && (*command).set.is_some_and(|f| ptr::fn_addr_eq(f, set))
            {
                return Some(gzip.byte_add((*command).offset).cast::<T>().read());
            }
            command = command.add(1);
        }
    }
    ngx_conf_log_error!(
        NGX_LOG_EMERG,
        cf,
        "autocompress: directive \"{name}\" is missing in this nginx or works differently"
    );
    None
}

impl Directives {
    /// Takes over what this block does not say from the one around it, which can be the
    /// http block: that is never merged, so there too a value can be missing.
    ///
    /// # Safety
    /// `cf` must be live, and both must come from `create_loc_conf()`.
    unsafe fn inherit(&mut self, cf: *mut ngx_conf_t, parent: &mut Self) -> Option<()> {
        for (own, parent) in [
            (&mut self.autocompress, parent.autocompress),
            (&mut self.breach_guard, parent.breach_guard),
            (&mut self.min_length, parent.min_length),
        ] {
            if *own == NGX_CONF_UNSET {
                *own = parent;
            }
        }
        if self.max_length == NGX_CONF_UNSET as i64 {
            self.max_length = parent.max_length;
        }
        if self.codings.len == 0 {
            self.codings = parent.codings;
        }
        for (own, parent) in [
            (&mut self.gzip_level, parent.gzip_level),
            (&mut self.zstd_level, parent.zstd_level),
            (&mut self.br_level, parent.br_level),
        ] {
            if *own == UNSET_LEVEL {
                *own = parent;
            }
        }
        for (own, parent) in [
            (&mut self.zstd_window, parent.zstd_window),
            (&mut self.br_window, parent.br_window),
        ] {
            if *own == 0 {
                *own = parent;
            }
        }
        if self.bypass == UNSET_LIST {
            self.bypass = parent.bypass;
        }
        if !self.types_keys.is_null() || !parent.types_keys.is_null() {
            // SAFETY: see above; the lists come from ngx_http_types_slot(), and the hashes
            // are empty or from an earlier call. One of the lists is there, so nginx
            // does not need the default types.
            let rc = unsafe {
                ngx_http_merge_types(
                    cf,
                    &mut self.types_keys,
                    &mut self.types,
                    &mut parent.types_keys,
                    &mut parent.types,
                    (&raw mut ngx_http_html_default_types).cast(),
                )
            };
            if !rc.is_null() {
                return None;
            }
            if self.types_keys.is_null() {
                // The hash is the parent's now, and this says that there is one.
                self.types_keys = parent.types_keys;
            }
        }
        Some(())
    }
}

impl LocConf {
    /// `autocompress on`: the directives of this module go before those of gzip.
    fn turn_on(&mut self) {
        let own = &mut self.own;
        self.mode = Mode::On;
        if own.codings.len == 0 {
            for coding in Coding::ALL.into_iter().filter(|coding| coding.built_in()) {
                own.codings.push(coding);
            }
        }
        if own.gzip_level != UNSET_LEVEL {
            (self.level, self.small_level) = (own.gzip_level, own.gzip_level);
        }
        for (settings, level, window) in [
            (&mut self.zstd, own.zstd_level, own.zstd_window),
            (&mut self.br, own.br_level, own.br_window),
        ] {
            if level != UNSET_LEVEL {
                settings.level = level;
            }
            if window != 0 {
                settings.window = window;
            }
        }
        if own.min_length != NGX_CONF_UNSET {
            self.min_length = own.min_length as i64;
        }
        if own.max_length > 0 {
            self.max_length = own.max_length;
        }
        if !own.types_keys.is_null() {
            self.types = own.types;
        }
    }
}

/// nginx merges module by module, and the gzip module comes before this one, so
/// its values are final here.
///
/// Angie merges two kinds of blocks of its own with themselves, `prev` and `conf` being
/// the same: the client block that it adds for ACME or Docker, and the one that answers
/// ACME challenges. No directive of the user gets into them, so they stay off, which is
/// what the zeroed memory says. For the second one `cf` is still in the http block, with
/// settings that are never merged and must not be read.
unsafe fn merge(cf: *mut ngx_conf_t, prev: *mut LocConf, conf: *mut LocConf) -> Option<()> {
    // SAFETY: cf is live and in the child's block, or see above. All configurations
    // come from nginx, which uses none of them now, and the types are those of the
    // handlers. The two references are made only for two different configurations.
    // ngx_http_merge_types() gets the key lists as the gzip module left them, and
    // the matching hashes.
    unsafe {
        let gzip = current_conf(cf, &raw const ngx_http_gzip_filter_module);
        // A location in the block that Angie adds is merged with it, and reads this.
        (*conf).gzip = gzip;
        if ptr::eq(prev, conf) {
            return Some(());
        }
        let (prev, conf) = (&mut *prev, &mut *conf);
        conf.own.inherit(cf, &mut prev.own)?;

        let main: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        let main = *(*main)
            .main_conf
            .add(ngx_http_autocompress_filter_module.ctx_index);
        conf.memory = match (*main.cast::<MainConf>()).memory {
            0 => MEMORY,
            memory => memory,
        };

        let enable: ngx_flag_t = setting(cf, gzip, "gzip", ngx_conf_set_flag_slot)?;
        // nginx has checked that the level is 1 to 9 and the window 9 to 15, so both fit.
        let level: ngx_int_t = setting(cf, gzip, "gzip_comp_level", ngx_conf_set_num_slot)?;
        conf.small_level = level.try_into().ok()?;
        conf.level = conf.small_level.max(MIN_LEVEL);
        let window: usize = setting(cf, gzip, "gzip_window", ngx_conf_set_size_slot)?;
        conf.window = window.try_into().ok()?;
        let min_length: isize = setting(cf, gzip, "gzip_min_length", ngx_conf_set_size_slot)?;
        conf.min_length = min_length as i64;
        (conf.zstd, conf.br) = (ZSTD, BR);
        conf.max_length = i64::MAX;
        conf.no_buffer = setting(cf, gzip, "gzip_no_buffer", ngx_conf_set_flag_slot)?;
        conf.buffers = setting(cf, gzip, "gzip_buffers", ngx_conf_set_bufs_slot)?;
        conf.buffers.size = conf.buffers.size.max(MIN_BUFFER_SIZE);

        let types = |gzip| setting::<*mut ngx_array_t>(cf, gzip, "gzip_types", ngx_http_types_slot);
        let rc = ngx_http_merge_types(
            cf,
            &mut types(gzip)?,
            &mut conf.gzip_types,
            &mut types(prev.gzip)?,
            &mut prev.gzip_types,
            (&raw mut ngx_http_html_default_types).cast(),
        );
        if !rc.is_null() {
            return None;
        }
        conf.types = conf.gzip_types;

        if conf.own.autocompress == 1 {
            conf.turn_on();
        } else if enable != 0 {
            conf.mode = Mode::Gzip;
        }
        // nginx sends Vary only if gzip_vary is on. A cache needs it wherever the
        // client decides, and the core module's own merge is done.
        if conf.mode != Mode::Off {
            let core = current_conf(cf, &raw const ngx_http_core_module);
            (*core.cast::<ngx_http_core_loc_conf_t>()).gzip_vary = 1;
        }
    }
    Some(())
}

unsafe extern "C" fn merge_loc_conf(
    cf: *mut ngx_conf_t,
    parent: *mut c_void,
    child: *mut c_void,
) -> *mut c_char {
    // SAFETY: nginx passes a live configuration and two of this module, from
    // create_loc_conf; Angie can pass the same one twice. Another parent was merged
    // before the child, or is that of the http block and went through init_main_conf().
    match unsafe { merge(cf, parent.cast(), child.cast()) } {
        Some(()) => ptr::null_mut(),
        None => NGX_CONF_ERROR,
    }
}

unsafe extern "C" fn preconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the preconfiguration callback, with a live configuration.
    match unsafe { filter::add_variables(cf) } {
        Some(()) => NGX_OK as ngx_int_t,
        None => NGX_ERROR as ngx_int_t,
    }
}

unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the postconfiguration callback. The list of variables lives
    // until nginx looks up their handlers after it, and holds variables only.
    unsafe {
        filter::install();

        // The gzip module has defined $gzip_ratio, but knows nothing of this one.
        let ctx: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        let core = *(*ctx).main_conf.add(ngx_http_core_module.ctx_index);
        let variables = &(*(*core.cast::<ngx_http_core_main_conf_t>()).variables_keys).keys;
        for key in variables.as_slice::<ngx_hash_key_t>() {
            if key.key.as_bytes() == b"gzip_ratio" {
                (*key.value.cast::<ngx_http_variable_t>()).get_handler = Some(filter::gzip_ratio);
            }
        }
    }
    NGX_OK as ngx_int_t
}

/// Without this, a worker that exits still holds its idle compressors.
unsafe extern "C" fn exit_process(_cycle: *mut ngx_cycle_t) {
    cache::clear();
}

#[unsafe(no_mangle)]
pub static mut ngx_http_autocompress_filter_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    commands: (&raw mut COMMANDS).cast(),
    type_: NGX_HTTP_MODULE as _,
    exit_process: Some(exit_process),
    ..ngx_module_t::default()
};

// The three tables nginx looks up with dlsym(). `ngx::ngx_modules!` is not used
// because it exports an empty order table.

#[unsafe(no_mangle)]
pub static mut ngx_modules: [*const ngx_module_t; 3] = [
    &raw const ngx_http_autocompress_filter_module,
    &raw const static_files::ngx_http_autocompress_static_module,
    ptr::null(),
];

#[unsafe(no_mangle)]
pub static mut ngx_module_names: [*const c_char; 3] = [
    c"ngx_http_autocompress_filter_module".as_ptr(),
    c"ngx_http_autocompress_static_module".as_ptr(),
    ptr::null(),
];

/// Filters later in this list run before this one on a response: zstd and
/// brotli win, and SSI, sub_filter, charset and friends see plain text.
#[unsafe(no_mangle)]
pub static mut ngx_module_order: [*const c_char; 19] = [
    c"ngx_http_autocompress_filter_module".as_ptr(),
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

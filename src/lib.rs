// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! nginx dynamic module for adaptive, resource-aware HTTP compression. It has four codings:
//! zstd, Brotli, and with zlib-ng gzip and deflate.
//!
//! With `gzip on` it does what nginx's gzip directives say, and with `brotli on` or `zstd on`
//! what those of the modules that it replaces say, see src/legacy.rs. With `autocompress on`
//! it chooses by itself, for each response: src/choose.rs says how.

mod accept;
mod budget;
mod cache;
mod choose;
mod codec;
#[cfg(feature = "zstd")]
mod dcz;
#[cfg(any(feature = "brotli", feature = "zstd"))]
mod decode;
#[cfg(any(feature = "brotli", feature = "zstd"))]
mod decompress;
#[cfg(not(any(feature = "brotli", feature = "zstd")))]
#[path = "no_decompress.rs"]
mod decompress;
#[cfg(feature = "zstd")]
mod dictionaries;
mod filter;
mod forced;
mod hint;
mod legacy;
mod load;
mod not_modified;
#[cfg(feature = "zstd")]
mod offer;
#[cfg(not(feature = "zstd"))]
#[path = "no_offer.rs"]
mod offer;
mod report;
mod static_files;
mod types;
mod watch;
mod worker;

use core::ffi::{c_char, c_void};
use core::mem::{offset_of, size_of};
use core::ptr::NonNull;
use core::{fmt, ptr};

use nginx_sys::{
    NGX_CONF_1MORE, NGX_CONF_BITMASK_SET, NGX_CONF_FLAG, NGX_CONF_TAKE1, NGX_CONF_UNSET, NGX_ERROR,
    NGX_HTTP_GZIP_PROXIED_ANY, NGX_HTTP_GZIP_PROXIED_OFF, NGX_HTTP_LIF_CONF, NGX_HTTP_LOC_CONF,
    NGX_HTTP_LOC_CONF_OFFSET, NGX_HTTP_MAIN_CONF, NGX_HTTP_MAIN_CONF_OFFSET, NGX_HTTP_MODULE,
    NGX_HTTP_SRV_CONF, NGX_HTTP_SRV_CONF_OFFSET, NGX_LOG_EMERG, NGX_LOG_NOTICE, NGX_OK,
    ngx_array_t, ngx_bufs_t, ngx_command_t, ngx_conf_set_bufs_slot, ngx_conf_set_flag_slot,
    ngx_conf_set_num_slot, ngx_conf_set_size_slot, ngx_conf_t, ngx_current_msec, ngx_cycle_t,
    ngx_flag_t, ngx_hash_key_t, ngx_hash_t, ngx_http_conf_ctx_t, ngx_http_core_loc_conf_t,
    ngx_http_core_main_conf_t, ngx_http_core_module, ngx_http_html_default_types,
    ngx_http_merge_types, ngx_http_module, ngx_http_module_t, ngx_http_set_predicate_slot,
    ngx_http_types_slot, ngx_http_variable_t, ngx_int_t, ngx_module_t, ngx_palloc, ngx_parse_size,
    ngx_pcalloc, ngx_pool_t, ngx_str_t, ngx_test_config, ngx_uint_t,
};
use ngx::core::NGX_CONF_ERROR;
use ngx::{ngx_conf_log_error, ngx_log_error, ngx_string};

use budget::Budget;
use choose::{Coding, Prefer, Table};
use forced::Forced;
use legacy::Settings;
use legacy::values::taken_out;

const _: () = assert!(
    nginx_sys::nginx_version >= 1_026_003,
    "this module needs nginx 1.26.3 or later"
);

/// nginx's default level is 1, and a default looks the same as a 1 in the
/// configuration. zlib-ng's level 1 would make the output 21 to 28% larger, so it
/// is only for bodies of at most `filter::SMALL_BODY` bytes: they usually fit in one
/// packet all the same.
const MIN_LEVEL: i8 = 2;
const MIN_BUFFER_SIZE: usize = 1024;

/// What `autocompress on` takes where nginx has another default, or a directive that is only
/// for tuning.
///
/// The largest window, as a power of two; a short body gets a smaller one. With more, zstd
/// saves 0.4% of a page of 4 MiB and Brotli nothing.
const WINDOW: u8 = 19;
/// The largest that zlib-ng has.
const GZIP_WINDOW: u8 = 15;
/// Under this length a response fits in one packet, compressed or not.
const MIN_LENGTH: i64 = 256;
/// Those that nginx takes by default where a page of memory has 4 KiB.
const BUFFERS: ngx_bufs_t = ngx_bufs_t {
    num: 32,
    size: 4096,
};
/// nginx's own default for `gzip_proxied`. A directive sets the bits of its words only, so this is never
/// one, not even "off".
const NGINX_PROXIED: ngx_uint_t = NGX_CONF_BITMASK_SET | NGX_HTTP_GZIP_PROXIED_OFF;

/// `autocompress_memory`, if there is no directive, and the least that it takes.
const MEMORY: usize = 64 << 20;
const MIN_MEMORY: usize = 1 << 20;

unsafe extern "C" {
    /// nginx's gzip module, whose directives this module uses.
    static mut ngx_http_gzip_filter_module: ngx_module_t;
}

fn built_in(coding: Coding) -> bool {
    match coding {
        Coding::Zstd => cfg!(feature = "zstd"),
        Coding::Br => cfg!(feature = "brotli"),
        Coding::Gzip | Coding::Deflate => true,
    }
}

/// The plain codings of a location, preferred first, and whether it offers dcz and dcb.
#[derive(Clone, Copy, PartialEq, Eq)]
struct Codings {
    list: [Coding; Coding::ALL.len()],
    len: usize,
    dcz: bool,
    dcb: bool,
    /// Whether dcb goes first for a client that likes dcz as much.
    dcb_first: bool,
}

impl Codings {
    const NONE: Self = Self {
        list: [Coding::Gzip; Coding::ALL.len()],
        len: 0,
        dcz: false,
        dcb: false,
        dcb_first: false,
    };

    const ALL: Self = Self {
        list: Coding::ALL,
        len: Coding::ALL.len(),
        dcz: true,
        dcb: true,
        dcb_first: false,
    };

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
    /// `brotli on` or `zstd on` without `autocompress on`, with `gzip on` or without: each
    /// coding has the rules of its own directives.
    Old,
    /// `autocompress on`, with `gzip on` or without: coding and level are chosen for each
    /// response.
    On,
}

/// What the directives of this module say, in a block or in one around it.
struct Directives {
    /// `NGX_CONF_UNSET`, 0 or 1, as in the other flag.
    autocompress: ngx_flag_t,
    breach_guard: ngx_flag_t,
    decompress: ngx_flag_t,
    upstream_hint: ngx_flag_t,
    codings: Option<Codings>,
    prefer: Option<Prefer>,
    forced: Forced,
    /// `UNSET_LIST` if there is no directive.
    bypass: *mut ngx_array_t,
    /// What a `gzip off`, `brotli off` or `zstd off` takes out of `autocompress on`.
    gzip_out: bool,
    brotli_out: bool,
    zstd_out: bool,
}

/// nginx's `NGX_CONF_UNSET_PTR`.
const UNSET_LIST: *mut ngx_array_t = ptr::without_provenance_mut(usize::MAX);

/// What holds for all of a worker.
struct MainConf {
    /// `autocompress_memory`, 0 if there is no directive.
    memory: usize,
    /// Whether a location has `autocompress_decompress on`.
    decompresses: bool,
    /// Every table that a location uses. Null if `autocompress` is on nowhere.
    tables: *mut Tables,
    /// Blocks where automatic mode owns dynamic compression, including opt-outs.
    automatic: *mut LocConf,
    /// Whether this cycle should log the Cache Turbo guard notice once it is installed.
    cache_turbo_guard_notice: bool,
    /// Whether the user wants src/report.rs, and what it has so far, last one first.
    reporting: bool,
    report: *const report::Entry,
}

/// What all locations of a server share. Zeroed memory is a server without a directive.
struct SrvConf {
    /// `autocompress_cpu_budget` is in this very block.
    written: bool,
    /// What each worker counts in the copy that it got from the master.
    budget: Budget,
}

/// The table for the choices of all locations with the same settings, and the next one.
struct Tables {
    settings: (Codings, Prefer, Option<i8>),
    table: Table,
    next: *mut Tables,
}

/// Location configuration: what holds there, from the gzip module's settings for the same
/// location and the directives of this module.
struct LocConf {
    /// The gzip module's own configuration, of a type it keeps private.
    gzip: *mut c_void,
    /// The block's array and its link on MainConf::automatic, only used in configuration.
    suppression_scope: *mut *mut c_void,
    next_automatic: *mut LocConf,
    mode: Mode,
    /// `MainConf::memory`, or its default.
    memory: usize,
    /// The choices, with `autocompress on` only. It is in nginx's pool for this configuration.
    table: Option<NonNull<Table>>,
    /// What the directives of the old modules say here. Null in the blocks that Angie merges
    /// with themselves, which are off.
    old: *const Settings,
    /// Whether `gzip on` holds.
    gzip_on: bool,
    /// For `zstd on` and `brotli on`: what is possible of the levels that are set.
    zstd_level: i8,
    brotli_level: i8,
    /// The largest windows for zstd and Brotli, as powers of two.
    zstd_window: u8,
    brotli_window: u8,
    /// For `gzip on`. At least `MIN_LEVEL`.
    level: i8,
    /// The level for a small body with `gzip on`: what the configuration says.
    small_level: i8,
    /// For gzip and deflate, as a power of two: 9 to 15. The gzip module stores that for
    /// `gzip_window`.
    window: u8,
    /// `autocompress_breach_guard`, or its default.
    breach_guard: bool,
    zstd_bypass_wildcard: bool,
    /// Those for zstd that a response can have here.
    dictionaries: offer::Location,
    min_length: i64,
    no_buffer: ngx_flag_t,
    buffers: ngx_bufs_t,
    /// Those of `gzip_types`. `autocompress on` adds the ones of src/types.rs.
    types: ngx_hash_t,
    own: Directives,
}

impl LocConf {
    /// The choices. Only for `Mode::On`, which always has them.
    fn table(&self) -> &Table {
        let table = self.table.expect("autocompress is on");
        // SAFETY: turned on in merge(), with a table that lives as long as this and that
        // nothing changes.
        unsafe { table.as_ref() }
    }

    /// What the directives of the old modules say. Not for `Mode::Off`.
    fn old(&self) -> &Settings {
        // SAFETY: merge() has set it for every other mode. It lives as long as this, and
        // nothing changes it.
        unsafe { self.old.as_ref() }.expect("the module is on")
    }

    /// Whether `autocompress_bypass` counts here: only with `autocompress on`.
    fn has_bypass(&self) -> bool {
        self.own.autocompress == 1 && self.own.bypass != UNSET_LIST && !self.own.bypass.is_null()
    }

    /// Whether the location takes the header with a hint out of its responses, see src/hint.rs.
    fn reads_hint(&self) -> bool {
        self.own.upstream_hint == 1
    }

    /// What the tests fix.
    fn forced(&self) -> Forced {
        if cfg!(feature = "test-directive") {
            self.own.forced
        } else {
            Forced::NONE
        }
    }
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

const DIRECTIVES: usize = if cfg!(feature = "test-directive") {
    10
} else {
    9
};

static mut COMMANDS: [ngx_command_t; DIRECTIVES + 1] = [
    directive(
        ngx_string!("autocompress_breach_guard"),
        BLOCKS | NGX_HTTP_LIF_CONF | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(LocConf, own.breach_guard),
    ),
    directive(
        ngx_string!("autocompress_decompress"),
        BLOCKS | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(LocConf, own.decompress),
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
        ngx_string!("autocompress_prefer"),
        BLOCKS | NGX_CONF_TAKE1,
        set_prefer,
        0,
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
    // Not in a location: all of them share the budget of their server.
    ngx_command_t {
        conf: NGX_HTTP_SRV_CONF_OFFSET,
        ..directive(
            ngx_string!("autocompress_cpu_budget"),
            NGX_HTTP_MAIN_CONF | NGX_HTTP_SRV_CONF | NGX_CONF_TAKE1,
            set_cpu_budget,
            0,
        )
    },
    directive(
        ngx_string!("autocompress_bypass"),
        BLOCKS | NGX_CONF_1MORE,
        ngx_http_set_predicate_slot,
        offset_of!(LocConf, own.bypass),
    ),
    directive(
        ngx_string!("autocompress_upstream_hint"),
        BLOCKS | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(LocConf, own.upstream_hint),
    ),
    #[cfg(feature = "test-directive")]
    directive(
        ngx_string!("autocompress_test"),
        BLOCKS | NGX_CONF_1MORE,
        set_test,
        0,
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

/// `autocompress on | off`.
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
        refuse(
            cf,
            format_args!(
                "invalid value \"{value}\" in \"autocompress\", it must be \"on\" or \"off\""
            ),
        )
    }
}

/// Whether dcb is there: the directives for dictionaries are those for zstd.
fn has_dcb() -> bool {
    built_in(Coding::Br) && built_in(Coding::Zstd)
}

/// `autocompress_codings all [-<coding> ...] | <coding> ... [-dcz]`.
unsafe extern "C" fn set_codings(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress(), with one argument or more.
    unsafe {
        let codings = &mut (*conf.cast::<LocConf>()).own.codings;
        if codings.is_some() {
            return DUPLICATE;
        }
        match parse_codings(arguments(cf)) {
            Ok(selection) => *codings = Some(selection),
            Err((value, problem)) => {
                return refuse(
                    cf,
                    format_args!("coding \"{value}\" in \"autocompress_codings\" {problem}"),
                );
            }
        }
    }
    ptr::null_mut()
}

fn parse_codings(values: &[ngx_str_t]) -> Result<Codings, (&ngx_str_t, &'static str)> {
    let (all, values) = match values {
        [first, rest @ ..] if first.as_bytes().eq_ignore_ascii_case(b"all") => (true, rest),
        _ => (false, values),
    };
    // Collect exclusions for "all", or positive names in their configured order.
    let mut codings = Codings::NONE;
    let mut no_dcz = None;
    for value in values {
        let word = value.as_bytes();
        let (exclude, name) = word
            .strip_prefix(b"-")
            .map_or((false, word), |name| (true, name));
        if !exclude && name.eq_ignore_ascii_case(b"all") {
            return Err((value, "must appear first and only once"));
        }
        if all && !exclude {
            return Err((value, "must be an exclusion after \"all\""));
        }
        if name.eq_ignore_ascii_case(b"dcz") {
            if exclude && !all {
                if no_dcz.replace(value).is_some() {
                    return Err((value, "is there twice"));
                }
            } else {
                if !exclude && !built_in(Coding::Zstd) {
                    return Err((value, "is not built in"));
                }
                if codings.dcz {
                    return Err((value, "is there twice"));
                }
                codings.dcz = true;
            }
            continue;
        }
        let coding = Coding::ALL
            .into_iter()
            .find(|coding| name.eq_ignore_ascii_case(coding.name().as_bytes()));
        if coding.is_none() && !name.eq_ignore_ascii_case(b"dcb") {
            return Err((value, "is unknown"));
        }
        if exclude && !all {
            return Err((value, "may be excluded only after \"all\""));
        }
        if !exclude && !coding.map_or(has_dcb(), built_in) {
            return Err((value, "is not built in"));
        }
        let Some(coding) = coding else {
            if codings.dcb {
                return Err((value, "is there twice"));
            }
            codings.dcb = true;
            // "zstd" stands for dcz too.
            codings.dcb_first = !codings.dcz && !codings.as_slice().contains(&Coding::Zstd);
            continue;
        };
        if codings.as_slice().contains(&coding) {
            return Err((value, "is there twice"));
        }
        codings.push(coding);
    }

    if all {
        let mut allowed = Codings {
            dcz: !codings.dcz,
            // Lists from before dcb say "-br" for no Brotli and "-dcz" for no dictionaries.
            dcb: !codings.dcb && !codings.dcz && !codings.as_slice().contains(&Coding::Br),
            ..Codings::NONE
        };
        for coding in Coding::ALL {
            if !codings.as_slice().contains(&coding) {
                allowed.push(coding);
            }
        }
        return Ok(allowed);
    }
    let zstd = codings.as_slice().contains(&Coding::Zstd);
    if let Some(value) = no_dcz {
        if codings.dcz {
            return Err((value, "conflicts with \"dcz\""));
        }
        if !zstd {
            return Err((value, "requires \"zstd\" in an allowlist"));
        }
    } else {
        // Old allowlists with zstd also offered eligible dictionary compression. They did not
        // offer dcb, so that has to be named.
        codings.dcz |= zstd;
    }
    Ok(codings)
}

/// `autocompress_prefer smaller | balanced | faster`.
unsafe extern "C" fn set_prefer(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress().
    unsafe {
        let prefer = &mut (*conf.cast::<LocConf>()).own.prefer;
        if prefer.is_some() {
            return DUPLICATE;
        }
        let value = &arguments(cf)[0];
        let is = |word: &str| value.as_bytes().eq_ignore_ascii_case(word.as_bytes());
        *prefer = Some(if is("smaller") {
            Prefer::Smaller
        } else if is("balanced") {
            Prefer::Balanced
        } else if is("faster") {
            Prefer::Faster
        } else {
            return refuse(
                cf,
                format_args!(
                    "invalid value \"{value}\" in \"autocompress_prefer\", it must be \
                     \"smaller\", \"balanced\" or \"faster\""
                ),
            );
        });
    }
    ptr::null_mut()
}

/// `autocompress_test`, see src/forced.rs.
#[cfg(feature = "test-directive")]
unsafe extern "C" fn set_test(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress(), with one argument or more.
    unsafe {
        let forced = &mut (*conf.cast::<LocConf>()).own.forced;
        for value in arguments(cf) {
            if forced.read(value.as_bytes()).is_none() {
                return refuse(
                    cf,
                    format_args!("\"autocompress_test\" knows no \"{value}\""),
                );
            }
        }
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

/// `autocompress_cpu_budget <percent>% | off`.
unsafe extern "C" fn set_cpu_budget(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_autocompress(), but with the SrvConf.
    unsafe {
        let conf = &mut *conf.cast::<SrvConf>();
        if conf.written {
            return DUPLICATE;
        }
        conf.written = true;
        let value = &arguments(cf)[0];
        if value.as_bytes().eq_ignore_ascii_case(b"off") {
            return ptr::null_mut();
        }
        let percent = core::str::from_utf8(value.as_bytes())
            .ok()
            .and_then(|text| text.strip_suffix('%'))
            // parse() would take a plus sign.
            .filter(|text| text.bytes().all(|byte| byte.is_ascii_digit()))
            .and_then(|text| text.parse().ok());
        match percent.and_then(Budget::new) {
            Some(budget) => conf.budget = budget,
            None => {
                return refuse(
                    cf,
                    format_args!(
                        "invalid value \"{value}\" in \"autocompress_cpu_budget\", it must be \
                         \"off\" or 1% to 100% of a CPU, without a fraction"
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
    create_srv_conf: Some(create_srv_conf),
    merge_srv_conf: Some(merge_srv_conf),
    create_loc_conf: Some(create_loc_conf),
    merge_loc_conf: Some(merge_loc_conf),
};

unsafe extern "C" fn create_main_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory is a valid
    // MainConf.
    unsafe { ngx_pcalloc((*cf).pool, size_of::<MainConf>()) }
}

unsafe extern "C" fn create_srv_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory is a valid
    // SrvConf.
    unsafe { ngx_pcalloc((*cf).pool, size_of::<SrvConf>()) }
}

/// Gives a server that says nothing a budget of its own, as large as the http block says.
unsafe extern "C" fn merge_srv_conf(
    _: *mut ngx_conf_t,
    parent: *mut c_void,
    child: *mut c_void,
) -> *mut c_char {
    // SAFETY: nginx passes two of this module, from create_srv_conf(). As for the locations,
    // see merge(), Angie can pass the same one twice, so the reference to the parent ends
    // before there is one to the child.
    unsafe {
        let budget = (&*parent.cast::<SrvConf>()).budget.clone();
        let child = &mut *child.cast::<SrvConf>();
        if !child.written {
            child.budget = budget;
        }
    }
    ptr::null_mut()
}

unsafe extern "C" fn create_loc_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    // SAFETY: nginx passes a live configuration with a valid pool. Zeroed memory
    // is a valid LocConf: integers, enums with a 0, null pointers and empty hashes.
    unsafe {
        let conf: *mut LocConf = ngx_pcalloc((*cf).pool, size_of::<LocConf>()).cast();
        if let Some(conf) = conf.as_mut() {
            conf.own.autocompress = NGX_CONF_UNSET;
            conf.own.breach_guard = NGX_CONF_UNSET;
            conf.own.decompress = NGX_CONF_UNSET;
            conf.own.upstream_hint = NGX_CONF_UNSET;
            conf.own.codings = None;
            conf.own.bypass = UNSET_LIST;
            conf.own.prefer = None;
            conf.own.forced = Forced::NONE;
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

/// This module's `MainConf`.
///
/// # Safety
/// `ctx` must be that of a live http block.
unsafe fn main_conf(ctx: *const ngx_http_conf_ctx_t) -> *mut c_void {
    // SAFETY: see above; it has an entry for every http module.
    unsafe {
        *(*ctx)
            .main_conf
            .add(ngx_http_autocompress_filter_module.ctx_index)
    }
}

/// Runs just before nginx merges this module's configurations. That never fills
/// in the one of the http block itself, which is only a parent.
unsafe extern "C" fn init_main_conf(cf: *mut ngx_conf_t, main: *mut c_void) -> *mut c_char {
    // SAFETY: nginx passes a live configuration, now in the http block itself,
    // and this module's entries come from create_loc_conf and create_main_conf.
    unsafe {
        let conf: *mut LocConf =
            current_conf(cf, &raw const ngx_http_autocompress_filter_module).cast();
        (*conf).gzip = current_conf(cf, &raw const ngx_http_gzip_filter_module);
        (*main.cast::<MainConf>()).reporting = report::wanted();
    }
    ptr::null_mut()
}

type Handler =
    unsafe extern "C" fn(*mut ngx_conf_t, *mut ngx_command_t, *mut c_void) -> *mut c_char;

/// Whether an entry of the gzip module's table stores what nginx's handler `set` does.
///
/// Another module can put a handler of its own in the entry, which does something else first
/// and then calls nginx's with the same entry. pagespeed does that for "gzip" and
/// "gzip_types". The handler then no longer tells the type of the value, so all else must:
///
/// - the arguments and what the handler gets as `post` are those of nginx's directive;
/// - no other directive of the module has its value in the same place;
/// - a new configuration has there what this type of value starts with: -1 for a flag, and
///   no list for the types.
///
/// This is for these two types only, any other handler must be nginx's own. It cannot see
/// what the other handler does: one that stores something else than the entry says is taken
/// for a good one. Nor can it tell an empty list from another field that is zero at first.
///
/// # Safety
/// `cf` must be live and `command` an entry of the gzip module.
unsafe fn stores_like(cf: *mut ngx_conf_t, command: &ngx_command_t, set: Handler) -> bool {
    let Some(handler) = command.set else {
        return false;
    };
    if ptr::fn_addr_eq(handler, set) {
        return true;
    }
    let (arguments, post, unset) = if ptr::fn_addr_eq(set, ngx_conf_set_flag_slot as Handler) {
        (NGX_CONF_FLAG, ptr::null_mut(), NGX_CONF_UNSET)
    } else if ptr::fn_addr_eq(set, ngx_http_types_slot as Handler) {
        let types = &raw mut ngx_http_html_default_types;
        (NGX_CONF_1MORE, types.cast::<c_void>(), 0)
    } else {
        return false;
    };
    // The low half has the arguments, the other one the places where the directive can be.
    if command.type_ as u16 != arguments as u16 || command.post != post {
        return false;
    }
    // SAFETY: see above. The gzip module makes its configuration from the pool only, here
    // the one that nginx frees when it has read its files. The place of the value is in it.
    unsafe {
        let gzip = &raw const ngx_http_gzip_filter_module;
        let module = &*gzip;
        let shared = legacy::commands(module).any(|other| {
            !ptr::eq(other, command)
                && other.conf == command.conf
                && other.offset.abs_diff(command.offset) < size_of::<ngx_flag_t>()
        });
        let context: *const ngx_http_module_t = module.ctx.cast();
        let Some(create) = (*context).create_loc_conf.filter(|_| !shared) else {
            return false;
        };
        let mut scratch = cf.read();
        scratch.pool = scratch.temp_pool;
        let new = create(&mut scratch);
        !new.is_null() && new.byte_add(command.offset).cast::<ngx_flag_t>().read() == unset
    }
}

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
    // SAFETY: the handler writes a T at this offset, initialised with the rest.
    unsafe {
        let module = &raw const ngx_http_gzip_filter_module;
        if let Some(command) = legacy::commands(&*module).find(|command| {
            command.name.as_bytes() == name.as_bytes()
                && command.conf == NGX_HTTP_LOC_CONF_OFFSET
                && stores_like(cf, command, set)
        }) {
            return Some(gzip.byte_add(command.offset).cast::<T>().read());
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
    fn inherit(&mut self, parent: &Self) {
        for (own, parent) in [
            (&mut self.autocompress, parent.autocompress),
            (&mut self.breach_guard, parent.breach_guard),
            (&mut self.decompress, parent.decompress),
            (&mut self.upstream_hint, parent.upstream_hint),
        ] {
            if *own == NGX_CONF_UNSET {
                *own = parent;
            }
        }
        self.codings = self.codings.or(parent.codings);
        if self.bypass == UNSET_LIST {
            self.bypass = parent.bypass;
        }
        self.prefer = self.prefer.or(parent.prefer);
        if self.forced == Forced::NONE {
            self.forced = parent.forced;
        }
    }

    /// Which `off` counts here. For `gzip off` that is the whole block, which then stays off.
    ///
    /// `here` is what `autocompress` in this very block says.
    fn take_out(
        &mut self,
        parent: &Self,
        here: ngx_flag_t,
        old: &Settings,
        external: [Option<bool>; 2],
    ) {
        let here = (here != NGX_CONF_UNSET).then_some(here != 0);
        self.gzip_out = taken_out(parent.gzip_out, here, old.gzip.on.here());
        self.brotli_out = taken_out(
            parent.brotli_out,
            here,
            external[0].or(old.brotli.on.here()),
        );
        self.zstd_out = taken_out(parent.zstd_out, here, external[1].or(old.zstd.on.here()));
    }

    /// The configured or built-in codings, omitting explicit opt-outs and those owned by
    /// a module whose filter we cannot identify.
    fn offered(&self, old: &Settings, [brotli, zstd]: [bool; 2]) -> Codings {
        let allowed = self.codings.unwrap_or(Codings::ALL);
        let zstd_out = self.zstd_out || (old.zstd.elsewhere && !zstd);
        let brotli_out = self.brotli_out || (old.brotli.elsewhere && !brotli);
        let mut codings = Codings {
            dcz: allowed.dcz && built_in(Coding::Zstd) && !zstd_out,
            dcb: allowed.dcb && has_dcb() && !brotli_out,
            dcb_first: allowed.dcb_first,
            ..Codings::NONE
        };
        for &coding in allowed.as_slice() {
            let out = match coding {
                Coding::Zstd => zstd_out,
                Coding::Br => brotli_out,
                Coding::Gzip | Coding::Deflate => false,
            };
            if built_in(coding) && !out {
                codings.push(coding);
            }
        }
        codings
    }
}

impl MainConf {
    /// The table for these settings: one that is there, or a new one. None if there is no
    /// memory.
    ///
    /// # Safety
    /// `pool` must be the live pool of the configuration.
    unsafe fn table(
        &mut self,
        pool: *mut ngx_pool_t,
        settings: (Codings, Prefer, Option<i8>),
    ) -> Option<NonNull<Table>> {
        const { assert!(align_of::<Tables>() <= align_of::<usize>()) }
        // SAFETY: every entry was made below, in the same pool, and never changes. The new
        // one has the size and the alignment, see above.
        unsafe {
            let mut entry = self.tables;
            while !entry.is_null() {
                if (*entry).settings == settings {
                    return Some(NonNull::from(&(*entry).table));
                }
                entry = (*entry).next;
            }
            let (codings, prefer, level) = settings;
            let mut limits = choose::Settings {
                codings: codings.as_slice(),
                dcz: codings.dcz,
                dcb: codings.dcb,
                prefer,
                ..choose::Settings::default()
            };
            if let Some(level) = level {
                for levels in [&mut limits.gzip, &mut limits.zstd, &mut limits.br] {
                    *levels = level..=level;
                }
            }
            let new = NonNull::new(ngx_palloc(pool, size_of::<Tables>()))?.cast::<Tables>();
            new.write(Tables {
                settings,
                table: Table::new(&limits),
                next: self.tables,
            });
            self.tables = new.as_ptr();
            Some(NonNull::from(&new.as_ref().table))
        }
    }
}

impl LocConf {
    /// `autocompress on`. What the directives of nginx's gzip and of the old modules say about
    /// which responses to compress still counts. What they tune does not.
    fn turn_on(&mut self, core: &mut ngx_http_core_loc_conf_t, old: &Settings) {
        let forced = self.forced();
        self.mode = Mode::On;
        self.breach_guard = self.own.breach_guard != 0;
        self.window = GZIP_WINDOW.min(forced.window.unwrap_or(GZIP_WINDOW));
        if !forced.buffers {
            (self.buffers, self.no_buffer) = (BUFFERS, 0);
        }
        self.zstd_window = forced.window.unwrap_or(WINDOW);
        self.brotli_window = self.zstd_window;
        let lengths = [
            old.gzip.min_length,
            old.brotli.min_length,
            old.zstd.min_length,
        ];
        let shortest = lengths.iter().filter_map(|length| length.given()).min();
        self.min_length = shortest.map_or(MIN_LENGTH, |length| length as i64);
        // nginx compresses nothing for a request with Via, so that a cache between it and
        // the client gives no other client a coding that it does not take. That is what Vary
        // is for, and it is always there.
        if core.gzip_proxied == NGINX_PROXIED {
            core.gzip_proxied |= NGX_HTTP_GZIP_PROXIED_ANY;
            core.gzip_proxied &= !NGX_HTTP_GZIP_PROXIED_OFF;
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
        let location = conf;
        let (prev, conf) = (&mut *prev, &mut *conf);
        let old = legacy::settings(cf);
        conf.old = old;
        let external = legacy::external_enables(cf);
        let written = report::Written::new(&conf.own);
        conf.own
            .take_out(&prev.own, conf.own.autocompress, old, external);
        conf.own.inherit(&prev.own);
        if conf.own.autocompress == 1 || !old.zstd.elsewhere {
            let adaptive_bypass = conf.has_bypass().then_some(conf.own.bypass);
            conf.zstd_bypass_wildcard = legacy::check_bypass(cf, &old.zstd, adaptive_bypass);
        }

        let main: *mut MainConf = main_conf((*cf).ctx.cast()).cast();
        conf.memory = match (*main).memory {
            0 => MEMORY,
            memory => memory,
        };

        let enable: ngx_flag_t = setting(cf, gzip, "gzip", ngx_conf_set_flag_slot)?;
        // nginx has checked that the level is 1 to 9 and the window 9 to 15, so both fit.
        let level: ngx_int_t = setting(cf, gzip, "gzip_comp_level", ngx_conf_set_num_slot)?;
        conf.small_level = level.try_into().ok()?;
        conf.level = conf.small_level.max(MIN_LEVEL);
        conf.breach_guard = conf.own.breach_guard == 1;
        let window: usize = setting(cf, gzip, "gzip_window", ngx_conf_set_size_slot)?;
        conf.window = window.try_into().ok()?;
        let min_length: isize = setting(cf, gzip, "gzip_min_length", ngx_conf_set_size_slot)?;
        conf.min_length = min_length as i64;
        conf.no_buffer = setting(cf, gzip, "gzip_no_buffer", ngx_conf_set_flag_slot)?;
        conf.buffers = setting(cf, gzip, "gzip_buffers", ngx_conf_set_bufs_slot)?;
        conf.buffers.size = conf.buffers.size.max(MIN_BUFFER_SIZE);

        let types = |gzip| setting::<*mut ngx_array_t>(cf, gzip, "gzip_types", ngx_http_types_slot);
        let rc = ngx_http_merge_types(
            cf,
            &mut types(gzip)?,
            &mut conf.types,
            &mut types(prev.gzip)?,
            &mut prev.types,
            (&raw mut ngx_http_html_default_types).cast(),
        );
        if !rc.is_null() {
            return None;
        }

        // The core module's own merge is done.
        let core = current_conf(cf, &raw const ngx_http_core_module);
        let core = &mut *core.cast::<ngx_http_core_loc_conf_t>();
        conf.gzip_on = enable != 0;
        if conf.own.autocompress == 1 {
            // Later module merges still need their parents' original enable flags. Defer
            // suppression until the whole HTTP configuration has been merged.
            // Supported nginx and Angie builds merge each ordinary location only once.
            if conf.suppression_scope.is_null() {
                conf.suppression_scope = (*(*cf).ctx.cast::<ngx_http_conf_ctx_t>()).loc_conf;
                conf.next_automatic = (*main).automatic;
                (*main).automatic = location;
            }
            legacy::ignore_tuning(cf);
            if !conf.own.gzip_out {
                conf.turn_on(core, old);
                let prefer = conf.own.prefer.unwrap_or(Prefer::Balanced);
                let filters = legacy::recognized_filters(cf);
                let codings = conf.own.offered(old, filters);
                let plain = |coding| codings.as_slice().contains(&coding);
                // The plain coding already supplies the table's row for dictionary levels.
                let table_codings = Codings {
                    dcz: codings.dcz && !plain(Coding::Zstd),
                    dcb: codings.dcb && !plain(Coding::Br),
                    dcb_first: false,
                    ..codings
                };
                let settings = (table_codings, prefer, conf.forced().level);
                conf.table = Some((*main).table((*cf).pool, settings)?);
                let mut levels: Vec<i8> = conf.table().levels(Coding::Zstd).collect();
                levels.sort_unstable();
                levels.dedup();
                let window = conf.forced().window;
                conf.dictionaries = legacy::dictionaries(cf, &levels, window, true, &codings)?;
            }
        } else if old.brotli.on.value || old.zstd.on.value {
            for (on, coding) in [(old.brotli.on, Coding::Br), (old.zstd.on, Coding::Zstd)] {
                if on.value && !built_in(coding) {
                    refuse(
                        cf,
                        format_args!("coding \"{}\" is not built in", coding.name()),
                    );
                    return None;
                }
            }
            conf.mode = Mode::Old;
            conf.brotli_level = old.brotli.level.value as i8;
            conf.brotli_window = old.brotli.window.value;
            (conf.zstd_level, conf.zstd_window) = legacy::zstd_limits(cf);
            let levels: &[i8] = if old.zstd.on.value {
                &[conf.zstd_level]
            } else {
                &[]
            };
            // Without a directive it is that of the dictionary, and not of the level.
            let window = Some(old.zstd.window.value).filter(|window| *window != 0);
            let mut offered = Codings {
                dcz: true,
                // The dictionaries are for zstd, so they do nothing where that is off.
                dcb: has_dcb() && old.brotli.on.value && old.zstd.on.value,
                ..Codings::NONE
            };
            offered.push(Coding::Zstd);
            conf.dictionaries = legacy::dictionaries(cf, levels, window, false, &offered)?;
        } else if conf.gzip_on {
            conf.mode = Mode::Gzip;
        }
        if conf.own.decompress == 1 {
            if !decompress::BUILT_IN {
                refuse(
                    cf,
                    format_args!("\"autocompress_decompress\" needs a build with br or zstd"),
                );
                return None;
            }
            (*main).decompresses = true;
        }
        // nginx sends Vary only if gzip_vary is on. A cache needs it wherever the
        // client decides.
        if conf.mode != Mode::Off || conf.own.decompress == 1 {
            core.gzip_vary = 1;
        }
        if (*main).reporting {
            report::record(cf, &mut (*main).report, prev, conf, written)?;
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
        let ctx: *mut ngx_http_conf_ctx_t = (*cf).ctx.cast();
        let main: *mut MainConf = main_conf(ctx).cast();
        // Before the filters that it reports are turned off.
        report::settle(cf, (*main).report);
        let mut automatic = (*main).automatic;
        let mut guarded_automatic = false;
        while let Some(location) = automatic.as_ref() {
            if legacy::suppress(cf, location.suppression_scope).is_none() {
                return NGX_ERROR as ngx_int_t;
            }
            guarded_automatic |= location.mode == Mode::On && location.breach_guard;
            automatic = location.next_automatic;
        }
        filter::install();

        // The gzip module has defined $gzip_ratio, but knows nothing of this one.
        let core = *(*ctx).main_conf.add(ngx_http_core_module.ctx_index);
        let variables = &(*(*core.cast::<ngx_http_core_main_conf_t>()).variables_keys).keys;
        for key in variables.as_slice::<ngx_hash_key_t>() {
            let variable = key.value.cast::<ngx_http_variable_t>();
            match key.key.as_bytes() {
                b"gzip_ratio" => (*variable).get_handler = Some(filter::gzip_ratio),
                b"cache_turbo_compression" => {
                    (*main).cache_turbo_guard_notice =
                        guarded_automatic && (*variable).get_handler.is_some();
                }
                _ => {}
            }
        }
    }
    NGX_OK as ngx_int_t
}

/// Runs once in the master when nginx installs this cycle, before starting its workers.
unsafe extern "C" fn init_module(cycle: *mut ngx_cycle_t) -> ngx_int_t {
    // SAFETY: nginx passes the live cycle and installed log. The http slot is null
    // without an http block. Configuration tests reach here without installing the cycle.
    unsafe {
        let ctx: *mut ngx_http_conf_ctx_t = (*(*cycle).conf_ctx.add(ngx_http_module.index)).cast();
        if !ctx.is_null() {
            let main = &*main_conf(ctx).cast::<MainConf>();
            if ngx_test_config == 0 && main.cache_turbo_guard_notice {
                ngx_log_error!(
                    NGX_LOG_NOTICE,
                    (*cycle).log,
                    "autocompress: Cache Turbo compression policy detected with \
                     autocompress_breach_guard on"
                );
            }
            // Only ever in a configuration test, see report::wanted().
            if main.reporting {
                if let Err(error) = report::print(main.report) {
                    ngx_log_error!(
                        NGX_LOG_EMERG,
                        (*cycle).log,
                        "autocompress: cannot write the report: {error}"
                    );
                    return NGX_ERROR as ngx_int_t;
                }
            }
        }
    }
    NGX_OK as ngx_int_t
}

/// Runs in each worker, before its first request.
unsafe extern "C" fn init_process(cycle: *mut ngx_cycle_t) -> ngx_int_t {
    // SAFETY: nginx passes its live cycle, which has the context of the http block, or null
    // without one.
    unsafe {
        let ctx = *(*cycle).conf_ctx.add(ngx_http_module.index);
        if !ctx.is_null() {
            let main: *const MainConf = main_conf(ctx.cast()).cast();
            if !(*main).tables.is_null() {
                worker::start(ngx_current_msec, (*cycle).log);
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
    init_module: Some(init_module),
    init_process: Some(init_process),
    exit_process: Some(exit_process),
    ..ngx_module_t::default()
};

// The three tables nginx looks up with dlsym(). `ngx::ngx_modules!` is not used
// because it exports an empty order table.

#[unsafe(no_mangle)]
pub static mut ngx_modules: [*const ngx_module_t; 8] = [
    &raw const ngx_http_autocompress_filter_module,
    &raw const legacy::ngx_http_autocompress_legacy_module,
    &raw const static_files::ngx_http_autocompress_static_module,
    &raw const decompress::ngx_http_autocompress_decompress_module,
    &raw const not_modified::ngx_http_autocompress_not_modified_module,
    &raw const not_modified::ngx_http_autocompress_before_headers_module,
    &raw const not_modified::ngx_http_autocompress_after_headers_module,
    ptr::null(),
];

#[unsafe(no_mangle)]
pub static mut ngx_module_names: [*const c_char; 8] = [
    c"ngx_http_autocompress_filter_module".as_ptr(),
    c"ngx_http_autocompress_legacy_module".as_ptr(),
    c"ngx_http_autocompress_static_module".as_ptr(),
    c"ngx_http_autocompress_decompress_module".as_ptr(),
    c"ngx_http_autocompress_not_modified_module".as_ptr(),
    c"ngx_http_autocompress_before_headers_module".as_ptr(),
    c"ngx_http_autocompress_after_headers_module".as_ptr(),
    ptr::null(),
];

/// Filters later in this list run before this one on a response: zstd and
/// brotli win, and SSI, sub_filter, charset and friends see plain text.
/// The first two are for src/legacy.rs, which has to come before gzip.
/// The snapshot for a 304 runs after the slice filter has made a 200 of its 206
/// and just before nginx evaluates the conditional headers. Cache Turbo
/// captures identity bodies and publishes its policy before selection.
/// The filter that unpacks br and zstd is next to gunzip, for the same reasons.
#[unsafe(no_mangle)]
pub static mut ngx_module_order: [*const c_char; 27] = [
    c"ngx_http_autocompress_legacy_module".as_ptr(),
    c"ngx_http_gzip_filter_module".as_ptr(),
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
    c"ngx_http_autocompress_decompress_module".as_ptr(),
    c"ngx_http_gunzip_filter_module".as_ptr(),
    c"ngx_http_userid_filter_module".as_ptr(),
    c"ngx_http_autocompress_after_headers_module".as_ptr(),
    c"ngx_http_headers_filter_module".as_ptr(),
    c"ngx_http_autocompress_before_headers_module".as_ptr(),
    c"ngx_http_client_module".as_ptr(), // Angie
    c"ngx_http_copy_filter_module".as_ptr(),
    c"ngx_http_range_body_filter_module".as_ptr(),
    c"ngx_http_not_modified_filter_module".as_ptr(),
    c"ngx_http_autocompress_not_modified_module".as_ptr(),
    c"ngx_http_slice_filter_module".as_ptr(),
    c"ngx_http_cache_turbo_module".as_ptr(),
    ptr::null(),
];

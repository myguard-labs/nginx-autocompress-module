// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The directives and variables of two filter modules that this one replaces: Google's
//! Brotli module and our own zstd module. A site takes their `load_module` lines out, puts
//! ours in, and leaves the rest of its configuration as it is. Names, places, arguments,
//! defaults, limits and errors are theirs.
//!
//! This is an nginx module of its own, in the same file. `ngx_module_order` puts it before
//! nginx's gzip module, and that is what makes `gzip off` visible: nginx merges the blocks
//! module by module, so here gzip's settings are still as the directives left them. After
//! gzip's own merge an `off` cannot be told from no directive at all.
//!
//! **What it is for.** `settings()` gives what holds in a block, and says for every value
//! whether it was set in that very block, above it, or not at all. Without `autocompress on`
//! that is all that counts: `choose_old()` in src/filter.rs. With it, merge() in src/lib.rs
//! takes the types, the lengths and the conditions, and `values::taken_out()` decides which
//! `off` counts.
//!
//! **An old module that is still loaded** keeps its names. nginx hands a directive to the
//! first module that knows it, and lets no second module define a variable. So before nginx
//! reads the http block, `preconfiguration()` looks through all modules, and leaves the
//! names of a coding out if another one has any of them. It does that anew for every
//! configuration, because nginx keeps this file and its data in memory over a reload.

use core::ffi::{CStr, c_char, c_int, c_void};
use core::fmt;
use core::marker::PhantomData;
use core::mem::{offset_of, size_of};
use core::ptr::{self, NonNull};

use nginx_sys::{
    NGX_CONF_1MORE, NGX_CONF_FLAG, NGX_CONF_TAKE1, NGX_CONF_TAKE2, NGX_CONF_TAKE12, NGX_CONF_UNSET,
    NGX_CONF_UNSET_SIZE, NGX_ERROR, NGX_HTTP_LIF_CONF, NGX_HTTP_LOC_CONF_OFFSET,
    NGX_HTTP_MAIN_CONF, NGX_HTTP_MAIN_CONF_OFFSET, NGX_HTTP_MODULE, NGX_HTTP_VAR_NOCACHEABLE,
    NGX_LOG_DEBUG, NGX_LOG_EMERG, NGX_LOG_NOTICE, NGX_LOG_WARN, NGX_OK, ngx_array_create,
    ngx_array_push, ngx_array_t, ngx_bufs_t, ngx_command_t, ngx_conf_check_num_bounds,
    ngx_conf_full_name, ngx_conf_num_bounds_t, ngx_conf_post_t, ngx_conf_set_bufs_slot,
    ngx_conf_set_flag_slot, ngx_conf_set_num_slot, ngx_conf_set_size_slot, ngx_conf_set_str_slot,
    ngx_conf_t, ngx_cycle_t, ngx_flag_t, ngx_hash_key_t, ngx_hash_t, ngx_http_add_variable,
    ngx_http_complex_value_t, ngx_http_conf_addr_t, ngx_http_conf_ctx_t, ngx_http_conf_port_t,
    ngx_http_core_loc_conf_t, ngx_http_core_main_conf_t, ngx_http_core_module,
    ngx_http_core_srv_conf_t, ngx_http_html_default_types, ngx_http_merge_types, ngx_http_module,
    ngx_http_module_t, ngx_http_request_t, ngx_http_set_predicate_slot, ngx_http_types_slot,
    ngx_http_variable_t, ngx_http_variable_value_t, ngx_int_t, ngx_module_t, ngx_palloc, ngx_str_t,
    ngx_test_config, ngx_uint_t,
};
use ngx::core::NGX_CONF_ERROR;
use ngx::{ngx_conf_log_error, ngx_log_error, ngx_string};

use crate::choose::Coding;
use crate::filter::{OldVariable, answer, dictionary_hit, old_variable};
use crate::offer::{List, Location, Rules, Store, WINDOW};
use crate::{
    BLOCKS, Codings, DUPLICATE, Handler, MIN_BUFFER_SIZE, UNSET_LIST, arguments, current_conf,
    directive, ngx_http_gzip_filter_module, refuse, setting, stores_like,
};
use values::{
    Buffers, Set, Tuning, ZSTD_BLOCKS, ZSTD_BUFFER, ZSTD_LEVEL, ZSTD_LEVELS, ZSTD_WINDOWS,
    has_uncovered_header, header_name, number, possible,
};

mod descriptor;
pub mod values;

/// What the old directives say in a block.
#[derive(Clone, Copy)]
pub struct Settings {
    pub gzip: Gzip,
    pub brotli: Brotli,
    pub zstd: Zstd,
    /// The directives that only tune, in this block or above it.
    tuning: Tuning,
}

/// What nginx's own gzip module does not tell after its merge. `gzip_proxied`,
/// `gzip_disable` and `gzip_http_version` are not here: they belong to nginx's core module,
/// which has merged them already.
#[derive(Clone, Copy)]
pub struct Gzip {
    pub on: Set<bool>,
    pub min_length: Set<u64>,
    pub types: Set<Types>,
}

#[derive(Clone, Copy)]
pub struct Brotli {
    /// An old Brotli module has the directives. Then this says nothing, not even `off`.
    pub elsewhere: bool,
    pub on: Set<bool>,
    /// 0 to 11.
    pub level: Set<u8>,
    /// As a power of two: 10 to 24.
    pub window: Set<u8>,
    pub min_length: Set<u64>,
    pub types: Set<Types>,
    /// The types for `ngx_http_test_content_type()`.
    pub types_hash: ngx_hash_t,
}

#[derive(Clone, Copy)]
pub struct Zstd {
    /// As in `Brotli`.
    pub elsewhere: bool,
    pub on: Set<bool>,
    /// -131072 to 22. Never 0, which in the configuration means 3.
    pub level: Set<i32>,
    /// As a power of two: 10 to 31, or 0 for that of the level.
    pub window: Set<u8>,
    /// Long-distance matching. Without a window it takes one of 128 MiB.
    pub long: Set<bool>,
    /// How large a compressed block should be: 1340 to 131072, or 0 for any size.
    pub block: Set<u32>,
    pub buffers: Set<ngx_bufs_t>,
    /// Whether these may take more than 256 MiB for one response.
    pub buffers_unsafe: Set<bool>,
    /// The most that one compressor may take, 0 for no limit.
    pub memory: Set<u64>,
    pub min_length: Set<u64>,
    /// `u64::MAX` if there is no directive.
    pub max_length: Set<u64>,
    /// For `ngx_http_test_predicates()`. Null if there is no directive.
    pub bypass: Set<*mut ngx_array_t>,
    /// The header for `Vary`, empty if there is no directive.
    pub bypass_vary: Set<ngx_str_t>,
    pub types: Set<Types>,
    pub types_hash: ngx_hash_t,
    /// `zstd_dict_file` with its full path, empty if there is no directive. It is for the
    /// whole configuration.
    pub dictionary: ngx_str_t,
    pub dictionaries: Set<Dictionaries>,
    pub assume_secure: Set<bool>,
}

/// The types that a directive names, for as long as nginx reads its configuration.
#[derive(Clone, Copy)]
pub struct Types(*mut ngx_array_t);

/// nginx's word for `*` in a list of types.
const EVERY_TYPE: *mut ngx_array_t = ptr::without_provenance_mut(usize::MAX);

impl Types {
    /// Whether it is every type.
    pub fn all(self) -> bool {
        self.0 == EVERY_TYPE
    }

    /// The names, in lower case. nginx adds `text/html` to every list. Empty if there is no
    /// directive, or if it is every type.
    ///
    /// # Safety
    /// Only before nginx has read its whole configuration: then the list is freed.
    pub unsafe fn names<'a>(self) -> impl Iterator<Item = &'a [u8]> {
        let list: &[ngx_hash_key_t] = if self.0.is_null() || self.all() {
            &[]
        } else {
            // SAFETY: see above; ngx_http_types_slot() made this list, of these.
            unsafe { (*self.0).as_slice() }
        };
        list.iter().map(|name| name.key.as_bytes())
    }
}

/// The dictionaries of `zstd_dcz_dict_file`: the lines in the order of the configuration, and
/// what was read.
#[derive(Clone, Copy)]
pub struct Dictionaries(*mut ngx_array_t, *mut List);

impl Dictionaries {
    /// # Safety
    /// The configuration must be live for `'a`, and nginx must have read this block.
    pub unsafe fn files<'a>(self) -> &'a [DictionaryFile] {
        // SAFETY: see above; set_dictionary() made this list, of these.
        unsafe { self.0.as_ref().map_or(&[], |list| list.as_slice()) }
    }
}

/// `zstd_dcz_dict_file <path> [<SHA-256>]`.
#[derive(Clone, Copy)]
pub struct DictionaryFile {
    /// The full path.
    pub path: ngx_str_t,
    /// As it is in the configuration, empty if it is not there.
    pub hash: ngx_str_t,
}

/// A directive for the dictionaries. Their order matters: the first two hold for the files
/// after them.
pub enum DictionaryLine<'a> {
    /// `zstd_dict_strict_path on`.
    StrictPath,
    /// `zstd_dcz_dict_trust_hashes on`.
    TrustHashes,
    /// `zstd_dcz_dict_file`, and the list of its block, null before the first one.
    #[cfg_attr(not(feature = "zstd"), expect(dead_code, reason = "src/no_offer.rs"))]
    File(&'a DictionaryFile, &'a mut *mut List),
}

/// Reads the dictionaries: it gets every directive for them, in the order of the
/// configuration, while nginx reads that line. An error stops nginx, with the file and the
/// line. `zstd_dict_file` is not here, because only a block with `zstd on` needs it.
///
/// # Safety
/// `cf` must be that of the directive's handler, and `line` of its block.
unsafe fn read_dictionary(cf: *mut ngx_conf_t, line: DictionaryLine<'_>) -> Result<(), String> {
    // SAFETY: see above. Nothing else uses the MainConf now, and its Store is of this pool.
    unsafe { Store::read(&mut (*main_conf(cf)).store, cf, line) }
}

/// Prepares the dictionaries of the block that nginx is merging now, in which responses can
/// get plain zstd or dcz at these levels, and what else `offered` has. None if that is wrong,
/// which is logged.
/// `automatic` is whether `autocompress on` holds.
///
/// `zstd_dict_file` counts only where `zstd on` does, as in the zstd module: a client without the
/// dictionary cannot read such a body, so `autocompress on` must not bring it to more pages.
///
/// # Safety
/// As for `settings()`.
pub unsafe fn dictionaries(
    cf: *mut ngx_conf_t,
    levels: &[i8],
    window: Option<u8>,
    automatic: bool,
    offered: &Codings,
) -> Option<Location> {
    const NONE: ngx_str_t = ngx_str_t::empty();
    // SAFETY: as in ignore_tuning(). The list is from read_dictionary().
    unsafe {
        let zstd = &settings(cf).zstd;
        let main = &mut *main_conf(cf);
        let plain = offered.as_slice().contains(&Coding::Zstd);
        if automatic && plain && !zstd.on.value && !levels.is_empty() && !zstd.dictionary.is_empty()
        {
            main.dictionary_left_out = true;
        }
        let rules = Rules {
            list: zstd.dictionaries.value.1,
            dcz: offered.dcz,
            dcb: offered.dcb,
            dcb_first: offered.dcb_first,
            plain: if plain && zstd.on.value {
                &zstd.dictionary
            } else {
                &NONE
            },
            levels,
            window: window.unwrap_or(WINDOW).min(WINDOW),
            assume_tls: zstd.assume_secure.value,
        };
        match Store::prepare(&mut main.store, cf, rules) {
            Ok(location) => Some(location),
            Err(problem) => {
                refuse(cf, format_args!("{problem}"));
                None
            }
        }
    }
}

impl Settings {
    /// What holds without any directive.
    const DEFAULT: Self = {
        let every_type = ngx_hash_t {
            buckets: ptr::null_mut(),
            size: 0,
        };
        let empty = ngx_str_t::empty();
        let types = Set::default(Types(ptr::null_mut()));
        Self {
            gzip: Gzip {
                on: Set::default(false),
                min_length: Set::default(20),
                types,
            },
            brotli: Brotli {
                elsewhere: false,
                on: Set::default(false),
                level: Set::default(6),
                window: Set::default(19),
                min_length: Set::default(20),
                types,
                types_hash: every_type,
            },
            zstd: Zstd {
                elsewhere: false,
                on: Set::default(false),
                level: Set::default(ZSTD_LEVEL),
                window: Set::default(0),
                long: Set::default(false),
                block: Set::default(0),
                buffers: Set::default(ngx_bufs_t {
                    num: 2,
                    size: ZSTD_BUFFER,
                }),
                buffers_unsafe: Set::default(false),
                memory: Set::default(0),
                min_length: Set::default(1024),
                max_length: Set::default(u64::MAX),
                bypass: Set::default(ptr::null_mut()),
                bypass_vary: Set::default(empty),
                types,
                types_hash: every_type,
                dictionary: empty,
                dictionaries: Set::default(Dictionaries(ptr::null_mut(), ptr::null_mut())),
                assume_secure: Set::default(false),
            },
            tuning: Tuning::NONE,
        }
    };

    /// What holds in a block with these directives, inside the block of `self`. The hashes
    /// of the types are still those of `self`.
    fn inside(&self, lines: &Lines, gzip: &GzipLines) -> Self {
        // nginx's handlers have checked every number against the limits, so all fit.
        let level = known(lines.zstd_level, UNSET_LEVEL).map(|level| level as i32);
        let long = flag(lines.zstd_long);
        let block = size(lines.zstd_block);
        let buffers_unsafe = flag(lines.zstd_buffers_unsafe);
        let memory = size(lines.zstd_memory);
        let written = |name: &str| match name {
            "gzip_comp_level" => gzip.level != NGX_CONF_UNSET,
            "gzip_window" => gzip.window != NGX_CONF_UNSET_SIZE,
            "gzip_buffers" => gzip.buffers.num != 0,
            "gzip_no_buffer" => gzip.no_buffer != NGX_CONF_UNSET,
            "brotli_comp_level" => lines.brotli_level != NGX_CONF_UNSET,
            "brotli_window" => lines.brotli_window != NGX_CONF_UNSET_SIZE,
            "brotli_buffers" => lines.brotli_buffers.num != 0,
            "zstd_comp_level" => level.is_some(),
            "zstd_window_log" => lines.zstd_window != NGX_CONF_UNSET,
            "zstd_long" => long.is_some(),
            "zstd_buffers" => lines.zstd_buffers.num != 0,
            "zstd_buffers_unsafe" => buffers_unsafe.is_some(),
            "zstd_target_cblock_size" => block.is_some(),
            "zstd_max_cctx_memory" => memory.is_some(),
            _ => unreachable!("a directive without a line here"),
        };
        let types = |list: *mut ngx_array_t| (!list.is_null()).then_some(Types(list));
        let (brotli, zstd) = (&self.brotli, &self.zstd);
        Self {
            tuning: self.tuning.and(Tuning::from_fn(written)),
            gzip: Gzip {
                on: self.gzip.on.inside(flag(gzip.on)),
                min_length: self.gzip.min_length.inside(size(gzip.min_length)),
                types: self.gzip.types.inside(types(gzip.types)),
            },
            brotli: Brotli {
                on: brotli.on.inside(flag(lines.brotli)),
                level: brotli
                    .level
                    .inside(known(lines.brotli_level, NGX_CONF_UNSET).map(|level| level as u8)),
                window: brotli.window.inside(
                    known(lines.brotli_window, NGX_CONF_UNSET_SIZE).map(|window| window as u8),
                ),
                min_length: brotli.min_length.inside(size(lines.brotli_min_length)),
                types: brotli.types.inside(types(lines.brotli_types)),
                ..*brotli
            },
            zstd: Zstd {
                on: zstd.on.inside(flag(lines.zstd)),
                level: zstd
                    .level
                    .inside(level.map(|level| if level == 0 { ZSTD_LEVEL } else { level })),
                window: zstd
                    .window
                    .inside(size(lines.zstd_window).map(|log| log as u8)),
                long: zstd.long.inside(long),
                block: zstd.block.inside(block.map(|size| size as u32)),
                buffers: zstd
                    .buffers
                    .inside(Some(lines.zstd_buffers).filter(|buffers| buffers.num != 0)),
                buffers_unsafe: zstd.buffers_unsafe.inside(buffers_unsafe),
                memory: zstd.memory.inside(memory),
                min_length: zstd.min_length.inside(size(lines.zstd_min_length)),
                max_length: zstd.max_length.inside(size(lines.zstd_max_length)),
                bypass: zstd.bypass.inside(known(lines.zstd_bypass, UNSET_LIST)),
                bypass_vary: zstd
                    .bypass_vary
                    .inside(Some(lines.zstd_bypass_vary).filter(|header| !header.is_empty())),
                types: zstd.types.inside(types(lines.zstd_types)),
                dictionaries: zstd.dictionaries.inside(
                    Some(Dictionaries(lines.zstd_dictionaries, lines.zstd_read))
                        .filter(|list| !list.0.is_null()),
                ),
                assume_secure: zstd.assume_secure.inside(flag(lines.zstd_assume_secure)),
                ..*zstd
            },
        }
    }
}

/// One line for the debug log, only while nginx reads its configuration.
impl fmt::Display for Gzip {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Self {
            on,
            min_length,
            types,
        } = self;
        let types = types.map(Names);
        write!(f, "gzip: on {on}, min_length {min_length}, types {types}")
    }
}

/// As for `Gzip`.
impl fmt::Display for Brotli {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "brotli: elsewhere {}, on {}, level {}, window {}, min_length {}, types {}, hash {}",
            self.elsewhere,
            self.on,
            self.level,
            self.window,
            self.min_length,
            self.types.map(Names),
            self.types_hash.size,
        )
    }
}

/// As for `Gzip`.
impl fmt::Display for Zstd {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "zstd: elsewhere {}, on {}, level {}, window {}, long {}, block {}, buffers {}, \
             unsafe {}, memory {}, min_length {}, max_length {}, bypass {}, vary {}, \
             secure {}, dictionary {}, dictionaries {}, types {}, hash {}",
            self.elsewhere,
            self.on,
            self.level,
            self.window,
            self.long,
            self.block,
            self.buffers
                .map(|buffers| buffers.num as usize * buffers.size),
            self.buffers_unsafe,
            self.memory,
            self.min_length,
            self.max_length,
            // SAFETY: nginx is reading the configuration, so both lists are there.
            self.bypass
                .map(|list| unsafe { list.as_ref() }.map_or(0, |list| list.nelts)),
            self.bypass_vary,
            self.assume_secure,
            self.dictionary,
            // SAFETY: as above.
            self.dictionaries.map(|list| unsafe { list.files() }
                .iter()
                .map(|file| format!("{}#{}", file.path, file.hash))
                .collect::<String>()),
            self.types.map(Names),
            self.types_hash.size,
        )
    }
}

/// The names of the types, for the lines above.
struct Names(Types);

impl fmt::Display for Names {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.0.all() {
            f.write_str("*")?;
        }
        // SAFETY: only for the lines above, while nginx reads its configuration.
        for (place, name) in unsafe { self.0.names() }.enumerate() {
            let space = if place == 0 { "" } else { " " };
            write!(f, "{space}{}", name.escape_ascii())?;
        }
        Ok(())
    }
}

/// None for the value that stands for no directive.
fn known<T: PartialEq>(value: T, unset: T) -> Option<T> {
    (value != unset).then_some(value)
}

fn flag(value: ngx_flag_t) -> Option<bool> {
    known(value, NGX_CONF_UNSET).map(|value| value != 0)
}

/// A size, or another number that cannot be negative.
fn size(value: isize) -> Option<u64> {
    known(value, NGX_CONF_UNSET).map(|size| size as u64)
}

/// Tells which directives do nothing because of `autocompress on`, which do something else than
/// they say, and where a configured plain dictionary has no effect.
unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the postconfiguration callback, with a live configuration.
    unsafe {
        let MainConf {
            ignored,
            limited,
            dictionary_left_out,
            ..
        } = &*main_conf(cf);
        if *dictionary_left_out {
            ngx_conf_log_error!(
                NGX_LOG_NOTICE,
                cf,
                "autocompress: \"zstd_dict_file\" is only for the places with \"zstd on\": where \
                 there is \"autocompress on\" alone, zstd goes without it, because most clients \
                 do not have it"
            );
        }
        if *ignored != Tuning::NONE {
            ngx_conf_log_error!(
                NGX_LOG_NOTICE,
                cf,
                "autocompress: \"autocompress on\" makes these choices itself and ignores \
                 {ignored}"
            );
        }
        if *limited != Tuning::NONE {
            ngx_conf_log_error!(
                NGX_LOG_NOTICE,
                cf,
                "autocompress: not all of this is done as it is set: {limited}. Browsers take a \
                 zstd window of 8 MiB (23) at most, so the levels end at 19; they start at -7. \
                 \"zstd_long\" and \"zstd_target_cblock_size\" do nothing"
            );
        }
    }
    NGX_OK as ngx_int_t
}

/// The settings of the block that nginx is merging now.
///
/// # Safety
/// `cf` must be that of a merge of location configurations in a module that comes after
/// this one, as all filters do. The result is good for as long as the configuration.
pub unsafe fn settings<'a>(cf: *mut ngx_conf_t) -> &'a Settings {
    // SAFETY: see above; this module has merged all blocks before, and the entry comes from
    // create_loc_conf().
    unsafe {
        let conf = current_conf(cf, &raw const ngx_http_autocompress_legacy_module);
        &(*conf.cast::<LocConf>()).settings
    }
}

/// A standalone filter's explicit enable directive, before it inherits from its parent.
///
/// # Safety
/// As for `settings()`.
pub unsafe fn external_enables(cf: *mut ngx_conf_t) -> [Option<bool>; 2] {
    // SAFETY: see above; the legacy merge captured these before the standalone merges.
    unsafe {
        let conf = current_conf(cf, &raw const ngx_http_autocompress_legacy_module);
        (*conf.cast::<LocConf>()).external_enables
    }
}

/// For a block in which `autocompress on` holds: its directives that only tune do nothing.
/// When nginx has read the whole configuration, one line in its log names those of all
/// such blocks.
///
/// # Safety
/// As for `settings()`.
pub unsafe fn ignore_tuning(cf: *mut ngx_conf_t) {
    // SAFETY: see above; nothing else uses the MainConf now.
    unsafe {
        let main = main_conf(cf);
        (*main).ignored = (*main).ignored.and(settings(cf).tuning);
    }
}

/// The level and the window for `zstd on`, in a block where that holds without
/// `autocompress on`. If they are not what the directives say, or if another one does nothing,
/// one line in the log of nginx names those of all blocks.
///
/// # Safety
/// As for `settings()`.
pub unsafe fn zstd_limits(cf: *mut ngx_conf_t) -> (i8, u8) {
    // SAFETY: as in ignore_tuning().
    unsafe {
        let zstd = &settings(cf).zstd;
        let (level, window) = possible(zstd.level.value, zstd.window.value);
        let limited = Tuning::from_fn(|name| {
            zstd.on.value
                && match name {
                    "zstd_comp_level" => zstd.level.value != level.into(),
                    "zstd_window_log" => zstd.window.value > window,
                    "zstd_long" => zstd.long.value,
                    "zstd_target_cblock_size" => zstd.block.value != 0,
                    _ => false,
                }
        });
        let main = main_conf(cf);
        (*main).limited = (*main).limited.and(limited);
        (level, window)
    }
}

/// What holds for the whole configuration.
struct MainConf {
    dictionary: ngx_str_t,
    dictionary_unsafe: ngx_flag_t,
    /// All dictionaries, null before there is one.
    store: *mut Store,
    /// Whether some place could use `zstd_dict_file`, but does not.
    dictionary_left_out: bool,
    strict_path: ngx_flag_t,
    trust_hashes: ngx_flag_t,
    /// The coding of an old module that has the directives itself.
    brotli_elsewhere: bool,
    zstd_elsewhere: bool,
    /// Built-in gzip and the recognized standalone Brotli and Zstd filters.
    gzip_filter: Option<EnableSlot>,
    external_filters: [Option<EnableSlot>; 2],
    /// Which of those three filters had an enabled block suppressed in this cycle.
    suppressed_filters: [bool; 3],
    external_policy: ExternalPolicy,
    unsupported_filter: Option<&'static str>,
    /// What `ignore_tuning()` collected, and `zstd_limits()`.
    ignored: Tuning,
    limited: Tuning,
}

/// What the directives in a block say, as nginx's handlers store it. `NGX_CONF_UNSET` or
/// what is in `NOTHING` stands for no directive.
struct Lines {
    brotli: ngx_flag_t,
    brotli_level: ngx_int_t,
    brotli_window: usize,
    brotli_buffers: ngx_bufs_t,
    brotli_min_length: isize,
    brotli_types: *mut ngx_array_t,
    zstd: ngx_flag_t,
    zstd_level: ngx_int_t,
    zstd_window: ngx_int_t,
    zstd_long: ngx_flag_t,
    zstd_block: isize,
    zstd_buffers: ngx_bufs_t,
    zstd_buffers_unsafe: ngx_flag_t,
    zstd_memory: isize,
    zstd_min_length: isize,
    zstd_max_length: isize,
    zstd_bypass: *mut ngx_array_t,
    zstd_bypass_vary: ngx_str_t,
    zstd_types: *mut ngx_array_t,
    zstd_dictionaries: *mut ngx_array_t,
    /// The same dictionaries, but read.
    zstd_read: *mut List,
    zstd_assume_secure: ngx_flag_t,
}

/// -1 is a level.
const UNSET_LEVEL: ngx_int_t = ngx_int_t::MIN;

const NOTHING: Lines = Lines {
    brotli: NGX_CONF_UNSET,
    brotli_level: NGX_CONF_UNSET,
    brotli_window: NGX_CONF_UNSET_SIZE,
    brotli_buffers: ngx_bufs_t { num: 0, size: 0 },
    brotli_min_length: NGX_CONF_UNSET,
    brotli_types: ptr::null_mut(),
    zstd: NGX_CONF_UNSET,
    zstd_level: UNSET_LEVEL,
    zstd_window: NGX_CONF_UNSET,
    zstd_long: NGX_CONF_UNSET,
    zstd_block: NGX_CONF_UNSET,
    zstd_buffers: ngx_bufs_t { num: 0, size: 0 },
    zstd_buffers_unsafe: NGX_CONF_UNSET,
    zstd_memory: NGX_CONF_UNSET,
    zstd_min_length: NGX_CONF_UNSET,
    zstd_max_length: NGX_CONF_UNSET,
    zstd_bypass: UNSET_LIST,
    zstd_bypass_vary: ngx_str_t::empty(),
    zstd_types: ptr::null_mut(),
    zstd_dictionaries: ptr::null_mut(),
    zstd_read: ptr::null_mut(),
    zstd_assume_secure: NGX_CONF_UNSET,
};

/// The same for the directives of nginx's gzip module, before its merge.
struct GzipLines {
    on: ngx_flag_t,
    level: ngx_int_t,
    window: usize,
    buffers: ngx_bufs_t,
    no_buffer: ngx_flag_t,
    min_length: isize,
    types: *mut ngx_array_t,
}

impl GzipLines {
    /// Those of the block that nginx is working on. None if this nginx has no such
    /// directives, which is logged.
    ///
    /// # Safety
    /// `cf` must be live and inside the http block, and the gzip module must not have
    /// merged this block.
    unsafe fn read(cf: *mut ngx_conf_t) -> Option<Self> {
        // SAFETY: see above; the types are those that the handlers store.
        unsafe {
            let gzip = current_conf(cf, &raw const ngx_http_gzip_filter_module);
            Some(Self {
                on: setting(cf, gzip, "gzip", ngx_conf_set_flag_slot)?,
                level: setting(cf, gzip, "gzip_comp_level", ngx_conf_set_num_slot)?,
                window: setting(cf, gzip, "gzip_window", ngx_conf_set_size_slot)?,
                buffers: setting(cf, gzip, "gzip_buffers", ngx_conf_set_bufs_slot)?,
                no_buffer: setting(cf, gzip, "gzip_no_buffer", ngx_conf_set_flag_slot)?,
                min_length: setting(cf, gzip, "gzip_min_length", ngx_conf_set_size_slot)?,
                types: setting(cf, gzip, "gzip_types", ngx_http_types_slot)?,
            })
        }
    }
}

struct LocConf {
    lines: Lines,
    settings: Settings,
    external_enables: [Option<bool>; 2],
}

/// A directive for all blocks, of which `set` stores the value at this offset in the
/// `LocConf`. `post` is what `set` wants: a check, or the types to add.
const fn block<T>(
    name: ngx_str_t,
    arguments: ngx_uint_t,
    set: Handler,
    offset: usize,
    post: *const T,
) -> ngx_command_t {
    ngx_command_t {
        post: post.cast_mut().cast(),
        ..directive(name, BLOCKS | arguments, set, offset)
    }
}

/// A directive for the http block only, with its value in the `MainConf`.
const fn main(
    name: ngx_str_t,
    arguments: ngx_uint_t,
    set: Handler,
    offset: usize,
) -> ngx_command_t {
    ngx_command_t {
        conf: NGX_HTTP_MAIN_CONF_OFFSET,
        ..directive(name, NGX_HTTP_MAIN_CONF | arguments, set, offset)
    }
}

/// The offset of a value in a block's `Lines`.
macro_rules! line {
    ($field:ident) => {
        offset_of!(LocConf, lines.$field)
    };
}

const NO_POST: *const c_void = ptr::null();
const HTML: *const ngx_str_t = (&raw const ngx_http_html_default_types).cast();

static BROTLI_LEVELS: ngx_conf_num_bounds_t = ngx_conf_num_bounds_t {
    post_handler: Some(ngx_conf_check_num_bounds),
    low: 0,
    high: 11,
};

const BROTLI: [ngx_command_t; 6] = [
    block(
        ngx_string!("brotli"),
        NGX_HTTP_LIF_CONF | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        line!(brotli),
        NO_POST,
    ),
    block(
        ngx_string!("brotli_buffers"),
        NGX_CONF_TAKE2,
        ngx_conf_set_bufs_slot,
        line!(brotli_buffers),
        NO_POST,
    ),
    block(
        ngx_string!("brotli_types"),
        NGX_CONF_1MORE,
        ngx_http_types_slot,
        line!(brotli_types),
        HTML,
    ),
    block(
        ngx_string!("brotli_comp_level"),
        NGX_CONF_TAKE1,
        ngx_conf_set_num_slot,
        line!(brotli_level),
        &raw const BROTLI_LEVELS,
    ),
    block(
        ngx_string!("brotli_window"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        line!(brotli_window),
        &raw const BROTLI_WINDOW,
    ),
    block(
        ngx_string!("brotli_min_length"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        line!(brotli_min_length),
        NO_POST,
    ),
];

/// `zstd_probe` is not here: the zstd module has it only when it is built for its own tests.
const ZSTD: [ngx_command_t; 19] = [
    block(
        ngx_string!("zstd"),
        NGX_HTTP_LIF_CONF | NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        line!(zstd),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_comp_level"),
        NGX_CONF_TAKE1,
        set_zstd_level,
        0,
        NO_POST,
    ),
    block(
        ngx_string!("zstd_types"),
        NGX_CONF_1MORE,
        ngx_http_types_slot,
        line!(zstd_types),
        HTML,
    ),
    block(
        ngx_string!("zstd_buffers"),
        NGX_CONF_TAKE2,
        set_zstd_buffers,
        line!(zstd_buffers),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_buffers_unsafe"),
        NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        line!(zstd_buffers_unsafe),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_min_length"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        line!(zstd_min_length),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_max_length"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        line!(zstd_max_length),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_target_cblock_size"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        line!(zstd_block),
        &raw const ZSTD_BLOCK,
    ),
    block(
        ngx_string!("zstd_window_log"),
        NGX_CONF_TAKE1,
        ngx_conf_set_num_slot,
        line!(zstd_window),
        &raw const ZSTD_WINDOW,
    ),
    block(
        ngx_string!("zstd_long"),
        NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        line!(zstd_long),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_max_cctx_memory"),
        NGX_CONF_TAKE1,
        ngx_conf_set_size_slot,
        line!(zstd_memory),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_bypass"),
        NGX_CONF_1MORE,
        ngx_http_set_predicate_slot,
        line!(zstd_bypass),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_bypass_vary"),
        NGX_CONF_TAKE1,
        set_bypass_vary,
        0,
        NO_POST,
    ),
    main(
        ngx_string!("zstd_dict_file"),
        NGX_CONF_TAKE1,
        ngx_conf_set_str_slot,
        offset_of!(MainConf, dictionary),
    ),
    main(
        ngx_string!("zstd_dict_file_unsafe"),
        NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        offset_of!(MainConf, dictionary_unsafe),
    ),
    main(
        ngx_string!("zstd_dict_strict_path"),
        NGX_CONF_FLAG,
        set_dictionary_flag,
        offset_of!(MainConf, strict_path),
    ),
    main(
        ngx_string!("zstd_dcz_dict_trust_hashes"),
        NGX_CONF_FLAG,
        set_dictionary_flag,
        offset_of!(MainConf, trust_hashes),
    ),
    block(
        ngx_string!("zstd_dcz_assume_secure_transport"),
        NGX_CONF_FLAG,
        ngx_conf_set_flag_slot,
        line!(zstd_assume_secure),
        NO_POST,
    ),
    block(
        ngx_string!("zstd_dcz_dict_file"),
        NGX_CONF_TAKE12,
        set_dictionary,
        0,
        NO_POST,
    ),
];

/// A variable.
type Name = (ngx_str_t, Shown);

/// What a variable shows.
#[derive(Clone, Copy)]
enum Shown {
    Response(OldVariable),
    DictionariesHashed,
    DictionaryHit,
}

/// The variables of each coding.
const BROTLI_VARIABLES: [Name; 1] = [(
    ngx_string!("brotli_ratio"),
    Shown::Response(OldVariable::BrotliRatio),
)];
const ZSTD_VARIABLES: [Name; 5] = [
    (
        ngx_string!("zstd_ratio"),
        Shown::Response(OldVariable::ZstdRatio),
    ),
    (
        ngx_string!("zstd_bytes_in"),
        Shown::Response(OldVariable::ZstdBytesIn),
    ),
    (
        ngx_string!("zstd_bytes_out"),
        Shown::Response(OldVariable::ZstdBytesOut),
    ),
    (
        ngx_string!("zstd_dcz_dicts_hashed"),
        Shown::DictionariesHashed,
    ),
    (ngx_string!("zstd_dcz_dict_hit"), Shown::DictionaryHit),
];

/// What nginx looks through: the directives of the codings that no old module has.
/// `preconfiguration()` fills it in again. The last one stays empty, which ends the table.
static mut COMMANDS: [ngx_command_t; BROTLI.len() + ZSTD.len() + 1] = {
    // All of them, so that nginx knows the names outside the http block too.
    let mut all = [ngx_command_t::empty(); BROTLI.len() + ZSTD.len() + 1];
    let mut place = 0;
    while place < all.len() - 1 {
        all[place] = if place < BROTLI.len() {
            BROTLI[place]
        } else {
            ZSTD[place - BROTLI.len()]
        };
        place += 1;
    }
    all
};

/// `brotli_window`: from the size to the power of two.
static BROTLI_WINDOW: ngx_conf_post_t = ngx_conf_post_t {
    post_handler: Some(check_brotli_window),
};

unsafe extern "C" fn check_brotli_window(
    _: *mut ngx_conf_t,
    _: *mut c_void,
    value: *mut c_void,
) -> *mut c_char {
    // SAFETY: ngx_conf_set_size_slot() passes the size that it stored.
    let size = unsafe { &mut *value.cast::<usize>() };
    if !size.is_power_of_two() || !(1 << 10..=1 << 24).contains(size) {
        return c"must be 1k, 2k, 4k, 8k, 16k, 32k, 64k, 128k, 256k, 512k, 1m, 2m, 4m, 8m or 16m"
            .as_ptr()
            .cast_mut();
    }
    *size = size.trailing_zeros() as usize;
    ptr::null_mut()
}

static ZSTD_BLOCK: ngx_conf_post_t = ngx_conf_post_t {
    post_handler: Some(check_zstd_block),
};

unsafe extern "C" fn check_zstd_block(
    cf: *mut ngx_conf_t,
    _: *mut c_void,
    value: *mut c_void,
) -> *mut c_char {
    // SAFETY: ngx_conf_set_size_slot() passes the size that it stored.
    unsafe { check_zstd_number(cf, *value.cast(), "zstd_target_cblock_size", ZSTD_BLOCKS) }
}

static ZSTD_WINDOW: ngx_conf_post_t = ngx_conf_post_t {
    post_handler: Some(check_zstd_window),
};

unsafe extern "C" fn check_zstd_window(
    cf: *mut ngx_conf_t,
    _: *mut c_void,
    value: *mut c_void,
) -> *mut c_char {
    // SAFETY: ngx_conf_set_num_slot() passes the number that it stored.
    unsafe { check_zstd_number(cf, *value.cast(), "zstd_window_log", ZSTD_WINDOWS) }
}

/// # Safety
/// `cf` must be live.
unsafe fn check_zstd_number(
    cf: *mut ngx_conf_t,
    value: isize,
    name: &str,
    limits: core::ops::RangeInclusive<isize>,
) -> *mut c_char {
    if value == 0 || limits.contains(&value) {
        return ptr::null_mut();
    }
    let (low, high) = limits.into_inner();
    // SAFETY: see above.
    unsafe {
        refuse(
            cf,
            format_args!("\"{name}\" must be 0 (default) or between {low} and {high}"),
        )
    }
}

/// `zstd_comp_level <level>`.
unsafe extern "C" fn set_zstd_level(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: nginx calls this for a directive with one argument, with the LocConf of its
    // block, which nothing else uses now.
    unsafe {
        let level = &mut (*conf.cast::<LocConf>()).lines.zstd_level;
        if *level != UNSET_LEVEL {
            return DUPLICATE;
        }
        match number(arguments(cf)[0].as_bytes()) {
            None => return c"invalid number".as_ptr().cast_mut(),
            Some(number) if ZSTD_LEVELS.contains(&number) => *level = number,
            Some(_) => {
                let (low, high) = ZSTD_LEVELS.into_inner();
                return refuse(
                    cf,
                    format_args!(
                        "zstd compression level must be between {low} and {high} (0 = default, \
                         negative = faster, positive = slower/better)"
                    ),
                );
            }
        }
    }
    ptr::null_mut()
}

/// `zstd_buffers <number> <size>`.
unsafe extern "C" fn set_zstd_buffers(
    cf: *mut ngx_conf_t,
    command: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_zstd_level(), with two arguments; the offset is that of the buffers.
    unsafe {
        let rc = ngx_conf_set_bufs_slot(cf, command, conf);
        if !rc.is_null() {
            return rc;
        }
        let buffers = &mut (*conf.cast::<LocConf>()).lines.zstd_buffers;
        // The error below shows the size as it is in the configuration.
        let ngx_bufs_t { num, size } = *buffers;
        buffers.size = size.max(MIN_BUFFER_SIZE);
        // The merge looks at the other limits: it knows zstd_buffers_unsafe, and sees a
        // value that comes from above too.
        if Buffers::new(num as usize, buffers.size) == Buffers::Impossible {
            return refuse(
                cf,
                format_args!(
                    "\"zstd_buffers\" asks for {num} buffers of {size} bytes, which is more \
                     than any memory"
                ),
            );
        }
    }
    ptr::null_mut()
}

/// `zstd_bypass_vary <header>`.
unsafe extern "C" fn set_bypass_vary(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_zstd_level(). The argument lives as long as the configuration.
    unsafe {
        let header = &mut (*conf.cast::<LocConf>()).lines.zstd_bypass_vary;
        if !header.is_empty() {
            return DUPLICATE;
        }
        let value = arguments(cf)[0];
        if let Err(problem) = header_name(value.as_bytes()) {
            return problem.as_ptr().cast_mut();
        }
        *header = value;
    }
    ptr::null_mut()
}

/// `zstd_dict_strict_path on | off` and `zstd_dcz_dict_trust_hashes on | off`.
unsafe extern "C" fn set_dictionary_flag(
    cf: *mut ngx_conf_t,
    command: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_zstd_level(), but with the MainConf. The offset is that of a flag.
    unsafe {
        let rc = ngx_conf_set_flag_slot(cf, command, conf);
        if !rc.is_null() || *conf.byte_add((*command).offset).cast::<ngx_flag_t>() == 0 {
            return rc;
        }
        let line = if (*command).offset == offset_of!(MainConf, strict_path) {
            DictionaryLine::StrictPath
        } else {
            DictionaryLine::TrustHashes
        };
        match read_dictionary(cf, line) {
            Ok(()) => ptr::null_mut(),
            Err(problem) => refuse(cf, format_args!("{problem}")),
        }
    }
}

/// `zstd_dcz_dict_file <path> [<SHA-256>]`, of which a block can have several.
unsafe extern "C" fn set_dictionary(
    cf: *mut ngx_conf_t,
    _: *mut ngx_command_t,
    conf: *mut c_void,
) -> *mut c_char {
    // SAFETY: as in set_zstd_level(), with one argument or two. The list and the arguments
    // live as long as the configuration.
    unsafe {
        let lines = &mut (*conf.cast::<LocConf>()).lines;
        let list = &mut lines.zstd_dictionaries;
        let arguments = arguments(cf);
        let mut file = DictionaryFile {
            path: arguments[0],
            hash: arguments
                .get(1)
                .copied()
                .unwrap_or(const { ngx_str_t::empty() }),
        };
        if ngx_conf_full_name((*cf).cycle, &mut file.path, 1) != NGX_OK as ngx_int_t {
            return NGX_CONF_ERROR;
        }
        if let Err(problem) = read_dictionary(cf, DictionaryLine::File(&file, &mut lines.zstd_read))
        {
            return refuse(cf, format_args!("{problem}"));
        }
        if list.is_null() {
            *list = ngx_array_create((*cf).pool, 2, size_of::<DictionaryFile>());
        }
        if list.is_null() {
            return NGX_CONF_ERROR;
        }
        let place: *mut DictionaryFile = ngx_array_push(*list).cast();
        if place.is_null() {
            return NGX_CONF_ERROR;
        }
        place.write(file);
    }
    ptr::null_mut()
}

#[unsafe(no_mangle)]
pub static mut ngx_http_autocompress_legacy_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    commands: (&raw mut COMMANDS).cast(),
    type_: NGX_HTTP_MODULE as _,
    init_module: Some(init_module),
    ..ngx_module_t::default()
};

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

/// This value in the memory of the configuration, or null if there is none.
///
/// # Safety
/// `cf` must be live.
unsafe fn store<T>(cf: *mut ngx_conf_t, value: T) -> *mut c_void {
    const { assert!(align_of::<T>() <= align_of::<usize>()) }
    // SAFETY: see above. nginx aligns for a pointer, which is enough for T.
    unsafe {
        let place: *mut T = ngx_palloc((*cf).pool, size_of::<T>()).cast();
        if !place.is_null() {
            place.write(value);
        }
        place.cast()
    }
}

unsafe extern "C" fn create_main_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    let conf = MainConf {
        dictionary: ngx_str_t::empty(),
        dictionary_unsafe: NGX_CONF_UNSET,
        store: ptr::null_mut(),
        dictionary_left_out: false,
        strict_path: NGX_CONF_UNSET,
        trust_hashes: NGX_CONF_UNSET,
        brotli_elsewhere: false,
        zstd_elsewhere: false,
        gzip_filter: None,
        external_filters: [None; 2],
        suppressed_filters: [false; 3],
        external_policy: ExternalPolicy::default(),
        unsupported_filter: None,
        ignored: Tuning::NONE,
        limited: Tuning::NONE,
    };
    // SAFETY: nginx passes a live configuration.
    unsafe { store(cf, conf) }
}

unsafe extern "C" fn create_loc_conf(cf: *mut ngx_conf_t) -> *mut c_void {
    let conf = LocConf {
        lines: NOTHING,
        settings: Settings::DEFAULT,
        external_enables: [None; 2],
    };
    // SAFETY: as in create_main_conf().
    unsafe { store(cf, conf) }
}

/// # Safety
/// `cf` must be live and inside the http block.
unsafe fn main_conf(cf: *mut ngx_conf_t) -> *mut MainConf {
    // SAFETY: see above; the context belongs to a block in this cycle.
    unsafe { main_conf_in((*cf).ctx.cast()) }
}

/// # Safety
/// `ctx` must be a live context for a block inside http.
unsafe fn main_conf_in(ctx: *const ngx_http_conf_ctx_t) -> *mut MainConf {
    // SAFETY: see above; every http block has this entry, from create_main_conf().
    unsafe {
        let place = (*ctx).main_conf;
        (*place.add(ngx_http_autocompress_legacy_module.ctx_index)).cast()
    }
}

/// The modules of the configuration that nginx is reading, in its order.
///
/// # Safety
/// `cf` must be live for as long as the result.
unsafe fn modules<'a>(cf: *mut ngx_conf_t) -> impl Iterator<Item = &'a ngx_module_t> {
    // SAFETY: see above; the list ends with a null pointer, and nginx does not add to it
    // once it reads the http block.
    unsafe {
        let list = (*(*cf).cycle).modules;
        (0..).map_while(move |place| (*list.add(place)).as_ref())
    }
}

/// The entries of a module's directive table.
///
/// # Safety
/// The module must be one that nginx has loaded, and not be this one.
pub unsafe fn commands(module: &ngx_module_t) -> impl Iterator<Item = &ngx_command_t> {
    let table = module.commands;
    // SAFETY: see above; an empty name ends the table, if there is one.
    (0..).map_while(move |place| unsafe {
        if table.is_null() {
            return None;
        }
        let command = &*table.add(place);
        (!command.name.is_empty()).then_some(command)
    })
}

/// Another http module that has one of these directives.
///
/// # Safety
/// As for `modules()`.
unsafe fn owner<'a>(cf: *mut ngx_conf_t, claimed: &[ngx_command_t]) -> Option<&'a ngx_module_t> {
    let own = &raw const ngx_http_autocompress_legacy_module;
    let known = |name: &[u8]| claimed.iter().any(|c| c.name.as_bytes() == name);
    // SAFETY: see above.
    unsafe {
        modules(cf)
            .filter(|module| !ptr::eq(*module, own) && module.type_ == NGX_HTTP_MODULE)
            .find(|module| commands(module).any(|command| known(command.name.as_bytes())))
    }
}

/// A typed slot advertised by a known filter's location directive.
#[derive(Clone, Copy)]
struct DirectiveSlot<T> {
    index: usize,
    offset: usize,
    value: PhantomData<T>,
}

type EnableSlot = DirectiveSlot<ngx_flag_t>;

/// A location directive whose offset and setter belong to a known filter.
///
/// # Safety
/// `module` must be a live nginx module, and a matching setter must write T at the offset.
unsafe fn slot<T>(
    module: &ngx_module_t,
    name: &str,
    matches: impl Fn(&ngx_command_t) -> bool,
) -> Option<DirectiveSlot<T>> {
    // SAFETY: see above. The command must use the location config and expected setter.
    unsafe { commands(module) }
        .find(|command| {
            command.name.as_bytes() == name.as_bytes()
                && command.conf == NGX_HTTP_LOC_CONF_OFFSET
                && command.offset % align_of::<T>() == 0
                && matches(command)
        })
        .map(|command| DirectiveSlot {
            index: module.ctx_index,
            offset: command.offset,
            value: PhantomData,
        })
}

impl EnableSlot {
    /// # Safety
    /// `module` must be a live copy of the named Brotli or Zstd filter module.
    unsafe fn find(module: &ngx_module_t, name: &str) -> Option<Self> {
        // SAFETY: see above. The matching descriptors store a flag at the given offset.
        unsafe {
            slot::<ngx_flag_t>(module, name, |command| {
                command.type_ & NGX_CONF_FLAG != 0
                    && command.set.is_some_and(|set| {
                        ptr::fn_addr_eq(set, ngx_conf_set_flag_slot as Handler)
                            || descriptor::zstd_wrapper_matches(
                                name,
                                command.offset,
                                command.type_ == BLOCKS | NGX_HTTP_LIF_CONF | NGX_CONF_FLAG,
                                command.post.is_null(),
                            )
                    })
            })
        }
    }
}

impl<T> DirectiveSlot<T> {
    /// # Safety
    /// `location` must be the loc_conf array of a live block of the same configuration.
    unsafe fn at(self, location: *mut *mut c_void) -> Option<NonNull<T>> {
        // SAFETY: nginx indexed this array before reading the block, and allocated the slot
        // in this filter's own configuration. A missing configuration has no slot.
        unsafe {
            let conf = NonNull::new(*location.add(self.index))?;
            Some(conf.byte_add(self.offset).cast())
        }
    }
}

/// The prefix of ngx_http_zstd_loc_conf_t through bypass_vary in standalone Zstd 9847dddf.
#[repr(C)]
struct ZstdPolicyPrefix {
    enable: ngx_flag_t,
    level: ngx_int_t,
    min_length: isize,
    max_length: isize,
    target_cblock_size: isize,
    window_log: ngx_int_t,
    long_mode: ngx_flag_t,
    max_cctx_memory: isize,
    dcz_window_cap: ngx_int_t,
    bypass: *mut ngx_array_t,
    bypass_vary: ngx_str_t,
}

/// Standalone settings used by the automatic eligibility rules. The original filter still
/// parses, validates and inherits its directives for legacy mode.
#[derive(Default)]
struct ExternalPolicy {
    br_min_length: Option<DirectiveSlot<isize>>,
    br_types: Option<DirectiveSlot<*mut ngx_array_t>>,
    zstd_min_length: Option<DirectiveSlot<isize>>,
    zstd_max_length: Option<DirectiveSlot<isize>>,
    zstd_types: Option<DirectiveSlot<*mut ngx_array_t>>,
    zstd_bypass: Option<DirectiveSlot<*mut ngx_array_t>>,
    zstd_bypass_vary: Option<DirectiveSlot<ngx_str_t>>,
}

impl ExternalPolicy {
    /// # Safety
    /// `module` is the recognized standalone Brotli or Zstd filter named by `coding`.
    unsafe fn capture(&mut self, module: &ngx_module_t, coding: &str) {
        let matches = |set: Handler| {
            move |command: &ngx_command_t| command.set.is_some_and(|f| ptr::fn_addr_eq(f, set))
        };
        // SAFETY: see above. The standard setters store the listed types. Zstd's
        // validated bypass Vary setter stores an ngx_str_t at its advertised offset.
        unsafe {
            if coding == "brotli" {
                self.br_min_length =
                    slot::<isize>(module, "brotli_min_length", matches(ngx_conf_set_size_slot));
                self.br_types =
                    slot::<*mut ngx_array_t>(module, "brotli_types", matches(ngx_http_types_slot));
            } else {
                self.zstd_min_length =
                    slot::<isize>(module, "zstd_min_length", matches(ngx_conf_set_size_slot));
                self.zstd_max_length =
                    slot::<isize>(module, "zstd_max_length", matches(ngx_conf_set_size_slot));
                self.zstd_types =
                    slot::<*mut ngx_array_t>(module, "zstd_types", matches(ngx_http_types_slot));
                self.zstd_bypass = slot::<*mut ngx_array_t>(
                    module,
                    "zstd_bypass",
                    matches(ngx_http_set_predicate_slot),
                );
                self.zstd_bypass_vary = slot::<ngx_str_t>(module, "zstd_bypass_vary", |command| {
                    // The pinned setter writes the struct field directly, ignoring cmd->offset.
                    // Require both pinned offsets and a setter from the same loaded image.
                    descriptor::bypass_vary_matches(
                        self.zstd_bypass.map(|slot| slot.offset),
                        command.offset,
                        (
                            offset_of!(ZstdPolicyPrefix, bypass),
                            offset_of!(ZstdPolicyPrefix, bypass_vary),
                        ),
                        command.type_ == BLOCKS | NGX_CONF_TAKE1,
                        command.post.is_null(),
                        || {
                            let module_start =
                                Source::file(ptr::from_ref(module)).map(|(_, start)| start);
                            command
                                .set
                                .and_then(|set| Source::file(set as *const c_void))
                                .is_some_and(|(_, setter_start)| Some(setter_start) == module_start)
                        },
                    )
                });
            }
        }
    }

    /// # Safety
    /// `location` is live in the same cycle, before the standalone modules merge it.
    unsafe fn read(&self, location: *mut *mut c_void, lines: &mut Lines) {
        // SAFETY: see above. Each field uses the same type as its directive slot.
        unsafe fn copy<T: Copy>(
            slot: Option<DirectiveSlot<T>>,
            location: *mut *mut c_void,
            value: &mut T,
        ) {
            if let Some(slot) = slot.and_then(|slot| unsafe { slot.at(location) }) {
                *value = unsafe { slot.as_ptr().read() };
            }
        }
        // SAFETY: see above; capture() recorded types for these exact fields.
        unsafe {
            copy(self.br_min_length, location, &mut lines.brotli_min_length);
            copy(self.br_types, location, &mut lines.brotli_types);
            copy(self.zstd_min_length, location, &mut lines.zstd_min_length);
            copy(self.zstd_max_length, location, &mut lines.zstd_max_length);
            copy(self.zstd_types, location, &mut lines.zstd_types);
            copy(self.zstd_bypass, location, &mut lines.zstd_bypass);
            copy(self.zstd_bypass_vary, location, &mut lines.zstd_bypass_vary);
        }
    }
}

/// Which codecs are available to the automatic selector with standalone filters present.
///
/// # Safety
/// As for `settings()`.
pub unsafe fn recognized_filters(cf: *mut ngx_conf_t) -> [bool; 2] {
    // SAFETY: see above; main_conf is live and lookup completed in preconfiguration.
    unsafe { (*main_conf(cf)).external_filters.map(|slot| slot.is_some()) }
}

/// Disable dynamic filters in one automatic block, after all merges have finished.
///
/// # Safety
/// `cf` and `location` must come from the same live cycle in postconfiguration.
pub unsafe fn suppress(cf: *mut ngx_conf_t, location: *mut *mut c_void) -> Option<()> {
    // SAFETY: see above. The indexes and offsets are from this cycle. No request in the
    // new cycle can see these writes before nginx finishes installing the configuration.
    unsafe {
        let main = &mut *main_conf(cf);
        if let Some(name) = main.unsupported_filter {
            refuse(
                cf,
                format_args!("autocompress: cannot suppress {name} in this configuration"),
            );
            return None;
        }
        for (filter, suppressed) in [main.gzip_filter]
            .into_iter()
            .chain(main.external_filters)
            .zip(&mut main.suppressed_filters)
        {
            if let Some(filter) = filter {
                let flag = filter.at(location)?;
                *suppressed |= flag.as_ptr().replace(0) == 1;
            }
        }
    }
    Some(())
}

const GZIP_FILTER: &str = "ngx_http_gzip_filter_module";
const BROTLI_FILTER: &str = "ngx_http_brotli_filter_module";
const ZSTD_FILTER: &str = "ngx_http_zstd_filter_module";

/// nginx calls this once when committing a new cycle, before starting its workers.
/// The configuration tester reaches the same callback but does not apply the cycle.
unsafe extern "C" fn init_module(cycle: *mut ngx_cycle_t) -> ngx_int_t {
    // SAFETY: nginx passes the live cycle and installed log. The http slot is null
    // when the configuration has no http block.
    unsafe {
        if ngx_test_config == 0 {
            let ctx = *(*cycle).conf_ctx.add(ngx_http_module.index);
            if !ctx.is_null() {
                let main = &*main_conf_in(ctx.cast());
                for (name, suppressed) in [GZIP_FILTER, BROTLI_FILTER, ZSTD_FILTER]
                    .into_iter()
                    .zip(main.suppressed_filters)
                {
                    if suppressed {
                        ngx_log_error!(
                            NGX_LOG_NOTICE,
                            (*cycle).log,
                            "autocompress: {name} dynamic compression is disabled where \
                             autocompress on applies"
                        );
                    }
                }
            }
        }
    }
    NGX_OK as ngx_int_t
}

/// What dladdr() says about an address.
#[repr(C)]
struct DlInfo {
    file: *const c_char,
    start: *mut c_void,
    symbol: *const c_char,
    address: *mut c_void,
}

unsafe extern "C" {
    fn dladdr(address: *const c_void, info: *mut DlInfo) -> c_int;
}

/// Where a module comes from, to tell the user how to be rid of it.
struct Source<'a>(&'a ngx_module_t);

impl Source<'_> {
    /// The file that has this address in it, and where that starts.
    fn file<T>(address: *const T) -> Option<(*const c_char, *mut c_void)> {
        let mut info = DlInfo {
            file: ptr::null(),
            start: ptr::null_mut(),
            symbol: ptr::null(),
            address: ptr::null_mut(),
        };
        // SAFETY: it takes any address, and fills in the structure if it returns no 0.
        let found = unsafe { dladdr(address.cast(), &mut info) } != 0;
        (found && !info.file.is_null()).then_some((info.file, info.start))
    }
}

impl fmt::Display for Source<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let nginx = Self::file(&raw const ngx_http_core_module);
        match Self::file(ptr::from_ref(self.0)) {
            Some((_, start)) if nginx.is_some_and(|nginx| nginx.1 == start) => {
                f.write_str("which is built into this nginx")
            }
            Some((file, _)) => {
                // SAFETY: the file is loaded, and so its name is there.
                let file = unsafe { CStr::from_ptr(file) }.to_string_lossy();
                write!(f, "remove the load_module line of \"{file}\"")
            }
            None => f.write_str("remove its load_module line"),
        }
    }
}

/// Decides which names are ours, before nginx reads the http block.
///
/// # Safety
/// Only for the module's preconfiguration callback, with its live configuration.
unsafe fn take_names(cf: *mut ngx_conf_t) -> Option<()> {
    // SAFETY: see above. nginx reads its configuration in one thread, and looks at the
    // commands only between two calls. Every module in its list has a name.
    unsafe {
        let main = main_conf(cf);
        let commands = &raw mut COMMANDS;
        (*commands).fill(ngx_command_t::empty());
        let mut free = (*commands).iter_mut();
        let mut notice = String::new();
        for (coding, own, variables, elsewhere) in [
            (
                "brotli",
                &BROTLI[..],
                &BROTLI_VARIABLES[..],
                &raw mut (*main).brotli_elsewhere,
            ),
            (
                "zstd",
                &ZSTD[..],
                &ZSTD_VARIABLES[..],
                &raw mut (*main).zstd_elsewhere,
            ),
        ] {
            if let Some(owner) = owner(cf, own) {
                *elsewhere = true;
                let name = CStr::from_ptr(owner.name).to_string_lossy();
                let end = if notice.is_empty() { "" } else { "; " };
                notice += &format!(
                    "{end}the \"{coding}\" directives go to {name}, {}",
                    Source(owner)
                );
                continue;
            }
            // In this order: a zip takes from its first one before it sees the second one end.
            for (command, place) in own.iter().zip(free.by_ref()) {
                *place = *command;
            }
            for (mut name, shown) in variables.iter().copied() {
                let variable =
                    ngx_http_add_variable(cf, &mut name, NGX_HTTP_VAR_NOCACHEABLE).as_mut()?;
                match shown {
                    Shown::Response(shown) => {
                        variable.get_handler = Some(old_variable);
                        variable.data = shown as usize;
                    }
                    Shown::DictionariesHashed => variable.get_handler = Some(dictionaries_hashed),
                    Shown::DictionaryHit => variable.get_handler = Some(dictionary_hit),
                }
            }
        }
        if !notice.is_empty() {
            ngx_conf_log_error!(NGX_LOG_NOTICE, cf, "autocompress: {notice}");
        }

        // Only then are gzip's settings not merged yet when this module reads them.
        let own = &raw const ngx_http_autocompress_legacy_module;
        let gzip = &raw const ngx_http_gzip_filter_module;
        let first = modules(cf).find(|module| ptr::eq(*module, own) || ptr::eq(*module, gzip));
        if !first.is_some_and(|module| ptr::eq(module, own)) {
            refuse(
                cf,
                format_args!(
                    "autocompress: this nginx has its gzip module in another place, so \"gzip \
                     off\" cannot be seen"
                ),
            );
            return None;
        }
        // Another module can have its handler in the entry: from its own preconfiguration, if
        // that ran first, or from the configuration before a reload.
        (*main).gzip_filter = slot(&*gzip, "gzip", |command| {
            stores_like(cf, command, ngx_conf_set_flag_slot)
        });
        if (*main).gzip_filter.is_none() {
            (*main).unsupported_filter = Some(GZIP_FILTER);
        }
        let mut after_legacy = false;
        for module in modules(cf).filter(|module| module.type_ == NGX_HTTP_MODULE) {
            if ptr::eq(module, own) {
                after_legacy = true;
            }
            let name = CStr::from_ptr(module.name);
            let (index, directive, name) = match name.to_str() {
                Ok(BROTLI_FILTER) => (0, "brotli", BROTLI_FILTER),
                Ok(ZSTD_FILTER) => (1, "zstd", ZSTD_FILTER),
                _ => continue,
            };
            // Before the merge we can tell an explicit `off` from the default, as for gzip.
            let slot = if after_legacy {
                EnableSlot::find(module, directive)
            } else {
                None
            };
            (*main).external_filters[index] = slot;
            if slot.is_some() {
                (*main).external_policy.capture(module, directive);
            } else {
                (*main).unsupported_filter = Some(name);
            }
        }
    }
    Some(())
}

unsafe extern "C" fn preconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: this is the preconfiguration callback, with a live configuration.
    match unsafe { take_names(cf) } {
        Some(()) => NGX_OK as ngx_int_t,
        None => NGX_ERROR as ngx_int_t,
    }
}

/// `$zstd_dcz_dicts_hashed`: of the configuration that the request has.
unsafe extern "C" fn dictionaries_hashed(
    r: *mut ngx_http_request_t,
    value: *mut ngx_http_variable_value_t,
    _: usize,
) -> ngx_int_t {
    // SAFETY: nginx passes a live request and the variable to fill in. Every http block has
    // this module's MainConf, and nothing changes its Store once requests come.
    unsafe {
        let place = (*ptr::addr_of!(ngx_http_autocompress_legacy_module)).ctx_index;
        let main: *const MainConf = (*(*r).main_conf.add(place)).cast();
        let hashed = (*main).store.as_ref().map_or(0, Store::hashed);
        answer(r, value, Some(hashed))
    }
}

/// Runs when nginx has read the http block, just before it merges the blocks in it.
unsafe extern "C" fn init_main_conf(cf: *mut ngx_conf_t, main: *mut c_void) -> *mut c_char {
    // SAFETY: nginx passes a live configuration, now in the http block itself, and this
    // module's entry from create_main_conf(). The one for blocks is from create_loc_conf().
    unsafe {
        let main = &mut *main.cast::<MainConf>();
        if !main.dictionary.is_empty() {
            if main.dictionary_unsafe != 1 {
                return refuse(
                    cf,
                    format_args!(
                        "\"zstd_dict_file\" produces a non-standard \"Content-Encoding: zstd\" \
                         response that only clients sharing the dictionary can decode and that \
                         is not negotiated per RFC 9842 (dcz). Set \"zstd_dict_file_unsafe \
                         on;\" to acknowledge you control both ends (and key any shared cache \
                         accordingly), or remove \"zstd_dict_file\""
                    ),
                );
            }
            if ngx_conf_full_name((*cf).cycle, &mut main.dictionary, 1) != NGX_OK as ngx_int_t {
                return NGX_CONF_ERROR;
            }
        }
        let conf = current_conf(cf, &raw const ngx_http_autocompress_legacy_module);
        let conf = &mut *conf.cast::<LocConf>();
        let mut above = Settings::DEFAULT;
        above.brotli.elsewhere = main.brotli_elsewhere;
        above.zstd.elsewhere = main.zstd_elsewhere;
        above.zstd.dictionary = main.dictionary;
        // nginx never merges the http block itself: it is only a parent.
        let Some(gzip) = GzipLines::read(cf) else {
            return NGX_CONF_ERROR;
        };
        let ctx: *const ngx_http_conf_ctx_t = (*cf).ctx.cast();
        main.external_policy.read((*ctx).loc_conf, &mut conf.lines);
        conf.settings = above.inside(&conf.lines, &gzip);
    }
    ptr::null_mut()
}

unsafe extern "C" fn merge_loc_conf(
    cf: *mut ngx_conf_t,
    parent: *mut c_void,
    child: *mut c_void,
) -> *mut c_char {
    // Angie merges some blocks of its own with themselves, see merge() in lib.rs. Nothing
    // is set in them.
    if ptr::eq(parent, child) {
        return ptr::null_mut();
    }
    // SAFETY: nginx passes a live configuration and two of this module, not the same, from
    // create_loc_conf().
    match unsafe { merge(cf, &mut *parent.cast(), &mut *child.cast()) } {
        Some(()) => ptr::null_mut(),
        None => NGX_CONF_ERROR,
    }
}

/// Whether `zstd_buffers` asks for too much, whatever block it comes from.
///
/// # Safety
/// `cf` must be live.
unsafe fn check_buffers(cf: *mut ngx_conf_t, zstd: &Zstd) -> Option<()> {
    let ngx_bufs_t { num, size } = zstd.buffers.value;
    let (level, total, end) = match Buffers::new(num as usize, size) {
        // set_zstd_buffers() has refused what is impossible.
        Buffers::Fine | Buffers::Impossible => return Some(()),
        Buffers::Large(total) => (NGX_LOG_WARN, total, ""),
        Buffers::Excessive(total) if zstd.buffers_unsafe.value => (NGX_LOG_WARN, total, ""),
        Buffers::Excessive(total) => (
            NGX_LOG_EMERG,
            total,
            "; lower it, or set \"zstd_buffers_unsafe on\" if you mean it",
        ),
    };
    ngx_conf_log_error!(
        level,
        cf,
        "\"zstd_buffers\" allows {num} buffers of {size} bytes, {total} bytes for every \
         response{end}"
    );
    (level != NGX_LOG_EMERG).then_some(())
}

unsafe extern "C" {
    fn autocompress_has_xff_variable() -> ngx_uint_t;
}

/// nginx can parse headers with the default or SNI server's options before selecting the
/// request's named server. Its peers on the same address and port can therefore allow aliases.
unsafe fn listener_accepts_underscores(
    main: &ngx_http_core_main_conf_t,
    server: *mut ngx_http_core_srv_conf_t,
) -> bool {
    let allows = |server: &ngx_http_core_srv_conf_t| {
        server.underscores_in_headers != 0 || server.ignore_invalid_headers == 0
    };
    // SAFETY: configuration merge runs before nginx builds its optimized listeners.
    unsafe {
        allows(&*server)
            || main.ports.as_ref().is_some_and(|ports| {
                ports
                    .as_slice::<ngx_http_conf_port_t>()
                    .iter()
                    .flat_map(|port| port.addrs.as_slice::<ngx_http_conf_addr_t>())
                    .any(|address| {
                        let servers = address.servers.as_slice::<*mut ngx_http_core_srv_conf_t>();
                        servers.contains(&server) && servers.iter().any(|peer| allows(&**peer))
                    })
            })
    }
}

/// Whether cache reuse needs a wildcard Vary because a direct bypass dependency is uncovered.
/// `adaptive` is an active `autocompress_bypass` that can share the legacy Vary setting.
///
/// # Safety
/// `cf` and the settings must be live.
pub unsafe fn check_bypass(
    cf: *mut ngx_conf_t,
    zstd: &Zstd,
    adaptive: Option<*mut ngx_array_t>,
) -> bool {
    let header = &zstd.bypass_vary.value;
    // SAFETY: see above; ngx_http_set_predicate_slot() makes this list, of these.
    unsafe {
        let conditions = zstd.bypass.value.as_ref();
        let conditions =
            conditions.map_or(&[][..], |list| list.as_slice::<ngx_http_complex_value_t>());
        if conditions.is_empty() && !header.is_empty() && adaptive.is_none() {
            ngx_conf_log_error!(
                NGX_LOG_WARN,
                cf,
                "\"zstd_bypass_vary {header}\" does nothing without \"zstd_bypass\""
            );
        }
        if conditions.is_empty() && (header.is_empty() || adaptive.is_none()) {
            return false;
        }
        let context = (*cf).ctx.cast::<ngx_http_conf_ctx_t>();
        let core = ngx_http_core_module.ctx_index;
        let server = (*(*context).srv_conf.add(core)).cast::<ngx_http_core_srv_conf_t>();
        let main = &*(*(*context).main_conf.add(core)).cast::<ngx_http_core_main_conf_t>();
        let underscore_aliases =
            header.as_bytes().contains(&b'-') && listener_accepts_underscores(main, server);
        let dedicated_xff = autocompress_has_xff_variable() != 0;
        // nginx tries a strong exact handler, then the longest matching prefix.
        // A weak or empty exact registration can still resolve to a native prefix handler.
        let exact = (*main.variables_keys).keys.as_slice::<ngx_hash_key_t>();
        let prefixes = main.prefix_variables.as_slice::<ngx_http_variable_t>();
        let custom = |name: &[u8], prefix_len: usize| {
            exact.iter().any(|key| {
                if !key.key.as_bytes().eq_ignore_ascii_case(name) {
                    return false;
                }
                let variable = &*key.value.cast::<ngx_http_variable_t>();
                variable.get_handler.is_some() && variable.flags & nginx_sys::NGX_HTTP_VAR_WEAK == 0
            }) || prefixes.iter().any(|variable| {
                let prefix = variable.name.as_bytes();
                prefix.len() > prefix_len
                    && name
                        .get(..prefix.len())
                        .is_some_and(|n| n.eq_ignore_ascii_case(prefix))
            })
        };
        let uncovered = |condition: &ngx_http_complex_value_t| {
            has_uncovered_header(
                condition.value.as_bytes(),
                header.as_bytes(),
                underscore_aliases,
                dedicated_xff,
                custom,
            )
        };
        if conditions.iter().any(uncovered) {
            ngx_conf_log_error!(
                NGX_LOG_WARN,
                cf,
                "\"zstd_bypass\" depends on a header of the client not covered by \
                 \"zstd_bypass_vary\". Responses subject to this bypass use \"Vary: *\"."
            );
            return true;
        }
        // A standalone autocompress_bypass without legacy settings keeps its existing cache policy.
        let uses_legacy_vary = !conditions.is_empty() || !header.is_empty();
        let uncovered_adaptive = uses_legacy_vary
            && adaptive.is_some_and(|list| {
                (*list)
                    .as_slice::<ngx_http_complex_value_t>()
                    .iter()
                    .any(uncovered)
            });
        if uncovered_adaptive {
            ngx_conf_log_error!(
                NGX_LOG_WARN,
                cf,
                "\"autocompress_bypass\" depends on a header of the client not covered by \
                 \"zstd_bypass_vary\". Responses subject to this bypass use \"Vary: *\"."
            );
        }
        uncovered_adaptive
    }
}

/// The types that zstd compresses if there is no `zstd_types`. An empty name ends the list.
static mut ZSTD_TYPES: [ngx_str_t; 23] = [
    ngx_string!("text/html"),
    ngx_string!("text/plain"),
    ngx_string!("text/css"),
    ngx_string!("text/csv"),
    ngx_string!("application/json"),
    ngx_string!("application/x-ndjson"),
    ngx_string!("application/json-seq"),
    ngx_string!("application/javascript"),
    ngx_string!("text/xml"),
    ngx_string!("application/xml"),
    ngx_string!("application/xml+rss"),
    ngx_string!("text/javascript"),
    ngx_string!("image/svg+xml"),
    ngx_string!("application/atom+xml"),
    ngx_string!("application/ld+json"),
    ngx_string!("application/manifest+json"),
    ngx_string!("application/problem+json"),
    ngx_string!("application/rss+xml"),
    ngx_string!("application/vnd.api+json"),
    ngx_string!("application/xhtml+xml"),
    ngx_string!("application/wasm"),
    ngx_string!("text/wgsl"),
    ngx_str_t::empty(),
];

/// # Safety
/// `cf` must be live and in the block of `conf`, and `prev` must be of the block around it.
unsafe fn merge(cf: *mut ngx_conf_t, prev: &mut LocConf, conf: &mut LocConf) -> Option<()> {
    // SAFETY: see above. The gzip module comes after this one, so its blocks are not merged.
    // The lists of types are from ngx_http_types_slot(), and the hashes are empty or from
    // an earlier call.
    unsafe {
        let gzip = GzipLines::read(cf)?;
        let ctx: *const ngx_http_conf_ctx_t = (*cf).ctx.cast();
        let main = &*main_conf(cf);
        main.external_policy.read((*ctx).loc_conf, &mut conf.lines);
        conf.settings = prev.settings.inside(&conf.lines, &gzip);
        conf.external_enables = main.external_filters.map(|slot| {
            let enable = slot?.at((*ctx).loc_conf)?;
            flag(enable.as_ptr().read())
        });
        // This puts the default types into the lines of prev, if nothing else is there, and
        // makes its hash. What the settings of prev say about directives does not change, so
        // they still say that there is none.
        for (own_types, own_hash, types, hash, defaults) in [
            (
                &mut conf.lines.brotli_types,
                &mut conf.settings.brotli.types_hash,
                &mut prev.lines.brotli_types,
                &mut prev.settings.brotli.types_hash,
                (&raw mut ngx_http_html_default_types).cast(),
            ),
            (
                &mut conf.lines.zstd_types,
                &mut conf.settings.zstd.types_hash,
                &mut prev.lines.zstd_types,
                &mut prev.settings.zstd.types_hash,
                (&raw mut ZSTD_TYPES).cast(),
            ),
        ] {
            // What inside() took over from prev: nginx fills in an empty one.
            *own_hash = Settings::DEFAULT.brotli.types_hash;
            if !ngx_http_merge_types(cf, own_types, own_hash, types, hash, defaults).is_null() {
                return None;
            }
        }
        check_buffers(cf, &conf.settings.zstd)?;

        let core = current_conf(cf, &raw const ngx_http_core_module);
        let name = &(*core.cast::<ngx_http_core_loc_conf_t>()).name;
        let Settings {
            gzip, brotli, zstd, ..
        } = &conf.settings;
        ngx_conf_log_error!(NGX_LOG_DEBUG, cf, "autocompress: block \"{name}\": {gzip}");
        ngx_conf_log_error!(
            NGX_LOG_DEBUG,
            cf,
            "autocompress: block \"{name}\": {brotli}"
        );
        ngx_conf_log_error!(NGX_LOG_DEBUG, cf, "autocompress: block \"{name}\": {zstd}");
    }
    Some(())
}

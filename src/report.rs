// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! What holds in each server and location, for `AUTOCOMPRESS_REPORT=1 nginx -t`: one JSON object
//! on each line of stdout. docs/README.md describes the format.
//!
//! merge() in src/lib.rs records a block once its settings are final. init_module() prints
//! them all: nginx gets there only with a configuration that it takes.

mod json;

use core::cell::Cell;
use core::ffi::{CStr, c_void};
use core::mem::size_of;
use core::ptr;
use std::env;
use std::fs::File;
use std::io::{self, Write as _};
use std::os::fd::AsFd as _;

use nginx_sys::{
    NGX_CONF_UNSET, NGX_HTTP_LOC_CONF_OFFSET, NGX_HTTP_MODULE, ngx_array_t, ngx_conf_t, ngx_flag_t,
    ngx_http_conf_ctx_t, ngx_http_core_loc_conf_t, ngx_http_core_module, ngx_http_core_srv_conf_t,
    ngx_http_location_queue_t, ngx_module_t, ngx_palloc, ngx_queue_t, ngx_str_t, ngx_test_config,
    ngx_uint_t,
};

use crate::choose::Coding;
use crate::legacy::values::{Origin, Set};
use crate::legacy::{self, Settings, ngx_http_autocompress_legacy_module};
use crate::ngx_http_autocompress_filter_module as AUTOCOMPRESS_MODULE;
use crate::static_files::ngx_http_autocompress_static_module as STATIC_MODULE;
use crate::{
    Codings, Directives, LocConf, Mode, SrvConf, UNSET_LIST, built_in, current_conf, has_dcb,
};

unsafe extern "C" {
    /// In src/request.c.
    fn autocompress_regex_location(conf: *const ngx_http_core_loc_conf_t) -> ngx_uint_t;
}

/// The environment variable. Empty and `0` are no.
const VARIABLE: &str = "AUTOCOMPRESS_REPORT";

/// Whether this is a configuration test whose user wants the report.
pub fn wanted() -> bool {
    // SAFETY: nginx sets this once, when it reads its command line.
    let test = unsafe { ngx_test_config } != 0;
    test && env::var_os(VARIABLE).is_some_and(|value| !value.is_empty() && value != "0")
}

/// Which directives of this module are in the block itself. `Directives::inherit()` then
/// makes that impossible to see.
#[derive(Clone, Copy)]
pub struct Written {
    autocompress: bool,
    codings: bool,
    decompress: bool,
}

impl Written {
    pub fn new(own: &Directives) -> Self {
        Self {
            autocompress: own.autocompress != NGX_CONF_UNSET,
            codings: own.codings.is_some(),
            decompress: own.decompress != NGX_CONF_UNSET,
        }
    }
}

/// The name of a location, and how nginx compares it.
#[derive(Clone, Copy)]
struct Place {
    name: ngx_str_t,
    matching: &'static str,
}

/// A block, and the one that was recorded before it.
pub struct Entry {
    next: *const Entry,
    conf: *const LocConf,
    core: *const ngx_http_core_loc_conf_t,
    server: *const ngx_http_core_srv_conf_t,
    /// None for the server itself, and for an `if` there.
    place: Option<Place>,
    block: &'static str,
    autocompress: Origin,
    codings_from: Origin,
    decompress: Origin,
    /// Preferred first.
    codings: Codings,
    /// Why the others are not there, in the order of `NAMES`.
    excluded: [Option<&'static str>; NAMES.len()],
    /// The block's array of module configurations.
    location: *mut *mut c_void,
    /// What `gzip_static` says. The static module takes that over when it merges, after this.
    gzip_static: &'static str,
    /// Whether the server has one.
    cpu_budget: bool,
    /// Set by settle().
    settled: Cell<Option<Settled>>,
}

/// What is final only when nginx has merged the blocks of all modules.
#[derive(Clone, Copy)]
struct Settled {
    brotli_static: &'static str,
    zstd_static: &'static str,
    /// None if another module has the directive.
    dictionary_bypass: Option<bool>,
    /// In the order of `FILTERS`.
    filters: [&'static str; FILTERS.len()],
    /// Whether nginx has the module whose compression policy this one obeys.
    cache_turbo: bool,
}

/// The dynamic filters that autocompress takes over, with their enabling directives.
const FILTERS: [(&str, &str, &str); 3] = [
    ("gzip", "ngx_http_gzip_filter_module", "gzip"),
    ("brotli", "ngx_http_brotli_filter_module", "brotli"),
    ("zstd", "ngx_http_zstd_filter_module", "zstd"),
];

/// All codings that this module can give a response while it is sent.
const NAMES: [&str; 6] = ["dcz", "dcb", "zstd", "br", "gzip", "deflate"];

/// A location in nginx's list of them.
trait Listed {
    fn conf(&self) -> *const ngx_http_core_loc_conf_t;
    fn named(&self) -> bool;
    fn exact(&self) -> bool;
    fn no_regex(&self) -> bool;
}

impl Listed for ngx_http_core_loc_conf_t {
    fn conf(&self) -> *const ngx_http_core_loc_conf_t {
        self
    }
    fn named(&self) -> bool {
        self.named() != 0
    }
    fn exact(&self) -> bool {
        self.exact_match() != 0
    }
    fn no_regex(&self) -> bool {
        self.noregex() != 0
    }
}

/// In Angie a location can have several names, and its list has one of these for each. This
/// takes the place of that type for nginx, which has no such type.
#[allow(dead_code, non_camel_case_types)]
struct ngx_http_core_loc_t {
    conf: *mut ngx_http_core_loc_conf_t,
}

#[allow(dead_code)]
impl ngx_http_core_loc_t {
    fn named(&self) -> u32 {
        0
    }
    fn exact_match(&self) -> u32 {
        0
    }
    fn noregex(&self) -> u32 {
        0
    }
}

const _: () = {
    // A name from here goes before the one above, if it is there.
    #[allow(unused_imports)]
    use nginx_sys::*;

    impl Listed for ngx_http_core_loc_t {
        fn conf(&self) -> *const ngx_http_core_loc_conf_t {
            self.conf
        }
        fn named(&self) -> bool {
            self.named() != 0
        }
        fn exact(&self) -> bool {
            self.exact_match() != 0
        }
        fn no_regex(&self) -> bool {
            self.noregex() != 0
        }
    }
};

/// How nginx compares the name of this location, if it is one of `conf`. Of the two pointers,
/// which are those of the list, one is null.
///
/// # Safety
/// The other must be live, and so must `conf`.
unsafe fn matching<T: Listed>(
    exact: *const T,
    inclusive: *const T,
    conf: *const ngx_http_core_loc_conf_t,
) -> Option<&'static str> {
    // SAFETY: see above.
    let (listed, prefix) = unsafe {
        match exact.as_ref() {
            Some(listed) => (listed, false),
            None => (inclusive.as_ref()?, true),
        }
    };
    if !ptr::eq(listed.conf(), conf) {
        return None;
    }
    // SAFETY: see above.
    let regex = || unsafe { autocompress_regex_location(conf) } != 0;
    Some(if listed.named() {
        "named"
    } else if listed.exact() {
        "exact"
    } else if prefix && listed.no_regex() {
        "no-regex"
    } else if prefix {
        "prefix"
    } else if regex() {
        "regex"
    } else {
        "variable"
    })
}

/// The names of the location `conf`, which is directly inside `parent`, in their order.
///
/// # Safety
/// Both must be live, and nginx must not have sorted its lists yet.
unsafe fn places(
    parent: *const ngx_http_core_loc_conf_t,
    conf: *const ngx_http_core_loc_conf_t,
) -> Vec<Place> {
    let mut places = Vec::new();
    // SAFETY: see above. The list is a ring, and every entry but the head is the first field
    // of one of these.
    unsafe {
        let head: *const ngx_queue_t = (*parent).locations;
        if head.is_null() {
            return places;
        }
        let mut entry: *const ngx_queue_t = (*head).next;
        while entry != head {
            let listed = &*entry.cast::<ngx_http_location_queue_t>();
            if let Some(matching) = matching(listed.exact, listed.inclusive, conf) {
                let name = *listed.name;
                places.push(Place { name, matching });
            }
            entry = (*entry).next;
        }
    }
    places
}

/// Adds the block that nginx is working on to `list`. None if there is no memory.
///
/// # Safety
/// `cf` must be live and in the block of `conf`, which merge() in src/lib.rs has just finished,
/// with `prev` as the one around it. `list` must be that of this configuration.
pub unsafe fn record(
    cf: *mut ngx_conf_t,
    list: &mut *const Entry,
    prev: &LocConf,
    conf: &LocConf,
    written: Written,
) -> Option<()> {
    // SAFETY: see above. All blocks and entries live as long as the configuration.
    unsafe {
        let ctx: *const ngx_http_conf_ctx_t = (*cf).ctx.cast();
        let core: *const ngx_http_core_loc_conf_t =
            current_conf(cf, &raw const ngx_http_core_module).cast();
        let server: *const ngx_http_core_srv_conf_t =
            (*(*ctx).srv_conf.add(ngx_http_core_module.ctx_index)).cast();

        let blocks: Vec<(Option<Place>, &str)> = if (*(*server).ctx).loc_conf == (*ctx).loc_conf {
            vec![(None, "server")]
        } else {
            // One for each name of the block around this one. None in the client block that
            // Angie adds, which is not of the user.
            let mut parents: Vec<&Entry> = entries(*list)
                .filter(|entry| ptr::eq(entry.conf, prev))
                .collect();
            parents.reverse();
            let Some(parent) = parents.first() else {
                return Some(());
            };
            if (*core).noname() != 0 {
                // It has no name of its own.
                let block = if (*core).lmt_excpt() != 0 {
                    "limit_except"
                } else {
                    "if"
                };
                parents.iter().map(|parent| (parent.place, block)).collect()
            } else {
                places(parent.core, core)
                    .into_iter()
                    .map(|place| (Some(place), "location"))
                    .collect()
            }
        };

        let location = (*ctx).loc_conf;
        // A module that is built in has merged all its blocks by now.
        let gzip_static = module(cf, "ngx_http_gzip_static_module")
            .and_then(|module| directive::<ngx_uint_t>(location, module, "gzip_static"));
        // nginx has merged the server's own configuration before that of its locations.
        let own: *const SrvConf = (*(*ctx).srv_conf.add(AUTOCOMPRESS_MODULE.ctx_index)).cast();
        let cpu_budget = (*own).budget.is_set();
        let old = legacy::settings(cf);
        let recognized = legacy::recognized_filters(cf);
        let codings = codings(conf, old, recognized);
        let origin = |here: bool, above: bool| match (here, above) {
            (true, _) => Origin::Here,
            (false, true) => Origin::Above,
            (false, false) => Origin::Default,
        };
        for (place, block) in blocks {
            let new: *mut Entry = ngx_palloc((*cf).pool, size_of::<Entry>()).cast();
            if new.is_null() {
                return None;
            }
            new.write(Entry {
                next: *list,
                conf,
                core,
                server,
                place,
                block,
                autocompress: origin(
                    written.autocompress,
                    prev.own.autocompress != NGX_CONF_UNSET,
                ),
                codings_from: origin(written.codings, prev.own.codings.is_some()),
                decompress: origin(written.decompress, prev.own.decompress != NGX_CONF_UNSET),
                codings,
                excluded: excluded(conf, old, recognized, &codings),
                location,
                gzip_static: static_word(gzip_static),
                cpu_budget,
                settled: Cell::new(None),
            });
            *list = new;
        }
    }
    Some(())
}

/// All modules that nginx has, in its order.
///
/// # Safety
/// `cf` must be live.
unsafe fn modules<'a>(cf: *mut ngx_conf_t) -> impl Iterator<Item = &'a ngx_module_t> {
    // SAFETY: see above; the list ends with a null pointer.
    unsafe {
        let list = (*(*cf).cycle).modules;
        (0..).map_while(move |place| (*list.add(place)).as_ref())
    }
}

/// nginx's module of this name, if it has it.
///
/// # Safety
/// `cf` must be live.
unsafe fn module<'a>(cf: *mut ngx_conf_t, name: &str) -> Option<&'a ngx_module_t> {
    // SAFETY: see above; every module has a name.
    unsafe { modules(cf).find(|module| CStr::from_ptr(module.name).to_bytes() == name.as_bytes()) }
}

/// Whether nginx gives the directive `name` of our static module to another one, which it
/// does if that comes first.
///
/// # Safety
/// `cf` must be live.
unsafe fn taken(cf: *mut ngx_conf_t, name: &str) -> bool {
    let own = &raw const ngx_http_autocompress_legacy_module;
    // SAFETY: see above.
    unsafe {
        modules(cf)
            .take_while(|module| !ptr::eq(*module, &raw const STATIC_MODULE))
            .filter(|module| !ptr::eq(*module, own) && module.type_ == NGX_HTTP_MODULE)
            .any(|module| {
                legacy::commands(module).any(|command| command.name.as_bytes() == name.as_bytes())
            })
    }
}

/// What the location directive `name` of `module` has stored in this block.
///
/// # Safety
/// `location` must be the loc_conf array of a live block, `module` one that nginx has loaded,
/// and `T` the type that the directive stores.
unsafe fn directive<T: Copy>(
    location: *mut *mut c_void,
    module: &ngx_module_t,
    name: &str,
) -> Option<T> {
    // SAFETY: see above; nginx has allocated the configuration before it read the block.
    unsafe {
        let command = legacy::commands(module).find(|command| {
            command.name.as_bytes() == name.as_bytes() && command.conf == NGX_HTTP_LOC_CONF_OFFSET
        })?;
        let conf: *const c_void = *location.add(module.ctx_index);
        (!conf.is_null()).then(|| conf.byte_add(command.offset).cast::<T>().read())
    }
}

/// The values of the static directives, which nginx's gzip_static and ours share.
fn static_word(value: Option<ngx_uint_t>) -> &'static str {
    match value {
        Some(1) => "on",
        Some(2) => "always",
        _ => "off",
    }
}

/// Reads what the other modules have only now. Call it before the dynamic filters are turned
/// off in the blocks with `autocompress on`.
///
/// # Safety
/// `cf` and `list` must be of the same live configuration, with all its blocks merged.
pub unsafe fn settle(cf: *mut ngx_conf_t, list: *const Entry) {
    // SAFETY: see above.
    unsafe {
        let ours = (&raw const STATIC_MODULE)
            .as_ref()
            .expect("a static has an address");
        let recognized = legacy::recognized_filters(cf);
        let cache_turbo = module(cf, "ngx_http_cache_turbo_module").is_some();
        let modules = FILTERS.map(|(_, name, _)| module(cf, name));
        let [brotli_taken, zstd_taken, bypass_taken] =
            ["brotli_static", "zstd_static", "zstd_static_dict_bypass"].map(|name| taken(cf, name));
        for entry in entries(list) {
            let conf = &*entry.conf;
            let value = |name, taken| {
                if taken {
                    "other-module"
                } else {
                    static_word(directive(entry.location, ours, name))
                }
            };
            let elsewhere = [
                false,
                conf.old().brotli.elsewhere,
                conf.old().zstd.elsewhere,
            ];
            let mut filters = ["absent"; FILTERS.len()];
            for (place, word) in filters.iter_mut().enumerate() {
                // gzip is part of nginx. The other two can be replaced only if recognized.
                let known = place == 0 || recognized[place - 1];
                let flag = modules[place].filter(|_| known).and_then(|module| {
                    directive::<ngx_flag_t>(entry.location, module, FILTERS[place].2)
                });
                *word = match flag {
                    Some(1) if conf.own.autocompress == 1 => "suppressed",
                    Some(1) if place == 0 => "replaced",
                    Some(1) => "active",
                    Some(_) => "off",
                    None if elsewhere[place] => "unrecognized",
                    None => "absent",
                };
            }
            entry.settled.set(Some(Settled {
                brotli_static: value("brotli_static", brotli_taken),
                zstd_static: value("zstd_static", zstd_taken),
                dictionary_bypass: (!bypass_taken).then(|| {
                    directive::<ngx_flag_t>(entry.location, ours, "zstd_static_dict_bypass")
                        == Some(1)
                }),
                filters,
                cache_turbo,
            }));
        }
    }
}

/// The last one first.
///
/// # Safety
/// `list` must be that of a live configuration.
unsafe fn entries<'a>(list: *const Entry) -> impl Iterator<Item = &'a Entry> {
    // SAFETY: see above; record() has linked them, and nothing changes them.
    let mut next = unsafe { list.as_ref() };
    core::iter::from_fn(move || {
        let entry = next?;
        next = unsafe { entry.next.as_ref() };
        Some(entry)
    })
}

/// What this module can give a response here, as far as the configuration says.
fn codings(conf: &LocConf, old: &Settings, recognized: [bool; 2]) -> Codings {
    let mut codings = match conf.mode {
        Mode::Off => Codings::NONE,
        Mode::On => conf.own.offered(old, recognized),
        Mode::Gzip | Mode::Old => {
            let mut codings = Codings::NONE;
            for (on, coding) in [
                (old.zstd.on.value, Coding::Zstd),
                (old.brotli.on.value, Coding::Br),
                (conf.gzip_on, Coding::Gzip),
            ] {
                if on {
                    codings.push(coding);
                }
            }
            codings
        }
    };
    // Not what the directives allow, but what the dictionaries here give a request.
    let on = conf.mode != Mode::Off;
    codings.dcz = on && conf.dictionaries.has_dcz();
    codings.dcb = on && conf.dictionaries.can_dcb();
    codings.dcb_first = conf.dictionaries.dcb_first();
    codings
}

/// For each of `NAMES` that is not in `codings`, the first reason that holds.
fn excluded(
    conf: &LocConf,
    old: &Settings,
    [brotli, zstd]: [bool; 2],
    codings: &Codings,
) -> [Option<&'static str>; NAMES.len()] {
    let own = &conf.own;
    let automatic = own.autocompress == 1;
    let allowed = own.codings.unwrap_or(Codings::ALL);
    // With a dictionary, zstd stands for dcz and Brotli for dcb.
    let reason = |coding: Coding, dictionary: bool| {
        let dcb = dictionary && coding == Coding::Br;
        let (elsewhere, recognized, out, name) = match coding {
            Coding::Zstd => (old.zstd.elsewhere, zstd, own.zstd_out, "zstd-off"),
            Coding::Br => (old.brotli.elsewhere, brotli, own.brotli_out, "brotli-off"),
            Coding::Gzip | Coding::Deflate => (false, false, false, ""),
        };
        let listed = if dcb {
            allowed.dcb
        } else if dictionary {
            allowed.dcz
        } else {
            allowed.as_slice().contains(&coding)
        };
        if automatic && own.gzip_out {
            "gzip-off"
        } else if !built_in(coding) || (dcb && !has_dcb()) {
            "not-built"
        } else if elsewhere && !(automatic && recognized) {
            "other-module"
        } else if automatic && out {
            name
        } else if automatic && !listed {
            "not-listed"
        } else if dictionary && (automatic || (old.zstd.on.value && (!dcb || old.brotli.on.value)))
        {
            "no-dictionary"
        } else {
            "not-enabled"
        }
    };
    let reason = |there: bool, coding, dictionary| (!there).then(|| reason(coding, dictionary));
    let plain = |coding| reason(codings.as_slice().contains(&coding), coding, false);
    [
        reason(codings.dcz, Coding::Zstd, true),
        reason(codings.dcb, Coding::Br, true),
        plain(Coding::Zstd),
        plain(Coding::Br),
        plain(Coding::Gzip),
        plain(Coding::Deflate),
    ]
}

/// What a request can change here, in words and not in what the configuration tests.
fn depends_on_request(entry: &Entry, conf: &LocConf, settled: &Settled) -> Vec<&'static str> {
    let on = conf.mode != Mode::Off;
    let automatic = conf.mode == Mode::On;
    let unpacks = conf.own.decompress == 1;
    let has = |coding| on && entry.codings.as_slice().contains(&coding);
    // The static module has gzip_static's rules for that directive only.
    let gzip_sidecar = entry.gzip_static == "on";
    let sidecar = gzip_sidecar || settled.brotli_static == "on" || settled.zstd_static == "on";
    let configured = |list: *mut ngx_array_t| list != UNSET_LIST && !list.is_null();
    // Only asked where merge() has set the old directives.
    let bypass = || {
        conf.has_bypass()
            || ((automatic || has(Coding::Zstd)) && configured(conf.old().zstd.bypass.value))
    };
    [
        ("status", on || unpacks),
        ("type", on),
        ("length", on || unpacks),
        ("headers", on || unpacks),
        ("accept-encoding", on || unpacks || sidecar),
        ("bypass", on && bypass()),
        ("breach-guard", on && conf.breach_guard),
        // gzip_http_version, gzip_proxied and gzip_disable.
        (
            "gzip-conditions",
            automatic || has(Coding::Gzip) || gzip_sidecar,
        ),
        ("cache-turbo", automatic && settled.cache_turbo),
        (
            "memory",
            automatic || unpacks || has(Coding::Zstd) || has(Coding::Br),
        ),
        ("load", automatic),
        ("upstream-hint", automatic && conf.reads_hint()),
        ("cpu-budget", automatic && entry.cpu_budget),
        ("dictionary", entry.codings.dcz || entry.codings.dcb),
        // Whether nginx takes this block at all.
        ("block", matches!(entry.block, "if" | "limit_except")),
    ]
    .into_iter()
    .filter_map(|(word, holds)| holds.then_some(word))
    .collect()
}

/// Writes what was recorded to stdout, in the order of the configuration.
///
/// # Safety
/// `list` must be that of a live configuration.
pub unsafe fn print(list: *const Entry) -> io::Result<()> {
    // SAFETY: see above.
    let mut entries: Vec<&Entry> = unsafe { entries(list) }.collect();
    entries.reverse();
    let mut out = String::new();
    for entry in entries {
        // SAFETY: see above.
        unsafe { line(&mut out, entry) };
    }
    // Rust's own stdout says that all is well if the descriptor is closed.
    let stdout = io::stdout().as_fd().try_clone_to_owned()?;
    File::from(stdout).write_all(out.as_bytes())
}

fn word(origin: Origin) -> &'static str {
    match origin {
        Origin::Here => "here",
        Origin::Above => "above",
        Origin::Default => "default",
    }
}

fn switch(on: bool, origin: Origin) -> String {
    let value = if on { "on" } else { "off" };
    format!("[\"{value}\",\"{}\"]", word(origin))
}

/// # Safety
/// `entry` must be of a live configuration.
unsafe fn line(out: &mut String, entry: &Entry) {
    // SAFETY: see above. nginx ends the name of a file with a zero.
    let (conf, server, file) = unsafe {
        let server = &*entry.server;
        let file = (!server.file_name.is_null())
            .then(|| CStr::from_ptr(server.file_name.cast()).to_bytes());
        (&*entry.conf, server, file)
    };
    out.push_str("{\"report\":1,\"server\":");
    json::string(out, server.server_name.as_bytes());
    out.push_str(",\"at\":");
    match file {
        Some(file) => {
            let mut at = file.to_vec();
            at.extend_from_slice(format!(":{}", server.line).as_bytes());
            json::string(out, &at);
        }
        None => out.push_str("null"),
    }
    out.push_str(",\"location\":");
    match &entry.place {
        Some(place) => {
            json::string(out, place.name.as_bytes());
            out.push_str(&format!(",\"match\":\"{}\"", place.matching));
        }
        None => out.push_str("null,\"match\":null"),
    }
    let mode = match conf.mode {
        Mode::Off => "off",
        Mode::Gzip => "gzip",
        Mode::Old => "legacy",
        Mode::On => "automatic",
    };
    out.push_str(&format!(
        ",\"block\":\"{}\",\"mode\":\"{mode}\"",
        entry.block
    ));

    // merge() has set it before it records the block, for every mode.
    let old = conf.old();
    let autocompress = Set {
        value: conf.own.autocompress == 1,
        origin: entry.autocompress,
    };
    for (before, name, set) in [
        (",\"switches\":{", "autocompress", Some(autocompress)),
        (",", "gzip", Some(old.gzip.on)),
        // Another module has the directives of these, and `old` says nothing of them.
        (
            ",",
            "brotli",
            (!old.brotli.elsewhere).then_some(old.brotli.on),
        ),
        (",", "zstd", (!old.zstd.elsewhere).then_some(old.zstd.on)),
    ] {
        out.push_str(&format!("{before}\"{name}\":"));
        match set {
            Some(Set { value, origin }) => {
                out.push_str(&switch(value, origin));
            }
            None => out.push_str("null"),
        }
    }

    let mut dictionary = [
        entry.codings.dcz.then_some("dcz"),
        entry.codings.dcb.then_some("dcb"),
    ];
    if entry.codings.dcb_first {
        dictionary.reverse();
    }
    let codings = entry.codings.as_slice().iter().map(|coding| coding.name());
    let codings: Vec<String> = dictionary
        .into_iter()
        .flatten()
        .chain(codings)
        .map(|name| format!("\"{name}\""))
        .collect();
    let from = if conf.mode == Mode::On {
        format!("\"{}\"", word(entry.codings_from))
    } else {
        "null".to_owned()
    };
    let excluded: Vec<String> = NAMES
        .iter()
        .zip(entry.excluded)
        .filter_map(|(name, why)| why.map(|why| format!("\"{name}\":\"{why}\"")))
        .collect();
    out.push_str(&format!(
        "}},\"codings\":[{}],\"codings_from\":{from},\"excluded\":{{{}}}",
        codings.join(","),
        excluded.join(","),
    ));
    let settled = entry.settled.get().expect("settle() has run");
    let bypass = match settled.dictionary_bypass {
        Some(true) => "true",
        Some(false) => "false",
        None => "null",
    };
    out.push_str(&format!(
        ",\"static\":{{\"gzip\":\"{}\",\"br\":\"{}\",\"zstd\":\"{}\",\"dictionary_bypass\":{bypass}}}",
        entry.gzip_static, settled.brotli_static, settled.zstd_static,
    ));
    let filters: Vec<String> = FILTERS
        .iter()
        .zip(settled.filters)
        .map(|((name, ..), word)| format!("\"{name}\":\"{word}\""))
        .collect();
    out.push_str(&format!(",\"filters\":{{{}}}", filters.join(",")));
    out.push_str(&format!(
        ",\"decompress\":{}",
        switch(conf.own.decompress == 1, entry.decompress)
    ));
    let depends: Vec<String> = depends_on_request(entry, conf, &settled)
        .into_iter()
        .map(|word| format!("\"{word}\""))
        .collect();
    out.push_str(&format!(
        ",\"depends_on_request\":[{}]}}\n",
        depends.join(",")
    ));
}

// Copyright (C) Igor Sysoev
// Copyright (C) Nginx, Inc.
// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause
//
// The header and body filters are ported from ngx_http_gzip_filter_module.c.

//! The header and body filters.
//!
//! Safety, for every function here that takes a request: nginx calls the
//! filters on the worker's only thread with a live request, so the request and
//! everything nginx hangs off it (connection, pool, configuration) is valid for
//! the whole call. Chain links and buffers live in the request pool, so they
//! are valid as long as the request.

use core::cell::Cell;
use core::cmp::Reverse;
use core::ffi::c_void;
use core::mem::{offset_of, replace, size_of};
use core::ptr::{self, NonNull};
use core::{fmt, iter, slice};
use std::io::Write;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::time::{Duration, Instant};

use nginx_sys::{
    NGX_AGAIN, NGX_DECLINED, NGX_ERROR, NGX_HTTP_FORBIDDEN, NGX_HTTP_GZIP_BUFFERED, NGX_HTTP_HEAD,
    NGX_HTTP_NOT_FOUND, NGX_HTTP_OK, NGX_HTTP_VAR_NOCACHEABLE, NGX_LOG_ALERT, NGX_LOG_DEBUG,
    NGX_LOG_EMERG, NGX_LOG_WARN, NGX_OK, ngx_alloc_chain_link, ngx_array_t, ngx_buf_t, ngx_bufs_t,
    ngx_chain_add_copy, ngx_chain_t, ngx_chain_update_chains, ngx_conf_t, ngx_connection_t,
    ngx_create_temp_buf, ngx_current_msec, ngx_event_t, ngx_hash_t, ngx_http_add_variable,
    ngx_http_output_body_filter_pt, ngx_http_output_header_filter_pt, ngx_http_request_t,
    ngx_http_test_content_type, ngx_http_test_predicates, ngx_http_top_body_filter,
    ngx_http_top_header_filter, ngx_http_variable_value_t, ngx_http_weak_etag, ngx_int_t,
    ngx_list_push, ngx_log_t, ngx_msec_t, ngx_pcalloc, ngx_pnalloc, ngx_pool_cleanup_add,
    ngx_pool_t, ngx_str_t, ngx_table_elt_t, ngx_uint_t,
};
use ngx::http::list_iterator;
use ngx::{ngx_log_error, ngx_string};

use crate::accept::{LOWEST, Weights, weights};
use crate::budget::Budget;
use crate::cache::{self, Compressor, Share};
use crate::choose::{Choice, Coding, STEPS};
use crate::codec::{Codec, CodecError, Kind, Need, Op, Step, Wrapper};
use crate::hint::{self, Hint};
use crate::legacy::Settings;
use crate::offer::Offer;
use crate::worker::autocompress_cpu_time;
use crate::{
    BUFFERS, LocConf, Mode, SrvConf, UNSET_LIST, WINDOW, ngx_http_autocompress_filter_module,
};
use crate::{not_modified, types, watch, worker};

pub(crate) const OK: ngx_int_t = NGX_OK as ngx_int_t;
pub(crate) const ERROR: ngx_int_t = NGX_ERROR as ngx_int_t;
pub(crate) const AGAIN: ngx_int_t = NGX_AGAIN as ngx_int_t;

/// The most for the first output buffer if nothing tells how long the response is and
/// there are more buffers.
const FIRST_SIZE: usize = 8192;

/// The longest body, in bytes, that `gzip on` compresses at `LocConf::small_level`.
const SMALL_BODY: usize = 1024;

/// How long the compressor of one response can run before the other connections of the worker
/// get their turn, and after how many bytes the clock starts. Most responses are smaller, so
/// they never look at it. A step comes to its end first: up to 64 KiB of the body.
const SLICE: Duration = Duration::from_millis(1);
const UNTIMED: usize = 16 * 1024;

/// The least window for a body with a dictionary, as a power of two: libzstd's.
const LEAST_WINDOW: u8 = 10;

/// The time between two warnings that the memory is used up, in milliseconds.
const WARN_EVERY: ngx_msec_t = 60_000;

/// The request cannot go on; nginx gets `NGX_ERROR`.
pub(crate) struct Failed;

/// A pointer from nginx, which gives null if there is no memory.
pub(crate) fn allocated<T>(p: *mut T) -> Result<NonNull<T>, Failed> {
    NonNull::new(p).ok_or(Failed)
}

/// The next filters in nginx's chains, written only while nginx configures itself.
static mut NEXT_HEADER: ngx_http_output_header_filter_pt = None;
static mut NEXT_BODY: ngx_http_output_body_filter_pt = None;
/// That of the headers for a 103, which older versions of nginx do not have.
static mut NEXT_EARLY: ngx_http_output_header_filter_pt = None;

// src/request.c
unsafe extern "C" {
    fn autocompress_header_only(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_angie_status(status: ngx_uint_t) -> ngx_uint_t;
    fn autocompress_accepted(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_vary(r: *mut ngx_http_request_t);
    fn autocompress_allowed(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_cache_turbo_policy(r: *mut ngx_http_request_t) -> ngx_int_t;
    fn autocompress_probe_bypasses(
        r: *mut ngx_http_request_t,
        conditions: *const *mut ngx_array_t,
        count: usize,
        saved: *const c_void,
    ) -> ngx_int_t;
    fn autocompress_mark_compressed(r: *mut ngx_http_request_t);
    fn autocompress_rewritten(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_upstream_ended(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_pause(
        r: *mut ngx_http_request_t,
        no_buffer: ngx_uint_t,
        own: *mut ngx_event_t,
    ) -> ngx_uint_t;
    fn autocompress_posted(event: *const ngx_event_t) -> ngx_uint_t;
    fn autocompress_expired(event: *mut ngx_event_t) -> ngx_uint_t;
    fn autocompress_resume(c: *mut ngx_connection_t);
    fn autocompress_send_reset(r: *mut ngx_http_request_t);
    fn autocompress_from_upstream(
        r: *mut ngx_http_request_t,
        header: *const ngx_table_elt_t,
    ) -> ngx_uint_t;
    fn autocompress_install_early_hints(
        filter: ngx_http_output_header_filter_pt,
    ) -> ngx_http_output_header_filter_pt;
}

/// Puts the filters at the head of nginx's chain.
///
/// # Safety
/// Only for the module's postconfiguration callback: nothing else runs then.
pub unsafe fn install() {
    // SAFETY: see above; no request is served while these are changed.
    unsafe {
        NEXT_HEADER = ngx_http_top_header_filter;
        ngx_http_top_header_filter = Some(header_filter);
        NEXT_BODY = ngx_http_top_body_filter;
        ngx_http_top_body_filter = Some(body_filter);
        NEXT_EARLY = autocompress_install_early_hints(Some(early_hints_filter));
    }
}

/// `ngx_log_error!`, but only the test of the level is in the calling function. The
/// macro has a buffer of 2 KiB, which would be in the stack frame of every filter call.
macro_rules! log_line {
    ($level:expr, $log:expr, $($text:tt)+) => {{
        let log: *mut ngx_log_t = $log;
        if (*log).log_level >= $level as ngx_uint_t {
            $crate::filter::write_line($level as ngx_uint_t, log, format_args!($($text)+));
        }
    }};
}
#[cfg(any(feature = "brotli", feature = "zstd"))]
pub(crate) use log_line;

/// # Safety
/// `log` must be live.
#[cold]
#[inline(never)]
pub(crate) unsafe fn write_line(level: ngx_uint_t, log: *mut ngx_log_t, text: fmt::Arguments<'_>) {
    ngx_log_error!(level, log, "{text}");
}

/// Runs a filter so that a panic ends this request, not the worker. The panic
/// message goes to stderr, which nginx points at its error log.
pub(crate) unsafe fn contained(
    r: *mut ngx_http_request_t,
    place: &str,
    filter: impl FnOnce() -> Result<ngx_int_t, Failed>,
) -> ngx_int_t {
    let result = catch_unwind(AssertUnwindSafe(filter));
    if let Ok(Ok(rc)) = result {
        return rc;
    }
    // SAFETY: r is live, see the module comment.
    unsafe {
        if result.is_err() {
            log_line!(
                NGX_LOG_ALERT,
                (*(*r).connection).log,
                "autocompress: panic in the {place}, request ended"
            );
        }
        autocompress_send_reset(r);
    }
    ERROR
}

unsafe fn next_header(r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_HEADER was set by install() before any request.
    unsafe { NEXT_HEADER.map(|next| next(r)).ok_or(Failed) }
}

/// Why a response is not compressed, for `$autocompress_reason`. The first four are in the
/// order of the tests.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
#[repr(usize)]
enum Reason {
    Status = 1,
    Header,
    Length,
    Type,
    Client,
    Bypass,
    Guard,
    CachePolicy,
    Hint,
    CpuBudget,
    Memory,
}

/// The word for each `Reason`, in the same order.
const REASONS: [&str; Reason::Memory as usize] = [
    "status",
    "header",
    "length",
    "type",
    "client",
    "bypass",
    "guard",
    "cache-policy",
    "upstream-hint",
    "cpu-budget",
    "memory",
];

/// Takes the header with a hint out of the response, however often and from wherever it is
/// there, and returns the hint if it counts. It does for the upstream of this location, which
/// the directive says is trusted: nginx copies each header line of an upstream, or of its
/// response in a cache of nginx, and the copy has the same name and value in memory. A header
/// that add_header or another module has made does not.
#[inline(never)]
unsafe fn take_hint(r: *mut ngx_http_request_t) -> Hint {
    let mut reader = hint::Reader::default();
    // SAFETY: r is live. Every part of nginx's list has nelts headers, and nothing else has a
    // reference to one of them now.
    unsafe {
        let mut part = &raw const (*r).headers_out.headers.part;
        while !part.is_null() {
            let headers: *mut ngx_table_elt_t = (*part).elts.cast();
            for i in 0..(*part).nelts {
                let header = &mut *headers.add(i);
                // nginx does not send a header with hash 0.
                if header.hash != 0 && hint::is_name(header.key.as_bytes()) {
                    header.hash = 0;
                    let trusted = autocompress_from_upstream(r, header) != 0;
                    reader.add(header.value.as_bytes(), trusted);
                }
            }
            part = (*part).next;
        }
    }
    reader.hint()
}

/// Takes the header out of a 103 as well, which nginx passes on with `early_hints`. The hint
/// is that of the response after it.
unsafe extern "C" fn early_hints_filter(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment. Nothing here can panic. install() has set
    // NEXT_EARLY if nginx has these filters.
    unsafe {
        if (*loc_conf(r)).reads_hint() {
            take_hint(r);
        }
        NEXT_EARLY.map_or(ERROR, |next| next(r))
    }
}

/// Every response comes through here, so these are only the tests for a location where the
/// module is off and leaves all headers alone.
unsafe extern "C" fn header_filter(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live, see the module comment. Nothing here can panic.
    unsafe {
        let hint = if (*loc_conf(r)).reads_hint() {
            take_hint(r)
        } else {
            Hint::None
        };
        if !enabled(r) {
            return next_header(r).unwrap_or(ERROR);
        }
        filter_header(r, hint)
    }
}

/// Whether compression is enabled for this location.
pub(crate) unsafe fn enabled(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live and the module has merged the location configuration.
    unsafe { (*loc_conf(r)).mode != Mode::Off }
}

/// `header_filter()` where the module is on. Not inlined, so that only these responses
/// pay for its stack frame. A panic cannot leave an `extern "C"` function, so the caller
/// needs no frame to stop one.
#[inline(never)]
unsafe extern "C" fn filter_header(r: *mut ngx_http_request_t, hint: Hint) -> ngx_int_t {
    // SAFETY: r is live, see the module comment.
    unsafe {
        contained(r, "header filter", || {
            let reason = match choose(r, Admission::Reserve, hint)? {
                Ok(plan) => {
                    start(r, plan)?;
                    return next_header(r);
                }
                Err(reason) => reason,
            };
            if reason == Reason::Status {
                like_the_page(r, hint)?;
            }
            // A number in place of a pointer, see `shared()`: this needs no memory.
            *context(r) = ptr::without_provenance_mut(reason as usize);
            // In legacy mode, nginx's own gzip still needs to see these two vetoes.
            if (*loc_conf(r)).mode != Mode::On && matches!(reason, Reason::Header | Reason::Guard) {
                return pass_unchanged(r);
            }
            next_header(r)
        })
    }
}

/// Gives a locally generated 304 the variation and validator of the selected response.
#[cold]
unsafe fn like_the_page(r: *mut ngx_http_request_t, hint: Hint) -> Result<(), Failed> {
    // SAFETY: r is live. The selection sets Vary and nginx has already evaluated conditions.
    unsafe {
        if let Some(plan) = not_modified::with_page(r, || choose(r, Admission::Check, hint)) {
            if plan?.is_ok() {
                ngx_http_weak_etag(r);
            }
        }
    }
    Ok(())
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Admission {
    Reserve,
    /// Apply the same limits for the 304 without reserving memory or evicting an encoder.
    Check,
}

/// How to compress a response, or why it stays plain.
unsafe fn choose(
    r: *mut ngx_http_request_t,
    admission: Admission,
    hint: Hint,
) -> Result<Result<Plan, Reason>, Failed> {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let conf = &*loc_conf(r);
        if conf.mode == Mode::Old {
            return choose_old(r, conf, admission);
        }
        if let Some(reason) = incompressible(r, admission) {
            return Ok(Err(reason));
        }
        if fixed(r, admission) {
            // No client gets another body, so nginx sends no Vary.
            return Ok(Err(Reason::Header));
        }
        // From here on the answer depends on the client, so nginx sends Vary, even if this
        // client gets the plain body.
        let length = u64::try_from((*r).headers_out.content_length_n).ok();
        let mut charge = None;
        // Why the client gets the plain body even so, if it accepts that.
        let mut plain = None;
        let mut early = false;
        let (choice, levels, dictionary) = match conf.mode {
            Mode::On => {
                autocompress_vary(r);
                bypass_vary(r, conf)?;
                conf.dictionaries.vary(r).ok_or(Failed)?;
                let client = client_of(r, conf);
                let mut step = match conf.forced().step {
                    Some(step) => step.into(),
                    None => worker::step(ngx_current_msec, (*(*r).connection).log),
                };
                if let Some(budget) = cpu_budget(r) {
                    let pressure = budget.pressure(budget_clock(conf), STEPS);
                    // The coding stays one that the client likes best, see `Table::set()`.
                    charge = Some(Charge {
                        budget: NonNull::from(budget),
                        cheaper: pressure.step > step,
                    });
                    step = step.max(pressure.step);
                    plain = pressure.full.then_some(Reason::CpuBudget);
                }
                match hint {
                    Hint::None => {}
                    Hint::LowLatency => {
                        step = STEPS - 1;
                        early = true;
                    }
                    Hint::Bypass => plain = Some(Reason::Hint),
                }
                plain = plain.filter(|_| client.identity != 0);
                let table = conf.table();
                let named = named_dictionary(r, conf, &client);
                let choice = match named {
                    // The client has part of the body already, which no level makes up for.
                    Some(offer) => {
                        let coding = offer.coding();
                        let level = table.dictionary_level(coding, length, step);
                        level.map(|level| Choice {
                            coding,
                            level: offer.level(level),
                        })
                    }
                    None => table.choose(&client, length, step),
                };
                let choice = choice.filter(|_| autocompress_allowed(r) != 0);
                let dictionary = named.or_else(|| conf.dictionaries.plain());
                (choice, Levels::Chosen(step), dictionary)
            }
            _ => {
                let small = length.is_some_and(|length| length <= SMALL_BODY as u64);
                let choice = Choice {
                    coding: Coding::Gzip,
                    level: if small { conf.small_level } else { conf.level },
                };
                let choice = (autocompress_accepted(r) != 0).then_some(choice);
                (choice, Levels::Small(conf.small_level), None)
            }
        };
        let Some(choice) = choice else {
            return Ok(Err(Reason::Client));
        };
        if conf.mode == Mode::On
            && bypassed(
                r,
                &[conf.own.bypass, conf.old().zstd.bypass.value],
                admission,
            )?
        {
            return Ok(Err(Reason::Bypass));
        }
        if conf.breach_guard && may_leak(r) {
            return Ok(Err(Reason::Guard));
        }
        if conf.mode == Mode::On && cache_turbo_veto(r, admission) {
            return Ok(Err(Reason::CachePolicy));
        }
        if let Some(reason) = plain {
            return Ok(Err(reason));
        }
        let mut plan = Plan::new(r, conf, choice, levels, dictionary);
        // The last test, because it takes the memory. The answer to HEAD needs none.
        if conf.mode == Mode::On && (*r).method != NGX_HTTP_HEAD {
            if plan.in_use_with() > conf.memory / 4 * 3 {
                plan = plan.or_lightest(r, conf);
            }
            if admission == Admission::Check {
                if plan.in_use_with() > conf.memory {
                    return Ok(Err(Reason::Memory));
                }
            } else {
                let Some(share) = plan.reserve(conf.memory) else {
                    warn_of_memory((*(*r).connection).log, "not compressed");
                    return Ok(Err(Reason::Memory));
                };
                plan.share = share;
            }
        }
        // Not before: the lightest plan is a new one.
        plan.charge = charge;
        plan.early = early;
        Ok(Ok(plan))
    }
}

/// The budget that a response counts for, with `autocompress_cpu_budget`.
#[derive(Clone, Copy)]
struct Charge {
    /// That of the server, which lives as long as the configuration of the request.
    budget: NonNull<Budget>,
    /// The budget asked for a higher step than the load.
    cheaper: bool,
}

impl Charge {
    /// Counts what the compressor took since `began`, by the clock of this thread. `first` is
    /// for the first time of a response.
    ///
    /// # Safety
    /// `r` must be the live request of this response.
    unsafe fn spent(self, r: *mut ngx_http_request_t, began: u64, first: bool) {
        // SAFETY: see above and `budget`. No reference to it is ever mutable.
        let (conf, budget) = unsafe { (&*loc_conf(r), self.budget.as_ref()) };
        let nanoseconds = match conf.forced().cpu {
            Some(microseconds) if first => u64::from(microseconds) * 1000,
            Some(_) => 0,
            None => autocompress_cpu_time().saturating_sub(began),
        };
        budget.spent(budget_clock(conf), nanoseconds);
    }
}

/// The time for a budget, in milliseconds.
fn budget_clock(conf: &LocConf) -> usize {
    match conf.forced().clock {
        Some(clock) => clock as usize,
        // SAFETY: nginx's event loop sets it, on this thread.
        None => unsafe { ngx_current_msec },
    }
}

/// The CPU budget of the server of this request, if it has one.
///
/// # Safety
/// `r` must be live, and the result not outlive it.
unsafe fn cpu_budget<'a>(r: *mut ngx_http_request_t) -> Option<&'a Budget> {
    // SAFETY: see above. Every server has a SrvConf, from create_srv_conf().
    let conf = unsafe {
        let index = ngx_http_autocompress_filter_module.ctx_index;
        &*(*(*r).srv_conf.add(index)).cast::<SrvConf>()
    };
    conf.budget.is_set().then_some(&conf.budget)
}

/// Whether the location may evaluate a bypass for a locally generated 304.
pub(crate) unsafe fn has_bypass(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live. Only active modes have merged legacy settings.
    unsafe {
        let conf = &*loc_conf(r);
        match conf.mode {
            Mode::On => conf.has_bypass() || configured_bypass(conf.old().zstd.bypass.value),
            Mode::Old => {
                conf.old().zstd.on.value && configured_bypass(conf.old().zstd.bypass.value)
            }
            _ => false,
        }
    }
}

fn configured_bypass(list: *mut ngx_array_t) -> bool {
    list != UNSET_LIST && !list.is_null()
}

/// Whether one of these conditions keeps the response plain. The list is from nginx's own
/// handler, `UNSET_LIST` or null if there is no directive.
unsafe fn bypassed(
    r: *mut ngx_http_request_t,
    conditions: &[*mut ngx_array_t],
    admission: Admission,
) -> Result<bool, Failed> {
    let mut configured = conditions
        .iter()
        .copied()
        .filter(|&list| configured_bypass(list))
        .peekable();
    if configured.peek().is_none() {
        return Ok(false);
    }
    // SAFETY: r is live, and the lists live as long as the configuration.
    let result = unsafe {
        if admission == Admission::Check {
            autocompress_probe_bypasses(
                r,
                conditions.as_ptr(),
                conditions.len(),
                not_modified::bypass_state(r),
            )
        } else {
            configured
                .map(|list| ngx_http_test_predicates(r, list))
                .find(|&result| result != OK)
                .unwrap_or(OK)
        }
    };
    match result {
        OK => Ok(false),
        NGX_DECLINED => Ok(true),
        _ => Err(Failed),
    }
}

/// Tell caches which header the bypass depends on, or prevent unvalidated reuse when a
/// direct bypass dependency is missing from the configured field.
unsafe fn bypass_vary(r: *mut ngx_http_request_t, conf: &LocConf) -> Result<(), Failed> {
    let zstd = &conf.old().zstd;
    let value = if conf.zstd_bypass_wildcard {
        ngx_string!("*")
    } else {
        zstd.bypass_vary.value
    };
    if !value.is_empty() && (!zstd.bypass.value.is_null() || conf.has_bypass()) {
        // SAFETY: r is live; ngx_list_push returns room for one header or null.
        unsafe {
            let header = allocated(ngx_list_push(&raw mut (*r).headers_out.headers))?;
            header.cast().write(ngx_table_elt_t {
                hash: 1,
                key: ngx_string!("Vary"),
                value,
                lowcase_key: ptr::null_mut(),
                next: ptr::null_mut(),
            });
        }
    }
    Ok(())
}

/// What the client accepts, with `autocompress on`. A response longer than `zstd_max_length`
/// gets no zstd.
unsafe fn client_of(r: *mut ngx_http_request_t, conf: &LocConf) -> Weights {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let mut client = client_weights((*r).headers_in.accept_encoding);
        let length = u64::try_from((*r).headers_out.content_length_n).ok();
        if length.is_some_and(|length| length > conf.old().zstd.max_length.value) {
            client.zstd = 0;
            client.dcz = 0;
        }
        client
    }
}

/// The dictionary for a dcz or dcb body, if the client has one of this location, may have the
/// body with it, and likes no other coding of the location better.
///
/// # Safety
/// `r` must be a live request.
pub(super) unsafe fn named_dictionary(
    r: *mut ngx_http_request_t,
    conf: &LocConf,
    client: &Weights,
) -> Option<Offer> {
    // First, because both are 0 for almost every request.
    if (client.dcz == 0 && client.dcb == 0) || !conf.dictionaries.has_named() {
        return None;
    }
    let highest = |weight| match conf.mode {
        Mode::On => conf.table().is_highest(weight, client),
        Mode::Old => {
            let Settings { brotli, zstd, .. } = conf.old();
            [
                (zstd.on.value, client.zstd),
                (brotli.on.value, client.br),
                (conf.gzip_on, client.gzip),
            ]
            .into_iter()
            .all(|(on, other)| !on || weight >= other)
        }
        Mode::Gzip | Mode::Off => false,
    };
    let [dcz, dcb] =
        [client.dcz, client.dcb].map(|weight| if highest(weight) { weight } else { 0 });
    // SAFETY: r is live, and conf is that of its location.
    unsafe { conf.dictionaries.best(r, dcz, dcb) }
}

/// `choose()` for `brotli on` and `zstd on`: each coding has its own rules, those of the
/// module that this one replaces, and gzip those of nginx. The client's weights go first.
#[inline(never)]
unsafe fn choose_old(
    r: *mut ngx_http_request_t,
    conf: &LocConf,
    admission: Admission,
) -> Result<Result<Plan, Reason>, Failed> {
    // SAFETY: r is live, see the module comment. The tables of types are only read.
    unsafe {
        let Settings { brotli, zstd, .. } = conf.old();
        let out = &raw mut (*r).headers_out;
        let encoding = (*out).content_encoding;
        if !encoding.is_null() && (*encoding).value.len != 0 {
            return Ok(Err(Reason::Header));
        }
        if autocompress_header_only(r) != 0 {
            return Ok(Err(Reason::Status));
        }
        let status = (*out).status as ngx_int_t;
        let usual = matches!(
            status,
            NGX_HTTP_OK | NGX_HTTP_FORBIDDEN | NGX_HTTP_NOT_FOUND
        ) || autocompress_angie_status((*out).status) != 0;
        // No 204 and 205, which have no body, and no 206, which is a part of one.
        let others = matches!(status, 201..=203 | 207..=299 | 410);
        let length = (*out).content_length_n;
        let test = |status: bool, lengths: (u64, u64), types: *const ngx_hash_t| {
            if !status {
                Err(Reason::Status)
            } else if u64::try_from(length)
                .is_ok_and(|length| length < lengths.0 || length > lengths.1)
            {
                Err(Reason::Length)
            } else if ngx_http_test_content_type(r, types.cast_mut()).is_null() {
                Err(Reason::Type)
            } else {
                Ok(())
            }
        };
        let lengths = (zstd.min_length.value, zstd.max_length.value);
        let zstd_on = zstd.on.value;
        let zstd_fits = zstd_on.then(|| test(usual || others, lengths, &zstd.types_hash));
        let brotli_on = brotli.on.value;
        let lengths = (brotli.min_length.value, u64::MAX);
        let brotli_fits = brotli_on.then(|| test(usual, lengths, &brotli.types_hash));
        let lengths = (conf.min_length as u64, u64::MAX);
        let gzip_fits = conf.gzip_on.then(|| test(usual, lengths, &conf.types));

        let fits = |test| test == Some(Ok(()));
        if !(fits(zstd_fits) || fits(brotli_fits) || fits(gzip_fits)) {
            // Of the codings that are on, the one that came nearest.
            let reasons = [zstd_fits, brotli_fits, gzip_fits];
            let nearest = reasons.into_iter().flatten().filter_map(Result::err).max();
            return Ok(Err(nearest.unwrap_or(Reason::Type)));
        }
        if fixed(r, admission) {
            return Ok(Err(Reason::Header));
        }

        // From here on the answer depends on the client.
        autocompress_vary(r);
        let client = client_weights((*r).headers_in.accept_encoding);
        // nginx compresses only a whole page, not the parts that SSI includes.
        let whole = ptr::eq((*r).main, r);
        let mut zstd_weight = 0;
        let mut out_by_condition = false;
        // Each of the two follows the rules of its compressor.
        let dcz_fits = fits(zstd_fits);
        let dcb_fits = fits(brotli_fits) && conf.dictionaries.has_dcb();
        let [mut dcz, dcb] = conf.dictionaries.named(
            r,
            if dcz_fits { client.dcz } else { 0 },
            if dcb_fits { client.dcb } else { 0 },
        );
        if dcz_fits {
            bypass_vary(r, conf)?;
        }
        if dcz_fits || dcb_fits {
            conf.dictionaries.vary(r).ok_or(Failed)?;
        }
        if dcz_fits && whole && (client.zstd != 0 || dcz.is_some()) {
            out_by_condition = bypassed(r, &[zstd.bypass.value], admission)?;
            if out_by_condition {
                dcz = None;
            } else {
                zstd_weight = client.zstd;
            }
        }
        let brotli_weight = if fits(brotli_fits) && whole {
            client.br
        } else {
            0
        };
        // nginx has its own rule for the header, which can take gzip where the weight is 0.
        let gzip_weight = if fits(gzip_fits) && autocompress_accepted(r) != 0 {
            client.gzip.max(LOWEST)
        } else {
            0
        };

        // In the order of the old filters. The sort keeps it for equal weights. A body that
        // has no memory with a dictionary can still have it without.
        let plain = conf.dictionaries.plain();
        let mut codings = [
            (dcz.map_or(0, |_| client.dcz), Coding::Zstd, dcz),
            (dcb.map_or(0, |_| client.dcb), Coding::Br, dcb),
            (plain.map_or(0, |_| zstd_weight), Coding::Zstd, plain),
            (zstd_weight, Coding::Zstd, None),
            (brotli_weight, Coding::Br, None),
            (gzip_weight, Coding::Gzip, None),
        ];
        codings.sort_by_key(|(weight, ..)| Reverse(*weight));
        if codings[0].0 == 0 {
            return Ok(Err(if out_by_condition {
                Reason::Bypass
            } else {
                Reason::Client
            }));
        }
        if conf.breach_guard && may_leak(r) {
            return Ok(Err(Reason::Guard));
        }

        for (_, coding, dictionary) in codings.into_iter().filter(|(weight, ..)| *weight != 0) {
            let small = u64::try_from(length).is_ok_and(|length| length <= SMALL_BODY as u64);
            let (level, levels) = match coding {
                Coding::Gzip if small => (conf.small_level, Levels::Small(conf.small_level)),
                Coding::Gzip => (conf.level, Levels::Small(conf.small_level)),
                Coding::Zstd => (conf.zstd_level, Levels::Set(conf.zstd_level)),
                _ => {
                    let level = conf.brotli_level;
                    let level = dictionary.map_or(level, |offer| offer.level(level));
                    (level, Levels::Set(level))
                }
            };
            let mut plan = Plan::new(r, conf, Choice { coding, level }, levels, dictionary);
            // As with "gzip on" alone, gzip always goes on.
            if coding == Coding::Gzip {
                return Ok(Ok(plan));
            }
            let cap = match (coding, zstd.memory.value) {
                (Coding::Zstd, most @ 1..) => most.try_into().unwrap_or(usize::MAX),
                _ => usize::MAX,
            };
            plan.reuse_limit = cap;
            // HEAD must honor the configured limit without reserving worker memory.
            if (*r).method == NGX_HTTP_HEAD {
                if cap != usize::MAX && !plan.shrink(cap, usize::MAX) {
                    continue;
                }
                return Ok(Ok(plan));
            }
            if coding == Coding::Zstd {
                plan.buffers = zstd.buffers.value;
            } else {
                plan.buffers = BUFFERS;
            }
            plan.no_buffer = false;
            if !plan.shrink(cap, conf.memory) {
                continue;
            }
            if admission == Admission::Check {
                return Ok(Ok(plan));
            }
            if let Some(share) = plan.reserve(conf.memory) {
                plan.share = share;
                return Ok(Ok(plan));
            }
        }
        if admission == Admission::Reserve {
            warn_of_memory((*(*r).connection).log, "not compressed");
        }
        Ok(Err(Reason::Memory))
    }
}

/// What the header filter decides about a compressed response.
struct Plan {
    coding: Coding,
    kind: Kind,
    levels: Levels,
    /// What the body is compressed with, if it is one with a dictionary.
    dictionary: Option<Offer>,
    /// The most output buffers, and their size.
    buffers: ngx_bufs_t,
    /// `gzip_no_buffer`.
    no_buffer: bool,
    /// The upstream asked for low latency, see `Hint`.
    early: bool,
    /// The length of the body, if it is certain and the compressor has a use for it.
    length: Option<u64>,
    /// The memory that the response counts for.
    share: Share,
    /// The most memory an idle compressor may bring into this response.
    reuse_limit: usize,
    /// With a CPU budget only.
    charge: Option<Charge>,
}

/// Which level a body gets if its length is known only later, with its first bytes. After
/// that the level stays.
#[derive(Clone, Copy)]
enum Levels {
    /// `gzip on`: this one, if the body has at most `SMALL_BODY` bytes.
    Small(i8),
    /// `autocompress on`: the one of the table for that length, at this step. A
    /// response keeps the step at which it began. As for `Set`, only if the memory is enough.
    Chosen(usize),
    /// `zstd on` or `brotli on`: this one, if the memory that the response counts for is
    /// enough. It is not what it began with if that was too much for a longer body.
    Set(i8),
    /// The same as without the length: some of the response is out already.
    Fixed,
}

impl Plan {
    /// The length of the response must still be there. The dictionary is only for its own coding:
    /// the others leave it.
    unsafe fn new(
        r: *mut ngx_http_request_t,
        conf: &LocConf,
        choice: Choice,
        levels: Levels,
        dictionary: Option<Offer>,
    ) -> Self {
        let dictionary = dictionary.filter(|offer| offer.coding() == choice.coding);
        // SAFETY: r is live, see the module comment.
        let length = unsafe { (*r).headers_out.content_length_n };
        let (codec, wrapper) = match choice.coding {
            Coding::Gzip => (Codec::Gzip, Wrapper::Gzip),
            Coding::Deflate => (Codec::Gzip, Wrapper::Zlib),
            Coding::Zstd => (Codec::Zstd, Wrapper::None),
            Coding::Br => (Codec::Brotli, Wrapper::None),
        };
        let (codec, wrapper) =
            dictionary.map_or((codec, wrapper), |offer| (offer.codec(), offer.wrapper()));
        let window = match codec {
            Codec::Gzip => conf.window,
            Codec::Zstd => conf.zstd_window,
            Codec::ZstdDictionary => {
                dictionary.map_or(WINDOW, |dictionary| dictionary.window(None))
            }
            Codec::Brotli | Codec::BrotliDictionary => conf.brotli_window,
        };
        let mut plan = Self {
            coding: choice.coding,
            kind: Kind {
                codec,
                wrapper,
                level: choice.level.into(),
                window,
            },
            levels,
            dictionary,
            buffers: conf.buffers,
            no_buffer: conf.no_buffer != 0,
            early: false,
            length: None,
            share: Share::default(),
            reuse_limit: usize::MAX,
            charge: None,
        };
        let length = usize::try_from(length).ok();
        if let Some(length) = length.filter(|_| codec != Codec::Gzip) {
            // A filter that changes the body takes the length out of the header. One that
            // forgets that is no problem with gzip, which takes it out itself, but a wrong
            // length ends a body of zstd.
            // SAFETY: r is live.
            let certain = unsafe { autocompress_rewritten(r) } == 0;
            fit(
                &mut plan.kind,
                &mut plan.length,
                dictionary,
                length,
                certain,
            );
        }
        plan
    }

    /// The memory for its compressor.
    fn need(&self) -> Need {
        let need = self.kind.need(self.length);
        match self.dictionary {
            Some(dictionary) => Need {
                own: dictionary.memory(self.kind, self.length),
                ..need
            },
            None => need,
        }
    }

    /// What the worker would count with this response, in bytes.
    fn in_use_with(&self) -> usize {
        cache::in_use_with(self.need(), &Share::default())
    }

    /// Counts the response, None if its memory does not fit in what is left of the budget. With
    /// a dictionary it can count for a little more until its first step, but only while no
    /// response has to do with less.
    fn reserve(&self, budget: usize) -> Option<Share> {
        let mut need = self.need();
        if let (Some(offer), None) = (self.dictionary, self.length) {
            let more = self
                .kind
                .reserve_with(|kind, length| offer.memory(kind, length), WINDOW);
            let more = Need { own: more, ..need };
            let used = cache::in_use_with(more, &Share::default());
            if more.own <= self.reuse_limit && used <= budget / 4 * 3 {
                need = more;
            }
        }
        cache::reserve(need, budget)
    }

    /// Takes a smaller window and then a lower level, until it needs no more than `most` for
    /// itself and the worker stays within its budget. False if the lowest one needs more. A
    /// dictionary is only prepared for the levels of the configuration in zstd, so with one the
    /// level stays.
    fn shrink(&mut self, most: usize, budget: usize) -> bool {
        let fits = |plan: &Self| plan.need().own <= most && plan.in_use_with() <= budget;
        if fits(self) {
            return true;
        }
        if self.kind.codec == Codec::ZstdDictionary {
            while !fits(self) && self.kind.window > LEAST_WINDOW {
                self.kind.window -= 1;
            }
            let window = self.kind.window;
            self.dictionary = self
                .dictionary
                .map(|dictionary| dictionary.with_window(window));
            return fits(self);
        }
        // Up to this window it is the length of a page that counts.
        self.kind.window = self.kind.window.min(WINDOW);
        let least = self.dictionary.map_or(1, |offer| offer.level(1));
        while !fits(self) && self.kind.level > least.into() {
            self.kind.level -= 1;
        }
        fits(self)
    }

    /// This one, or the one that takes the least memory, of the codings that the client likes
    /// as much. For when little memory is left: it is as if the worker were at the last step.
    /// And without a dictionary, which makes a compressor larger.
    #[cold]
    unsafe fn or_lightest(self, r: *mut ngx_http_request_t, conf: &LocConf) -> Self {
        const LAST: usize = STEPS - 1;
        let mut lightest = self;
        // SAFETY: r is live, and its length still there.
        unsafe {
            let length = u64::try_from((*r).headers_out.content_length_n).ok();
            let client = client_of(r, conf);
            for coding in conf.table().options(&client) {
                if let Some(level) = conf.table().level(coding, length, LAST) {
                    let choice = Choice { coding, level };
                    let plan = Self::new(r, conf, choice, Levels::Chosen(LAST), None);
                    if plan.in_use_with() < lightest.in_use_with() {
                        lightest = plan;
                    }
                }
            }
        }
        lightest
    }
}

/// Makes the compressor of a body smaller that has this length, and probably no more. `certain`
/// is whether that is sure. If it is wrong the output is only larger.
fn fit(
    kind: &mut Kind,
    known: &mut Option<u64>,
    dictionary: Option<Offer>,
    length: usize,
    certain: bool,
) {
    if let Some(dictionary) = dictionary.filter(|_| kind.codec == Codec::ZstdDictionary) {
        // It is only of use as long as the window holds it next to the body.
        kind.window = dictionary.window(Some(length as u64));
        if certain {
            *known = Some(length as u64);
        }
        return;
    }
    kind.fit(known, length, certain);
}

/// Logs what becomes of a response for want of memory, if the last such line of this
/// worker is old enough. The log is that of the request's location, so one that drops
/// warnings does not start the quiet minute.
///
/// # Safety
/// `log` must be live.
#[cold]
pub(crate) unsafe fn warn_of_memory(log: *mut ngx_log_t, fate: &str) {
    // The test of log_line!.
    // SAFETY: log is live, see above.
    if unsafe { (*log).log_level } < NGX_LOG_WARN as ngx_uint_t {
        return;
    }
    thread_local! {
        static LAST: Cell<Option<ngx_msec_t>> = const { Cell::new(None) };
    }
    // SAFETY: nginx writes its clock on this thread only.
    let now = unsafe { ngx_current_msec };
    if LAST
        .get()
        .is_some_and(|last| now.wrapping_sub(last) < WARN_EVERY)
    {
        return;
    }
    LAST.set(Some(now));
    // SAFETY: see above.
    unsafe {
        log_line!(
            NGX_LOG_WARN,
            log,
            "autocompress: \"autocompress_memory\" is used up, {} bytes by responses under way: \
             this one is {fate}, and others may follow without a line for a minute",
            cache::in_use()
        );
    }
}

/// What the client's Accept-Encoding lines say; `first` is null without one.
///
/// # Safety
/// `first` must be null, or the first of these lines in a live request.
pub unsafe fn client_weights(first: *const ngx_table_elt_t) -> Weights {
    // SAFETY: nginx links the lines of one name, and they live as long as the request.
    unsafe {
        let lines = iter::successors(first.as_ref(), |line| line.next.as_ref());
        weights(lines.map(|line| line.value.as_bytes()))
    }
}

/// The module's configuration for the location of the request.
///
/// # Safety
/// `r` must be a live request.
pub(super) unsafe fn loc_conf(r: *mut ngx_http_request_t) -> *mut LocConf {
    // SAFETY: r is live, and create_loc_conf made this module's entry.
    unsafe {
        (*(*r)
            .loc_conf
            .add(ngx_http_autocompress_filter_module.ctx_index))
        .cast()
    }
}

/// Why no client gets the response compressed, if there is a reason. These are the rules of
/// stock gzip, in its order.
unsafe fn incompressible(r: *mut ngx_http_request_t, admission: Admission) -> Option<Reason> {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let conf = &*loc_conf(r);
        let out = &raw mut (*r).headers_out;
        let encoding = (*out).content_encoding;

        // The call is only for the other statuses.
        let status = matches!(
            (*out).status as ngx_int_t,
            NGX_HTTP_OK | NGX_HTTP_FORBIDDEN | NGX_HTTP_NOT_FOUND
        ) || autocompress_angie_status((*out).status) != 0;
        if !status {
            return Some(Reason::Status);
        }
        if !encoding.is_null() && (*encoding).value.len != 0 {
            return Some(Reason::Header);
        }
        let length = (*out).content_length_n;
        if length != -1 && length < conf.min_length {
            return Some(Reason::Length);
        }
        // nginx reads the hash and caches the lowercased type on the request.
        if !built_in_type(r, conf)
            && ngx_http_test_content_type(r, (&raw const conf.types).cast_mut()).is_null()
            && !old_type(r, conf)
        {
            return Some(Reason::Type);
        }
        (admission == Admission::Reserve && autocompress_header_only(r) != 0)
            .then_some(Reason::Status)
    }
}

/// Whether the location has `autocompress on`, and that compresses the type of the response
/// without a directive.
unsafe fn built_in_type(r: *mut ngx_http_request_t, conf: &LocConf) -> bool {
    if conf.mode != Mode::On {
        return false;
    }
    // SAFETY: r is live. The length without parameters is at most that of the whole.
    unsafe {
        let out = &raw const (*r).headers_out;
        let text = (*out).content_type.as_bytes();
        text.get(..(*out).content_type_len)
            .is_some_and(types::compresses_well)
    }
}

/// Whether the location has `autocompress on`, and `brotli_types` or `zstd_types` has the type
/// of the response.
unsafe fn old_type(r: *mut ngx_http_request_t, conf: &LocConf) -> bool {
    if conf.mode != Mode::On {
        return false;
    }
    let Settings { brotli, zstd, .. } = conf.old();
    // The hashes also have the types that hold without a directive.
    [
        (brotli.types.given(), &raw const brotli.types_hash),
        (zstd.types.given(), &raw const zstd.types_hash),
    ]
    .into_iter()
    .filter(|(types, _)| types.is_some())
    // SAFETY: r is live, and nginx only reads the table.
    .any(|(_, hash)| unsafe { !ngx_http_test_content_type(r, hash.cast_mut()).is_null() })
}

/// Whether the response has a header that forbids another body or that is only true
/// for this one. Stock gzip has no such rule.
pub(crate) unsafe fn fixed(r: *mut ngx_http_request_t, admission: Admission) -> bool {
    // SAFETY: r is live. Check uses the snapshot for the corresponding 200.
    unsafe {
        let page_policy = match admission {
            // The 304 can have other headers than its 200, so they do not count.
            Admission::Check => not_modified::fixed(r),
            Admission::Reserve => None,
        };
        page_policy.unwrap_or_else(|| has_fixed_header(r))
    }
}

/// `fixed()` for the headers that the request has now.
pub(crate) unsafe fn has_fixed_header(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r and its outgoing headers are live in the header filter or probe.
    unsafe {
        has_response_header(r, |header| {
            fixes(header.key.as_bytes(), header.value.as_bytes())
        })
    }
}

/// Whether a header that nginx will send satisfies the predicate.
///
/// # Safety
/// `r` must be a live request.
pub(super) unsafe fn has_response_header(
    r: *mut ngx_http_request_t,
    matches: impl Fn(&ngx_table_elt_t) -> bool,
) -> bool {
    // SAFETY: r is live. Every part of nginx's list has nelts headers.
    unsafe {
        let mut part = &raw const (*r).headers_out.headers.part;
        while !part.is_null() {
            let headers: *const ngx_table_elt_t = (*part).elts.cast();
            for i in 0..(*part).nelts {
                let header = &*headers.add(i);
                // nginx does not send a header with hash 0.
                if header.hash != 0 && matches(header) {
                    return true;
                }
            }
            part = (*part).next;
        }
    }
    false
}

/// `has_fixed_header()` for one header.
fn fixes(name: &[u8], value: &[u8]) -> bool {
    // Most names have another length, so few are compared.
    match name.len() {
        // RFC 9530, RFC 3230 for the old one, and Content-MD5 from RFC 2616,
        // section 14.15. All are taken after the content coding, so gzip makes
        // each of them wrong.
        6 => name.eq_ignore_ascii_case(b"Digest"),
        11 => {
            name.eq_ignore_ascii_case(b"Repr-Digest") || name.eq_ignore_ascii_case(b"Content-MD5")
        }
        14 => name.eq_ignore_ascii_case(b"Content-Digest"),
        13 => cache_control_fixes(name, value),
        _ => false,
    }
}

fn cache_control_fixes(name: &[u8], value: &[u8]) -> bool {
    name.eq_ignore_ascii_case(b"Cache-Control")
        && may_have_no_transform(value)
        && no_transform(value)
}

/// False when a value cannot hold `no-transform`, because the twelve bytes are not
/// in it. Most values do not, and this is quicker than to parse them.
fn may_have_no_transform(value: &[u8]) -> bool {
    // Compares only around a "-", which the name has once, as its third byte.
    value.len() >= 12
        && (2..=value.len() - 10)
            .any(|i| value[i] == b'-' && value[i - 2..i + 10].eq_ignore_ascii_case(b"no-transform"))
}

/// Whether a `Cache-Control` value has the directive `no-transform`. A directive is
/// known by its name alone (RFC 9111, section 5.2), so an argument changes nothing.
fn no_transform(value: &[u8]) -> bool {
    cache_control_has(value, |name| name.eq_ignore_ascii_case(b"no-transform"))
}

fn cache_control_has(value: &[u8], matches: impl Fn(&[u8]) -> bool) -> bool {
    let (mut quoted, mut escaped) = (false, false);
    value
        .split(|&c| {
            match c {
                _ if escaped => escaped = false,
                b'\\' => escaped = quoted,
                b'"' => quoted = !quoted,
                _ => return c == b',' && !quoted,
            }
            false
        })
        .filter_map(|directive| directive.split(|&c| c == b'=').next())
        .any(|name| matches(name.trim_ascii()))
}

/// Check final response headers as well, including fields added after capture.
unsafe fn cache_turbo_veto(r: *mut ngx_http_request_t, admission: Admission) -> bool {
    // SAFETY: r and its outgoing headers are live in the header filter.
    unsafe {
        match autocompress_cache_turbo_policy(r) {
            NGX_DECLINED => false,
            OK => {
                let page_policy = match admission {
                    Admission::Check => not_modified::cache_turbo_veto(r),
                    Admission::Reserve => None,
                };
                page_policy.unwrap_or_else(|| cache_turbo_header_veto(r))
            }
            _ => true,
        }
    }
}

pub(crate) unsafe fn cache_turbo_header_veto(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r and its outgoing headers are live in the header filter or probe.
    unsafe {
        has_response_header(r, |header| {
            let name = header.key.as_bytes();
            name.eq_ignore_ascii_case(b"Set-Cookie")
                || (name.eq_ignore_ascii_case(b"Cache-Control")
                    && cache_control_has(header.value.as_bytes(), |directive| {
                        [b"private".as_slice(), b"no-store", b"no-cache"]
                            .iter()
                            .any(|private| directive.eq_ignore_ascii_case(private))
                    }))
        })
    }
}

/// For `autocompress_breach_guard`: whether another site may have made the browser send this
/// request, with the visitor's cookies or password. The response can then hold a secret
/// next to text which that site chose, and its compressed length tells how much the two
/// are alike (the BREACH attack). Anything but a clear no is a yes.
unsafe fn may_leak(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live, see the module comment, and so is its main request, whose
    // headers are the ones that the client sent. nginx changes none of them now.
    let input = unsafe { &(*(*r).main).headers_in };
    // nginx fills these in whatever the letter case of the name, and joins or links the
    // cookies of a request with more than one.
    if input.cookie.is_null() && input.authorization.is_null() {
        return false;
    }
    // SAFETY: this is nginx's list of request headers.
    let mut sites = unsafe { list_iterator(&input.headers) }
        .filter(|(name, _)| name.as_bytes().eq_ignore_ascii_case(b"Sec-Fetch-Site"))
        .map(|(_, site)| site.as_bytes());
    // Browsers send it once, in lower case, and scripts cannot set it. "none" is for
    // what the visitor did: a bookmark, or an address typed in.
    !matches!(
        (sites.next(), sites.next()),
        (Some(b"same-origin" | b"none"), None)
    )
}

/// The header for a content coding. nginx does not send a header with hash 0.
fn content_encoding(hash: ngx_uint_t, coding: ngx_str_t) -> ngx_table_elt_t {
    ngx_table_elt_t {
        hash,
        key: ngx_string!("Content-Encoding"),
        value: coding,
        lowcase_key: ptr::null_mut(),
        next: ptr::null_mut(),
    }
}

/// Sends the headers on so that stock gzip, which comes later, leaves the response
/// alone too. It would ask for Vary even without compressing, and that is up to the
/// caller here. It skips a response with a content coding, so it sees one, which is not
/// sent.
unsafe fn pass_unchanged(r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
    let mut identity = content_encoding(0, ngx_string!("identity"));
    // SAFETY: r is live, and the pointer to identity is gone before this returns.
    unsafe {
        let encoding = &raw mut (*r).headers_out.content_encoding;
        let before = encoding.replace(&raw mut identity);
        let rc = next_header(r);
        encoding.write(before);
        rc
    }
}

/// Sets up the compression and marks the response with the coding.
unsafe fn start(r: *mut ngx_http_request_t, plan: Plan) -> Result<(), Failed> {
    let name = coding_name(plan.coding, plan.kind.wrapper);
    // SAFETY: r is live; ngx_list_push returns room for one header or null. nginx only
    // reads the name of the coding.
    unsafe {
        // The answer to HEAD has the headers of GET, but no body to compress.
        if (*r).method != NGX_HTTP_HEAD {
            Ctx::attach(r, plan)?;
        }

        let name = ngx_str_t {
            len: name.len(),
            data: name.as_ptr().cast_mut(),
        };
        let out = &raw mut (*r).headers_out;
        let header = allocated(ngx_list_push(&raw mut (*out).headers))?.cast();
        header.write(content_encoding(1, name));
        (*out).content_encoding = header.as_ptr();

        autocompress_mark_compressed(r);
    }
    Ok(())
}

/// The name of a coding in HTTP: with a dictionary that the client named, it has another one.
fn coding_name(coding: Coding, wrapper: Wrapper) -> &'static str {
    match wrapper {
        Wrapper::Dcz => "dcz",
        Wrapper::Dcb => "dcb",
        _ => coding.name(),
    }
}

/// What a variable of this module shows.
#[derive(Clone, Copy)]
enum Variable {
    Coding,
    Level,
    Step,
    Ratio,
    BytesIn,
    BytesOut,
    Reason,
    CpuBudget,
    Accept,
}

/// The variables; nginx hands their place in this list to `variable()`.
const VARIABLES: [(ngx_str_t, Variable); 9] = [
    (ngx_string!("autocompress_coding"), Variable::Coding),
    (ngx_string!("autocompress_level"), Variable::Level),
    (ngx_string!("autocompress_step"), Variable::Step),
    (ngx_string!("autocompress_ratio"), Variable::Ratio),
    (ngx_string!("autocompress_bytes_in"), Variable::BytesIn),
    (ngx_string!("autocompress_bytes_out"), Variable::BytesOut),
    (ngx_string!("autocompress_reason"), Variable::Reason),
    (ngx_string!("autocompress_accept"), Variable::Accept),
    (ngx_string!("autocompress_cpu_budget"), Variable::CpuBudget),
];

/// Defines the variables. None if there is no memory.
///
/// # Safety
/// Only for the module's preconfiguration callback, with its live configuration.
pub unsafe fn add_variables(cf: *mut ngx_conf_t) -> Option<()> {
    for (place, (mut name, _)) in VARIABLES.into_iter().enumerate() {
        // SAFETY: see above; nginx copies the name.
        unsafe {
            let variable = ngx_http_add_variable(cf, &mut name, NGX_HTTP_VAR_NOCACHEABLE);
            let variable = variable.as_mut()?;
            variable.get_handler = Some(self::variable);
            variable.data = place;
        }
    }
    Some(())
}

/// The value of a variable of `VARIABLES`. In a subrequest it is that of the main request,
/// whose body is the one that the client gets.
unsafe extern "C" fn variable(
    r: *mut ngx_http_request_t,
    v: *mut ngx_http_variable_value_t,
    place: usize,
) -> ngx_int_t {
    // SAFETY: r is live, and so is its main request; v is the variable to fill in. For the
    // facts see `facts()`.
    unsafe {
        let r = (*r).main;
        let facts = facts(r);
        let sizes = facts.map(|facts| facts.sizes).filter(|sizes| sizes.1 != 0);
        match VARIABLES[place].1 {
            Variable::Coding => answer(r, v, facts.map(Facts::name)),
            Variable::Level => answer(r, v, facts.and_then(|facts| facts.level)),
            Variable::Step => answer(r, v, facts.and_then(|facts| facts.step)),
            Variable::Ratio => answer(r, v, sizes.map(Ratio)),
            Variable::BytesIn => answer(r, v, sizes.map(|sizes| sizes.0)),
            Variable::BytesOut => answer(r, v, sizes.map(|sizes| sizes.1)),
            Variable::Reason if (*loc_conf(r)).mode == Mode::Off => answer(r, v, Some("off")),
            Variable::Reason => {
                let place = (*context(r)).addr().wrapping_sub(1);
                answer(r, v, REASONS.get(place))
            }
            Variable::CpuBudget => {
                let plain = (*context(r)).addr() == Reason::CpuBudget as usize;
                let word = match facts {
                    Some(facts) => facts.cheaper.then_some("cheaper"),
                    None => plain.then_some("plain"),
                };
                answer(r, v, word)
            }
            Variable::Accept => {
                let accept = Accept(client_weights((*r).headers_in.accept_encoding));
                answer(r, v, Some(accept))
            }
        }
    }
}

/// `$gzip_ratio`.
pub unsafe extern "C" fn gzip_ratio(
    r: *mut ngx_http_request_t,
    v: *mut ngx_http_variable_value_t,
    _data: usize,
) -> ngx_int_t {
    // SAFETY: as in `variable()`.
    unsafe {
        let gzip = facts(r).filter(|facts| facts.coding == Coding::Gzip && facts.sizes.1 != 0);
        answer(r, v, gzip.map(|facts| Ratio(facts.sizes)))
    }
}

/// A variable of an old module.
#[derive(Clone, Copy)]
#[repr(usize)]
pub enum OldVariable {
    BrotliRatio,
    ZstdRatio,
    ZstdBytesIn,
    ZstdBytesOut,
}

/// The value of the `OldVariable` with this number, for a response with that coding.
pub unsafe extern "C" fn old_variable(
    r: *mut ngx_http_request_t,
    v: *mut ngx_http_variable_value_t,
    shown: usize,
) -> ngx_int_t {
    const BROTLI_RATIO: usize = OldVariable::BrotliRatio as usize;
    const ZSTD_RATIO: usize = OldVariable::ZstdRatio as usize;
    const ZSTD_BYTES_IN: usize = OldVariable::ZstdBytesIn as usize;
    let coding = match shown {
        BROTLI_RATIO => Coding::Br,
        _ => Coding::Zstd,
    };
    // SAFETY: as in `variable()`.
    unsafe {
        let sizes = facts(r)
            .filter(|facts| facts.coding == coding)
            .map(|facts| {
                // The zstd module does not count what goes before a dcz body, so neither does
                // this for dcb.
                let before = facts.wrapper.prologue() as u64;
                (facts.sizes.0, facts.sizes.1.saturating_sub(before))
            })
            // The ratios divide by it.
            .filter(|sizes| sizes.1 != 0);
        match shown {
            BROTLI_RATIO => answer(r, v, sizes.map(Ratio)),
            ZSTD_RATIO => answer(r, v, sizes.map(LongRatio)),
            ZSTD_BYTES_IN => answer(r, v, sizes.map(|sizes| sizes.0)),
            _ => answer(r, v, sizes.map(|sizes| sizes.1)),
        }
    }
}

/// `$zstd_dcz_dict_hit`: 1 if the request would get dcz in this location, as far as the request
/// decides that.
pub unsafe extern "C" fn dictionary_hit(
    r: *mut ngx_http_request_t,
    v: *mut ngx_http_variable_value_t,
    _data: usize,
) -> ngx_int_t {
    // SAFETY: r is live, and v is the variable to fill in.
    unsafe {
        let conf = &*loc_conf(r);
        let client = client_weights((*r).headers_in.accept_encoding);
        let hit = named_dictionary(r, conf, &client)
            .is_some_and(|offer| offer.coding() == Coding::Zstd)
            && (conf.mode != Mode::On || autocompress_allowed(r) != 0);
        answer(r, v, hit.then_some(1))
    }
}

/// `Ratio` as the zstd module writes it: three digits, and not rounded.
struct LongRatio((u64, u64));

impl fmt::Display for LongRatio {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (plain, packed) = self.0;
        let thousandths = plain % packed * 1000 / packed;
        write!(f, "{}.{thousandths:03}", plain / packed)
    }
}

/// How many times smaller a body became, from its two sizes. With the same rounding and
/// format as nginx's own `$gzip_ratio`.
struct Ratio((u64, u64));

impl fmt::Display for Ratio {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (plain, packed) = self.0;
        let ratio = (plain * 1000 / packed + 5) / 10;
        write!(f, "{}.{:02}", ratio / 100, ratio % 100)
    }
}

/// The codings that a client accepts, always in the same order.
struct Accept(Weights);

impl fmt::Display for Accept {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Weights {
            zstd,
            br,
            gzip,
            deflate,
            ..
        } = self.0;
        let mut comma = "";
        for (name, weight) in [
            ("zstd", zstd),
            ("br", br),
            ("gzip", gzip),
            ("deflate", deflate),
        ] {
            if weight != 0 {
                write!(f, "{comma}{name}")?;
                comma = ",";
            }
        }
        Ok(())
    }
}

/// Marks a variable as missing, including when nginx passes uninitialized output storage.
///
/// # Safety
/// `value` must be aligned and writable.
pub(crate) unsafe fn variable_not_found(value: *mut ngx_http_variable_value_t) -> ngx_int_t {
    unsafe {
        let flags = ngx_http_variable_value_t::new_bitfield_1(0, 0, 0, 1, 0);
        (&raw mut (*value)._bitfield_1).write(flags);
        (&raw mut (*value).data).write(ptr::null_mut());
    }
    OK
}

/// Fills in a variable: with the value, or with "not found", which a log shows as "-".
///
/// # Safety
/// `r` must be a live request, and `v` must be aligned and writable.
pub unsafe fn answer(
    r: *mut ngx_http_request_t,
    v: *mut ngx_http_variable_value_t,
    value: Option<impl fmt::Display>,
) -> ngx_int_t {
    // The longest value is a ratio: two u64 and a dot.
    let mut text = [0; 2 * 20 + 1];
    let mut rest = &mut text[..];
    if let Some(value) = value {
        _ = write!(rest, "{value}");
    }
    let left = rest.len();
    let text = &text[..text.len() - left];
    // SAFETY: r is live, and v is the variable to fill in.
    unsafe {
        if text.is_empty() {
            return variable_not_found(v);
        }
        let data: *mut u8 = ngx_pnalloc((*r).pool, text.len()).cast();
        if data.is_null() {
            return ERROR;
        }
        data.copy_from_nonoverlapping(text.as_ptr(), text.len());
        // Length, valid, not cacheable, not found, escape.
        (*v)._bitfield_1 = ngx_http_variable_value_t::new_bitfield_1(text.len() as u32, 1, 0, 0, 0);
        (*v).data = data;
    }
    OK
}

/// What the request's context for this module points to. Lives in the request pool.
struct Shared {
    /// `body_filter` has a `&mut` to this while the next filters run.
    ctx: Ctx,
    /// The variables read this while the next filters run, so it is outside of `Ctx` and
    /// used through raw pointers only.
    facts: Facts,
    /// The timer, and what a pause posts. nginx has pointers to it, so it is outside too.
    event: ngx_event_t,
}

/// What there is to know about a compressed response.
#[derive(Clone, Copy)]
struct Facts {
    coding: Coding,
    /// Tells whether it is with a dictionary that the client named.
    wrapper: Wrapper,
    /// The level of the compressor, once there is one.
    level: Option<i32>,
    /// The step at which it was chosen, with `autocompress on`: that of the load, or the one
    /// that the CPU budget asks for if it is higher.
    step: Option<usize>,
    /// The CPU budget of the server asked for that step.
    cheaper: bool,
    /// The size of the whole body before and after compression, once it is done.
    sizes: (u64, u64),
}

impl Facts {
    fn name(self) -> &'static str {
        coding_name(self.coding, self.wrapper)
    }
}

/// The facts of a request, if its response is compressed.
unsafe fn facts(r: *mut ngx_http_request_t) -> Option<Facts> {
    // SAFETY: r is live. The context was set by attach() if there is one. body_filter() can
    // be on the stack, with a `&mut Ctx`: a later filter evaluates limit_rate, which can use
    // a variable. So this makes no reference, and copies only the facts, which are no part
    // of the Ctx.
    unsafe {
        let shared = shared(r);
        if shared.is_null() {
            return None;
        }
        Some((*shared).facts)
    }
}

/// Where the response is in the compressor.
struct Ctx {
    /// Present from the first compressor call to the last.
    compressor: Option<Compressor>,
    /// The kind of that compressor. Chosen before it is taken, never changed after.
    kind: Kind,
    /// The level that `first_size()` can make of it, if the whole body is here.
    levels: Levels,
    /// For that compressor.
    dictionary: Option<Offer>,
    /// The time in the compressor counts for the load controller.
    timed: bool,
    /// It counts for the CPU budget of the server too.
    charge: Option<Charge>,
    /// The length of the body, if it is certain before the compressor is taken.
    length: Option<u64>,
    /// The memory that the response counts for, and the most that all of them can.
    share: Share,
    budget: usize,
    reuse_limit: usize,
    /// As in `Plan`.
    buffers: ngx_bufs_t,
    no_buffer: bool,
    early: bool,
    /// The last byte is compressed; whatever follows passes through.
    done: bool,
    /// The request pool's log.
    log: *mut ngx_log_t,
    /// Buffers from nginx that the compressor has not seen yet.
    input: *mut ngx_chain_t,
    /// The buffer being compressed. None as soon as all of it is consumed,
    /// because its owner may then reuse it.
    in_buf: Option<NonNull<ngx_buf_t>>,
    /// What `in_buf` asked for, until the compressor has done it.
    op: Op,
    /// The last step was not done, so the same `op` follows.
    again: bool,
    /// The output buffer being filled.
    out_buf: Option<NonNull<ngx_buf_t>>,
    /// Output buffers to send, being sent, and ready for reuse.
    out: *mut ngx_chain_t,
    out_last: *mut ngx_chain_t,
    busy: *mut ngx_chain_t,
    free: *mut ngx_chain_t,
    /// Output buffers allocated so far.
    bufs: ngx_int_t,
    /// The size of the next one; 0 is for `first_size()` to decide.
    buf_size: usize,
    /// All output buffers are busy.
    nomem: bool,
    /// The time slice was over with work left, and nginx's event loop goes on first. The
    /// response goes on with `event`.
    paused: bool,
    slice: Slice,
    /// The response was cut off, and the compressor may be in any state: it must not
    /// run again. nginx sends nothing more after an error either, whoever calls this
    /// filter again: ngx_http_output_filter() sets c->error, ngx_http_write_filter()
    /// checks it.
    failed: bool,
    /// What the compressor has read and written so far.
    total: (u64, u64),
    /// The ones in `Shared`.
    facts: *mut Facts,
    event: *mut ngx_event_t,
}

/// How much the compressor of a response has done since nginx's event loop came by.
#[derive(Default)]
struct Slice {
    /// nginx's clock then. The loop sets it once each time.
    began: ngx_msec_t,
    /// What the compressor has read and written since.
    bytes: usize,
    /// When it had done `UNTIMED` bytes.
    clock: Option<Instant>,
    over: bool,
}

impl Slice {
    /// Runs one step of the compressor.
    fn time(
        &mut self,
        step: impl FnOnce() -> Result<Step, CodecError>,
    ) -> Result<Step, CodecError> {
        if self.clock.is_none() && self.bytes >= UNTIMED {
            self.clock = Some(Instant::now());
        }
        let step = step()?;
        self.bytes += step.read + step.written;
        self.over = self.clock.is_some_and(|clock| clock.elapsed() >= SLICE);
        Ok(step)
    }
}

const _: () = assert!(
    align_of::<Shared>() <= align_of::<usize>(),
    "nginx's pools align to a word only, this module needs more"
);

/// The place for the request's context of this module.
unsafe fn context(r: *mut ngx_http_request_t) -> *mut *mut c_void {
    // SAFETY: r is live, and nginx has a place for every module's context.
    unsafe { (*r).ctx.add(ngx_http_autocompress_filter_module.ctx_index) }
}

/// The request's context for this module, or null if the response is not compressed. Then
/// the number of a `Reason` can be in its place, which no object has as its address.
unsafe fn shared(r: *mut ngx_http_request_t) -> *mut Shared {
    // SAFETY: r is live.
    let shared = unsafe { *context(r) };
    if shared.addr() <= REASONS.len() {
        return ptr::null_mut();
    }
    shared.cast()
}

/// Runs when nginx destroys the request pool.
unsafe extern "C" fn cleanup(data: *mut c_void) {
    // SAFETY: data is the Shared written by attach(), and its memory is still there.
    // The reference is exclusive: nginx runs a cleanup once, and destroys the pool
    // only when it is done with the request, so never from inside a filter.
    let ctx = unsafe { &mut (*data.cast::<Shared>()).ctx };
    _ = catch_unwind(AssertUnwindSafe(|| ctx.release()));
}

/// Runs from nginx's event loop: once a second for a look at the client, and after a pause.
unsafe extern "C" fn on_event(event: *mut ngx_event_t) {
    // SAFETY: event is the one in the Shared written by attach(), and points to its connection.
    // release() has taken it back if the request is gone or needs it no more. No filter is on
    // the stack, so there is no other reference to the Ctx; the one in body_filter() ends with
    // it. Nothing called here frees the request: autocompress_resume() leaves that to an event.
    // Nothing outside catch_unwind() can panic.
    unsafe {
        let c: *mut ngx_connection_t = (*event).data.cast();
        if autocompress_expired(event) == 0 {
            // The request that nginx is busy with, which can be a subrequest: what is compressed
            // is the page that it is a part of.
            let active: *mut ngx_http_request_t = (*c).data.cast();
            // After an error it fails again when nginx calls it.
            _ = body_filter((*active).main, ptr::null_mut());
            autocompress_resume(c);
        } else if watch::client_gone(c) {
            let shared = event.byte_sub(offset_of!(Shared, event)).cast::<Shared>();
            let ctx = &mut (*shared).ctx;
            // For nginx the response has not ended: it is still marked as buffered.
            ctx.failed = true;
            _ = catch_unwind(AssertUnwindSafe(|| ctx.release()));
        } else {
            watch::watch(event);
        }
    }
}

/// Every body call of every response comes through here, so this is only the test for
/// one that is not compressed, or no longer.
unsafe extern "C" fn body_filter(r: *mut ngx_http_request_t, input: *mut ngx_chain_t) -> ngx_int_t {
    // SAFETY: r is live. The context is null or set by attach(). It is read through the
    // raw pointer, without a reference. Nothing here can panic.
    unsafe {
        let shared = shared(r);
        if shared.is_null() || ((*shared).ctx.done && !(*shared).ctx.failed) {
            return next_body(r, input).unwrap_or(ERROR);
        }
        filter_body(r, input, shared)
    }
}

/// `body_filter()` for a response that is being compressed. Not inlined and
/// `extern "C"` for the same reasons as `filter_header()`.
///
/// # Safety
/// `shared` is the context of `r`, and there is no reference to its `Ctx`.
#[inline(never)]
unsafe extern "C" fn filter_body(
    r: *mut ngx_http_request_t,
    input: *mut ngx_chain_t,
    shared: *mut Shared,
) -> ngx_int_t {
    // SAFETY: r is live. The context was set by attach(), and only this
    // call uses the Ctx in it: the variables, which the filters after this one can
    // evaluate, read only the facts next to it. A filter that runs before this one can
    // start a second header pass for the same request
    // (ngx_http_filter_finalize_request), but then this function is not on the stack
    // and nginx has cleared the context. The filters after this one never re-enter it.
    unsafe {
        contained(r, "body filter", || {
            let ctx = &mut (*shared).ctx;
            // Stays set after an error or a panic. The first of them has seen to the reset.
            if replace(&mut ctx.failed, true) {
                return Ok(ERROR);
            }
            // The compressor can take much before it gives output, and only that would fail.
            let result = if watch::client_gone((*r).connection) {
                Err(Failed)
            } else {
                ctx.filter(r, input)
            };
            if result.is_ok() {
                ctx.failed = false;
                if !ctx.done {
                    watch::watch(ctx.event);
                }
            } else {
                // The request can go on for long: nginx reads the rest for its cache.
                ctx.release();
            }
            result
        })
    }
}

/// Ends the compression after an error in a filter before this one, which passes nothing more
/// on. `body_filter()` would not learn of it, and the compressor would stay until the end of the
/// request. If `r` is a part of a page, that page is cut off, and it is what is compressed.
///
/// # Safety
/// `r` is live, and `body_filter()` is not on the stack for its main request: the caller is a
/// filter before it, after the call of the next one.
#[cfg(any(feature = "brotli", feature = "zstd"))]
pub(crate) unsafe fn give_up(r: *mut ngx_http_request_t) {
    // SAFETY: see above, so there is no other reference to the Ctx, which attach() has set if
    // there is one. All that release() frees is out of the context then, and with `failed`
    // filter_body() touches nothing in it any more.
    unsafe {
        let shared = shared((*r).main);
        if !shared.is_null() {
            let ctx = &mut (*shared).ctx;
            ctx.failed = true;
            ctx.release();
        }
    }
}

unsafe fn next_body(
    r: *mut ngx_http_request_t,
    chain: *mut ngx_chain_t,
) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_BODY was set by install() before any request.
    match unsafe { NEXT_BODY.map(|next| next(r, chain)) } {
        None | Some(ERROR) => Err(Failed),
        Some(rc) => Ok(rc),
    }
}

/// Takes the first buffer off a chain that is not empty. Its link goes back to the pool,
/// as with `ngx_free_chain()`, which is a macro.
pub(crate) unsafe fn pop(pool: *mut ngx_pool_t, chain: &mut *mut ngx_chain_t) -> *mut ngx_buf_t {
    // SAFETY: the caller owns the chain, whose links came from this pool.
    unsafe {
        let link = *chain;
        *chain = replace(&mut (*link).next, (*pool).chain);
        (*pool).chain = link;
        (*link).buf
    }
}

/// The unread bytes in a buffer. Both pointers are null in one that only marks the end.
pub(crate) fn unread(b: &ngx_buf_t) -> usize {
    b.last.addr() - b.pos.addr()
}

/// An empty buffer that only passes on a flush. The filters after this one can hold
/// on to it, so it is never one of the output buffers, which are used again.
pub(crate) unsafe fn flush_buf(r: *mut ngx_http_request_t) -> Result<*mut ngx_buf_t, Failed> {
    // SAFETY: r is live, and zeroed memory is a valid buffer without data.
    unsafe {
        let b = allocated(ngx_pcalloc((*r).pool, size_of::<ngx_buf_t>()))?;
        let b: *mut ngx_buf_t = b.cast().as_ptr();
        (*b).set_flush(1);
        Ok(b)
    }
}

impl Ctx {
    /// Gives the request a context. The length of the response must still be there.
    unsafe fn attach(r: *mut ngx_http_request_t, plan: Plan) -> Result<(), Failed> {
        // SAFETY: r is live. The cleanup data has room for a Shared, at nginx's
        // word alignment, which is enough: see the assertion above.
        unsafe {
            let entry = allocated(ngx_pool_cleanup_add((*r).pool, size_of::<Shared>()))?.as_ptr();
            let conf = loc_conf(r);
            let length = usize::try_from((*r).headers_out.content_length_n);
            // Most responses are small, so the first buffer is no larger than this
            // one should need. If it is too small, the rest takes another buffer
            // or, if there is only one, another round.
            let first = length.map_or(0, |length| {
                plan.kind.most_output(length).min(plan.buffers.size)
            });
            let step = match plan.levels {
                Levels::Chosen(step) => Some(step),
                Levels::Small(_) | Levels::Set(_) | Levels::Fixed => None,
            };
            let shared: *mut Shared = (*entry).data.cast();
            let ctx = Self {
                compressor: None,
                kind: plan.kind,
                levels: plan.levels,
                dictionary: plan.dictionary,
                timed: step.is_some_and(|step| step != 0),
                charge: plan.charge,
                length: plan.length,
                share: plan.share,
                budget: (*conf).memory,
                reuse_limit: plan.reuse_limit,
                buffers: plan.buffers,
                no_buffer: plan.no_buffer,
                early: plan.early,
                done: false,
                log: (*(*r).pool).log,
                input: ptr::null_mut(),
                in_buf: None,
                op: Op::Run,
                again: false,
                out_buf: None,
                out: ptr::null_mut(),
                out_last: ptr::null_mut(),
                busy: ptr::null_mut(),
                free: ptr::null_mut(),
                bufs: 0,
                buf_size: first,
                nomem: false,
                paused: false,
                slice: Slice::default(),
                failed: false,
                total: (0, 0),
                facts: &raw mut (*shared).facts,
                event: &raw mut (*shared).event,
            };
            let cheaper = plan.charge.is_some_and(|charge| charge.cheaper);
            let facts = Facts {
                coding: plan.coding,
                wrapper: plan.kind.wrapper,
                level: None,
                step,
                cheaper,
                sizes: (0, 0),
            };
            (&raw mut (*shared).ctx).write(ctx);
            (&raw mut (*shared).facts).write(facts);
            watch::start(&raw mut (*shared).event, r, Some(on_event));
            (*entry).handler = Some(cleanup);
            *context(r) = (*entry).data;
        }
        Ok(())
    }

    /// Takes a compressor for this response. Not inlined: finding the thread-local list
    /// takes a call, which the compiler would move to where every body call makes it.
    #[inline(never)]
    fn acquire(&self) -> Result<Compressor, Failed> {
        let level = self.kind.level;
        let taken = cache::take(self.kind, self.reuse_limit).and_then(|(mut compressor, used)| {
            if let Some(length) = self.length {
                compressor.encoder.set_length(length)?;
            }
            if let Some(dictionary) = self.dictionary {
                dictionary.attach(&mut compressor.encoder)?;
            }
            Ok((compressor, used))
        });
        // SAFETY: the log is that of the request pool, which is live. The facts live as long
        // as the request, and nothing has a reference to them.
        unsafe {
            (*self.facts).level = Some(level);
            match &taken {
                Ok((_, used)) => log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "autocompress: compressor {}, level {level}",
                    if *used { "reused" } else { "created" }
                ),
                Err(_) => log_line!(
                    NGX_LOG_EMERG,
                    self.log,
                    "autocompress: no memory for a compressor, request ended"
                ),
            }
        }
        taken.map(|(compressor, _)| compressor).map_err(|_| Failed)
    }

    /// Gives the compressor back, if the context has one, and the memory that the response
    /// counted for. Not inlined, like `acquire()`.
    #[inline(never)]
    fn release(&mut self) {
        // SAFETY: attach() has set the event, and the request is live.
        unsafe { watch::stop(self.event) };
        self.share = Share::default();
        if let Some(compressor) = self.compressor.take() {
            // done is set when the compressor reports the end, and only then.
            cache::put(compressor, self.done, self.budget);
            // SAFETY: the log is that of the request pool, which is live.
            unsafe {
                log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "autocompress: compressor returned, {} idle",
                    cache::idle()
                );
                log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "autocompress: idle compressors take {} bytes",
                    cache::memory()
                );
                log_line!(
                    NGX_LOG_DEBUG,
                    self.log,
                    "autocompress: other responses take {} bytes",
                    cache::in_use()
                );
            }
        }
    }

    unsafe fn filter(
        &mut self,
        r: *mut ngx_http_request_t,
        input: *mut ngx_chain_t,
    ) -> Result<ngx_int_t, Failed> {
        // SAFETY: r is live, and input is null or a chain from nginx.
        unsafe {
            if !input.is_null() {
                if ngx_chain_add_copy((*r).pool, &mut self.input, input) != OK {
                    return Err(Failed);
                }
                let c = (*r).connection;
                (*c).set_buffered((*c).buffered() | NGX_HTTP_GZIP_BUFFERED);
            }

            let now = ngx_current_msec;
            if self.paused || self.slice.began != now {
                // Not every call comes from the event loop: nginx's event pipe can make
                // several without going back to it.
                if self.paused && autocompress_posted(self.event) != 0 {
                    return Ok(AGAIN);
                }
                self.paused = false;
                self.slice = Slice {
                    began: now,
                    ..Slice::default()
                };
            }

            // Buffers still being sent get a push, once.
            let mut push = !self.busy.is_null();
            if self.nomem {
                self.send(r)?;
                push = false;
            }

            loop {
                while self.load(r)? {
                    let Some(b) = self.make_room(r)? else { break };
                    if self.compress(r, b)? || self.slice.over {
                        break;
                    }
                }

                let nothing = self.out.is_null() && !push;
                if !nothing {
                    let rc = self.send(r)?;
                    push = false;
                    if self.done {
                        return Ok(rc);
                    }
                }
                if self.slice.over && self.has_work() {
                    let at_once = self.no_buffer || self.early;
                    self.paused = autocompress_pause(r, at_once.into(), self.event) != 0;
                    if self.paused {
                        log_line!(
                            NGX_LOG_DEBUG,
                            self.log,
                            "autocompress: pause after {} bytes",
                            self.slice.bytes
                        );
                        return Ok(AGAIN);
                    }
                    self.slice = Slice::default();
                } else if nothing {
                    return Ok(if self.busy.is_null() { OK } else { AGAIN });
                }
            }
        }
    }

    /// Whether there is input, or output that still waits in the compressor.
    fn has_work(&self) -> bool {
        self.again || self.op != Op::Run || self.in_buf.is_some() || !self.input.is_null()
    }

    /// Passes the output on, then collects the buffers that have been sent.
    unsafe fn send(&mut self, r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
        // SAFETY: r is live, and the chains hold links from its pool.
        unsafe {
            let rc = next_body(r, self.out)?;
            ngx_chain_update_chains(
                (*r).pool,
                &mut self.free,
                &mut self.busy,
                &mut self.out,
                (&raw mut ngx_http_autocompress_filter_module).cast(),
            );
            self.nomem = false;
            Ok(rc)
        }
    }

    /// Takes the next input buffer if the compressor is done with the last one.
    /// False if there is nothing to do.
    unsafe fn load(&mut self, r: *mut ngx_http_request_t) -> Result<bool, Failed> {
        while self.in_buf.is_none() && self.op == Op::Run && !self.again {
            if self.input.is_null() {
                return Ok(false);
            }
            // SAFETY: r is live. The link was made by ngx_chain_add_copy() for this
            // context; its buffer is valid until it is consumed.
            unsafe {
                let b = pop((*r).pool, &mut self.input);
                if (*b).last_buf() != 0 {
                    self.op = Op::End;
                } else if (*b).flush() != 0
                    // Nothing else is here now, and the end does not follow at once. The
                    // buffer can be empty: that of a filter such as SSI after some data.
                    || (self.early && self.input.is_null() && autocompress_upstream_ended(r) == 0)
                {
                    if self.compressor.is_none() && unread(&*b) == 0 {
                        // Nothing is compressed yet: only the header must go out.
                        // A body that comes in pieces keeps its level.
                        self.levels = Levels::Fixed;
                        self.queue(r, flush_buf(r)?)?;
                        continue;
                    }
                    self.op = Op::Flush;
                }
                if unread(&*b) != 0 {
                    self.in_buf = NonNull::new(b);
                }
            }
        }
        Ok(true)
    }

    /// The size of the first output buffer for a response of unknown length, asked
    /// before the compressor has seen any of it. If all of the body is here, the buffer
    /// is no larger than it should need, as for a known length: nginx takes a small one
    /// from the request pool, but calls malloc() for one of 4 KiB. This also chooses the
    /// level of a body that is all here, and the level stays; for zstd and Brotli it makes
    /// the compressor smaller.
    unsafe fn first_size(&mut self, r: *mut ngx_http_request_t) -> usize {
        // SAFETY: r is live. in_buf is live, and the buffers in the input are null or live:
        // they are all from this call of the filter, and nothing writes to them here.
        unsafe {
            let conf = &*loc_conf(r);
            let ngx_bufs_t { num, size } = self.buffers;
            // The longest body for which it makes a difference that all of it is here.
            let longest = if conf.mode == Mode::Gzip || matches!(self.levels, Levels::Small(_)) {
                size
            } else {
                size.max(1 << WINDOW)
            };

            let mut waiting = self.in_buf.map_or(0, |b| unread(b.as_ref()));
            let mut ended = self.op == Op::End;
            let mut link = self.input;
            while !link.is_null() && waiting <= longest {
                if let Some(b) = (*link).buf.as_ref() {
                    waiting += unread(b);
                    ended |= b.last_buf() != 0;
                }
                link = (*link).next;
            }

            // nginx sends the end of an upstream's response in a later call, so its
            // pipe is asked. More can follow even so, from a filter that adds to the
            // body. A single buffer is used for all of that, so it must not be small.
            // SSI can add large files, so if a filter rewrites the body, only a last
            // buffer proves that it is small.
            let several = num > 1;
            let limit = if waiting <= longest
                && (ended || (several && autocompress_upstream_ended(r) != 0))
            {
                if ended || autocompress_rewritten(r) == 0 {
                    let level = match self.levels {
                        Levels::Small(level) => (waiting <= SMALL_BODY).then_some(level),
                        Levels::Chosen(step) => {
                            let facts = &*self.facts;
                            let length = Some(waiting as u64);
                            if matches!(facts.wrapper, Wrapper::Dcz | Wrapper::Dcb) {
                                let table = conf.table();
                                let level = table.dictionary_level(facts.coding, length, step);
                                let offer = self.dictionary;
                                level.map(|level| offer.map_or(level, |offer| offer.level(level)))
                            } else {
                                conf.table().level(facts.coding, length, step)
                            }
                        }
                        Levels::Set(level) => Some(level),
                        Levels::Fixed => None,
                    };
                    if self.kind.codec == Codec::Gzip {
                        // Every level takes the same memory.
                        self.kind.level = level.map_or(self.kind.level, i32::from);
                    } else if let Some(offer) = self
                        .dictionary
                        .filter(|offer| offer.coding() == Coding::Zstd)
                    {
                        let most = self.share.get();
                        self.kind.settle_with(
                            offer.window(Some(waiting as u64)),
                            |kind, length| offer.memory(kind, length),
                            &mut self.length,
                            level,
                            ended.then_some(waiting as u64),
                            most,
                        );
                    } else if self.kind.codec == Codec::Zstd {
                        let most = self.share.get();
                        self.kind
                            .settle(&mut self.length, level, waiting, ended, most);
                    } else {
                        self.share.settle(
                            &mut self.kind,
                            &mut self.length,
                            level,
                            waiting,
                            ended,
                            self.budget,
                        );
                    }
                }
                self.kind.most_output(waiting)
            } else if several {
                FIRST_SIZE
            } else {
                size
            };
            limit.min(size)
        }
    }

    /// The output buffer to fill; it has room. None if all are busy.
    unsafe fn make_room(
        &mut self,
        r: *mut ngx_http_request_t,
    ) -> Result<Option<NonNull<ngx_buf_t>>, Failed> {
        // SAFETY: r is live. Buffers in the free list are ours and fully sent;
        // ngx_chain_update_chains() has emptied them.
        unsafe {
            if self.out_buf.is_some() {
                return Ok(self.out_buf);
            }
            if !self.free.is_null() {
                let b = allocated(pop((*r).pool, &mut self.free))?;
                (*b.as_ptr()).set_flush(0);
                self.out_buf = Some(b);
                return Ok(Some(b));
            }
            if self.bufs >= self.buffers.num {
                self.nomem = true;
                return Ok(None);
            }
            if self.buf_size == 0 {
                self.buf_size = self.first_size(r);
            }
            let b = allocated(ngx_create_temp_buf((*r).pool, self.buf_size))?;
            // Once for each buffer, not each use, so that compressors need no unsafe code.
            (*b.as_ptr()).last.write_bytes(0, self.buf_size);
            (*b.as_ptr()).tag = (&raw mut ngx_http_autocompress_filter_module).cast();
            (*b.as_ptr()).set_recycled(1);
            self.out_buf = Some(b);
            self.bufs += 1;
            log_line!(
                NGX_LOG_DEBUG,
                self.log,
                "autocompress: output buffer {}, {} bytes",
                self.bufs,
                self.buf_size
            );
            self.buf_size = self.buffers.size;
            Ok(Some(b))
        }
    }

    /// Runs the compressor once; `b` is the buffer from `make_room()`. True if the
    /// output should be sent now.
    unsafe fn compress(
        &mut self,
        r: *mut ngx_http_request_t,
        b: NonNull<ngx_buf_t>,
    ) -> Result<bool, Failed> {
        // SAFETY: in_buf has unread bytes from pos to last, which nobody changes
        // before they are consumed. b is ours alone, with room from last to end that
        // make_room() has initialised; the compressor reports how much it wrote.
        unsafe {
            let input = match self.in_buf.map(NonNull::as_ptr) {
                Some(from) => slice::from_raw_parts((*from).pos, unread(&*from)),
                None => &[],
            };
            let b = b.as_ptr();
            let room =
                slice::from_raw_parts_mut((*b).last, (*b).end.offset_from((*b).last) as usize);

            // Not taken in the header filter: an upstream can send its header long
            // before the body. Out of the context during the call, so that a panic
            // drops it.
            let first = self.compressor.is_none();
            // Taking a compressor costs time as well.
            let began = self.charge.map(|_| autocompress_cpu_time());
            let mut compressor = match self.compressor.take() {
                Some(compressor) => compressor,
                None => self.acquire()?,
            };
            let encoder = &mut compressor.encoder;
            let clock = self.timed.then(Instant::now);
            let result = self.slice.time(|| encoder.step(input, room, self.op));
            if let Some(clock) = clock {
                worker::spent(clock.elapsed());
            }
            if let (Some(charge), Some(began)) = (self.charge, began) {
                charge.spent(r, began, first);
            }
            if first {
                // libzstd has taken its memory now.
                self.share.set(encoder.size());
            }
            self.compressor = Some(compressor);
            let step = self.progress(result)?;

            (*b).last = (*b).last.add(step.written);
            if let Some(from) = self.in_buf.map(NonNull::as_ptr) {
                (*from).pos = (*from).pos.add(step.read);
                if step.read == input.len() {
                    self.in_buf = None;
                }
            }
            self.handle(r, b, step.done)
        }
    }

    /// The step, if the compressor can go on after it: one that changed nothing would be
    /// repeated for ever. Adds it to the totals.
    fn progress(&mut self, result: Result<Step, CodecError>) -> Result<Step, Failed> {
        match result {
            Ok(step) if step.done || step.read + step.written != 0 => {
                self.total.0 += step.read as u64;
                self.total.1 += step.written as u64;
                Ok(step)
            }
            _ => {
                // SAFETY: the log is that of the request pool, which is live.
                unsafe {
                    log_line!(
                        NGX_LOG_ALERT,
                        self.log,
                        "autocompress: compression failed: {result:?}"
                    );
                }
                Err(Failed)
            }
        }
    }

    /// Does what the result of a compressor call asks for: `b` is the output buffer
    /// that the call wrote to, and `done` is whether `op` is done. True if the output
    /// should be sent now.
    unsafe fn handle(
        &mut self,
        r: *mut ngx_http_request_t,
        b: *mut ngx_buf_t,
        done: bool,
    ) -> Result<bool, Failed> {
        // SAFETY: r is live, and b is the output buffer that compress() took.
        // The facts live as long as the request, and nothing has a reference to them.
        unsafe {
            self.again = !done;
            match self.op {
                Op::End if done => {
                    self.done = true;
                    (*self.facts).sizes = self.total;
                    self.release();
                    if unread(&*b) == 0 {
                        (*b).set_temporary(0);
                    }
                    (*b).set_last_buf(1);
                    self.queue(r, b)?;
                    return Ok(true);
                }
                Op::Flush if done => {
                    self.op = Op::Run;
                    if unread(&*b) == 0 {
                        self.queue(r, flush_buf(r)?)?;
                    } else {
                        (*b).set_flush(1);
                        self.queue(r, b)?;
                    }
                    return Ok(true);
                }
                _ => {}
            }
            if (*b).last == (*b).end {
                self.queue(r, b)?;
            }

            // gzip_no_buffer: what there is goes out once the input is used up, not
            // only when the buffer is full. nginx complains about an empty buffer.
            if self.no_buffer
                && self.input.is_null()
                && self.in_buf.is_none()
                && self.out_buf.is_some()
                && unread(&*b) != 0
            {
                self.queue(r, b)?;
                return Ok(true);
            }
            Ok(false)
        }
    }

    /// Adds a buffer to the output.
    unsafe fn queue(
        &mut self,
        r: *mut ngx_http_request_t,
        b: *mut ngx_buf_t,
    ) -> Result<(), Failed> {
        // SAFETY: r is live; out_last is the last link of out if that has any.
        unsafe {
            let link = allocated(ngx_alloc_chain_link((*r).pool))?.as_ptr();
            (*link).buf = b;
            (*link).next = ptr::null_mut();
            if self.out.is_null() {
                self.out = link;
            } else {
                (*self.out_last).next = link;
            }
            self.out_last = link;
            if self.out_buf.is_some_and(|out| out.as_ptr() == b) {
                self.out_buf = None;
            }
            if (*b).flush() != 0 || (*b).last_buf() != 0 {
                let c = (*r).connection;
                (*c).set_buffered((*c).buffered() & !NGX_HTTP_GZIP_BUFFERED);
            }
        }
        Ok(())
    }
}

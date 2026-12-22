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

use core::ffi::c_void;
use core::mem::{MaybeUninit, offset_of, replace, size_of, size_of_val};
use core::ops::Range;
use core::{ptr, slice};
use std::panic::{AssertUnwindSafe, catch_unwind};

use flate2::{FlushCompress, Status};
use nginx_sys::{
    NGX_AGAIN, NGX_ERROR, NGX_HTTP_FORBIDDEN, NGX_HTTP_GZIP_BUFFERED, NGX_HTTP_HEAD,
    NGX_HTTP_NOT_FOUND, NGX_HTTP_OK, NGX_LOG_ALERT, NGX_LOG_DEBUG, NGX_OK, ngx_alloc_chain_link,
    ngx_buf_t, ngx_chain_add_copy, ngx_chain_t, ngx_chain_update_chains, ngx_create_temp_buf,
    ngx_http_gzip_ok, ngx_http_output_body_filter_pt, ngx_http_output_header_filter_pt,
    ngx_http_request_t, ngx_http_test_content_type, ngx_http_top_body_filter,
    ngx_http_top_header_filter, ngx_http_weak_etag, ngx_int_t, ngx_list_push, ngx_log_t,
    ngx_pcalloc, ngx_pool_cleanup_add, ngx_pool_t, ngx_table_elt_t,
};
use ngx::{ngx_log_error, ngx_string};

use crate::cache::{self, Compressor};
use crate::{LocConf, ngx_http_zlibng_filter_module};

const OK: ngx_int_t = NGX_OK as ngx_int_t;
const ERROR: ngx_int_t = NGX_ERROR as ngx_int_t;
const AGAIN: ngx_int_t = NGX_AGAIN as ngx_int_t;

/// The size of the first output buffer if the length of the response is unknown.
const FIRST_SIZE: i64 = 8192;

/// What gzip can add to a body that it cannot shrink: 18 bytes of header and
/// trailer, and 5 for every 16 KB.
const MARGIN: i64 = 64;

/// The most input for one compressor call; zlib counts in 32 bits.
const MAX_INPUT: usize = 1 << 30;

/// The request cannot go on; nginx gets `NGX_ERROR`.
struct Failed;

/// The next filters in nginx's chains, written only while nginx configures itself.
static mut NEXT_HEADER: ngx_http_output_header_filter_pt = None;
static mut NEXT_BODY: ngx_http_output_body_filter_pt = None;

/// Where nginx keeps the request flags this module uses, as bit numbers in
/// `_bitfield_1`.
///
/// The generated accessors are wrong for `ngx_http_request_t`: bindgen 0.72
/// assumes that a group of bit-fields starts on a 32-bit boundary, but in newer
/// versions this one shares its first word with `port`. The compiler therefore
/// moves `uri_changes` to the next word and every later flag along with it. In
/// the same way the bindings can move a wide field that the compiler does not.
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
    /// `None` if they do so in a way that is not understood here.
    fn locate() -> Option<Self> {
        type Request = ngx_http_request_t;
        // The bits that a setter sets.
        let bits = |set: &dyn Fn(&mut Request)| {
            // SAFETY: all zeroes is a valid request structure: integers, null
            // pointers and absent callbacks.
            let mut r: Request = unsafe { core::mem::zeroed() };
            set(&mut r);
            let mut all = 0..8 * size_of_val(&r._bitfield_1) as isize;
            let is_set = |&bit: &isize| r._bitfield_1.get_bit(bit as usize);
            Some(all.clone().find(is_set)?..all.rfind(is_set)? + 1)
        };

        // SAFETY: for a request that is not its own main request,
        // ngx_http_gzip_ok only sets gzip_tested and returns.
        let actual = bits(&|r| _ = unsafe { ngx_http_gzip_ok(r) })?.start;
        let shift = actual - bits(&|r| r.set_gzip_tested(1))?.start;

        // Only a field wider than one bit can change the shift: one that would
        // cross a 32-bit boundary starts there instead. The bindings count from
        // the first flag, the compiler from the start of the structure.
        let place = |bit: isize, width| {
            if bit % 32 + width > 32 {
                (bit | 31) + 1
            } else {
                bit
            }
        };
        let start = 8 * offset_of!(Request, _bitfield_1) as isize;
        let pass = |shift: isize, previous: &Range<isize>, field: &Range<isize>| {
            let width = field.end - field.start;
            let adjacent = place(previous.end, width) == field.start;
            let actual = place(start + shift + previous.end, width) - start;
            adjacent.then_some(actual - field.start)
        };
        let limit_conn = bits(&|r| r.set_limit_conn_status(3))?;
        let limit_req = bits(&|r| r.set_limit_req_status(7))?;
        let buffered = bits(&|r| r.set_buffered(15))?;
        let middle = pass(shift, &bits(&|r| r.set_no_cache(1))?, &limit_conn)?;
        let middle = pass(middle, &limit_conn, &limit_req)?;
        let late = pass(middle, &bits(&|r| r.set_terminated(1))?, &buffered)?;

        let flag =
            |shift, set: &dyn Fn(&mut Request)| usize::try_from(shift + bits(set)?.start).ok();
        Some(Self {
            gzip_tested: flag(shift, &|r| r.set_gzip_tested(1))?,
            gzip_ok: flag(shift, &|r| r.set_gzip_ok(1))?,
            gzip_vary: flag(shift, &|r| r.set_gzip_vary(1))?,
            header_only: flag(middle, &|r| r.set_header_only(1))?,
            need_in_memory: flag(late, &|r| r.set_main_filter_need_in_memory(1))?,
            allow_ranges: flag(late, &|r| r.set_allow_ranges(1))?,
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
        NEXT_BODY = ngx_http_top_body_filter;
        ngx_http_top_body_filter = Some(body_filter);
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

/// The module's configuration for the location of the request.
unsafe fn loc_conf(r: *mut ngx_http_request_t) -> *mut LocConf {
    // SAFETY: r is live, and create_loc_conf made this module's entry.
    unsafe { (*(*r).loc_conf.add(ngx_http_zlibng_filter_module.ctx_index)).cast() }
}

/// Stock gzip's rules, in stock gzip's order, but for `gzip_disable degradation`:
/// only an nginx built with the degradation module has the function behind it.
unsafe fn eligible(r: *mut ngx_http_request_t, flags: &Flags) -> bool {
    // SAFETY: r is live, see the module comment.
    unsafe {
        let conf = loc_conf(r);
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
            ngx_http_gzip_ok(r) == OK
        }
    }
}

/// Sets up the compression and marks the response as gzip.
unsafe fn start(r: *mut ngx_http_request_t, flags: &Flags) -> Result<(), Failed> {
    // SAFETY: r is live; ngx_list_push returns room for one header or null.
    unsafe {
        // The answer to HEAD has the headers of GET, but no body to compress.
        if (*r).method != NGX_HTTP_HEAD as usize {
            Ctx::attach(r)?;
        }

        let out = &raw mut (*r).headers_out;
        let header: *mut ngx_table_elt_t = ngx_list_push(&raw mut (*out).headers).cast();
        if header.is_null() {
            return Err(Failed);
        }
        header.write(ngx_table_elt_t {
            hash: 1,
            key: ngx_string!("Content-Encoding"),
            value: ngx_string!("gzip"),
            lowcase_key: ptr::null_mut(),
            next: ptr::null_mut(),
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
                *field = ptr::null_mut();
            }
        }
        ngx_http_weak_etag(r);
    }
    Ok(())
}

/// Where the response is in the compressor. Lives in the request pool.
struct Ctx {
    /// Present from the first compressor call to the last.
    compressor: Option<Compressor>,
    /// The last byte is compressed; whatever follows passes through.
    done: bool,
    /// The request pool's log.
    log: *mut ngx_log_t,
    /// Buffers from nginx that the compressor has not seen yet.
    input: *mut ngx_chain_t,
    /// The buffer being compressed. Null as soon as all of it is consumed,
    /// because its owner may then reuse it.
    in_buf: *mut ngx_buf_t,
    /// What `in_buf` asked for, until the compressor has done it.
    flush: FlushCompress,
    /// The compressor filled the last output buffer and may have more.
    redo: bool,
    /// The output buffer being filled, or null.
    out_buf: *mut ngx_buf_t,
    /// Output buffers to send, being sent, and ready for reuse.
    out: *mut ngx_chain_t,
    out_last: *mut ngx_chain_t,
    busy: *mut ngx_chain_t,
    free: *mut ngx_chain_t,
    /// Output buffers allocated so far.
    bufs: usize,
    /// The size of the next one.
    buf_size: usize,
    /// All output buffers are busy.
    nomem: bool,
    /// The response was cut off; nothing may follow, or it could look complete.
    failed: bool,
}

const _: () = assert!(
    align_of::<Ctx>() <= align_of::<usize>(),
    "nginx's pools align to a word only, this module needs more"
);

/// Runs when nginx destroys the request pool.
unsafe extern "C" fn cleanup(data: *mut c_void) {
    // SAFETY: data is the Ctx written by attach(), and its memory is still there.
    // The reference is exclusive: nginx runs a cleanup once, and destroys the pool
    // only when it is done with the request, so never from inside a filter.
    let ctx = unsafe { &mut *data.cast::<Ctx>() };
    _ = catch_unwind(AssertUnwindSafe(|| ctx.release()));
}

unsafe extern "C" fn body_filter(r: *mut ngx_http_request_t, input: *mut ngx_chain_t) -> ngx_int_t {
    // SAFETY: r is live. The context is null or set by attach(), and only this
    // call uses it. A filter that runs before this one can start a second header
    // pass for the same request (ngx_http_filter_finalize_request), but then this
    // function is not on the stack and nginx has cleared the context. The filters
    // after this one never re-enter it.
    unsafe {
        contained(r, "body filter", || {
            let ctx: *mut Ctx = (*(*r).ctx.add(ngx_http_zlibng_filter_module.ctx_index)).cast();
            match ctx.as_mut() {
                Some(ctx) if ctx.failed || !ctx.done => {
                    // Stays set after an error or a panic.
                    if replace(&mut ctx.failed, true) {
                        return Err(Failed);
                    }
                    let rc = ctx.filter(r, input)?;
                    ctx.failed = false;
                    Ok(rc)
                }
                _ => next_body(r, input),
            }
        })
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

/// `ngx_free_chain()`, which is a macro: the link goes back to the pool.
unsafe fn free_chain(pool: *mut ngx_pool_t, link: *mut ngx_chain_t) {
    // SAFETY: the caller owns the link, which came from this pool.
    unsafe {
        (*link).next = (*pool).chain;
        (*pool).chain = link;
    }
}

impl Ctx {
    /// Gives the request a context. The length of the response must still be there.
    unsafe fn attach(r: *mut ngx_http_request_t) -> Result<(), Failed> {
        // SAFETY: r is live. The cleanup data has room for a Ctx, at nginx's
        // word alignment, which is enough: see the assertion above.
        unsafe {
            let entry = ngx_pool_cleanup_add((*r).pool, size_of::<Self>());
            if entry.is_null() {
                return Err(Failed);
            }
            let buffers = (*loc_conf(r)).buffers;
            // Most responses are small, so the first buffer is no larger than this
            // one should need. If it is too small, the rest takes another buffer
            // or, if there is only one, another round.
            let first = match (*r).headers_out.content_length_n {
                length @ 0.. => length.saturating_add(MARGIN),
                _ if buffers.num > 1 => FIRST_SIZE,
                _ => i64::MAX,
            };
            (*entry).data.cast::<Self>().write(Self {
                compressor: None,
                done: false,
                log: (*(*r).pool).log,
                input: ptr::null_mut(),
                in_buf: ptr::null_mut(),
                flush: FlushCompress::None,
                redo: false,
                out_buf: ptr::null_mut(),
                out: ptr::null_mut(),
                out_last: ptr::null_mut(),
                busy: ptr::null_mut(),
                free: ptr::null_mut(),
                bufs: 0,
                buf_size: first.min(buffers.size as i64) as usize,
                nomem: false,
                failed: false,
            });
            (*entry).handler = Some(cleanup);
            *(*r).ctx.add(ngx_http_zlibng_filter_module.ctx_index) = (*entry).data;
        }
        Ok(())
    }

    /// Takes a compressor for this response.
    fn acquire(&self, level: u32) -> Compressor {
        let (compressor, used) = cache::take(level);
        ngx_log_error!(
            NGX_LOG_DEBUG,
            self.log,
            "zlibng: compressor {}, level {level}",
            if used { "reused" } else { "created" }
        );
        compressor
    }

    /// Gives the compressor back, if the context has one.
    fn release(&mut self) {
        if let Some(compressor) = self.compressor.take() {
            let idle = cache::put(compressor);
            ngx_log_error!(
                NGX_LOG_DEBUG,
                self.log,
                "zlibng: compressor returned, {idle} idle"
            );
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

            // Buffers still being sent get a push, once.
            let mut push = !self.busy.is_null();
            if self.nomem {
                self.send(r)?;
                push = false;
            }

            loop {
                while self.load(r) && self.make_room(r)? && !self.compress(r)? {}

                if self.out.is_null() && !push {
                    return Ok(if self.busy.is_null() { OK } else { AGAIN });
                }
                let rc = self.send(r)?;
                push = false;
                if self.done {
                    return Ok(rc);
                }
            }
        }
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
                (&raw mut ngx_http_zlibng_filter_module).cast(),
            );
            self.nomem = false;
            Ok(rc)
        }
    }

    /// Takes the next input buffer if the compressor is done with the last one.
    /// False if there is nothing to do.
    unsafe fn load(&mut self, r: *mut ngx_http_request_t) -> bool {
        while self.in_buf.is_null() && self.flush == FlushCompress::None && !self.redo {
            let link = self.input;
            if link.is_null() {
                return false;
            }
            // SAFETY: the link was made by ngx_chain_add_copy() for this
            // context; its buffer is valid until it is consumed.
            unsafe {
                let b = (*link).buf;
                self.input = (*link).next;
                free_chain((*r).pool, link);

                if (*b).last_buf() != 0 {
                    self.flush = FlushCompress::Finish;
                } else if (*b).flush() != 0 {
                    self.flush = FlushCompress::Sync;
                }
                if (*b).pos != (*b).last {
                    self.in_buf = b;
                }
            }
        }
        true
    }

    /// Makes sure there is an output buffer with room. False if all are busy.
    unsafe fn make_room(&mut self, r: *mut ngx_http_request_t) -> Result<bool, Failed> {
        // SAFETY: r is live. Buffers in the free list are ours and fully sent;
        // ngx_chain_update_chains() has emptied them.
        unsafe {
            if !self.out_buf.is_null() {
                return Ok(true);
            }
            if !self.free.is_null() {
                let link = self.free;
                self.free = (*link).next;
                self.out_buf = (*link).buf;
                free_chain((*r).pool, link);
                (*self.out_buf).set_flush(0);
                return Ok(true);
            }
            let buffers = (*loc_conf(r)).buffers;
            if self.bufs >= buffers.num as usize {
                self.nomem = true;
                return Ok(false);
            }
            let b = ngx_create_temp_buf((*r).pool, self.buf_size);
            if b.is_null() {
                return Err(Failed);
            }
            (*b).tag = (&raw mut ngx_http_zlibng_filter_module).cast();
            (*b).set_recycled(1);
            self.out_buf = b;
            self.bufs += 1;
            ngx_log_error!(
                NGX_LOG_DEBUG,
                (*(*r).connection).log,
                "zlibng: output buffer {}, {} bytes",
                self.bufs,
                self.buf_size
            );
            self.buf_size = buffers.size;
        }
        Ok(true)
    }

    /// Runs the compressor once. True if the output should be sent now.
    unsafe fn compress(&mut self, r: *mut ngx_http_request_t) -> Result<bool, Failed> {
        // SAFETY: in_buf is null or has unread bytes from pos to last, which
        // nobody changes before they are consumed. out_buf is ours alone, with
        // room from last to end; the compressor reports how much it wrote.
        unsafe {
            let left = if self.in_buf.is_null() {
                &[][..]
            } else {
                let b = self.in_buf;
                slice::from_raw_parts((*b).pos, (*b).last.offset_from((*b).pos) as usize)
            };
            let (input, flush) = match left.get(..MAX_INPUT) {
                Some(first) => (first, FlushCompress::None),
                None => (left, self.flush),
            };
            let b = self.out_buf;
            let room = slice::from_raw_parts_mut(
                (*b).last.cast::<MaybeUninit<u8>>(),
                (*b).end.offset_from((*b).last) as usize,
            );
            let size = room.len();

            // Not taken in the header filter: an upstream can send its header long
            // before the body. (Without proxy_buffering nginx flushes the header, and
            // that flush needs one.) Out of the context during the call, so that a
            // panic drops it.
            let mut compressor = match self.compressor.take() {
                Some(compressor) => compressor,
                None => self.acquire((*loc_conf(r)).level as u32),
            };
            let stream = &mut compressor.stream;
            let (total_in, total_out) = (stream.total_in(), stream.total_out());
            let status = stream.compress_uninit(input, room, flush);
            let consumed = (stream.total_in() - total_in) as usize;
            let produced = (stream.total_out() - total_out) as usize;
            self.compressor = Some(compressor);

            (*b).last = (*b).last.add(produced);
            if consumed != 0 {
                (*self.in_buf).pos = (*self.in_buf).pos.add(consumed);
                if consumed == left.len() {
                    self.in_buf = ptr::null_mut();
                }
            }

            if matches!(status, Ok(Status::StreamEnd)) {
                self.done = true;
                self.release();
                if (*b).pos == (*b).last {
                    (*b).set_temporary(0);
                }
                (*b).set_last_buf(1);
                self.queue(r, b)?;
                return Ok(true);
            }

            // More calls are needed, but not if they change nothing.
            let more = !self.in_buf.is_null() || flush == FlushCompress::Finish;
            if status.is_err() || (more && consumed + produced == 0) {
                ngx_log_error!(
                    NGX_LOG_ALERT,
                    (*(*r).connection).log,
                    "zlibng: compression failed: {status:?}"
                );
                return Err(Failed);
            }

            self.redo = produced == size;
            if self.redo {
                self.queue(r, b)?;
            } else if !more && flush == FlushCompress::Sync {
                self.flush = FlushCompress::None;
                let mut b = b;
                if (*b).pos == (*b).last {
                    // An empty buffer of ours would be reused before the
                    // filters after this one let go of it.
                    b = ngx_pcalloc((*r).pool, size_of::<ngx_buf_t>()).cast();
                    if b.is_null() {
                        return Err(Failed);
                    }
                }
                (*b).set_flush(1);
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
            let link = ngx_alloc_chain_link((*r).pool);
            if link.is_null() {
                return Err(Failed);
            }
            (*link).buf = b;
            (*link).next = ptr::null_mut();
            if self.out.is_null() {
                self.out = link;
            } else {
                (*self.out_last).next = link;
            }
            self.out_last = link;
            if b == self.out_buf {
                self.out_buf = ptr::null_mut();
            }
            if (*b).flush() != 0 || (*b).last_buf() != 0 {
                let c = (*r).connection;
                (*c).set_buffered((*c).buffered() & !NGX_HTTP_GZIP_BUFFERED);
            }
        }
        Ok(())
    }
}

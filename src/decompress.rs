// Copyright (C) Igor Sysoev
// Copyright (C) Nginx, Inc.
// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause
//
// The header and body filters follow ngx_http_gunzip_filter_module.c.

//! `autocompress_decompress`: a response that comes in br or zstd goes to a client that does
//! not accept that coding as a plain one. What nginx's `gunzip` does for gzip.
//!
//! These filters are a module of their own, because their place is next to gunzip: before
//! `sub_filter`, SSI and the compressor of `filter.rs`, which all get the plain body, and
//! after the caches, which keep what the upstream sent. So a response is unpacked at most
//! once, and then compressed at most once, by the compressor's own rules.
//!
//! A body can be damaged, or can be made to do harm. The header has left by then, so the
//! response is cut off, and the client can see that: it never gets the end of the body.
//!
//! Safety, for every function here that takes a request: as in `filter.rs`.

use core::cell::Cell;
use core::ffi::{CStr, c_void};
use core::mem::{offset_of, replace, size_of};
use core::ptr::{self, NonNull};
use core::slice;
use std::panic::{AssertUnwindSafe, catch_unwind};

use nginx_sys::{
    NGX_HTTP_HEAD, NGX_HTTP_MODULE, NGX_HTTP_NO_CONTENT, NGX_HTTP_NOT_MODIFIED,
    NGX_HTTP_PARTIAL_CONTENT, NGX_LOG_ERR, NGX_OK, ngx_alloc_chain_link, ngx_buf_t,
    ngx_chain_add_copy, ngx_chain_t, ngx_chain_update_chains, ngx_conf_t, ngx_create_temp_buf,
    ngx_event_t, ngx_http_module_t, ngx_http_output_body_filter_pt,
    ngx_http_output_header_filter_pt, ngx_http_request_t, ngx_http_top_body_filter,
    ngx_http_top_header_filter, ngx_http_weak_etag, ngx_int_t, ngx_log_t, ngx_module_t,
    ngx_pcalloc, ngx_pool_cleanup_add, ngx_uint_t,
};

use crate::cache::{self, Share};
use crate::decode::{Decoder, Error, Format, LARGEST_WINDOW, State, most_memory};
use crate::filter::{
    AGAIN, Admission, ERROR, Failed, OK, allocated, client_weights, contained, fixed, flush_buf,
    give_up, has_response_header, loc_conf, log_line, pop, unread, warn_of_memory,
};
use crate::{MainConf, main_conf, not_modified, watch};

unsafe extern "C" {
    fn autocompress_header_only(r: *mut ngx_http_request_t) -> ngx_uint_t;
    fn autocompress_vary(r: *mut ngx_http_request_t);
    fn autocompress_mark_decompressed(r: *mut ngx_http_request_t);
    fn autocompress_hold_unpacked(r: *mut ngx_http_request_t, holds: ngx_uint_t);
    fn autocompress_expired(event: *mut ngx_event_t) -> ngx_uint_t;
}

/// Whether this build can unpack anything.
pub const BUILT_IN: bool = true;

/// The output buffers of a response, as many as gunzip has by default where a page of memory
/// has 4 KiB.
const BUFFERS: usize = 32;
const BUFFER: usize = 4096;

/// The next filters in nginx's chain, and the place of the slice module's context, if nginx
/// has that module. Written only while nginx configures itself.
static mut NEXT_HEADER: ngx_http_output_header_filter_pt = None;
static mut NEXT_BODY: ngx_http_output_body_filter_pt = None;
static mut SLICE: Option<usize> = None;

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
pub static mut ngx_http_autocompress_decompress_module: ngx_module_t = ngx_module_t {
    ctx: ptr::addr_of!(CTX).cast_mut().cast(),
    type_: NGX_HTTP_MODULE as _,
    ..ngx_module_t::default()
};

/// Without a location that unpacks, the filters are not in nginx's chain at all.
unsafe extern "C" fn postconfiguration(cf: *mut ngx_conf_t) -> ngx_int_t {
    // SAFETY: nginx configures the filters before it serves requests. The configuration, the
    // list of modules and their names are live.
    unsafe {
        let main: *const MainConf = main_conf((*cf).ctx.cast()).cast();
        if (*main).decompresses {
            let cycle = &*(*cf).cycle;
            SLICE = slice::from_raw_parts(cycle.modules, cycle.modules_n)
                .iter()
                .find(|module| CStr::from_ptr((***module).name) == c"ngx_http_slice_filter_module")
                .map(|module| (**module).ctx_index);
            NEXT_HEADER = ngx_http_top_header_filter;
            ngx_http_top_header_filter = Some(header_filter);
            NEXT_BODY = ngx_http_top_body_filter;
            ngx_http_top_body_filter = Some(body_filter);
        }
    }
    NGX_OK as ngx_int_t
}

unsafe fn next_header(r: *mut ngx_http_request_t) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_HEADER was set before any request.
    unsafe { NEXT_HEADER.map(|next| next(r)).ok_or(Failed) }
}

unsafe fn next_body(
    r: *mut ngx_http_request_t,
    chain: *mut ngx_chain_t,
) -> Result<ngx_int_t, Failed> {
    // SAFETY: r is live, and NEXT_BODY was set before any request.
    match unsafe { NEXT_BODY.map(|next| next(r, chain)) } {
        None | Some(ERROR) => Err(Failed),
        Some(rc) => Ok(rc),
    }
}

/// Every response comes through here, so this is only the test for one that cannot be
/// unpacked.
unsafe extern "C" fn header_filter(r: *mut ngx_http_request_t) -> ngx_int_t {
    // SAFETY: r is live. Nothing here can panic.
    unsafe {
        let out = &raw const (*r).headers_out;
        if (*loc_conf(r)).own.decompress != 1
            || ((*out).content_encoding.is_null()
                && (*out).status != NGX_HTTP_NOT_MODIFIED as ngx_uint_t)
        {
            return next_header(r).unwrap_or(ERROR);
        }
        contained(r, "header filter that unpacks", || {
            if (*out).content_encoding.is_null() {
                like_the_page(r);
            } else if let Some((format, share)) = choose(r, Admission::Reserve)? {
                start(r, format, share)?;
            }
            next_header(r)
        })
    }
}

/// Gives the 304 that nginx has made of a page what the page would have had: `Vary`, and the
/// weak `ETag` if the client gets it unpacked. Packed again or not, the page has both then. What
/// else the compressor would have put in `Vary` is up to `filter.rs`, which comes later.
#[cold]
unsafe fn like_the_page(r: *mut ngx_http_request_t) {
    // SAFETY: r is live. nginx has already compared the client's conditions.
    unsafe {
        let unpacks = not_modified::with_page(r, || {
            !(*r).headers_out.content_encoding.is_null()
                && matches!(choose(r, Admission::Check), Ok(Some(_)))
        });
        if unpacks == Some(true) {
            ngx_http_weak_etag(r);
            // The compressor's rules for Vary are those for the plain page.
            not_modified::unpacked(r);
        }
    }
}

/// How to unpack the response, and the memory that it counts for. None if it goes on as it
/// came. An error if there is no memory and it must not do that.
unsafe fn choose(
    r: *mut ngx_http_request_t,
    admission: Admission,
) -> Result<Option<(Format, Share)>, Failed> {
    // SAFETY: r is live.
    unsafe {
        let Some(format) = format(r) else {
            return Ok(None);
        };
        let out = &(*r).headers_out;
        // A part of a body cannot be unpacked alone, and a 204 or 304 has none.
        if [
            NGX_HTTP_PARTIAL_CONTENT as ngx_uint_t,
            NGX_HTTP_NO_CONTENT as ngx_uint_t,
            NGX_HTTP_NOT_MODIFIED as ngx_uint_t,
        ]
        .contains(&out.status)
            || out.content_length_n == 0
            || autocompress_header_only(r) != 0
            || is_sliced(r)
            || fixed(r, admission)
        {
            return Ok(None);
        }
        // From here on the answer depends on the client.
        autocompress_vary(r);
        let is_main = r == (*r).main;
        if is_main && accepts(r, format) {
            return Ok(None);
        }
        let (most, budget) = (most_memory(format, LARGEST_WINDOW), (*loc_conf(r)).memory);
        // The answer to HEAD has the headers that GET would get now, but no body to unpack. As
        // for a 304, there must be room, and nothing is reserved.
        if admission == Admission::Check || (*r).method == NGX_HTTP_HEAD {
            let fits = cache::in_use().saturating_add(most) <= budget;
            return Ok(fits.then(|| (format, Share::default())));
        }
        let share = cache::reserve(most, budget);
        if share.is_none() {
            let log = (*(*r).connection).log;
            if !is_main {
                // The page around it goes out without this header, so nobody could tell that
                // these bytes are packed. The page ends here, as with a damaged body.
                log_line!(
                    NGX_LOG_ERR,
                    log,
                    "autocompress: cannot unpack the response: \"autocompress_memory\" has no \
                     room for a subrequest, {} bytes are in use",
                    cache::in_use()
                );
                return Err(Failed);
            }
            warn_of_memory(log, "passed on as it came");
        }
        Ok(share.map(|share| (format, share)))
    }
}

/// The coding of the response, if this build can unpack it. None if it has more than one: the
/// order of two lines is not certain enough.
unsafe fn format(r: *mut ngx_http_request_t) -> Option<Format> {
    // SAFETY: r is live, and the caller has seen that there is a coding.
    unsafe {
        let coding = &*(*r).headers_out.content_encoding;
        let is = |name: &str| {
            coding
                .value
                .as_bytes()
                .eq_ignore_ascii_case(name.as_bytes())
        };
        let format = match () {
            #[cfg(feature = "brotli")]
            () if is("br") => Format::Brotli,
            #[cfg(feature = "zstd")]
            () if is("zstd") => Format::Zstd,
            () => return None,
        };
        let lines = Cell::new(0);
        let several = has_response_header(r, |header| {
            if header
                .key
                .as_bytes()
                .eq_ignore_ascii_case(b"Content-Encoding")
            {
                lines.set(lines.get() + 1);
            }
            lines.get() > 1
        });
        (coding.hash != 0 && !several).then_some(format)
    }
}

/// Whether the client takes the body as it is.
unsafe fn accepts(r: *mut ngx_http_request_t, format: Format) -> bool {
    // SAFETY: r is live.
    let client = unsafe { client_weights((*r).headers_in.accept_encoding) };
    let weight = match format {
        #[cfg(feature = "brotli")]
        Format::Brotli => client.br,
        #[cfg(feature = "zstd")]
        Format::Zstd => client.zstd,
    };
    weight != 0
}

/// Whether nginx's slice module makes this response from several. It has made a 200 of the
/// 206 by now, but each part still comes through here alone.
unsafe fn is_sliced(r: *mut ngx_http_request_t) -> bool {
    // SAFETY: r is live, nginx has a place for every module's context, and SLICE was set
    // before any request.
    unsafe { SLICE.is_some_and(|index| !(*(*r).ctx.add(index)).is_null()) }
}

/// Makes the headers those of the plain response, and prepares for the body.
unsafe fn start(r: *mut ngx_http_request_t, format: Format, share: Share) -> Result<(), Failed> {
    // SAFETY: r is live, and choose() has seen that there is a coding.
    unsafe {
        if (*r).method != NGX_HTTP_HEAD {
            Ctx::attach(r, format, share)?;
        }
        let coding = &raw mut (*r).headers_out.content_encoding;
        (**coding).hash = 0;
        coding.write(ptr::null_mut());
        autocompress_mark_decompressed(r);
    }
    Ok(())
}

/// What follows the input that the decoder has.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Op {
    Run,
    /// All output so far must go out.
    Flush,
    /// Nothing. These are the marks that the last buffer had.
    End {
        last_buf: bool,
        last_in_chain: bool,
    },
}

/// Where the response is in the decoder.
struct Ctx {
    format: Format,
    /// Present from the first byte of the body to the last.
    decoder: Option<Decoder>,
    /// The memory that the response counts for.
    share: Share,
    /// The request pool's log.
    log: *mut ngx_log_t,
    /// Buffers from nginx that the decoder has not seen yet.
    input: *mut ngx_chain_t,
    /// The buffer being unpacked. None as soon as all of it is read, because its owner may
    /// then use it again.
    in_buf: Option<NonNull<ngx_buf_t>>,
    op: Op,
    /// The decoder has more output than there was room for.
    again: bool,
    /// The output buffer being filled.
    out_buf: Option<NonNull<ngx_buf_t>>,
    /// Output buffers to send, being sent, and ready for reuse.
    out: *mut ngx_chain_t,
    out_last: *mut ngx_chain_t,
    busy: *mut ngx_chain_t,
    free: *mut ngx_chain_t,
    /// Output buffers allocated so far.
    bufs: usize,
    /// All output buffers are busy. Only then does `filter()` leave input, or output in the
    /// decoder, for a later call.
    nomem: bool,
    /// The end of the body is out; whatever follows passes through.
    done: bool,
    /// The response was cut off. As in `filter.rs`.
    failed: bool,
    /// The one in `Place`.
    event: *mut ngx_event_t,
}

/// What the request's context for this module points to. Lives in the request pool.
#[repr(C)]
struct Place {
    /// First, so that a pointer to it is one to the whole.
    ctx: Ctx,
    /// The timer. nginx has pointers to it, so it is outside of the `Ctx`.
    event: ngx_event_t,
}

const _: () = assert!(
    align_of::<Place>() <= align_of::<usize>(),
    "nginx's pools align to a word only, this module needs more"
);

/// The place for the request's context of this module.
unsafe fn context(r: *mut ngx_http_request_t) -> *mut *mut Ctx {
    // SAFETY: r is live, and nginx has a place for every module's context.
    unsafe {
        (*r).ctx
            .add(ngx_http_autocompress_decompress_module.ctx_index)
            .cast()
    }
}

/// Runs when nginx destroys the request pool.
unsafe extern "C" fn cleanup(data: *mut c_void) {
    // SAFETY: data is the Place written by attach(), and its memory is still there. The
    // reference is exclusive, as in filter.rs.
    let ctx = unsafe { &mut (*data.cast::<Place>()).ctx };
    _ = catch_unwind(AssertUnwindSafe(|| ctx.release()));
}

/// Runs from nginx's event loop, once a second, for a look at the client.
unsafe extern "C" fn on_event(event: *mut ngx_event_t) {
    // SAFETY: as for the one in filter.rs. The decoder event is never posted.
    unsafe {
        // nginx expires the timer before calling us. Clear its timedout flag before rearming.
        _ = autocompress_expired(event);
        if watch::client_gone((*event).data.cast()) {
            let place = event.byte_sub(offset_of!(Place, event)).cast::<Place>();
            let ctx = &mut (*place).ctx;
            ctx.failed = true;
            _ = catch_unwind(AssertUnwindSafe(|| ctx.release()));
        } else {
            watch::watch(event);
        }
    }
}

/// Every body call of every response comes through here, so this is only the test for one
/// that is not unpacked, or no longer.
unsafe extern "C" fn body_filter(r: *mut ngx_http_request_t, input: *mut ngx_chain_t) -> ngx_int_t {
    // SAFETY: r is live. The context is null or set by attach(), and only this function has a
    // reference to it. The filters after this one do not call this one for the same request.
    // Nothing outside contained() can panic.
    unsafe {
        let ctx = *context(r);
        if ctx.is_null() || (*ctx).done {
            return next_body(r, input).unwrap_or(ERROR);
        }
        contained(r, "body filter that unpacks", || {
            let ctx = &mut *ctx;
            // Stays set after an error or a panic. The first of them has seen to the reset.
            if replace(&mut ctx.failed, true) {
                return Ok(ERROR);
            }
            let result = ctx.filter(r, input);
            if result.is_ok() {
                ctx.failed = false;
                if !ctx.done {
                    watch::watch(ctx.event);
                }
            } else {
                ctx.release();
                // The end is out only if the filters after this one took it.
                ctx.done = false;
                // They get nothing more. The request can go on for long: nginx reads the rest for
                // its cache.
                give_up(r);
            }
            // While this is set nginx comes back for the rest, and does not end a subrequest
            // of which the client has not taken all yet.
            autocompress_hold_unpacked(r, (!ctx.failed && ctx.nomem).into());
            result
        })
    }
}

impl Ctx {
    unsafe fn attach(
        r: *mut ngx_http_request_t,
        format: Format,
        share: Share,
    ) -> Result<(), Failed> {
        // SAFETY: r is live. The cleanup data has room for a Place, at nginx's word alignment,
        // which is enough: see the assertion above.
        unsafe {
            let entry = allocated(ngx_pool_cleanup_add((*r).pool, size_of::<Place>()))?.as_ptr();
            let place: *mut Place = (*entry).data.cast();
            let ctx: *mut Self = place.cast();
            ctx.write(Self {
                format,
                decoder: None,
                share,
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
                nomem: false,
                done: false,
                failed: false,
                event: &raw mut (*place).event,
            });
            watch::start(&raw mut (*place).event, r, Some(on_event));
            (*entry).handler = Some(cleanup);
            *context(r) = ctx;
        }
        Ok(())
    }

    /// Frees the decoder, which no longer counts then.
    fn release(&mut self) {
        // SAFETY: attach() has set the event, and the request is live.
        unsafe { watch::stop(self.event) };
        self.decoder = None;
        self.share.set(0);
    }

    unsafe fn filter(
        &mut self,
        r: *mut ngx_http_request_t,
        input: *mut ngx_chain_t,
    ) -> Result<ngx_int_t, Failed> {
        // SAFETY: r is live, and input is null or a chain from nginx.
        unsafe {
            if !input.is_null() && ngx_chain_add_copy((*r).pool, &mut self.input, input) != OK {
                return Err(Failed);
            }
            // Buffers still being sent get a push, once.
            let mut push = !self.busy.is_null();
            if self.nomem {
                self.send(r)?;
                push = false;
            }
            loop {
                while self.load(r)? {
                    if self.in_buf.is_some() || self.again {
                        let Some(b) = self.make_room(r)? else { break };
                        self.unpack(r, b)?;
                    }
                    if self.in_buf.is_none() && !self.again && self.settle(r)? {
                        break;
                    }
                }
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
                (&raw mut ngx_http_autocompress_decompress_module).cast(),
            );
            self.nomem = false;
            Ok(rc)
        }
    }

    /// Takes the next input buffer if the decoder is done with the last one. False if there
    /// is nothing to do.
    unsafe fn load(&mut self, r: *mut ngx_http_request_t) -> Result<bool, Failed> {
        while self.in_buf.is_none() && self.op == Op::Run && !self.again {
            if self.input.is_null() {
                return Ok(false);
            }
            // SAFETY: r is live. The link was made by ngx_chain_add_copy() for this context;
            // its buffer is valid until it is read.
            unsafe {
                let b = pop((*r).pool, &mut self.input);
                let (last_buf, last_in_chain) = ((*b).last_buf() != 0, (*b).last_in_chain() != 0);
                if last_buf || last_in_chain {
                    self.op = Op::End {
                        last_buf,
                        last_in_chain,
                    };
                } else if (*b).flush() != 0 {
                    self.op = Op::Flush;
                }
                if unread(&*b) != 0 {
                    self.in_buf = NonNull::new(b);
                }
            }
        }
        Ok(true)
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
            let b = if !self.free.is_null() {
                let b = allocated(pop((*r).pool, &mut self.free))?;
                (*b.as_ptr()).set_flush(0);
                b
            } else if self.bufs < BUFFERS {
                let b = allocated(ngx_create_temp_buf((*r).pool, BUFFER))?;
                // Once for each buffer, not each use, so that the decoders need no unsafe
                // code for it.
                (*b.as_ptr()).last.write_bytes(0, BUFFER);
                (*b.as_ptr()).tag = (&raw mut ngx_http_autocompress_decompress_module).cast();
                (*b.as_ptr()).set_recycled(1);
                self.bufs += 1;
                b
            } else {
                self.nomem = true;
                return Ok(None);
            };
            self.out_buf = Some(b);
            Ok(self.out_buf)
        }
    }

    /// Runs the decoder once; `b` is the buffer from `make_room()`.
    unsafe fn unpack(
        &mut self,
        r: *mut ngx_http_request_t,
        b: NonNull<ngx_buf_t>,
    ) -> Result<(), Failed> {
        // SAFETY: in_buf has unread bytes from pos to last, which nobody changes before they
        // are read. b is ours alone, with room from last to end that make_room() has
        // initialised; the decoder reports how much it wrote.
        unsafe {
            let input = match self.in_buf.map(NonNull::as_ptr) {
                Some(from) => slice::from_raw_parts((*from).pos, unread(&*from)),
                None => &[],
            };
            let b = b.as_ptr();
            let room =
                slice::from_raw_parts_mut((*b).last, (*b).end.offset_from((*b).last) as usize);

            // Not made in the header filter: an upstream can send its header long before the
            // body. Out of the context during the call, so that a panic drops it.
            let mut decoder = match self.decoder.take() {
                Some(decoder) => decoder,
                None => {
                    Decoder::new(self.format, LARGEST_WINDOW).map_err(|error| self.fail(error))?
                }
            };
            // A later frame can need more than the first. Many responses that were small when
            // they began must not grow past the limit together, so this one may end here. What
            // was reserved at the start stays until the window is known: a frame that is skipped
            // can come first.
            let budget = (*loc_conf(r)).memory;
            let step = decoder
                .step(input, room, &mut |bytes| self.share.grow(bytes, budget))
                .map_err(|error| self.fail(error))?;
            if decoder.has_window() {
                self.share.set(decoder.size());
            }
            self.decoder = Some(decoder);
            // With OutputFull the decoder has filled the room. That was not empty, so this cannot
            // go on for ever. ci/unit/tests/decode.rs checks it for both formats.
            self.again = step.state == State::OutputFull;

            (*b).last = (*b).last.add(step.written);
            if let Some(from) = self.in_buf.map(NonNull::as_ptr) {
                (*from).pos = (*from).pos.add(step.read);
                if step.read == input.len() {
                    self.in_buf = None;
                }
            }
            if (*b).last == (*b).end {
                self.queue(r, b)?;
            }
        }
        Ok(())
    }

    /// Does what `op` asks for, now that the decoder has read all input before it and has no
    /// more output. True if the output should be sent now.
    unsafe fn settle(&mut self, r: *mut ngx_http_request_t) -> Result<bool, Failed> {
        // SAFETY: r is live. out_buf is ours, and make_room() left it for the decoder.
        unsafe {
            let filled = self
                .out_buf
                .map(NonNull::as_ptr)
                .filter(|b| unread(&**b) != 0);
            match self.op {
                Op::Run => {
                    // As gunzip: what there is goes out once all input is used up.
                    let Some(b) = filled.filter(|_| self.input.is_null()) else {
                        return Ok(false);
                    };
                    self.queue(r, b)?;
                }
                Op::Flush => {
                    self.op = Op::Run;
                    if let Some(b) = filled {
                        (*b).set_flush(1);
                        self.queue(r, b)?;
                    } else {
                        self.queue(r, flush_buf(r)?)?;
                    }
                }
                Op::End {
                    last_buf,
                    last_in_chain,
                } => {
                    // Without a byte of a body there is nothing to be cut off, as in gunzip.
                    if let Some(decoder) = self.decoder.take() {
                        decoder.finish().map_err(|error| self.fail(error))?;
                    }
                    self.release();
                    let b = match filled {
                        Some(b) => b,
                        None => {
                            // Zeroed memory is a valid buffer without data. The mark makes
                            // it one that nginx knows to be empty on purpose.
                            let b = allocated(ngx_pcalloc((*r).pool, size_of::<ngx_buf_t>()))?;
                            let b: *mut ngx_buf_t = b.cast().as_ptr();
                            (*b).set_sync(1);
                            b
                        }
                    };
                    (*b).set_last_buf(last_buf.into());
                    (*b).set_last_in_chain(last_in_chain.into());
                    self.queue(r, b)?;
                    self.done = true;
                }
            }
            Ok(true)
        }
    }

    /// The end of a response that cannot be unpacked.
    #[cold]
    fn fail(&self, error: Error) -> Failed {
        // SAFETY: the log is that of the request pool, which is live.
        unsafe {
            if error == Error::NoRoom {
                log_line!(
                    NGX_LOG_ERR,
                    self.log,
                    "autocompress: cannot unpack the response: \"autocompress_memory\" has no \
                     room for a larger window, {} bytes are in use",
                    cache::in_use()
                );
            } else {
                log_line!(
                    NGX_LOG_ERR,
                    self.log,
                    "autocompress: cannot unpack the response: {}",
                    error.text()
                );
            }
        }
        Failed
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
        }
        Ok(())
    }
}

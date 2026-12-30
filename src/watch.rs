// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The event of a response that is being compressed or unpacked.
//!
//! nginx calls the body filters only when it has something for them. That can take long if the
//! client has gone and nginx still reads the response for its cache: the filters would hold
//! their memory until the upstream goes on. So each response has a timer for a look at its
//! client. It only gives memory back. Nothing else can happen there, because nginx may have used
//! the buffers again that the filter still has in its lists.

use nginx_sys::{
    ngx_connection_t, ngx_event_handler_pt, ngx_event_t, ngx_http_request_t, ngx_uint_t,
};

unsafe extern "C" {
    fn autocompress_event(
        event: *mut ngx_event_t,
        c: *mut ngx_connection_t,
        handler: ngx_event_handler_pt,
    );
    fn autocompress_watch(event: *mut ngx_event_t);
    fn autocompress_unwatch(event: *mut ngx_event_t);
    fn autocompress_client_gone(c: *const ngx_connection_t) -> ngx_uint_t;
    fn autocompress_has_upstream(r: *const ngx_http_request_t) -> ngx_uint_t;
}

/// Writes the event, and starts its timer if the response has an upstream: nginx may not call
/// the body filters before the client leaves.
///
/// # Safety
/// `r` is live. `event` is a place in its pool, and `stop()` runs before that pool goes.
pub(crate) unsafe fn start(
    event: *mut ngx_event_t,
    r: *mut ngx_http_request_t,
    handler: ngx_event_handler_pt,
) {
    // SAFETY: see above. nginx frees the connection after the request.
    unsafe {
        autocompress_event(event, (*r).connection, handler);
        if autocompress_has_upstream(r) != 0 {
            autocompress_watch(event);
        }
    }
}

/// Runs the timer, if it does not run yet.
///
/// # Safety
/// `event` is from `start()`, and its request is live.
pub(crate) unsafe fn watch(event: *mut ngx_event_t) {
    // SAFETY: see above.
    unsafe { autocompress_watch(event) }
}

/// Stops the timer, and takes back what was posted.
///
/// # Safety
/// As for `watch()`.
pub(crate) unsafe fn stop(event: *mut ngx_event_t) {
    // SAFETY: see above.
    unsafe { autocompress_unwatch(event) }
}

/// Whether nothing more can go to the client.
///
/// # Safety
/// `c` is live.
pub(crate) unsafe fn client_gone(c: *const ngx_connection_t) -> bool {
    // SAFETY: see above.
    unsafe { autocompress_client_gone(c) != 0 }
}

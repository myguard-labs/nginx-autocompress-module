/*
 * Copyright (C) Igor Sysoev
 * Copyright (C) Nginx, Inc.
 * Copyright (C) 2026 Thijs Eilander
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Request flags and nginx macros. The flags are bit-fields, which the generated
 * Rust bindings put in the wrong place; here the compiler places them.
 */

#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

ngx_uint_t zlibng_header_only(ngx_http_request_t *r) { return r->header_only; }

/* Whether this client gets gzip. Vary is set first: nginx sends it either way. */
ngx_uint_t zlibng_accepted(ngx_http_request_t *r) {
    r->gzip_vary = 1;
    if (!r->gzip_tested) {
        ngx_http_gzip_ok(r);
    }
    return r->gzip_ok;
}

/* What a compressed response needs. zlib-ng reads the body from memory. */
void zlibng_mark_gzip(ngx_http_request_t *r) {
    r->main_filter_need_in_memory = 1;
    ngx_http_clear_content_length(r);
    ngx_http_clear_accept_ranges(r);
    ngx_http_weak_etag(r);
}

/* Whether a filter such as SSI or sub_filter rewrites this body. */
ngx_uint_t zlibng_rewritten(ngx_http_request_t *r) { return r->filter_need_in_memory; }

/* Whether nginx has read an upstream's response to its end. No without buffering. */
ngx_uint_t zlibng_upstream_ended(ngx_http_request_t *r) {
    ngx_event_pipe_t *p = r->upstream ? r->upstream->pipe : NULL;
    return p && (p->upstream_done || p->upstream_eof) && !p->upstream_error;
}

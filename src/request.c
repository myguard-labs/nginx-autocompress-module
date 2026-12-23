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
ngx_uint_t zlibng_gzip_tested(ngx_http_request_t *r) { return r->gzip_tested; }
ngx_uint_t zlibng_gzip_ok(ngx_http_request_t *r) { return r->gzip_ok; }
void zlibng_set_gzip_vary(ngx_http_request_t *r) { r->gzip_vary = 1; }
void zlibng_set_need_in_memory(ngx_http_request_t *r) { r->main_filter_need_in_memory = 1; }
void zlibng_clear_content_length(ngx_http_request_t *r) { ngx_http_clear_content_length(r); }
void zlibng_clear_accept_ranges(ngx_http_request_t *r) { ngx_http_clear_accept_ranges(r); }

/* Whether nginx has read an upstream's response to its end. No without buffering. */
ngx_uint_t zlibng_upstream_ended(ngx_http_request_t *r) {
    ngx_event_pipe_t *p = r->upstream ? r->upstream->pipe : NULL;
    return p && (p->upstream_done || p->upstream_eof) && !p->upstream_error;
}

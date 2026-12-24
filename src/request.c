/*
 * Copyright (C) Igor Sysoev
 * Copyright (C) Nginx, Inc.
 * Copyright (C) 2026 Thijs Eilander
 * SPDX-License-Identifier: BSD-2-Clause
 *
 * Request flags and nginx macros. The flags are bit-fields, which bindgen 0.72
 * put in the wrong place; here the compiler places them.
 */

#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

ngx_uint_t autocompress_header_only(ngx_http_request_t *r) { return r->header_only; }

/* Angie's gzip also compresses 207 Multi-Status, and nginx's does not. */
ngx_uint_t autocompress_angie_status(ngx_uint_t status) {
#ifdef ANGIE_VERSION
    return status == NGX_HTTP_MULTI_STATUS;
#else
    (void)status;
    return 0;
#endif
}

/* Whether this client gets gzip. Vary is set first: nginx sends it either way. */
ngx_uint_t autocompress_accepted(ngx_http_request_t *r) {
    r->gzip_vary = 1;
#if (NGX_HTTP_DEGRADATION)
    ngx_http_core_loc_conf_t *clcf = ngx_http_get_module_loc_conf(r, ngx_http_core_module);
    if (clcf->gzip_disable_degradation && ngx_http_degraded(r)) {
        return 0;
    }
#endif
    if (!r->gzip_tested) {
        ngx_http_gzip_ok(r);
    }
    return r->gzip_ok;
}

/* What a compressed response needs. zlib-ng reads the body from memory. */
void autocompress_mark_gzip(ngx_http_request_t *r) {
    r->main_filter_need_in_memory = 1;
    ngx_http_clear_content_length(r);
    ngx_http_clear_accept_ranges(r);
    ngx_http_weak_etag(r);
}

/* Whether a filter such as SSI or sub_filter rewrites this body. */
ngx_uint_t autocompress_rewritten(ngx_http_request_t *r) { return r->filter_need_in_memory; }

extern ngx_module_t ngx_http_copy_filter_module;

/*
 * Whether nginx has read an upstream's response to its end and is passing on the last
 * of it now. No without buffering. A response in a temporary file can come in parts:
 * the pipe sends what is in the file (out) before what is still in memory (in), and the
 * copy filter reads the file in pieces of output_buffers and keeps the rest (in). With
 * add_before_body the added page goes out first, and the body waits (postponed).
 */
ngx_uint_t autocompress_upstream_ended(ngx_http_request_t *r) {
    ngx_event_pipe_t *p = r->upstream ? r->upstream->pipe : NULL;
    ngx_output_chain_ctx_t *copy = ngx_http_get_module_ctx(r, ngx_http_copy_filter_module);
    return p && (p->upstream_done || p->upstream_eof) && !p->upstream_error
           && !p->writing && !(p->out && p->in) && !(copy && copy->in) && !r->postponed;
}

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

/* Nanoseconds of CPU time of this thread. 0 if there is no such clock. */
uint64_t autocompress_cpu_time(void) {
    struct timespec time;
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &time) != 0) {
        return 0;
    }
    return (uint64_t)time.tv_sec * 1000000000 + (uint64_t)time.tv_nsec;
}

ngx_uint_t autocompress_header_only(ngx_http_request_t *r) { return r->header_only; }

/* Whether $http_x_forwarded_for reads the dedicated header rather than the generic list. */
ngx_uint_t autocompress_has_xff_variable(void) {
#if (NGX_HTTP_X_FORWARDED_FOR)
    return 1;
#else
    return 0;
#endif
}

/* Angie's gzip also compresses 207 Multi-Status, and nginx's does not. */
ngx_uint_t autocompress_angie_status(ngx_uint_t status) {
#ifdef ANGIE_VERSION
    return status == NGX_HTTP_MULTI_STATUS;
#else
    (void)status;
    return 0;
#endif
}

/* "gzip_disable degradation", if this nginx has it. */
static ngx_uint_t degraded(ngx_http_request_t *r) {
#if (NGX_HTTP_DEGRADATION)
    ngx_http_core_loc_conf_t *clcf = ngx_http_get_module_loc_conf(r, ngx_http_core_module);
    return clcf->gzip_disable_degradation && ngx_http_degraded(r);
#else
    (void)r;
    return 0;
#endif
}

/* Whether this client gets gzip. Vary is set first: nginx sends it either way. */
ngx_uint_t autocompress_accepted(ngx_http_request_t *r) {
    r->gzip_vary = 1;
    if (degraded(r)) {
        return 0;
    }
    if (!r->gzip_tested) {
        ngx_http_gzip_ok(r);
    }
    return r->gzip_ok;
}

/* For a response of which the client decides the coding. nginx sends the header. */
void autocompress_vary(ngx_http_request_t *r) { r->gzip_vary = 1; }

/*
 * Whether nginx's rules allow a compressed response, whatever codings the client takes:
 * gzip_http_version, gzip_proxied, gzip_disable, and only for a main request. nginx has
 * them in one function with its test for gzip in Accept-Encoding, so that function sees
 * a header which always passes. Its answer is only for this call: everything that it
 * reads or writes here is put back.
 */
ngx_uint_t autocompress_gzip_policy(ngx_http_request_t *r) {
    static ngx_table_elt_t gzip = {1, ngx_string("Accept-Encoding"), ngx_string("gzip,"),
                                   (u_char *)"accept-encoding", NULL};
    ngx_table_elt_t *header = r->headers_in.accept_encoding;
    ngx_uint_t tested = r->gzip_tested;
    ngx_uint_t ok = r->gzip_ok;
    r->headers_in.accept_encoding = &gzip;
    ngx_uint_t allowed = ngx_http_gzip_ok(r) == NGX_OK;
    r->headers_in.accept_encoding = header;
    r->gzip_tested = tested;
    r->gzip_ok = ok;
    return allowed;
}

/* Dynamic compression also observes gzip_disable degradation. */
ngx_uint_t autocompress_allowed(ngx_http_request_t *r) {
    return degraded(r) ? 0 : autocompress_gzip_policy(r);
}

/* Let gunzip use the selector's acceptance of a gzip_static on file. */
void autocompress_mark_static_gzip(ngx_http_request_t *r) {
    r->gzip_tested = 1;
    r->gzip_ok = 1;
}

/* What a compressed response needs. The compressors read the body from memory. */
void autocompress_mark_compressed(ngx_http_request_t *r) {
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

/* What the location says about opening files, in an "of" that is all zeros. */
void autocompress_open_rules(ngx_http_core_loc_conf_t *clcf, ngx_open_file_info_t *of) {
    of->read_ahead = clcf->read_ahead;
    of->directio = clcf->directio;
    of->valid = clcf->open_file_cache_valid;
    of->min_uses = clcf->open_file_cache_min_uses;
    of->errors = clcf->open_file_cache_errors;
    of->events = clcf->open_file_cache_events;
}

/* What an open file is: 1 for a directory, 2 for a regular file, 4 if it is read directly. */
ngx_uint_t autocompress_file_kind(ngx_open_file_info_t *of) {
    return of->is_dir | of->is_file << 1 | of->is_directio << 2;
}

/* The response is a file as it is: a client can ask for a part of it. */
void autocompress_mark_file(ngx_http_request_t *r) {
    r->root_tested = !r->error_page;
    r->allow_ranges = 1;
}

/* The whole file as the body of the response. */
void autocompress_file_body(ngx_http_request_t *r, ngx_open_file_info_t *of, ngx_buf_t *b) {
    b->file_last = of->size;
    b->in_file = of->size != 0;
    b->last_buf = r == r->main;
    b->last_in_chain = 1;
    b->sync = !b->last_buf && !b->in_file;
    b->file->fd = of->fd;
    b->file->directio = of->is_directio;
}

/*
 * Lets the other connections of the worker go first. The response goes on in the next round
 * of the event loop, with the write event of its connection, which nginx's own write filter
 * uses in the same way. nginx deletes the event when it closes the connection. That event also
 * marks a socket as ready that is full, and the next write finds out: without it, a response
 * to a slow client would keep its compressor until the client has read enough. If limit_rate
 * holds the response back, there is a timer for the event already.
 *
 * Returns 0 if the response must go on now. nginx's event pipe calls the filters on such an
 * event only if there is more to pass on, or if the filters hold enough. If the upstream
 * waits, the rest would wait with it, and "gzip_no_buffer" says that it must not.
 */
ngx_uint_t autocompress_pause(ngx_http_request_t *r, ngx_uint_t no_buffer) {
    ngx_connection_t *c = r->connection;
    ngx_http_request_t *active = c->data;
    ngx_event_pipe_t *p = active->upstream ? active->upstream->pipe : NULL;
    if (no_buffer && p && !p->downstream_done) {
        return 0;
    }
    if (!c->write->delayed) {
        ngx_post_event(c->write, &ngx_posted_next_events);
    }
    /* A flush before the rest has cleared it. */
    c->buffered |= NGX_HTTP_GZIP_BUFFERED;
    return 1;
}

/* Whether that event is still to come. */
ngx_uint_t autocompress_posted(ngx_http_request_t *r) { return r->connection->write->posted; }

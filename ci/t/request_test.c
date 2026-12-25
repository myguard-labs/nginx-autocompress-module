// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// autocompress_allowed() of src/request.c with an ngx_http_gzip_ok() of this file, which
// shows what a client cannot see: that the request is afterwards as it was before. And
// autocompress_pause(): when it posts an event, and when the response has to go on.
// test_request.py compiles and runs it. Exit status 0 is a pass.

#include "../../src/request.c"

#include <stdio.h>

static ngx_int_t answer;
static ngx_uint_t calls, wrong_header;

/* Changes the request as nginx's function does. */
ngx_int_t ngx_http_gzip_ok(ngx_http_request_t *r) {
    ngx_str_t *value = &r->headers_in.accept_encoding->value;
    calls++;
    r->gzip_tested = 1;
    if (value->len != 5 || ngx_memcmp(value->data, "gzip,", 5) != 0) {
        wrong_header++;
    }
    if (answer == NGX_OK) {
        r->gzip_ok = 1;
    }
    return answer;
}

/* What else src/request.c needs. */
ngx_module_t ngx_http_core_module, ngx_http_copy_filter_module;
ngx_queue_t ngx_posted_next_events;
void ngx_http_weak_etag(ngx_http_request_t *r) { (void)r; }
#if (NGX_HTTP_DEGRADATION)
static ngx_uint_t is_degraded;
ngx_uint_t ngx_http_degraded(ngx_http_request_t *r) {
    (void)r;
    return is_degraded;
}
#endif

static ngx_http_request_t request;

/* The call from one state of the request. Returns the number of faults. */
static int check(ngx_table_elt_t *header, ngx_uint_t tested, ngx_uint_t ok, ngx_uint_t expected) {
    request.headers_in.accept_encoding = header;
    request.gzip_tested = tested;
    request.gzip_ok = ok;
    ngx_uint_t allowed = autocompress_allowed(&request);
    int faults = (allowed != expected) + (request.headers_in.accept_encoding != header)
                 + (request.gzip_tested != tested) + (request.gzip_ok != ok)
                 + (request.gzip_vary != 0);
    if (faults) {
        printf("header %d, tested %d, ok %d, expected %d: %d faults\n", header != NULL,
               (int)tested, (int)ok, (int)expected, faults);
    }
    return faults;
}

/* A pause in one state of the connection. Returns whether an event was posted. */
static ngx_uint_t posts(ngx_uint_t ready, ngx_uint_t delayed, int *faults) {
    static ngx_event_t event;
    static ngx_connection_t connection;
    ngx_memzero(&event, sizeof(event));
    ngx_memzero(&connection, sizeof(connection));
    ngx_queue_init(&ngx_posted_next_events);
    event.ready = ready;
    event.delayed = delayed;
    connection.write = &event;
    connection.data = &request;
    request.connection = &connection;
    /* The second one while the event is still to come. */
    for (int i = 0; i < 2; i++) {
        *faults += autocompress_pause(&request, 1) != 1;
        *faults += autocompress_posted(&request) != event.posted;
    }
    *faults += connection.buffered != NGX_HTTP_GZIP_BUFFERED;
    *faults += ngx_queue_empty(&ngx_posted_next_events) == event.posted;
    return event.posted;
}

/* Returns the number of faults. */
static int check_pause(void) {
    int faults = 0;
    /* Also for a client that cannot take more now. */
    /* A statement each for the call, which counts faults too. */
    int posted = posts(1, 0, &faults);
    faults += posted != 1;
    posted = posts(0, 0, &faults);
    faults += posted != 1;
    /* limit_rate has a timer. */
    posted = posts(1, 1, &faults);
    faults += posted != 0;

    /* With "gzip_no_buffer", not as long as nginx's event pipe passes the body on. */
    static ngx_event_pipe_t pipe;
    static ngx_http_upstream_t upstream;
    static ngx_event_t event;
    static ngx_connection_t connection;
    connection.write = &event;
    connection.data = &request;
    request.connection = &connection;
    request.upstream = &upstream;
    faults += autocompress_pause(&request, 1) != 1;
    upstream.pipe = &pipe;
    faults += autocompress_pause(&request, 0) != 1;
    connection.buffered = 0;
    faults += autocompress_pause(&request, 1) != 0 || connection.buffered != 0;
    pipe.downstream_done = 1;
    faults += autocompress_pause(&request, 1) != 1;
    request.upstream = NULL;
    request.connection = NULL;
    if (faults) {
        printf("pause: %d faults\n", faults);
    }
    return faults;
}

int main(void) {
    ngx_table_elt_t br = {1, ngx_string("Accept-Encoding"), ngx_string("br"), NULL, NULL};
    ngx_table_elt_t *headers[] = {NULL, &br};
    /* Not tested yet, and both answers of an earlier test. */
    ngx_uint_t flags[][2] = {{0, 0}, {1, 0}, {1, 1}};
    ngx_http_core_loc_conf_t core = {0};
    void *configurations[] = {&core};
    int faults = 0;
    request.loc_conf = configurations;

    for (ngx_uint_t i = 0; i < 2; i++) {
        for (ngx_uint_t j = 0; j < 3; j++) {
            answer = NGX_OK;
            faults += check(headers[i], flags[j][0], flags[j][1], 1);
            answer = NGX_DECLINED;
            faults += check(headers[i], flags[j][0], flags[j][1], 0);
        }
    }
    faults += calls != 12 || wrong_header != 0;
    faults += check_pause();

#if (NGX_HTTP_DEGRADATION)
    answer = NGX_OK;
    is_degraded = 1;
    faults += check(&br, 0, 0, 1);
    core.gzip_disable_degradation = 1;
    faults += check(&br, 0, 0, 0);
#endif

    printf("%d faults, %d calls\n", faults, (int)calls);
    return faults != 0;
}

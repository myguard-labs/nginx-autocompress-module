// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// autocompress_allowed() of src/request.c with an ngx_http_gzip_ok() of this file, which
// shows what a client cannot see: that the request is afterwards as it was before. And
// autocompress_pause(): when it posts an event, and when the response has to go on.
// The headers probe must also restore the real response when allocation fails.
// test_request.py compiles and runs it. Exit status 0 is a pass.

#include "../../src/request.c"

#include <stdio.h>
#include <stdlib.h>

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

static void *allocations[3];
static size_t allocated, allocation_limit;

void *ngx_palloc(ngx_pool_t *pool, size_t size) {
    (void)pool;
    if (allocated >= sizeof(allocations) / sizeof(*allocations) || allocated >= allocation_limit) {
        return NULL;
    }
    void *allocation = malloc(size);
    if (allocation != NULL) {
        allocations[allocated++] = allocation;
    }
    return allocation;
}

ngx_int_t ngx_http_test_predicates(ngx_http_request_t *r, ngx_array_t *predicates) {
    (void)predicates;
#if (NGX_PCRE)
    if (r->ncaptures != (r->variables[0].valid ? 0 : 2)) {
        return NGX_ERROR;
    }
#endif
    return r->variables[0].valid ? NGX_OK : NGX_DECLINED;
}

static ngx_int_t change_probe_headers(ngx_http_request_t *r) {
    ngx_str_set(&r->headers_out.cache_control->value, "public");
    r->variables[0].valid = 0;
#if (NGX_PCRE)
    static int captures[2];
    r->captures = captures;
    r->ncaptures = 2;
#endif
    r->expect_trailers = 1;
    return NGX_OK;
}

static ngx_uint_t probe_saw_public(ngx_http_request_t *r) {
    return ngx_strcmp(r->headers_out.cache_control->value.data, "public") == 0;
}

/* "keep" is for a location with a bypass, which has a saved state: the bypass sees what
 * the replayed filter changed, or what was saved if the replay fails. */
static int check_headers_probe(ngx_uint_t keep) {
    ngx_http_request_t probe = {0};
    ngx_http_core_main_conf_t core = {0};
    void *main_conf[] = {&core};
    ngx_http_variable_value_t variable = {0};
    ngx_table_elt_t header = {1, ngx_string("Cache-Control"), ngx_string("no-transform"), NULL, NULL};
    probe.main_conf = main_conf;
    core.variables.nelts = 1;
    probe.variables = &variable;
    variable.valid = 1;
    probe.headers_out.cache_control = &header;
    ngx_list_t *headers = &probe.headers_out.headers;
    headers->part.elts = &header;
    headers->part.nelts = 1;
    headers->last = &headers->part;

    int faults = 0;
    ngx_array_t condition = {0};
    ngx_array_t *const conditions[] = {&condition};
    size_t capacity = sizeof(allocations) / sizeof(*allocations);
    for (size_t limit = keep ? 2 : 0; limit <= capacity; limit++) {
        ngx_uint_t fixed = 0;
        allocation_limit = capacity;
        void *saved = keep ? autocompress_save_bypass_state(&probe) : NULL;
        allocation_limit = limit;
        ngx_int_t result = autocompress_probe_headers(&probe, change_probe_headers,
            probe_saw_public, &fixed, saved);
        ngx_uint_t complete = limit == capacity;
        ngx_int_t seen = keep ? (complete ? NGX_DECLINED : NGX_OK) : NGX_ERROR;
        faults += autocompress_probe_bypasses(&probe, conditions, 1, saved) != seen;
        faults += result != (complete ? NGX_OK : NGX_ERROR) || fixed != complete;
        faults += probe.headers_out.cache_control != &header || headers->part.elts != &header;
        faults += headers->part.nelts != 1 || headers->last != &headers->part;
        faults += probe.variables != &variable || !variable.valid || probe.expect_trailers;
        faults += ngx_strcmp(header.value.data, "no-transform") != 0;
#if (NGX_PCRE)
        faults += probe.captures != NULL || probe.ncaptures != 0;
#endif
        while (allocated != 0) {
            free(allocations[--allocated]);
        }
    }
    if (faults) {
        printf("headers probe, keep %d: %d faults\n", (int)keep, faults);
    }
    return faults;
}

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
    faults += check_headers_probe(0);
    faults += check_headers_probe(1);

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

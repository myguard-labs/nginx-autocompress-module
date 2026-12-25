// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// autocompress_allowed() of src/request.c with an ngx_http_gzip_ok() of this file, which
// shows what a client cannot see: that the request is afterwards as it was before.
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

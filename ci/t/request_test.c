// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// autocompress_allowed() of src/request.c with an ngx_http_gzip_ok() of this file, which
// shows what a client cannot see: that the request is afterwards as it was before. And
// autocompress_pause() and autocompress_resume(): which event they post, when the response has
// to go on, and what nginx's event pipe learns.
// The headers probe must also restore the real response when it fails, at every allocation
// that it makes. Then autocompress_upstream_ended() and autocompress_file_body(), whose rare
// cases depend on what nginx has read when it calls a filter.
// test_request.py compiles and runs it. Exit status 0 is a pass.

#ifdef REQUEST_EVENT_FIXTURE
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

ngx_queue_t ngx_posted_events, ngx_posted_next_events;

ngx_uint_t autocompress_client_gone(const ngx_connection_t *c);
ngx_uint_t autocompress_pause(ngx_http_request_t *r, ngx_uint_t no_buffer, ngx_event_t *own);
ngx_uint_t autocompress_posted(const ngx_event_t *ev);
void autocompress_resume(ngx_connection_t *c);
#else
#include "../../src/request.c"
#endif

#include <stdio.h>
#include <stdlib.h>

#ifndef REQUEST_EVENT_FIXTURE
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
ngx_queue_t ngx_posted_events;
ngx_queue_t ngx_posted_next_events;
void ngx_http_weak_etag(ngx_http_request_t *r) { (void)r; }
#if (NGX_HTTP_DEGRADATION)
static ngx_uint_t is_degraded;
ngx_uint_t ngx_http_degraded(ngx_http_request_t *r) {
    (void)r;
    return is_degraded;
}
#endif

/* The pool: it refuses every allocation from number allocation_limit on, and number refused
 * alone, so that going on after that one shows. Each allocation is a block of its own, so
 * that AddressSanitizer sees an access outside it. */
static void *allocations[8];
static size_t allocated, allocation_limit, asked, refused = SIZE_MAX;

void *ngx_palloc(ngx_pool_t *pool, size_t size) {
    (void)pool;
    if (asked++ == refused || allocated >= sizeof(allocations) / sizeof(*allocations)
        || allocated >= allocation_limit)
    {
        return NULL;
    }
    void *allocation = malloc(size);
    if (allocation != NULL) {
        allocations[allocated++] = allocation;
    }
    return allocation;
}

static void free_allocations(void) {
    while (allocated != 0) {
        free(allocations[--allocated]);
    }
    asked = 0;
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
    /* The saved state, the variables and the list of headers. */
    size_t capacity = 3;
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
        free_allocations();
    }
    if (faults) {
        printf("headers probe, keep %d: %d faults\n", (int)keep, faults);
    }
    return faults;
}

/* A response with everything that the probe copies: headers in two parts of the list, a
 * chain that starts in the second part and goes on outside the list, a header that is only
 * in its field, and captures. */
typedef struct {
    ngx_http_request_t r;
    ngx_http_core_main_conf_t core;
    void *main_conf[1];
    ngx_http_variable_value_t variables[2];
    int captures[3];
    ngx_table_elt_t first[2], second[1], outside, etag;
    ngx_list_part_t part;
} probe_t;

static const ngx_str_t PROBE_VALUES[] = {
    ngx_string("</a>; rel=preload"), ngx_string("Mon, 28 Sep 1970 06:00:00 GMT"),
    ngx_string("no-transform"), ngx_string("max-age=1"), ngx_string("\"etag\""),
};

static void set_probe(probe_t *p) {
    ngx_memzero(p, sizeof(*p));
    p->main_conf[0] = &p->core;
    p->r.main_conf = p->main_conf;
    p->core.variables.nelts = 2;
    p->r.variables = p->variables;
    p->variables[0].valid = 1;
#if (NGX_PCRE)
    p->core.ncaptures = 3;
    p->r.captures = p->captures;
    p->r.ncaptures = 2;
    p->captures[2] = 7;
#endif

    ngx_table_elt_t *headers[] = {
        &p->first[0], &p->first[1], &p->second[0], &p->outside, &p->etag,
    };
    for (size_t i = 0; i < sizeof(headers) / sizeof(*headers); i++) {
        headers[i]->hash = 1;
        headers[i]->value = PROBE_VALUES[i];
    }
    ngx_http_headers_out_t *out = &p->r.headers_out;
    out->headers.part.elts = p->first;
    out->headers.part.nelts = 2;
    out->headers.part.next = &p->part;
    out->headers.last = &p->part;
    p->part.elts = p->second;
    p->part.nelts = 1;
    out->link = &p->first[0];
    out->last_modified = &p->first[1];
    out->cache_control = &p->second[0];
    p->second[0].next = &p->outside;
    out->etag = &p->etag;
    out->status = NGX_HTTP_OK;
    out->content_length_n = 1000;
}

/* What is not as set_probe() left it. */
static int probe_faults(probe_t *p) {
    ngx_http_headers_out_t *out = &p->r.headers_out;
    int faults = out->link != &p->first[0] || out->last_modified != &p->first[1];
    faults += out->cache_control != &p->second[0] || p->second[0].next != &p->outside;
    faults += out->etag != &p->etag || out->expires != NULL || p->outside.next != NULL;
    faults += out->headers.part.elts != p->first || out->headers.part.nelts != 2;
    faults += out->headers.part.next != &p->part || out->headers.last != &p->part;
    faults += p->part.elts != p->second || p->part.nelts != 1 || p->part.next != NULL;
    faults += out->status != NGX_HTTP_OK || out->content_length_n != 1000;
    faults += p->r.expect_trailers != 0;
    faults += p->r.variables != p->variables || !p->variables[0].valid || p->variables[1].valid;
#if (NGX_PCRE)
    faults += p->r.captures != p->captures || p->r.ncaptures != 2;
    faults += p->captures[0] != 0 || p->captures[2] != 7;
    faults += p->r.captures_data != NULL || p->r.realloc_captures;
#endif
    const ngx_table_elt_t *headers[] = {
        &p->first[0], &p->first[1], &p->second[0], &p->outside, &p->etag,
    };
    for (size_t i = 0; i < sizeof(headers) / sizeof(*headers); i++) {
        faults += headers[i]->hash != 1 || headers[i]->value.data != PROBE_VALUES[i].data
                  || headers[i]->value.len != PROBE_VALUES[i].len;
    }
    return faults;
}

static probe_t *replayed;
static ngx_int_t replay_result;
static int replay_faults;
static ngx_uint_t replays;

/* The replayed filter: looks at the copies, then writes to everything it can reach. */
static ngx_int_t overwrite_probe(ngx_http_request_t *r) {
    replays++;
    ngx_http_headers_out_t *out = &r->headers_out;
    ngx_table_elt_t *copies = out->headers.part.elts;
    int faults = out->headers.part.nelts != 3 || out->headers.part.next != NULL;
    faults += copies == replayed->first || out->headers.last != &out->headers.part;
    faults += out->link != &copies[0] || out->last_modified != &copies[1];
    faults += out->cache_control != &copies[2] || out->expires != NULL;
    ngx_table_elt_t *outside = out->cache_control->next;
    faults += outside == NULL || outside == &replayed->outside || out->etag == &replayed->etag;
    faults += r->variables == replayed->variables || !r->variables[0].valid;
    if (faults) {
        replay_faults += faults;
        return NGX_ERROR;
    }

    ngx_table_elt_t *headers[] = {&copies[0], &copies[1], &copies[2], outside, out->etag};
    for (size_t i = 0; i < sizeof(headers) / sizeof(*headers); i++) {
        replay_faults += headers[i]->value.data != PROBE_VALUES[i].data;
        replay_faults += headers[i]->next != (i == 2 ? outside : NULL);
        ngx_memzero(headers[i], sizeof(*headers[i]));
    }
    /* There is room for one more, as ngx_list_push() adds it. */
    replay_faults += out->headers.nalloc != 4;
    ngx_table_elt_t *added = &copies[out->headers.part.nelts++];
    ngx_memzero(added, sizeof(*added));
    out->expires = added;
    out->status = NGX_HTTP_NOT_MODIFIED;
    out->content_length_n = -1;
    r->expect_trailers = 1;
    ngx_memzero(r->variables, 2 * sizeof(*r->variables));
    r->variables[1].valid = 1;
#if (NGX_PCRE)
    replay_faults += r->captures == replayed->captures || r->captures[2] != 7;
    ngx_memset(r->captures, 1, 3 * sizeof(*r->captures));
    r->ncaptures = 3;
    r->captures_data = (u_char *)"captured";
    r->realloc_captures = 1;
#endif
    return replay_result;
}

static ngx_uint_t replay_policy(ngx_http_request_t *r) {
    return r->headers_out.status == NGX_HTTP_NOT_MODIFIED ? 5 : 0;
}

/* The probe of that response, with this allocation refused. */
static int run_probe(size_t number, ngx_int_t expected, ngx_uint_t expected_replays) {
    static probe_t probe;
    ngx_uint_t policy = 0;
    set_probe(&probe);
    replayed = &probe;
    replays = 0;
    replay_faults = 0;
    allocation_limit = sizeof(allocations) / sizeof(*allocations);
    refused = number;
    ngx_int_t result = autocompress_probe_headers(&probe.r, overwrite_probe, replay_policy,
        &policy, NULL);
    refused = SIZE_MAX;
    int faults = result != expected;
    faults += replays != expected_replays || policy != (expected == NGX_OK ? 5 : 0);
    faults += replay_faults + probe_faults(&probe);
    if (faults) {
        printf("headers probe, allocation %d refused: %d faults\n", (int)number, faults);
    }
    return faults;
}

static int check_probe_failures(void) {
    /* The saved state, the variables, the captures, the list, and the two headers outside it. */
#if (NGX_PCRE)
    size_t needed = 6;
#else
    size_t needed = 5;
#endif
    replay_result = NGX_OK;
    int faults = 0;
    /* The probe never asks for number needed, so the last round has all that it wants. */
    for (size_t number = 0; number <= needed; number++) {
        ngx_uint_t enough = number == needed;
        faults += run_probe(number, enough ? NGX_OK : NGX_ERROR, enough);
        faults += allocated != number;
        free_allocations();
    }
    /* The filter itself fails, after it has changed everything. */
    replay_result = NGX_ERROR;
    faults += run_probe(needed, NGX_ERROR, 1);
    free_allocations();

    probe_t probe;
    ngx_uint_t policy = 0;
    set_probe(&probe);
    faults += autocompress_probe_headers(&probe.r, NULL, replay_policy, &policy, NULL)
              != NGX_ERROR;
    faults += allocated != 0 || policy != 0 || probe_faults(&probe);

    /* More headers than fit in memory, in one part and in both together: no list then. */
    ngx_uint_t counts[][2] = {
        {SIZE_MAX / sizeof(ngx_table_elt_t), 1},
        {2, SIZE_MAX / sizeof(ngx_table_elt_t) - 2},
    };
    for (size_t i = 0; i < sizeof(counts) / sizeof(*counts); i++) {
        set_probe(&probe);
        ngx_list_part_t *first = &probe.r.headers_out.headers.part;
        first->nelts = counts[i][0];
        probe.part.nelts = counts[i][1];
        faults += autocompress_probe_headers(&probe.r, overwrite_probe, replay_policy, &policy,
            NULL) != NGX_ERROR;
        faults += allocated != needed - 3 || policy != 0;
        faults += first->nelts != counts[i][0] || probe.part.nelts != counts[i][1];
        first->nelts = 2;
        probe.part.nelts = 1;
        faults += probe_faults(&probe);
        free_allocations();
    }

    /* Nothing to copy, and a size that does not fit in a size_t. */
    static const uint64_t word;
    faults += copy_array(NULL, NULL, 1, sizeof(word)) != NULL;
    faults += copy_array(NULL, &word, SIZE_MAX / sizeof(word) + 1, sizeof(word)) != NULL;
    faults += allocated != 0;
    if (faults) {
        printf("failures of the headers probe: %d faults\n", faults);
    }
    return faults;
}

static size_t remap_count;
static ngx_table_elt_t *remap_standalone;

static ngx_int_t check_remapped_chains(ngx_http_request_t *r) {
    ngx_http_headers_out_t *out = &r->headers_out;
    ngx_table_elt_t *copies = out->headers.part.elts;
    ngx_table_elt_t *cache = out->cache_control, *link = out->link;
    ngx_table_elt_t *last = NULL;
    if (out->headers.part.nelts != remap_count || out->headers.part.next != NULL) {
        return NGX_ERROR;
    }
    for (size_t i = 0; i < remap_count; i += 2) {
        if (cache != &copies[i] || link != &copies[i + 1]) {
            return NGX_ERROR;
        }
        last = link;
        cache = cache->next;
        link = link->next;
    }
    if (link != NULL || cache == NULL || cache == remap_standalone || cache->next != NULL
        || cache->hash != 1 || out->expires != last)
    {
        return NGX_ERROR;
    }
    cache->hash = 0;
    out->status = NGX_HTTP_NOT_MODIFIED;
    return NGX_OK;
}

static int run_growing_probe(ngx_http_request_t *r, size_t limit, size_t needed) {
    ngx_http_headers_out_t actual = r->headers_out;
    const ngx_http_headers_out_t *out = &r->headers_out;
    autocompress_bypass_state_t saved = {0};
    allocation_limit = needed;
    refused = limit;
    ngx_uint_t policy = 0;
    ngx_int_t result = autocompress_probe_headers(r, check_remapped_chains,
        replay_policy, &policy, &saved);
    int ok = limit == needed;
    int faults = result != (ok ? NGX_OK : NGX_ERROR) || policy != (ok ? 5 : 0);
    faults += allocated != limit || out->cache_control != actual.cache_control;
    faults += out->link != actual.link || out->expires != actual.expires;
    faults += out->headers.part.elts != actual.headers.part.elts;
    faults += out->headers.part.next != actual.headers.part.next;
    faults += out->headers.part.nelts != actual.headers.part.nelts;
    faults += out->headers.last != actual.headers.last || out->status != actual.status;
    faults += remap_standalone->hash != 1;
    free_allocations();
    return faults;
}

static int check_growing_probe(void) {
    enum { PARTS = 128, WIDTH = 8 };
    /* Each part has one extra slot outside the active range. The last part in
     * list order ends immediately before the standalone Cache-Control node. */
    static ngx_table_elt_t rows[PARTS][WIDTH + 1];
    static ngx_list_part_t parts[PARTS];
    static const size_t sizes[] = {0, 1, 4, 5, 8, 32, PARTS};
    int faults = 0;
    for (size_t i = 0; i < sizeof(sizes) / sizeof(*sizes); i++) {
        size_t count = sizes[i];
        ngx_http_request_t r = {0};
        ngx_list_t *list = &r.headers_out.headers;
        ngx_list_part_t *part = &list->part;
        ngx_table_elt_t **cache = &r.headers_out.cache_control, **link = &r.headers_out.link;
        remap_standalone = &rows[0][WIDTH];
        *remap_standalone = (ngx_table_elt_t){1, ngx_string("Cache-Control"),
                                            ngx_string("public"), NULL, NULL};
        for (size_t row = count; row > 0; row--) {
            ngx_table_elt_t *entries = rows[row - 1];
            *part = (ngx_list_part_t){entries, WIDTH, &parts[row - 1]};
            part = part->next;
            for (size_t col = 0; col < WIDTH; col += 2) {
                entries[col] = *remap_standalone;
                entries[col + 1] = (ngx_table_elt_t){1, ngx_string("Link"),
                                                    ngx_string("</a>; rel=preload"), NULL, NULL};
                *cache = &entries[col];
                *link = &entries[col + 1];
                cache = &entries[col].next;
                link = &entries[col + 1].next;
            }
        }
        *part = (ngx_list_part_t){remap_standalone, 0, NULL};
        list->last = part;
        /* A lone populated part need not be the embedded first part. */
        ngx_list_part_t populated;
        if (count == 1) {
            populated = list->part;
            list->part = (ngx_list_part_t){NULL, 0, &populated};
        }
        *cache = remap_standalone;
        r.headers_out.expires = count == 0 ? NULL : &rows[0][WIDTH - 1];
        remap_count = count * WIDTH;

        size_t needed = count > 4 ? 3 : 2;
        /* Fail each allocation at the first pool-index size: list, index,
         * then standalone copy. Other sizes must make the expected allocations. */
        for (size_t limit = count == 5 ? 0 : needed; limit <= needed; limit++) {
            int wrong = run_growing_probe(&r, limit, needed);
            wrong += *cache != remap_standalone || *link != NULL;
            if (wrong) {
                printf("indexed probe, %zu parts, allocation %zu refused: %d faults\n",
                       count, limit, wrong);
                faults += wrong;
            }
        }
    }
    refused = SIZE_MAX;
    return faults;
}

/* Lists that no location has set are passed over, before and after one that is set. */
static int check_unset_bypasses(void) {
    probe_t probe;
    set_probe(&probe);
    /* ngx_http_test_predicates() declines with this. */
    autocompress_bypass_state_t saved = bypass_state(&probe.r);
    ngx_http_variable_value_t variables[2] = {{0}};
    saved.variables = variables;
    ngx_array_t condition = {0};
    ngx_array_t *const lists[] = {NULL, NGX_CONF_UNSET_PTR, &condition, NULL};
    int faults = autocompress_probe_bypasses(&probe.r, lists, 0, &saved) != NGX_OK;
    faults += autocompress_probe_bypasses(&probe.r, lists, 2, &saved) != NGX_OK;
    faults += autocompress_probe_bypasses(&probe.r, lists, 4, &saved) != NGX_DECLINED;
    faults += probe_faults(&probe);
    if (faults) {
        printf("unset bypasses: %d faults\n", faults);
    }
    return faults;
}

/* One reason at a time why more of an upstream's response is still to come. */
static int check_upstream_ended(void) {
    enum {
        ENDED, END_OF_FILE, COPY_IDLE, OUT, IN, LAST_THAT_ENDED = IN,
        NO_UPSTREAM, NO_PIPE, READING, FAILED, WRITING, OUT_AND_IN, COPYING, POSTPONED, CASES,
    };
    int faults = 0;
    for (int i = 0; i < CASES; i++) {
        ngx_http_request_t r = {0};
        ngx_http_upstream_t upstream = {0};
        ngx_event_pipe_t pipe = {0};
        ngx_output_chain_ctx_t copy = {0};
        ngx_chain_t link = {0};
        ngx_http_postponed_request_t postponed = {0};
        void *contexts[] = {i == COPY_IDLE || i == COPYING ? &copy : NULL};
        r.ctx = contexts;
        r.upstream = i == NO_UPSTREAM ? NULL : &upstream;
        upstream.pipe = i == NO_PIPE ? NULL : &pipe;
        pipe.upstream_done = i != READING && i != END_OF_FILE;
        pipe.upstream_eof = i == END_OF_FILE;
        pipe.upstream_error = i == FAILED;
        pipe.writing = i == WRITING ? &link : NULL;
        pipe.out = i == OUT || i == OUT_AND_IN ? &link : NULL;
        pipe.in = i == IN || i == OUT_AND_IN ? &link : NULL;
        copy.in = i == COPYING ? &link : NULL;
        r.postponed = i == POSTPONED ? &postponed : NULL;
        if (autocompress_upstream_ended(&r) != (i <= LAST_THAT_ENDED)) {
            printf("end of the upstream's response: case %d is wrong\n", i);
            faults++;
        }
    }
    return faults;
}

/* A header is the upstream's only if it has both the name and the value of the same line. */
static int check_from_upstream(void) {
    ngx_http_request_t r = {0};
    ngx_http_upstream_t upstream = {0};
    ngx_table_elt_t first[] = {{1, ngx_string("X-Other"), ngx_string("bypass"), NULL, NULL}};
    ngx_table_elt_t second[] = {
        {1, ngx_string("X-Empty"), ngx_null_string, NULL, NULL},
        {1, ngx_string("X-Autocompress-Hint"), ngx_string("low-latency"), NULL, NULL}};
    ngx_table_elt_t copy = second[1], value_of_another = second[1], name_only = second[1];
    ngx_table_elt_t no_value = second[1], shorter_value = second[1], shorter_name = second[1];
    u_char written[] = "low-latency";
    ngx_list_part_t *part = &upstream.headers_in.headers.part;
    ngx_list_part_t last = {second, 2, NULL};
    int faults = 0;

    value_of_another.value = first[0].value;
    name_only.value.data = written;
    ngx_str_null(&no_value.value);
    shorter_value.value.len--;
    shorter_name.key.len--;
    faults += autocompress_from_upstream(&r, &copy) != 0;
    r.upstream = &upstream;
    faults += autocompress_from_upstream(&r, &copy) != 0;
    *part = (ngx_list_part_t){first, 1, &last};
    faults += autocompress_from_upstream(&r, &copy) != 1;
    faults += autocompress_from_upstream(&r, &value_of_another) != 0;
    faults += autocompress_from_upstream(&r, &name_only) != 0;
    faults += autocompress_from_upstream(&r, &no_value) != 0;
    /* Another module has cut off the end, in the memory of the upstream's line. */
    faults += autocompress_from_upstream(&r, &shorter_value) != 0;
    faults += autocompress_from_upstream(&r, &shorter_name) != 0;
    /* It is the upstream's without a value too, and then asks for nothing. */
    faults += autocompress_from_upstream(&r, &second[0]) != 1;
    if (faults) {
        printf("from upstream: %d faults\n", faults);
    }
    return faults;
}

/* A file as the body, whole or empty, of the request itself or of a part of it. */
static int check_file_body(void) {
    int faults = 0;
    for (int i = 0; i < 8; i++) {
        ngx_uint_t part = i & 1, empty = i >> 1 & 1, directio = i >> 2 & 1;
        ngx_http_request_t outer = {0}, r = {0};
        ngx_open_file_info_t of = {0};
        ngx_file_t file = {0};
        ngx_buf_t b = {0};
        r.main = part ? &outer : &r;
        of.fd = 5;
        of.size = empty ? 0 : 1000;
        of.is_directio = directio;
        b.file = &file;
        autocompress_file_body(&r, &of, &b);
        int wrong = b.file_pos != 0 || b.file_last != of.size || b.in_file == empty;
        wrong += b.last_buf == part || !b.last_in_chain;
        /* Without this, nginx takes the empty buffer of a part for a mistake. */
        wrong += b.sync != (part && empty);
        wrong += file.fd != 5 || file.directio != directio;
        if (wrong) {
            printf("file as the body, case %d: %d faults\n", i, wrong);
            faults += wrong;
        }
    }
    return faults;
}

#endif

static ngx_http_request_t request;

#ifndef REQUEST_EVENT_FIXTURE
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

#endif

/*
 * A pause, with the write event in one state. Only the module's own event may be posted: nginx
 * must not take a socket for ready, or a wait of limit_rate for over. Returns the number of faults.
 */
static int check_pause_event(ngx_uint_t ready, ngx_uint_t delayed) {
    static ngx_event_t event, own;
    static ngx_connection_t connection;
    int faults = 0;
    ngx_memzero(&event, sizeof(event));
    ngx_memzero(&own, sizeof(own));
    ngx_memzero(&connection, sizeof(connection));
    ngx_queue_init(&ngx_posted_next_events);
    event.ready = ready;
    event.delayed = delayed;
    connection.write = &event;
    connection.data = &request;
    request.connection = &connection;
    faults += autocompress_posted(&own) != 0;
    /* The second one while the event is still to come. */
    for (int i = 0; i < 2; i++) {
        faults += autocompress_pause(&request, 1, &own) != 1;
        faults += autocompress_posted(&own) != 1;
    }
    faults += connection.buffered != NGX_HTTP_GZIP_BUFFERED;
    faults += ngx_queue_head(&ngx_posted_next_events) != &own.queue;
    faults += ngx_queue_last(&ngx_posted_next_events) != &own.queue;
    faults += event.posted || event.ready != ready || event.delayed != delayed;
    request.connection = NULL;
    return faults;
}

/* Returns the number of faults. */
static int check_pause(void) {
    /* Also for a client that cannot take more now, and while limit_rate holds it back. */
    int faults = check_pause_event(1, 0) + check_pause_event(0, 0) + check_pause_event(1, 1);

    /* With "gzip_no_buffer", not as long as nginx's event pipe passes the body on. */
    static ngx_event_pipe_t pipe;
    static ngx_http_upstream_t upstream;
    static ngx_event_t event, own;
    static ngx_connection_t connection;
    ngx_queue_init(&ngx_posted_next_events);
    connection.write = &event;
    connection.data = &request;
    request.connection = &connection;
    request.upstream = &upstream;
    faults += autocompress_pause(&request, 1, &own) != 1;
    upstream.pipe = &pipe;
    faults += autocompress_pause(&request, 0, &own) != 1;
    faults += own.posted != 1;
    own.posted = 0;
    ngx_queue_init(&ngx_posted_next_events);
    connection.buffered = 0;
    faults += autocompress_pause(&request, 1, &own) != 0;
    faults += connection.buffered != 0 || own.posted != 0;
    pipe.downstream_done = 1;
    faults += autocompress_pause(&request, 1, &own) != 1 || own.posted != 1;
    request.upstream = NULL;
    request.connection = NULL;
    if (faults) {
        printf("pause: %d faults\n", faults);
    }
    return faults;
}

/* A send failure can set only the write event's error flag, as in HTTP/3. */
static int check_client_gone(void) {
    ngx_event_t write = {0};
    ngx_connection_t connection = {.write = &write};
    int faults = autocompress_client_gone(&connection) != 0;
    connection.error = 1;
    faults += autocompress_client_gone(&connection) != 1;
    connection.error = 0;
    connection.timedout = 1;
    faults += autocompress_client_gone(&connection) != 1;
    connection.timedout = 0;
    write.error = 1;
    faults += autocompress_client_gone(&connection) != 1;
    if (faults) {
        printf("client with a write error: %d faults\n", faults);
    }
    return faults;
}

static ngx_int_t filters_answer;
static int filter_calls;

static ngx_int_t pipe_filter(void *data, ngx_chain_t *chain) {
    filter_calls += data == &request && chain == NULL;
    return filters_answer;
}

/* After a pause the filters are called for a pipe that still runs, and nginx always goes on.
 * Returns the number of faults. */
static int check_resume(void) {
    static ngx_event_t event, after;
    static ngx_connection_t connection;
    static ngx_http_upstream_t upstream;
    static ngx_event_pipe_t pipe;
    static ngx_http_cleanup_pt cleanup;
    int faults = 0;
    connection.write = &event;
    connection.data = &request;
    upstream.pipe = &pipe;
    pipe.output_ctx = &request;
    enum { NO_UPSTREAM, RUNS, FAILS, DONE, FAILED, UNBUFFERED, ENDED, DELAYED, POSTED, STATES };
    for (int state = 0; state < STATES; state++) {
        ngx_queue_init(&ngx_posted_events);
        event.posted = 0;
        /* limit_rate has a timer for the event then. */
        event.delayed = state == DELAYED;
        request.upstream = state == NO_UPSTREAM ? NULL : &upstream;
        upstream.cleanup = state == ENDED ? NULL : &cleanup;
        pipe.output_filter = state == UNBUFFERED ? NULL : pipe_filter;
        pipe.downstream_done = state == DONE;
        pipe.downstream_error = state == FAILED;
        filters_answer = state == FAILS ? NGX_ERROR : NGX_AGAIN;
        filter_calls = 0;
        if (state == POSTED) {
            /* The write filter has already queued the connection before someone else. */
            ngx_post_event((&event), &ngx_posted_events);
            ngx_post_event((&after), &ngx_posted_events);
        }
        autocompress_resume(&connection);
        int wrong = filter_calls
                    != (state == RUNS || state == FAILS || state == DELAYED || state == POSTED);
        wrong += pipe.downstream_error != (state == FAILS || state == FAILED);
        if (state == DELAYED) {
            wrong += !ngx_queue_empty(&ngx_posted_events) || event.posted;
        } else {
            wrong += ngx_queue_head(&ngx_posted_events) != &event.queue || !event.posted;
        }
        if (state == POSTED) {
            wrong += ngx_queue_next(&event.queue) != &after.queue;
            wrong += ngx_queue_last(&ngx_posted_events) != &after.queue;
        }
        if (wrong) {
            printf("resume in state %d: %d faults\n", state, wrong);
        }
        faults += wrong;
    }
    request.upstream = NULL;
    return faults;
}

int main(void) {
#ifdef REQUEST_EVENT_FIXTURE
    return (check_pause() + check_resume() + check_client_gone()) != 0;
#else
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
    faults += check_resume();
    faults += check_client_gone();
    faults += check_headers_probe(0);
    faults += check_headers_probe(1);
    faults += check_probe_failures();
    faults += check_growing_probe();
    faults += check_unset_bypasses();
    faults += check_upstream_ended();
    faults += check_file_body();
    faults += check_from_upstream();

#if (NGX_HTTP_DEGRADATION)
    answer = NGX_OK;
    is_degraded = 1;
    faults += check(&br, 0, 0, 1);
    core.gzip_disable_degradation = 1;
    faults += check(&br, 0, 0, 0);
#endif

    printf("%d faults, %d calls\n", faults, (int)calls);
    return faults != 0;
#endif
}

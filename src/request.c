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

/* Whether a location that is compared last is a regular expression, and not nginx's
 * "location $variable". Not every nginx has the second, and Angie has only the first. */
ngx_uint_t autocompress_regex_location(const ngx_http_core_loc_conf_t *conf) {
#ifdef ANGIE_VERSION
    (void)conf;
    return 1;
#elif (NGX_PCRE)
    return conf->regex != NULL;
#else
    (void)conf;
    return 0;
#endif
}

/* Optional per-cycle handshake. Read the producer into a stack value so an
 * early indexed variable read, a reload or an absent module needs no state. */
static ngx_int_t cache_turbo_variable(ngx_http_request_t *r, const ngx_str_t name,
                                     ngx_http_variable_value_t *value) {
    ngx_http_core_main_conf_t *cmcf = ngx_http_get_module_main_conf(r, ngx_http_core_module);
    ngx_uint_t key = ngx_hash_key(name.data, name.len);
    const ngx_http_variable_t *var =
        ngx_hash_find(&cmcf->variables_hash, key, name.data, name.len);
    if (var == NULL) {
        return NGX_DECLINED;
    }

    if (var->get_handler == NULL || var->get_handler(r, value, var->data) != NGX_OK) {
        return NGX_ERROR;
    }
    return value->len == 0 ? NGX_DECLINED : NGX_OK;
}

ngx_int_t autocompress_cache_turbo_policy(ngx_http_request_t *r) {
    static const ngx_str_t name = ngx_string("cache_turbo_compression");
    ngx_http_variable_value_t value = ngx_http_variable_null_value;
    ngx_int_t rc = cache_turbo_variable(r, name, &value);
    if (rc != NGX_OK) {
        return rc;
    }
    return value.len == 1 && value.data[0] == '1' ? NGX_OK : NGX_ERROR;
}

ngx_int_t autocompress_cache_turbo_page(ngx_http_request_t *r, off_t *length,
                                      ngx_str_t *content_type) {
    static const ngx_str_t name = ngx_string("cache_turbo_compression_page");
    ngx_http_variable_value_t value = ngx_http_variable_null_value;
    ngx_int_t rc = cache_turbo_variable(r, name, &value);
    if (rc != NGX_OK) {
        return rc;
    }

    u_char *end = value.data + value.len;
    u_char *space = ngx_strlchr(value.data, end, ' ');
    if (space == NULL || space + 1 == end) {
        return NGX_ERROR;
    }
    *length = ngx_atoof(value.data, space - value.data);
    if (*length == NGX_ERROR) {
        return NGX_ERROR;
    }
    content_type->data = space + 1;
    content_type->len = end - content_type->data;
    return NGX_OK;
}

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

/*
 * Whether the connection that the request came over has TLS. The member is there under the
 * same condition as in ngx_connection.h.
 */
ngx_uint_t autocompress_tls(ngx_http_request_t *r) {
#if (NGX_SSL || NGX_COMPAT)
    return r->connection->ssl != NULL;
#else
    (void)r;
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

static void *copy_array(ngx_pool_t *pool, const void *input, size_t count, size_t width) {
    if (input == NULL || count > SIZE_MAX / width) {
        return NULL;
    }

    size_t bytes = count * width;
    void *copy = ngx_palloc(pool, bytes);
    if (copy != NULL) {
        ngx_memcpy(copy, input, bytes);
    }
    return copy;
}

typedef struct {
    ngx_http_variable_value_t *variables;
#if (NGX_PCRE)
    int *captures;
    ngx_uint_t ncaptures;
    u_char *captures_data;
    unsigned realloc_captures;
#endif
} autocompress_bypass_state_t;

static autocompress_bypass_state_t bypass_state(ngx_http_request_t *r) {
    autocompress_bypass_state_t state;
    state.variables = r->variables;
#if (NGX_PCRE)
    state.captures = r->captures;
    state.ncaptures = r->ncaptures;
    state.captures_data = r->captures_data;
    state.realloc_captures = r->realloc_captures;
#endif
    return state;
}

static void set_bypass_state(ngx_http_request_t *r, const autocompress_bypass_state_t *state) {
    r->variables = state->variables;
#if (NGX_PCRE)
    r->captures = state->captures;
    r->ncaptures = state->ncaptures;
    r->captures_data = state->captures_data;
    r->realloc_captures = state->realloc_captures;
#endif
}

/* Save values before the headers filter can cache variables that describe the 304. */
void *autocompress_save_bypass_state(ngx_http_request_t *r) {
    ngx_http_core_main_conf_t *core = ngx_http_get_module_main_conf(r, ngx_http_core_module);
    autocompress_bypass_state_t *saved = ngx_palloc(r->pool, sizeof(*saved));
    if (saved == NULL) {
        return NULL;
    }

    *saved = bypass_state(r);
    if (core->variables.nelts != 0) {
        saved->variables = copy_array(r->pool, r->variables, core->variables.nelts,
            sizeof(*r->variables));
        if (saved->variables == NULL) {
            return NULL;
        }
    }

#if (NGX_PCRE)
    if (r->captures != NULL) {
        saved->captures = copy_array(r->pool, r->captures, core->ncaptures, sizeof(*r->captures));
        if (saved->captures == NULL) {
            return NULL;
        }
    }
#endif
    return saved;
}

/* Probe with the saved cache and restore the actual response's variables and captures. */
ngx_int_t autocompress_probe_bypasses(ngx_http_request_t *r, ngx_array_t *const *lists,
    size_t count, const void *saved) {
    if (saved == NULL) {
        return NGX_ERROR;
    }
    autocompress_bypass_state_t actual = bypass_state(r);
    set_bypass_state(r, saved);
    ngx_int_t result = NGX_OK;
    for (size_t i = 0; i < count; i++) {
        if (lists[i] == NULL || lists[i] == NGX_CONF_UNSET_PTR) {
            continue;
        }
        result = ngx_http_test_predicates(r, lists[i]);
        if (result != NGX_OK) {
            break;
        }
    }

    set_bypass_state(r, &actual);
    return result;
}

/* Find a native header's copy in the flat probe list. Some modules set a
 * dedicated field without also putting the header in the list. */
static ngx_table_elt_t *probe_header_copy(ngx_pool_t *pool, const ngx_list_t *source,
    ngx_table_elt_t *copies, const ngx_table_elt_t *header) {
    ngx_table_elt_t *entry = copies;
    for (const ngx_list_part_t *part = &source->part; part != NULL; part = part->next) {
        const ngx_table_elt_t *entries = part->elts;
        for (ngx_uint_t i = 0; i < part->nelts; i++) {
            if (&entries[i] == header) {
                return &entry[i];
            }
        }
        entry += part->nelts;
    }
    return copy_array(pool, header, 1, sizeof(*header));
}

static ngx_int_t probe_header_chain(ngx_pool_t *pool, const ngx_list_t *source,
    ngx_table_elt_t *copies, ngx_table_elt_t **link, const ngx_table_elt_t *header) {
    for (; header != NULL; header = header->next) {
        *link = probe_header_copy(pool, source, copies, header);
        if (*link == NULL) {
            return NGX_ERROR;
        }
        link = &(*link)->next;
    }
    *link = NULL;
    return NGX_OK;
}

/* The headers filter can overwrite existing fields and add new list members.
 * Copy its writable headers, including the Cache-Control and Link chains. */
static ngx_int_t prepare_probe_headers(ngx_http_request_t *r,
    const ngx_http_headers_out_t *actual) {
    size_t count = 0;
    for (const ngx_list_part_t *part = &actual->headers.part; part != NULL; part = part->next) {
        if (part->nelts >= SIZE_MAX / sizeof(ngx_table_elt_t) - count) {
            return NGX_ERROR;
        }
        count += part->nelts;
    }
    if (ngx_list_init(&r->headers_out.headers, r->pool, count + 1,
                      sizeof(ngx_table_elt_t)) != NGX_OK) {
        return NGX_ERROR;
    }

    ngx_table_elt_t *copies = r->headers_out.headers.part.elts;
    ngx_table_elt_t *entry = copies;
    for (const ngx_list_part_t *part = &actual->headers.part; part != NULL; part = part->next) {
        ngx_memcpy(entry, part->elts, part->nelts * sizeof(*entry));
        entry += part->nelts;
    }
    r->headers_out.headers.part.nelts = count;

    if (probe_header_chain(r->pool, &actual->headers, copies, &r->headers_out.cache_control,
                           actual->cache_control) != NGX_OK ||
        probe_header_chain(r->pool, &actual->headers, copies, &r->headers_out.link,
                           actual->link) != NGX_OK) {
        return NGX_ERROR;
    }

    ngx_table_elt_t **single[] = {
        &r->headers_out.expires, &r->headers_out.last_modified, &r->headers_out.etag,
    };
    for (size_t i = 0; i < sizeof(single) / sizeof(*single); i++) {
        if (*single[i] != NULL) {
            *single[i] = probe_header_copy(r->pool, &actual->headers, copies, *single[i]);
            if (*single[i] == NULL) {
                return NGX_ERROR;
            }
        }
    }
    return NGX_OK;
}

/* Replay just nginx's headers filter for the 200. Its terminating filter does
 * not send anything. Even allocation failures restore the mutable state.
 * It runs on the saved bypass state, if there is one, and leaves there what a 200's
 * bypass would see: add_header can evaluate a map that sets captures or variables. */
ngx_int_t autocompress_probe_headers(ngx_http_request_t *r,
    ngx_http_output_header_filter_pt filter, ngx_uint_t (*inspect)(ngx_http_request_t *),
    ngx_uint_t *policy, void *saved) {
    if (filter == NULL) {
        return NGX_ERROR;
    }
    autocompress_bypass_state_t *isolated = saved ? saved : autocompress_save_bypass_state(r);
    if (isolated == NULL) {
        return NGX_ERROR;
    }
    autocompress_bypass_state_t variables = bypass_state(r);
    ngx_http_headers_out_t actual = r->headers_out;
    unsigned expect_trailers = r->expect_trailers;
    set_bypass_state(r, isolated);
    ngx_int_t result = prepare_probe_headers(r, &actual);
    if (result == NGX_OK) {
        result = filter(r);
        if (result == NGX_OK) {
            *policy = inspect(r);
            *isolated = bypass_state(r);
        }
    }
    r->headers_out = actual;
    r->expect_trailers = expect_trailers;
    set_bypass_state(r, &variables);
    return result;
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

/* What a response needs that is unpacked: the filters after gunzip's place get another body. */
void autocompress_mark_decompressed(ngx_http_request_t *r) {
    r->filter_need_in_memory = 1;
    ngx_http_clear_content_length(r);
    ngx_http_clear_accept_ranges(r);
    ngx_http_weak_etag(r);
}

/* Whether the filter that unpacks still holds a part of the body. nginx then calls the filters
 * again. Without it nginx would end a subrequest as soon as its whole input is read, while a
 * slow client still has to take output that has no buffer yet: what c->buffered says counts
 * for the main request only. The bit is free in r->buffered: only image_filter has the same
 * one, on the connection. */
void autocompress_hold_unpacked(ngx_http_request_t *r, ngx_uint_t holds) {
    static const unsigned bit = 0x08;
    if (holds) {
        r->buffered |= bit;
    } else {
        r->buffered &= ~bit;
    }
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

/* The event of a response that has a compressor or a decoder: a timer, and a posted event. */
void autocompress_event(ngx_event_t *ev, ngx_connection_t *c, ngx_event_handler_pt handler) {
    ngx_memzero(ev, sizeof(ngx_event_t));
    /* nginx's debug log takes the number of the connection from there. */
    ev->data = c;
    ev->log = c->log;
    ev->handler = handler;
    /* A worker that shuts down does not wait for the timer. */
    ev->cancelable = 1;
}

/*
 * Looks at the client again in a second. nginx does not tell a filter that the client has gone:
 * it stops calling the filters then. It still reads the response of an upstream to its end if
 * that is for the cache, or for proxy_store, and that can take as long as the upstream likes.
 */
void autocompress_watch(ngx_event_t *ev) {
    if (!ev->timer_set) {
        ngx_add_timer(ev, 1000);
    }
}

/* Forgets the timer, and what was posted. */
void autocompress_unwatch(ngx_event_t *ev) {
    if (ev->timer_set) {
        ngx_del_timer(ev);
    }
    if (ev->posted) {
        ngx_delete_posted_event(ev);
    }
}

/* Whether the handler runs for the timer, not for the posted event. */
ngx_uint_t autocompress_expired(ngx_event_t *ev) {
    ngx_uint_t expired = ev->timedout;
    ev->timedout = 0;
    return expired;
}

/* Whether nothing more can go to the client. A client of HTTP/3 that wants no more of a response
 * shows only in the write event, and one that takes nothing for send_timeout only in timedout. */
ngx_uint_t autocompress_client_gone(const ngx_connection_t *c) {
    return c->error || c->timedout || c->write->error;
}

/* Whether the response came from an upstream, so that its parts can be far apart. */
ngx_uint_t autocompress_has_upstream(const ngx_http_request_t *r) { return r->upstream != NULL; }

/* The pipe that reads the response of a buffered upstream, until it has passed on all of it. */
static ngx_event_pipe_t *running_pipe(const ngx_http_request_t *r) {
    ngx_http_upstream_t *u = r->upstream;
    /* Without buffering there is a pipe too, but not its output filter. nginx clears "cleanup"
     * when it is done with the upstream. */
    if (u == NULL || u->pipe == NULL || u->pipe->output_filter == NULL || u->cleanup == NULL
        || u->pipe->downstream_done || u->pipe->downstream_error)
    {
        return NULL;
    }
    return u->pipe;
}

/*
 * Lets the other connections of the worker go first. The response goes on in the next round
 * of the event loop, with the write event of its connection, which nginx's own write filter
 * uses in the same way. nginx deletes the event when it closes the connection. That event also
 * marks a socket as ready that is full, and the next write finds out: without it, a response
 * to a slow client would keep its compressor until the client has read enough. If limit_rate
 * holds the response back, there is a timer for the event already.
 *
 * nginx's event pipe calls the filters on such an event only if there is more to pass on, or
 * if the filters hold enough of its memory. What has been in a temporary file, as all of a
 * response for the cache, does not count. If the upstream waits, the rest would wait with it.
 * So while there is a pipe the response goes on with an event of its own: see
 * autocompress_resume(). "gzip_no_buffer" says that nothing must wait.
 *
 * Returns the event that the response goes on with, or NULL if it must go on now.
 */
ngx_event_t *autocompress_pause(ngx_http_request_t *r, ngx_uint_t no_buffer, ngx_event_t *own) {
    ngx_connection_t *c = r->connection;
    ngx_http_request_t *active = c->data;
    ngx_event_pipe_t *p = active->upstream ? active->upstream->pipe : NULL;
    ngx_event_t *next = c->write;
    if (no_buffer && p && !p->downstream_done) {
        return NULL;
    }
    if (running_pipe(active)) {
        next = own;
        ngx_post_event(own, &ngx_posted_next_events);
    }
    if (!c->write->delayed) {
        ngx_post_event(c->write, &ngx_posted_next_events);
    }
    /* A flush before the rest has cleared it. */
    c->buffered |= NGX_HTTP_GZIP_BUFFERED;
    return next;
}

/* Whether that event is still to come. */
ngx_uint_t autocompress_posted(const ngx_event_t *ev) { return ev->posted; }

/*
 * Calls the filters for the rest of a response that paused, as its pipe does when they hold
 * enough. After an error the filters fail again, and so the pipe learns of it with the next part
 * of the response; what it saves for the cache does not go through them.
 */
void autocompress_resume(ngx_connection_t *c) {
    ngx_http_request_t *r = c->data;
    ngx_event_pipe_t *p = running_pipe(r);
    if (p) {
        (void)p->output_filter(p->output_ctx, NULL);
        /* A filter such as SSI can have started another request. */
        ngx_http_run_posted_requests(c);
    } else {
        /* The upstream has ended since, and nginx sends the rest itself. */
        ngx_post_event(c->write, &ngx_posted_events);
    }
}

#if (NGX_HTTP_V2)
/*
 * Runs when nginx frees the request of a stream, right after it has queued the reset. The stream
 * still counts in "processing". If it is the last one, or nginx is in one of its handlers for the
 * whole connection ("blocked"), nginx sends the queue itself.
 *
 * Otherwise the write event of the connection sends it, in this round of the event loop. nginx
 * deletes that event when it closes the connection, and changes its handler before that if the
 * connection must not send any more. The handler finds out if the socket is full.
 */
static void send_queue(void *data) {
    const ngx_http_v2_connection_t *h2c = data;
    if (h2c->processing > 1 && !h2c->blocked) {
        ngx_post_event(h2c->connection->write, &ngx_posted_events);
    }
}
#endif

/*
 * This module has given up the response. Over HTTP/2, nginx then puts a reset of the stream in the
 * queue of the connection, but sends nothing while other streams are open: until one of them sends,
 * or the client does, the client waits for the rest of the response. So the queue is sent as soon
 * as the reset is in it. That can be long after this call, because nginx may read the rest of the
 * response for its cache first. HTTP/1 has no such queue, and QUIC sends its own.
 */
void autocompress_send_reset(ngx_http_request_t *r) {
#if (NGX_HTTP_V2)
    if (r->stream != NULL) {
        ngx_pool_cleanup_t *entry = ngx_pool_cleanup_add(r->pool, 0);
        if (entry != NULL) {
            entry->handler = send_queue;
            entry->data = r->stream->connection;
        }
    }
#else
    (void)r;
#endif
}

/* Whether both are the same piece of memory, not only the same text. */
static ngx_uint_t same_memory(const ngx_str_t *a, const ngx_str_t *b) {
    return a->data == b->data && a->len == b->len;
}

/*
 * Whether the upstream of the request has sent this header, now or when nginx cached the
 * response. nginx copies the header lines, not the name and the value that they point to. The
 * value alone proves nothing: another module can use that of any header for its own.
 */
ngx_uint_t autocompress_from_upstream(ngx_http_request_t *r, const ngx_table_elt_t *header) {
    if (r->upstream == NULL) {
        return 0;
    }
    const ngx_list_part_t *part = &r->upstream->headers_in.headers.part;
    for (; part != NULL; part = part->next) {
        const ngx_table_elt_t *headers = part->elts;
        for (ngx_uint_t i = 0; i < part->nelts; i++) {
            if (same_memory(&headers[i].key, &header->key) &&
                same_memory(&headers[i].value, &header->value)) {
                return 1;
            }
        }
    }
    return 0;
}

/* Puts a filter before those for the headers of a 103, and returns the next one. nginx has
 * them since 1.29.0. */
ngx_http_output_header_filter_pt autocompress_install_early_hints(
    ngx_http_output_header_filter_pt filter) {
#if (nginx_version >= 1029000)
    ngx_http_output_header_filter_pt next = ngx_http_top_early_hints_filter;
    ngx_http_top_early_hints_filter = filter;
    return next;
#else
    (void)filter;
    return NULL;
#endif
}

/*
 * Test-only filter that changes the response headers with one name:
 *
 *     replaced_value X-Name value;
 *     shortened_value X-Name value;
 *     removed_value X-Name value;
 *     shortened_name X-Name-Old X-Name;
 *     length_line;
 *
 * The first puts in another value. The second only cuts off what follows that value in a
 * header that begins with it, so what is left is still in the memory of the upstream's
 * header. The third takes out the headers with that value, in nginx's way: with hash 0.
 * The fourth cuts off the end of the name in the same way as the second does with a value.
 *
 * The last gives the response a header line for its length, as the perl module and Lua do when
 * a script sets Content-Length. nginx then sends this line, and not the number that it knows.
 *
 * The others change the header line in place, so what they leave alone is still what came from
 * the upstream. As an HTTP_AUX_FILTER it sees the headers before AutoCompress does.
 */
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

enum { REPLACE, SHORTEN, REMOVE, SHORTEN_NAME, LENGTH_LINE };

typedef struct {
    ngx_keyval_t header;
    ngx_uint_t change;
} replaced_value_loc_conf_t;

extern ngx_module_t ngx_http_replaced_value_filter_module;

static ngx_http_output_header_filter_pt next_header_filter;

static void replaced_value_change(ngx_table_elt_t *header, const replaced_value_loc_conf_t *conf) {
    const ngx_str_t *value = &conf->header.value;

    if (conf->change == REPLACE) {
        header->value = *value;
    } else if (conf->change == SHORTEN_NAME) {
        header->key.len = ngx_min(header->key.len, value->len);
    } else if (header->value.len >= value->len
               && ngx_strncmp(header->value.data, value->data, value->len) == 0) {
        if (conf->change == SHORTEN) {
            header->value.len = value->len;
        } else if (header->value.len == value->len) {
            header->hash = 0;
        }
    }
}

static ngx_int_t replaced_value_add_length(ngx_http_request_t *r) {
    if (r->headers_out.content_length_n < 0) {
        return NGX_OK;
    }
    ngx_table_elt_t *line = ngx_list_push(&r->headers_out.headers);
    u_char *text = ngx_pnalloc(r->pool, NGX_OFF_T_LEN);
    if (line == NULL) {
        return NGX_ERROR;
    }
    ngx_memzero(line, sizeof(*line));
    if (text == NULL) {
        return NGX_ERROR;
    }
    line->hash = 1;
    ngx_str_set(&line->key, "Content-Length");
    line->value.data = text;
    line->value.len = ngx_sprintf(text, "%O", r->headers_out.content_length_n) - text;
    r->headers_out.content_length = line;
    return NGX_OK;
}

static ngx_int_t replaced_value_header_filter(ngx_http_request_t *r) {
    const replaced_value_loc_conf_t *conf =
        ngx_http_get_module_loc_conf(r, ngx_http_replaced_value_filter_module);
    const ngx_str_t *name = &conf->header.key;
    ngx_list_part_t *part = name->len ? &r->headers_out.headers.part : NULL;

    if (conf->change == LENGTH_LINE && replaced_value_add_length(r) != NGX_OK) {
        return NGX_ERROR;
    }
    for (; part != NULL; part = part->next) {
        ngx_table_elt_t *headers = part->elts;
        for (ngx_uint_t i = 0; i < part->nelts; i++) {
            if (headers[i].key.len == name->len
                && ngx_strncasecmp(headers[i].key.data, name->data, name->len) == 0) {
                replaced_value_change(&headers[i], conf);
            }
        }
    }
    return next_header_filter(r);
}

static ngx_int_t replaced_value_init(ngx_conf_t *cf) {
    (void)cf;
    next_header_filter = ngx_http_top_header_filter;
    ngx_http_top_header_filter = replaced_value_header_filter;
    return NGX_OK;
}

static void *replaced_value_create_loc_conf(ngx_conf_t *cf) {
    return ngx_pcalloc(cf->pool, sizeof(replaced_value_loc_conf_t));
}

static char *replaced_value_set(ngx_conf_t *cf, ngx_command_t *cmd, void *conf) {
    replaced_value_loc_conf_t *own = conf;
    const ngx_str_t *args = cf->args->elts;
    own->change = cmd->offset;
    if (cf->args->nelts == 3) {
        own->header.key = args[1];
        own->header.value = args[2];
    }
    return NGX_CONF_OK;
}

static ngx_command_t replaced_value_commands[] = {
    { ngx_string("replaced_value"), NGX_HTTP_LOC_CONF|NGX_CONF_TAKE2,
      replaced_value_set, NGX_HTTP_LOC_CONF_OFFSET, REPLACE, NULL },
    { ngx_string("shortened_value"), NGX_HTTP_LOC_CONF|NGX_CONF_TAKE2,
      replaced_value_set, NGX_HTTP_LOC_CONF_OFFSET, SHORTEN, NULL },
    { ngx_string("removed_value"), NGX_HTTP_LOC_CONF|NGX_CONF_TAKE2,
      replaced_value_set, NGX_HTTP_LOC_CONF_OFFSET, REMOVE, NULL },
    { ngx_string("shortened_name"), NGX_HTTP_LOC_CONF|NGX_CONF_TAKE2,
      replaced_value_set, NGX_HTTP_LOC_CONF_OFFSET, SHORTEN_NAME, NULL },
    { ngx_string("length_line"), NGX_HTTP_LOC_CONF|NGX_CONF_NOARGS,
      replaced_value_set, NGX_HTTP_LOC_CONF_OFFSET, LENGTH_LINE, NULL },
    ngx_null_command
};

static ngx_http_module_t replaced_value_context = {
    NULL, replaced_value_init, NULL, NULL, NULL, NULL, replaced_value_create_loc_conf, NULL
};

ngx_module_t ngx_http_replaced_value_filter_module = {
    NGX_MODULE_V1, &replaced_value_context, replaced_value_commands, NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL, NGX_MODULE_V1_PADDING
};

/*
 * Test-only filter that puts another value into the response headers with one name:
 *
 *     replaced_value X-Name value;
 *
 * It changes the header line in place, so the line keeps the name that came from the
 * upstream. As an HTTP_AUX_FILTER it sees the headers before AutoCompress does.
 */
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

typedef struct {
    ngx_keyval_t header;
} replaced_value_loc_conf_t;

extern ngx_module_t ngx_http_replaced_value_filter_module;

static ngx_http_output_header_filter_pt next_header_filter;

static ngx_int_t replaced_value_header_filter(ngx_http_request_t *r) {
    const replaced_value_loc_conf_t *conf =
        ngx_http_get_module_loc_conf(r, ngx_http_replaced_value_filter_module);
    const ngx_str_t *name = &conf->header.key;
    ngx_list_part_t *part = name->len ? &r->headers_out.headers.part : NULL;

    for (; part != NULL; part = part->next) {
        ngx_table_elt_t *headers = part->elts;
        for (ngx_uint_t i = 0; i < part->nelts; i++) {
            if (headers[i].key.len == name->len
                && ngx_strncasecmp(headers[i].key.data, name->data, name->len) == 0) {
                headers[i].value = conf->header.value;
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
    (void)cmd;
    own->header.key = args[1];
    own->header.value = args[2];
    return NGX_CONF_OK;
}

static ngx_command_t replaced_value_commands[] = {
    { ngx_string("replaced_value"), NGX_HTTP_LOC_CONF|NGX_CONF_TAKE2,
      replaced_value_set, NGX_HTTP_LOC_CONF_OFFSET, 0, NULL },
    ngx_null_command
};

static ngx_http_module_t replaced_value_context = {
    NULL, replaced_value_init, NULL, NULL, NULL, NULL, replaced_value_create_loc_conf, NULL
};

ngx_module_t ngx_http_replaced_value_filter_module = {
    NGX_MODULE_V1, &replaced_value_context, replaced_value_commands, NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL, NGX_MODULE_V1_PADDING
};

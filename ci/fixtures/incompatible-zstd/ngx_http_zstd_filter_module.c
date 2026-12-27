/* Test-only recognized module with a valid, non-flag zstd directive. */
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

typedef struct {
    ngx_str_t value;
} fixture_loc_conf_t;

static void *fixture_create_loc_conf(ngx_conf_t *cf) {
    return ngx_pcalloc(cf->pool, sizeof(fixture_loc_conf_t));
}

static ngx_command_t fixture_commands[] = {
    { ngx_string("zstd"), NGX_HTTP_LOC_CONF|NGX_CONF_TAKE1,
      ngx_conf_set_str_slot, NGX_HTTP_LOC_CONF_OFFSET,
      offsetof(fixture_loc_conf_t, value), NULL },
    ngx_null_command
};

static ngx_http_module_t fixture_context = {
    NULL, NULL, NULL, NULL, NULL, NULL, fixture_create_loc_conf, NULL
};

ngx_module_t ngx_http_zstd_filter_module = {
    NGX_MODULE_V1, &fixture_context, fixture_commands, NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL, NGX_MODULE_V1_PADDING
};

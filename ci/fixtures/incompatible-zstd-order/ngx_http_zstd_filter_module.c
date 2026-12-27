/* Test-only descriptors for Zstd policy and module order checks. */
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

typedef struct {
    ngx_flag_t enable;
    ngx_str_t bypass_vary;
} fixture_loc_conf_t;

static void *fixture_create_loc_conf(ngx_conf_t *cf) {
    fixture_loc_conf_t *conf = ngx_pcalloc(cf->pool, sizeof(fixture_loc_conf_t));
    if (conf != NULL) {
        conf->enable = NGX_CONF_UNSET;
    }
    return conf;
}

/* These descriptors advertise unsupported policy slots. The setter never uses them. */
static char *fixture_noop(ngx_conf_t *cf, ngx_command_t *cmd, void *conf) {
    (void)cf;
    (void)cmd;
    (void)conf;
    return NGX_CONF_OK;
}

static ngx_command_t fixture_commands[] = {
    { ngx_string("zstd"), NGX_HTTP_LOC_CONF|NGX_CONF_FLAG,
      ngx_conf_set_flag_slot, NGX_HTTP_LOC_CONF_OFFSET,
      offsetof(fixture_loc_conf_t, enable), NULL },
    { ngx_string("zstd_min_length"), NGX_HTTP_LOC_CONF|NGX_CONF_NOARGS,
      fixture_noop, NGX_HTTP_LOC_CONF_OFFSET, 1, NULL },
    { ngx_string("zstd_bypass_vary"), NGX_HTTP_LOC_CONF|NGX_CONF_NOARGS,
      fixture_noop, NGX_HTTP_LOC_CONF_OFFSET,
      offsetof(fixture_loc_conf_t, bypass_vary), NULL },
    ngx_null_command
};

static ngx_http_module_t fixture_context = {
    NULL, NULL, NULL, NULL, NULL, NULL, fixture_create_loc_conf, NULL
};

ngx_module_t ngx_http_zstd_filter_module = {
    NGX_MODULE_V1, &fixture_context, fixture_commands, NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL, NGX_MODULE_V1_PADDING
};

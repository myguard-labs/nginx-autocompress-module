/*
 * Test only. Like pagespeed, it puts its own handler in front of nginx's for five gzip
 * directives: that one takes back what the module itself has set, and then calls nginx's.
 *
 * redirected_gzip_on turns gzip on without a "gzip" directive, as pagespeed can.
 * redirected_gzip_entry <directive> <change> makes a directive really different.
 */
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

typedef char *(*handler_pt)(ngx_conf_t *cf, ngx_command_t *cmd, void *conf);

extern ngx_module_t ngx_http_gzip_filter_module;

typedef struct {
    ngx_module_t *module;
    ngx_str_t name;
    ngx_command_t *command;
    handler_pt original;
} redirected_t;

static redirected_t redirected[] = {
    { &ngx_http_gzip_filter_module, ngx_string("gzip"), NULL, NULL },
    { &ngx_http_gzip_filter_module, ngx_string("gzip_types"), NULL, NULL },
    { &ngx_http_core_module, ngx_string("gzip_http_version"), NULL, NULL },
    { &ngx_http_core_module, ngx_string("gzip_vary"), NULL, NULL },
    { &ngx_http_core_module, ngx_string("gzip_proxied"), NULL, NULL },
};

#define REDIRECTED (sizeof(redirected) / sizeof(redirected[0]))

/* Where redirected_gzip_on stored its value in this configuration, until taken back. */
static ngx_flag_t *own_value;

static ngx_command_t *find(ngx_module_t *module, const char *name) {
    for (ngx_command_t *command = module->commands; command->name.len != 0; command++) {
        if (ngx_strcmp(command->name.data, name) == 0) {
            return command;
        }
    }
    return NULL;
}

static char *in_front(ngx_conf_t *cf, ngx_command_t *cmd, void *conf) {
    if (own_value != NULL) {
        *own_value = NGX_CONF_UNSET;
        own_value = NULL;
    }
    for (ngx_uint_t i = 0; i < REDIRECTED; i++) {
        if (redirected[i].command == cmd) {
            ngx_conf_log_error(NGX_LOG_NOTICE, cf, 0, "redirected \"%V\"", &cmd->name);
            return redirected[i].original(cf, cmd, conf);
        }
    }
    return "has no original handler";
}

static ngx_int_t redirect(ngx_conf_t *cf) {
    (void)cf;
    own_value = NULL;
    for (ngx_uint_t i = 0; i < REDIRECTED; i++) {
        ngx_command_t *command = find(redirected[i].module, (char *)redirected[i].name.data);
        if (command == NULL) {
            return NGX_ERROR;
        }
        /* The table is that of the process: a reload finds it redirected. */
        if (command->set != in_front) {
            redirected[i].command = command;
            redirected[i].original = command->set;
            command->set = in_front;
        }
    }
    return NGX_OK;
}

static char *turn_on(ngx_conf_t *cf, ngx_command_t *cmd, void *conf) {
    ngx_http_conf_ctx_t *ctx = cf->ctx;
    ngx_command_t *gzip = redirected[0].command;
    (void)cmd;
    (void)conf;
    own_value = (ngx_flag_t *)((char *)ctx->loc_conf[ngx_http_gzip_filter_module.ctx_index] +
                               gzip->offset);
    *own_value = 1;
    return NGX_CONF_OK;
}

static void *(*create_gzip_conf)(ngx_conf_t *cf);

/* Only what goes in the temporary pool fails, so nginx itself still gets its configurations. */
static void *no_temporary_memory(ngx_conf_t *cf) {
    return cf->pool == cf->temp_pool ? NULL : create_gzip_conf(cf);
}

static char *change_entry(ngx_conf_t *cf, ngx_command_t *cmd, void *conf) {
    static ngx_str_t gone = ngx_string("gone");
    static ngx_uint_t other_post;
    ngx_str_t *value = cf->args->elts;
    const char *change = (const char *)value[2].data;
    ngx_command_t *entry = find(&ngx_http_gzip_filter_module, (char *)value[1].data);
    (void)cmd;
    (void)conf;
    if (entry == NULL) {
        return "names no directive of the gzip module";
    }
    if (ngx_strcmp(change, "missing") == 0) {
        entry->name = gone;
    } else if (ngx_strcmp(change, "level") == 0) {
        entry->conf = NGX_HTTP_SRV_CONF_OFFSET;
    } else if (ngx_strcmp(change, "arguments") == 0) {
        entry->type = NGX_HTTP_MAIN_CONF | NGX_CONF_TAKE1;
    } else if (ngx_strcmp(change, "post") == 0) {
        entry->post = &other_post;
    } else if (ngx_strcmp(change, "handler") == 0) {
        entry->set = in_front;
    } else if (ngx_strcmp(change, "no-handler") == 0) {
        entry->set = NULL;
    } else if (ngx_strcmp(change, "no-memory") == 0) {
        ngx_http_module_t *gzip = ngx_http_gzip_filter_module.ctx;
        create_gzip_conf = gzip->create_loc_conf;
        gzip->create_loc_conf = no_temporary_memory;
    } else if (ngx_strcmp(change, "shared-offset") == 0) {
        /* A field with the same value when nothing is configured, but not of this type. */
        entry->offset = find(&ngx_http_gzip_filter_module,
                             entry->type & NGX_CONF_FLAG ? "gzip_min_length" : "gzip_buffers")
                            ->offset;
    } else if (ngx_strcmp(change, "other-offset") == 0) {
        /* The hash of types, a field without a directive. */
        entry->offset = find(&ngx_http_gzip_filter_module, "gzip_no_buffer")->offset +
                        sizeof(ngx_flag_t);
    } else {
        return "has an unknown change";
    }
    return NGX_CONF_OK;
}

static ngx_command_t commands[] = {
    { ngx_string("redirected_gzip_on"),
      NGX_HTTP_MAIN_CONF|NGX_HTTP_SRV_CONF|NGX_HTTP_LOC_CONF|NGX_CONF_NOARGS,
      turn_on, 0, 0, NULL },
    { ngx_string("redirected_gzip_entry"), NGX_HTTP_MAIN_CONF|NGX_CONF_TAKE2,
      change_entry, 0, 0, NULL },
    ngx_null_command
};

static ngx_http_module_t context = {
    redirect, NULL, NULL, NULL, NULL, NULL, NULL, NULL
};

ngx_module_t ngx_http_redirected_gzip_module = {
    NGX_MODULE_V1, &context, commands, NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL, NGX_MODULE_V1_PADDING
};

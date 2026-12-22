use std::{env, fs};

fn main() {
    println!("cargo::rerun-if-changed=src/request.c");
    let include = env::var_os("DEP_NGINX_INCLUDE").expect("nginx-sys exports its include paths");
    let include: Vec<_> = env::split_paths(&include).collect();

    // Not NGX_HTTP_GZIP: --with-compat defines that whatever modules are built.
    let config = include
        .iter()
        .find_map(|dir| fs::read_to_string(dir.join("ngx_auto_config.h")).ok())
        .expect("nginx is configured");
    assert!(
        !config.contains("--without-http_gzip_module"),
        "this module needs nginx with http_gzip: configure nginx without --without-http_gzip_module"
    );

    cc::Build::new()
        .file("src/request.c")
        .includes(include)
        .compile("zlibng_request");
}

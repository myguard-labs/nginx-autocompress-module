use std::env;

fn main() {
    println!("cargo::rerun-if-changed=src/request.c");
    let include = env::var_os("DEP_NGINX_INCLUDE").expect("nginx-sys exports its include paths");
    cc::Build::new()
        .file("src/request.c")
        .includes(env::split_paths(&include))
        .compile("zlibng_request");
}

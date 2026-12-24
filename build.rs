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
        .flags(defines())
        .compile("zlibng_request");
}

/// nginx's own -D and -U options, so that src/request.c sees the structures as nginx
/// has them. The pinned nginx-sys prints "cargo:metadata=cflags=" with one colon,
/// which gives DEP_NGINX_METADATA; a fixed one gives DEP_NGINX_CFLAGS.
fn defines() -> Vec<String> {
    let flags = env::var("DEP_NGINX_CFLAGS")
        .ok()
        .or_else(|| {
            let metadata = env::var("DEP_NGINX_METADATA").ok()?;
            metadata.strip_prefix("cflags=").map(String::from)
        })
        .expect("nginx-sys exports nginx's -D options");
    parse_defines(&flags)
}

/// Splits the text of nginx's options, as nginx-sys hands it over, into one option each.
pub fn parse_defines(flags: &str) -> Vec<String> {
    if flags.is_empty() {
        return Vec::new();
    }
    // nginx-sys joins them with spaces and no quoting, so a value with a space
    // arrives in pieces: refuse that instead of passing a part of it.
    flags
        .split(' ')
        .map(|flag| {
            assert!(
                (flag.starts_with("-D") || flag.starts_with("-U")) && !in_pieces(flag),
                "cannot pass nginx's option {flag:?} to src/request.c: \
                 a -D value in nginx's compiler options must not have spaces or an unmatched quote"
            );
            flag.to_owned()
        })
        .collect()
}

/// True when a C string or character constant is still open at the end of `flag`.
/// A backslash skips the next character, a quote opens only when none is open,
/// and only the same quote closes it.
fn in_pieces(flag: &str) -> bool {
    let mut open = None;
    let mut chars = flag.chars();
    while let Some(c) = chars.next() {
        match (open, c) {
            (_, '\\') => {
                chars.next();
            }
            (None, '"' | '\'') => open = Some(c),
            (Some(quote), c) if quote == c => open = None,
            _ => {}
        }
    }
    open.is_some()
}

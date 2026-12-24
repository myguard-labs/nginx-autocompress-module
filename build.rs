use std::ffi::OsStr;
use std::path::PathBuf;
use std::process::Command;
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

    let mut build = cc::Build::new();
    build
        .file("src/request.c")
        .includes(include)
        .flags(defines());
    build.compile("zlibng_request");
    // A module may have undefined symbols, so the linker accepts one without src/request.c
    // or zlib-ng, which nginx then cannot load.
    for symbol in ["zlibng_header_only", "zng_deflateInit2"] {
        println!("cargo::rustc-link-arg-cdylib={}", require(symbol));
    }

    let compiler = build.get_compiler();
    if compiler.is_like_gnu() && has_lto(compiler.args()) {
        // rustc cannot read an archive with LTO data only: the module would lack zlib-ng.
        assert!(
            compiler.args().iter().any(|a| a == "-ffat-lto-objects"),
            "CFLAGS has -flto without -ffat-lto-objects: add that option and run \"cargo clean\""
        );
        // Only GNU ld with GCC's plugin uses GCC's LTO data; lld takes the ordinary code.
        // Without that linker, or when it belongs to another GCC, take that code too.
        let option = ["-fuse-ld=bfd", "-fno-lto"].into_iter().find(|o| links(o));
        if let Some(option) = option {
            println!("cargo::rustc-link-arg-cdylib={option}");
        }
    }
}

/// The option that makes the link fail without this symbol: it defines another name for
/// it, which GNU ld and lld both refuse then. The module does not export that name.
fn require(symbol: &str) -> String {
    format!("-Wl,--defsym=required_{symbol}={symbol}")
}

/// True when the compiler's options turn link-time optimisation on; the last one counts.
pub fn has_lto<S: AsRef<OsStr>>(options: &[S]) -> bool {
    options
        .iter()
        .filter_map(|option| option.as_ref().to_str())
        .rfind(|option| *option == "-fno-lto" || *option == "-flto" || option.starts_with("-flto="))
        .is_some_and(|option| option != "-fno-lto")
}

/// Tries to link the object of src/request.c with this option, as rustc will.
fn links(option: &str) -> bool {
    let out = PathBuf::from(env::var_os("OUT_DIR").expect("cargo sets OUT_DIR"));
    Command::new(env::var_os("RUSTC_LINKER").unwrap_or_else(|| "cc".into()))
        .args(["-shared", option, "-Wl,--whole-archive"])
        .arg(out.join("libzlibng_request.a"))
        .args(["-Wl,--no-whole-archive", "-o"])
        .arg(out.join("linker-test.so"))
        .output()
        .is_ok_and(|output| output.status.success())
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

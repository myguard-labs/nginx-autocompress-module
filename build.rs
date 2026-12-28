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
    println!("cargo::rerun-if-env-changed=AUTOCOMPRESS_GCOV");
    if env::var_os("AUTOCOMPRESS_GCOV").as_deref() == Some(OsStr::new("1")) {
        assert!(
            build.get_compiler().is_like_gnu(),
            "coverage needs GCC and its gcov"
        );
        build.flags([
            "--coverage",
            "-fprofile-abs-path",
            "-fprofile-update=atomic",
        ]);
        println!("cargo::rustc-link-arg-cdylib=-lgcov");
    }
    build.compile("autocompress_request");
    // A module may have undefined symbols, so the linker accepts one without src/request.c
    // or a compressor, which nginx then cannot load.
    let mut symbols = vec!["autocompress_header_only", "zng_deflateInit2"];
    // Both bundled codecs get their defines through cc's environment flags.
    // nginx's defines belong to src/request.c and do not reach those builds.
    let codec_compiler = cc::Build::new().get_compiler();
    for (feature, symbol, define, why) in CODECS {
        if env::var_os(format!("CARGO_FEATURE_{feature}")).is_none() {
            continue;
        }
        symbols.push(symbol);
        if !defines_have(codec_compiler.args(), define) {
            let target = env::var("TARGET").expect("cargo sets it").replace('-', "_");
            panic!(
                "the C compiler's options lack -D{define}: without it {why}. Set \
                 CFLAGS_{target}=\"-DBROTLI_ENCODER_CLEANUP_ON_OOM -DZSTD_TRACE=0\", as \
                 .cargo/config.toml of this project does for the targets that it knows. Cargo \
                 reads that file only if it is started in the directory of the project or below"
            );
        }
    }
    for symbol in symbols {
        println!("cargo::rustc-link-arg-cdylib={}", require(symbol));
    }

    let compiler = build.get_compiler();
    if !has_lto(compiler.args()) {
        return;
    }
    let fat = compiler.args().iter().any(|a| a == "-ffat-lto-objects");
    if compiler.is_like_gnu() {
        // rustc cannot read an archive with LTO data only: the module would lack zlib-ng.
        assert!(
            fat,
            "CFLAGS has -flto without -ffat-lto-objects: add that option and run \"cargo clean\""
        );
        // Only GNU ld with GCC's plugin uses GCC's LTO data; lld takes the ordinary code.
        // Without that linker, or when it belongs to another GCC, take that code too.
        // Without a number of jobs GCC compiles one part after the other, and warns of that.
        // clang as the linker knows no number there.
        let jobs = format!("-flto={}", env::var("NUM_JOBS").expect("cargo sets it"));
        let choices: [&[&str]; 3] = [&["-fuse-ld=bfd", &jobs], &["-fuse-ld=bfd"], &["-fno-lto"]];
        if let Some(options) = choices.iter().find(|options| link(options).is_ok()) {
            for option in *options {
                println!("cargo::rustc-link-arg-cdylib={option}");
            }
        }
    } else if compiler.is_like_clang() {
        if env::var("CARGO_ENCODED_RUSTFLAGS").is_ok_and(|f| f.contains("linker-plugin-lto")) {
            // lld would take the ordinary code.
            assert!(
                !fat,
                "RUSTFLAGS=-Clinker-plugin-lto needs CC=clang CFLAGS=-flto, see the README"
            );
        }
        if let Err(error) = link(&[]) {
            panic!(
                "this Rust cannot link what clang makes with -flto. Take Rust 1.94 or later \
                 from rustup and a clang that is not newer than the LLVM in \"rustc -vV\". Or \
                 build without it: set CFLAGS= to nothing and leave -Clinker-plugin-lto out of \
                 RUSTFLAGS. Then run \"cargo clean\".\n{error}"
            );
        }
    }
}

/// For each cargo feature with a compressor: a function that the module needs from it, and the
/// define that its C code must have.
const CODECS: [(&str, &str, &str, &str); 2] = [
    (
        "BROTLI",
        "BrotliEncoderCompressStream",
        "BROTLI_ENCODER_CLEANUP_ON_OOM",
        "Brotli ends the nginx worker when memory runs out",
    ),
    (
        "ZSTD",
        "ZSTD_compressStream2",
        "ZSTD_TRACE=0",
        "libzstd calls functions of other libraries in nginx, if they have the names",
    ),
];

/// True when the compiler's options have this define, and none after it takes it away or
/// gives it another value. `-DNAME` and `-DNAME=1` are the same.
pub fn defines_have<S: AsRef<OsStr>>(options: &[S], define: &str) -> bool {
    fn parts(define: &str) -> (&str, &str) {
        define.split_once('=').unwrap_or((define, "1"))
    }
    let mut options = options.iter().filter_map(|option| option.as_ref().to_str());
    let mut defined = false;
    while let Some(option) = options.next() {
        let Some(kind @ ("-D" | "-U")) = option.get(..2) else {
            continue;
        };
        // The name can also be the next argument, as in `-D NAME`.
        let text = match option.get(2..) {
            Some("") | None => options.next().unwrap_or_default(),
            Some(text) => text,
        };
        if parts(text).0 == parts(define).0 {
            defined = kind == "-D" && parts(text) == parts(define);
        }
    }
    defined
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

/// Lets rustc link the object of src/request.c with these options, as it will link the
/// module. The error is what rustc printed.
fn link(options: &[&str]) -> Result<(), String> {
    let var = |name| env::var(name).expect("cargo sets it");
    let out = PathBuf::from(var("OUT_DIR"));
    let source = out.join("linker-test.rs");
    fs::write(&source, "").expect("OUT_DIR is writable");
    let mut rustc = Command::new(var("RUSTC"));
    if let Ok(linker) = env::var("RUSTC_LINKER") {
        rustc.arg(format!("-Clinker={linker}"));
    }
    let archive = out.join("libautocompress_request.a");
    let output = rustc
        .args(var("CARGO_ENCODED_RUSTFLAGS").split_terminator('\x1f'))
        .args(["--crate-type=cdylib", "--target", &var("TARGET")])
        .args(options.iter().map(|option| format!("-Clink-arg={option}")))
        .arg("-Clink-arg=-Wl,--whole-archive")
        .arg(format!("-Clink-arg={}", archive.display()))
        .args(["-Clink-arg=-Wl,--no-whole-archive", "-o"])
        .arg(out.join("linker-test.so"))
        .arg(source)
        .output()
        .map_err(|error| error.to_string())?;
    if output.status.success() {
        return Ok(());
    }
    Err(String::from_utf8_lossy(&output.stderr).into_owned())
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

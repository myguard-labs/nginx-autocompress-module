// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Unit tests of src/dictionaries.rs, and of what is prepared in src/codec/dictionary.rs.
//! ci/unit/src/dictionary.rs has those of the compressor.

use std::fs::{self, File, Permissions};
use std::os::unix::fs::{MetadataExt, PermissionsExt, chown, symlink};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::time::Duration;

use rustix::fs::{CWD, FileType, Mode, mknodat};
use rustix::process::geteuid;

use crate::codec::Wrapper;
use crate::codec::dictionary::Dictionary;
use crate::dictionaries::{Dictionaries, Loader, open_strictly};
use crate::{noise, text};

const HELLO_HASH: &str = "a591a6d40bf420404a011733cfb7b190d62c65bf0bcda32b57b277d9ad9f146e";

/// A user that owns nothing.
const STRANGER: u32 = 4321;

/// A new directory that only we can write in, which goes away with the test.
struct Directory(PathBuf);

impl Directory {
    fn new(test: &str) -> Self {
        let name = format!("autocompress-{test}-{}", std::process::id());
        let path = std::env::temp_dir().join(name);
        fs::create_dir(&path).expect("no directory");
        set_mode(&path, 0o755);
        Self(path)
    }

    fn file(&self, name: &str, bytes: &[u8]) -> PathBuf {
        let path = self.0.join(name);
        fs::write(&path, bytes).expect("not written");
        set_mode(&path, 0o644);
        path
    }
}

impl Drop for Directory {
    fn drop(&mut self) {
        _ = fs::remove_dir_all(&self.0);
    }
}

fn set_mode(path: &Path, mode: u32) {
    fs::set_permissions(path, Permissions::from_mode(mode)).expect("no permission");
}

/// Runs this as somebody without the rights of root, which is who we are already if we are not
/// root. In Linux each thread can be another user for the file system.
fn as_a_stranger(run: impl FnOnce() + Send) {
    unsafe extern "C" {
        safe fn setfsuid(user: u32) -> i32;
    }
    std::thread::scope(|scope| {
        scope.spawn(|| {
            if geteuid().is_root() {
                setfsuid(STRANGER);
            }
            run();
        });
    });
}

/// The error, which must have the file and this reason in it.
#[track_caller]
fn assert_refused<T>(result: Result<T, String>, path: &Path, reason: &str) {
    let error = result.err().expect("not refused");
    assert!(error.contains(path.to_str().unwrap()), "{error}");
    assert!(error.contains(reason), "{error:?} has no {reason:?}");
}

/// Fails if a kind of file is let through, if a FIFO makes nginx wait, or if the size is not
/// checked.
#[test]
fn only_a_file_of_the_right_size_is_a_dictionary() {
    let dir = Directory::new("kinds");
    let fifo = dir.0.join("fifo");
    mknodat(CWD, &fifo, FileType::Fifo, Mode::RUSR, 0).expect("no FIFO");
    let socket = dir.0.join("socket");
    let _listener = UnixListener::bind(&socket).expect("no socket");
    let large = dir.file("large", b"");
    File::options()
        .write(true)
        .open(&large)
        .and_then(|file| file.set_len((10 << 20) + 1))
        .expect("no large file");
    let link = dir.0.join("link");
    symlink("empty", &link).expect("no link");
    let cases = [
        (dir.file("empty", b""), "is empty"),
        (link, "is empty"),
        (large.clone(), "has 10485761 bytes, more than the 10485760 "),
        (dir.0.join("missing"), "cannot be opened: No such file"),
        (dir.0.clone(), "is not a regular file"),
        (fifo, "is not a regular file"),
        (socket, "is not a regular file"),
        ("/dev/zero".into(), "is not a regular file"),
        // This says that it has 4096 bytes, and has two.
        ("/sys/kernel/fscaps".into(), "changed while it was read"),
    ];
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || {
        for (path, reason) in cases {
            let results = [
                Loader::default().plain(&path).err(),
                Dictionaries::default()
                    .add(&mut Loader::default(), &path, None)
                    .err(),
            ];
            if sender.send((path, reason, results)).is_err() {
                return;
            }
        }
    });
    let mut count = 0;
    loop {
        match receiver.recv_timeout(Duration::from_secs(20)) {
            Ok((path, reason, results)) => {
                for error in results {
                    assert_refused(error.map_or(Ok(()), Err), &path, reason);
                }
                count += 1;
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
            Err(error) => panic!("it waits: {error}"),
        }
    }
    assert_eq!(count, 9);

    let file = File::options().write(true).open(&large).unwrap();
    file.set_len(10 << 20).unwrap();
    let dictionary = Loader::default().plain(&large).expect("10 MiB is refused");
    assert_eq!(dictionary.size(), 10 << 20);
    assert!(dictionary.exceeds_window());
    file.set_len(8 << 20).unwrap();
    assert!(!Loader::default().plain(&large).unwrap().exceeds_window());
}

/// Fails if the hash is of something else than the file, if one from the configuration is not
/// compared, or if a trusted one is compared all the same.
#[test]
fn a_hash_from_the_configuration_is_compared_or_trusted() {
    let dir = Directory::new("hash");
    let path = dir.file("hello", b"Hello World");
    let other = HELLO_HASH.replace('a', "b");
    let known = parse(HELLO_HASH);
    let add = |loader: &mut Loader, hash: Option<&str>| {
        let mut list = Dictionaries::default();
        list.add(loader, &path, hash.map(str::as_bytes))?;
        Ok::<_, String>(list)
    };

    let mut loader = Loader::default();
    let upper = HELLO_HASH.to_ascii_uppercase();
    for (count, hash) in [None, Some(HELLO_HASH), Some(&*upper)]
        .into_iter()
        .enumerate()
    {
        let list = add(&mut loader, hash).unwrap();
        assert_eq!(list.find(&known).unwrap().hash(), Some(&known[..]));
        assert_eq!(loader.hashed(), count + 1);
    }
    let error = add(&mut loader, Some(&other)).err();
    assert_refused(error.clone().map_or(Ok(()), Err), &path, HELLO_HASH);
    assert!(error.unwrap().contains(&other));

    let mut loader = Loader::default();
    loader.set_trust_hashes().unwrap();
    let list = add(&mut loader, Some(&other)).unwrap();
    assert!(list.find(&known).is_none());
    assert!(list.find(&parse(&other)).is_some());
    assert_eq!(loader.hashed(), 0);
    loader.set_trust_hashes().unwrap();
    assert!(add(&mut loader, None).unwrap().find(&known).is_some());
    assert_eq!(loader.hashed(), 1);

    // Before the file is looked at, trusted or not.
    for text in [
        "",
        "a5",
        &HELLO_HASH[1..],
        &format!("{HELLO_HASH}0"),
        &HELLO_HASH.replace("a5", "+5"),
        &HELLO_HASH.replace("a5", "g5"),
        &HELLO_HASH.replace("a5", "\u{e9}"),
    ] {
        for trust in [false, true] {
            let mut loader = Loader::default();
            if trust {
                loader.set_trust_hashes().unwrap();
            }
            let mut list = Dictionaries::default();
            let missing = Path::new("/missing");
            let error = list.add(&mut loader, missing, Some(text.as_bytes())).err();
            let error = error.expect(text);
            assert!(error.contains("64 hexadecimal digits"), "{error}");
        }
    }
}

fn parse(hash: &str) -> [u8; 32] {
    std::array::from_fn(|n| u8::from_str_radix(&hash[2 * n..][..2], 16).unwrap())
}

/// Fails if one dictionary can take the place of another: with the same hash, or in the list.
#[test]
fn every_dictionary_has_a_hash_of_its_own() {
    let dir = Directory::new("list");
    let mut loader = Loader::default();
    let mut list = Dictionaries::default();
    assert!(list.find(&[0; 32]).is_none());
    let mut hashes = Vec::new();
    for n in 0..100 {
        let path = dir.file(&n.to_string(), &vec![b'x'; n + 1]);
        let dictionary = list.add(&mut loader, &path, None).unwrap();
        assert_eq!(dictionary.size(), n + 1, "add() gives another one");
        hashes.push(<[u8; 32]>::try_from(dictionary.hash().unwrap()).unwrap());
    }
    for (n, hash) in hashes.iter().enumerate() {
        assert_eq!(list.find(hash).expect("not found").size(), n + 1);
        let mut other = *hash;
        other[31] ^= 1;
        assert!(list.find(&other).is_none());
    }

    let copy = dir.file("copy", b"xxx");
    let error = list.add(&mut loader, &copy, None).err();
    assert_refused(error.map_or(Ok(()), Err), &copy, "the same hash as");
    let first = dir.0.join("2");
    let error = list.add(&mut loader, &copy, None).err();
    assert_refused(error.map_or(Ok(()), Err), &first, "the same hash as");
    // Another location can have it too.
    Dictionaries::default()
        .add(&mut loader, &copy, None)
        .unwrap();

    let mut loader = Loader::default();
    loader.set_trust_hashes().unwrap();
    let mut list = Dictionaries::default();
    let hash = Some(HELLO_HASH.as_bytes());
    list.add(&mut loader, &first, hash).unwrap();
    let error = list.add(&mut loader, &dir.0.join("7"), hash).err();
    assert_refused(error.map_or(Ok(()), Err), &first, "the same hash as");
}

/// Fails if a directive that comes too late is accepted: a file would have been read
/// without the check that it asks for.
#[test]
fn the_two_switches_come_before_what_they_are_for() {
    let dir = Directory::new("order");
    let path = dir.file("hello", b"Hello World");
    let hash = Some(HELLO_HASH.as_bytes());

    let mut loader = Loader::default();
    Dictionaries::default()
        .add(&mut loader, &path, None)
        .unwrap();
    // This one has no hash to trust.
    loader.set_trust_hashes().unwrap();
    assert_refused(loader.set_strict_path(), &path, "must come before");

    let mut loader = Loader::default();
    Dictionaries::default()
        .add(&mut loader, &path, hash)
        .unwrap();
    assert_refused(loader.set_trust_hashes(), &path, "must come before");

    let mut loader = Loader::default();
    loader.set_strict_path().unwrap();
    loader.set_strict_path().unwrap();
    loader.plain(Path::new("/etc/passwd")).unwrap();
    loader.set_strict_path().unwrap();
}

/// Fails if `zstd_dict_strict_path` does nothing, or refuses a file that is all right: this
/// one is there on every Linux, and only root can change it.
#[test]
fn a_strict_path_is_for_both_kinds_of_dictionary() {
    let dir = Directory::new("strict");
    let path = dir.file("hello", b"Hello World");
    set_mode(&path, 0o666);
    let mut list = Dictionaries::default();
    for (strict, refused) in [(false, false), (true, true)] {
        let mut loader = Loader::default();
        if strict {
            loader.set_strict_path().unwrap();
        }
        let mut list = Dictionaries::default();
        assert_eq!(loader.plain(&path).is_err(), refused);
        assert_eq!(list.add(&mut loader, &path, None).is_err(), refused);
    }

    let mut loader = Loader::default();
    loader.set_strict_path().unwrap();
    let good = Path::new("/etc/passwd");
    loader.plain(good).unwrap();
    list.add(&mut loader, good, None).unwrap();
    let relative = Path::new("etc/passwd");
    assert_refused(loader.plain(relative), relative, "start with a slash");
}

/// Goes through what can be wrong with a path, below a directory of our own. Fails if a
/// check is dropped, or not done for every directory.
#[test]
fn a_strict_path_has_nothing_that_others_can_change() {
    let dir = Directory::new("walk");
    let us = geteuid().as_raw();
    let open = |path: &str, user| {
        let base = File::open(&dir.0).expect("no directory");
        open_strictly(base, Path::new(path), user).map(drop)
    };
    #[track_caller]
    fn refused(result: Result<(), String>, reasons: &[&str]) {
        let error = result.expect_err("not refused");
        for reason in reasons.iter().chain(&["\"zstd_dict_strict_path on\""]) {
            assert!(error.contains(reason), "{error:?} has no {reason:?}");
        }
    }

    for name in ["a", "a/b", "a/b/c"] {
        fs::create_dir(dir.0.join(name)).unwrap();
        set_mode(&dir.0.join(name), 0o755);
    }
    dir.file("a/b/c/file", b"Hello World");
    for good in ["/a/b/c/file", "//a/b///c/file"] {
        open(good, us).unwrap();
    }

    for (path, reason) in [
        ("a/b/c/file", "does not start with a slash"),
        ("", "does not start with a slash"),
        ("/", "that of a directory"),
        ("/a/b/c/file/", "Not a directory"),
        ("/a/b/c/", "that of a directory"),
        ("/a/./b/c/file", "\"..\""),
        ("/a/b/../b/c/file", "\"..\""),
        ("/a/b/c/..", "\"..\""),
        ("/a/x/c/file", "\"x\" cannot be opened"),
        ("/a/b/c/x", "\"x\" cannot be opened"),
    ] {
        refused(open(path, us), &[reason]);
    }

    // A symbolic link for a directory, and for the file.
    symlink("b", dir.0.join("a/link")).unwrap();
    symlink("file", dir.0.join("a/b/c/link")).unwrap();
    refused(open("/a/link/c/file", us), &["\"link\"", "symbolic link"]);
    refused(open("/a/b/c/link", us), &["\"link\"", "symbolic link"]);

    // Every directory in the path, the first one too. The sticky bit does not help.
    for (name, directory) in [(".", "/"), ("a", "a"), ("a/b", "b"), ("a/b/c", "c")] {
        for mode in [0o775, 0o757, 0o1777] {
            set_mode(&dir.0.join(name), mode);
            let quoted = format!("\"{directory}\"");
            refused(open("/a/b/c/file", us), &[&quoted, "can be written by"]);
        }
        set_mode(&dir.0.join(name), 0o755);
    }
    open("/a/b/c/file", us).unwrap();

    // The file itself.
    for mode in [0o664, 0o646] {
        set_mode(&dir.0.join("a/b/c/file"), mode);
        refused(open("/a/b/c/file", us), &["it can be written by"]);
    }
    set_mode(&dir.0.join("a/b/c/file"), 0o644);

    // Directories that nginx may pass through but not list. As root, these are root's.
    let (mode, user) = match us {
        0 => (0o711, STRANGER),
        _ => (0o311, us),
    };
    for name in ["a/b/c", "a/b", "a"] {
        set_mode(&dir.0.join(name), mode);
    }
    as_a_stranger(|| {
        File::open(dir.0.join("a")).expect_err("the directory can be read");
        open("/a/b/c/file", user).unwrap();
    });
    // Others can write to it, and that is the reason, not that it cannot be read.
    set_mode(&dir.0.join("a/b"), mode | 0o022);
    as_a_stranger(|| {
        refused(open("/a/b/c/file", user), &["\"b\"", "can be written by"]);
    });
    for name in ["a", "a/b", "a/b/c"] {
        set_mode(&dir.0.join(name), 0o755);
    }

    // The owner of every directory below the first, and of the file. Only root can give a file
    // away; for others /proc has a directory of theirs in one of root's.
    if us == 0 {
        for (name, what) in [
            ("a", "\"a\""),
            ("a/b", "\"b\""),
            ("a/b/c", "\"c\""),
            ("a/b/c/file", "it"),
        ] {
            let path = dir.0.join(name);
            chown(&path, Some(STRANGER), None).unwrap();
            let theirs = format!("{what} belongs to user {STRANGER}, and not to root");
            refused(open("/a/b/c/file", us), &[&theirs]);
            chown(&path, Some(us), None).unwrap();
        }
        open("/a/b/c/file", us).unwrap();
    } else {
        let process = std::process::id();
        let root = File::open("/").unwrap();
        let status = format!("/proc/{process}/status");
        // A user namespace may map /proc's owner to a non-root UID. Accept that
        // owner to reach our process; if it is ours, reject /proc itself instead.
        let proc_owner = fs::metadata("/proc").unwrap().uid();
        let (user, foreign) = if proc_owner == us {
            (us + 1, "proc".to_string())
        } else {
            (proc_owner, process.to_string())
        };
        let theirs = format!("\"{foreign}\" belongs to user {us}, and not to root");
        let result = open_strictly(root, Path::new(&status), user).map(drop);
        refused(result, &[&theirs]);
    }

    // As if another user started nginx. What is root's is always good.
    let owner = if us == 0 { STRANGER } else { us };
    chown(&dir.0, Some(owner), None).unwrap();
    let theirs = format!(
        "\"/\" belongs to user {owner}, and not to root or to user {}",
        owner + 1
    );
    refused(open("/a/b/c/file", owner + 1), &[&theirs]);
    let root = File::open("/").unwrap();
    open_strictly(root, Path::new("/etc/passwd"), owner + 1).unwrap();
}

/// Fails if the 64 MiB do not count for all levels together, if a dictionary that does not
/// fit stops the others, or if one is prepared twice.
#[test]
fn prepared_dictionaries_have_a_limit() {
    // Its hash is between those of the small ones, which is the order in the list.
    const LARGE: usize = (1 << 20) + 2;
    const SMALL: [usize; 4] = [1000, 1001, 1002, 1003];
    let dir = Directory::new("limit");
    let mut loader = Loader::default();
    let mut list = Dictionaries::default();
    for size in SMALL.into_iter().chain([LARGE]) {
        let path = dir.file(&size.to_string(), &noise(size));
        list.add(&mut loader, &path, None).unwrap();
    }
    let prepared = |list: &Dictionaries, size| {
        let dictionary = list.find(&hash_of(&noise(size))).expect("not found");
        dictionary.size() - size
    };
    assert_eq!(prepared(&list, LARGE), 0);
    assert!(list.prepare(&mut loader, 3).unwrap().is_empty());
    let one = prepared(&list, LARGE);
    assert!(one > 700_000, "{one}");
    assert!(list.prepare(&mut loader, 3).unwrap().is_empty());
    assert_eq!(prepared(&list, LARGE), one, "prepared twice");

    // 32 MiB each for the large one.
    let mut left_out = Vec::new();
    for level in [16, 17, 18] {
        for path in list.prepare(&mut loader, level).unwrap() {
            left_out.push((level, path.file_name().unwrap().to_owned()));
        }
    }
    let large = LARGE.to_string();
    assert_eq!(left_out, [(17, large.clone().into()), (18, large.into())]);
    assert!(prepared(&list, LARGE) > 32 << 20);
    for size in SMALL {
        let alone = Dictionary::dcz(noise(size), [0; 32]);
        for level in [3, 16, 17, 18] {
            alone.prepare(level, usize::MAX).unwrap();
        }
        assert_eq!(prepared(&list, size), alone.size() - size);
    }
    // For the large one there is still room at a low level.
    assert!(list.prepare(&mut loader, 1).unwrap().is_empty());
}

/// Fails if what is prepared for dcb takes the room of dcz or the other way around, if the limit
/// of 64 MiB does not hold for dcb, if a dictionary that does not fit stops the others, or if one
/// counts twice.
#[test]
fn dcb_has_a_limit_of_its_own() {
    // The table takes four bytes for each: two of the three large ones fit.
    const LARGE: [usize; 3] = [6 << 20, (6 << 20) + 1, (6 << 20) + 2];
    const SMALL: [usize; 3] = [1000, 1001, 1002];
    let dir = Directory::new("dcb");
    let mut loader = Loader::default();
    let add = |loader: &mut Loader, sizes: &[usize]| {
        let mut list = Dictionaries::default();
        for size in sizes {
            let path = dir.file(&size.to_string(), &noise(*size));
            list.add(loader, &path, None).unwrap();
        }
        list
    };
    let has = |list: &Dictionaries, size| {
        let dictionary = list.find(&hash_of(&noise(size))).expect("not found");
        dictionary.brotli().is_some()
    };
    let first = add(&mut loader, &LARGE[..1]);
    assert!(!has(&first, LARGE[0]), "nobody asked for it");
    // More often than there is room for, if each time counts.
    for _ in 0..3 {
        assert!(first.prepare_brotli(&mut loader).unwrap().is_empty());
    }
    assert!(has(&first, LARGE[0]));

    let list = add(&mut loader, &[&LARGE[1..], &SMALL].concat());
    // The order is that of the hashes, so either of the two can be the one without room.
    let left_out = list.prepare_brotli(&mut loader).unwrap();
    assert_eq!(left_out.len(), 1, "{left_out:?}");
    assert_ne!(has(&list, LARGE[1]), has(&list, LARGE[2]));
    assert!(SMALL.iter().all(|size| has(&list, *size)));
    // Nothing is taken from the room for dcz.
    assert!(list.prepare(&mut loader, 3).unwrap().is_empty());
}

fn hash_of(bytes: &[u8]) -> [u8; 32] {
    use sha2::{Digest, Sha256};
    Sha256::digest(bytes).into()
}

/// Fails if `prepare` looks at a number that is too small: the limit would not hold.
#[test]
fn the_memory_is_known_beforehand() {
    let text = text();
    for size in [1, 100, 5000, 110_000, text.len()] {
        for level in [-7, 0, 1, 3, 5, 9, 13] {
            let dictionary = || Dictionary::dcz(text[..size].to_vec(), [0; 32]);
            let one = dictionary();
            let taken = one.prepare(level, usize::MAX).unwrap().unwrap();
            assert_eq!(one.size(), size + taken);
            let case = format!("{size} bytes, level {level}");
            let refused = dictionary().prepare(level, taken - 1);
            assert_eq!(refused, Ok(None), "{case}");
            let enough = dictionary().prepare(level, 2 * taken);
            assert_eq!(enough, Ok(Some(taken)), "{case}");
        }
    }
}

/// Fails if an error of libzstd is dropped: clients would get bodies without a dictionary.
/// For dcz all bytes are good.
#[test]
fn a_damaged_dictionary_is_an_error() {
    let dir = Directory::new("damaged");
    let mut bytes = vec![0x37, 0xa4, 0x30, 0xec];
    bytes.extend_from_slice(&noise(5000));
    let path = dir.file("damaged", &bytes);
    let mut loader = Loader::default();
    let plain = loader.plain(&path).unwrap();
    assert_refused(loader.prepare(&path, &plain, 3), &path, "damaged");
    let mut list = Dictionaries::default();
    list.add(&mut loader, &path, None).unwrap();
    assert_eq!(list.prepare(&mut loader, 3), Ok(vec![]));

    let path = dir.file("good", &text());
    let good = loader.plain(&path).unwrap();
    assert_eq!(loader.prepare(&path, &good, 3), Ok(()));
    assert!(good.size() > text().len() + 100_000);
}

/// Fails if a plain dictionary is taken for dcz, or a dcz one for plain zstd.
#[test]
fn a_dictionary_says_what_goes_around_the_body() {
    let plain = Dictionary::plain(b"Hello World".to_vec());
    let dcz = Dictionary::dcz(b"Hello World".to_vec(), [0; 32]);
    assert_eq!((plain.wrapper(), plain.hash()), (Wrapper::None, None));
    assert_eq!(
        (dcz.wrapper(), dcz.hash()),
        (Wrapper::Dcz, Some(&[0; 32][..]))
    );
}

/// Fails if the user that starts nginx may not own what a strict path goes through, or if
/// anybody else may.
#[test]
fn a_strict_path_may_belong_to_the_user_who_starts_nginx() {
    let dir = Directory::new("owner");
    let path = dir.file("f", b"Hello World");
    let user = if geteuid().is_root() {
        for owned in [&dir.0, &path] {
            chown(owned, Some(STRANGER), None).unwrap();
        }
        STRANGER
    } else {
        geteuid().as_raw()
    };
    let open = |user| {
        let base = File::open(&dir.0).expect("no directory");
        open_strictly(base, Path::new("/f"), user).map(drop)
    };
    assert_eq!(open(user), Ok(()));
    let error = open(user + 1).unwrap_err();
    assert!(
        error.contains(&format!("belongs to user {user}")),
        "{error}"
    );
}

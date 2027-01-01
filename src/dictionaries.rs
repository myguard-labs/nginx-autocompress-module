// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! Reads the dictionaries of the configuration, once, while nginx reads that. What is on the
//! disk later does not matter until the next reload.
//!
//! The rules are those of the zstd module that this one replaces, and so are the names of the
//! directives in the messages. This knows nothing of nginx; every error is a text for its log.

use std::fs::File;
use std::io::{self, Read};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use rustix::fs::{Mode, OFlags, open, openat};
use rustix::io::Errno;
use rustix::process::geteuid;
use sha2::{Digest, Sha256};

use crate::codec::dictionary::Dictionary;

const MAX_SIZE: u64 = 10 << 20;
/// For all prepared dictionaries for dcz together, and as much for dcb, so that neither takes the
/// room of the other. The dictionaries themselves are not in it.
const MAX_PREPARED: usize = 64 << 20;

/// What the dictionaries of one configuration have in common.
#[derive(Default)]
pub struct Loader {
    strict_path: bool,
    trust_hashes: bool,
    /// The first file that was read without `strict_path`.
    not_strict: Option<PathBuf>,
    /// The first file whose hash was compared with the one in the configuration.
    compared: Option<PathBuf>,
    hashed: usize,
    prepared: usize,
    #[cfg(feature = "brotli")]
    prepared_brotli: usize,
}

/// The dictionaries for dcz and dcb of one location.
#[derive(Default)]
pub struct Dictionaries {
    /// In the order of their hashes.
    list: Vec<(PathBuf, Dictionary)>,
}

impl Loader {
    /// `zstd_dict_strict_path on`: from here on, nobody but root and the user that starts
    /// nginx may be able to change which file a path means, or what is in it.
    pub fn set_strict_path(&mut self) -> Result<(), String> {
        if let Some(path) = &self.not_strict {
            return Err(format!(
                "\"zstd_dict_strict_path on\" must come before the dictionaries: \"{}\" was \
                 read without it",
                path.display()
            ));
        }
        self.strict_path = true;
        Ok(())
    }

    /// `zstd_dcz_dict_trust_hashes on`: from here on, a hash in the configuration is taken
    /// as it is. If it is wrong, clients get bodies that they cannot unpack.
    pub fn set_trust_hashes(&mut self) -> Result<(), String> {
        if let Some(path) = &self.compared {
            return Err(format!(
                "\"zstd_dcz_dict_trust_hashes on\" must come before the dictionaries with a \
                 hash: that of \"{}\" was compared already",
                path.display()
            ));
        }
        self.trust_hashes = true;
        Ok(())
    }

    /// How many files were hashed: `$zstd_dcz_dicts_hashed`.
    pub fn hashed(&self) -> usize {
        self.hashed
    }

    /// `zstd_dict_file`: a dictionary for plain zstd bodies. It can be used at a level once
    /// `prepare()` was called for that.
    pub fn plain(&mut self, path: &Path) -> Result<Dictionary, String> {
        self.read(path).map(Dictionary::plain)
    }

    /// Prepares a dictionary of `plain()` for a level.
    pub fn prepare(&self, path: &Path, dictionary: &Dictionary, level: i32) -> Result<(), String> {
        dictionary
            .prepare(level, usize::MAX)
            .map(drop)
            .map_err(|error| format!("\"{}\": {}", path.display(), error.0))
    }

    fn read(&mut self, path: &Path) -> Result<Vec<u8>, String> {
        if !self.strict_path && self.not_strict.is_none() {
            self.not_strict = Some(path.into());
        }
        read(path, self.strict_path)
            .map_err(|problem| format!("the dictionary \"{}\" {problem}", path.display()))
    }
}

impl Dictionaries {
    /// `zstd_dcz_dict_file`, with the hash if there is one. A dictionary that
    /// `exceeds_window()` works, but is a reason for a warning.
    pub fn add(
        &mut self,
        loader: &mut Loader,
        path: &Path,
        hash: Option<&[u8]>,
    ) -> Result<&Dictionary, String> {
        // Before the file, so that a wrong text is not reported as a wrong file.
        let given = match hash {
            Some(text) => Some(parse_hash(text).ok_or_else(|| {
                format!(
                    "\"{}\" is not a SHA-256, which has 64 hexadecimal digits",
                    text.escape_ascii()
                )
            })?),
            None => None,
        };
        let bytes = loader.read(path)?;
        let hash = match given {
            Some(hash) if loader.trust_hashes => hash,
            _ => {
                loader.hashed += 1;
                Sha256::digest(&bytes).into()
            }
        };
        if let Some(given) = given.filter(|_| !loader.trust_hashes) {
            loader.compared.get_or_insert_with(|| path.into());
            if given != hash {
                return Err(format!(
                    "the dictionary \"{}\" has the SHA-256 {}, and the configuration says {}",
                    path.display(),
                    hex(&hash),
                    hex(&given)
                ));
            }
        }
        match self.position(&hash) {
            Ok(at) => Err(format!(
                "the dictionary \"{}\" has the same hash as \"{}\"",
                path.display(),
                self.list[at].0.display()
            )),
            Err(at) => {
                let dictionary = Dictionary::dcz(bytes, hash);
                self.list.insert(at, (path.into(), dictionary));
                Ok(&self.list[at].1)
            }
        }
    }

    /// The dictionary with this SHA-256.
    pub fn find(&self, hash: &[u8; 32]) -> Option<&Dictionary> {
        let at = self.position(hash).ok()?;
        Some(&self.list[at].1)
    }

    fn position(&self, hash: &[u8; 32]) -> Result<usize, usize> {
        self.list
            .binary_search_by(|(_, dictionary)| dictionary.hash().cmp(&Some(&hash[..])))
    }

    /// Prepares them for the level of a location. Gives those for which there is no memory
    /// left, which cost every response a lot of time: a reason for a warning.
    pub fn prepare(&self, loader: &mut Loader, level: i32) -> Result<Vec<&Path>, String> {
        let mut left_out = Vec::new();
        for (path, dictionary) in &self.list {
            let room = MAX_PREPARED.saturating_sub(loader.prepared);
            match dictionary.prepare(level, room) {
                Ok(Some(size)) => loader.prepared += size,
                Ok(None) => left_out.push(&**path),
                Err(error) => return Err(format!("\"{}\": {}", path.display(), error.0)),
            }
        }
        Ok(left_out)
    }

    /// Prepares them for dcb, at every level. Gives those for which there is no memory left:
    /// no response can be dcb with them.
    #[cfg(feature = "brotli")]
    pub fn prepare_brotli(&self, loader: &mut Loader) -> Result<Vec<&Path>, String> {
        let mut left_out = Vec::new();
        for (path, dictionary) in &self.list {
            let room = MAX_PREPARED.saturating_sub(loader.prepared_brotli);
            match dictionary.prepare_brotli(room) {
                Ok(Some(size)) => loader.prepared_brotli += size,
                Ok(None) => left_out.push(&**path),
                Err(error) => return Err(format!("\"{}\": {}", path.display(), error.0)),
            }
        }
        Ok(left_out)
    }
}

/// A SHA-256 in 64 hexadecimal digits.
fn parse_hash(text: &[u8]) -> Option<[u8; 32]> {
    if text.len() != 64 {
        return None;
    }
    let digit = |at: usize| char::from(text[at]).to_digit(16);
    let mut hash = [0; 32];
    for (n, byte) in hash.iter_mut().enumerate() {
        *byte = (digit(2 * n)? << 4 | digit(2 * n + 1)?) as u8;
    }
    Some(hash)
}

fn hex(hash: &[u8]) -> String {
    hash.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// The contents of a dictionary. An error completes the sentence that starts with the file.
fn read(path: &Path, strict: bool) -> Result<Vec<u8>, String> {
    let file = if strict {
        let root = open("/", DIRECTORY, Mode::empty()).map_err(|error| failed(b"/", error))?;
        open_strictly(root.into(), path, geteuid().as_raw())?
    } else {
        open(path, FILE, Mode::empty())
            .map(File::from)
            .map_err(cannot_open)?
    };
    let metadata = file.metadata().map_err(unreadable)?;
    if !metadata.is_file() {
        return Err(NOT_A_FILE.into());
    }
    let size = metadata.len();
    if size == 0 {
        return Err("is empty".into());
    }
    if size > MAX_SIZE {
        return Err(format!(
            "has {size} bytes, more than the {MAX_SIZE} allowed"
        ));
    }
    let mut bytes = Vec::new();
    // One more, to see that the file ends there.
    let room = size as usize + 1;
    bytes
        .try_reserve_exact(room)
        .map_err(|_| "does not fit in memory")?;
    file.take(room as u64)
        .read_to_end(&mut bytes)
        .map_err(unreadable)?;
    if bytes.len() as u64 != size {
        return Err("changed while it was read".into());
    }
    Ok(bytes)
}

/// NONBLOCK, because nginx would wait for a writer if the path is a FIFO.
const FILE: OFlags = OFlags::RDONLY
    .union(OFlags::NONBLOCK)
    .union(OFlags::CLOEXEC);
/// A directory is only passed through, so nginx needs no right to list it.
#[cfg(target_os = "linux")]
const PASS: OFlags = OFlags::PATH;
#[cfg(not(target_os = "linux"))]
const PASS: OFlags = OFlags::RDONLY;
const DIRECTORY: OFlags = PASS.union(OFlags::DIRECTORY).union(OFlags::CLOEXEC);

const REFUSED: &str = "is refused by \"zstd_dict_strict_path on\"";
const NOT_A_FILE: &str = "is not a regular file";

fn cannot_open(error: Errno) -> String {
    match error {
        // A socket.
        Errno::NXIO => NOT_A_FILE.into(),
        _ => format!("cannot be opened: {}", io::Error::from(error)),
    }
}

fn unreadable(error: io::Error) -> String {
    format!("cannot be read: {error}")
}

/// Opens a file below `at`, the directory that the path starts from, one name at a time. So
/// it can check every directory, and open the next name in the one that it checked: nobody
/// can put another one in its place meanwhile. `user` is the one that nginx starts as.
pub fn open_strictly(mut at: File, path: &Path, user: u32) -> Result<File, String> {
    let Some(names) = path.as_os_str().as_bytes().strip_prefix(b"/") else {
        return Err(format!("{REFUSED}: the path does not start with a slash"));
    };
    let mut names = names.split(|byte| *byte == b'/').peekable();
    let mut name: &[u8] = b"/";
    loop {
        only_ours(&at, user)
            .map_err(|problem| format!("{REFUSED}: \"{}\" {problem}", name.escape_ascii()))?;
        // Slashes that follow each other count for one, but one at the end asks for a
        // directory.
        while names.peek().is_some_and(|name| name.is_empty()) {
            names.next();
        }
        name = names
            .next()
            .ok_or_else(|| format!("{REFUSED}: the path is that of a directory"))?;
        if matches!(name, b"." | b"..") {
            return Err(format!("{REFUSED}: the path has a \".\" or \"..\" in it"));
        }
        let last = names.peek().is_none();
        let kind = if last { FILE } else { DIRECTORY };
        at = openat(&at, name, kind | OFlags::NOFOLLOW, Mode::empty())
            .map_err(|error| failed(name, error))?
            .into();
        if last {
            only_ours(&at, user).map_err(|problem| format!("{REFUSED}: it {problem}"))?;
            return Ok(at);
        }
    }
}

fn failed(name: &[u8], error: Errno) -> String {
    format!(
        "{REFUSED}: \"{}\" cannot be opened, and a symbolic link is not followed: {}",
        name.escape_ascii(),
        io::Error::from(error)
    )
}

/// Whether nobody else can change the file, or what is in the directory. The sticky bit does
/// not help: with it, others can still add files.
fn only_ours(file: &File, user: u32) -> Result<(), String> {
    let metadata = file.metadata().map_err(unreadable)?;
    let owner = metadata.uid();
    if owner != 0 && owner != user {
        return Err(format!(
            "belongs to user {owner}, and not to root or to user {user}, who starts nginx"
        ));
    }
    if metadata.mode() & 0o022 != 0 {
        return Err("can be written by its group or by others".into());
    }
    Ok(())
}

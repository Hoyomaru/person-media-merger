//! What Windows accepts as a file or folder name (M1 plan, A2), how names are compared ([`name_key`]) and
//! how a free name is picked when one is taken ([`pick_free_name`]; design doc 6.2).
//!
//! The text input only calls [`check_name`]; the rule itself lives here so the UI, the planner and the
//! tests all refuse the same names. `name_key` and the numbering give the old pmm's answers
//! (`pmm.fs.naming`), checked against tests/golden/name_key.json and numbering.json.

use std::fmt;

use unicode_normalization::UnicodeNormalization;

/// The longest name the mover gives, in UTF-8 bytes (the old pmm's `MAX_NAME_BYTES`).
pub const MAX_NAME_BYTES: usize = 255;

/// How many names the mover has [`pick_free_name`] try: the name itself, then `(2)` to `(100)`.
pub const NUMBERING_LIMIT: usize = 100;

/// The key two names are compared by: NFC, then full Unicode case folding (Python's
/// `unicodedata.normalize("NFC", s).casefold()`). Windows and SMB ignore case, and a name typed on a Mac may
/// come decomposed, so two names with the same key are the same place.
pub fn name_key(name: &str) -> String {
    let nfc: String = name.nfc().collect();
    caseless::default_case_fold_str(&nfc)
}

/// `stem (n).ext` for n = 2, 3, ...: the extension is from the last dot, and a dot at the start is not one.
fn numbered(name: &str, n: usize) -> String {
    match name.rfind('.') {
        Some(i) if i > 0 => format!("{} ({n}){}", &name[..i], &name[i..]),
        _ => format!("{name} ({n})"),
    }
}

/// What `free` gives for the first of `name`, `stem (2).ext`, `stem (3).ext`, ... (`limit` names in all) that is at
/// most [`MAX_NAME_BYTES`] long and that `free` takes; `None` when it takes none. `free` looks the name's
/// [`name_key`] up in the folder, and may ask more of it (that its sidecars' names are free as well).
pub fn pick_free_name<T>(
    name: &str,
    limit: usize,
    free: impl FnMut(String) -> Option<T>,
) -> Option<T> {
    (1..=limit)
        .map(|n| {
            if n == 1 {
                name.to_owned()
            } else {
                numbered(name, n)
            }
        })
        .filter(|cand| cand.len() <= MAX_NAME_BYTES)
        .find_map(free)
}

/// Characters Windows refuses anywhere in a name (control characters are refused as well).
pub const FORBIDDEN_CHARS: [char; 9] = ['\\', '/', ':', '*', '?', '"', '<', '>', '|'];

/// The longest name a folder entry can hold, in UTF-16 units (`MAX_COMPONENT_LENGTH` on NTFS and SMB).
pub const MAX_NAME_UTF16: usize = 255;

/// Device names Windows reserves, with or without an extension (`CON`, `nul.txt`, `COM1.jpg`, ...).
const RESERVED: [&str; 4] = ["CON", "PRN", "AUX", "NUL"];

/// Why a name was refused. `Display` gives the message shown on screen (Japanese).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NameError {
    /// Empty, or only spaces.
    Empty,
    /// Contains one of [`FORBIDDEN_CHARS`] or a control character (the first one found).
    ForbiddenChar(char),
    /// Ends with `.` or a space (Windows strips them silently, so the name would change).
    TrailingDotOrSpace,
    /// A reserved device name such as `CON` or `com1.txt`.
    Reserved,
    /// Longer than [`MAX_NAME_UTF16`] UTF-16 units.
    TooLong,
}

impl fmt::Display for NameError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            NameError::Empty => f.write_str("空の名前は付けられません"),
            NameError::ForbiddenChar(c) if c.is_control() => {
                f.write_str("制御文字は名前に使えません")
            }
            NameError::ForbiddenChar(_) => f.write_str("\\ / : * ? \" < > | は名前に使えません"),
            NameError::TrailingDotOrSpace => f.write_str("名前の最後に . や空白は付けられません"),
            NameError::Reserved => {
                f.write_str("CON・PRN・AUX・NUL・COM1〜9・LPT1〜9 は名前に使えません")
            }
            NameError::TooLong => write!(f, "名前が長すぎます（{MAX_NAME_UTF16} 文字まで）"),
        }
    }
}

impl std::error::Error for NameError {}

/// Checks that `name` can be used as one file or folder name on Windows.
pub fn check_name(name: &str) -> Result<(), NameError> {
    if name.trim().is_empty() {
        return Err(NameError::Empty);
    }
    if let Some(c) = name
        .chars()
        .find(|c| FORBIDDEN_CHARS.contains(c) || c.is_control())
    {
        return Err(NameError::ForbiddenChar(c));
    }
    if name.ends_with(['.', ' ']) {
        return Err(NameError::TrailingDotOrSpace);
    }
    if is_reserved(name) {
        return Err(NameError::Reserved);
    }
    if name.encode_utf16().count() > MAX_NAME_UTF16 {
        return Err(NameError::TooLong);
    }
    Ok(())
}

fn is_reserved(name: &str) -> bool {
    // Windows looks at the part before the first dot, ignoring trailing spaces ("CON .txt" is CON too).
    let stem = name.split('.').next().unwrap_or("").trim_end_matches(' ');
    if RESERVED.iter().any(|r| stem.eq_ignore_ascii_case(r)) {
        return true;
    }
    let upper = stem.to_ascii_uppercase();
    match upper
        .strip_prefix("COM")
        .or_else(|| upper.strip_prefix("LPT"))
    {
        Some(d) => d.len() == 1 && matches!(d.as_bytes()[0], b'1'..=b'9'),
        None => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_ordinary_names() {
        for name in [
            "山田 花子",
            "😀 か\u{3099}",
            "👨\u{200D}👩\u{200D}👧",
            " leading space",
            ".hidden",
            "a.b.c",
            "CONSOLE",
            "COM0",
            "COM10",
            "LPT",
            "nul_",
        ] {
            assert_eq!(check_name(name), Ok(()), "{name:?}");
        }
    }

    #[test]
    fn refuses_empty_and_blank() {
        assert_eq!(check_name(""), Err(NameError::Empty));
        assert_eq!(check_name("   "), Err(NameError::Empty));
    }

    #[test]
    fn refuses_each_forbidden_char() {
        for c in FORBIDDEN_CHARS {
            assert_eq!(
                check_name(&format!("a{c}b")),
                Err(NameError::ForbiddenChar(c))
            );
        }
        assert_eq!(check_name("a\tb"), Err(NameError::ForbiddenChar('\t')));
        assert_eq!(
            check_name("a\u{7f}b"),
            Err(NameError::ForbiddenChar('\u{7f}'))
        );
    }

    #[test]
    fn refuses_trailing_dot_or_space() {
        assert_eq!(check_name("末尾."), Err(NameError::TrailingDotOrSpace));
        assert_eq!(check_name("末尾 "), Err(NameError::TrailingDotOrSpace));
        assert_eq!(check_name("."), Err(NameError::TrailingDotOrSpace));
    }

    #[test]
    fn refuses_reserved_device_names() {
        for name in [
            "CON",
            "con",
            "Nul.txt",
            "PRN.tar.gz",
            "AUX ",
            "com1",
            "LPT9.jpg",
            "CON .txt",
        ] {
            assert!(check_name(name).is_err(), "{name:?}");
        }
        assert_eq!(check_name("com1"), Err(NameError::Reserved));
    }

    #[test]
    fn length_is_counted_in_utf16_units() {
        assert_eq!(check_name(&"a".repeat(255)), Ok(()));
        assert_eq!(check_name(&"a".repeat(256)), Err(NameError::TooLong));
        // Each emoji is 2 UTF-16 units: 127 fit (254), 128 do not (256).
        assert_eq!(check_name(&"😀".repeat(127)), Ok(()));
        assert_eq!(check_name(&"😀".repeat(128)), Err(NameError::TooLong));
        assert_eq!(check_name(&"漢".repeat(255)), Ok(()));
    }

    #[test]
    fn messages_are_japanese() {
        assert_eq!(NameError::Empty.to_string(), "空の名前は付けられません");
        assert!(
            NameError::ForbiddenChar(':')
                .to_string()
                .contains("使えません")
        );
    }
}

//! Windows paths and the configured roots: which root a path is under, and the path under it (design doc 6.2).
//!
//! The answers are the old pmm's (`move.relocate.split`, built on `ntpath.normpath` and `ntpath.normcase`),
//! checked against tests/golden/path_root.json. Paths are compared case-insensitively; the part under the root
//! keeps its case and is not normalized (no NFC), as on the disk.

/// `ntpath.normpath`: `/` becomes `\`, empty and `.` parts go, `..` takes the part before it (and goes at the top
/// of a rooted path), and a trailing `\` goes. An empty result is `.`. Never touches the disk.
pub fn normpath(path: &str) -> String {
    let path = path.replace('/', "\\");
    let (drive, root, tail) = split_root(&path);
    let mut parts: Vec<&str> = Vec::new();
    for part in tail.split('\\') {
        match part {
            "" | "." => {}
            ".." => match parts.last() {
                Some(&last) if last != ".." => {
                    parts.pop();
                }
                None if !root.is_empty() => {}
                _ => parts.push(".."),
            },
            _ => parts.push(part),
        }
    }
    let prefix = format!("{drive}{root}");
    if prefix.is_empty() && parts.is_empty() {
        return ".".to_owned();
    }
    prefix + &parts.join("\\")
}

/// `ntpath.splitroot` (on a path with `\` only): (drive, root, rest). The drive is `X:` or `\\server\share`.
fn split_root(p: &str) -> (&str, &str, &str) {
    let b = p.as_bytes();
    if b.first() == Some(&b'\\') {
        if b.get(1) == Some(&b'\\') {
            // \\server\share\rest, or \\?\UNC\server\share\rest
            let start = if p.len() >= 8 && p[..8].eq_ignore_ascii_case("\\\\?\\UNC\\") {
                8
            } else {
                2
            };
            let Some(i) = p[start..].find('\\').map(|i| i + start) else {
                return (p, "", "");
            };
            let Some(j) = p[i + 1..].find('\\').map(|j| j + i + 1) else {
                return (p, "", "");
            };
            return (&p[..j], &p[j..j + 1], &p[j + 1..]);
        }
        return ("", &p[..1], &p[1..]);
    }
    if b.get(1) == Some(&b':') && p.is_char_boundary(2) {
        if b.get(2) == Some(&b'\\') {
            return (&p[..2], &p[2..3], &p[3..]);
        }
        return (&p[..2], "", &p[2..]);
    }
    ("", "", p)
}

/// `ntpath.normcase`: `/` becomes `\` and letters are lower-cased one character for one character (as
/// Windows' `LCMapStringEx(LCMAP_LOWERCASE)` does), so a position in the result is the same position in `path`.
pub fn normcase(path: &str) -> String {
    path.chars()
        .map(|c| match c {
            '/' => '\\',
            c => simple_lower(c),
        })
        .collect()
}

/// The lower case of `c` when it is one character (`İ` and the like, which lower-case to two, stay).
fn simple_lower(c: char) -> char {
    let mut lower = c.to_lowercase();
    match (lower.next(), lower.next()) {
        (Some(l), None) => l,
        _ => c,
    }
}

/// The key a folder is compared by: normalized, lower-cased, with one trailing `\`, so `a.starts_with(b)`
/// means "a is b or inside b".
pub fn path_key(path: &str) -> String {
    let mut key = normcase(&normpath(path));
    while key.ends_with('\\') {
        key.pop();
    }
    key.push('\\');
    key
}

/// `relocate.split`: which of `roots` (`(name, path)`) `path` is under, by the longest root, and the path
/// under it (`\`-separated, normalized, in its own case). `None` outside every root and for a root itself.
pub fn split<'a, N, P>(
    roots: impl IntoIterator<Item = (&'a N, &'a P)>,
    path: &str,
) -> Option<(String, String)>
where
    N: AsRef<str> + ?Sized + 'a,
    P: AsRef<str> + ?Sized + 'a,
{
    let norm = normpath(path);
    let key = normcase(&norm);
    let mut best: Option<(&str, String)> = None;
    for (name, root) in roots {
        let base = path_key(root.as_ref());
        if key.starts_with(&base) && best.as_ref().is_none_or(|(_, b)| base.len() > b.len()) {
            best = Some((name.as_ref(), base));
        }
    }
    let (name, base) = best?;
    // normcase keeps the character count, so the root's part of `norm` is as many characters as `base`
    let skip = base.chars().count();
    Some((name.to_owned(), norm.chars().skip(skip).collect()))
}

/// The absolute path of `rel` under the root at `root_path` (`rel` empty: the root itself).
pub fn join(root_path: &str, rel: &str) -> String {
    let base = normpath(root_path);
    let base = base.trim_end_matches('\\');
    if rel.is_empty() {
        // a drive's root keeps its separator ("X:" alone means the current folder of X:)
        return if base.ends_with(':') {
            format!("{base}\\")
        } else {
            base.to_owned()
        };
    }
    format!("{base}\\{rel}")
}

/// The path under a root of `name` in the folder `rel` (empty: the root itself).
pub fn below(rel: &str, name: &str) -> String {
    if rel.is_empty() {
        name.to_owned()
    } else {
        format!("{rel}\\{name}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_right_in_the_root_has_nothing_before_it() {
        assert_eq!(below("", "山田"), "山田");
        assert_eq!(below("女優", "山田"), "女優\\山田");
    }

    #[test]
    fn normpath_matches_ntpath() {
        for (inp, want) in [
            ("", "."),
            ("a/b", "a\\b"),
            ("X:\\", "X:\\"),
            ("X:", "X:"),
            ("X:a\\..\\..\\b", "X:..\\b"),
            ("X:\\..\\a", "X:\\a"),
            ("\\\\srv\\sh\\a\\..\\b\\", "\\\\srv\\sh\\b"),
            ("\\\\srv\\sh", "\\\\srv\\sh"),
            ("\\a\\.\\b", "\\a\\b"),
            ("..\\a", "..\\a"),
        ] {
            assert_eq!(normpath(inp), want, "{inp:?}");
        }
    }

    #[test]
    fn normcase_keeps_the_length_in_characters() {
        assert_eq!(normcase("X:/Ä/İ"), "x:\\ä\\İ");
    }

    #[test]
    fn join_puts_the_root_back() {
        assert_eq!(
            join("X:\\Media\\Pre\\", "a\\b.jpg"),
            "X:\\Media\\Pre\\a\\b.jpg"
        );
        assert_eq!(join("Y:/Data", ""), "Y:\\Data");
        assert_eq!(join("X:\\", ""), "X:\\");
        assert_eq!(join("X:\\", "a"), "X:\\a");
    }
}

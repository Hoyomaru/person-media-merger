//! Who the files of a folder to sort may be (the old pmm's `lookup.view`): [`judge`], and the folders the
//! watch window steps through ([`next_candidate_folder`]).
//!
//! [`judge`] gives the old pmm's answers, checked against tests/golden/judge.json (design doc 6.2). A person
//! is any ordered key: the golden file uses the old (root, folder) pairs, the app uses `persons.id`.

use std::cmp::Ordering;
use std::collections::HashMap;
use std::hash::Hash;

use pmm_core::config::LookupSettings;

/// A file's most alike person: how alike (cosine), and the pair of faces that was most alike.
#[derive(Debug, Clone, PartialEq)]
pub struct FaceRow<P> {
    pub person: P,
    pub score: f64,
    /// the face in the file to sort
    pub pre_face: Option<i64>,
    /// the person's face it is most alike to
    pub ref_face: Option<i64>,
}

/// How alike, as shown: 「高」, 「中」, or nothing for a person only a same file points to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Level {
    High,
    Mid,
    /// no face of the files is this person's (only files with the same content are)
    None,
    /// files without a face look as if taken where the person's were: a hint, wrong too often to count
    /// (never from [`judge`]; `SortIndex` adds these after its candidates)
    Scene,
}

impl Level {
    pub fn label(self) -> &'static str {
        match self {
            Level::High => "高",
            Level::Mid => "中",
            Level::None => "",
            Level::Scene => "場面",
        }
    }
}

/// One candidate person of a set of files.
#[derive(Debug, Clone, PartialEq)]
pub struct Cand<P> {
    pub person: P,
    pub level: Level,
    /// the files whose face is this person's (at least `mid`) or that have a same file in their folders
    pub n_files: usize,
    /// the files with a same file in this person's folders
    pub n_same: usize,
    /// the median likeness of this person's face files; `None` when only same files point here
    pub median: Option<f64>,
    /// the most alike pair of faces among this person's files
    pub pre_face: Option<i64>,
    pub ref_face: Option<i64>,
    /// `Level::Scene`: the most alike pictures or video frames (`frames.id`), the file's and the person's
    pub frames: Option<(i64, i64)>,
}

/// What [`judge`] says of a set of files.
#[derive(Debug, Clone, PartialEq)]
pub struct Judged<P> {
    /// up to 3, the most likely first
    pub cands: Vec<Cand<P>>,
    /// whether the top one is enough to offer the set as that person's
    pub has_candidate: bool,
}

fn median(scores: &mut [f64]) -> f64 {
    scores.sort_by(f64::total_cmp);
    let n = scores.len();
    if n % 2 == 1 {
        scores[n / 2]
    } else {
        (scores[n / 2 - 1] + scores[n / 2]) / 2.0
    }
}

/// The candidates of `files`. `rows` gives a file's most alike person; `same` the persons with a file of the
/// same content in their folders. A person counts the files whose face is theirs (at least `mid`) and the files
/// with a same file; a same file is certain, so it makes its person a candidate when that person leads.
///
/// The order: most files, then most same files, then the highest median, then the person. The top one makes a
/// candidate when it has 1 file of 1, or at least 2 and `folder_share` of the files with a face or a same file,
/// or any same file.
pub fn judge<P: Ord + Hash + Clone>(
    files: &[i64],
    rows: &HashMap<i64, FaceRow<P>>,
    same: &HashMap<i64, Vec<P>>,
    lookup: &LookupSettings,
) -> Judged<P> {
    let mut support: HashMap<&P, Vec<i64>> = HashMap::new();
    let mut scores: HashMap<&P, Vec<f64>> = HashMap::new();
    let mut pair: HashMap<&P, (f64, Option<i64>, Option<i64>)> = HashMap::new();
    let mut counted: Vec<i64> = Vec::new();
    for f in files {
        let Some(row) = rows.get(f) else { continue };
        counted.push(*f);
        if row.score >= lookup.mid {
            let s = support.entry(&row.person).or_default();
            if !s.contains(f) {
                s.push(*f);
            }
            scores.entry(&row.person).or_default().push(row.score);
            let best = pair.entry(&row.person).or_insert((-2.0, None, None));
            if row.score > best.0 {
                *best = (row.score, row.pre_face, row.ref_face);
            }
        }
    }
    let mut same_n: HashMap<&P, usize> = HashMap::new();
    for f in files {
        let Some(persons) = same.get(f) else { continue };
        counted.push(*f);
        for p in persons {
            let s = support.entry(p).or_default();
            if !s.contains(f) {
                s.push(*f);
            }
            *same_n.entry(p).or_default() += 1;
        }
    }
    let medians: HashMap<&P, f64> = scores.iter_mut().map(|(p, s)| (*p, median(s))).collect();
    let med = |p: &P| medians.get(p).copied().unwrap_or(-1.0);
    let n_same = |p: &P| same_n.get(p).copied().unwrap_or(0);

    let mut order: Vec<&P> = support.keys().copied().collect();
    order.sort_by(|a, b| {
        support[b]
            .len()
            .cmp(&support[a].len())
            .then(n_same(b).cmp(&n_same(a)))
            .then(med(b).partial_cmp(&med(a)).unwrap_or(Ordering::Equal))
            .then(a.cmp(b))
    });
    let cands: Vec<Cand<P>> = order
        .into_iter()
        .take(3)
        .map(|p| {
            let median = medians.get(p).copied();
            let (_, pre_face, ref_face) = pair.get(p).copied().unwrap_or((0.0, None, None));
            Cand {
                person: p.clone(),
                level: match median {
                    None => Level::None,
                    Some(m) if m >= lookup.high => Level::High,
                    Some(_) => Level::Mid,
                },
                n_files: support[p].len(),
                n_same: n_same(p),
                median,
                pre_face,
                ref_face,
                frames: None,
            }
        })
        .collect();
    counted.sort_unstable();
    counted.dedup();
    let base = counted.len();
    let need = if base == 1 {
        1.0
    } else {
        (lookup.folder_share * base as f64).max(2.0)
    };
    let has_candidate = cands
        .first()
        .is_some_and(|c| c.n_files as f64 >= need || c.n_same > 0);
    Judged {
        cands,
        has_candidate,
    }
}

/// `/` as `\`, without a trailing `\`.
fn norm(path: &str) -> String {
    path.replace('/', "\\").trim_end_matches('\\').to_owned()
}

/// Which root to sort (`(name, path)`, in the settings' order; the first that holds it) `path` is in, and the
/// path under it lower-cased with `\` and no trailing one (`""`: the root itself). `None` outside them all.
pub fn to_pre_rel(roots: &[(String, String)], path: &str) -> Option<(String, String)> {
    let low = norm(path).to_lowercase();
    roots.iter().find_map(|(name, root)| {
        let r = norm(root).to_lowercase();
        if low == r {
            Some((name.clone(), String::new()))
        } else {
            low.strip_prefix(&r)
                .and_then(|rest| rest.strip_prefix('\\'))
                .map(|rest| (name.clone(), rest.to_owned()))
        }
    })
}

/// The absolute path of a folder key from [`to_pre_rel`] (the part under the root stays lower-cased; Windows
/// paths ignore case).
pub fn folder_path(roots: &[(String, String)], key: &(String, String)) -> Option<String> {
    let (_, root) = roots.iter().find(|(name, _)| *name == key.0)?;
    let base = norm(root);
    Some(if key.1.is_empty() {
        base
    } else {
        format!("{base}\\{}", key.1)
    })
}

/// The next folder after `current` (in path order, wrapping round) among `folders` (the keys of the folders
/// holding files to sort, sorted) for which `is_candidate` holds, as an absolute path. From outside the roots,
/// or with no `current`, the first one. `None` when no folder is a candidate.
pub fn next_candidate_folder(
    roots: &[(String, String)],
    folders: &[(String, String)],
    is_candidate: impl Fn(&(String, String)) -> bool,
    current: Option<&str>,
) -> Option<String> {
    let here = current.and_then(|c| to_pre_rel(roots, c));
    let cands: Vec<&(String, String)> = folders.iter().filter(|k| is_candidate(k)).collect();
    let first = *cands.first()?;
    let next = cands
        .iter()
        .find(|k| here.as_ref().is_none_or(|h| **k > h))
        .copied()
        .unwrap_or(first);
    folder_path(roots, next)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(root: &str, rel: &str) -> (String, String) {
        (root.to_owned(), rel.to_owned())
    }

    fn roots() -> Vec<(String, String)> {
        vec![
            key("Pre", "X:\\Media\\Pre\\"),
            key("Pre2", "\\\\srv\\share\\pre2"),
        ]
    }

    #[test]
    fn to_pre_rel_lower_cases_the_part_under_the_root() {
        let r = roots();
        assert_eq!(to_pre_rel(&r, "x:/media/pre"), Some(key("Pre", "")));
        assert_eq!(
            to_pre_rel(&r, "X:\\Media\\PRE\\A\\B.jpg"),
            Some(key("Pre", "a\\b.jpg"))
        );
        assert_eq!(
            to_pre_rel(&r, "\\\\SRV\\share\\Pre2\\Ä\\"),
            Some(key("Pre2", "ä"))
        );
        assert_eq!(to_pre_rel(&r, "X:\\Media\\Prefix\\a"), None);
        assert_eq!(to_pre_rel(&r, "X:\\Media"), None);
    }

    #[test]
    fn next_candidate_folder_steps_in_path_order_and_wraps() {
        let r = roots();
        let folders = vec![
            key("Pre", "a"),
            key("Pre", "b"),
            key("Pre", "c"),
            key("Pre2", "x"),
        ];
        let cand = |k: &(String, String)| k.1 != "b";
        let next = |cur: Option<&str>| next_candidate_folder(&r, &folders, cand, cur);
        assert_eq!(next(None).as_deref(), Some("X:\\Media\\Pre\\a"));
        assert_eq!(
            next(Some("X:\\Media\\Pre\\A")).as_deref(),
            Some("X:\\Media\\Pre\\c")
        );
        assert_eq!(
            next(Some("X:\\Media\\Pre\\b")).as_deref(),
            Some("X:\\Media\\Pre\\c")
        );
        assert_eq!(
            next(Some("X:\\Media\\Pre\\c")).as_deref(),
            Some("\\\\srv\\share\\pre2\\x")
        );
        assert_eq!(
            next(Some("\\\\srv\\share\\pre2\\x")).as_deref(),
            Some("X:\\Media\\Pre\\a")
        );
        assert_eq!(
            next(Some("D:\\elsewhere")).as_deref(),
            Some("X:\\Media\\Pre\\a")
        );
        assert_eq!(next_candidate_folder(&r, &folders, |_| false, None), None);
    }

    #[test]
    fn judge_works_with_any_person_key() {
        let lk = LookupSettings {
            high: 0.7,
            mid: 0.6,
            folder_share: 0.3,
            scene_min: 0.9,
        };
        let rows = HashMap::from([(
            1,
            FaceRow {
                person: 42_i64,
                score: 0.75,
                pre_face: Some(1),
                ref_face: Some(2),
            },
        )]);
        let j = judge(&[1, 2], &rows, &HashMap::new(), &lk);
        assert!(j.has_candidate);
        assert_eq!(j.cands[0].person, 42);
        assert_eq!(j.cands[0].level.label(), "高");
    }
}

//! What the watch window shows and moves (design doc 6.3, 6.4; the old pmm's `lookup/index.py` and
//! `lookup/view.py`): the files to sort kept in memory, the candidates of the folder or selection open in
//! Explorer, the next folder with a candidate, and the move of a view's files into a person's folder.
//!
//! The sorting places are the `unsorted` roots and the `sort` folders of the person roots. Paths are compared
//! by (root name, path under it lower-cased), as [`to_pre_rel`] gives them.

use std::collections::{HashMap, HashSet};

use rusqlite::Connection;

use pmm_core::config::{LookupSettings, RootKind, Settings};
use pmm_core::paths::join;
use pmm_db::sorting::{self, Candidate};
use pmm_fs::{Action, Item, Sidecar};

use crate::lookup::{Cand, FaceRow, judge, next_candidate_folder, to_pre_rel};

type Key = (String, String);

/// A person a file can go to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Person {
    pub id: i64,
    pub name: String,
    pub cover_face_id: Option<i64>,
    /// the absolute path of the primary folder; `None`: nowhere to move to
    pub dest: Option<String>,
}

/// What the open folder or selection is, for the window.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ViewKind {
    /// not in a sorting place
    Outside,
    /// in a sorting place, but no file to sort there (not scanned yet, or nothing left)
    Empty,
    /// files whose faces are not known yet, and none with a face
    NotAnalysed,
    Ready,
    /// not in a sorting place, but in (or under) a folder whose role the owner still has to decide
    /// (`needs_check`): it may become one
    Unchecked,
}

#[derive(Debug, Clone, PartialEq)]
pub struct View {
    pub kind: ViewKind,
    /// the folder under its root, or 「N 件を選択」
    pub title: String,
    /// the files a move takes
    pub files: Vec<i64>,
    pub cands: Vec<Cand<i64>>,
    pub has_candidate: bool,
    pub n_face: usize,
    pub n_faceless: usize,
    pub n_unanalysed: usize,
}

impl View {
    fn outside() -> View {
        View {
            kind: ViewKind::Outside,
            title: "振り分ける場所の外".to_owned(),
            files: Vec::new(),
            cands: Vec::new(),
            has_candidate: false,
            n_face: 0,
            n_faceless: 0,
            n_unanalysed: 0,
        }
    }
}

/// The files to sort and their candidates, read once from the database.
#[derive(Debug, Default)]
pub struct SortIndex {
    /// every root, as (name, path), in the settings' order
    roots: Vec<Key>,
    /// the sorting places: (unsorted root, "") and each sort folder's key
    places: Vec<Key>,
    files: HashMap<Key, i64>,
    paths: HashMap<i64, Key>,
    analysed: HashMap<i64, bool>,
    /// each file's most alike person by face, and every face row at least `mid` (for a single file)
    best: HashMap<i64, FaceRow<i64>>,
    rows: HashMap<i64, Vec<FaceRow<i64>>>,
    same: HashMap<i64, Vec<i64>>,
    under: HashMap<Key, Vec<i64>>,
    /// the folders holding files directly, in path order, and those whose own files make a candidate
    folders: Vec<Key>,
    candidate_folders: HashSet<Key>,
    /// each folder's files directly in it, and its path under the root as the disk spells it
    direct: HashMap<Key, Vec<i64>>,
    dir_names: HashMap<Key, String>,
    /// the files the owner passed over (`skip`): never "has candidates"
    skipped: HashSet<i64>,
    /// the folders whose role the owner still has to decide, lower-cased, with their path as the disk spells it
    unchecked: Vec<(Key, String)>,
    persons: HashMap<i64, Person>,
    lookup: Option<LookupSettings>,
}

/// A folder holding files to sort directly (the sorting screen's tree).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlaceFolder {
    pub key: Key,
    /// the sorting place it is in
    pub place: Key,
    /// its path under the root, as the disk spells it
    pub rel: String,
    pub n_files: usize,
    pub has_candidate: bool,
}

impl SortIndex {
    pub fn load(conn: &Connection, settings: &Settings) -> rusqlite::Result<SortIndex> {
        let unsorted: Vec<String> = settings
            .roots
            .iter()
            .filter(|r| r.kind == RootKind::Unsorted)
            .map(|r| r.name.clone())
            .collect();
        let files = sorting::files_to_sort(conn, &unsorted)?;
        let mut places: Vec<Key> = unsorted
            .iter()
            .map(|r| (r.clone(), String::new()))
            .collect();
        places.extend(
            sorting::sort_folders(conn)?
                .into_iter()
                .map(|(r, d)| (r, d.to_lowercase())),
        );
        let persons = sorting::persons(conn)?
            .into_iter()
            .map(|p| {
                let dest = p
                    .primary
                    .as_ref()
                    .and_then(|(root, rel)| settings.root(root).map(|r| join(&r.path, rel)));
                (
                    p.id,
                    Person {
                        id: p.id,
                        name: p.name,
                        cover_face_id: p.cover_face_id,
                        dest,
                    },
                )
            })
            .collect();
        let roots = settings
            .roots
            .iter()
            .map(|r| (r.name.clone(), r.path.clone()))
            .collect();
        let mut ix = SortIndex::build(
            roots,
            places,
            files
                .into_iter()
                .map(|f| (f.id, f.root, f.rel_path, f.analysed))
                .collect(),
            sorting::candidates(conn)?,
            persons,
            settings.lookup,
        );
        ix.set_skipped(pmm_db::verdicts::skipped(conn)?);
        ix.set_unchecked(sorting::unchecked_folders(conn)?);
        Ok(ix)
    }

    /// The folders (root, rel_dir) whose role the owner still has to decide.
    pub fn set_unchecked(&mut self, folders: Vec<Key>) {
        self.unchecked = folders
            .into_iter()
            .map(|(root, rel)| {
                let rel = rel.replace('/', "\\");
                ((root, rel.to_lowercase()), rel)
            })
            .collect();
    }

    /// The view of `folder` when it is in no sorting place: [`ViewKind::Unchecked`] in or under a folder
    /// still to check (the deepest), [`ViewKind::Outside`] otherwise.
    fn outside_view(&self, folder: Option<&str>) -> View {
        let Some(key) = folder.and_then(|f| to_pre_rel(&self.roots, f)) else {
            return View::outside();
        };
        let found = self
            .unchecked
            .iter()
            .filter(|((root, rel), _)| {
                *root == key.0
                    && (rel.is_empty()
                        || key.1 == *rel
                        || key
                            .1
                            .strip_prefix(rel.as_str())
                            .is_some_and(|r| r.starts_with('\\')))
            })
            .max_by_key(|((_, rel), _)| rel.len());
        match found {
            Some(((root, _), spelled)) => View {
                kind: ViewKind::Unchecked,
                title: if spelled.is_empty() {
                    root.clone()
                } else {
                    format!("{root}\\{spelled}")
                },
                ..View::outside()
            },
            None => View::outside(),
        }
    }

    /// The sorting place key (root, path under it lower-cased) of the folder at `path`, if it is in a sorting
    /// place.
    pub fn folder_key(&self, path: &str) -> Option<Key> {
        self.place_key(path)
    }

    /// The files passed over; the folders' "has candidates" is judged again without them.
    pub fn set_skipped(&mut self, skipped: HashSet<i64>) {
        self.skipped = skipped;
        self.judge_folders();
    }

    fn judge_folders(&mut self) {
        let Some(lookup) = self.lookup else {
            return;
        };
        self.candidate_folders = self
            .folders
            .iter()
            .filter(|k| {
                let files: Vec<i64> = self.direct[*k]
                    .iter()
                    .copied()
                    .filter(|f| !self.skipped.contains(f))
                    .collect();
                judge(&files, &self.best, &self.same, &lookup).has_candidate
            })
            .cloned()
            .collect();
    }

    /// The index of `files` (id, root, rel_path, analysed) with their candidates.
    pub fn build(
        roots: Vec<Key>,
        places: Vec<Key>,
        files: Vec<(i64, String, String, bool)>,
        candidates: Vec<Candidate>,
        persons: HashMap<i64, Person>,
        lookup: LookupSettings,
    ) -> SortIndex {
        let mut ix = SortIndex {
            roots,
            places,
            persons,
            lookup: Some(lookup),
            ..SortIndex::default()
        };
        let mut direct: HashMap<Key, Vec<i64>> = HashMap::new();
        for (id, root, rel, analysed) in files {
            let rel = rel.replace('/', "\\");
            let low = rel.to_lowercase();
            ix.analysed.insert(id, analysed);
            let mut i = low.rfind('\\');
            let dir_key = (
                root.clone(),
                i.map_or(String::new(), |i| low[..i].to_owned()),
            );
            // lower-casing keeps the byte offsets of the path's separators for the names Windows folds
            // alike; the name is only shown, so a rare mismatch falls back to the lower-cased one
            let spelled = rel
                .rfind('\\')
                .map_or(String::new(), |j| rel[..j].to_owned());
            let shown = if spelled.to_lowercase() == dir_key.1 {
                spelled
            } else {
                dir_key.1.clone()
            };
            ix.dir_names.entry(dir_key.clone()).or_insert(shown);
            direct.entry(dir_key).or_default().push(id);
            ix.paths.insert(id, (root.clone(), rel));
            while let Some(at) = i {
                ix.under
                    .entry((root.clone(), low[..at].to_owned()))
                    .or_default()
                    .push(id);
                i = low[..at].rfind('\\');
            }
            ix.under
                .entry((root.clone(), String::new()))
                .or_default()
                .push(id);
            ix.files.insert((root, low), id);
        }
        for c in candidates {
            if !ix.analysed.contains_key(&c.file_id) {
                continue;
            }
            if c.via == "same_content" {
                ix.same.entry(c.file_id).or_default().push(c.person_id);
                continue;
            }
            let row = FaceRow {
                person: c.person_id,
                score: c.score,
                pre_face: c.q_face_id,
                ref_face: c.ref_face_id,
            };
            if c.score >= lookup.mid {
                ix.rows.entry(c.file_id).or_default().push(row.clone());
            }
            ix.best.entry(c.file_id).or_insert(row);
        }
        let mut folders: Vec<Key> = direct.keys().cloned().collect();
        folders.sort();
        ix.folders = folders;
        ix.direct = direct;
        ix.judge_folders();
        ix
    }

    /// The sorting places, as (key, what to call it): an `unsorted` root by its name, a `sort` folder by its
    /// root and path.
    pub fn places(&self) -> Vec<(Key, String)> {
        self.places
            .iter()
            .map(|k| {
                let name = if k.1.is_empty() {
                    k.0.clone()
                } else {
                    let rel = self.dir_names.get(k).unwrap_or(&k.1);
                    format!("{}\\{rel}", k.0)
                };
                (k.clone(), name)
            })
            .collect()
    }

    /// The place `key` is in.
    fn place_of(&self, key: &Key) -> Option<Key> {
        self.places
            .iter()
            .filter(|(root, rel)| {
                *root == key.0
                    && (rel.is_empty()
                        || key.1 == *rel
                        || key
                            .1
                            .strip_prefix(rel.as_str())
                            .is_some_and(|r| r.starts_with('\\')))
            })
            // the deepest: a sort folder inside an unsorted root is its own place
            .max_by_key(|(_, rel)| rel.len())
            .cloned()
    }

    /// The folders holding files to sort directly, in path order.
    pub fn place_folders(&self) -> Vec<PlaceFolder> {
        self.folders
            .iter()
            .filter_map(|k| {
                Some(PlaceFolder {
                    key: k.clone(),
                    place: self.place_of(k)?,
                    rel: self
                        .dir_names
                        .get(k)
                        .cloned()
                        .unwrap_or_else(|| k.1.clone()),
                    n_files: self.direct[k].len(),
                    has_candidate: self.candidate_folders.contains(k),
                })
            })
            .collect()
    }

    /// The view of the files directly in folder `key` (the sorting screen's), titled `title`.
    pub fn folder_view(&self, key: &Key, title: &str) -> View {
        let Some(lookup) = self.lookup else {
            return View::outside();
        };
        let files = self.direct.get(key).cloned().unwrap_or_default();
        let mut view = View {
            kind: ViewKind::Ready,
            title: title.to_owned(),
            files,
            ..View::outside()
        };
        if view.files.is_empty() {
            view.kind = ViewKind::Empty;
            return view;
        }
        view.n_face = view.files.iter().filter(|f| self.has_face(**f)).count();
        view.n_unanalysed = view.files.iter().filter(|f| !self.analysed(**f)).count();
        view.n_faceless = view.files.len() - view.n_face - view.n_unanalysed;
        if view.n_face == 0 && view.n_unanalysed > 0 {
            view.kind = ViewKind::NotAnalysed;
            return view;
        }
        view.cands = judge(&view.files, &self.best, &self.same, &lookup).cands;
        view.has_candidate = self.candidate_folders.contains(key);
        view
    }

    pub fn analysed(&self, file: i64) -> bool {
        self.analysed.get(&file).copied().unwrap_or(false)
    }

    /// The file has a face that was matched against the persons.
    pub fn has_face(&self, file: i64) -> bool {
        self.best.contains_key(&file)
    }

    pub fn is_skipped(&self, file: i64) -> bool {
        self.skipped.contains(&file)
    }

    /// The file alone makes a candidate (a face at least `mid`, or a same file), and was not passed over.
    pub fn file_has_candidate(&self, file: i64) -> bool {
        !self.skipped.contains(&file)
            && (self.rows.contains_key(&file) || self.same.contains_key(&file))
    }

    /// The file's path under its root.
    pub fn rel_path(&self, file: i64) -> Option<&str> {
        self.paths.get(&file).map(|(_, rel)| rel.as_str())
    }

    /// The next (or, not `forward`, the previous) folder with a candidate after `current`, wrapping round.
    pub fn step_folder(&self, current: Option<&Key>, forward: bool) -> Option<Key> {
        let cands: Vec<&Key> = self
            .folders
            .iter()
            .filter(|k| self.candidate_folders.contains(*k))
            .collect();
        let pick = if forward {
            cands
                .iter()
                .find(|k| current.is_none_or(|c| **k > c))
                .or(cands.first())
        } else {
            cands
                .iter()
                .rev()
                .find(|k| current.is_none_or(|c| **k < c))
                .or(cands.last())
        };
        pick.map(|k| (*k).clone())
    }

    pub fn person(&self, id: i64) -> Option<&Person> {
        self.persons.get(&id)
    }

    /// How many files there are to sort.
    pub fn len(&self) -> usize {
        self.paths.len()
    }

    pub fn is_empty(&self) -> bool {
        self.paths.is_empty()
    }

    /// The sorting place key of `path`, if it is in one.
    fn place_key(&self, path: &str) -> Option<Key> {
        let key = to_pre_rel(&self.roots, path)?;
        let inside = self.places.iter().any(|(root, rel)| {
            *root == key.0
                && (rel.is_empty()
                    || key.1 == *rel
                    || key
                        .1
                        .strip_prefix(rel.as_str())
                        .is_some_and(|r| r.starts_with('\\')))
        });
        inside.then_some(key)
    }

    /// The files at `key`: the file itself, or everything under the folder.
    fn at(&self, key: &Key) -> Vec<i64> {
        match self.files.get(key) {
            Some(id) => vec![*id],
            None => self.under.get(key).cloned().unwrap_or_default(),
        }
    }

    /// The view of the folder open in Explorer (its files and subfolders) or, when something is selected, of the
    /// selection.
    pub fn view(&self, folder: Option<&str>, selected: &[String]) -> View {
        let Some(lookup) = self.lookup else {
            return View::outside();
        };
        let (files, title) = if selected.is_empty() {
            let Some(key) = folder.and_then(|f| self.place_key(f)) else {
                return self.outside_view(folder);
            };
            let root_path = &self
                .roots
                .iter()
                .find(|(n, _)| *n == key.0)
                .expect("a root")
                .1;
            let f = folder.unwrap_or_default().replace('/', "\\");
            let base = root_path.replace('/', "\\");
            let under = f
                .get(base.trim_end_matches('\\').len()..)
                .unwrap_or("")
                .trim_matches('\\')
                .to_owned();
            (
                self.at(&key),
                if under.is_empty() {
                    key.0.clone()
                } else {
                    under
                },
            )
        } else {
            let keys: Vec<Key> = selected.iter().filter_map(|s| self.place_key(s)).collect();
            if keys.is_empty() {
                return self.outside_view(folder);
            }
            let mut files: Vec<i64> = keys.iter().flat_map(|k| self.at(k)).collect();
            files.sort_unstable();
            files.dedup();
            (files, format!("{} 件を選択", selected.len()))
        };
        let mut view = View {
            kind: ViewKind::Ready,
            title,
            files,
            ..View::outside()
        };
        if view.files.is_empty() {
            view.kind = ViewKind::Empty;
            return view;
        }
        view.n_face = view
            .files
            .iter()
            .filter(|f| self.best.contains_key(f))
            .count();
        view.n_unanalysed = view
            .files
            .iter()
            .filter(|f| !self.analysed.get(f).copied().unwrap_or(false))
            .count();
        view.n_faceless = view.files.len() - view.n_face - view.n_unanalysed;
        if view.n_face == 0 && view.n_unanalysed > 0 {
            view.kind = ViewKind::NotAnalysed;
            return view;
        }
        if view.files.len() == 1 && !selected.is_empty() {
            // one selected file: each person its faces or a same file point to (the old pmm's view_for)
            let f = view.files[0];
            let same = self.same.get(&f).cloned().unwrap_or_default();
            let rows = self.rows.get(&f).cloned().unwrap_or_default();
            let mut cands: Vec<Cand<i64>> = Vec::new();
            for p in &same {
                let r = rows.iter().find(|r| r.person == *p);
                cands.push(one(*p, r, 1, &lookup));
            }
            for r in rows.iter().filter(|r| !same.contains(&r.person)) {
                cands.push(one(r.person, Some(r), 0, &lookup));
            }
            cands.truncate(3);
            view.has_candidate = !cands.is_empty();
            view.cands = cands;
        } else {
            let j = judge(&view.files, &self.best, &self.same, &lookup);
            view.cands = j.cands;
            view.has_candidate = j.has_candidate;
        }
        view
    }

    /// The next folder (in path order, wrapping round) whose own files make a candidate, as an absolute path.
    pub fn next_folder(&self, current: Option<&str>) -> Option<String> {
        next_candidate_folder(
            &self.roots,
            &self.folders,
            |k| self.candidate_folders.contains(k),
            current,
        )
    }

    /// The absolute path of a file to sort.
    pub fn path_of(&self, file_id: i64) -> Option<String> {
        let (root, rel) = self.paths.get(&file_id)?;
        let (_, path) = self.roots.iter().find(|(n, _)| n == root)?;
        Some(join(path, rel))
    }

    /// What moving `files` into `person`'s folder takes, for `pmm_fs::plan_moves`: each file with its
    /// `sidecars` (parent id, id, root, rel_path, as `pmm_db::sorting::sidecars` reads them). Err: why it cannot.
    pub fn sort_items(
        &self,
        files: &[i64],
        person: i64,
        sidecars: &[(i64, i64, String, String)],
    ) -> Result<Vec<Item>, String> {
        let p = self
            .persons
            .get(&person)
            .ok_or_else(|| "その人物は記録にありません".to_owned())?;
        let dest = p
            .dest
            .clone()
            .ok_or_else(|| format!("{} には移す先のフォルダがありません", p.name))?;
        Ok(self.items_to(files, &dest, sidecars))
    }

    /// The persons a file can go to (those with a folder) whose name holds `query` (case ignored), by name.
    pub fn persons_matching(&self, query: &str) -> Vec<&Person> {
        let q = query.trim().to_lowercase();
        let mut found: Vec<&Person> = self
            .persons
            .values()
            .filter(|p| p.dest.is_some() && p.name.to_lowercase().contains(&q))
            .collect();
        found.sort_by(|a, b| a.name.cmp(&b.name).then(a.id.cmp(&b.id)));
        found
    }

    /// What moving `files` (with their `sidecars`, as for [`SortIndex::sort_items`]) into the folder `dest` (an
    /// absolute path; made when missing) takes.
    pub fn items_to(
        &self,
        files: &[i64],
        dest: &str,
        sidecars: &[(i64, i64, String, String)],
    ) -> Vec<Item> {
        let abs = |root: &str, rel: &str| {
            self.roots
                .iter()
                .find(|(n, _)| n == root)
                .map(|(_, path)| join(path, rel))
        };
        files
            .iter()
            .filter_map(|f| {
                Some(Item {
                    action: Action::Move,
                    file_id: Some(*f),
                    src: self.path_of(*f)?,
                    dst_dir: dest.to_owned(),
                    sidecars: sidecars
                        .iter()
                        .filter(|(parent, ..)| parent == f)
                        .filter_map(|(_, id, root, rel)| {
                            Some(Sidecar {
                                file_id: Some(*id),
                                src: abs(root, rel)?,
                            })
                        })
                        .collect(),
                })
            })
            .collect()
    }

    /// The absolute path of root `root`.
    pub fn root_path(&self, root: &str) -> Option<&str> {
        self.roots
            .iter()
            .find(|(n, _)| n == root)
            .map(|(_, p)| p.as_str())
    }
}

/// A candidate of a single file: `n_same` 1 when a same file points to the person.
fn one(
    person: i64,
    row: Option<&FaceRow<i64>>,
    n_same: usize,
    lookup: &LookupSettings,
) -> Cand<i64> {
    use crate::lookup::Level;
    Cand {
        person,
        level: match row {
            None => Level::None,
            Some(r) if r.score >= lookup.high => Level::High,
            Some(_) => Level::Mid,
        },
        n_files: 1,
        n_same,
        median: row.map(|r| r.score),
        pre_face: row.and_then(|r| r.pre_face),
        ref_face: row.and_then(|r| r.ref_face),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LK: LookupSettings = LookupSettings {
        high: 0.7,
        mid: 0.6,
        folder_share: 0.3,
        scene_min: 0.9,
    };

    fn key(a: &str, b: &str) -> Key {
        (a.to_owned(), b.to_owned())
    }

    fn cand(file_id: i64, rank: i64, person_id: i64, score: f64, via: &str) -> Candidate {
        Candidate {
            file_id,
            rank,
            person_id,
            score,
            via: via.to_owned(),
            q_face_id: Some(file_id * 10),
            ref_face_id: Some(person_id * 100),
        }
    }

    /// Pre\撮影 (1, 2, 3: person 1 twice, person 2 once), Pre\撮影\下 (4: no face), Pre\別 (5: a same file of
    /// person 2), Pre\未 (6: not analysed), and the sort folder 人物別\箱 (7: person 1).
    fn index() -> SortIndex {
        let f = |id: i64, root: &str, rel: &str, done: bool| {
            (id, root.to_owned(), rel.to_owned(), done)
        };
        let persons = HashMap::from([
            (
                1,
                Person {
                    id: 1,
                    name: "山田".into(),
                    cover_face_id: None,
                    dest: Some("X:\\人物別\\山田".into()),
                },
            ),
            (
                2,
                Person {
                    id: 2,
                    name: "佐藤".into(),
                    cover_face_id: None,
                    dest: None,
                },
            ),
        ]);
        SortIndex::build(
            vec![key("人物別", "X:\\人物別"), key("Pre", "X:\\Pre\\")],
            vec![key("Pre", ""), key("人物別", "箱")],
            vec![
                f(1, "Pre", "撮影\\A.jpg", true),
                f(2, "Pre", "撮影\\b.jpg", true),
                f(3, "Pre", "撮影\\c.jpg", true),
                f(4, "Pre", "撮影\\下\\d.jpg", true),
                f(5, "Pre", "別\\e.jpg", true),
                f(6, "Pre", "未\\f.jpg", false),
                f(7, "人物別", "箱\\g.jpg", true),
            ],
            vec![
                cand(1, 1, 1, 0.8, "face"),
                cand(1, 2, 2, 0.65, "face"),
                cand(2, 1, 1, 0.75, "face"),
                cand(3, 1, 2, 0.62, "face"),
                cand(5, 1, 2, 1.0, "same_content"),
                cand(7, 1, 1, 0.9, "face"),
            ],
            persons,
            LK,
        )
    }

    #[test]
    fn a_folder_view_takes_its_tree_and_judges_it() {
        let ix = index();
        assert_eq!(ix.len(), 7);
        let v = ix.view(Some("x:\\pre\\撮影"), &[]);
        assert_eq!(v.kind, ViewKind::Ready);
        assert_eq!(v.title, "撮影");
        assert_eq!(v.files, [1, 2, 3, 4]);
        assert_eq!((v.n_face, v.n_faceless, v.n_unanalysed), (3, 1, 0));
        assert!(v.has_candidate);
        assert_eq!(v.cands.iter().map(|c| c.person).collect::<Vec<_>>(), [1, 2]);
        assert_eq!(v.cands[0].n_files, 2);

        let root = ix.view(Some("X:\\Pre"), &[]);
        assert_eq!(root.title, "Pre");
        assert_eq!(root.files.len(), 6);
        assert_eq!(
            ix.view(Some("X:\\Pre\\未"), &[]).kind,
            ViewKind::NotAnalysed
        );
        assert_eq!(ix.view(Some("X:\\Pre\\空"), &[]).kind, ViewKind::Empty);
    }

    #[test]
    fn only_the_sorting_places_are_inside() {
        let ix = index();
        assert_eq!(ix.view(Some("X:\\人物別"), &[]).kind, ViewKind::Outside);
        assert_eq!(
            ix.view(Some("X:\\人物別\\山田"), &[]).kind,
            ViewKind::Outside
        );
        assert_eq!(
            ix.view(Some("X:\\人物別\\箱x"), &[]).kind,
            ViewKind::Outside
        );
        assert_eq!(ix.view(Some("D:\\elsewhere"), &[]).kind, ViewKind::Outside);
        assert_eq!(ix.view(None, &[]).kind, ViewKind::Outside);
        let sort = ix.view(Some("X:\\人物別\\箱"), &[]);
        assert_eq!(
            (sort.kind, sort.files.as_slice()),
            (ViewKind::Ready, &[7][..])
        );
    }

    #[test]
    fn a_folder_still_to_check_says_so() {
        let mut ix = index();
        ix.set_unchecked(vec![
            ("人物別".into(), "未定".into()),
            ("人物別".into(), "未定\\Box".into()),
            // a sorting place stays one
            ("Pre".into(), String::new()),
        ]);
        let v = ix.view(Some("X:\\人物別\\未定"), &[]);
        assert_eq!(
            (v.kind, v.title.as_str()),
            (ViewKind::Unchecked, "人物別\\未定")
        );
        // inside one: the deepest
        let v = ix.view(Some("x:\\人物別\\未定\\box\\下"), &[]);
        assert_eq!(
            (v.kind, v.title.as_str()),
            (ViewKind::Unchecked, "人物別\\未定\\Box")
        );
        // selected there too
        let v = ix.view(
            Some("X:\\人物別\\未定"),
            &["X:\\人物別\\未定\\a.jpg".to_owned()],
        );
        assert_eq!(v.kind, ViewKind::Unchecked);
        // only starts like it, or elsewhere
        assert_eq!(
            ix.view(Some("X:\\人物別\\未定x"), &[]).kind,
            ViewKind::Outside
        );
        assert_eq!(ix.view(Some("X:\\人物別"), &[]).kind, ViewKind::Outside);
        assert_eq!(ix.view(Some("X:\\Pre\\撮影"), &[]).kind, ViewKind::Ready);
    }

    #[test]
    fn a_single_selected_file_lists_each_person() {
        let ix = index();
        let v = ix.view(Some("X:\\Pre\\撮影"), &["X:\\Pre\\撮影\\a.JPG".to_owned()]);
        assert_eq!(v.title, "1 件を選択");
        assert_eq!(v.files, [1]);
        let got: Vec<(i64, &str)> = v
            .cands
            .iter()
            .map(|c| (c.person, c.level.label()))
            .collect();
        assert_eq!(got, [(1, "高"), (2, "中")]);
        // a same file: the person is a candidate without a face level
        let same = ix.view(None, &["X:\\Pre\\別\\e.jpg".to_owned()]);
        assert!(same.has_candidate);
        assert_eq!((same.cands[0].person, same.cands[0].n_same), (2, 1));
        // selected outside: outside
        assert_eq!(
            ix.view(None, &["D:\\x.jpg".to_owned()]).kind,
            ViewKind::Outside
        );
    }

    #[test]
    fn the_next_folder_with_a_candidate() {
        let ix = index();
        // in path order ("Pre" < "人物別", 別 < 撮影); 撮影\下 (no face) and 未 (not analysed) are passed over
        assert_eq!(ix.next_folder(None).as_deref(), Some("X:\\Pre\\別"));
        assert_eq!(
            ix.next_folder(Some("X:\\Pre\\別")).as_deref(),
            Some("X:\\Pre\\撮影")
        );
        assert_eq!(
            ix.next_folder(Some("X:\\Pre\\撮影")).as_deref(),
            Some("X:\\人物別\\箱")
        );
        assert_eq!(
            ix.next_folder(Some("X:\\人物別\\箱")).as_deref(),
            Some("X:\\Pre\\別")
        );
    }

    #[test]
    fn the_sorting_screens_folders_and_their_views() {
        let ix = index();
        let got: Vec<(String, String, usize, bool)> = ix
            .place_folders()
            .into_iter()
            .map(|f| {
                (
                    f.place.0.clone() + "|" + &f.place.1,
                    f.rel,
                    f.n_files,
                    f.has_candidate,
                )
            })
            .collect();
        assert_eq!(
            got,
            [
                ("Pre|".to_owned(), "別".to_owned(), 1, true),
                ("Pre|".into(), "撮影".into(), 3, true),
                ("Pre|".into(), "撮影\\下".into(), 1, false),
                ("Pre|".into(), "未".into(), 1, false),
                ("人物別|箱".into(), "箱".into(), 1, true),
            ]
        );
        assert_eq!(
            ix.places()
                .iter()
                .map(|(_, n)| n.as_str())
                .collect::<Vec<_>>(),
            ["Pre", "人物別\\箱"]
        );
        // only the folder's own files (not 撮影\下)
        let v = ix.folder_view(&key("Pre", "撮影"), "撮影");
        assert_eq!(v.files, [1, 2, 3]);
        assert!(v.has_candidate);
        assert_eq!(v.cands[0].person, 1);
        assert!(ix.file_has_candidate(1) && !ix.file_has_candidate(4));
        assert_eq!(ix.rel_path(1), Some("撮影\\A.jpg"));
    }

    #[test]
    fn a_folder_passed_over_has_no_candidate_and_j_k_go_round() {
        let mut ix = index();
        let (bes, sat, hako) = (key("Pre", "別"), key("Pre", "撮影"), key("人物別", "箱"));
        assert_eq!(ix.step_folder(None, true), Some(bes.clone()));
        assert_eq!(ix.step_folder(Some(&bes), true), Some(sat.clone()));
        assert_eq!(
            ix.step_folder(Some(&hako), true),
            Some(bes.clone()),
            "round"
        );
        assert_eq!(
            ix.step_folder(Some(&bes), false),
            Some(hako.clone()),
            "round back"
        );
        // from a folder without a candidate
        assert_eq!(
            ix.step_folder(Some(&key("Pre", "撮影\\下")), false),
            Some(sat.clone())
        );

        ix.set_skipped(HashSet::from([1, 2, 3]));
        assert_eq!(ix.step_folder(Some(&bes), true), Some(hako));
        let v = ix.folder_view(&sat, "撮影");
        assert!(!v.has_candidate, "passed over");
        assert_eq!(v.cands[0].person, 1, "the candidates are still shown");
        assert!(ix.is_skipped(1) && !ix.file_has_candidate(1));
    }

    #[test]
    fn sort_items_take_the_sidecars_and_need_a_folder() {
        let ix = index();
        let side = vec![(1, 9, "Pre".to_owned(), "撮影\\A.jpg.xmp".to_owned())];
        let items = ix.sort_items(&[1, 2], 1, &side).unwrap();
        assert_eq!(items.len(), 2);
        assert_eq!(items[0].src, "X:\\Pre\\撮影\\A.jpg");
        assert_eq!(items[0].dst_dir, "X:\\人物別\\山田");
        assert_eq!(items[0].sidecars[0].src, "X:\\Pre\\撮影\\A.jpg.xmp");
        assert!(items[1].sidecars.is_empty());
        assert!(ix.sort_items(&[1], 2, &[]).unwrap_err().contains("佐藤"));
        assert!(ix.sort_items(&[1], 3, &[]).is_err());
        // into any folder (a new person's)
        let new = ix.items_to(&[2], "X:\\人物別\\女優\\新人", &[]);
        assert_eq!(new[0].dst_dir, "X:\\人物別\\女優\\新人");
        assert_eq!(ix.root_path("人物別"), Some("X:\\人物別"));
    }

    #[test]
    fn persons_are_found_by_name_and_need_a_folder() {
        let ix = index();
        let names = |q: &str| {
            ix.persons_matching(q)
                .iter()
                .map(|p| p.name.clone())
                .collect::<Vec<_>>()
        };
        assert_eq!(names(""), ["山田"], "佐藤 has nowhere to go");
        assert_eq!(names("田"), ["山田"]);
        assert!(names("鈴").is_empty());
    }
}

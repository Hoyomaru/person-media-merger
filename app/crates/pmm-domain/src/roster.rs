//! Who is who, for the 人物 screen (design doc 6.3): each person with their category, the photos and videos in their
//! folders, and which of those are outliers; and the pairs of them that may be one person (the 統合候補 screen). Read
//! once into memory, so going from one person to the next reads nothing.
//!
//! Whose a file is follows match-people (`_read_files` in the worker): the nearest folder above it that is not a
//! content folder decides, and a person merged away counts as the one they were merged into.

use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};
use std::ops::Range;

use rusqlite::Connection;

use pmm_core::config::{RootKind, Settings};
use pmm_core::naming::name_key;
use pmm_db::people::{self, Media, Outlier, Owner, Person};
use pmm_db::verdicts::Says;

use crate::persons::person_name;

/// A photo or video of a person.
#[derive(Debug, Clone, PartialEq)]
pub struct Held {
    pub id: i64,
    pub root: String,
    pub rel_path: String,
    pub analysed: bool,
    /// it could not be analysed
    pub failed: bool,
    /// why it may be someone else's: an outlier the owner has not decided about
    pub outlier: Option<Outlier>,
}

/// The files of one folder.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Section {
    /// the folder below the person's primary folder (`""`: that folder itself), or a full `root\path` elsewhere
    pub title: String,
    /// which of [`Entry::files`]
    pub files: Range<usize>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Entry {
    pub id: i64,
    pub name: String,
    /// [`name_key`] of the name, for finding and ordering
    key: String,
    pub face: Option<i64>,
    /// the primary folder, as (root, rel_dir)
    pub primary: Option<(String, String)>,
    /// the folder the primary folder is in: its path, or the root's name for a person right under the root
    pub category: String,
    /// by folder (the primary one first), then by name
    pub files: Vec<Held>,
    pub sections: Vec<Section>,
    pub n_outliers: usize,
}

impl Entry {
    /// The person as one of two, with the face that stands for them.
    pub fn side(&self) -> Side {
        Side {
            id: self.id,
            name: self.name.clone(),
            home: self.primary.clone(),
            n_files: self.files.len(),
            faces: self.face.into_iter().collect(),
        }
    }
}

/// One of the two of a [`Pair`].
#[derive(Debug, Clone, PartialEq)]
pub struct Side {
    pub id: i64,
    pub name: String,
    /// their primary folder, as (root, rel_dir); of one merged away, a folder still there
    pub home: Option<(String, String)>,
    pub n_files: usize,
    /// their representative faces, the one most like the other person first
    pub faces: Vec<i64>,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Likeness {
    pub score: f64,
    /// of the `n_reps` representatives of the one with fewer, how many look like one of the other's
    pub n_matched: i64,
    pub n_reps: i64,
}

/// Two persons who may be one, or who were merged while some of what is `b`'s still waits to be moved.
#[derive(Debug, Clone, PartialEq)]
pub struct Pair {
    /// the one with more files; of two merged, the one who stays
    pub a: Side,
    pub b: Side,
    /// `None`: merged, the move waits
    pub likeness: Option<Likeness>,
}

impl Pair {
    /// The two ids, the lower first.
    pub fn key(&self) -> (i64, i64) {
        key(self.a.id, self.b.id)
    }
}

/// The one a merge keeps unless the owner says otherwise first: the one with more files (then the older).
pub fn keep_first(a: Side, b: Side) -> (Side, Side) {
    if (b.n_files, a.id) > (a.n_files, b.id) {
        (b, a)
    } else {
        (a, b)
    }
}

fn key(a: i64, b: i64) -> (i64, i64) {
    (a.min(b), a.max(b))
}

/// Every person with a folder, by name.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Roster {
    pub people: Vec<Entry>,
    /// those whose move waits, then the most alike first; not those the owner said are different people
    pub pairs: Vec<Pair>,
    /// each merged-away person, and who they are now
    pub merged: HashMap<i64, i64>,
}

/// What a [`Roster`] is made of, as read. Reading is quick, so the connection is free again before the rest.
pub struct Rows {
    persons: Vec<Person>,
    owners: Vec<Owner>,
    media: Vec<Media>,
    outliers: HashMap<i64, Outlier>,
    says: HashMap<(i64, i64), Says>,
    merged: HashMap<i64, i64>,
    merged_names: HashMap<i64, String>,
    pairs: Vec<people::Pair>,
    reps: HashMap<i64, Vec<i64>>,
    different: HashSet<(i64, i64)>,
}

pub fn read(conn: &Connection, settings: &Settings) -> rusqlite::Result<Rows> {
    let roots: Vec<String> = settings
        .roots
        .iter()
        .filter(|r| r.kind == RootKind::Person)
        .map(|r| r.name.clone())
        .collect();
    let mut owners = pmm_db::people::owners(conn)?;
    owners.retain(|o| roots.contains(&o.root));
    Ok(Rows {
        persons: pmm_db::people::persons(conn)?,
        owners,
        media: pmm_db::people::media(conn, &roots)?,
        outliers: pmm_db::people::outliers(conn)?,
        says: pmm_db::verdicts::members(conn)?,
        merged: pmm_db::verdicts::merged(conn)?,
        merged_names: people::merged_names(conn)?,
        pairs: people::pairs(conn)?,
        reps: people::reps(conn)?,
        different: pmm_db::verdicts::different(conn)?,
    })
}

fn parent(rel: &str) -> Option<&str> {
    if rel.is_empty() {
        return None;
    }
    Some(rel.rfind('\\').map_or("", |i| &rel[..i]))
}

/// How a folder is shown: `root\rel`, or the root's name alone.
fn full(root: &str, rel: &str) -> String {
    if rel.is_empty() {
        root.to_owned()
    } else {
        format!("{root}\\{rel}")
    }
}

impl Roster {
    pub fn load(conn: &Connection, settings: &Settings) -> rusqlite::Result<Roster> {
        Ok(Roster::new(read(conn, settings)?))
    }

    pub fn new(rows: Rows) -> Roster {
        let Rows {
            persons,
            owners,
            media,
            mut outliers,
            says,
            merged,
            merged_names,
            pairs,
            reps,
            different,
        } = rows;
        let stands = |p: i64| *merged.get(&p).unwrap_or(&p);
        let by_dir: HashMap<(&str, &str), usize> = owners
            .iter()
            .enumerate()
            .map(|(i, o)| ((o.root.as_str(), o.rel_dir.as_str()), i))
            .collect();
        // the primary folder is the person's own one: a merged-away person's is one more folder of theirs
        let mut primary: HashMap<i64, usize> = HashMap::new();
        let mut has_folder: HashMap<i64, usize> = HashMap::new();
        // of each merged-away person: a folder still there (their primary one if it is) and the files in all
        let mut away: HashMap<i64, (usize, usize)> = HashMap::new();
        for (i, o) in owners.iter().enumerate() {
            if let Some(p) = o.person {
                has_folder.entry(stands(p)).or_insert(i);
                if o.primary && stands(p) == p {
                    primary.insert(p, i);
                }
                if stands(p) != p {
                    let at = away.entry(p).or_insert((i, 0));
                    if o.primary {
                        at.0 = i;
                    }
                }
            }
        }
        // each folder's nearest deciding folder, looked up once
        let mut owner_of: HashMap<(&str, &str), Option<usize>> = HashMap::new();
        // person -> (deciding folder, file)
        let mut files: HashMap<i64, Vec<(usize, &Media)>> = HashMap::new();
        for m in &media {
            let dir = parent(&m.rel_path).unwrap_or("");
            let owner = *owner_of.entry((&m.root, dir)).or_insert_with(|| {
                let mut d = Some(dir);
                while let Some(at) = d {
                    if let Some(&i) = by_dir.get(&(m.root.as_str(), at)) {
                        return Some(i);
                    }
                    d = parent(at);
                }
                None
            });
            if let Some(i) = owner
                && let Some(p) = owners[i].person
            {
                files.entry(stands(p)).or_default().push((i, m));
                if let Some((_, n)) = away.get_mut(&p) {
                    *n += 1;
                }
            }
        }
        let mut people: Vec<Entry> = persons
            .into_iter()
            .filter(|p| has_folder.contains_key(&p.id))
            .map(|p| {
                let home = primary.get(&p.id).copied();
                let mine = files.remove(&p.id).unwrap_or_default();
                let is_outlier = |o: &Outlier, file: i64| {
                    stands(o.person) == p.id && !says.contains_key(&(file, p.id))
                };
                let (files, sections) = arrange(mine, &owners, home, |file| {
                    let mut o = outliers.remove(&file).filter(|o| is_outlier(o, file))?;
                    o.other = o.other.map(|(q, score)| (stands(q), score));
                    // merged with the one it looked more like: it is theirs
                    Some(o).filter(|o| o.other.is_none_or(|(q, _)| q != p.id))
                });
                let at = home.or_else(|| has_folder.get(&p.id).copied());
                let category = at.map_or(String::new(), |i| {
                    let o = &owners[i];
                    match parent(&o.rel_dir) {
                        Some(dir) if !dir.is_empty() => dir.to_owned(),
                        _ => o.root.clone(),
                    }
                });
                Entry {
                    id: p.id,
                    key: name_key(&p.name),
                    name: p.name,
                    face: p.face,
                    primary: home.map(|i| (owners[i].root.clone(), owners[i].rel_dir.clone())),
                    category,
                    n_outliers: files.iter().filter(|f| f.outlier.is_some()).count(),
                    files,
                    sections,
                }
            })
            .collect();
        people.sort_by(|a, b| (&a.key, &a.category, a.id).cmp(&(&b.key, &b.category, b.id)));
        let faces = |person: i64, first: Option<i64>| {
            let mut f = reps.get(&person).cloned().unwrap_or_default();
            if let Some(at) = f.iter().position(|id| Some(*id) == first) {
                f[..=at].rotate_right(1);
            }
            f
        };
        let place: HashMap<i64, usize> =
            people.iter().enumerate().map(|(i, p)| (p.id, i)).collect();
        let side = |person: i64, first: Option<i64>| {
            let p = &people[*place.get(&person)?];
            Some(Side {
                faces: faces(person, first),
                ..p.side()
            })
        };
        let mut wait: Vec<(i64, usize, usize)> =
            away.into_iter().map(|(p, (i, n))| (p, i, n)).collect();
        wait.sort();
        let mut found: Vec<Pair> = wait
            .into_iter()
            .filter_map(|(id, i, n)| {
                let mut a = side(stands(id), None)?;
                a.n_files = a.n_files.saturating_sub(n);
                let b = Side {
                    id,
                    name: merged_names.get(&id).cloned().unwrap_or_default(),
                    home: Some((owners[i].root.clone(), owners[i].rel_dir.clone())),
                    n_files: n,
                    faces: faces(id, None),
                };
                Some(Pair {
                    a,
                    b,
                    likeness: None,
                })
            })
            .collect();
        // two pairs may have become one by a merge: the most alike comes first
        let mut seen = HashSet::new();
        for p in pairs {
            let k = key(stands(p.a), stands(p.b));
            if k.0 == k.1 || different.contains(&k) || !seen.insert(k) {
                continue;
            }
            let (Some(a), Some(b)) = (side(stands(p.a), p.a_face), side(stands(p.b), p.b_face))
            else {
                continue;
            };
            let (a, b) = keep_first(a, b);
            found.push(Pair {
                a,
                b,
                likeness: Some(Likeness {
                    score: p.score,
                    n_matched: p.n_matched,
                    n_reps: p.n_reps,
                }),
            });
        }
        Roster {
            people,
            pairs: found,
            merged,
        }
    }

    /// The people whose name holds `text` (case and the way marks are composed ignored), as indexes.
    pub fn matching(&self, text: &str) -> Vec<usize> {
        let q = name_key(text.trim());
        (0..self.people.len())
            .filter(|&i| self.people[i].key.contains(&q))
            .collect()
    }
}

/// Puts a person's files in order and cuts them into their folders.
fn arrange(
    mine: Vec<(usize, &Media)>,
    owners: &[Owner],
    home: Option<usize>,
    mut outlier: impl FnMut(i64) -> Option<Outlier>,
) -> (Vec<Held>, Vec<Section>) {
    let mut mine: Vec<(usize, &str, &Media)> = mine
        .into_iter()
        .map(|(i, m)| (i, parent(&m.rel_path).unwrap_or(""), m))
        .collect();
    // owners come by root and path, so their number orders them; a folder comes before those below it
    mine.sort_by_cached_key(|(i, dir, m)| {
        let dirs: Vec<String> = dir.split('\\').map(name_key).collect();
        (
            Reverse(Some(*i) == home),
            *i,
            dirs,
            *dir,
            name_key(person_name("", &m.rel_path).as_str()),
            m.id,
        )
    });
    let mut files = Vec::with_capacity(mine.len());
    let mut sections: Vec<Section> = Vec::new();
    let mut last = None;
    for (n, (i, dir, m)) in mine.into_iter().enumerate() {
        if last != Some((i, dir)) {
            last = Some((i, dir));
            let o = &owners[i];
            let title = if Some(i) == home {
                // the deciding folder is at or above `dir`
                dir[o.rel_dir.len()..].trim_start_matches('\\').to_owned()
            } else {
                full(&o.root, dir)
            };
            sections.push(Section { title, files: n..n });
        }
        if let Some(s) = sections.last_mut() {
            s.files.end = n + 1;
        }
        files.push(Held {
            id: m.id,
            root: m.root.clone(),
            rel_path: m.rel_path.clone(),
            analysed: m.analysed,
            failed: m.failed,
            outlier: outlier(m.id),
        });
    }
    (files, sections)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SETTINGS: &str = "[[roots]]\nname = 'P'\npath = 'X:\\p'\nkind = 'person'\n\n\
         [[roots]]\nname = 'Q'\npath = 'X:\\q'\nkind = 'person'\n\n\
         [[roots]]\nname = 'Pre'\npath = 'X:\\pre'\nkind = 'unsorted'\n";

    fn db() -> Connection {
        let mut c = Connection::open_in_memory().unwrap();
        pmm_db::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO worker_runs (id, command, args_json, started_at, status) VALUES (1, 'demo', '{}', 't', 'done');
             INSERT INTO persons (id, name, created_at) VALUES (1, '山田', 't'), (2, 'Bob', 't'), (4, 'gone', 't');
             INSERT INTO persons (id, name, merged_into, created_at) VALUES (3, 'やまだ', 1, 't');
             INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES
                 ('P', '', 'category', NULL, 0), ('P', 'a', 'category', NULL, 0),
                 ('P', 'a\\山田', 'person', 1, 1), ('P', 'a\\山田\\旅行', 'content', NULL, 0),
                 ('P', 'a\\山田\\みんな', 'group', NULL, 0), ('P', 'a\\山田\\Bob', 'person', 2, 0),
                 ('P', 'Bob', 'person', 2, 1), ('Q', 'やまだ', 'person', 3, 1);
             INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                 (1, 'P', 'a\\山田\\b.jpg', 'image', 'done'), (2, 'P', 'a\\山田\\A.jpg', 'image', 'done'),
                 (3, 'P', 'a\\山田\\旅行\\c.mp4', 'video', 'pending'), (4, 'P', 'a\\山田\\旅行\\夜\\d.jpg', 'image', 'done'),
                 (5, 'P', 'a\\山田\\みんな\\e.jpg', 'image', 'done'), (6, 'P', 'a\\山田\\Bob\\f.jpg', 'image', 'done'),
                 (7, 'Q', 'やまだ\\g.jpg', 'image', 'done'), (8, 'P', 'a\\山田\\b.xmp', 'sidecar', 'pending'),
                 (9, 'P', 'a\\h.jpg', 'image', 'done'), (10, 'P', 'Bob\\i.jpg', 'image', 'done'),
                 (11, 'P', 'Bob\\gone.jpg', 'image', 'done');
             UPDATE files SET present = 0 WHERE id = 11;
             INSERT INTO member_outliers VALUES
                 (1, 1, 0.2, 2, 0.6, 'other_person', 1), (2, 1, 0.2, 2, 0.6, 'other_person', 1),
                 (7, 3, 0.1, NULL, NULL, 'minority', 1), (10, 1, 0.1, NULL, NULL, 'minority', 1);",
        )
        .unwrap();
        c
    }

    /// Also: the numbers beside the screens' names count what the screens show.
    fn load(c: &Connection) -> Roster {
        let settings = Settings::from_toml(SETTINGS).unwrap();
        let r = Roster::load(c, &settings).unwrap();
        let left = crate::left::Left::read(c, &settings).unwrap();
        assert_eq!(left.pairs, r.pairs.iter().map(Pair::key).collect());
        let odd = r.people.iter().flat_map(|p| &p.files);
        let odd = odd.filter(|f| f.outlier.is_some()).map(|f| f.id);
        assert_eq!(left.outliers, odd.collect());
        r
    }

    #[test]
    fn files_go_to_the_person_of_the_nearest_folder_in_sections() {
        let mut c = db();
        pmm_db::verdicts::set_member(&mut c, &[2], 1, Some(Says::Member)).unwrap();
        let r = load(&c);
        // by name; 3 was merged into 1 and 4 has no folder
        assert_eq!(r.people.iter().map(|p| p.id).collect::<Vec<_>>(), [2, 1]);
        let (bob, y) = (&r.people[0], &r.people[1]);
        let ids = |e: &Entry| e.files.iter().map(|f| f.id).collect::<Vec<_>>();
        // not みんな's (a group), not Bob's folder inside, not the category's own file, not the sidecar
        assert_eq!(ids(y), [2, 1, 3, 4, 7]);
        let cut: Vec<_> = y
            .sections
            .iter()
            .map(|s| (s.title.as_str(), s.files.clone()))
            .collect();
        assert_eq!(
            cut,
            [
                ("", 0..2),
                ("旅行", 2..3),
                ("旅行\\夜", 3..4),
                ("Q\\やまだ", 4..5)
            ]
        );
        assert_eq!((y.category.as_str(), bob.category.as_str()), ("a", "P"));
        assert_eq!(y.primary, Some(("P".into(), "a\\山田".into())));
        assert_eq!(ids(bob), [10, 6], "the primary folder first");
        assert_eq!(bob.sections[1].title, "P\\a\\山田\\Bob");
        // 2 was decided, 7's person is now 1, and 10 is no longer with the person it was odd for
        let odd: Vec<i64> = y
            .files
            .iter()
            .filter(|f| f.outlier.is_some())
            .map(|f| f.id)
            .collect();
        assert_eq!((odd, y.n_outliers, bob.n_outliers), (vec![1, 7], 2, 0));
        assert!(!y.files[2].analysed);
    }

    #[test]
    fn the_one_a_file_looks_more_like_is_who_they_were_merged_into() {
        let c = db();
        // 1 looked more like 3, since merged into its own person; 10 looks more like 3 too
        c.execute_batch(
            "UPDATE member_outliers SET best_other_person = 3 WHERE file_id = 1;
             UPDATE member_outliers SET person_id = 2, best_other_person = 3, best_other_score = 0.7,
                 reason = 'other_person' WHERE file_id = 10;",
        )
        .unwrap();
        let r = load(&c);
        let odd = |e: &Entry| {
            let files = e.files.iter();
            files
                .filter_map(|f| Some((f.id, f.outlier.as_ref()?.other)))
                .collect::<Vec<_>>()
        };
        assert_eq!(odd(&r.people[0]), [(10, Some((1, 0.7)))]);
        assert_eq!(odd(&r.people[1]), [(2, Some((2, 0.6))), (7, None)]);
    }

    #[test]
    fn pairs_that_wait_come_first_and_the_decided_ones_are_left_out() {
        let mut c = db();
        c.execute_batch(
            "INSERT INTO persons (id, name, created_at) VALUES (5, 'Eve', 't'), (6, 'Fay', 't');
             INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES
                 ('P', 'a\\Eve', 'person', 5, 1), ('P', 'Fay', 'person', 6, 1);
             INSERT INTO frames (id, file_id, idx) VALUES (1, 1, 0);
             INSERT INTO faces (id, file_id, frame_id, x1, y1, x2, y2) VALUES
                 (10, 1, 1, 0, 0, 1, 1), (11, 1, 1, 0, 0, 1, 1), (12, 1, 1, 0, 0, 1, 1), (30, 1, 1, 0, 0, 1, 1);
             INSERT INTO person_reps VALUES (1, 1, 10, 1), (1, 2, 11, 1), (1, 3, 12, 1), (1, 4, 99, 1), (3, 1, 30, 1);
             INSERT INTO person_pairs VALUES
                 (1, 2, 0.6, 3, 4, 12, NULL, 1),  -- Bob has fewer files
                 (2, 3, 0.7, 1, 4, NULL, 30, 1),  -- 3 is 1 now: the same two, more alike
                 (1, 3, 0.9, 4, 4, 10, 30, 1),    -- merged
                 (1, 4, 0.9, 4, 4, 10, NULL, 1),  -- 4 has no folder
                 (2, 5, 0.4, 1, 4, NULL, NULL, 1), (5, 6, 0.5, 1, 4, NULL, NULL, 1);",
        )
        .unwrap();
        pmm_db::verdicts::set_different(&mut c, 6, 5, true).unwrap();
        let r = load(&c);
        let got: Vec<_> = r
            .pairs
            .iter()
            .map(|p| (p.a.id, p.b.id, p.likeness.map(|l| l.score)))
            .collect();
        assert_eq!(got, [(1, 3, None), (1, 2, Some(0.7)), (2, 5, Some(0.4))]);
        let (a, b) = (&r.pairs[0].a, &r.pairs[0].b);
        assert_eq!((a.n_files, b.n_files), (4, 1), "each one's own");
        assert_eq!(b.name, "やまだ");
        assert_eq!(b.home, Some(("Q".into(), "やまだ".into())));
        assert_eq!((&a.faces, &b.faces), (&vec![10, 11, 12], &vec![30]));
        assert_eq!(r.pairs[1].a.n_files, 5, "with who was merged into them");

        c.execute("DELETE FROM person_pairs WHERE a_person = 2", [])
            .unwrap();
        let r = load(&c);
        assert_eq!(r.pairs[1].a.faces, [12, 10, 11], "the most alike first");
    }

    #[test]
    fn names_are_found_whatever_the_case() {
        let r = load(&db());
        assert_eq!(r.matching(" bOB "), [0]);
        assert_eq!(r.matching("山"), [1]);
        assert_eq!(r.matching(""), [0, 1]);
        assert!(r.matching("いない").is_empty());
    }
}

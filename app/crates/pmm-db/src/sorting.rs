//! The reads of the watch window (design doc 6.3, 6.4): the files to sort, their candidates, the persons they
//! may go to, and the faces shown beside them. Read once and kept in memory (the window never reads the NAS);
//! read again when `meta.data_version` moves.

use std::collections::HashMap;

use rusqlite::{Connection, OptionalExtension};

/// A photo or video still to sort: in an `unsorted` root, or a `sort` folder's (one the owner no longer has to
/// check: with `needs_check` it may be a group to keep, #26).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SortFile {
    pub id: i64,
    pub root: String,
    pub rel_path: String,
    /// `analysis_state = 'done'`
    pub analysed: bool,
    /// why it could not be analysed (`analysis_state = 'error'`), in the worker's words
    pub failed: Option<String>,
}

/// The present folders of the person roots that are not `content`, by (root, rel_dir): whether files that are
/// theirs are to be sorted.
struct Owners(HashMap<String, HashMap<String, bool>>);

impl Owners {
    fn read(conn: &Connection, person_roots: &[String]) -> rusqlite::Result<Owners> {
        let mut out: HashMap<String, HashMap<String, bool>> = HashMap::new();
        let mut stmt = conn.prepare(
            "SELECT root, rel_dir, role = 'sort' AND needs_check = 0 FROM folders \
             WHERE present = 1 AND role <> 'content'",
        )?;
        let mut rows = stmt.query([])?;
        while let Some(r) = rows.next()? {
            let root: String = r.get(0)?;
            if person_roots.contains(&root) {
                out.entry(root).or_default().insert(r.get(1)?, r.get(2)?);
            }
        }
        Ok(Owners(out))
    }

    /// The nearest folder above the file that is not `content` decides, as in the worker's `match_people.py`
    /// (`_owner_folder`; tests/golden/files_to_sort.json): a person's or a group's folder inside a `sort` folder
    /// is theirs.
    fn to_sort(&self, root: &str, rel_path: &str) -> bool {
        let Some(tree) = self.0.get(root) else {
            return false;
        };
        let mut dir = rel_path;
        while !dir.is_empty() {
            dir = dir.rfind('\\').map_or("", |i| &dir[..i]);
            if let Some(&sort) = tree.get(dir) {
                return sort;
            }
        }
        false
    }

    /// The `sort` folders that are in no other one, as (root, rel_dir): every file to sort is below one of them.
    fn outermost_sort(&self) -> Vec<(&str, &str)> {
        let mut out = Vec::new();
        for (root, tree) in &self.0 {
            let is_sort = |dir: &str| tree.get(dir) == Some(&true);
            for dir in tree.iter().filter(|&(_, &sort)| sort).map(|(dir, _)| dir) {
                let mut above = dir.as_str();
                let inside = loop {
                    if above.is_empty() {
                        break false;
                    }
                    above = above.rfind('\\').map_or("", |i| &above[..i]);
                    if is_sort(above) {
                        break true;
                    }
                };
                if !inside {
                    out.push((root.as_str(), dir.as_str()));
                }
            }
        }
        out
    }
}

/// The present photos and videos in the roots `unsorted_roots`, and those of `person_roots` that are a `sort`
/// folder's, by id. Read by where they are (the UNIQUE (root, rel_path) index), not by going through every file:
/// most of the files are the persons', and this is read again after every decision.
pub fn files_to_sort(
    conn: &Connection,
    unsorted_roots: &[String],
    person_roots: &[String],
) -> rusqlite::Result<Vec<SortFile>> {
    let owners = Owners::read(conn, person_roots)?;
    // (root, the first path, the path after the last): `]` comes right after `\`
    let whole = |root: &str| (root.to_owned(), String::new(), "\u{10ffff}".to_owned());
    let mut ranges: Vec<_> = unsorted_roots.iter().map(|r| whole(r)).collect();
    for (root, dir) in owners.outermost_sort() {
        ranges.push(match dir {
            "" => whole(root),
            _ => (root.to_owned(), format!("{dir}\\"), format!("{dir}]")),
        });
    }
    let mut stmt = conn.prepare(
        "SELECT id, root, rel_path, analysis_state = 'done', \
         CASE WHEN analysis_state = 'error' THEN coalesce(analysis_error, '') END FROM files \
         WHERE root = ?1 AND rel_path >= ?2 AND rel_path < ?3 AND present = 1 AND kind IN ('image', 'video')",
    )?;
    let mut out = Vec::new();
    for range in &ranges {
        let mut rows = stmt.query((&range.0, &range.1, &range.2))?;
        while let Some(r) = rows.next()? {
            let (root, rel) = (r.get_ref(1)?.as_str()?, r.get_ref(2)?.as_str()?);
            if unsorted_roots.iter().any(|u| u == root) || owners.to_sort(root, rel) {
                out.push(SortFile {
                    id: r.get(0)?,
                    root: root.to_owned(),
                    rel_path: rel.to_owned(),
                    analysed: r.get(3)?,
                    failed: r.get(4)?,
                });
            }
        }
    }
    out.sort_unstable_by_key(|f| f.id);
    out.dedup_by_key(|f| f.id);
    Ok(out)
}

/// The present `sort` folders, as (root, rel_dir).
pub fn sort_folders(conn: &Connection) -> rusqlite::Result<Vec<(String, String)>> {
    let mut stmt = conn.prepare(
        "SELECT root, rel_dir FROM folders WHERE role = 'sort' AND present = 1 AND needs_check = 0 \
         ORDER BY root, rel_dir",
    )?;
    stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect()
}

/// The present folders whose role the owner still has to decide (`needs_check`), as (root, rel_dir). Not a person's:
/// it stays a person's while it waits to be checked.
pub fn unchecked_folders(conn: &Connection) -> rusqlite::Result<Vec<(String, String)>> {
    let mut stmt = conn.prepare(
        "SELECT root, rel_dir FROM folders WHERE needs_check = 1 AND role <> 'person' AND present = 1 \
         ORDER BY root, rel_dir",
    )?;
    stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect()
}

/// A `match_candidates` row.
#[derive(Debug, Clone, PartialEq)]
pub struct Candidate {
    pub file_id: i64,
    pub rank: i64,
    pub person_id: i64,
    pub score: f64,
    /// `face`, `same_content` or `scene`
    pub via: String,
    /// the most alike pair of faces; by `scene`, of pictures or video frames (`frames.id`)
    pub q_face_id: Option<i64>,
    pub ref_face_id: Option<i64>,
}

/// Every candidate, by file and rank.
pub fn candidates(conn: &Connection) -> rusqlite::Result<Vec<Candidate>> {
    let mut stmt = conn.prepare(
        "SELECT file_id, rank, person_id, score, via, q_face_id, ref_face_id FROM match_candidates \
         ORDER BY file_id, rank",
    )?;
    stmt.query_map([], |r| {
        Ok(Candidate {
            file_id: r.get(0)?,
            rank: r.get(1)?,
            person_id: r.get(2)?,
            score: r.get(3)?,
            via: r.get(4)?,
            q_face_id: r.get(5)?,
            ref_face_id: r.get(6)?,
        })
    })?
    .collect()
}

/// The run that made the candidates now in the database; `None`: there are none.
pub fn candidates_run(conn: &Connection) -> rusqlite::Result<Option<i64>> {
    conn.query_row("SELECT MAX(run_id) FROM match_candidates", [], |r| r.get(0))
}

/// A person that is not merged away, with the folder files are moved to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Person {
    pub id: i64,
    pub name: String,
    pub cover_face_id: Option<i64>,
    /// the present primary folder, as (root, rel_dir); `None`: nowhere to move to
    pub primary: Option<(String, String)>,
}

pub fn persons(conn: &Connection) -> rusqlite::Result<Vec<Person>> {
    let mut stmt = conn.prepare(
        "SELECT p.id, p.name, p.cover_face_id, d.root, d.rel_dir FROM persons p
         LEFT JOIN folders d ON d.person_id = p.id AND d.is_primary = 1 AND d.present = 1
         WHERE p.merged_into IS NULL ORDER BY p.id",
    )?;
    stmt.query_map([], |r| {
        let root: Option<String> = r.get(3)?;
        let rel: Option<String> = r.get(4)?;
        Ok(Person {
            id: r.get(0)?,
            name: r.get(1)?,
            cover_face_id: r.get(2)?,
            primary: root.zip(rel),
        })
    })?
    .collect()
}

/// A face with what it takes to cut it from its file's thumbnail (pmm-media's `Face`).
#[derive(Debug, Clone, PartialEq)]
pub struct FaceSpot {
    pub face_id: i64,
    pub file_id: i64,
    /// `image` or `video`
    pub kind: String,
    pub width: Option<i64>,
    pub height: Option<i64>,
    pub bbox: [f64; 4],
    /// the face's `frames.idx`, and how many frames the file has
    pub frame_idx: i64,
    pub frames: i64,
}

pub fn face_spot(conn: &Connection, face_id: i64) -> rusqlite::Result<Option<FaceSpot>> {
    conn.query_row(
        "SELECT a.id, a.file_id, f.kind, f.width, f.height, a.x1, a.y1, a.x2, a.y2, r.idx,
                (SELECT COUNT(*) FROM frames n WHERE n.file_id = a.file_id)
         FROM faces a JOIN files f ON f.id = a.file_id JOIN frames r ON r.id = a.frame_id WHERE a.id = ?1",
        [face_id],
        |r| {
            Ok(FaceSpot {
                face_id: r.get(0)?,
                file_id: r.get(1)?,
                kind: r.get(2)?,
                width: r.get(3)?,
                height: r.get(4)?,
                bbox: [r.get(5)?, r.get(6)?, r.get(7)?, r.get(8)?],
                frame_idx: r.get(9)?,
                frames: r.get(10)?,
            })
        },
    )
    .optional()
}

/// A picture or a video frame, with what it takes to find it on its file's thumbnail.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FrameSpot {
    pub file_id: i64,
    /// `image` or `video`
    pub kind: String,
    /// `frames.idx`, and how many frames the file has
    pub idx: i64,
    pub frames: i64,
}

pub fn frame_spot(conn: &Connection, frame_id: i64) -> rusqlite::Result<Option<FrameSpot>> {
    conn.query_row(
        "SELECT r.file_id, f.kind, r.idx, (SELECT COUNT(*) FROM frames n WHERE n.file_id = r.file_id)
         FROM frames r JOIN files f ON f.id = r.file_id WHERE r.id = ?1",
        [frame_id],
        |r| {
            Ok(FrameSpot {
                file_id: r.get(0)?,
                kind: r.get(1)?,
                idx: r.get(2)?,
                frames: r.get(3)?,
            })
        },
    )
    .optional()
}

/// A sidecar (`kind = 'sidecar'`) of one of the files, as (parent id, id, root, rel_path).
pub fn sidecars(
    conn: &Connection,
    parents: &[i64],
) -> rusqlite::Result<Vec<(i64, i64, String, String)>> {
    let mut stmt = conn.prepare_cached(
        "SELECT parent_id, id, root, rel_path FROM files \
         WHERE parent_id = ?1 AND kind = 'sidecar' AND present = 1 ORDER BY id",
    )?;
    let mut out = Vec::new();
    for p in parents {
        for row in stmt.query_map([p], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))? {
            out.push(row?);
        }
    }
    Ok(out)
}

/// A `meta` value.
pub fn meta(conn: &Connection, key: &str) -> rusqlite::Result<Option<String>> {
    conn.query_row("SELECT value FROM meta WHERE key = ?1", [key], |r| r.get(0))
        .optional()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> Connection {
        let mut c = Connection::open_in_memory().unwrap();
        crate::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO worker_runs (id, command, args_json, started_at, status) VALUES (1, 'demo', '{}', 't', 'done');
             INSERT INTO persons (id, name, cover_face_id, created_at) VALUES (1, '山田', 10, 't'), (2, '佐藤', NULL, 't');
             INSERT INTO persons (id, name, merged_into, created_at) VALUES (3, '旧', 1, 't');
             INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES
                 ('人物別', 'a\\山田', 'person', 1, 1),
                 ('人物別', 'a\\箱', 'sort', NULL, 0),
                 ('人物別', 'a\\箱2', 'sort', NULL, 0),
                 ('人物別', 'a\\箱3', 'sort', NULL, 0);
             UPDATE folders SET present = 0 WHERE rel_dir = 'a\\箱2';
             UPDATE folders SET needs_check = 1 WHERE rel_dir IN ('a\\箱3', 'a\\山田');
             INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                 (1, 'Pre', 'x\\1.jpg', 'image', 'done'),
                 (2, 'Pre', 'x\\1.jpg.xmp', 'sidecar', 'pending'),
                 (3, '人物別', 'a\\箱\\3.jpg', 'image', 'pending'),
                 (4, '人物別', 'a\\箱x\\4.jpg', 'image', 'done'),
                 (5, '人物別', 'a\\箱2\\5.jpg', 'image', 'done'),
                 (6, '人物別', 'a\\山田\\6.jpg', 'image', 'done'),
                 (7, 'Pre', 'x\\7.mp4', 'video', 'done'),
                 (8, '人物別', 'a\\箱3\\8.jpg', 'image', 'done');
             UPDATE files SET parent_id = 1 WHERE id = 2;
             UPDATE files SET present = 0 WHERE id = 7;
             INSERT INTO frames (id, file_id, idx) VALUES (100, 6, 0);
             INSERT INTO faces (id, file_id, frame_id, x1, y1, x2, y2) VALUES (10, 6, 100, 1, 2, 3, 4);
             INSERT INTO match_candidates VALUES (1, 1, 1, 0.8, 'face', NULL, 10, 1), (1, 2, 2, 0.6, 'face', NULL, NULL, 1);",
        )
        .unwrap();
        c
    }

    #[test]
    fn files_to_sort_are_in_unsorted_roots_and_sort_folders() {
        let c = db();
        let person = ["人物別".to_owned()];
        let ids: Vec<i64> = files_to_sort(&c, &["Pre".to_owned()], &person)
            .unwrap()
            .iter()
            .map(|f| f.id)
            .collect();
        // not the sidecar, not 箱x (only starts like 箱), not the gone folder, not the person's, not a gone file,
        // not the folder still to check (箱3)
        assert_eq!(ids, [1, 3]);
        let only_folders = files_to_sort(&c, &[], &person).unwrap();
        assert_eq!(only_folders.iter().map(|f| f.id).collect::<Vec<_>>(), [3]);
        // a root named twice gives its files once
        let pre = ["Pre".to_owned(), "Pre".to_owned()];
        let twice = files_to_sort(&c, &pre, &[]).unwrap();
        assert_eq!(twice.iter().map(|f| f.id).collect::<Vec<_>>(), [1]);
        // a root no longer in the settings
        assert_eq!(files_to_sort(&c, &[], &[]).unwrap(), []);
        assert_eq!(
            sort_folders(&c).unwrap(),
            [("人物別".to_owned(), "a\\箱".to_owned())]
        );
        // 箱3 waits for the owner; 箱2 is gone
        assert_eq!(
            unchecked_folders(&c).unwrap(),
            [("人物別".to_owned(), "a\\箱3".to_owned())]
        );
    }

    #[test]
    fn persons_candidates_faces_and_sidecars() {
        let c = db();
        let p = persons(&c).unwrap();
        assert_eq!(p.len(), 2, "the merged-away person is left out");
        assert_eq!(
            p[0].primary,
            Some(("人物別".to_owned(), "a\\山田".to_owned()))
        );
        assert_eq!(p[1].primary, None);
        let cands = candidates(&c).unwrap();
        assert_eq!(cands.len(), 2);
        assert_eq!(cands[0].ref_face_id, Some(10));
        assert_eq!(candidates_run(&c).unwrap(), Some(1));
        let f = face_spot(&c, 10).unwrap().unwrap();
        assert_eq!(
            (f.file_id, f.frame_idx, f.frames, f.bbox),
            (6, 0, 1, [1.0, 2.0, 3.0, 4.0])
        );
        assert_eq!(face_spot(&c, 11).unwrap(), None);
        let r = frame_spot(&c, 100).unwrap().unwrap();
        assert_eq!(
            (r.file_id, r.kind.as_str(), r.idx, r.frames),
            (6, "image", 0, 1)
        );
        assert_eq!(frame_spot(&c, 101).unwrap(), None);
        assert_eq!(
            sidecars(&c, &[1, 3]).unwrap(),
            [(1, 2, "Pre".to_owned(), "x\\1.jpg.xmp".to_owned())]
        );
        assert_eq!(
            meta(&c, "schema_version").unwrap().as_deref(),
            Some(crate::SCHEMA_VERSION)
        );
        assert_eq!(meta(&c, "no such key").unwrap(), None);
    }
}

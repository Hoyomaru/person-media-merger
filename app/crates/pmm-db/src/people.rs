//! The reads of the 人物 screen (design doc 6.3): every person with the face that stands for them, the folders and
//! files of the person roots, and the outliers match-people found. pmm-domain (`roster`) puts them together.

use std::collections::HashMap;

use rusqlite::{Connection, params_from_iter};

/// A person that is not merged away.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Person {
    pub id: i64,
    pub name: String,
    /// the cover face the owner chose, or else the best of match-people's representatives; only faces still there
    pub face: Option<i64>,
}

pub fn persons(conn: &Connection) -> rusqlite::Result<Vec<Person>> {
    conn.prepare_cached(
        "SELECT p.id, p.name, COALESCE(
                (SELECT a.id FROM faces a WHERE a.id = p.cover_face_id),
                (SELECT a.id FROM person_reps r JOIN faces a ON a.id = r.face_id
                 WHERE r.person_id = p.id ORDER BY r.rank LIMIT 1))
         FROM persons p WHERE p.merged_into IS NULL ORDER BY p.id",
    )?
    .query_map([], |r| {
        Ok(Person {
            id: r.get(0)?,
            name: r.get(1)?,
            face: r.get(2)?,
        })
    })?
    .collect()
}

/// A present folder that decides whose the files below it are (a `content` folder does not: the one above it does).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Owner {
    pub root: String,
    pub rel_dir: String,
    /// the person of a `person` folder; `None`: what is below is nobody's (a category, a group, a sort folder)
    pub person: Option<i64>,
    pub primary: bool,
}

pub fn owners(conn: &Connection) -> rusqlite::Result<Vec<Owner>> {
    conn.prepare_cached(
        "SELECT root, rel_dir, CASE WHEN role = 'person' THEN person_id END, is_primary FROM folders
         WHERE present = 1 AND role <> 'content' ORDER BY root, rel_dir",
    )?
    .query_map([], |r| {
        Ok(Owner {
            root: r.get(0)?,
            rel_dir: r.get(1)?,
            person: r.get(2)?,
            primary: r.get(3)?,
        })
    })?
    .collect()
}

/// A present photo or video.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Media {
    pub id: i64,
    pub root: String,
    pub rel_path: String,
    /// `analysis_state = 'done'`
    pub analysed: bool,
    /// `analysis_state = 'error'`: it could not be analysed
    pub failed: bool,
}

/// The present photos and videos in `roots`, by root and path.
pub fn media(conn: &Connection, roots: &[String]) -> rusqlite::Result<Vec<Media>> {
    if roots.is_empty() {
        return Ok(Vec::new());
    }
    let marks = vec!["?"; roots.len()].join(",");
    conn.prepare(&format!(
        "SELECT id, root, rel_path, analysis_state = 'done', analysis_state = 'error' FROM files
         WHERE present = 1 AND kind IN ('image', 'video') AND root IN ({marks}) ORDER BY root, rel_path"
    ))?
    .query_map(params_from_iter(roots), |r| {
        Ok(Media {
            id: r.get(0)?,
            root: r.get(1)?,
            rel_path: r.get(2)?,
            analysed: r.get(3)?,
            failed: r.get(4)?,
        })
    })?
    .collect()
}

/// A `member_outliers` row: a file that does not look like the person whose folder it is in.
#[derive(Debug, Clone, PartialEq)]
pub struct Outlier {
    /// as they stood when match-people ran
    pub person: i64,
    /// the best likeness to the person's own representatives
    pub own_score: Option<f64>,
    /// the person the file looks more like, and how much (`reason = 'other_person'`)
    pub other: Option<(i64, f64)>,
}

/// The outliers by file.
pub fn outliers(conn: &Connection) -> rusqlite::Result<HashMap<i64, Outlier>> {
    conn.prepare_cached(
        "SELECT file_id, person_id, own_score, best_other_person, best_other_score, reason FROM member_outliers",
    )?
    .query_map([], |r| {
        let other = r.get::<_, Option<i64>>(3)?.zip(r.get(4)?);
        let by_other = r.get::<_, String>(5)? == "other_person";
        Ok((
            r.get(0)?,
            Outlier {
                person: r.get(1)?,
                own_score: r.get(2)?,
                other: other.filter(|_| by_other),
            },
        ))
    })?
    .collect()
}

/// An outlier, and where its file is.
#[derive(Debug, Clone, PartialEq)]
pub struct OutlierPlace {
    pub file: i64,
    pub root: String,
    pub rel_path: String,
    pub outlier: Outlier,
}

/// The outliers whose file is still there. `CROSS JOIN` makes SQLite start from the outliers: they are few, and
/// it would go through every file otherwise.
pub fn outlier_places(conn: &Connection) -> rusqlite::Result<Vec<OutlierPlace>> {
    let mut all = outliers(conn)?;
    let rows: Vec<(i64, String, String)> = conn
        .prepare_cached(
            "SELECT f.id, f.root, f.rel_path FROM member_outliers o CROSS JOIN files f ON f.id = o.file_id
             WHERE f.present = 1 AND f.kind IN ('image', 'video')",
        )?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?;
    let place = |(file, root, rel_path): (i64, String, String)| {
        Some(OutlierPlace {
            file,
            root,
            rel_path,
            outlier: all.remove(&file)?,
        })
    };
    Ok(rows.into_iter().filter_map(place).collect())
}

/// A `person_pairs` row: two persons who look like the same one.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Pair {
    /// as they stood when match-people ran
    pub a: i64,
    pub b: i64,
    pub score: f64,
    /// of the `n_reps` representatives of the one with fewer, how many look like one of the other's
    pub n_matched: i64,
    pub n_reps: i64,
    /// the most alike pair of faces
    pub a_face: Option<i64>,
    pub b_face: Option<i64>,
}

/// The pairs, the most alike first.
pub fn pairs(conn: &Connection) -> rusqlite::Result<Vec<Pair>> {
    conn.prepare_cached(
        "SELECT a_person, b_person, score, COALESCE(n_matched, 0), COALESCE(n_reps, 0), a_face_id, b_face_id
         FROM person_pairs ORDER BY score DESC, a_person, b_person",
    )?
    .query_map([], |r| {
        Ok(Pair {
            a: r.get(0)?,
            b: r.get(1)?,
            score: r.get(2)?,
            n_matched: r.get(3)?,
            n_reps: r.get(4)?,
            a_face: r.get(5)?,
            b_face: r.get(6)?,
        })
    })?
    .collect()
}

/// Each person's representative faces still there, the best first.
pub fn reps(conn: &Connection) -> rusqlite::Result<HashMap<i64, Vec<i64>>> {
    let mut stmt = conn.prepare_cached(
        "SELECT r.person_id, r.face_id FROM person_reps r JOIN faces a ON a.id = r.face_id
         ORDER BY r.person_id, r.rank",
    )?;
    let mut out: HashMap<i64, Vec<i64>> = HashMap::new();
    for row in stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))? {
        let (person, face) = row?;
        out.entry(person).or_default().push(face);
    }
    Ok(out)
}

/// The names of the persons merged away.
pub fn merged_names(conn: &Connection) -> rusqlite::Result<HashMap<i64, String>> {
    conn.prepare_cached("SELECT id, name FROM persons WHERE merged_into IS NOT NULL")?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_face_is_the_cover_or_else_the_first_representative_still_there() {
        let mut c = Connection::open_in_memory().unwrap();
        crate::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO worker_runs (id, command, args_json, started_at, status) VALUES (1, 'demo', '{}', 't', 'done');
             INSERT INTO persons (id, name, cover_face_id, created_at) VALUES
                 (1, 'cover', 10, 't'), (2, 'cover gone', 99, 't'), (3, 'none', NULL, 't');
             INSERT INTO persons (id, name, merged_into, created_at) VALUES (4, 'merged', 1, 't');
             INSERT INTO files (id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image');
             INSERT INTO frames (id, file_id, idx) VALUES (1, 1, 0);
             INSERT INTO faces (id, file_id, frame_id, x1, y1, x2, y2) VALUES (10, 1, 1, 0, 0, 1, 1), (11, 1, 1, 0, 0, 1, 1);
             INSERT INTO person_reps VALUES (1, 1, 11, 1), (2, 1, 98, 1), (2, 2, 11, 1);
             INSERT INTO member_outliers VALUES (1, 1, 0.2, 2, 0.6, 'other_person', 1), (2, 1, 0.2, 2, 0.3, 'minority', 1);",
        )
        .unwrap();
        let got: Vec<_> = persons(&c)
            .unwrap()
            .iter()
            .map(|p| (p.id, p.face))
            .collect();
        assert_eq!(got, [(1, Some(10)), (2, Some(11)), (3, None)]);
        let o = outliers(&c).unwrap();
        assert_eq!(o[&1].other, Some((2, 0.6)));
        assert_eq!(o[&2].other, None, "a minority file looks like nobody");
    }
}

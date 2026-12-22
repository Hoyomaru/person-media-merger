//! The read of the 「検索」 screen (M4 plan 4.11): where the files the worker found are now.

use rusqlite::{Connection, OptionalExtension};

/// A present file, where it is now.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Place {
    pub id: i64,
    pub root: String,
    pub rel_path: String,
    /// `analysis_state = 'done'`
    pub analysed: bool,
}

/// Those of the files `ids` still there, in the order given.
pub fn places(conn: &Connection, ids: &[i64]) -> rusqlite::Result<Vec<Place>> {
    let mut stmt = conn.prepare_cached(
        "SELECT id, root, rel_path, analysis_state = 'done' FROM files WHERE id = ?1 AND present = 1",
    )?;
    let mut out = Vec::new();
    for id in ids {
        let row = stmt.query_row([id], |r| {
            Ok(Place {
                id: r.get(0)?,
                root: r.get(1)?,
                rel_path: r.get(2)?,
                analysed: r.get(3)?,
            })
        });
        out.extend(row.optional()?);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_files_still_there_in_the_order_given() {
        let mut c = Connection::open_in_memory().unwrap();
        crate::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO files (id, root, rel_path, kind, analysis_state, present) VALUES
                 (1, 'R', 'a.jpg', 'image', 'done', 1),
                 (2, 'R', 'b.jpg', 'image', 'done', 0),
                 (3, 'R', 'c\\d.mp4', 'video', 'pending', 1);",
        )
        .unwrap();
        let got = places(&c, &[3, 2, 9, 1]).unwrap();
        let ids: Vec<(i64, bool)> = got.iter().map(|p| (p.id, p.analysed)).collect();
        assert_eq!(ids, [(3, false), (1, true)]);
        assert_eq!(
            (got[0].root.as_str(), got[0].rel_path.as_str()),
            ("R", "c\\d.mp4")
        );
    }
}

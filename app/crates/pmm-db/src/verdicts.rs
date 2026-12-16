//! The owner's decisions (`verdicts`) the sorting screen makes: passing files over (`skip`, design doc 6.3:
//! a passed-over file is not "has candidates" until its content changes).

use std::collections::HashSet;

use rusqlite::{Connection, TransactionBehavior};

/// The local time as the rest of the database writes it.
const NOW: &str = "strftime('%Y-%m-%dT%H:%M:%f', 'now', 'localtime')";

/// The files passed over and not taken back, while their content is as it was then.
pub fn skipped(conn: &Connection) -> rusqlite::Result<HashSet<i64>> {
    let mut stmt = conn.prepare_cached(
        "SELECT v.file_id FROM verdicts v JOIN files f ON f.id = v.file_id
         WHERE v.kind = 'skip' AND v.revoked_at IS NULL AND (v.file_fp IS NULL OR v.file_fp = f.fp)",
    )?;
    stmt.query_map([], |r| r.get(0))?.collect()
}

/// Passes `files` over (`on`), or takes that back. One transaction; raises `meta.data_version` when something
/// changed. Returns how many files changed.
pub fn set_skip(conn: &mut Connection, files: &[i64], on: bool) -> rusqlite::Result<usize> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let now: HashSet<i64> = skipped(&tx)?;
    let mut changed = 0;
    for &f in files {
        if now.contains(&f) == on {
            continue;
        }
        if on {
            // a_person is NULL, so the UNIQUE never matches: look for the row first
            let n = tx.execute(
                &format!(
                    "UPDATE verdicts SET file_fp = (SELECT fp FROM files WHERE id = ?1), decided_at = {NOW},
                     revoked_at = NULL WHERE kind = 'skip' AND file_id = ?1"
                ),
                [f],
            )?;
            if n == 0 {
                tx.execute(
                    &format!(
                        "INSERT INTO verdicts (kind, a_person, file_id, file_fp, decided_at)
                         VALUES ('skip', NULL, ?1, (SELECT fp FROM files WHERE id = ?1), {NOW})"
                    ),
                    [f],
                )?;
            }
        } else {
            tx.execute(
                &format!(
                    "UPDATE verdicts SET revoked_at = {NOW} \
                     WHERE kind = 'skip' AND file_id = ?1 AND revoked_at IS NULL"
                ),
                [f],
            )?;
        }
        changed += 1;
    }
    if changed > 0 {
        crate::bump_data_version(&tx)?;
    }
    tx.commit()?;
    Ok(changed)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> Connection {
        let mut c = Connection::open_in_memory().unwrap();
        crate::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO files (id, root, rel_path, kind, fp) VALUES
                 (1, 'Pre', 'a.jpg', 'image', 'b2:1'), (2, 'Pre', 'b.jpg', 'image', NULL);",
        )
        .unwrap();
        c
    }

    fn rows(c: &Connection) -> i64 {
        c.query_row("SELECT COUNT(*) FROM verdicts", [], |r| r.get(0))
            .unwrap()
    }

    #[test]
    fn a_skip_is_written_once_and_taken_back() {
        let mut c = db();
        let v = crate::data_version(&c).unwrap();
        assert_eq!(set_skip(&mut c, &[1, 2], true).unwrap(), 2);
        assert_eq!(skipped(&c).unwrap(), HashSet::from([1, 2]));
        assert_eq!(crate::data_version(&c).unwrap(), v + 1);
        // again: nothing changes
        assert_eq!(set_skip(&mut c, &[1, 2], true).unwrap(), 0);
        assert_eq!(rows(&c), 2);

        assert_eq!(set_skip(&mut c, &[1], false).unwrap(), 1);
        assert_eq!(skipped(&c).unwrap(), HashSet::from([2]));
        // skipping again reuses the row
        assert_eq!(set_skip(&mut c, &[1], true).unwrap(), 1);
        assert_eq!(rows(&c), 2);
        assert_eq!(skipped(&c).unwrap(), HashSet::from([1, 2]));
    }

    #[test]
    fn a_skip_lapses_when_the_content_changes() {
        let mut c = db();
        set_skip(&mut c, &[1], true).unwrap();
        c.execute("UPDATE files SET fp = 'b2:2' WHERE id = 1", [])
            .unwrap();
        assert!(skipped(&c).unwrap().is_empty());
    }
}

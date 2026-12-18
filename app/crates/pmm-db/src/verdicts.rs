//! The owner's decisions (`verdicts`): passing files over on the sorting screen (`skip`, design doc 6.3: a
//! passed-over file is not "has candidates" until its content changes), whose a file is (`member`,
//! `not_member`), and that two persons are different people (`different`).
//!
//! They are read as match-people reads them (pmm_worker.match_people): a decision about a file holds while its
//! content is as it was, and one about a person merged away is about the person they were merged into. Rows are
//! never deleted: taking a decision back sets `revoked_at`, and deciding again writes over the row.

use std::collections::{HashMap, HashSet};

use rusqlite::{Connection, TransactionBehavior, params};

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

/// Each merged-away person, and the person they stand for now (the end of `merged_into`).
pub fn merged(conn: &Connection) -> rusqlite::Result<HashMap<i64, i64>> {
    let into: HashMap<i64, i64> = conn
        .prepare_cached("SELECT id, merged_into FROM persons WHERE merged_into IS NOT NULL")?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(into
        .keys()
        .map(|&id| {
            let mut cur = id;
            let mut seen = HashSet::new();
            while let Some(&next) = into.get(&cur).filter(|_| seen.insert(cur)) {
                cur = next;
            }
            (id, cur)
        })
        .collect())
}

/// What the owner said about a file and a person.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Says {
    /// the file is the person's: never an outlier again
    Member,
    /// it is not: left out of the person's candidates and of the outliers
    NotMember,
}

impl Says {
    fn kind(self) -> &'static str {
        match self {
            Says::Member => "member",
            Says::NotMember => "not_member",
        }
    }
}

/// The decisions in effect about files, by (file, person as they stand now).
pub fn members(conn: &Connection) -> rusqlite::Result<HashMap<(i64, i64), Says>> {
    let merged = merged(conn)?;
    let rows: Vec<(i64, i64, bool)> = conn
        .prepare_cached(
            // two persons merged since may disagree on a file: "not" comes last and holds
            "SELECT v.file_id, v.a_person, v.kind = 'member' FROM verdicts v JOIN files f ON f.id = v.file_id
             WHERE v.kind IN ('member', 'not_member') AND v.revoked_at IS NULL AND v.a_person IS NOT NULL
               AND (v.file_fp IS NULL OR v.file_fp = f.fp) ORDER BY v.kind",
        )?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(rows
        .into_iter()
        .map(|(file, person, yes)| {
            let says = if yes { Says::Member } else { Says::NotMember };
            ((file, *merged.get(&person).unwrap_or(&person)), says)
        })
        .collect())
}

/// Decides for each of `files` whether it is `person`'s, or takes the decision back (`None`). The two decisions
/// exclude each other: one replaces the other. One transaction; raises `meta.data_version` when something
/// changed. Returns how many files changed.
pub fn set_member(
    conn: &mut Connection,
    files: &[i64],
    person: i64,
    says: Option<Says>,
) -> rusqlite::Result<usize> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let merged = merged(&tx)?;
    let stands = |p: i64| *merged.get(&p).unwrap_or(&p);
    let now = members(&tx)?;
    let mut changed = 0;
    for &f in files.iter().collect::<HashSet<_>>() {
        let mut n = 0;
        let rows: Vec<(i64, i64, String)> = tx
            .prepare_cached(
                "SELECT id, a_person, kind FROM verdicts WHERE file_id = ?1 AND revoked_at IS NULL
                 AND kind IN ('member', 'not_member') AND a_person IS NOT NULL",
            )?
            .query_map([f], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
            .collect::<rusqlite::Result<_>>()?;
        for (id, p, kind) in rows {
            if stands(p) == stands(person) && says.is_none_or(|s| s.kind() != kind) {
                n += revoke(&tx, id)?;
            }
        }
        if let Some(s) = says.filter(|s| now.get(&(f, stands(person))) != Some(s)) {
            n += tx.execute(
                &format!(
                    "INSERT INTO verdicts (kind, a_person, file_id, file_fp, decided_at)
                     SELECT ?1, ?2, id, fp, {NOW} FROM files WHERE id = ?3
                     ON CONFLICT (kind, a_person, b_person, file_id) DO UPDATE SET
                         file_fp = excluded.file_fp, decided_at = excluded.decided_at, revoked_at = NULL"
                ),
                params![s.kind(), person, f],
            )?;
        }
        changed += usize::from(n > 0);
    }
    if changed > 0 {
        crate::bump_data_version(&tx)?;
    }
    tx.commit()?;
    Ok(changed)
}

fn revoke(conn: &Connection, id: i64) -> rusqlite::Result<usize> {
    conn.execute(
        &format!("UPDATE verdicts SET revoked_at = {NOW} WHERE id = ?1"),
        [id],
    )
}

/// The `different` rows in effect between persons who are still two, as (row, (lower id, higher id)), the
/// persons as they stand now.
fn different_rows(
    conn: &Connection,
    merged: &HashMap<i64, i64>,
) -> rusqlite::Result<Vec<(i64, (i64, i64))>> {
    let rows: Vec<(i64, i64, i64)> = conn
        .prepare_cached(
            "SELECT id, a_person, b_person FROM verdicts
             WHERE kind = 'different' AND revoked_at IS NULL AND a_person IS NOT NULL",
        )?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?;
    let stands = |p: i64| *merged.get(&p).unwrap_or(&p);
    Ok(rows
        .into_iter()
        .map(|(id, a, b)| (id, pair(stands(a), stands(b))))
        .filter(|(_, (a, b))| a != b)
        .collect())
}

fn pair(a: i64, b: i64) -> (i64, i64) {
    (a.min(b), a.max(b))
}

/// The pairs of persons (lower id first) who are different people.
pub fn different(conn: &Connection) -> rusqlite::Result<HashSet<(i64, i64)>> {
    Ok(different_rows(conn, &merged(conn)?)?
        .into_iter()
        .map(|(_, p)| p)
        .collect())
}

/// Decides that persons `a` and `b` (in any order) are different people (`on`), or takes that back. One
/// transaction; raises `meta.data_version` when something changed. Returns whether it did: not for one person
/// given twice, or two who were merged.
pub fn set_different(conn: &mut Connection, a: i64, b: i64, on: bool) -> rusqlite::Result<bool> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let merged = merged(&tx)?;
    let stands = |p: i64| *merged.get(&p).unwrap_or(&p);
    let (a, b) = pair(stands(a), stands(b));
    if a == b {
        return Ok(false);
    }
    let mut rows = different_rows(&tx, &merged)?;
    rows.retain(|(_, p)| *p == (a, b));
    let mut n = 0;
    if !on {
        for (id, _) in rows {
            n += revoke(&tx, id)?;
        }
    } else if rows.is_empty() {
        // b_person has no REFERENCES (it is 0 for the other kinds): no row for a person who does not exist
        n = tx.execute(
            &format!(
                "INSERT INTO verdicts (kind, a_person, b_person, decided_at)
                 SELECT 'different', ?1, id, {NOW} FROM persons WHERE id = ?2
                 ON CONFLICT (kind, a_person, b_person, file_id) DO UPDATE SET
                     decided_at = excluded.decided_at, revoked_at = NULL"
            ),
            [a, b],
        )?;
    }
    if n > 0 {
        crate::bump_data_version(&tx)?;
    }
    tx.commit()?;
    Ok(n > 0)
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

    /// Persons 1, 2 and 3 on top of [`db`].
    fn people() -> Connection {
        let c = db();
        c.execute_batch(
            "INSERT INTO persons (id, name, created_at) VALUES (1, 'a', 't'), (2, 'b', 't'), (3, 'c', 't')",
        )
        .unwrap();
        c
    }

    fn merge(c: &Connection, away: i64, into: Option<i64>) {
        c.execute(
            "UPDATE persons SET merged_into = ?2 WHERE id = ?1",
            params![away, into],
        )
        .unwrap();
    }

    #[test]
    fn whose_a_file_is_is_written_over_and_taken_back() {
        let mut c = people();
        let v = crate::data_version(&c).unwrap();
        // a file given twice counts once; one that does not exist gets no row
        let n = set_member(&mut c, &[1, 2, 1, 99], 1, Some(Says::Member)).unwrap();
        assert_eq!((n, rows(&c)), (2, 2));
        assert_eq!(crate::data_version(&c).unwrap(), v + 1);
        assert_eq!(
            set_member(&mut c, &[1, 2], 1, Some(Says::Member)).unwrap(),
            0
        );
        assert_eq!(crate::data_version(&c).unwrap(), v + 1);

        // the opposite replaces it; another person's decision stands beside it
        set_member(&mut c, &[1], 1, Some(Says::NotMember)).unwrap();
        set_member(&mut c, &[1], 2, Some(Says::Member)).unwrap();
        assert_eq!(
            members(&c).unwrap(),
            HashMap::from([
                ((1, 1), Says::NotMember),
                ((1, 2), Says::Member),
                ((2, 1), Says::Member)
            ])
        );

        assert_eq!(set_member(&mut c, &[1, 2], 1, None).unwrap(), 2);
        assert_eq!(set_member(&mut c, &[1, 2], 1, None).unwrap(), 0);
        assert_eq!(
            members(&c).unwrap(),
            HashMap::from([((1, 2), Says::Member)])
        );
        // deciding again uses the row taken back
        let before = rows(&c);
        set_member(&mut c, &[1], 1, Some(Says::Member)).unwrap();
        assert_eq!(rows(&c), before);
        assert_eq!(members(&c).unwrap()[&(1, 1)], Says::Member);
    }

    #[test]
    fn whose_a_file_is_lapses_with_its_content_and_can_be_decided_again() {
        let mut c = people();
        set_member(&mut c, &[1], 1, Some(Says::Member)).unwrap();
        c.execute("UPDATE files SET fp = 'b2:2' WHERE id = 1", [])
            .unwrap();
        assert!(members(&c).unwrap().is_empty());
        assert_eq!(set_member(&mut c, &[1], 1, Some(Says::Member)).unwrap(), 1);
        assert_eq!(members(&c).unwrap().len(), 1);
        assert_eq!(rows(&c), 1);
    }

    #[test]
    fn decisions_follow_a_merge() {
        let mut c = people();
        set_member(&mut c, &[1], 2, Some(Says::Member)).unwrap();
        set_member(&mut c, &[1], 1, Some(Says::NotMember)).unwrap();
        set_different(&mut c, 2, 3, true).unwrap();
        merge(&c, 2, Some(1));
        assert_eq!(
            members(&c).unwrap(),
            HashMap::from([((1, 1), Says::NotMember)])
        );
        assert_eq!(different(&c).unwrap(), HashSet::from([(1, 3)]));
        assert!(!set_different(&mut c, 1, 3, true).unwrap(), "already so");
        // taking it back takes back what was said about the person merged away
        assert!(set_different(&mut c, 3, 1, false).unwrap());
        set_member(&mut c, &[1], 1, None).unwrap();
        merge(&c, 2, None);
        assert!(members(&c).unwrap().is_empty() && different(&c).unwrap().is_empty());
    }

    #[test]
    fn two_persons_are_different_whichever_way_round() {
        let mut c = people();
        let v = crate::data_version(&c).unwrap();
        assert!(set_different(&mut c, 3, 1, true).unwrap());
        assert!(!set_different(&mut c, 1, 3, true).unwrap());
        assert_eq!(different(&c).unwrap(), HashSet::from([(1, 3)]));
        assert_eq!(crate::data_version(&c).unwrap(), v + 1);
        assert!(set_different(&mut c, 1, 3, false).unwrap());
        assert!(!set_different(&mut c, 1, 3, false).unwrap());
        assert!(different(&c).unwrap().is_empty());
        assert!(set_different(&mut c, 1, 3, true).unwrap());
        assert_eq!(rows(&c), 1);

        assert!(!set_different(&mut c, 1, 1, true).unwrap());
        assert!(!set_different(&mut c, 1, 99, true).unwrap());
        merge(&c, 2, Some(1));
        assert!(!set_different(&mut c, 1, 2, true).unwrap());
        assert_eq!(rows(&c), 1);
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

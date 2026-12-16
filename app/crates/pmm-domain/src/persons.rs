//! Keeping the `persons` rows in step with the folders' roles (design doc 2.4, "making persons"). Run after
//! `folder-stats`: each present `person` folder without a person gets a new person and becomes its primary
//! folder, and a folder whose role is no longer `person` lets go of its person. Person rows are never deleted
//! (a person without a folder is simply not shown), so running it again changes nothing.

use rusqlite::{Connection, TransactionBehavior};

/// The local time as the rest of the database writes it (pmm-fs's `log::NOW`).
const NOW: &str = "strftime('%Y-%m-%dT%H:%M:%f', 'now', 'localtime')";

/// What a [`sync_persons`] run changed.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SyncReport {
    /// the new persons, as (id, name), in (root, rel_dir) order
    pub created: Vec<(i64, String)>,
    /// how many folders let go of their person
    pub unlinked: usize,
}

impl SyncReport {
    pub fn changed(&self) -> bool {
        !self.created.is_empty() || self.unlinked > 0
    }
}

/// A new person's name: the last part of the folder's path, or the root's name for the root itself.
pub fn person_name(root: &str, rel_dir: &str) -> String {
    rel_dir
        .rsplit(['\\', '/'])
        .find(|s| !s.is_empty())
        .unwrap_or(root)
        .to_owned()
}

/// Bring `persons` and `folders.person_id` in line with the roles, in one transaction. Raises
/// `meta.data_version` when something changed, so the windows read again.
pub fn sync_persons(conn: &mut Connection) -> rusqlite::Result<SyncReport> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let mut report = SyncReport {
        unlinked: tx.execute(
            "UPDATE folders SET person_id = NULL, is_primary = 0 \
             WHERE person_id IS NOT NULL AND role <> 'person'",
            [],
        )?,
        ..SyncReport::default()
    };
    let new: Vec<(i64, String, String)> = {
        let mut stmt = tx.prepare(
            "SELECT id, root, rel_dir FROM folders \
             WHERE role = 'person' AND person_id IS NULL AND present = 1 ORDER BY root, rel_dir",
        )?;
        stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
            .collect::<rusqlite::Result<_>>()?
    };
    for (folder, root, rel_dir) in new {
        let name = person_name(&root, &rel_dir);
        let id: i64 = tx.query_row(
            &format!("INSERT INTO persons (name, created_at) VALUES (?1, {NOW}) RETURNING id"),
            [&name],
            |r| r.get(0),
        )?;
        tx.execute(
            "UPDATE folders SET person_id = ?1, is_primary = 1 WHERE id = ?2",
            [id, folder],
        )?;
        report.created.push((id, name));
    }
    if report.changed() {
        pmm_db::bump_data_version(&tx)?;
    }
    tx.commit()?;
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> Connection {
        let mut c = Connection::open_in_memory().unwrap();
        pmm_db::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO persons (id, name, created_at) VALUES (1, '山田', 't');
             INSERT INTO folders (root, rel_dir, role, role_source, person_id, is_primary) VALUES
                 ('人物別', '', 'category', 'estimated', NULL, 0),
                 ('人物別', '女優', 'category', 'estimated', NULL, 0),
                 ('人物別', '女優\\山田', 'person', 'owner', 1, 1),
                 ('人物別', '女優\\山田\\2020', 'content', 'estimated', NULL, 0),
                 ('人物別', '女優\\佐藤', 'person', 'estimated', NULL, 0),
                 ('人物別', '女優\\鈴木', 'person', 'estimated', NULL, 0),
                 ('人物別', '箱', 'sort', 'estimated', NULL, 0),
                 ('人物別', '消えた', 'person', 'estimated', NULL, 0),
                 ('単独', '', 'person', 'owner', NULL, 0);
             UPDATE folders SET present = 0 WHERE rel_dir = '消えた';",
        )
        .unwrap();
        c
    }

    /// (rel_dir, person_id, is_primary) of every folder of `root`, by rel_dir.
    fn links(c: &Connection, root: &str) -> Vec<(String, Option<i64>, i64)> {
        let mut stmt = c
            .prepare(
                "SELECT rel_dir, person_id, is_primary FROM folders WHERE root = ?1 ORDER BY rel_dir",
            )
            .unwrap();
        stmt.query_map([root], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
    }

    fn count(c: &Connection, sql: &str) -> i64 {
        c.query_row(sql, [], |r| r.get(0)).unwrap()
    }

    fn data_version(c: &Connection) -> i64 {
        pmm_db::data_version(c).unwrap()
    }

    #[test]
    fn the_name_is_the_last_part_of_the_folder() {
        assert_eq!(person_name("人物別", "女優\\山田"), "山田");
        assert_eq!(person_name("人物別", "女優/鈴木"), "鈴木");
        assert_eq!(person_name("人物別", "佐藤\\"), "佐藤");
        assert_eq!(person_name("単独", ""), "単独");
    }

    #[test]
    fn each_person_folder_without_a_person_gets_one() {
        let mut c = db();
        let before = data_version(&c);
        let r = sync_persons(&mut c).unwrap();
        let names: Vec<&str> = r.created.iter().map(|(_, n)| n.as_str()).collect();
        // (root, rel_dir) order; not the gone folder, not the one that already has a person
        assert_eq!(names, ["佐藤", "鈴木", "単独"]);
        assert_eq!(r.unlinked, 0);
        assert_eq!(data_version(&c), before + 1);
        let ids: Vec<i64> = r.created.iter().map(|(id, _)| *id).collect();
        assert!(ids.iter().all(|id| *id > 1));
        let got = links(&c, "人物別");
        let link = |rel: &str| got.iter().find(|(d, ..)| d == rel).unwrap().clone();
        assert_eq!(link("女優\\山田"), ("女優\\山田".into(), Some(1), 1));
        assert_eq!(link("女優\\佐藤"), ("女優\\佐藤".into(), Some(ids[0]), 1));
        assert_eq!(link("女優\\鈴木"), ("女優\\鈴木".into(), Some(ids[1]), 1));
        assert_eq!(link("消えた"), ("消えた".into(), None, 0));
        assert_eq!(link("女優\\山田\\2020").1, None);
        assert_eq!(links(&c, "単独"), [("".into(), Some(ids[2]), 1)]);
        let created_at: String = c
            .query_row(
                "SELECT created_at FROM persons WHERE id = ?1",
                [ids[0]],
                |r| r.get(0),
            )
            .unwrap();
        assert!(created_at.len() >= 19 && created_at.as_bytes()[10] == b'T');
    }

    #[test]
    fn running_it_again_changes_nothing() {
        let mut c = db();
        sync_persons(&mut c).unwrap();
        let persons = count(&c, "SELECT COUNT(*) FROM persons");
        let before = (links(&c, "人物別"), links(&c, "単独"), data_version(&c));
        let r = sync_persons(&mut c).unwrap();
        assert_eq!(r, SyncReport::default());
        assert!(!r.changed());
        assert_eq!(count(&c, "SELECT COUNT(*) FROM persons"), persons);
        assert_eq!(
            (links(&c, "人物別"), links(&c, "単独"), data_version(&c)),
            before
        );
    }

    #[test]
    fn a_folder_that_is_no_longer_a_person_lets_go_but_the_person_stays() {
        let mut c = db();
        sync_persons(&mut c).unwrap();
        let persons = count(&c, "SELECT COUNT(*) FROM persons");
        c.execute_batch(
            "UPDATE folders SET role = 'sort' WHERE rel_dir = '女優\\山田';
             UPDATE folders SET role = 'group', role_source = 'owner' WHERE rel_dir = '女優\\佐藤';",
        )
        .unwrap();
        let before = data_version(&c);
        let r = sync_persons(&mut c).unwrap();
        assert_eq!((r.created.len(), r.unlinked), (0, 2));
        assert_eq!(data_version(&c), before + 1);
        assert_eq!(count(&c, "SELECT COUNT(*) FROM persons"), persons);
        assert_eq!(
            count(
                &c,
                "SELECT COUNT(*) FROM persons WHERE id = 1 AND name = '山田'"
            ),
            1
        );
        let got = links(&c, "人物別");
        for rel in ["女優\\山田", "女優\\佐藤"] {
            let (_, person, primary) = got.iter().find(|(d, ..)| d == rel).unwrap();
            assert_eq!((*person, *primary), (None, 0), "{rel}");
        }
        // a later run leaves them alone
        assert_eq!(sync_persons(&mut c).unwrap(), SyncReport::default());
    }

    #[test]
    fn a_failure_writes_nothing() {
        let mut c = db();
        // 箱 (a sort folder) holds person 1, so the run unlinks it and makes 佐藤 before the trigger fails
        // it at 鈴木
        c.execute_batch(
            "UPDATE folders SET role = 'sort' WHERE rel_dir = '箱';
             CREATE TRIGGER fail AFTER INSERT ON persons WHEN NEW.name = '鈴木'
             BEGIN SELECT RAISE(ABORT, 'boom'); END;
             UPDATE folders SET person_id = 1 WHERE rel_dir = '箱';",
        )
        .unwrap();
        let before = (
            links(&c, "人物別"),
            count(&c, "SELECT COUNT(*) FROM persons"),
            data_version(&c),
        );
        assert!(sync_persons(&mut c).is_err());
        assert_eq!(
            (
                links(&c, "人物別"),
                count(&c, "SELECT COUNT(*) FROM persons"),
                data_version(&c)
            ),
            before
        );
    }
}

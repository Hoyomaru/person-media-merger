//! The folders of the person roots for the 「フォルダの役割」 screen (design doc 2.4, 6.3): their roles and
//! statistics, and the owner's choice of a role.

use rusqlite::{Connection, TransactionBehavior};

/// One present folder (a `folders` row).
#[derive(Debug, Clone, PartialEq)]
pub struct Folder {
    pub id: i64,
    pub root: String,
    /// "" is the root itself
    pub rel_dir: String,
    /// category, person, content, group, sort or unset
    pub role: String,
    /// the owner chose the role (`role_source='owner'`)
    pub by_owner: bool,
    pub needs_check: bool,
    pub n_direct: Option<i64>,
    pub n_tree: Option<i64>,
    pub n_faced_tree: Option<i64>,
    pub top_share: Option<f64>,
    pub second_share: Option<f64>,
    pub n_clusters: Option<i64>,
    /// the cover faces of the top 3 groups of faces, largest first
    pub top_face_ids: Vec<i64>,
}

/// `[1, 2, 3]` as folder-stats writes it (json.dumps of a list of ints); anything else is no faces.
fn face_ids(json: Option<String>) -> Vec<i64> {
    let Some(s) = json else {
        return Vec::new();
    };
    let inner = s.trim().trim_start_matches('[').trim_end_matches(']');
    inner
        .split(',')
        .filter_map(|p| p.trim().parse().ok())
        .collect()
}

/// Every present folder, by root and path.
pub fn folders(conn: &Connection) -> rusqlite::Result<Vec<Folder>> {
    let mut stmt = conn.prepare_cached(
        "SELECT id, root, rel_dir, role, role_source, needs_check, n_direct, n_tree, n_faced_tree,
                top_share, second_share, n_clusters, top_face_ids
         FROM folders WHERE present = 1 ORDER BY root, rel_dir",
    )?;
    stmt.query_map([], |r| {
        Ok(Folder {
            id: r.get(0)?,
            root: r.get(1)?,
            rel_dir: r.get(2)?,
            role: r.get(3)?,
            by_owner: r.get::<_, String>(4)? == "owner",
            needs_check: r.get::<_, i64>(5)? != 0,
            n_direct: r.get(6)?,
            n_tree: r.get(7)?,
            n_faced_tree: r.get(8)?,
            top_share: r.get(9)?,
            second_share: r.get(10)?,
            n_clusters: r.get(11)?,
            top_face_ids: face_ids(r.get(12)?),
        })
    })?
    .collect()
}

/// The present `category` folders, as (root, rel_dir), by root and path: where a new person's folder goes.
pub fn categories(conn: &Connection) -> rusqlite::Result<Vec<(String, String)>> {
    let mut stmt = conn.prepare_cached(
        "SELECT root, rel_dir FROM folders WHERE present = 1 AND role = 'category' ORDER BY root, rel_dir",
    )?;
    stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect()
}

/// The present `group` folders, as (root, rel_dir), by root and path: files to sort can go there too.
pub fn groups(conn: &Connection) -> rusqlite::Result<Vec<(String, String)>> {
    let mut stmt = conn.prepare_cached(
        "SELECT root, rel_dir FROM folders WHERE present = 1 AND role = 'group' ORDER BY root, rel_dir",
    )?;
    stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect()
}

/// The id of the present folder at (`root`, `rel_dir`), if there is one.
pub fn id_of(conn: &Connection, root: &str, rel_dir: &str) -> rusqlite::Result<Option<i64>> {
    use rusqlite::OptionalExtension;
    conn.query_row(
        "SELECT id FROM folders WHERE root = ?1 AND rel_dir = ?2 AND present = 1",
        [root, rel_dir],
        |r| r.get(0),
    )
    .optional()
}

/// How many folders wait for the owner to decide their role.
pub fn count_to_check(conn: &Connection) -> rusqlite::Result<usize> {
    conn.prepare_cached("SELECT COUNT(*) FROM folders WHERE present = 1 AND needs_check = 1")?
        .query_row([], |r| r.get::<_, i64>(0))
        .map(|n| n.unsigned_abs() as usize)
}

/// The roles the owner chooses (design doc 6.3: `C` `P` `G` `R`).
pub const OWNER_ROLES: [&str; 4] = ["category", "person", "group", "sort"];

/// Roles everything below of is the folder's content (the worker's `HOLDS_CONTENT`).
fn holds_content(role: &str) -> bool {
    matches!(role, "person" | "content" | "group" | "sort")
}

/// What [`set_role`] changed.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RoleChange {
    /// the folder's role, source or check mark changed
    pub changed: bool,
    /// estimated folders below that became `content`
    pub below: usize,
}

/// The owner chose `role` for folder `id` (design doc 2.4): `role_source='owner'`, and the check is done.
/// When the role holds content, the estimated folders below become `content`, as folder-stats would make
/// them; the owner's own choices below stay. Raises `meta.data_version` when something changed.
///
/// # Errors
/// Also when `role` is not one of [`OWNER_ROLES`] (the table's CHECK) or the folder does not exist.
pub fn set_role(conn: &mut Connection, id: i64, role: &str) -> rusqlite::Result<RoleChange> {
    if !OWNER_ROLES.contains(&role) {
        return Err(rusqlite::Error::InvalidParameterName(format!(
            "role {role}"
        )));
    }
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let (root, rel_dir): (String, String) = tx.query_row(
        "SELECT root, rel_dir FROM folders WHERE id = ?1",
        [id],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let changed = tx.execute(
        "UPDATE folders SET role = ?2, role_source = 'owner', needs_check = 0
         WHERE id = ?1 AND (role <> ?2 OR role_source <> 'owner' OR needs_check <> 0)",
        rusqlite::params![id, role],
    )? > 0;
    let below = if holds_content(role) {
        // below "" is the whole root; below "a" is "a\..." (compared as text: names may hold % and _)
        tx.execute(
            "UPDATE folders SET role = 'content', needs_check = 0
             WHERE root = ?1 AND present = 1 AND role_source = 'estimated' AND (role <> 'content' OR needs_check <> 0)
               AND (CASE WHEN ?2 = '' THEN rel_dir <> ''
                         ELSE substr(rel_dir, 1, length(?2) + 1) = ?2 || '\\' END)",
            rusqlite::params![root, rel_dir],
        )?
    } else {
        0
    };
    if changed || below > 0 {
        crate::bump_data_version(&tx)?;
    }
    tx.commit()?;
    Ok(RoleChange { changed, below })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> Connection {
        let mut c = Connection::open_in_memory().unwrap();
        crate::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO folders (id, root, rel_dir, role, role_source, needs_check, n_tree, top_face_ids) VALUES
                 (1, '人物別', '', 'category', 'estimated', 0, 9, '[]'),
                 (2, '人物別', '箱', 'sort', 'estimated', 1, 5, '[10, 20, 30]'),
                 (3, '人物別', '箱\\a', 'person', 'estimated', 0, 2, NULL),
                 (4, '人物別', '箱\\b', 'person', 'owner', 0, 2, NULL),
                 (5, '人物別', '箱_', 'person', 'estimated', 0, 1, NULL),
                 (6, '人物別', '消えた', 'person', 'estimated', 0, 1, NULL);
             UPDATE folders SET present = 0 WHERE id = 6;",
        )
        .unwrap();
        c
    }

    fn row(c: &Connection, id: i64) -> (String, String, i64) {
        c.query_row(
            "SELECT role, role_source, needs_check FROM folders WHERE id = ?1",
            [id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .unwrap()
    }

    #[test]
    fn the_present_folders_are_read_with_their_faces() {
        let c = db();
        let f = folders(&c).unwrap();
        let ids: Vec<i64> = f.iter().map(|f| f.id).collect();
        assert_eq!(ids, [1, 2, 3, 4, 5]);
        assert_eq!(f[1].top_face_ids, [10, 20, 30]);
        assert!(f[1].needs_check && !f[1].by_owner);
        assert!(f[0].top_face_ids.is_empty() && f[2].top_face_ids.is_empty());
        assert!(f[3].by_owner);
        assert_eq!(
            categories(&c).unwrap(),
            [("人物別".to_owned(), String::new())]
        );
        assert_eq!(id_of(&c, "人物別", "箱\\a").unwrap(), Some(3));
        assert_eq!(id_of(&c, "人物別", "消えた").unwrap(), None, "not present");
    }

    #[test]
    fn the_owners_role_is_written_and_the_estimated_folders_below_become_content() {
        let mut c = db();
        let v = crate::data_version(&c).unwrap();
        let r = set_role(&mut c, 2, "group").unwrap();
        assert_eq!(
            r,
            RoleChange {
                changed: true,
                below: 1
            }
        );
        assert_eq!(row(&c, 2), ("group".into(), "owner".into(), 0));
        assert_eq!(row(&c, 3).0, "content");
        assert_eq!(
            row(&c, 4),
            ("person".into(), "owner".into(), 0),
            "the owner's own stays"
        );
        assert_eq!(row(&c, 5).0, "person", "箱_ is not below 箱");
        assert_eq!(crate::data_version(&c).unwrap(), v + 1);

        // the same again changes nothing
        assert_eq!(set_role(&mut c, 2, "group").unwrap(), RoleChange::default());
        assert_eq!(crate::data_version(&c).unwrap(), v + 1);
    }

    #[test]
    fn a_category_leaves_the_folders_below_to_the_next_estimate() {
        let mut c = db();
        let r = set_role(&mut c, 2, "category").unwrap();
        assert_eq!(
            r,
            RoleChange {
                changed: true,
                below: 0
            }
        );
        assert_eq!(row(&c, 3).0, "person");
    }

    #[test]
    fn the_root_holds_everything_of_its_root() {
        let mut c = db();
        assert_eq!(set_role(&mut c, 1, "group").unwrap().below, 3);
    }

    #[test]
    fn only_the_owners_roles_are_taken() {
        let mut c = db();
        assert!(set_role(&mut c, 2, "content").is_err());
        assert!(set_role(&mut c, 99, "group").is_err());
        assert_eq!(row(&c, 2), ("sort".into(), "estimated".into(), 1));
    }
}

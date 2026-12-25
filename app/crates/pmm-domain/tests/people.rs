//! The operations on persons (M3 plan 3.6) on a made-up folder tree in a temporary folder, with a made-up
//! database. Never touches a real folder or database.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use rusqlite::{Connection, params};

use pmm_core::config::Settings;
use pmm_core::paths::split;
use pmm_domain::people::{self, TakeOut};
use pmm_fs::{Action, Plan, Report};

/// Person roots `P` and `Q`, and `Pre` to sort.
struct Env {
    dir: PathBuf,
    settings: Settings,
    conn: Connection,
}

impl Env {
    fn new() -> Env {
        static N: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "pmm-people-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&dir);
        for d in ["p", "q", "pre", "retreat"] {
            std::fs::create_dir_all(dir.join(d)).unwrap();
        }
        let s = dir.to_string_lossy().into_owned();
        let settings = Settings::from_toml(&format!(
            "[[roots]]\nname = 'P'\npath = '{s}\\p'\nkind = 'person'\n\n\
             [[roots]]\nname = 'Q'\npath = '{s}\\q'\nkind = 'person'\n\n\
             [[roots]]\nname = 'Pre'\npath = '{s}\\pre'\nkind = 'unsorted'\n\n\
             [move]\nretreat_dir = '{s}\\retreat'\n"
        ))
        .unwrap();
        let mut conn = Connection::open(dir.join("pmm.sqlite")).unwrap();
        pmm_db::apply_pragmas(&conn).unwrap();
        pmm_db::create_schema(&mut conn).unwrap();
        Env {
            dir,
            settings,
            conn,
        }
    }

    fn p(&self, rel: &str) -> String {
        format!("{}\\{rel}", self.dir.to_string_lossy())
    }

    fn split(&self, rel: &str) -> (String, String) {
        split(
            self.settings.roots.iter().map(|r| (&r.name, &r.path)),
            &self.p(rel),
        )
        .unwrap()
    }

    fn file(&self, rel: &str) -> i64 {
        std::fs::create_dir_all(Path::new(&self.p(rel)).parent().unwrap()).unwrap();
        std::fs::write(self.p(rel), rel).unwrap();
        let (root, path) = self.split(rel);
        self.conn
            .execute(
                "INSERT INTO files (root, rel_path, kind) VALUES (?1, ?2, 'image')",
                params![root, path],
            )
            .unwrap();
        self.conn.last_insert_rowid()
    }

    fn sidecar(&self, rel: &str, parent: i64) -> i64 {
        let id = self.file(rel);
        self.conn
            .execute(
                "UPDATE files SET kind = 'sidecar', parent_id = ?2 WHERE id = ?1",
                [id, parent],
            )
            .unwrap();
        id
    }

    fn folder(&self, rel: &str, role: &str, person: Option<i64>) {
        std::fs::create_dir_all(self.p(rel)).unwrap();
        let (root, path) = self.split(rel);
        self.conn
            .execute(
                "INSERT INTO folders (root, rel_dir, role, person_id, is_primary) \
                 VALUES (?1, ?2, ?3, ?4, ?4 IS NOT NULL)",
                params![root, path, role, person],
            )
            .unwrap();
    }

    fn person(&self, id: i64, rel: &str) {
        self.conn
            .execute(
                "INSERT INTO persons (id, name, created_at) VALUES (?1, ?2, 't')",
                params![id, rel.rsplit('\\').next().unwrap()],
            )
            .unwrap();
        self.folder(rel, "person", Some(id));
    }

    /// The rows scan gives the folders in the person roots that have none yet.
    fn scan(&self) {
        for (rel, what) in self.tree() {
            if what == "(dir)" && !rel.starts_with("pre") {
                let (root, path) = self.split(&rel);
                self.conn
                    .execute(
                        "INSERT OR IGNORE INTO folders (root, rel_dir) VALUES (?1, ?2)",
                        params![root, path],
                    )
                    .unwrap();
            }
        }
    }

    /// Every file and folder under the roots: path -> what is in the file.
    fn tree(&self) -> BTreeMap<String, String> {
        fn walk(dir: &Path, rel: &str, out: &mut BTreeMap<String, String>) {
            for e in std::fs::read_dir(dir).unwrap() {
                let e = e.unwrap();
                let rel = format!("{rel}\\{}", e.file_name().to_string_lossy());
                if e.path().is_dir() {
                    out.insert(rel.clone(), "(dir)".into());
                    walk(&e.path(), &rel, out);
                } else {
                    out.insert(rel, std::fs::read_to_string(e.path()).unwrap());
                }
            }
        }
        let mut out = BTreeMap::new();
        for root in ["p", "q", "pre"] {
            walk(&self.dir.join(root), root, &mut out);
        }
        out
    }

    /// Every present file and folder row, and every person.
    fn rows(&self) -> Vec<String> {
        self.conn
            .prepare(
                "SELECT 'file ' || id || ' ' || root || ' ' || rel_path FROM files WHERE present = 1 \
                 UNION ALL SELECT 'folder ' || id || ' ' || root || ' ' || rel_dir || ' ' || role || ' ' \
                     || COALESCE(person_id, '-') || is_primary FROM folders WHERE present = 1 \
                 UNION ALL SELECT 'person ' || id || ' ' || name || ' ' || COALESCE(merged_into, '-') FROM persons \
                 ORDER BY 1",
            )
            .unwrap()
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
    }

    fn run(&mut self, plan: &Plan, reason: &str) -> Report {
        assert!(
            !plan.steps.is_empty() || !plan.clean.is_empty(),
            "{:?}",
            plan.refused
        );
        let r = pmm_fs::run(&mut self.conn, &self.settings, plan, reason).unwrap();
        assert!(r.failed.is_empty(), "{:?}", r.failed);
        assert!(r.cleanup_failed.is_empty(), "{:?}", r.cleanup_failed);
        r
    }

    fn place(&self, id: i64) -> String {
        self.conn
            .query_row(
                "SELECT root || '|' || rel_path FROM files WHERE id = ?1 AND present = 1",
                [id],
                |r| r.get(0),
            )
            .unwrap()
    }

    fn merge_plan(&self, keep: i64, away: i64) -> Plan {
        people::plan_merge(&self.conn, &self.settings, keep, away).unwrap()
    }

    /// The decision, then the move: the batch.
    fn merge(&mut self, keep: i64, away: i64) -> Report {
        people::merge(&mut self.conn, &self.settings, keep, away).unwrap();
        let plan = self.merge_plan(keep, away);
        self.run(&plan, people::MERGE)
    }

    fn contents(&self, rel: &str) -> Option<String> {
        std::fs::read_to_string(self.p(rel)).ok()
    }
}

impl Drop for Env {
    fn drop(&mut self) {
        // Close the database first: Windows does not delete an open file, and the fields are dropped only after this.
        self.conn = Connection::open_in_memory().unwrap();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// g1\Alice (1), g2\Bob (2) with the categories g1 and g2, and a file that keeps g2.
fn two(env: &Env) {
    env.folder(r"p\g1", "category", None);
    env.folder(r"p\g2", "category", None);
    env.person(1, r"p\g1\Alice");
    env.person(2, r"p\g2\Bob");
    env.file(r"p\g2\keep.jpg");
}

#[test]
fn a_person_is_renamed_and_moved_to_another_category() {
    let mut env = Env::new();
    two(&env);
    let a = env.file(r"p\g1\Alice\a.jpg");
    env.file(r"p\g1\keep.jpg");
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());

    let plan = people::plan_rename(&env.conn, &env.settings, 1, "Alicia").unwrap();
    assert_eq!(env.tree(), tree, "a plan moves nothing");
    let first = env.run(&plan, people::RENAME).batch.unwrap();
    let plan = people::plan_category(&env.conn, &env.settings, 1, "P", "g2").unwrap();
    let second = env.run(&plan, people::CATEGORY).batch.unwrap();
    assert_eq!(env.place(a), r"P|g2\Alicia\a.jpg");
    assert!(env.rows().contains(&"person 1 Alicia -".to_owned()));

    for batch in [second, first] {
        let (r, back) = people::undo_merge(&mut env.conn, &env.settings, batch).unwrap();
        assert!(r.failed.is_empty() && back.is_empty());
    }
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn a_name_or_a_category_that_will_not_do_says_why() {
    let env = Env::new();
    two(&env);
    env.person(3, r"p\g2\alice");
    env.folder(r"p\g2\box", "sort", None);
    env.conn
        .execute_batch("INSERT INTO persons (id, name, created_at) VALUES (4, 'ghost', 't')")
        .unwrap();
    let rename = |p, n| people::plan_rename(&env.conn, &env.settings, p, n).unwrap_err();
    assert_eq!(rename(2, "ALICE"), "行き先に同じ名前があります");
    assert_eq!(rename(2, "Bob"), "今と同じ名前です");
    assert!(!rename(2, "a?b").is_empty());
    assert!(rename(4, "x").contains("主フォルダがありません"));
    assert!(rename(9, "x").contains("記録にありません"));
    let cat = |p, rel| people::plan_category(&env.conn, &env.settings, p, "P", rel).unwrap_err();
    assert_eq!(cat(1, "g2"), "行き先に同じ名前があります");
    assert_eq!(cat(1, "g1"), "今と同じ分類です");
    assert!(cat(1, r"g2\box").contains("分類"));
    // only the case changes: a rename
    assert!(people::plan_rename(&env.conn, &env.settings, 2, "BOB").is_ok());
}

#[test]
fn a_merge_keeps_the_subfolders_and_is_undone_with_its_decision() {
    let mut env = Env::new();
    two(&env);
    env.file(r"p\g1\Alice\x.jpg");
    env.file(r"p\g1\Alice\trip\t.jpg");
    env.folder(r"p\g1\Alice\trip", "content", None);
    let x = env.file(r"p\g2\Bob\X.jpg");
    let side = env.sidecar(r"p\g2\Bob\X.jpg.xmp", x);
    let t = env.file(r"p\g2\Bob\Trip\t.jpg");
    let deep = env.file(r"p\g2\Bob\Trip\day1\d.jpg");
    let solo = env.file(r"p\g2\Bob\solo\s.jpg");
    env.folder(r"p\g2\Bob\Trip", "content", None);
    env.folder(r"p\g2\Bob\solo", "content", None);
    std::fs::create_dir_all(env.p(r"p\g2\Bob\Trip\none")).unwrap();
    std::fs::write(env.p(r"p\g2\Bob\notes.txt"), "not scanned").unwrap();
    std::fs::write(env.p(r"p\g2\Bob\Thumbs.db"), "junk").unwrap();
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());

    people::merge(&mut env.conn, &env.settings, 1, 2).unwrap();
    assert_eq!(people::waiting(&env.conn).unwrap(), [(2, 1)]);
    let plan = env.merge_plan(1, 2);
    let whole: Vec<&str> = plan
        .steps
        .iter()
        .filter(|s| s.action == Action::MoveDir)
        .map(|s| s.src.rsplit('\\').next().unwrap())
        .collect();
    assert_eq!(whole, ["day1", "none", "solo"]);
    let report = env.run(&plan, people::MERGE);
    assert_eq!(env.place(x), r"P|g1\Alice\X (2).jpg");
    assert_eq!(env.place(side), r"P|g1\Alice\X (2).jpg.xmp");
    assert_eq!(env.place(t), r"P|g1\Alice\trip\t (2).jpg");
    assert_eq!(env.place(deep), r"P|g1\Alice\trip\day1\d.jpg");
    assert_eq!(env.place(solo), r"P|g1\Alice\solo\s.jpg");
    assert_eq!(
        env.contents(r"p\g1\Alice\notes.txt").as_deref(),
        Some("not scanned")
    );
    assert!(!Path::new(&env.p(r"p\g2\Bob")).exists());
    assert_eq!(people::waiting(&env.conn).unwrap(), []);
    assert!(
        people::unmerge(&mut env.conn, &env.settings, 2)
            .unwrap_err()
            .contains("先に移動を戻して")
    );

    let (r, back) =
        people::undo_merge(&mut env.conn, &env.settings, report.batch.unwrap()).unwrap();
    assert!(r.failed.is_empty(), "{:?}", r.failed);
    assert_eq!(back, [2]);
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn folders_with_a_role_of_their_own_stay_and_are_not_merged_into() {
    let mut env = Env::new();
    two(&env);
    // in Alice's: "pair" is a group to keep. In Bob's: "pair" is content, "with" holds another person's folder
    env.file(r"p\g1\Alice\pair\g.jpg");
    env.folder(r"p\g1\Alice\pair", "group", None);
    let pair = env.file(r"p\g2\Bob\pair\b.jpg");
    let with = env.file(r"p\g2\Bob\with\w.jpg");
    env.person(3, r"p\g2\Bob\with\Carol");
    let carol = env.file(r"p\g2\Bob\with\Carol\c.jpg");
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());
    people::merge(&mut env.conn, &env.settings, 1, 2).unwrap();
    let plan = env.merge_plan(1, 2);
    assert_eq!(plan.refused.len(), 1);
    assert!(plan.refused[0].src.ends_with(r"with\Carol"));
    let batch = env.run(&plan, people::MERGE).batch.unwrap();
    assert_eq!(env.place(pair), r"P|g1\Alice\pair (2)\b.jpg");
    assert_eq!(env.place(with), r"P|g1\Alice\with\w.jpg");
    assert_eq!(env.place(carol), r"P|g2\Bob\with\Carol\c.jpg");
    assert_eq!(
        people::waiting(&env.conn).unwrap(),
        [(2, 1)],
        "the folder is still there"
    );
    people::undo_merge(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn everyone_merged_before_comes_along_from_any_root() {
    let mut env = Env::new();
    two(&env);
    env.file(r"p\g1\Alice\a.jpg");
    let b = env.file(r"p\g2\Bob\trip\b.jpg");
    env.person(3, r"q\Bobby");
    env.file(r"q\keep.jpg");
    let c1 = env.file(r"q\Bobby\trip\b.jpg");
    let c2 = env.file(r"q\Bobby\trip\c.jpg");
    people::merge(&mut env.conn, &env.settings, 2, 3).unwrap(); // decided, not moved
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());
    let batch = env.merge(1, 2).batch.unwrap();
    // Bob's trip goes as a whole; Bobby's goes into it, though it is not on the disk when planned
    assert_eq!(env.place(b), r"P|g1\Alice\trip\b.jpg");
    assert_eq!(env.place(c1), r"P|g1\Alice\trip\b (2).jpg");
    assert_eq!(env.place(c2), r"P|g1\Alice\trip\c.jpg");
    assert_eq!(people::waiting(&env.conn).unwrap(), []);
    let (_, back) = people::undo_merge(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!(back, [2], "Bobby is still Bob");
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn a_merge_whose_undo_stopped_at_any_step_is_undone_with_its_decision() {
    let mut n = 1;
    let mut at = 0;
    while at < n {
        for restarted in [true, false] {
            let mut env = Env::new();
            two(&env);
            env.file(r"p\g1\Alice\a.jpg");
            env.folder(r"p\g1\Alice\trip", "content", None);
            env.file(r"p\g1\Alice\trip\t.jpg");
            env.file(r"p\g2\Bob\b.jpg");
            env.file(r"p\g2\Bob\trip\deep\t.jpg");
            env.scan();
            let (tree, rows) = (env.tree(), env.rows());
            let batch = env.merge(1, 2).batch.unwrap();
            let ids: Vec<i64> = env
                .conn
                .prepare("SELECT id FROM move_log WHERE batch = ?1 ORDER BY seq")
                .unwrap()
                .query_map([batch], |r| r.get(0))
                .unwrap()
                .collect::<rusqlite::Result<_>>()
                .unwrap();
            n = ids.len();
            // the disk changed, then the app stopped before it could write so
            env.conn
                .execute_batch(&format!(
                    "CREATE TEMP TRIGGER stop BEFORE UPDATE ON move_log WHEN NEW.id = {} \
                     AND NEW.state = 'undone' BEGIN SELECT RAISE(ABORT, 'stop'); END",
                    ids[at]
                ))
                .unwrap();
            assert!(people::undo_merge(&mut env.conn, &env.settings, batch).is_err());
            env.conn.execute_batch("DROP TRIGGER temp.stop").unwrap();
            if restarted {
                assert_eq!(people::recover(&mut env.conn, &env.settings).unwrap(), []);
            }
            if at > 0 || !restarted {
                let (r, back) = people::undo_merge(&mut env.conn, &env.settings, batch).unwrap();
                assert!(r.failed.is_empty(), "{at}: {:?}", r.failed);
                assert_eq!(back, [2], "{at}");
            }
            assert_eq!((env.tree(), env.rows()), (tree, rows), "{at}");
        }
        at += 1;
    }
    assert!(n > 3, "{n}");
}

#[test]
fn an_empty_person_folder_is_merged_by_removing_it() {
    let mut env = Env::new();
    two(&env);
    env.file(r"p\g1\Alice\a.jpg");
    std::fs::write(env.p(r"p\g2\Bob\Thumbs.db"), "junk").unwrap();
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());
    let r = env.merge(1, 2);
    assert_eq!((r.moved, r.removed_dirs, r.retreated_junk), (0, 1, 1));
    assert_eq!(people::waiting(&env.conn).unwrap(), []);
    let (_, back) = people::undo_merge(&mut env.conn, &env.settings, r.batch.unwrap()).unwrap();
    assert_eq!(back, [2]);
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn what_did_not_move_waits_and_a_second_run_takes_it() {
    let mut env = Env::new();
    two(&env);
    env.file(r"p\g1\Alice\a.jpg");
    let b = env.file(r"p\g2\Bob\b.jpg");
    let c = env.file(r"p\g2\Bob\c.jpg");
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());
    people::merge(&mut env.conn, &env.settings, 1, 2).unwrap();
    let plan = env.merge_plan(1, 2);
    // something takes c.jpg's place after the plan
    std::fs::write(env.p(r"p\g1\Alice\c.jpg"), "other").unwrap();
    let r = pmm_fs::run(&mut env.conn, &env.settings, &plan, people::MERGE).unwrap();
    assert_eq!((r.moved, r.failed.len()), (1, 1));
    let e = people::unmerge(&mut env.conn, &env.settings, 2).unwrap_err();
    assert!(e.contains("一部"), "{e}");
    assert_eq!(people::waiting(&env.conn).unwrap(), [(2, 1)]);
    std::fs::remove_file(env.p(r"p\g1\Alice\c.jpg")).unwrap();

    let plan = env.merge_plan(1, 2);
    let second = env.run(&plan, people::MERGE).batch.unwrap();
    assert_eq!(
        (env.place(b), env.place(c)),
        (r"P|g1\Alice\b.jpg".into(), r"P|g1\Alice\c.jpg".into())
    );
    // the decision holds while the first move does
    let (_, back) = people::undo_merge(&mut env.conn, &env.settings, second).unwrap();
    assert!(back.is_empty());
    let (_, back) = people::undo_merge(&mut env.conn, &env.settings, r.batch.unwrap()).unwrap();
    assert_eq!(back, [2]);
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn a_decision_alone_is_taken_back_and_bad_merges_are_refused() {
    let mut env = Env::new();
    two(&env);
    env.person(3, r"p\g1\Alice\inner");
    let rows = env.rows();
    people::merge(&mut env.conn, &env.settings, 1, 2).unwrap();
    for (keep, away) in [(1, 1), (1, 2), (2, 1), (1, 9), (9, 1)] {
        assert!(
            people::merge(&mut env.conn, &env.settings, keep, away).is_err(),
            "{keep} {away}"
        );
    }
    people::unmerge(&mut env.conn, &env.settings, 2).unwrap();
    assert!(people::unmerge(&mut env.conn, &env.settings, 2).is_err());
    assert_eq!(env.rows(), rows);
    for (keep, away) in [(1, 3), (3, 1)] {
        let e = people::plan_merge(&env.conn, &env.settings, keep, away).unwrap_err();
        assert!(e.contains("もう片方の中"), "{e}");
    }
}

#[test]
fn files_are_taken_out_to_a_person_a_new_one_or_the_sorting_root() {
    let mut env = Env::new();
    two(&env);
    let a = env.file(r"p\g1\Alice\sub\a.jpg");
    let side = env.sidecar(r"p\g1\Alice\sub\a.jpg.xmp", a);
    let b = env.file(r"p\g1\Alice\b.jpg");
    let c = env.file(r"p\g1\Alice\c.jpg");
    env.file(r"p\g1\Alice\keep.jpg");
    env.file(r"p\g2\Bob\a.jpg");
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());
    let new = |name: &str| TakeOut::New {
        root: "P".into(),
        parent: "g2".into(),
        name: name.into(),
    };
    let mut batches = Vec::new();
    for (file, to) in [
        (a, TakeOut::Person(2)),
        (b, new("Carol")),
        (c, TakeOut::Unsorted),
    ] {
        let plan = people::plan_take_out(&env.conn, &env.settings, &[file, file], &to).unwrap();
        batches.push(env.run(&plan, people::TAKE_OUT).batch.unwrap());
    }
    assert_eq!(env.place(a), r"P|g2\Bob\a (2).jpg");
    assert_eq!(env.place(side), r"P|g2\Bob\a (2).jpg.xmp");
    assert_eq!(env.place(b), r"P|g2\Carol\b.jpg");
    assert_eq!(env.place(c), r"Pre|外した\c.jpg");

    let e = |files: &[i64], to| {
        people::plan_take_out(&env.conn, &env.settings, files, &to).unwrap_err()
    };
    assert!(e(&[c], new("bob")).contains("もうあります"));
    assert!(e(&[a], TakeOut::Person(2)).contains("もうその行き先"));
    assert!(e(&[999], TakeOut::Unsorted).contains("ありません"));

    for batch in batches.into_iter().rev() {
        people::undo_merge(&mut env.conn, &env.settings, batch).unwrap();
    }
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn a_new_person_where_a_merged_one_was_is_someone_else_until_it_is_undone() {
    let mut env = Env::new();
    two(&env);
    let a = env.file(r"p\g1\Alice\a.jpg");
    env.file(r"p\g1\Alice\keep.jpg");
    env.file(r"p\g2\Bob\b.jpg");
    env.scan();
    let (tree, rows) = (env.tree(), env.rows());
    let merged = env.merge(1, 2).batch.unwrap();
    let (tree_merged, rows_merged) = (env.tree(), env.rows());

    let to = TakeOut::New {
        root: "P".into(),
        parent: "g2".into(),
        name: "Bob".into(),
    };
    let plan = people::plan_take_out(&env.conn, &env.settings, &[a], &to).unwrap();
    let made = env.run(&plan, people::TAKE_OUT).batch.unwrap();
    let folder = pmm_db::folders::id_of(&env.conn, "P", r"g2\Bob")
        .unwrap()
        .unwrap();
    people::leave_merged(&mut env.conn, folder, made).unwrap();
    pmm_db::folders::set_role(&mut env.conn, folder, "person").unwrap();
    let sync = pmm_domain::persons::sync_persons(&mut env.conn).unwrap();
    assert_eq!(sync.created, [(3, "Bob".to_owned())]);
    assert_eq!(people::waiting(&env.conn).unwrap(), []);
    // the merge cannot be undone before it
    assert!(people::undo_merge(&mut env.conn, &env.settings, merged).is_err());

    people::undo_merge(&mut env.conn, &env.settings, made).unwrap();
    let without_the_new = |env: &Env| -> Vec<String> {
        let rows = env.rows().into_iter();
        rows.filter(|r| r != "person 3 Bob -").collect()
    };
    assert_eq!(
        (env.tree(), without_the_new(&env)),
        (tree_merged, rows_merged)
    );
    let (r, back) = people::undo_merge(&mut env.conn, &env.settings, merged).unwrap();
    assert!(r.failed.is_empty(), "{:?}", r.failed);
    assert_eq!(back, [2]);
    assert_eq!((env.tree(), without_the_new(&env)), (tree, rows));
    let kept: i64 = env
        .conn
        .query_row(
            "SELECT COUNT(*) FROM meta WHERE key LIKE 'former_person:%'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(kept, 0);
}

#[test]
fn a_persons_folder_renamed_outside_is_not_made_again() {
    let mut env = Env::new();
    two(&env);
    env.file(r"p\g1\Alice\a.jpg");
    let b = env.file(r"p\g2\Bob\b.jpg");
    env.scan();
    std::fs::rename(env.p(r"p\g1\Alice"), env.p(r"p\g1\Alice 2")).unwrap();
    let tree = env.tree();
    let e = people::plan_take_out(&env.conn, &env.settings, &[b], &TakeOut::Person(1)).unwrap_err();
    assert!(e.contains("走査"), "{e}");
    let e = people::plan_merge(&env.conn, &env.settings, 1, 2).unwrap_err();
    assert!(e.contains("Alice"), "{e}");
    // the decision holds, and its move waits for the scan
    let m = people::merge_and_move(&mut env.conn, &env.settings, 1, 2, false).unwrap();
    assert!(m.waits && m.moved == 0 && m.why.unwrap().contains("走査"));
    assert_eq!(env.tree(), tree);
}

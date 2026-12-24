//! Retreating frame grabs (M4 plan 4.5) on a made-up folder tree in a temporary folder, with a made-up database.
//! Never touches a real folder or database.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use rusqlite::{Connection, params};

use pmm_core::config::Settings;
use pmm_domain::framegrab::{RETREAT, plan_retreat};

/// `Pre` to sort, and a retreat folder.
struct Env {
    dir: PathBuf,
    settings: Settings,
    conn: Connection,
}

impl Env {
    fn new() -> Env {
        static N: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "pmm-framegrab-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&dir);
        for d in ["pre", "retreat"] {
            std::fs::create_dir_all(dir.join(d)).unwrap();
        }
        let s = dir.to_string_lossy().into_owned();
        let settings = Settings::from_toml(&format!(
            "[[roots]]\nname = 'Pre'\npath = '{s}\\pre'\nkind = 'unsorted'\n\n\
             [move]\nretreat_dir = '{s}\\retreat'\nretreat_framegrab_dirname = '_grabs'\n"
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

    /// A file under `pre`, on the disk and in the database.
    fn file(&self, rel: &str, kind: &str, parent: Option<i64>) -> i64 {
        let path = self.p(&format!("pre\\{rel}"));
        std::fs::create_dir_all(Path::new(&path).parent().unwrap()).unwrap();
        std::fs::write(&path, rel).unwrap();
        self.conn
            .execute(
                "INSERT INTO files (root, rel_path, kind, parent_id) VALUES ('Pre', ?1, ?2, ?3)",
                params![rel, kind, parent],
            )
            .unwrap();
        self.conn.last_insert_rowid()
    }

    fn grab(&self, image: i64, video: i64, status: &str) -> i64 {
        self.conn
            .execute(
                "INSERT INTO framegrab_matches (image_id, video_id, pts, ncc, inliers, scale, not_grab, status) \
                 VALUES (?1, ?2, 1.0, 0.95, 100, 0.5, 0, ?3)",
                params![image, video, status],
            )
            .unwrap();
        self.conn.last_insert_rowid()
    }

    /// Every file and folder under the temporary folder but the database: path -> what is in the file.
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
        for d in ["pre", "retreat"] {
            walk(&self.dir.join(d), d, &mut out);
        }
        out
    }

    /// The matches' states, and the files' places.
    fn rows(&self) -> Vec<String> {
        self.conn
            .prepare(
                "SELECT 'grab ' || id || ' ' || status || ' ' || (decided_at IS NOT NULL) FROM framegrab_matches \
                 UNION ALL SELECT 'file ' || id || ' ' || root || ' ' || rel_path || ' ' || present FROM files \
                 ORDER BY 1",
            )
            .unwrap()
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
    }

    fn status(&self, id: i64) -> String {
        self.conn
            .query_row(
                "SELECT status FROM framegrab_matches WHERE id = ?1",
                [id],
                |r| r.get(0),
            )
            .unwrap()
    }
}

impl Drop for Env {
    fn drop(&mut self) {
        // Close the database first: Windows does not delete an open file, and the fields are dropped only after this.
        self.conn = Connection::open_in_memory().unwrap();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[test]
fn a_frame_grab_is_retreated_with_its_sidecar_and_undone() {
    let mut env = Env::new();
    let video = env.file(r"v\clip.mp4", "video", None);
    let x = env.file(r"a\b\x.jpg", "image", None);
    let side = env.file(r"a\b\x.jpg.xmp", "sidecar", Some(x));
    let y = env.file("y.jpg", "image", None);
    let z = env.file("z.jpg", "image", None);
    let gx = env.grab(x, video, "open");
    let gx2 = env.grab(x, video, "open"); // the same image twice
    let gy = env.grab(y, video, "open");
    let gz = env.grab(z, video, "dismissed");
    let (tree, rows) = (env.tree(), env.rows());

    let plan = plan_retreat(&env.conn, &env.settings, &[gx, gx2, gz]).unwrap();
    let moved: Vec<(&str, Option<i64>)> = plan
        .steps
        .iter()
        .filter(|s| s.action.is_file())
        .map(|s| (s.dst.rsplit('\\').next().unwrap(), s.file_id))
        .collect();
    assert_eq!(
        moved,
        [("x.jpg", Some(x)), ("x.jpg.xmp", Some(side))],
        "z is dismissed"
    );
    let report = pmm_fs::run(&mut env.conn, &env.settings, &plan, RETREAT).unwrap();
    assert!(report.failed.is_empty(), "{:?}", report.failed);
    assert_eq!(report.moved, 2);
    let batch = report.batch.unwrap();

    // into the retreat folder, in the shape of the folders it was in; the emptied folders cleaned up
    let now = env.tree();
    assert_eq!(now[r"retreat\_grabs\Pre\a\b\x.jpg"], r"a\b\x.jpg");
    assert_eq!(now[r"retreat\_grabs\Pre\a\b\x.jpg.xmp"], r"a\b\x.jpg.xmp");
    assert!(!now.contains_key(r"pre\a"), "{now:?}");
    assert_eq!(now[r"pre\v\clip.mp4"], r"v\clip.mp4", "the video stays");
    assert_eq!(
        (env.status(gx), env.status(gx2)),
        ("retreated".into(), "retreated".into())
    );
    assert_eq!(
        (env.status(gy), env.status(gz)),
        ("open".into(), "dismissed".into())
    );
    let open: Vec<i64> = pmm_db::framegrab::open(&env.conn)
        .unwrap()
        .iter()
        .map(|m| m.id)
        .collect();
    assert_eq!(open, [gy]);
    let reason: String = env
        .conn
        .query_row(
            "SELECT reason FROM move_log WHERE batch = ?1 AND action = 'retreat' LIMIT 1",
            [batch],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(reason, "framegrab");
    // retreated already: nothing more to plan
    assert!(plan_retreat(&env.conn, &env.settings, &[gx]).is_err());

    pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!((env.tree(), env.rows()), (tree, rows));
}

#[test]
fn an_image_no_longer_on_the_disk_fails_and_stays_open() {
    let mut env = Env::new();
    let video = env.file("clip.mp4", "video", None);
    let y = env.file("y.jpg", "image", None);
    let gy = env.grab(y, video, "open");
    let plan = plan_retreat(&env.conn, &env.settings, &[gy]).unwrap();
    std::fs::remove_file(env.p(r"pre\y.jpg")).unwrap();
    let report = pmm_fs::run(&mut env.conn, &env.settings, &plan, RETREAT).unwrap();
    assert_eq!(report.moved, 0);
    assert_eq!(report.failed[0].error, "元がありません");
    assert_eq!(env.status(gy), "open");
    let failed: String = env
        .conn
        .query_row(
            "SELECT state FROM move_log WHERE action = 'retreat'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(failed, "failed", "recorded as it went");
}

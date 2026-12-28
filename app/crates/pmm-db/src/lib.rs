//! SQLite access: connection, schema version and upgrades, the reads each screen needs (design doc 6.1).
//!
//! The schema's master copy is `schema/pmm.sql` (design doc 2.3), built in with `include_str!`. This crate owns
//! its versions; pmm-worker only checks `meta.schema_version` and stops on a mismatch.
//!
//! The app opens an existing database (pmm-worker `init` or `demo` makes it): [`open`] for writing, which
//! upgrades an older version first, and [`open_read_only`] for the screens' reads (design doc 5.1).

use std::fmt;
use std::path::{Path, PathBuf};

use rusqlite::{Connection, OpenFlags, OptionalExtension, TransactionBehavior};

pub mod backup;
pub mod folders;
pub mod framegrab;
pub mod people;
pub mod reads;
pub mod search;
pub mod sorting;
pub mod verdicts;

/// The whole schema of a new database, version [`SCHEMA_VERSION`].
pub const SCHEMA_SQL: &str = include_str!("../../../../schema/pmm.sql");

/// `meta.schema_version` of a database made from [`SCHEMA_SQL`].
pub const SCHEMA_VERSION: &str = "5";

/// The database's file name in data_dir.
pub const DB_NAME: &str = "pmm.sqlite";

/// Refuses a database an [`Upgrade`] is not for.
pub type Check = fn(&Connection) -> Result<(), DbError>;

/// One step from version `from` to `from + 1`, run in the same transaction as the version change.
#[derive(Debug, Clone, Copy)]
pub struct Upgrade {
    pub from: u32,
    pub sql: &'static str,
    /// Whether the database can take the step at all; asked before it is backed up and changed.
    pub check: Option<Check>,
}

/// The steps from each older version. To change the schema: change schema/pmm.sql and [`SCHEMA_VERSION`],
/// add the step here, keep the old schema as tests/fixtures/schema_v{old}.sql, and update
/// tests/golden/schema_objects.json (its tests compare a new and an upgraded database against it).
pub const UPGRADES: &[Upgrade] = &[
    // 2: each person's representative faces (M3 plan 3.1)
    Upgrade {
        from: 1,
        sql: "CREATE TABLE person_reps (
                  person_id INTEGER NOT NULL,
                  rank      INTEGER NOT NULL,
                  face_id   INTEGER NOT NULL,
                  run_id    INTEGER NOT NULL REFERENCES worker_runs(id),
                  PRIMARY KEY (person_id, rank)
              );",
        check: None,
    },
    // 3: the newer models' vectors (models plan 3.15). A CHECK cannot be changed in place, so feature_shards and
    // match_candidates are made anew with their rows (no table refers to either). The vectors so far are buffalo_l's.
    Upgrade {
        from: 2,
        sql: "CREATE TABLE face_vecs (
                  face_id INTEGER NOT NULL REFERENCES faces(id) ON DELETE CASCADE,
                  kind    TEXT NOT NULL CHECK (kind IN ('face_kprpe')),
                  shard   INTEGER NOT NULL,
                  row     INTEGER NOT NULL,
                  PRIMARY KEY (face_id, kind)
              ) WITHOUT ROWID;
              CREATE TABLE frame_vecs (
                  frame_id INTEGER NOT NULL REFERENCES frames(id) ON DELETE CASCADE,
                  kind     TEXT NOT NULL CHECK (kind IN ('siglip2','dinov3')),
                  shard    INTEGER NOT NULL,
                  row      INTEGER NOT NULL,
                  PRIMARY KEY (frame_id, kind)
              ) WITHOUT ROWID;

              ALTER TABLE feature_shards RENAME TO feature_shards_v2;
              CREATE TABLE feature_shards (
                  id INTEGER PRIMARY KEY,
                  kind TEXT NOT NULL CHECK (kind IN ('dino','face','face_kprpe','siglip2','dinov3')),
                  path TEXT NOT NULL,
                  dim INTEGER,
                  committed_rows INTEGER
              );
              INSERT INTO feature_shards (id, kind, path, dim, committed_rows)
                  SELECT id, kind, path, dim, committed_rows FROM feature_shards_v2;
              DROP TABLE feature_shards_v2;

              ALTER TABLE match_candidates RENAME TO match_candidates_v2;
              DROP INDEX idx_match_person;
              CREATE TABLE match_candidates (
                  file_id     INTEGER NOT NULL,
                  rank        INTEGER NOT NULL,
                  person_id   INTEGER NOT NULL,
                  score       REAL NOT NULL,
                  via         TEXT NOT NULL CHECK (via IN ('face','same_content','scene')),
                  q_face_id   INTEGER, ref_face_id INTEGER,
                  run_id      INTEGER NOT NULL REFERENCES worker_runs(id),
                  PRIMARY KEY (file_id, rank)
              );
              INSERT INTO match_candidates
                  (file_id, rank, person_id, score, via, q_face_id, ref_face_id, run_id)
                  SELECT file_id, rank, person_id, score, via, q_face_id, ref_face_id, run_id
                  FROM match_candidates_v2;
              DROP TABLE match_candidates_v2;
              CREATE INDEX idx_match_person ON match_candidates(person_id);

              INSERT INTO meta (key, value) VALUES ('face_model', 'buffalo_l');",
        check: None,
    },
    // 4: which vectors an image's frame-grab check used (M4 plan 4.1), so the images the old pmm checked with DINOv2
    // can be checked again with DINOv3. Made anew with its rows (no table refers to it): a NOT NULL column without
    // a default cannot be added in place, and every row so far is the old pmm's.
    Upgrade {
        from: 3,
        sql: "ALTER TABLE framegrab_checked RENAME TO framegrab_checked_v3;
              CREATE TABLE framegrab_checked (
                  image_id INTEGER PRIMARY KEY REFERENCES files(id),
                  fp TEXT, checked_at TEXT, matched INTEGER,
                  kind TEXT NOT NULL CHECK (kind IN ('dino','dinov3'))
              );
              INSERT INTO framegrab_checked (image_id, fp, checked_at, matched, kind)
                  SELECT image_id, fp, checked_at, matched, 'dino' FROM framegrab_checked_v3;
              DROP TABLE framegrab_checked_v3;",
        check: None,
    },
    // 5: without the places of buffalo_l's (faces.emb_*) and DINOv2's (frames.dino_*) vectors, which nothing reads any
    // more (M5 plan 5.5). The vectors' files stay. feature_shards is made anew for its CHECK,
    // as in 3. A database without a face yet is simply set to the face model of now.
    Upgrade {
        from: 4,
        sql: "ALTER TABLE frames DROP COLUMN dino_shard;
              ALTER TABLE frames DROP COLUMN dino_row;
              ALTER TABLE faces DROP COLUMN emb_shard;
              ALTER TABLE faces DROP COLUMN emb_row;

              ALTER TABLE feature_shards RENAME TO feature_shards_v4;
              CREATE TABLE feature_shards (
                  id INTEGER PRIMARY KEY,
                  kind TEXT NOT NULL CHECK (kind IN ('face_kprpe','siglip2','dinov3')),
                  path TEXT NOT NULL,
                  dim INTEGER,
                  committed_rows INTEGER
              );
              INSERT INTO feature_shards (id, kind, path, dim, committed_rows)
                  SELECT id, kind, path, dim, committed_rows FROM feature_shards_v4
                  WHERE kind NOT IN ('dino','face');
              DROP TABLE feature_shards_v4;

              UPDATE meta SET value = 'face_kprpe' WHERE key = 'face_model';",
        check: Some(uses_the_face_model_of_now),
    },
];

/// The step to 5 takes the older face model's vectors away. A database whose faces are still told apart by them would
/// be left without any, so it is refused as it is.
fn uses_the_face_model_of_now(conn: &Connection) -> Result<(), DbError> {
    let old: bool = conn.query_row(
        "SELECT EXISTS (SELECT 1 FROM faces)
             AND NOT EXISTS (SELECT 1 FROM meta WHERE key = 'face_model' AND value = 'face_kprpe')",
        [],
        |r| r.get(0),
    )?;
    if old {
        return Err(DbError::OldFaceModel);
    }
    Ok(())
}

/// Why the database could not be used. `Display` is the message shown on screen (Japanese).
#[derive(Debug)]
pub enum DbError {
    /// No database at the path (the app never makes one: `pmm-worker init` or `demo` does).
    Missing(PathBuf),
    /// No `meta.schema_version`: not a pmm database, or the old pmm's.
    NoVersion,
    /// A version this app cannot read (newer than it, or not a number).
    Unsupported(String),
    /// No upgrade step from this version.
    NoUpgrade(u32),
    /// Its faces are told apart by the older face model, which this app no longer has (version 4 and before).
    OldFaceModel,
    Sqlite(rusqlite::Error),
    /// A backup's file could not be made, renamed or removed ([`backup`]).
    Backup(std::io::Error),
}

impl DbError {
    /// There is no room on the disk.
    pub fn is_disk_full(&self) -> bool {
        match self {
            DbError::Sqlite(e) => e.sqlite_error_code() == Some(rusqlite::ErrorCode::DiskFull),
            DbError::Backup(e) => e.kind() == std::io::ErrorKind::StorageFull,
            _ => false,
        }
    }
}

impl fmt::Display for DbError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            DbError::Missing(p) => write!(f, "DB がありません: {}", p.display()),
            DbError::NoVersion => f.write_str(
                "DB の版がわかりません（新しい pmm の DB ではありません。旧 pmm の DB は移行してから使います）",
            ),
            DbError::Unsupported(v) => write!(
                f,
                "DB の版 {v} はこのアプリでは開けません（このアプリは版 {SCHEMA_VERSION} まで）"
            ),
            DbError::NoUpgrade(v) => write!(f, "DB の版 {v} から上げる手順がありません"),
            DbError::OldFaceModel => f.write_str(
                "この DB は古い顔のモデルのままなので、このアプリでは開けません（DB は変えていません）",
            ),
            DbError::Sqlite(e) => write!(f, "DB を読み書きできません: {e}"),
            DbError::Backup(e) => write!(f, "DB のバックアップを書けません: {e}"),
        }
    }
}

impl std::error::Error for DbError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            DbError::Sqlite(e) => Some(e),
            DbError::Backup(e) => Some(e),
            _ => None,
        }
    }
}

impl From<rusqlite::Error> for DbError {
    fn from(e: rusqlite::Error) -> Self {
        DbError::Sqlite(e)
    }
}

/// The connection rules of design doc 5.1, for every connection the app opens.
pub fn apply_pragmas(conn: &Connection) -> rusqlite::Result<()> {
    // journal_mode answers with the mode it ended up in ("memory" for an in-memory database)
    let _mode: String = conn.query_row("PRAGMA journal_mode=WAL", [], |r| r.get(0))?;
    conn.execute_batch("PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;")
}

/// Make every table and index of a new, empty database in one transaction.
pub fn create_schema(conn: &mut Connection) -> rusqlite::Result<()> {
    let tx = conn.transaction()?;
    tx.execute_batch(SCHEMA_SQL)?;
    tx.commit()
}

/// `meta.schema_version`, or `None` if the row (or the table) is missing.
pub fn schema_version(conn: &Connection) -> rusqlite::Result<Option<String>> {
    let has_meta: bool = conn.query_row(
        "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta')",
        [],
        |r| r.get(0),
    )?;
    if !has_meta {
        return Ok(None);
    }
    conn.query_row(
        "SELECT value FROM meta WHERE key = 'schema_version'",
        [],
        |r| r.get(0),
    )
    .optional()
}

fn current() -> u32 {
    SCHEMA_VERSION.parse().expect("SCHEMA_VERSION is a number")
}

fn version_of(conn: &Connection) -> Result<u32, DbError> {
    let v = schema_version(conn)?.ok_or(DbError::NoVersion)?;
    v.parse().map_err(|_| DbError::Unsupported(v))
}

/// Bring the database to version `target` with `steps`, one transaction per step. Returns the versions run
/// from (empty when it was already at `target`).
pub fn upgrade_with(
    conn: &mut Connection,
    target: u32,
    steps: &[Upgrade],
) -> Result<Vec<u32>, DbError> {
    let mut done = Vec::new();
    loop {
        let v = version_of(conn)?;
        if v == target {
            return Ok(done);
        }
        if v > target {
            return Err(DbError::Unsupported(v.to_string()));
        }
        let step = steps
            .iter()
            .find(|s| s.from == v)
            .ok_or(DbError::NoUpgrade(v))?;
        if let Some(check) = step.check {
            check(conn)?;
        }
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        // the version is read again inside the write lock: another process may have upgraded meanwhile
        if version_of(&tx)? == v {
            tx.execute_batch(step.sql)?;
            tx.execute(
                "UPDATE meta SET value = ?1 WHERE key = 'schema_version'",
                [(v + 1).to_string()],
            )?;
            done.push(v);
        }
        tx.commit()?;
    }
}

/// Open the database at `path` for writing: the connection rules, then the version is checked and an older
/// one upgraded ([`UPGRADES`]), after a backup of it as it was ([`backup::before_upgrade`]; no backup, no
/// upgrade). A missing file is an error, never a new empty database.
pub fn open(path: &Path) -> Result<Connection, DbError> {
    open_with(path, current(), UPGRADES)
}

/// [`open`] up to version `target` with `steps` (tests give their own).
pub fn open_with(path: &Path, target: u32, steps: &[Upgrade]) -> Result<Connection, DbError> {
    if !path.is_file() {
        return Err(DbError::Missing(path.to_owned()));
    }
    let mut conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    apply_pragmas(&conn)?;
    let v = version_of(&conn)?;
    if v < target {
        if let Some(check) = steps.iter().find(|s| s.from == v).and_then(|s| s.check) {
            check(&conn)?; // refused before a backup is made, at every start
        }
        backup::before_upgrade(&conn, path, v)?;
    }
    upgrade_with(&mut conn, target, steps)?;
    Ok(conn)
}

/// How much of the database file a read-only connection maps into memory: more than it is ever expected to be.
const READ_MMAP_BYTES: i64 = 1 << 30;

/// A read-only connection for the screens (design doc 5.1): it never writes, even by mistake. Open it after
/// [`open`] has checked and upgraded the database; it only checks that the version is this app's.
///
/// It reads the file through a memory map: the screens go through whole tables again and again, far more than
/// SQLite's own page cache (2 MB) holds, and this spares a system call and a copy per page. The pages are the
/// system's file cache, not memory of the app's own. Only for reading: the file is on a local disk, and a connection
/// that writes gains nothing from it.
pub fn open_read_only(path: &Path) -> Result<Connection, DbError> {
    if !path.is_file() {
        return Err(DbError::Missing(path.to_owned()));
    }
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.execute_batch("PRAGMA busy_timeout=5000; PRAGMA query_only=ON;")?;
    // answers with the size it took (0: this SQLite has no memory maps, and reads as usual)
    let _mapped: i64 = conn.query_row(&format!("PRAGMA mmap_size={READ_MMAP_BYTES}"), [], |r| {
        r.get(0)
    })?;
    let v = version_of(&conn)?;
    if v != current() {
        return Err(DbError::Unsupported(v.to_string()));
    }
    Ok(conn)
}

/// `meta.data_version`: raised by every change that makes the candidates stale (design doc 6.4). The screens
/// poll it and read again when it moves.
pub fn data_version(conn: &Connection) -> rusqlite::Result<i64> {
    conn.query_row(
        "SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'data_version'",
        [],
        |r| r.get(0),
    )
}

/// Raise `meta.data_version` by one; call it inside the transaction of the change. Returns the new value.
pub fn bump_data_version(conn: &Connection) -> rusqlite::Result<i64> {
    conn.query_row(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'data_version' \
         RETURNING CAST(value AS INTEGER)",
        [],
        |r| r.get(0),
    )
}

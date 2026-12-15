//! SQLite access: connection, schema version and upgrades, the reads each screen needs (design doc 6.1).
//!
//! The schema's master copy is `schema/pmm.sql` (design doc 2.3), built in with `include_str!`. This crate owns
//! its versions; pmm-worker only checks `meta.schema_version` and stops on a mismatch.

use rusqlite::{Connection, OptionalExtension};

/// The whole schema of a new database, version [`SCHEMA_VERSION`].
pub const SCHEMA_SQL: &str = include_str!("../../../../schema/pmm.sql");

/// `meta.schema_version` of a database made from [`SCHEMA_SQL`].
pub const SCHEMA_VERSION: &str = "1";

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

/// `meta.schema_version`, or `None` if the row is missing.
pub fn schema_version(conn: &Connection) -> rusqlite::Result<Option<String>> {
    conn.query_row(
        "SELECT value FROM meta WHERE key = 'schema_version'",
        [],
        |r| r.get(0),
    )
    .optional()
}

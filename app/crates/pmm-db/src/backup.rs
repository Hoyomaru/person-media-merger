//! Backups of the database (design doc 6.5): once a day when the app starts, `data_dir/backups/pmm-YYYYMMDD.sqlite`
//! with `VACUUM INTO`, the newest [`KEEP`] kept; and before a schema upgrade, `pmm-v<from>-YYYYMMDD-HHMMSS.sqlite`,
//! never removed. A copy is written under a `.partial` name first and renamed once whole, so a backup that is
//! there is complete. Only these files are ever removed here: the daily ones past [`KEEP`], and a `.partial`
//! left by a copy that did not finish.

use std::path::{Path, PathBuf};

use rusqlite::Connection;

use crate::DbError;

/// The folder of the backups, next to the database.
pub const BACKUP_DIR: &str = "backups";

/// How many daily backups are kept.
pub const KEEP: usize = 7;

/// `data_dir/backups` for the database at `db_path`.
pub fn backups_dir(db_path: &Path) -> PathBuf {
    db_path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join(BACKUP_DIR)
}

/// The local time as `format` (strftime), from SQLite, as the rest of the database writes times.
fn local_now(conn: &Connection, format: &str) -> rusqlite::Result<String> {
    conn.query_row("SELECT strftime(?1, 'now', 'localtime')", [format], |r| {
        r.get(0)
    })
}

/// Today's backup, unless there is one already. `Ok(None)`: today's was there.
pub fn daily(conn: &Connection, db_path: &Path) -> Result<Option<PathBuf>, DbError> {
    daily_on(conn, db_path, &local_now(conn, "%Y%m%d")?, KEEP)
}

/// [`daily`] for the day `day` (`YYYYMMDD`), keeping the newest `keep` daily backups.
pub fn daily_on(
    conn: &Connection,
    db_path: &Path,
    day: &str,
    keep: usize,
) -> Result<Option<PathBuf>, DbError> {
    let dir = backups_dir(db_path);
    let target = dir.join(format!("pmm-{day}.sqlite"));
    if target.exists() {
        return Ok(None);
    }
    copy_to(conn, &target)?;
    prune(&dir, keep)?;
    Ok(Some(target))
}

/// The backup taken before upgrading from version `from`.
pub fn before_upgrade(conn: &Connection, db_path: &Path, from: u32) -> Result<PathBuf, DbError> {
    let stamp = local_now(conn, "%Y%m%d-%H%M%S")?;
    let target = backups_dir(db_path).join(format!("pmm-v{from}-{stamp}.sqlite"));
    copy_to(conn, &target)?;
    Ok(target)
}

/// The whole database into `target` (which must not exist), through `<target>.partial`.
fn copy_to(conn: &Connection, target: &Path) -> Result<(), DbError> {
    let dir = target.parent().unwrap_or_else(|| Path::new("."));
    std::fs::create_dir_all(dir).map_err(DbError::Backup)?;
    let mut partial = target.as_os_str().to_owned();
    partial.push(".partial");
    let partial = PathBuf::from(partial);
    // a copy that did not finish (VACUUM INTO refuses a file that exists); only ever one of ours
    if partial.exists() {
        std::fs::remove_file(&partial).map_err(DbError::Backup)?;
    }
    conn.execute("VACUUM INTO ?1", [partial.to_string_lossy()])?;
    std::fs::rename(&partial, target).map_err(DbError::Backup)
}

/// Whether `name` is a daily backup's name (`pmm-` + 8 digits + `.sqlite`).
fn is_daily(name: &str) -> bool {
    name.strip_prefix("pmm-")
        .and_then(|s| s.strip_suffix(".sqlite"))
        .is_some_and(|d| d.len() == 8 && d.bytes().all(|b| b.is_ascii_digit()))
}

/// Removes the daily backups older than the newest `keep`. Other files are left alone.
fn prune(dir: &Path, keep: usize) -> Result<(), DbError> {
    let mut daily: Vec<String> = std::fs::read_dir(dir)
        .map_err(DbError::Backup)?
        .filter_map(|e| e.ok())
        .filter(|e| e.file_type().is_ok_and(|t| t.is_file()))
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| is_daily(n))
        .collect();
    daily.sort_unstable_by(|a, b| b.cmp(a)); // newest first: the date sorts as text
    for name in daily.iter().skip(keep) {
        std::fs::remove_file(dir.join(name)).map_err(DbError::Backup)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::is_daily;

    #[test]
    fn daily_names() {
        assert!(is_daily("pmm-20261217.sqlite"));
        assert!(!is_daily("pmm-v1-20261217-120000.sqlite"));
        assert!(!is_daily("pmm-20261217.sqlite.partial"));
        assert!(!is_daily("pmm-2026121.sqlite"));
        assert!(!is_daily("x-20261217.sqlite"));
    }
}

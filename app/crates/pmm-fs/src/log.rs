//! The rows a step writes: its `move_log` row, and the place of the file or folder it moved (design doc 5.2:
//! `files.root/rel_path/present` on a move, `folders` rows on `mkdir`, `rmdir` and folder moves).

use std::time::{Duration, Instant};

use rusqlite::{
    Connection, ErrorCode, OptionalExtension, Transaction, TransactionBehavior, params,
};

use pmm_core::config::Settings;
use pmm_core::naming::name_key;
use pmm_core::paths;

use crate::plan::Step;
use crate::{Action, folder};

/// Added to the path of a stale `files` row that stood where a moved file now is (the old pmm's
/// `relocate.GONE`): the row is kept, with `present=0`, never deleted.
pub const GONE: &str = "\x00gone:";

/// Local time as the worker writes it (`datetime.now().isoformat(timespec="milliseconds")`).
pub(crate) const NOW: &str = "strftime('%Y-%m-%dT%H:%M:%f', 'now', 'localtime')";

/// How long [`write`] goes on trying while another process holds the database.
const PATIENCE: Duration = Duration::from_secs(60);

/// Run `f` in one write transaction. While the worker holds the database for longer than the connection's
/// `busy_timeout`, it is tried again: what is written here says where a file already is, so giving up early would
/// leave the record behind the disk. `f` may run more than once and must only write the database.
pub fn write<T>(
    conn: &mut Connection,
    f: impl Fn(&Transaction) -> rusqlite::Result<T>,
) -> rusqlite::Result<T> {
    let started = Instant::now();
    loop {
        let r = conn
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .and_then(|tx| {
                let out = f(&tx)?;
                tx.commit()?;
                Ok(out)
            });
        match r {
            Err(e)
                if e.sqlite_error_code() == Some(ErrorCode::DatabaseBusy)
                    && started.elapsed() < PATIENCE =>
            {
                std::thread::sleep(Duration::from_millis(50));
            }
            r => return r,
        }
    }
}

pub(crate) fn insert_planned(
    conn: &Connection,
    batch: i64,
    seq: i64,
    step: &Step,
    reason: &str,
) -> rusqlite::Result<i64> {
    conn.execute(
        &format!(
            "INSERT INTO move_log (batch, seq, action, file_id, src, dst, state, reason, created_at, updated_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'planned', ?7, {NOW}, {NOW})"
        ),
        params![
            batch,
            seq,
            step.action.as_str(),
            step.file_id,
            step.src,
            step.dst,
            reason
        ],
    )?;
    Ok(conn.last_insert_rowid())
}

pub(crate) fn set_state(
    conn: &Connection,
    id: i64,
    state: &str,
    error: Option<&str>,
) -> rusqlite::Result<()> {
    conn.execute(
        &format!("UPDATE move_log SET state = ?2, error = ?3, updated_at = {NOW} WHERE id = ?1"),
        params![id, state, error],
    )?;
    Ok(())
}

/// Point the file's row at its new place. A different row still recorded there (a file no longer on the disk:
/// the mover never replaces one) gets [`GONE`] and its id added to its path and `present=0`. The old pmm's
/// `relocate.set_place`.
pub fn set_place(conn: &Connection, file_id: i64, root: &str, rel: &str) -> rusqlite::Result<()> {
    let others: Vec<i64> = conn
        .prepare("SELECT id FROM files WHERE root = ?1 AND rel_path = ?2 AND id <> ?3")?
        .query_map(params![root, rel, file_id], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    for other in others {
        conn.execute(
            "UPDATE files SET rel_path = rel_path || ?2, present = 0 WHERE id = ?1",
            params![other, format!("{GONE}{other}")],
        )?;
    }
    conn.execute(
        "UPDATE files SET root = ?2, rel_path = ?3 WHERE id = ?1",
        params![file_id, root, rel],
    )?;
    Ok(())
}

fn roots(settings: &Settings) -> impl Iterator<Item = (&String, &String)> {
    settings.roots.iter().map(|r| (&r.name, &r.path))
}

/// The file is now at `path`: its row follows it when `path` is under a root, and is `present=0` otherwise.
pub(crate) fn file_now_at(
    conn: &Connection,
    settings: &Settings,
    file_id: i64,
    path: &str,
) -> rusqlite::Result<()> {
    match paths::split(roots(settings), path) {
        Some((root, rel)) => {
            set_place(conn, file_id, &root, &rel)?;
            conn.execute("UPDATE files SET present = 1 WHERE id = ?1", [file_id])?;
        }
        None => file_gone(conn, file_id)?,
    }
    Ok(())
}

/// The file left the roots (a retreat): its row stays where it was, with `present=0`.
pub(crate) fn file_gone(conn: &Connection, file_id: i64) -> rusqlite::Result<()> {
    conn.execute("UPDATE files SET present = 0 WHERE id = ?1", [file_id])?;
    Ok(())
}

/// The `folders` row of the folder at `path` (when it is under a root) is there, or not. A folder made by the
/// app gets a new row, with the defaults (its role is decided by folder-stats and the owner). Folders scan
/// never walks into (the retreat folders among them) get no row, as scan gives them none.
pub(crate) fn folder_present(
    conn: &Connection,
    settings: &Settings,
    path: &str,
    present: bool,
) -> rusqlite::Result<()> {
    let Some((root, rel)) = paths::split(roots(settings), path) else {
        return Ok(());
    };
    let excluded: Vec<String> = settings
        .excluded_dirnames()
        .iter()
        .map(|n| name_key(n))
        .collect();
    if rel
        .split('\\')
        .any(|part| excluded.contains(&name_key(part)))
    {
        return Ok(());
    }
    if present {
        conn.execute(
            "INSERT INTO folders (root, rel_dir) VALUES (?1, ?2) \
             ON CONFLICT (root, rel_dir) DO UPDATE SET present = 1",
            params![root, rel],
        )?;
    } else {
        conn.execute(
            "UPDATE folders SET present = 0 WHERE root = ?1 AND rel_dir = ?2",
            params![root, rel],
        )?;
    }
    Ok(())
}

/// The id of the `files` row at `path`, if there is one.
pub(crate) fn file_at(
    conn: &Connection,
    settings: &Settings,
    path: &str,
) -> rusqlite::Result<Option<i64>> {
    let Some((root, rel)) = paths::split(roots(settings), path) else {
        return Ok(None);
    };
    conn.query_row(
        "SELECT id FROM files WHERE root = ?1 AND rel_path = ?2",
        params![root, rel],
        |r| r.get(0),
    )
    .optional()
}

/// What a step that succeeded writes besides its state: where its file or folder now is.
pub(crate) fn after_done(
    conn: &Connection,
    settings: &Settings,
    step: &Step,
) -> rusqlite::Result<()> {
    match step.action {
        Action::MoveDir | Action::RenameDir => {
            folder::now_at(conn, settings, &step.src, &step.dst)?;
        }
        Action::Move => {
            if let Some(id) = step.file_id {
                file_now_at(conn, settings, id, &step.dst)?;
            }
        }
        Action::Retreat => {
            if let Some(id) = step.file_id {
                file_gone(conn, id)?;
                grab_state(conn, id, "open", "retreated")?;
            }
        }
        Action::Mkdir => folder_present(conn, settings, &step.dst, true)?,
        Action::Rmdir => folder_present(conn, settings, &step.src, false)?,
    }
    Ok(())
}

/// A retreated image's frame-grab matches go from `open` to `retreated`, and back on undo (M4 plan 4.5): in the
/// step's own transaction, so the 「切り抜き」 screen and the disk never disagree. A dismissed match stays dismissed.
fn grab_state(conn: &Connection, image_id: i64, from: &str, to: &str) -> rusqlite::Result<()> {
    let decided = if to == "open" { "NULL" } else { NOW };
    conn.execute(
        &format!(
            "UPDATE framegrab_matches SET status = ?3, decided_at = {decided} \
             WHERE image_id = ?1 AND status = ?2"
        ),
        params![image_id, from, to],
    )?;
    Ok(())
}

/// What an undone step writes besides its state: its file or folder is back where it was.
pub(crate) fn after_undone(
    conn: &Connection,
    settings: &Settings,
    step: &Step,
) -> rusqlite::Result<()> {
    match step.action {
        Action::MoveDir | Action::RenameDir => {
            folder::now_at(conn, settings, &step.dst, &step.src)?;
        }
        Action::Move => {
            if let Some(id) = step.file_id {
                file_now_at(conn, settings, id, &step.src)?;
            }
        }
        Action::Retreat => {
            if let Some(id) = step.file_id {
                file_now_at(conn, settings, id, &step.src)?;
                grab_state(conn, id, "retreated", "open")?;
            }
        }
        Action::Mkdir => folder_present(conn, settings, &step.dst, false)?,
        Action::Rmdir => folder_present(conn, settings, &step.src, true)?,
    }
    Ok(())
}

/// The `move_log` rows matching `sql_where`, in (batch, seq) order, as (id, batch, step). The schema's CHECK
/// keeps `action` to the known words.
pub(crate) fn rows(
    conn: &Connection,
    sql_where: &str,
    args: impl rusqlite::Params,
) -> rusqlite::Result<Vec<(i64, i64, Step)>> {
    let mut stmt = conn.prepare(&format!(
        "SELECT id, batch, action, file_id, src, dst FROM move_log WHERE {sql_where} ORDER BY batch, seq"
    ))?;
    stmt.query_map(args, |r| {
        let action: String = r.get(2)?;
        Ok((
            r.get(0)?,
            r.get(1)?,
            Step {
                action: Action::parse(&action).unwrap_or(Action::Move),
                file_id: r.get(3)?,
                src: r.get(4)?,
                dst: r.get(5)?,
                parent: None,
            },
        ))
    })?
    .collect()
}

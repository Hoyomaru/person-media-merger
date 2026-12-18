//! Moving or renaming a whole folder (`move_dir`, `rename_dir`; design doc 2.4, 6.5): what is checked before the
//! disk is touched, and the `files` and `folders` rows that follow the folder, when it moves and when it goes back.

use std::io;

use rusqlite::{Connection, OptionalExtension, params};

use pmm_core::config::{RootKind, Settings};
use pmm_core::naming::name_key;
use pmm_core::paths::{normpath, path_key, split};

use crate::log::{GONE, folder_present};
use crate::run::parent_dir;
use crate::win::io_message;

fn base_name(path: &str) -> &str {
    path.rsplit('\\').next().unwrap_or(path)
}

/// Where `path` is, when the rows can follow a folder there: under a person root (only those have `folders`
/// rows with roles), and not in a folder scan never walks into.
fn followed(settings: &Settings, path: &str) -> Option<(String, String)> {
    let (root, rel) = split(settings.roots.iter().map(|r| (&r.name, &r.path)), path)?;
    if settings.root(&root)?.kind != RootKind::Person {
        return None;
    }
    let excluded: Vec<String> = settings
        .excluded_dirnames()
        .iter()
        .map(|n| name_key(n))
        .collect();
    (!rel.split('\\').any(|p| excluded.contains(&name_key(p)))).then_some((root, rel))
}

/// Why the folder at `from` may not go to `to`, if it may not: the rows could not follow it there.
pub(crate) fn check(settings: &Settings, from: &str, to: &str) -> Result<(), String> {
    if followed(settings, from).is_none() || followed(settings, to).is_none() {
        return Err("人物のルートの中のフォルダどうしでしか動かせません".to_owned());
    }
    let (from, to) = (path_key(from), path_key(to));
    if from != to && to.starts_with(&from) {
        return Err("フォルダを自分の中へは動かせません".to_owned());
    }
    if settings
        .roots
        .iter()
        .any(|r| path_key(&r.path).starts_with(&from))
    {
        return Err("中に別のルートがあるフォルダは動かせません".to_owned());
    }
    Ok(())
}

/// Whether the folder `to` goes into already has something of that name by `name_key` (as the plan compares
/// names; Windows itself lets names through that differ only in how they are composed). The folder at `from`
/// does not count: changing only the case of its name is a rename. A missing parent has no names (the move
/// then fails and says so).
pub(crate) fn name_taken(from: &str, to: &str) -> Result<bool, String> {
    let (from, to) = (normpath(from), normpath(to));
    let same_parent = path_key(parent_dir(&from)) == path_key(parent_dir(&to));
    let key = name_key(base_name(&to));
    let entries = match std::fs::read_dir(parent_dir(&to)) {
        Ok(e) => e,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(io_message(&e)),
    };
    for e in entries {
        let name = e.map_err(|e| io_message(&e))?.file_name();
        let name = name.to_string_lossy();
        let itself = same_parent && path_key(&name) == path_key(base_name(&from));
        if !itself && name_key(&name) == key {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether the folder `dir` has something called `name`, by `name_key`. A missing folder has nothing.
pub fn has_name(dir: &str, name: &str) -> Result<bool, String> {
    name_taken("", &format!("{}\\{name}", normpath(dir)))
}

/// The rows of `table` strictly below the folder `rel`, as (id, path).
fn below(
    conn: &Connection,
    table: &str,
    column: &str,
    root: &str,
    rel: &str,
) -> rusqlite::Result<Vec<(i64, String)>> {
    // "a\" up to "a]" (the character after "\") is everything that starts with "a\", by the UNIQUE index
    conn.prepare(&format!(
        "SELECT id, {column} FROM {table} WHERE root = ?1 AND {column} > ?2 AND {column} < ?3"
    ))?
    .query_map(params![root, format!("{rel}\\"), format!("{rel}]")], |r| {
        Ok((r.get(0)?, r.get(1)?))
    })?
    .collect()
}

/// The rows of `table` at (when `itself`) and below `from` follow the folder to `to`. Rows already recorded
/// there are of things no longer on the disk (the move never replaces anything): they get [`GONE`], as
/// [`crate::set_place`] does. The paths are put together here, not in SQL, which cuts text at a NUL.
fn follow(
    conn: &Connection,
    (table, column): (&str, &str),
    from: (&str, &str),
    to: (&str, &str),
    itself: bool,
) -> rusqlite::Result<()> {
    let rows_of = |(root, rel): (&str, &str)| -> rusqlite::Result<Vec<(i64, String)>> {
        let mut rows = below(conn, table, column, root, rel)?;
        if itself {
            let own: Option<i64> = conn
                .query_row(
                    &format!("SELECT id FROM {table} WHERE root = ?1 AND {column} = ?2"),
                    params![root, rel],
                    |r| r.get(0),
                )
                .optional()?;
            rows.extend(own.map(|id| (id, rel.to_owned())));
        }
        Ok(rows)
    };
    let moving = rows_of(from)?;
    let stale = rows_of(to)?;
    let mut gone = conn.prepare(&format!(
        "UPDATE {table} SET {column} = ?2, present = 0 WHERE id = ?1"
    ))?;
    for (id, path) in stale.iter().filter(|(_, p)| !p.contains(GONE)) {
        gone.execute(params![id, format!("{path}{GONE}{id}")])?;
    }
    let mut place = conn.prepare(&format!(
        "UPDATE {table} SET root = ?2, {column} = ?3 WHERE id = ?1"
    ))?;
    for (id, path) in &moving {
        place.execute(params![
            id,
            to.0,
            format!("{}{}", to.1, &path[from.1.len()..])
        ])?;
    }
    Ok(())
}

/// The folder that was at `from` is now at `to`: the rows of everything in it follow, keeping their ids, roles
/// and persons. A person is named after their primary folder, so a new name for it is the person's too.
pub(crate) fn now_at(
    conn: &Connection,
    settings: &Settings,
    from: &str,
    to: &str,
) -> rusqlite::Result<()> {
    // `check` let only such places through
    let (Some((from_root, from_rel)), Some((to_root, to_rel))) =
        (followed(settings, from), followed(settings, to))
    else {
        return Ok(());
    };
    if (&from_root, &from_rel) != (&to_root, &to_rel) {
        let (a, b) = ((&*from_root, &*from_rel), (&*to_root, &*to_rel));
        follow(conn, ("files", "rel_path"), a, b, false)?;
        follow(conn, ("folders", "rel_dir"), a, b, true)?;
    }
    folder_present(conn, settings, to, true)?;
    let name = base_name(&to_rel);
    if name != base_name(&from_rel) {
        conn.execute(
            "UPDATE persons SET name = ?3 WHERE id = (SELECT person_id FROM folders \
             WHERE root = ?1 AND rel_dir = ?2 AND role = 'person' AND is_primary = 1)",
            params![to_root, to_rel, name],
        )?;
    }
    Ok(())
}

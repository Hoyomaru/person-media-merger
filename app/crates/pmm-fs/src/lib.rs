//! Moving files (`MoveFileExW(flags=0)` only), cleaning up emptied folders, undo, and the start-up cleanup
//! of interrupted operations, each recorded in `move_log` (design doc 6.1, 6.5).
//!
//! Never deletes or overwrites photos or videos: files only move (never onto a name in use), junk files left in
//! an emptied folder are retreated, and a folder is removed only by `RemoveDirectoryW`, which fails while
//! anything is inside it.
//!
//! The order of an operation (design doc 6.5):
//!
//! 1. [`plan_moves`] reads the destination folders and plans the names (numbered when taken). It writes
//!    nothing, so `--dry-moves` stops here.
//! 2. [`run`] writes the plan to `move_log` as `planned` in one transaction, then moves one step at a time and
//!    marks each `done` (with the file's new place) or `failed` (with the reason), going on with the rest. A step
//!    whose outcome is unknown (the NAS went away) stays `planned`, and the rest is not tried.
//!    Folders its moves emptied are cleaned up in the same operation (design doc 2.5).
//! 3. [`recover_planned`] at start-up settles the rows a crash left behind (`planned`, or being undone).
//! 4. [`undo`] takes back one operation, unless a later operation touched its files or folders
//!    ([`blockers`]).
//!
//! This crate writes the database with plain rusqlite (the five crates in the middle do not depend on each
//! other); pmm-db opens and upgrades it.

use std::fmt;

use rusqlite::Connection;

use pmm_core::config::Settings;
use pmm_core::paths::join;

mod cleanup;
mod folder;
mod log;
mod plan;
mod recover;
mod run;
mod undo;
pub mod win;

pub use folder::has_name;
pub use log::{GONE, set_place, write};
pub use plan::{
    Contents, FileRow, Item, Plan, Refused, Sidecar, Step, plan_contents, plan_dir, plan_moves,
    sidecar_name,
};
pub use pmm_core::UNDOING;
pub use recover::{Unsure, recover_planned, unsettled};
pub use run::{begin, run};
pub use undo::{UndoError, UndoReport, blockers, undo};

/// What a `move_log` row did (its `action` column).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Action {
    /// moved a file
    Move,
    /// moved a file to the retreat folder (frame grabs, junk files)
    Retreat,
    /// moved a whole folder
    MoveDir,
    /// renamed a folder
    RenameDir,
    /// made a folder
    Mkdir,
    /// removed an empty folder
    Rmdir,
}

impl Action {
    pub fn as_str(self) -> &'static str {
        match self {
            Action::Move => "move",
            Action::Retreat => "retreat",
            Action::MoveDir => "move_dir",
            Action::RenameDir => "rename_dir",
            Action::Mkdir => "mkdir",
            Action::Rmdir => "rmdir",
        }
    }

    pub fn parse(s: &str) -> Option<Action> {
        Some(match s {
            "move" => Action::Move,
            "retreat" => Action::Retreat,
            "move_dir" => Action::MoveDir,
            "rename_dir" => Action::RenameDir,
            "mkdir" => Action::Mkdir,
            "rmdir" => Action::Rmdir,
            _ => return None,
        })
    }

    /// A step that moves a whole folder: the rows of everything in it follow.
    pub fn is_dir_move(self) -> bool {
        matches!(self, Action::MoveDir | Action::RenameDir)
    }

    /// A step that moves a file (what the owner counts as "moved").
    pub fn is_file(self) -> bool {
        matches!(self, Action::Move | Action::Retreat)
    }
}

impl fmt::Display for Action {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// A step that did not happen, and why (the text recorded in `move_log.error`, shown on screen).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    pub action: Action,
    pub src: String,
    pub dst: String,
    pub error: String,
}

/// What [`run`] did: "N moved / M could not be moved (by reason)" (design doc 6.5, 4).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Report {
    /// the operation's `move_log.batch` (`None` when the plan had no steps)
    pub batch: Option<i64>,
    /// files moved (or retreated) as asked
    pub moved: usize,
    /// whole folders moved or renamed as asked
    pub moved_dirs: usize,
    /// files and whole folders that could not be moved; the rest went on
    pub failed: Vec<Failure>,
    /// emptied folders removed afterwards
    pub removed_dirs: usize,
    /// junk files retreated out of them
    pub retreated_junk: usize,
    /// cleanup steps that did not happen (the folder stays)
    pub cleanup_failed: Vec<Failure>,
}

/// The folder a file at `rel_dir` under the root `root_name` is retreated into:
/// `<retreat_dir>\<dirname>\<root name>\<rel_dir>` (design doc 6.5, 9), with each root's `retreat_base` when
/// `[move] retreat_dir` is empty. `None` for an unknown root.
pub fn retreat_folder(
    settings: &Settings,
    root_name: &str,
    rel_dir: &str,
    dirname: &str,
) -> Option<String> {
    let root = settings.root(root_name)?;
    let base = if settings.move_.retreat_dir.is_empty() {
        root.retreat_base()
    } else {
        &settings.move_.retreat_dir
    };
    let mut rel = format!("{dirname}\\{root_name}");
    if !rel_dir.is_empty() {
        rel.push('\\');
        rel.push_str(rel_dir);
    }
    Some(join(base, &rel))
}

/// `meta.data_version` + 1, in its own transaction: the candidates are stale after files moved (design doc
/// 5.3). The same statement as pmm-db's `bump_data_version`.
pub(crate) fn bump_data_version(conn: &mut Connection) -> rusqlite::Result<()> {
    write(conn, |tx| bump(tx))
}

pub(crate) fn bump(conn: &Connection) -> rusqlite::Result<()> {
    conn.execute(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'data_version'",
        [],
    )?;
    Ok(())
}

//! Design doc 6.5, 7 and 8: undo takes back one operation (a `move_log` batch), from its last step to its
//! first. Any operation can be undone as long as no later one touched its files or folders; when one did,
//! [`blockers`] names the operations to undo first. Moving back is `MoveFileExW(dst, src, 0)` again, so
//! something now at the old place is never overwritten: that step becomes `undo_failed` and the rest go on.
//! A removed folder is made again; a made folder is removed only when it is empty.
//!
//! The step being taken back is marked ([`UNDOING`]) before anything moves, so when the app stops there, the
//! start-up cleanup (or undoing the operation again) finds it and looks at the disk.

use std::collections::BTreeSet;
use std::fmt;
use std::io;
use std::path::Path;

use rusqlite::Connection;

use pmm_core::config::Settings;
use pmm_core::paths::path_key;

use crate::plan::Step;
use crate::recover::{NO_ANSWER, UNDOING, settle};
use crate::run::{StepError, failure, parent_dir, settle_error, settle_io};
use crate::win::{MoveError, exists, move_dir_no_replace, move_no_replace};
use crate::{Action, Failure, bump_data_version, folder, log};

/// Why an operation was not undone at all.
#[derive(Debug)]
pub enum UndoError {
    /// no such operation in `move_log`
    NoSuchBatch(i64),
    /// none of its steps is in effect (all failed, or already undone)
    NothingToUndo(i64),
    /// later operations touched its files or folders: undo these first (newest last)
    Blocked(Vec<i64>),
    Sqlite(rusqlite::Error),
}

impl fmt::Display for UndoError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            UndoError::NoSuchBatch(b) => write!(f, "操作 {b} は記録にありません"),
            UndoError::NothingToUndo(b) => write!(f, "操作 {b} には戻すものがありません"),
            UndoError::Blocked(later) => {
                let list: Vec<String> = later.iter().map(i64::to_string).collect();
                write!(
                    f,
                    "後の操作が同じファイルかフォルダに触っています。先に操作 {} を戻してください",
                    list.join("・")
                )
            }
            UndoError::Sqlite(e) => write!(f, "DB を読み書きできません: {e}"),
        }
    }
}

impl std::error::Error for UndoError {}

impl From<rusqlite::Error> for UndoError {
    fn from(e: rusqlite::Error) -> Self {
        UndoError::Sqlite(e)
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct UndoReport {
    /// steps taken back
    pub undone: usize,
    /// steps that could not be (`undo_failed`), with why
    pub failed: Vec<Failure>,
    /// the disk went away: the last of `failed` may or may not be back, and the steps before it were not tried.
    /// Undoing the operation again goes on from there.
    pub stopped: bool,
}

/// The states of a step still in effect (an `undo_failed` step is where `done` left it).
const IN_EFFECT: &str = "state IN ('done', 'undo_failed')";

/// What a step touched: its file and its places.
struct Touch {
    action: Action,
    file_id: Option<i64>,
    keys: Vec<String>,
}

impl Touch {
    fn of(step: &Step) -> Touch {
        Touch {
            action: step.action,
            file_id: step.file_id,
            keys: [&step.src, &step.dst]
                .into_iter()
                .filter(|p| !p.is_empty())
                .map(|p| path_key(p))
                .collect(),
        }
    }

    /// Whether `later` (a step of a later operation) touched what this step did: the same file, the same place,
    /// or a folder step of either one over the other's places. A later file put into a folder this step made
    /// does not count (a retreat folder is made once and filled by many operations): undoing the `mkdir` then
    /// leaves the folder, as it is not empty.
    fn touched_by(&self, later: &Touch) -> bool {
        if self.file_id.is_some() && self.file_id == later.file_id {
            return true;
        }
        let later_over = !later.action.is_file();
        let self_over = matches!(
            self.action,
            Action::MoveDir | Action::RenameDir | Action::Rmdir
        );
        self.keys.iter().any(|a| {
            later.keys.iter().any(|b| {
                a == b || (later_over && a.starts_with(b)) || (self_over && b.starts_with(a))
            })
        })
    }
}

/// The later operations whose steps in effect touched the files or folders of `batch`'s steps in effect
/// (design doc 6.5, 7), oldest first. Empty: `batch` can be undone.
pub fn blockers(conn: &Connection, batch: i64) -> rusqlite::Result<Vec<i64>> {
    let mine: Vec<Touch> = log::rows(conn, &format!("batch = ?1 AND {IN_EFFECT}"), [batch])?
        .iter()
        .map(|(_, _, s)| Touch::of(s))
        .collect();
    let mut later = BTreeSet::new();
    for (_, b, step) in log::rows(conn, &format!("batch > ?1 AND {IN_EFFECT}"), [batch])? {
        if later.contains(&b) {
            continue;
        }
        let t = Touch::of(&step);
        if mine.iter().any(|m| m.touched_by(&t)) {
            later.insert(b);
        }
    }
    Ok(later.into_iter().collect())
}

/// Undo the operation `batch`, last step first. Refused as a whole when a later operation touched it; otherwise
/// each step is undone or marked `undo_failed`, and the rest go on. An undo that stopped in the middle goes on
/// from where it was.
pub fn undo(
    conn: &mut Connection,
    settings: &Settings,
    batch: i64,
) -> Result<UndoReport, UndoError> {
    let n: i64 = conn.query_row(
        "SELECT COUNT(*) FROM move_log WHERE batch = ?1",
        [batch],
        |r| r.get(0),
    )?;
    if n == 0 {
        return Err(UndoError::NoSuchBatch(batch));
    }
    // a step that cannot be settled is tried below like the others
    let (back, _) = settle(conn, settings, Some(batch))?;
    let mut report = UndoReport {
        undone: back,
        ..UndoReport::default()
    };
    let steps = log::rows(conn, &format!("batch = ?1 AND {IN_EFFECT}"), [batch])?;
    if steps.is_empty() {
        if back > 0 {
            return Ok(report);
        }
        return Err(UndoError::NothingToUndo(batch));
    }
    let later = blockers(conn, batch)?;
    if !later.is_empty() {
        return Err(UndoError::Blocked(later));
    }
    if let Some((last, ..)) = steps.last() {
        log::write(conn, |tx| {
            log::set_state(tx, *last, "undo_failed", Some(UNDOING))
        })?;
    }
    for (i, (id, _, step)) in steps.iter().enumerate().rev() {
        let r = match undo_step(settings, step) {
            Ok(()) => Ok(()),
            Err(StepError::Failed(why)) => Err(why),
            // the mark stays, for the start-up cleanup or the next try
            Err(StepError::Unknown { why, gone: true }) => {
                report.failed.push(failure(step, &why));
                report.stopped = true;
                break;
            }
            Err(StepError::Unknown { why, .. }) => Err(why),
        };
        log::write(conn, |tx| {
            match &r {
                Ok(()) => {
                    log::set_state(tx, *id, "undone", None)?;
                    log::after_undone(tx, settings, step)?;
                }
                Err(e) => log::set_state(tx, *id, "undo_failed", Some(e))?,
            }
            if let Some(next) = i.checked_sub(1) {
                log::set_state(tx, steps[next].0, "undo_failed", Some(UNDOING))?;
            }
            Ok(())
        })?;
        match r {
            Ok(()) => report.undone += 1,
            Err(e) => report.failed.push(failure(step, &e)),
        }
    }
    if report.undone > 0 {
        bump_data_version(conn)?;
    }
    Ok(report)
}

fn undo_step(settings: &Settings, step: &Step) -> Result<(), StepError> {
    let failed = |why: &str| Err(StepError::Failed(why.to_owned()));
    const TAKEN: &str = "元の場所に何かあります";
    if step.action.is_dir_move() {
        folder::check(settings, &step.dst, &step.src)?;
        return match folder::name_taken(&step.dst, &step.src) {
            Ok(true) => failed(TAKEN),
            Ok(false) => move_back(step),
            Err(e) => settle_io(step, true, &e),
        };
    }
    match step.action {
        // only an empty folder goes; one that is already gone is fine
        Action::Mkdir => match std::fs::remove_dir(&step.dst) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == io::ErrorKind::DirectoryNotEmpty => {
                failed("中に後から入ったものがあるので、フォルダは残しました")
            }
            Err(e) => settle_io(step, true, &e),
        },
        Action::Rmdir => match std::fs::create_dir(&step.src) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists && Path::new(&step.src).is_dir() => {
                Ok(())
            }
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => failed(TAKEN),
            Err(e) => settle_io(step, true, &e),
        },
        _ => match exists(&step.src) {
            Some(true) => failed(TAKEN),
            None => settle_error(step, true, None, NO_ANSWER.to_owned()),
            Some(false) => move_back(step),
        },
    }
}

fn move_back(step: &Step) -> Result<(), StepError> {
    let failed = |why: &str| Err(StepError::Failed(why.to_owned()));
    let moved = if step.action.is_dir_move() {
        move_dir_no_replace(&step.dst, &step.src)
    } else {
        move_no_replace(&step.dst, &step.src)
    };
    match moved {
        Ok(()) => Ok(()),
        Err(MoveError::NotFound) => match exists(&step.dst) {
            Some(false) => failed("動かした先にありません"),
            Some(true) if exists(parent_dir(&step.src)).is_some() => {
                failed("元のフォルダがありません")
            }
            _ => settle_error(step, true, None, MoveError::NotFound.to_string()),
        },
        Err(e) => settle_error(step, true, e.code(), e.to_string()),
    }
}

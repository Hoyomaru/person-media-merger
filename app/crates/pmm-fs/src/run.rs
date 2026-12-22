//! Steps 2 to 5 of design doc 6.5: record the plan, then move one step at a time.

use std::io;

use rusqlite::Connection;

use pmm_core::config::Settings;

use crate::plan::{Plan, Step};
use crate::recover::{NO_ANSWER, in_effect};
use crate::win::{
    MoveError, changed_nothing, exists, io_message, move_dir_no_replace, move_no_replace,
};
use crate::{Action, Failure, Report, bump_data_version, cleanup, folder, log};

/// Write `plan` to `move_log` as a new operation, every step `planned`, in one transaction. Returns the batch
/// and the row ids (one per step), or `None` for an empty plan. [`run`] calls it first; anything written here
/// and never finished is settled by [`crate::recover_planned`] at the next start.
pub fn begin(
    conn: &mut Connection,
    plan: &Plan,
    reason: &str,
) -> rusqlite::Result<Option<(i64, Vec<i64>)>> {
    if plan.steps.is_empty() {
        return Ok(None);
    }
    log::write(conn, |tx| {
        let batch = next_batch(tx)?;
        let ids = write_planned(tx, batch, 1, &plan.steps, reason)?;
        Ok(Some((batch, ids)))
    })
}

fn next_batch(conn: &Connection) -> rusqlite::Result<i64> {
    conn.query_row(
        "SELECT COALESCE(MAX(batch), 0) + 1 FROM move_log",
        [],
        |r| r.get(0),
    )
}

/// More `planned` rows of `batch` from `first_seq` on (the caller holds the transaction).
pub(crate) fn write_planned(
    conn: &Connection,
    batch: i64,
    first_seq: i64,
    steps: &[Step],
    reason: &str,
) -> rusqlite::Result<Vec<i64>> {
    steps
        .iter()
        .zip(first_seq..)
        .map(|(step, seq)| log::insert_planned(conn, batch, seq, step, reason))
        .collect()
}

/// Run the operation `plan` (`reason`: what it is for, e.g. `sort`, `merge`; design doc 2.3). Each step is
/// recorded before it runs; one that fails is recorded with its reason and the rest go on. The folders the
/// moves emptied are then cleaned up (design doc 2.5). When the disk goes away in the middle, the step it went away
/// in stays `planned` and nothing after it is tried. Errors are only the database's.
pub fn run(
    conn: &mut Connection,
    settings: &Settings,
    plan: &Plan,
    reason: &str,
) -> rusqlite::Result<Report> {
    let mut report = Report::default();
    let (batch, ids) = match begin(conn, plan, reason)? {
        Some(begun) => begun,
        None if plan.clean.is_empty() => return Ok(report),
        None => (next_batch(conn)?, Vec::new()),
    };
    report.batch = Some(batch);
    let (results, gone) = execute(conn, settings, &ids, &plan.steps)?;
    let mut emptied = Vec::new();
    for (step, r) in plan.steps.iter().zip(&results) {
        if !step.action.is_file() && !step.action.is_dir_move() {
            continue;
        }
        match r {
            Ok(()) => {
                if step.action.is_file() {
                    report.moved += 1;
                } else {
                    report.moved_dirs += 1;
                }
                emptied.push(parent_dir(&step.src).to_owned());
            }
            Err(e) => report.failed.push(failure(step, e)),
        }
    }
    if !gone {
        emptied.extend(plan.clean.iter().cloned());
        let next_seq = plan.steps.len() as i64 + 1;
        cleanup::after_moves(conn, settings, batch, next_seq, emptied, &mut report)?;
    }
    if plan.steps.is_empty() && next_batch(conn)? == batch {
        report.batch = None; // the cleanup found nothing to do: nothing is recorded
    }
    if results.iter().any(Result::is_ok) || report.removed_dirs > 0 {
        bump_data_version(conn)?;
    }
    Ok(report)
}

pub(crate) fn failure(step: &Step, error: &str) -> Failure {
    Failure {
        action: step.action,
        src: step.src.clone(),
        dst: step.dst.clone(),
        error: error.to_owned(),
    }
}

pub(crate) fn parent_dir(path: &str) -> &str {
    match path.rfind('\\') {
        Some(i) => &path[..i],
        None => path,
    }
}

/// Why a step did not happen, or may not have.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum StepError {
    /// it did not happen
    Failed(String),
    /// the disk does not say whether it did: its row is left for [`crate::recover_planned`]
    Unknown {
        why: String,
        /// the disk does not answer at all: trying the next step would only take long
        gone: bool,
    },
}

impl From<String> for StepError {
    fn from(why: String) -> Self {
        StepError::Failed(why)
    }
}

/// What to make of the error `code` (`why`: its text) of a call for `step`: the disk is asked where things are now,
/// as a server may have done what it was asked before the connection broke. `undoing`: the step was being undone.
pub(crate) fn settle_error(
    step: &Step,
    undoing: bool,
    code: Option<u32>,
    why: String,
) -> Result<(), StepError> {
    if code.is_some_and(changed_nothing) {
        return Err(StepError::Failed(why));
    }
    match in_effect(step) {
        Ok(e) if e != undoing => Ok(()),
        Ok(_) => Err(StepError::Failed(why)),
        Err(unsure) => Err(StepError::Unknown {
            why: format!("動いたかどうか分かりません（{why}。{unsure}）"),
            gone: unsure == NO_ANSWER,
        }),
    }
}

pub(crate) fn settle_io(step: &Step, undoing: bool, e: &io::Error) -> Result<(), StepError> {
    settle_error(
        step,
        undoing,
        e.raw_os_error().map(|c| c as u32),
        io_message(e),
    )
}

/// The text for a step not tried after the disk went away.
pub(crate) const NOT_TRIED: &str = "ディスク（NAS）が答えなくなったので、動かしていません";

/// Run `steps` (recorded as the rows `ids`) in order. A sidecar whose media file did not move stays. Also whether the
/// disk went away: the steps after that are recorded as not tried.
pub(crate) fn execute(
    conn: &mut Connection,
    settings: &Settings,
    ids: &[i64],
    steps: &[Step],
) -> rusqlite::Result<(Vec<Result<(), String>>, bool)> {
    let mut disk_gone = false;
    let mut out: Vec<Result<(), String>> = Vec::with_capacity(steps.len());
    for (step, &id) in steps.iter().zip(ids) {
        let r = match step.parent {
            _ if disk_gone => Err(NOT_TRIED.to_owned()),
            Some(p) if out[p].is_err() => {
                Err("一緒に動かすファイルが動かせなかったので、動かしていません".to_owned())
            }
            _ => match do_step(settings, step) {
                Ok(()) => Ok(()),
                Err(StepError::Failed(why)) => Err(why),
                Err(StepError::Unknown { why, gone }) => {
                    disk_gone = gone;
                    log::write(conn, |tx| log::set_state(tx, id, "planned", Some(&why)))?;
                    out.push(Err(why));
                    continue;
                }
            },
        };
        finish(conn, settings, id, step, &r)?;
        out.push(r);
    }
    Ok((out, disk_gone))
}

/// Record how a step ended, with the new place of what it moved, in one transaction (design doc 6.5, 3). A
/// crash before this leaves the row `planned` for the start-up cleanup.
pub(crate) fn finish(
    conn: &mut Connection,
    settings: &Settings,
    id: i64,
    step: &Step,
    r: &Result<(), String>,
) -> rusqlite::Result<()> {
    log::write(conn, |tx| match r {
        Ok(()) => {
            log::set_state(tx, id, "done", None)?;
            log::after_done(tx, settings, step)
        }
        Err(e) => log::set_state(tx, id, "failed", Some(e)),
    })
}

fn do_step(settings: &Settings, step: &Step) -> Result<(), StepError> {
    let failed = |why: &str| Err(StepError::Failed(why.to_owned()));
    if step.action.is_dir_move() {
        folder::check(settings, &step.src, &step.dst)?;
        match folder::name_taken(&step.src, &step.dst) {
            Ok(true) => return Err(MoveError::Exists.to_string().into()),
            Ok(false) => {}
            Err(e) => return settle_io(step, false, &e),
        }
    }
    let made = match step.action {
        Action::Mkdir => std::fs::create_dir(&step.dst),
        Action::Rmdir => std::fs::remove_dir(&step.src),
        _ => {
            let moved = if step.action.is_dir_move() {
                move_dir_no_replace(&step.src, &step.dst)
            } else {
                move_no_replace(&step.src, &step.dst)
            };
            return match moved {
                Ok(()) => Ok(()),
                Err(MoveError::NotFound) => match exists(&step.src) {
                    Some(false) => failed("元がありません"),
                    Some(true) if exists(parent_dir(&step.dst)).is_some() => {
                        failed("行き先のフォルダがありません")
                    }
                    _ => settle_error(step, false, None, MoveError::NotFound.to_string()),
                },
                Err(e) => settle_error(step, false, e.code(), e.to_string()),
            };
        }
    };
    match made {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => failed("既にあります"),
        Err(e) if e.kind() == io::ErrorKind::DirectoryNotEmpty => {
            failed("フォルダが空ではありません")
        }
        Err(e) => settle_io(step, false, &e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The connection broke (64) during a move: whether it happened is seen on the disk.
    #[test]
    fn an_error_after_the_fact_is_settled_by_looking() {
        let dir = std::env::temp_dir().join(format!("pmm-fs-run-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let at = |n: &str| format!("{}\\{n}", dir.to_string_lossy());
        let step = |action, src: String, dst: String| Step {
            action,
            file_id: None,
            src,
            dst,
            parent: None,
        };
        std::fs::write(at("here.jpg"), "x").unwrap();
        let ask = |s: &Step, undoing, code| settle_error(s, undoing, Some(code), "e".into());
        let failed = Err(StepError::Failed("e".into()));

        let went = step(Action::Move, at("gone.jpg"), at("here.jpg"));
        assert_eq!(ask(&went, false, 64), Ok(()));
        assert_eq!(ask(&went, true, 64), failed);
        let stayed = step(Action::Move, at("here.jpg"), at("gone.jpg"));
        assert_eq!(ask(&stayed, false, 64), failed);
        assert_eq!(ask(&stayed, true, 64), Ok(()));
        // an error that says it did not happen is taken at its word
        assert_eq!(ask(&went, false, 5), failed);

        let neither = step(Action::Move, at("a"), at("b"));
        let away = r"\\127.0.0.1\pmm-no-such-share\x".to_owned();
        let silent = step(Action::Move, at("here.jpg"), away);
        for (s, is_gone) in [(neither, false), (silent, true)] {
            match ask(&s, false, 64) {
                Err(StepError::Unknown { gone, .. }) => assert_eq!(gone, is_gone, "{s:?}"),
                other => panic!("{s:?}: {other:?}"),
            }
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

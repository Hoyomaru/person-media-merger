//! Steps 2 to 5 of design doc 6.5: record the plan, then move one step at a time.

use std::io;

use rusqlite::{Connection, TransactionBehavior};

use pmm_core::config::Settings;

use crate::plan::{Plan, Step};
use crate::win::{MoveError, exists, io_message, move_no_replace};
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
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let batch = next_batch(&tx)?;
    let ids = write_planned(&tx, batch, 1, &plan.steps, reason)?;
    tx.commit()?;
    Ok(Some((batch, ids)))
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
/// moves emptied are then cleaned up (design doc 2.5). Errors are only the database's.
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
    let results = execute(conn, settings, &ids, &plan.steps)?;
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
    emptied.extend(plan.clean.iter().cloned());
    let next_seq = plan.steps.len() as i64 + 1;
    cleanup::after_moves(conn, settings, batch, next_seq, emptied, &mut report)?;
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

/// Run `steps` (recorded as the rows `ids`) in order. A sidecar whose media file did not move stays.
pub(crate) fn execute(
    conn: &mut Connection,
    settings: &Settings,
    ids: &[i64],
    steps: &[Step],
) -> rusqlite::Result<Vec<Result<(), String>>> {
    let mut out: Vec<Result<(), String>> = Vec::with_capacity(steps.len());
    for (step, &id) in steps.iter().zip(ids) {
        let r = match step.parent {
            Some(p) if out[p].is_err() => {
                Err("一緒に動かすファイルが動かせなかったので、動かしていません".to_owned())
            }
            _ => do_step(settings, step),
        };
        finish(conn, settings, id, step, &r)?;
        out.push(r);
    }
    Ok(out)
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
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    match r {
        Ok(()) => {
            log::set_state(&tx, id, "done", None)?;
            log::after_done(&tx, settings, step)?;
        }
        Err(e) => log::set_state(&tx, id, "failed", Some(e))?,
    }
    tx.commit()
}

fn do_step(settings: &Settings, step: &Step) -> Result<(), String> {
    if step.action.is_dir_move() {
        folder::check(settings, &step.src, &step.dst)?;
        if folder::name_taken(&step.src, &step.dst)? {
            return Err(MoveError::Exists.to_string());
        }
    }
    match step.action {
        Action::Mkdir => std::fs::create_dir(&step.dst).map_err(|e| {
            if e.kind() == io::ErrorKind::AlreadyExists {
                "既にあります".to_owned()
            } else {
                io_message(&e)
            }
        }),
        Action::Rmdir => std::fs::remove_dir(&step.src).map_err(|e| dir_error(&e)),
        _ => move_no_replace(&step.src, &step.dst).map_err(|e| match e {
            MoveError::NotFound if exists(&step.src) == Some(false) => "元がありません".to_owned(),
            MoveError::NotFound => "行き先のフォルダがありません".to_owned(),
            e => e.to_string(),
        }),
    }
}

/// The text for a folder that could not be removed.
pub(crate) fn dir_error(e: &io::Error) -> String {
    if e.kind() == io::ErrorKind::DirectoryNotEmpty {
        "フォルダが空ではありません".to_owned()
    } else {
        io_message(e)
    }
}

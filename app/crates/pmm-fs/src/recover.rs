//! Design doc 6.5, 6: at start-up, rows left `planned` (the app stopped in the middle of an operation), and the
//! row an undo was at when it stopped, are settled by looking at the disk: where the file is now says whether the step happened. When the disk cannot
//! tell (the file at both places, or at neither), the row stays as it is and the screen tells the owner.

use rusqlite::{Connection, TransactionBehavior, params};

use pmm_core::config::Settings;
use pmm_core::paths::path_key;

use crate::plan::Step;
use crate::run::finish;
use crate::win::{exists, spelled};
use crate::{Action, bump_data_version, log};

/// A row the disk could not settle.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unsure {
    pub id: i64,
    pub batch: i64,
    pub action: Action,
    pub src: String,
    pub dst: String,
    pub why: String,
}

impl Unsure {
    fn of(id: i64, batch: i64, step: Step, why: &str) -> Unsure {
        Unsure {
            id,
            batch,
            action: step.action,
            src: step.src,
            dst: step.dst,
            why: why.to_owned(),
        }
    }
}

const STOPPED: &str = "途中で止まりました";

/// `move_log.error` of the one step an undo is taking back right now, written (with `undo_failed`) before its file
/// moves. Still there afterwards: the undo stopped in the middle of that step.
pub const UNDOING: &str = "戻している途中です";

/// Whether `step` is in effect (as `done` leaves the disk) or not (as before it, or after its undo), by looking
/// at the disk; `Err`: why the disk cannot tell.
fn in_effect(step: &Step) -> Result<bool, &'static str> {
    const NO_ANSWER: &str = "ディスクが答えません";
    const NEITHER: &str = "元にも行き先にもありません";
    match step.action {
        Action::Mkdir => exists(&step.dst).ok_or(NO_ANSWER),
        Action::Rmdir => exists(&step.src).map(|there| !there).ok_or(NO_ANSWER),
        // only the case of the name changes: both paths name the one folder, its spelling tells
        a if a.is_dir_move() && path_key(&step.src) == path_key(&step.dst) => {
            match (spelled(&step.src), spelled(&step.dst)) {
                (_, Some(true)) => Ok(true),
                (Some(true), Some(false)) => Ok(false),
                (Some(false), Some(false)) => Err(NEITHER),
                _ => Err(NO_ANSWER),
            }
        }
        _ => match (exists(&step.src), exists(&step.dst)) {
            (Some(false), Some(true)) => Ok(true),
            (Some(true), Some(false)) => Ok(false),
            (Some(true), Some(true)) => Err("元と行き先の両方にあります"),
            (Some(false), Some(false)) => Err(NEITHER),
            _ => Err(NO_ANSWER),
        },
    }
}

/// Settle every `planned` row: `done` (with the new place, as a finished step writes) when the step happened,
/// `failed` when it did not; and every row an undo stopped at ([`UNDOING`]). Returns the rows left as they were.
pub fn recover_planned(
    conn: &mut Connection,
    settings: &Settings,
) -> rusqlite::Result<Vec<Unsure>> {
    let mut unsure = Vec::new();
    let mut any_done = false;
    for (id, batch, step) in log::rows(conn, "state = 'planned'", [])? {
        let r = match in_effect(&step) {
            Ok(true) => Ok(()),
            Ok(false) => Err(match step.action {
                Action::Mkdir => format!("{STOPPED}（フォルダは作られていません）"),
                Action::Rmdir => format!("{STOPPED}（フォルダは残っています）"),
                _ => format!("{STOPPED}（動いていません）"),
            }),
            Err(why) => {
                unsure.push(Unsure::of(id, batch, step, why));
                continue;
            }
        };
        any_done |= r.is_ok();
        finish(conn, settings, id, &step, &r)?;
    }
    if any_done {
        bump_data_version(conn)?;
    }
    unsure.extend(settle_undoing(conn, settings, None)?.1);
    Ok(unsure)
}

/// Settle the rows an undo stopped at (of `batch`, or of any operation): `undone` when what the step moved is
/// back, `done` again when it is not, so that the operation can be undone from there. Returns how many were back,
/// and the rows left as they were.
pub(crate) fn settle_undoing(
    conn: &mut Connection,
    settings: &Settings,
    batch: Option<i64>,
) -> rusqlite::Result<(usize, Vec<Unsure>)> {
    let rows = log::rows(
        conn,
        "state = 'undo_failed' AND error = ?1 AND (?2 IS NULL OR batch = ?2)",
        params![UNDOING, batch],
    )?;
    let (mut back, mut unsure) = (0, Vec::new());
    for (id, batch, step) in rows {
        let still = match in_effect(&step) {
            Ok(still) => still,
            Err(why) => {
                unsure.push(Unsure::of(id, batch, step, why));
                continue;
            }
        };
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        if still {
            log::set_state(&tx, id, "done", None)?;
        } else {
            log::set_state(&tx, id, "undone", None)?;
            log::after_undone(&tx, settings, &step)?;
            bump_data_version(&tx)?;
            back += 1;
        }
        tx.commit()?;
    }
    Ok((back, unsure))
}

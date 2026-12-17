//! Design doc 6.5, 6: at start-up, rows left `planned` (the app stopped in the middle of an operation) are
//! settled by looking at the disk: where the file is now says whether the step happened. When the disk cannot
//! tell (the file at both places, or at neither), the row stays `planned` and the screen tells the owner.

use rusqlite::Connection;

use pmm_core::config::Settings;
use pmm_core::paths::path_key;

use crate::run::finish;
use crate::win::{exists, spelled};
use crate::{Action, bump_data_version, log};

/// A `planned` row the disk could not settle.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unsure {
    pub id: i64,
    pub batch: i64,
    pub action: Action,
    pub src: String,
    pub dst: String,
    pub why: String,
}

const STOPPED: &str = "途中で止まりました";

/// Settle every `planned` row: `done` (with the new place, as a finished step writes) when the step happened,
/// `failed` when it did not. Returns the rows left as they were.
pub fn recover_planned(
    conn: &mut Connection,
    settings: &Settings,
) -> rusqlite::Result<Vec<Unsure>> {
    let mut unsure = Vec::new();
    let mut any_done = false;
    for (id, batch, step) in log::rows(conn, "state = 'planned'", [])? {
        let verdict: Result<Result<(), String>, &str> = match step.action {
            Action::Mkdir => match exists(&step.dst) {
                Some(true) => Ok(Ok(())),
                Some(false) => Ok(Err(format!("{STOPPED}（フォルダは作られていません）"))),
                None => Err("ディスクが答えません"),
            },
            Action::Rmdir => match exists(&step.src) {
                Some(false) => Ok(Ok(())),
                Some(true) => Ok(Err(format!("{STOPPED}（フォルダは残っています）"))),
                None => Err("ディスクが答えません"),
            },
            // only the case of the name changes: both paths name the one folder, its spelling tells
            a if a.is_dir_move() && path_key(&step.src) == path_key(&step.dst) => {
                match (spelled(&step.src), spelled(&step.dst)) {
                    (_, Some(true)) => Ok(Ok(())),
                    (Some(true), Some(false)) => Ok(Err(format!("{STOPPED}（動いていません）"))),
                    (Some(false), Some(false)) => Err("元にも行き先にもありません"),
                    _ => Err("ディスクが答えません"),
                }
            }
            _ => match (exists(&step.src), exists(&step.dst)) {
                (Some(false), Some(true)) => Ok(Ok(())),
                (Some(true), Some(false)) => Ok(Err(format!("{STOPPED}（動いていません）"))),
                (Some(true), Some(true)) => Err("元と行き先の両方にあります"),
                (Some(false), Some(false)) => Err("元にも行き先にもありません"),
                _ => Err("ディスクが答えません"),
            },
        };
        match verdict {
            Ok(r) => {
                any_done |= r.is_ok();
                finish(conn, settings, id, &step, &r)?;
            }
            Err(why) => unsure.push(Unsure {
                id,
                batch,
                action: step.action,
                src: step.src,
                dst: step.dst,
                why: why.to_owned(),
            }),
        }
    }
    if any_done {
        bump_data_version(conn)?;
    }
    Ok(unsure)
}

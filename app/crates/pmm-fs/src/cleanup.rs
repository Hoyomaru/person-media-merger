//! Design doc 2.5: a folder the app's own moves emptied is cleaned up right after them, as part of the same
//! operation. Junk files (`[move] junk_names`) left in it are retreated (never deleted), then the folder is
//! removed with `RemoveDirectoryW`, which fails while anything is inside, so a photo or a video can never go
//! with it. A folder with anything else in it (a file that is not junk, or a folder) stays. Going up, each
//! parent that is emptied in turn is cleaned up too; a root itself never is.

use std::cmp::Reverse;
use std::collections::{BTreeMap, HashSet};

use rusqlite::{Connection, TransactionBehavior};

use pmm_core::config::Settings;
use pmm_core::naming::name_key;
use pmm_core::paths::{self, path_key};

use crate::plan::{Item, Step, plan_moves};
use crate::run::{NOT_TRIED, execute, failure, parent_dir, write_planned};
use crate::{Action, Report, log, retreat_folder};

const REASON: &str = "cleanup";

/// What is in a folder, as far as the cleanup is concerned.
enum Content {
    /// only junk files (maybe none): their paths
    Junk(Vec<String>),
    /// something that keeps the folder (or it could not be read)
    Keep,
}

fn content(dir: &str, junk: &HashSet<String>) -> Content {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return Content::Keep;
    };
    let mut found = Vec::new();
    for e in entries {
        let Ok(e) = e else { return Content::Keep };
        let is_file = e.file_type().is_ok_and(|t| t.is_file());
        let name = e.file_name().to_string_lossy().into_owned();
        if !is_file || !junk.contains(&name_key(&name)) {
            return Content::Keep;
        }
        found.push(format!("{dir}\\{name}"));
    }
    Content::Junk(found)
}

/// Clean up `dirs` (the folders moves of `batch` took files out of) and the parents they empty, recording each
/// step in `batch` from `next_seq` on.
pub(crate) fn after_moves(
    conn: &mut Connection,
    settings: &Settings,
    batch: i64,
    mut next_seq: i64,
    dirs: Vec<String>,
    report: &mut Report,
) -> rusqlite::Result<()> {
    let junk: HashSet<String> = settings
        .move_
        .junk_names
        .iter()
        .map(|n| name_key(n))
        .collect();
    let roots = || settings.roots.iter().map(|r| (&r.name, &r.path));
    // deepest first, so a parent is looked at after its emptied children are gone
    let mut todo: BTreeMap<(Reverse<usize>, String), String> = BTreeMap::new();
    let push = |todo: &mut BTreeMap<_, _>, dir: &str| {
        let key = path_key(dir);
        todo.insert((Reverse(key.matches('\\').count()), key), dir.to_owned());
    };
    for d in &dirs {
        push(&mut todo, d);
    }
    while let Some((_, dir)) = todo.pop_first() {
        // under a root, and not the root itself
        let Some((root, rel)) = paths::split(roots(), &dir) else {
            continue;
        };
        let Content::Junk(files) = content(&dir, &junk) else {
            continue;
        };
        let mut steps: Vec<Step> = Vec::new();
        if !files.is_empty() {
            let Some(to) =
                retreat_folder(settings, &root, &rel, &settings.move_.retreat_junk_dirname)
            else {
                continue;
            };
            let items = files
                .iter()
                .map(|f| {
                    Ok(Item {
                        action: Action::Retreat,
                        file_id: log::file_at(conn, settings, f)?,
                        src: f.clone(),
                        dst_dir: to.clone(),
                        sidecars: Vec::new(),
                    })
                })
                .collect::<rusqlite::Result<Vec<_>>>()?;
            let plan = plan_moves(&items);
            if let Some(r) = plan.refused.first() {
                report.cleanup_failed.push(crate::Failure {
                    action: Action::Retreat,
                    src: r.src.clone(),
                    dst: to.clone(),
                    error: r.why.clone(),
                });
                continue;
            }
            steps = plan.steps;
        }
        let first_rmdir = steps.len();
        steps.push(Step {
            action: Action::Rmdir,
            file_id: None,
            src: dir.clone(),
            dst: String::new(),
            parent: None,
        });
        // the retreats, then the removal, are recorded before any of them runs
        let ids = {
            let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
            let ids = write_planned(&tx, batch, next_seq, &steps, REASON)?;
            tx.commit()?;
            ids
        };
        next_seq += steps.len() as i64;
        let (before, rmdir) = steps.split_at(first_rmdir);
        let (results, mut gone) = execute(conn, settings, &ids[..first_rmdir], before)?;
        let mut all_out = true;
        for (step, r) in before.iter().zip(&results) {
            match r {
                Ok(()) if step.action == Action::Retreat => report.retreated_junk += 1,
                Ok(()) => {}
                Err(e) if step.action == Action::Mkdir && e == "既にあります" => {}
                Err(e) => {
                    all_out &= step.action != Action::Retreat;
                    report.cleanup_failed.push(failure(step, e));
                }
            }
        }
        // a junk file still inside: RemoveDirectoryW would fail anyway, the row says why
        let r = if all_out && !gone {
            let (mut r, g) = execute(conn, settings, &ids[first_rmdir..], rmdir)?;
            gone = g;
            r.remove(0)
        } else {
            let why = if gone {
                NOT_TRIED
            } else {
                "ごみファイルを退避できなかったので、残しました"
            };
            let r = Err(why.to_owned());
            crate::run::finish(conn, settings, ids[first_rmdir], &rmdir[0], &r)?;
            r
        };
        match r {
            Ok(()) => {
                report.removed_dirs += 1;
                push(&mut todo, parent_dir(&dir));
            }
            Err(e) => report.cleanup_failed.push(failure(&rmdir[0], &e)),
        }
        if gone {
            break; // the folders not looked at yet stay
        }
    }
    Ok(())
}

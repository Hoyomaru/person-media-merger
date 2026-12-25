//! The owner's operations on persons (design doc 2.4): renaming, changing the category, merging two into one, and
//! taking files out. Each gives a [`Plan`] for `pmm_fs::run` (shown as it is under `--dry-moves`), or says why it
//! cannot (the text for the screen).
//!
//! A merge is two operations. [`merge`] records the decision (`persons.merged_into`), and [`plan_merge`] moves
//! what is in the merged-away person's folders. The folders keep their person, who leads to the other through
//! `merged_into`: whatever could not be moved stays a folder of the merged person ([`waiting`]), and taking the
//! decision back ([`unmerge`]) makes the two as they were.

use std::collections::{BTreeSet, HashMap, HashSet};

use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};

use pmm_core::config::{RootKind, Settings};
use pmm_core::naming::{check_name, name_key};
use pmm_core::paths::{join, path_key};
use pmm_fs::{
    Action, Contents, Item, Plan, Sidecar, UNDOING, UndoError, UndoReport, Unsure, has_name,
    plan_contents, plan_dir, plan_moves,
};

use crate::persons::person_name;

/// `move_log.reason` of each operation (design doc 2.3).
pub const RENAME: &str = "rename";
pub const CATEGORY: &str = "category";
pub const MERGE: &str = "merge";
pub const TAKE_OUT: &str = "split";

fn db_error(e: rusqlite::Error) -> String {
    format!("DB を読み書きできません: {e}")
}

/// A present folder of a person.
#[derive(Debug, Clone)]
struct Home {
    root: String,
    rel: String,
    path: String,
}

fn home(settings: &Settings, root: String, rel: String) -> Result<Home, String> {
    let base = settings
        .root(&root)
        .ok_or_else(|| format!("{root} は設定にありません"))?;
    let path = join(&base.path, &rel);
    Ok(Home { root, rel, path })
}

/// The person's name and the folder their files go to; not for a merged-away one.
fn primary(conn: &Connection, settings: &Settings, person: i64) -> Result<(String, Home), String> {
    let row = conn
        .query_row(
            "SELECT p.name, p.merged_into, d.root, d.rel_dir FROM persons p \
             LEFT JOIN folders d ON d.person_id = p.id AND d.is_primary = 1 AND d.present = 1 WHERE p.id = ?1",
            [person],
            |r| {
                let at = r.get::<_, Option<String>>(2)?.zip(r.get(3)?);
                Ok((r.get::<_, String>(0)?, r.get::<_, Option<i64>>(1)?, at))
            },
        )
        .optional()
        .map_err(db_error)?;
    let (name, merged, at) = row.ok_or("その人物は記録にありません")?;
    if merged.is_some() {
        return Err(format!("{name} は別の人物に統合されています"));
    }
    let Some((root, rel)) = at else {
        return Err(format!("{name} には主フォルダがありません"));
    };
    Ok((name, home(settings, root, rel)?))
}

/// Whether the folder `path` of the person `name`, as the database has it, is on the disk. When it was renamed or
/// moved outside the app, moving files there would make an empty folder of the old name again, beside the real one:
/// a scan has to find the real one first.
pub fn check_home(name: &str, path: &str) -> Result<(), String> {
    match pmm_fs::win::exists(path) {
        Some(true) => Ok(()),
        Some(false) => Err(format!(
            "「{name}」のフォルダが見つかりません（{path}）。名前か場所が変わったようなので、「処理」で走査してからやり直してください"
        )),
        None => Err(format!("ディスク（NAS）が答えません: {path}")),
    }
}

/// [`primary`], on the disk too.
fn primary_there(
    conn: &Connection,
    settings: &Settings,
    person: i64,
) -> Result<(String, Home), String> {
    let (name, at) = primary(conn, settings, person)?;
    check_home(&name, &at.path)?;
    Ok((name, at))
}

/// The absolute path of the category folder (`root`, `rel`).
fn category(
    conn: &Connection,
    settings: &Settings,
    root: &str,
    rel: &str,
) -> Result<String, String> {
    let found = pmm_db::folders::categories(conn).map_err(db_error)?;
    if !found.iter().any(|(r, d)| r == root && d == rel) {
        return Err("行き先は分類のフォルダではありません".to_owned());
    }
    Ok(home(settings, root.to_owned(), rel.to_owned())?.path)
}

/// A plan for one whole folder: refused as a whole, it is an error.
fn whole(plan: Plan) -> Result<Plan, String> {
    match plan.refused.first() {
        Some(r) => Err(r.why.clone()),
        None => Ok(plan),
    }
}

/// Rename the person to `name`: their primary folder is renamed, and their name follows it (pmm-fs).
pub fn plan_rename(
    conn: &Connection,
    settings: &Settings,
    person: i64,
    name: &str,
) -> Result<Plan, String> {
    check_name(name).map_err(|e| e.to_string())?;
    let (_, at) = primary(conn, settings, person)?;
    let Some((parent, old)) = at.path.rsplit_once('\\') else {
        return Err("ルートのフォルダの名前は変えられません".to_owned());
    };
    if old == name {
        return Err("今と同じ名前です".to_owned());
    }
    let to = format!("{parent}\\{name}");
    whole(plan_dir(settings, Action::RenameDir, &at.path, &to))
}

/// Move the person's primary folder into the category folder (`root`, `rel`).
pub fn plan_category(
    conn: &Connection,
    settings: &Settings,
    person: i64,
    root: &str,
    rel: &str,
) -> Result<Plan, String> {
    let (_, at) = primary(conn, settings, person)?;
    let to = join(
        &category(conn, settings, root, rel)?,
        &person_name(&at.root, &at.rel),
    );
    if path_key(&to) == path_key(&at.path) {
        return Err("今と同じ分類です".to_owned());
    }
    whole(plan_dir(settings, Action::MoveDir, &at.path, &to))
}

// ----- merging -----

/// `person` and everyone merged into them.
fn with_merged(conn: &Connection, person: i64) -> rusqlite::Result<HashSet<i64>> {
    conn.prepare(
        "WITH RECURSIVE g(id) AS (SELECT ?1 UNION SELECT p.id FROM persons p JOIN g ON p.merged_into = g.id) \
         SELECT id FROM g",
    )?
    .query_map([person], |r| r.get(0))?
    .collect()
}

/// The present folders of `persons`, by root and path.
fn homes(
    conn: &Connection,
    settings: &Settings,
    persons: &HashSet<i64>,
) -> Result<Vec<Home>, String> {
    let rows: Vec<(i64, String, String)> = conn
        .prepare(
            "SELECT person_id, root, rel_dir FROM folders \
             WHERE present = 1 AND role = 'person' AND person_id IS NOT NULL ORDER BY root, rel_dir",
        )
        .and_then(|mut s| {
            s.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
                .collect()
        })
        .map_err(db_error)?;
    rows.into_iter()
        .filter(|(p, ..)| persons.contains(p))
        .map(|(_, root, rel)| home(settings, root, rel))
        .collect()
}

/// How many photos and videos the person has in their folders (and in those of who was merged into them).
fn count_files(conn: &Connection, settings: &Settings, person: i64) -> Result<usize, String> {
    let ids = with_merged(conn, person).map_err(db_error)?;
    let mut files = HashSet::new();
    for h in homes(conn, settings, &ids)? {
        let rows = files_below(conn, &h).map_err(db_error)?;
        files.extend(rows.into_iter().filter(|f| f.media).map(|f| f.id));
    }
    Ok(files.len())
}

/// Record that `away` is the same person as `keep` (whose name and category stay). Moves nothing.
pub fn merge(
    conn: &mut Connection,
    settings: &Settings,
    keep: i64,
    away: i64,
) -> Result<(), String> {
    if keep == away {
        return Err("同じ人物どうしは統合できません".to_owned());
    }
    let tx = conn
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    primary(&tx, settings, keep)?;
    let n = tx
        .execute(
            "UPDATE persons SET merged_into = ?2 WHERE id = ?1 AND merged_into IS NULL",
            [away, keep],
        )
        .map_err(db_error)?;
    if n == 0 {
        return Err("統合する人物は記録にないか、もう統合されています".to_owned());
    }
    pmm_db::bump_data_version(&tx).map_err(db_error)?;
    tx.commit().map_err(db_error)
}

/// Take back the decision that `away` is someone else. Refused while what was theirs, or a part of it, is with the
/// other person: the move is undone first ([`undo_merge`] does both).
pub fn unmerge(conn: &mut Connection, settings: &Settings, away: i64) -> Result<(), String> {
    let tx = conn
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    let has_folder: bool = tx
        .query_row(
            "SELECT EXISTS (SELECT 1 FROM folders WHERE person_id = ?1 AND present = 1)",
            [away],
            |r| r.get(0),
        )
        .map_err(db_error)?;
    if !has_folder {
        return Err("中身が統合先に移っています。先に移動を戻してください".to_owned());
    }
    if moved_by_merges(&tx, settings, None)
        .map_err(db_error)?
        .contains(&away)
    {
        return Err(
            "中身の一部が統合先に移っています。先に「記録」でその移動を戻してください".to_owned(),
        );
    }
    let n = tx
        .execute(
            "UPDATE persons SET merged_into = NULL WHERE id = ?1 AND merged_into IS NOT NULL",
            [away],
        )
        .map_err(db_error)?;
    if n == 0 {
        return Err("その人物は統合されていません".to_owned());
    }
    pmm_db::bump_data_version(&tx).map_err(db_error)?;
    tx.commit().map_err(db_error)
}

/// The merged-away persons who still have a folder (「統合済み・移動待ち」), as (merged away, merged into).
pub fn waiting(conn: &Connection) -> rusqlite::Result<Vec<(i64, i64)>> {
    conn.prepare(
        "SELECT p.id, p.merged_into FROM persons p WHERE p.merged_into IS NOT NULL AND EXISTS \
         (SELECT 1 FROM folders d WHERE d.person_id = p.id AND d.present = 1) ORDER BY p.id",
    )?
    .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
    .collect()
}

struct FileRow {
    id: i64,
    rel: String,
    parent: Option<i64>,
    /// a photo or a video
    media: bool,
}

/// The present files anywhere below the folder.
fn files_below(conn: &Connection, h: &Home) -> rusqlite::Result<Vec<FileRow>> {
    // "a\" up to "a]" (the character after "\") is everything that starts with "a\", by the UNIQUE index
    let (from, to) = if h.rel.is_empty() {
        (String::new(), "\u{10ffff}".to_owned())
    } else {
        (format!("{}\\", h.rel), format!("{}]", h.rel))
    };
    conn.prepare_cached(
        "SELECT id, rel_path, parent_id, kind IN ('image', 'video') FROM files \
         WHERE root = ?1 AND rel_path > ?2 AND rel_path < ?3 AND present = 1",
    )?
    .query_map(params![h.root, from, to], |r| {
        Ok(FileRow {
            id: r.get(0)?,
            rel: r.get(1)?,
            parent: r.get(2)?,
            media: r.get(3)?,
        })
    })?
    .collect()
}

/// Move what is in the folders of `away` (and of those merged into them earlier) into `keep`'s primary folder,
/// keeping the subfolders. Run after [`merge`], and again for what had to wait. Parts that cannot go are in
/// `refused`, and the rest goes.
pub fn plan_merge(
    conn: &Connection,
    settings: &Settings,
    keep: i64,
    away: i64,
) -> Result<Plan, String> {
    let (_, to) = primary_there(conn, settings, keep)?;
    let ids = with_merged(conn, away).map_err(db_error)?;
    if ids.contains(&keep) {
        return Err("同じ人物どうしは統合できません".to_owned());
    }
    let from = homes(conn, settings, &ids)?;
    if from.is_empty() {
        return Err("統合する人物にはフォルダがありません".to_owned());
    }
    let to_key = path_key(&to.path);
    let mut c = Contents {
        junk: settings
            .move_
            .junk_names
            .iter()
            .map(|n| name_key(n))
            .collect(),
        ..Contents::default()
    };
    for h in &from {
        let key = path_key(&h.path);
        if key.starts_with(&to_key) || to_key.starts_with(&key) {
            return Err(format!(
                "片方のフォルダがもう片方の中にあるので、移せません: {}",
                h.path
            ));
        }
        for f in files_below(conn, h).map_err(db_error)? {
            let base = h.path[..h.path.len() - h.rel.len()].trim_end_matches('\\');
            c.files
                .insert(path_key(&join(base, &f.rel)), (f.id, f.parent));
        }
    }
    // folders with a role of their own, wherever they are (the plan looks only at those on its way)
    let roles: Vec<(String, String)> = conn
        .prepare(
            "SELECT root, rel_dir FROM folders \
             WHERE present = 1 AND role IN ('category', 'person', 'group', 'sort') AND rel_dir <> ''",
        )
        .and_then(|mut s| {
            s.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect()
        })
        .map_err(db_error)?;
    let near: Vec<String> = from
        .iter()
        .map(|h| path_key(&h.path))
        .chain([to_key])
        .collect();
    for (root, rel) in roles {
        let Some(root) = settings.root(&root) else {
            continue;
        };
        let key = path_key(&join(&root.path, &rel));
        if near.iter().any(|n| key != *n && key.starts_with(n)) {
            c.held.insert(key);
        }
    }
    let srcs: Vec<String> = from.iter().map(|h| h.path.clone()).collect();
    for s in &srcs {
        c.held.remove(&path_key(s));
    }
    Ok(plan_contents(&srcs, &to.path, &c))
}

/// What [`merge_and_move`] did.
#[derive(Debug)]
pub struct Merged {
    /// how many photos and videos went to the other person
    pub moved: usize,
    /// how many did not
    pub left: usize,
    /// the merged-away person still has a folder ([`waiting`])
    pub waits: bool,
    /// why something did not go
    pub why: Option<String>,
    pub batch: Option<i64>,
    /// undoing `batch` takes the decision back too; else it is taken back by itself ([`unmerge`])
    pub with_batch: bool,
}

/// [`merge`] (unless it is `decided` already), then the move of [`plan_merge`]. Err: nothing was done. A move that
/// cannot be made is not an error: the decision stays, and the rest waits.
pub fn merge_and_move(
    conn: &mut Connection,
    settings: &Settings,
    keep: i64,
    away: i64,
    decided: bool,
) -> Result<Merged, String> {
    let before = count_files(conn, settings, away)?;
    if !decided {
        merge(conn, settings, keep, away)?;
    }
    let mut batch = None;
    let why = match plan_merge(conn, settings, keep, away) {
        Err(e) => Some(e),
        Ok(plan) => match pmm_fs::run(conn, settings, &plan, MERGE) {
            Err(e) => Some(e.to_string()),
            Ok(r) => {
                batch = r.batch;
                let failed = r.failed.first().map(|f| f.error.clone());
                failed.or_else(|| plan.refused.first().map(|r| r.why.clone()))
            }
        },
    };
    let left = count_files(conn, settings, away).unwrap_or(0);
    let with_batch =
        batch.is_some_and(|b| merged_by(conn, settings, b).is_ok_and(|p| p.contains(&away)));
    Ok(Merged {
        moved: before.saturating_sub(left),
        left,
        waits: waiting(conn).is_ok_and(|w| w.iter().any(|(p, _)| *p == away)),
        why,
        batch,
        with_batch,
    })
}

/// The merged-away persons whose folders the steps in effect of `batch` emptied, when it is the move of a merge.
/// When an undo of it stopped in the middle, the steps already taken back count too: the decision is taken back
/// only at its end. (An undo that ended leaves no step `done`, only `undone` and `undo_failed`.)
fn merged_by(conn: &Connection, settings: &Settings, batch: i64) -> rusqlite::Result<Vec<i64>> {
    // a merged folder that was empty from the start leaves only its cleanup
    let is_merge: bool = conn.query_row(
        "SELECT EXISTS (SELECT 1 FROM move_log WHERE batch = ?1 AND reason = ?2) OR NOT EXISTS \
         (SELECT 1 FROM move_log WHERE batch = ?1 AND reason <> 'cleanup')",
        params![batch, MERGE],
        |r| r.get(0),
    )?;
    if !is_merge {
        return Ok(Vec::new());
    }
    let srcs: Vec<String> = conn
        .prepare(
            "SELECT src FROM move_log WHERE batch = ?1 AND action <> 'mkdir' \
             AND (state IN ('done', 'undo_failed') OR state = 'undone' AND EXISTS \
              (SELECT 1 FROM move_log WHERE batch = ?1 AND (state = 'done' OR state = 'undo_failed' AND error = ?2)))",
        )?
        .query_map(params![batch, UNDOING], |r| {
            Ok(path_key(&r.get::<_, String>(0)?))
        })?
        .collect::<rusqlite::Result<_>>()?;
    let folders: Vec<(i64, i64, String, String)> = conn
        .prepare(
            "SELECT p.id, p.merged_into, d.root, d.rel_dir FROM folders d JOIN persons p ON p.id = d.person_id \
             WHERE p.merged_into IS NOT NULL",
        )?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?
        .collect::<rusqlite::Result<_>>()?;
    let mut found: HashMap<i64, i64> = HashMap::new();
    for (id, into, root, rel) in folders {
        let Some(root) = settings.root(&root) else {
            continue;
        };
        let key = path_key(&join(&root.path, &rel));
        if srcs.iter().any(|s| s.starts_with(&key)) {
            found.insert(id, into);
        }
    }
    // someone merged earlier into the one merged here stays with them
    let out: BTreeSet<i64> = found
        .iter()
        .filter(|(_, into)| !found.contains_key(into))
        .map(|(id, _)| *id)
        .collect();
    Ok(out.into_iter().collect())
}

/// The merged-away persons who are with the other by a move in effect, `batch` left out.
fn moved_by_merges(
    conn: &Connection,
    settings: &Settings,
    batch: Option<i64>,
) -> rusqlite::Result<HashSet<i64>> {
    let batches: Vec<i64> = conn
        .prepare(
            "SELECT DISTINCT batch FROM move_log WHERE reason = ?1 AND state IN ('done', 'undo_failed') \
             AND batch IS NOT ?2",
        )?
        .query_map(params![MERGE, batch], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let mut out = HashSet::new();
    for b in batches {
        out.extend(merged_by(conn, settings, b)?);
    }
    Ok(out)
}

/// Undo the operation `batch` as `pmm_fs::undo` does; when it was the move of a merge and all of it went back, the
/// decision is taken back too, so the two persons are as they were. Returns the persons who are their own again.
/// Any other operation is simply undone.
pub fn undo_merge(
    conn: &mut Connection,
    settings: &Settings,
    batch: i64,
) -> Result<(UndoReport, Vec<i64>), UndoError> {
    let away = merged_by(conn, settings, batch)?;
    let report = pmm_fs::undo(conn, settings, batch)?;
    link_again(conn)?;
    // a folder the move made may stay (something came into it since); what moved must all be back
    if report.stopped || report.failed.iter().any(|f| f.action != Action::Mkdir) {
        return Ok((report, Vec::new()));
    }
    let back = part(conn, settings, batch, away)?;
    Ok((report, back))
}

/// Take back the decision for `away`, whose move `batch` was undone. Returns those who are their own again.
fn part(
    conn: &mut Connection,
    settings: &Settings,
    batch: i64,
    away: Vec<i64>,
) -> rusqlite::Result<Vec<i64>> {
    // another move of the same merge (one run again for what had to wait) is still in effect
    let other = moved_by_merges(conn, settings, Some(batch))?;
    let back: Vec<i64> = away.into_iter().filter(|p| !other.contains(p)).collect();
    if !back.is_empty() {
        pmm_fs::write(conn, |tx| {
            for p in &back {
                tx.execute("UPDATE persons SET merged_into = NULL WHERE id = ?1", [p])?;
            }
            pmm_db::bump_data_version(tx).map(|_| ())
        })?;
    }
    Ok(back)
}

/// `pmm_fs::recover_planned`, and when the undo of a merge had stopped at its very last step, its decision is
/// taken back as [`undo_merge`] would have.
pub fn recover(conn: &mut Connection, settings: &Settings) -> rusqlite::Result<Vec<Unsure>> {
    let batches: Vec<i64> = conn
        .prepare("SELECT DISTINCT batch FROM move_log WHERE state = 'undo_failed' AND error = ?1")?
        .query_map([UNDOING], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let stopped = batches
        .into_iter()
        .map(|b| Ok((b, merged_by(conn, settings, b)?)))
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let unsure = pmm_fs::recover_planned(conn, settings)?;
    for (batch, away) in stopped {
        // the same as after an undo: only a folder the move made may be left
        let left: bool = conn.query_row(
            "SELECT EXISTS (SELECT 1 FROM move_log WHERE batch = ?1 AND (state = 'done' \
             OR state = 'undo_failed' AND (action <> 'mkdir' OR error = ?2)))",
            params![batch, UNDOING],
            |r| r.get(0),
        )?;
        if !left {
            part(conn, settings, batch, away)?;
        }
    }
    link_again(conn)?;
    Ok(unsure)
}

// ----- a new person where a merged-away one was -----

/// `meta` keys: the operation that made a folder again where a merged-away person's was -> whose it was.
const FORMER: &str = "former_person:";

/// The folder `folder`, made again by the operation `batch` for a new person, lets go of the merged-away person who
/// had it before: else the new person's files would be those of the person they were merged into. Whose it was is
/// kept, for when `batch` is undone ([`link_again`]).
pub fn leave_merged(conn: &mut Connection, folder: i64, batch: i64) -> rusqlite::Result<()> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let former: Option<(i64, i64)> = tx
        .query_row(
            "SELECT d.person_id, d.is_primary FROM folders d JOIN persons p ON p.id = d.person_id \
             WHERE d.id = ?1 AND p.merged_into IS NOT NULL",
            [folder],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    if let Some((person, primary)) = former {
        tx.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?1, ?2)",
            params![
                format!("{FORMER}{batch}"),
                format!("{folder} {person} {primary}")
            ],
        )?;
        tx.execute(
            "UPDATE folders SET person_id = NULL, is_primary = 0 WHERE id = ?1",
            [folder],
        )?;
        pmm_db::bump_data_version(&tx)?;
    }
    tx.commit()
}

/// Gives the folders of [`leave_merged`] back to the merged-away person once the operation that made them again is
/// undone and they are gone: undoing the merge looks for them there.
fn link_again(conn: &mut Connection) -> rusqlite::Result<()> {
    let kept: Vec<(String, String)> = conn
        .prepare("SELECT key, value FROM meta WHERE substr(key, 1, length(?1)) = ?1")?
        .query_map([FORMER], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    for (key, value) in kept {
        let batch = key[FORMER.len()..].parse::<i64>();
        let ids: Vec<i64> = value.split(' ').filter_map(|v| v.parse().ok()).collect();
        let (Ok(batch), &[folder, person, primary]) = (batch, ids.as_slice()) else {
            continue;
        };
        pmm_fs::write(conn, |tx| {
            let undone: bool = tx.query_row(
                "SELECT NOT EXISTS (SELECT 1 FROM move_log WHERE batch = ?1 \
                     AND (state IN ('planned', 'done') OR state = 'undo_failed' AND error = ?2)) \
                 AND NOT EXISTS (SELECT 1 FROM folders WHERE id = ?3 AND present = 1)",
                params![batch, UNDOING, folder],
                |r| r.get(0),
            )?;
            if undone {
                tx.execute(
                    "UPDATE folders SET person_id = ?2, is_primary = ?3 WHERE id = ?1",
                    [folder, person, primary],
                )?;
                tx.execute("DELETE FROM meta WHERE key = ?1", [&key])?;
                pmm_db::bump_data_version(tx)?;
            }
            Ok(())
        })?;
    }
    Ok(())
}

// ----- taking files out -----

/// Where files taken out of a person's folder go.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TakeOut {
    /// into this person's primary folder
    Person(i64),
    /// into a new folder `name` in the category folder (`root`, `parent`); the caller makes it a person's
    New {
        root: String,
        parent: String,
        name: String,
    },
    /// into `[move] takeout_dir` of the first `unsorted` root, to be sorted again: whose they are is not known
    Unsorted,
}

/// Move `files` (photos and videos, with their sidecars) out to `to`. Files no longer there are left out.
pub fn plan_take_out(
    conn: &Connection,
    settings: &Settings,
    files: &[i64],
    to: &TakeOut,
) -> Result<Plan, String> {
    let dest = match to {
        TakeOut::Person(p) => primary_there(conn, settings, *p)?.1.path,
        TakeOut::New { root, parent, name } => {
            check_name(name).map_err(|e| e.to_string())?;
            let dir = category(conn, settings, root, parent)?;
            // a new person gets a new folder; one already there is someone's
            if has_name(&dir, name)? {
                return Err(format!(
                    "{dir}\\{name} はもうあります。別の名前にしてください"
                ));
            }
            join(&dir, name)
        }
        TakeOut::Unsorted => {
            let root = settings
                .roots
                .iter()
                .find(|r| r.kind == RootKind::Unsorted)
                .ok_or("振り分ける前のルートが設定にありません")?;
            join(&root.path, &settings.move_.takeout_dir)
        }
    };
    let abs = |root: &str, rel: &str| settings.root(root).map(|r| join(&r.path, rel));
    let mut seen = HashSet::new();
    let files: Vec<i64> = files.iter().copied().filter(|f| seen.insert(*f)).collect();
    let side = pmm_db::sorting::sidecars(conn, &files).map_err(db_error)?;
    let mut items = Vec::new();
    for f in files {
        let row: Option<(String, String)> = conn
            .query_row(
                "SELECT root, rel_path FROM files \
                 WHERE id = ?1 AND present = 1 AND kind IN ('image', 'video')",
                [f],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()
            .map_err(db_error)?;
        let Some(src) = row.and_then(|(root, rel)| abs(&root, &rel)) else {
            continue;
        };
        if path_key(&src).starts_with(&path_key(&dest)) {
            return Err("選んだファイルは、もうその行き先にあります".to_owned());
        }
        items.push(Item {
            action: Action::Move,
            file_id: Some(f),
            src,
            dst_dir: dest.clone(),
            sidecars: side
                .iter()
                .filter(|(parent, ..)| *parent == f)
                .filter_map(|(_, id, root, rel)| {
                    Some(Sidecar {
                        file_id: Some(*id),
                        src: abs(root, rel)?,
                    })
                })
                .collect(),
        });
    }
    if items.is_empty() {
        return Err("移すファイルがありません".to_owned());
    }
    Ok(plan_moves(&items))
}

//! The reads of the M1 screens (design doc 6.3): 「処理」 (worker_runs), 「記録」 (move_log by operation), and
//! how stale the candidates are (design doc 5.3). Each takes any connection; the screens pass the read-only one.

use rusqlite::{Connection, OptionalExtension, Row};

/// One run of pmm-worker (a `worker_runs` row).
#[derive(Debug, Clone, PartialEq)]
pub struct Run {
    pub id: i64,
    pub command: String,
    pub args_json: String,
    pub started_at: String,
    pub finished_at: Option<String>,
    /// running, done, failed, cancelled or aborted
    pub status: String,
    pub data_version: Option<i64>,
    pub summary_json: Option<String>,
}

const RUN_COLUMNS: &str =
    "id, command, args_json, started_at, finished_at, status, data_version, summary_json";

fn run(r: &Row<'_>) -> rusqlite::Result<Run> {
    Ok(Run {
        id: r.get(0)?,
        command: r.get(1)?,
        args_json: r.get(2)?,
        started_at: r.get(3)?,
        finished_at: r.get(4)?,
        status: r.get(5)?,
        data_version: r.get(6)?,
        summary_json: r.get(7)?,
    })
}

/// The latest `limit` runs, newest first (「処理」's history).
pub fn runs(conn: &Connection, limit: usize) -> rusqlite::Result<Vec<Run>> {
    let mut stmt = conn.prepare_cached(&format!(
        "SELECT {RUN_COLUMNS} FROM worker_runs ORDER BY id DESC LIMIT ?1"
    ))?;
    stmt.query_map([limit as i64], run)?.collect()
}

/// The latest finished run of `command` (`status='done'`).
pub fn last_done_run(conn: &Connection, command: &str) -> rusqlite::Result<Option<Run>> {
    conn.query_row(
        &format!(
            "SELECT {RUN_COLUMNS} FROM worker_runs WHERE command = ?1 AND status = 'done' \
             ORDER BY id DESC LIMIT 1"
        ),
        [command],
        run,
    )
    .optional()
}

/// The latest finished run of `command` that was given the switch `--flag` (the worker keeps its arguments in
/// `args_json`, a switch as `true`): one command can do two things, as `framegrab` and `framegrab --measure`.
pub fn last_done_run_with(
    conn: &Connection,
    command: &str,
    flag: &str,
) -> rusqlite::Result<Option<Run>> {
    conn.query_row(
        &format!(
            "SELECT {RUN_COLUMNS} FROM worker_runs WHERE command = ?1 AND status = 'done' \
             AND CASE WHEN json_valid(args_json) THEN json_extract(args_json, '$.' || ?2) END = 1 \
             ORDER BY id DESC LIMIT 1"
        ),
        [command, flag],
        run,
    )
    .optional()
}

/// The latest finished run of `command` that was not given the switch `--flag` (its `args_json` holds it as
/// `false`, or not at all): `framegrab` without `--measure`.
pub fn last_done_run_without(
    conn: &Connection,
    command: &str,
    flag: &str,
) -> rusqlite::Result<Option<Run>> {
    conn.query_row(
        &format!(
            "SELECT {RUN_COLUMNS} FROM worker_runs WHERE command = ?1 AND status = 'done' \
             AND CASE WHEN json_valid(args_json) THEN coalesce(json_extract(args_json, '$.' || ?2), 0) END = 0 \
             ORDER BY id DESC LIMIT 1"
        ),
        [command, flag],
        run,
    )
    .optional()
}

/// How manychanges the candidates are behind (design doc 5.3: 「候補が古い（N 回変わったあと）」):
/// `meta.data_version` minus the one the last finished `match-people` used. `None` when there are no
/// candidates yet.
pub fn candidates_behind(conn: &Connection) -> rusqlite::Result<Option<i64>> {
    let Some(last) = last_done_run(conn, "match-people")? else {
        return Ok(None);
    };
    let now = crate::data_version(conn)?;
    Ok(Some(now - last.data_version.unwrap_or(0)))
}

/// How many analyzed files still lack a vector of the newer models: what `reembed` has left to read (the same
/// condition as the worker's `db.LACKS_NEW_VECTORS`). It looks at every analyzed file, so not on the screen's thread.
pub fn lacking_new_vectors(conn: &Connection) -> rusqlite::Result<i64> {
    conn.query_row(
        "SELECT COUNT(*) FROM files f
         WHERE f.kind IN ('image', 'video') AND f.present = 1 AND f.analysis_state = 'done' AND (
            EXISTS (SELECT 1 FROM frames p WHERE p.file_id = f.id AND NOT EXISTS
                    (SELECT 1 FROM frame_vecs v WHERE v.frame_id = p.id AND v.kind = 'siglip2'))
            OR EXISTS (SELECT 1 FROM frames p WHERE p.file_id = f.id AND NOT EXISTS
                    (SELECT 1 FROM frame_vecs v WHERE v.frame_id = p.id AND v.kind = 'dinov3'))
            OR EXISTS (SELECT 1 FROM faces p WHERE p.file_id = f.id AND NOT EXISTS
                    (SELECT 1 FROM face_vecs v WHERE v.face_id = p.id AND v.kind = 'face_kprpe')))",
        [],
        |r| r.get(0),
    )
}

/// One operation of the record (a `move_log` batch): the unit the owner undoes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Batch {
    pub batch: i64,
    /// the reason of its first step ('sort', 'merge', ...)
    pub reason: String,
    pub created_at: String,
    pub updated_at: String,
    pub n_steps: i64,
    pub n_planned: i64,
    pub n_done: i64,
    pub n_failed: i64,
    pub n_undone: i64,
    pub n_undo_failed: i64,
}

/// The latest `limit` operations, newest first (「記録」).
pub fn batches(conn: &Connection, limit: usize) -> rusqlite::Result<Vec<Batch>> {
    let mut stmt = conn.prepare_cached(
        "SELECT batch,
                (SELECT reason FROM move_log f WHERE f.batch = m.batch ORDER BY seq LIMIT 1),
                MIN(created_at), MAX(updated_at), COUNT(*),
                SUM(state = 'planned'), SUM(state = 'done'), SUM(state = 'failed'),
                SUM(state = 'undone'), SUM(state = 'undo_failed')
         FROM move_log m GROUP BY batch ORDER BY batch DESC LIMIT ?1",
    )?;
    stmt.query_map([limit as i64], |r| {
        Ok(Batch {
            batch: r.get(0)?,
            reason: r.get(1)?,
            created_at: r.get(2)?,
            updated_at: r.get(3)?,
            n_steps: r.get(4)?,
            n_planned: r.get(5)?,
            n_done: r.get(6)?,
            n_failed: r.get(7)?,
            n_undone: r.get(8)?,
            n_undo_failed: r.get(9)?,
        })
    })?
    .collect()
}

/// The newest operation with a step still in effect (done, or an undo that failed): what `Ctrl+Z` takes back.
pub fn newest_in_effect(conn: &Connection) -> rusqlite::Result<Option<i64>> {
    conn.query_row(
        "SELECT MAX(batch) FROM move_log WHERE state IN ('done', 'undo_failed')",
        [],
        |r| r.get(0),
    )
}

/// One step of an operation (a `move_log` row).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Step {
    pub id: i64,
    pub batch: i64,
    pub seq: i64,
    /// move, retreat, move_dir, rename_dir, mkdir or rmdir
    pub action: String,
    pub file_id: Option<i64>,
    pub src: String,
    pub dst: String,
    /// planned, done, failed, undone or undo_failed
    pub state: String,
    pub error: Option<String>,
    pub reason: String,
    pub created_at: String,
    pub updated_at: String,
}

const STEP_COLUMNS: &str =
    "id, batch, seq, action, file_id, src, dst, state, error, reason, created_at, updated_at";

fn step(r: &Row<'_>) -> rusqlite::Result<Step> {
    Ok(Step {
        id: r.get(0)?,
        batch: r.get(1)?,
        seq: r.get(2)?,
        action: r.get(3)?,
        file_id: r.get(4)?,
        src: r.get(5)?,
        dst: r.get(6)?,
        state: r.get(7)?,
        error: r.get(8)?,
        reason: r.get(9)?,
        created_at: r.get(10)?,
        updated_at: r.get(11)?,
    })
}

/// The steps of one operation, in order.
pub fn steps(conn: &Connection, batch: i64) -> rusqlite::Result<Vec<Step>> {
    let mut stmt = conn.prepare_cached(&format!(
        "SELECT {STEP_COLUMNS} FROM move_log WHERE batch = ?1 ORDER BY seq"
    ))?;
    stmt.query_map([batch], step)?.collect()
}

/// The steps still `planned` (an operation that stopped half way; design doc 6.5, step 6), in order.
pub fn planned_steps(conn: &Connection) -> rusqlite::Result<Vec<Step>> {
    let mut stmt = conn.prepare_cached(&format!(
        "SELECT {STEP_COLUMNS} FROM move_log WHERE state = 'planned' ORDER BY batch, seq"
    ))?;
    stmt.query_map([], step)?.collect()
}

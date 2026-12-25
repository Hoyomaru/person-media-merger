//! 「全部まとめて」 without a window (M3 plan 3.0b): `pmm --data-dir DIR --run-all`, for the nightly task. The
//! same steps as the 「処理」 screen ([`ALL_STEPS`]), one after another; the first that does not end well stops
//! the rest, and each worker gets the arguments the window gives it ([`job_args`]). Nothing is moved. What happened goes to `data_dir\logs\run-all.log` (the workers' stderr to
//! `worker.log`, as from the app).

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;

use pmm_worker_client::{Options, Outcome, Worker};
use rusqlite::Connection;

use crate::session::{ALL_STEPS, Step, WorkerCommand, job_args, read_settings, unreached};

/// How a run ended.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RunAll {
    Done,
    /// a step did not end well; the text says which and why
    Stopped(String),
    /// the scan could not reach every root; the text says which
    Unreached(String),
    /// another worker held the data_dir (the app's, or a run still going): nothing was wrong, it can run later
    Busy(String),
}

impl RunAll {
    /// The exit code of `pmm --run-all`: 0 done, 1 stopped, 3 the NAS did not answer, 6 busy (as pmm-worker's), 2
    /// could not start.
    pub fn exit_code(&self) -> i32 {
        match self {
            RunAll::Done => 0,
            RunAll::Stopped(_) => 1,
            RunAll::Unreached(_) => crate::nightly::UNREACHED,
            RunAll::Busy(_) => 6,
        }
    }
}

/// The log of the runs.
pub fn log_path(data_dir: &Path) -> PathBuf {
    data_dir.join("logs").join("run-all.log")
}

struct Log {
    file: Option<std::fs::File>,
}

impl Log {
    fn open(data_dir: &Path) -> Log {
        let path = log_path(data_dir);
        let file = path
            .parent()
            .and_then(|d| std::fs::create_dir_all(d).ok())
            .and_then(|()| {
                std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&path)
                    .ok()
            });
        Log { file }
    }

    /// One line, with the local time (from SQLite, as the database writes times).
    fn say(&mut self, conn: Option<&Connection>, text: &str) {
        let at = conn
            .and_then(|c| {
                c.query_row(
                    "SELECT strftime('%Y-%m-%d %H:%M:%S', 'now', 'localtime')",
                    [],
                    |r| r.get::<_, String>(0),
                )
                .ok()
            })
            .unwrap_or_default();
        let line = format!("{at} {text}");
        println!("{line}");
        if let Some(f) = &mut self.file {
            let _ = writeln!(f, "{line}");
        }
    }
}

/// Runs every step of 「全部まとめて」 on `data_dir`. Err: it could not start (settings the app would refuse, no
/// database, or no such worker).
pub fn run_all(data_dir: &Path, worker: &WorkerCommand) -> Result<RunAll, String> {
    let mut log = Log::open(data_dir);
    if let Err(e) = read_settings(data_dir) {
        log.say(None, &format!("始められません: {e}"));
        return Err(e);
    }
    let db_path = data_dir.join(pmm_db::DB_NAME);
    let mut conn = match pmm_db::open(&db_path) {
        Ok(c) => c,
        Err(e) => {
            log.say(None, &format!("始められません: {e}"));
            return Err(e.to_string());
        }
    };
    log.say(Some(&conn), "全部まとめて: 始めます");
    if let Err(e) = pmm_db::backup::daily(&conn, &db_path) {
        log.say(Some(&conn), &e.to_string());
    }
    for step in ALL_STEPS {
        let label = step.label();
        let ended = match step {
            Step::Job(kind) => {
                let mut cmd = Command::new(&worker.program);
                cmd.args(&worker.args).args(job_args(kind, data_dir));
                let opts = Options {
                    stderr_log: Some(data_dir.join("logs").join("worker.log")),
                    ..Options::default()
                };
                let w = match Worker::start(cmd, opts) {
                    Ok(w) => w,
                    Err(e) => {
                        let why = format!("{label}: pmm-worker を起動できません: {e}");
                        log.say(Some(&conn), &why);
                        return Err(why);
                    }
                };
                let exit = w.wait(None);
                let state = w.state();
                let outcome = exit.map_or(Outcome::Crashed, |e| e.outcome);
                let mut line = format!("{label}: {}", outcome.label());
                if let Some(r) = &state.result {
                    line.push_str(&format!(" {}", serde_json::Value::Object(r.clone())));
                }
                if !state.items.is_empty() {
                    line.push_str(&format!("（注意 {} 件）", state.items.len()));
                }
                if let Some(e) = &state.error {
                    line.push_str(&format!(" {}", e.message));
                }
                log.say(Some(&conn), &line);
                match outcome {
                    Outcome::Done => {
                        if let Some(why) = unreached(kind, &state) {
                            let text = format!("{label}で止まりました（{why}）");
                            log.say(Some(&conn), &format!("全部まとめて: {text}"));
                            return Ok(RunAll::Unreached(text));
                        }
                        None
                    }
                    Outcome::Busy => {
                        return Ok(RunAll::Busy(format!("{label}: {}", outcome.label())));
                    }
                    o => Some(o.label().to_owned()),
                }
            }
            Step::SyncPersons => match pmm_domain::persons::sync_persons(&mut conn) {
                Ok(r) => {
                    log.say(
                        Some(&conn),
                        &format!(
                            "{label}: 人物を {} 人作り、{} 個のフォルダを人物から外しました",
                            r.created.len(),
                            r.unlinked
                        ),
                    );
                    None
                }
                Err(e) => Some(e.to_string()),
            },
        };
        if let Some(why) = ended {
            let text = format!("{label}で止まりました（{why}）");
            log.say(Some(&conn), &format!("全部まとめて: {text}"));
            return Ok(RunAll::Stopped(text));
        }
    }
    log.say(Some(&conn), "全部まとめて: 終わりました");
    Ok(RunAll::Done)
}

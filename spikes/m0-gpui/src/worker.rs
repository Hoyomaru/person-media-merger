//! T7: run spikes/fake-worker as a child process, read its JSON Lines progress on a
//! background thread, and keep only the latest state for the UI (one draw per frame,
//! however many lines arrive). The child is put in a Job Object with
//! KILL_ON_JOB_CLOSE, so it dies with this process even when this process is killed.

use std::io::{BufRead, BufReader};
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;

use windows::Win32::Foundation::HANDLE;
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
    SetInformationJobObject,
};

const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Default, Clone)]
pub struct WorkerState {
    pub mode: String,
    pub pid: u32,
    pub lines: u64,
    pub bad_lines: u64,
    pub done: u64,
    pub total: u64,
    pub message: String,
    pub exited: Option<String>,
    pub stderr_tail: String,
    pub started: Option<Instant>,
}

impl WorkerState {
    pub fn fraction(&self) -> f32 {
        if self.total == 0 { 0.0 } else { (self.done as f32 / self.total as f32).min(1.0) }
    }

    pub fn summary(&self) -> String {
        let secs = self.started.map(|s| s.elapsed().as_secs_f64()).unwrap_or(0.0).max(0.001);
        let mut s = format!(
            "ワーカー（{}・pid {}）: {}/{} / {} 行（毎秒 {:.0} 行）/ 読めない行 {} / {}",
            self.mode,
            self.pid,
            self.done,
            self.total,
            self.lines,
            self.lines as f64 / secs,
            self.bad_lines,
            self.message
        );
        if let Some(e) = &self.exited {
            s.push_str(&format!(" / 終了: {e}"));
            if !self.stderr_tail.is_empty() {
                s.push_str(&format!("（{}）", self.stderr_tail));
            }
        }
        s
    }
}

static MODE: OnceLock<String> = OnceLock::new();
static STATE: OnceLock<Arc<Mutex<WorkerState>>> = OnceLock::new();

/// Write the worker's current counters to results/worker.jsonl (end of a benchmark).
pub fn record_snapshot(when: &str) {
    let Some(st) = STATE.get() else { return };
    let s = st.lock().unwrap();
    let secs = s.started.map(|t| t.elapsed().as_secs_f64()).unwrap_or(0.0);
    crate::data::write_result(
        "worker.jsonl",
        &serde_json::json!({
            "when": when, "mode": s.mode, "lines": s.lines, "bad_lines": s.bad_lines,
            "seconds": (secs * 10.0).round() / 10.0,
            "lines_per_s": if secs > 0.0 { (s.lines as f64 / secs).round() } else { 0.0 },
            "exit": s.exited,
        })
        .to_string(),
    );
}

/// The worker mode running beside a benchmark, recorded with its results.
pub fn mode_label() -> Option<String> {
    MODE.get().cloned()
}

fn script_path() -> PathBuf {
    // spikes/m0-gpui -> spikes/fake-worker/fake_worker.py
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("fake-worker")
        .join("fake_worker.py")
}

/// `mode`: slow (5 lines/s), flood (1,000 lines/s) or crash (slow, then exit code 3).
pub fn spawn(mode: &str) -> Arc<Mutex<WorkerState>> {
    let _ = MODE.set(mode.to_string());
    let state = Arc::new(Mutex::new(WorkerState {
        mode: mode.to_string(),
        message: "起動中".into(),
        started: Some(Instant::now()),
        ..Default::default()
    }));
    let _ = STATE.set(state.clone());
    let (rate, seconds, crash_at) = match mode {
        "flood" => (1000, 900, 0),
        "crash" => (5, 900, 15),
        _ => (5, 900, 0),
    };
    let python = std::env::var("M0_PYTHON").unwrap_or_else(|_| "python".into());
    let mut cmd = Command::new(python);
    cmd.arg(script_path())
        .args(["--rate", &rate.to_string(), "--seconds", &seconds.to_string()])
        .args(["--crash-at", &crash_at.to_string()])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW);
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            state.lock().unwrap().exited = Some(format!("起動できません: {e}"));
            return state;
        }
    };
    if let Err(e) = kill_with_us(&child) {
        eprintln!("[worker] job object failed: {e}");
    }
    state.lock().unwrap().pid = child.id();

    let stdout = child.stdout.take().unwrap();
    let stderr = child.stderr.take().unwrap();
    let st = state.clone();
    std::thread::Builder::new()
        .name("worker-stderr".into())
        .spawn(move || {
            for line in BufReader::new(stderr).split(b'\n').map_while(Result::ok) {
                let line = String::from_utf8_lossy(&line).trim().to_string();
                if !line.is_empty() {
                    st.lock().unwrap().stderr_tail = line;
                }
            }
        })
        .unwrap();
    let st = state.clone();
    std::thread::Builder::new()
        .name("worker-stdout".into())
        .spawn(move || {
            // split, not lines: one line that is not UTF-8 must not end the reading.
            for line in BufReader::new(stdout).split(b'\n').map_while(Result::ok) {
                // Parse outside the lock; the UI thread only ever takes it briefly.
                let parsed: Option<serde_json::Value> = serde_json::from_slice(&line).ok();
                let mut s = st.lock().unwrap();
                s.lines += 1;
                match parsed {
                    Some(v) => {
                        if let Some(d) = v.get("done").and_then(|x| x.as_u64()) {
                            s.done = d;
                        }
                        if let Some(t) = v.get("total").and_then(|x| x.as_u64()) {
                            s.total = t;
                        }
                        if let Some(m) = v.get("msg").and_then(|x| x.as_str()) {
                            s.message = m.to_string();
                        }
                    }
                    None => s.bad_lines += 1,
                }
            }
            let status = child.wait();
            let mut s = st.lock().unwrap();
            let text = match status {
                Ok(st) => match st.code() {
                    Some(0) => "正常に終わりました".to_string(),
                    Some(c) => format!("異常終了（終了コード {c}）"),
                    None => "異常終了".to_string(),
                },
                Err(e) => format!("待てません: {e}"),
            };
            crate::data::write_result(
                "worker.jsonl",
                &serde_json::json!({
                    "mode": s.mode, "lines": s.lines, "bad_lines": s.bad_lines,
                    "done": s.done, "exit": text, "stderr_tail": s.stderr_tail,
                })
                .to_string(),
            );
            s.exited = Some(text);
        })
        .unwrap();
    state
}

/// Put the child in a Job Object that kills it when our last handle to the job closes,
/// i.e. when this process exits for any reason. The handle is leaked on purpose.
fn kill_with_us(child: &std::process::Child) -> windows::core::Result<()> {
    unsafe {
        let job = CreateJobObjectW(None, None)?;
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const _,
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )?;
        AssignProcessToJobObject(job, HANDLE(child.as_raw_handle()))?;
        Ok(())
    }
}

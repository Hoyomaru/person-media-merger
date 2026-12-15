//! The client against the fake worker (src/bin/fake-worker.rs): a whole run, a flood of lines, a cancel
//! that is answered and one that is not, a crash, and lines off the protocol (M1 plan 1.11).

use std::process::Command;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use pmm_worker_client::{ByeStatus, Level, Options, Outcome, Worker};
use windows::Win32::Foundation::{CloseHandle, WAIT_OBJECT_0};
use windows::Win32::System::Threading::{OpenProcess, PROCESS_SYNCHRONIZE, WaitForSingleObject};

const LIMIT: Option<Duration> = Some(Duration::from_secs(30));

fn fake(args: &[&str]) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_fake-worker"));
    cmd.args(args);
    cmd
}

fn start(args: &[&str]) -> Worker {
    Worker::start(fake(args), Options::default()).expect("start the fake worker")
}

/// Waits until `f` holds, at most 10 s.
fn until(what: &str, mut f: impl FnMut() -> bool) {
    let end = Instant::now() + Duration::from_secs(10);
    while !f() {
        assert!(Instant::now() < end, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// The process `pid` has ended (or is already gone) within 5 s.
fn ended(pid: u32) -> bool {
    // SAFETY: plain Win32 calls; the handle is closed below.
    unsafe {
        let Ok(h) = OpenProcess(PROCESS_SYNCHRONIZE, false, pid) else {
            return true;
        };
        let gone = WaitForSingleObject(h, 5000) == WAIT_OBJECT_0;
        let _ = CloseHandle(h);
        gone
    }
}

#[test]
fn a_whole_run() {
    let tmp = std::env::temp_dir().join(format!("pmm-worker-client-{}", std::process::id()));
    let log = tmp.join("logs").join("worker-test.log");
    let changes = Arc::new(AtomicU64::new(0));
    let c = changes.clone();
    let w = Worker::start(
        fake(&["done"]),
        Options {
            stderr_log: Some(log.clone()),
            on_change: Some(Arc::new(move || {
                c.fetch_add(1, Ordering::Relaxed);
            })),
            ..Options::default()
        },
    )
    .unwrap();
    let exit = w.wait(LIMIT).expect("ended");
    assert_eq!((exit.code, exit.outcome), (Some(0), Outcome::Done));

    let s = w.state();
    assert_eq!(s.hello.as_ref().unwrap().cmd, "scan");
    assert_eq!(s.hello.as_ref().unwrap().pid, s.pid);
    assert_eq!(s.phase.as_ref().unwrap().label, "作業");
    let p = s.progress.as_ref().unwrap();
    assert_eq!((p.done, p.total, p.counts["ok"]), (3, Some(3), 3));
    assert_eq!(s.items.len(), 1);
    assert_eq!(s.items[0].level, Level::Warn);
    assert_eq!(s.items[0].path.as_deref(), Some(r"C:\写真\a.jpg"));
    assert_eq!(s.result.as_ref().unwrap()["new"], 3);
    assert_eq!(s.bye.as_ref().unwrap().status, ByeStatus::Done);
    assert_eq!((s.lines, s.bad_lines), (8, 0));
    assert_eq!(s.stderr_tail, ["fake: started", "fake: done"]);
    assert!(changes.load(Ordering::Relaxed) >= 10);
    assert_eq!(
        std::fs::read_to_string(&log).unwrap(),
        "fake: started\nfake: done\n"
    );
    std::fs::remove_dir_all(&tmp).unwrap();
}

#[test]
fn a_flood_keeps_only_the_latest() {
    let w = start(&["flood", "20000"]);
    let exit = w.wait(LIMIT).expect("ended");
    assert_eq!(exit.outcome, Outcome::Done);
    let s = w.state();
    assert_eq!(s.progress.unwrap().done, 20000);
    assert_eq!((s.lines, s.bad_lines), (20003, 0));
}

#[test]
fn a_cancel_that_is_answered() {
    let w = start(&["wait-cancel"]);
    until("progress", || w.state().progress.is_some());
    w.cancel();
    w.cancel(); // a second press does nothing more
    let exit = w.wait(LIMIT).expect("ended");
    assert_eq!((exit.code, exit.outcome), (Some(3), Outcome::Cancelled));
    let s = w.state();
    assert!(s.cancel_requested);
    assert_eq!(s.bye.unwrap().status, ByeStatus::Cancelled);
}

#[test]
fn a_cancel_that_is_not_answered_ends_the_whole_tree() {
    let w = Worker::start(
        fake(&["ignore-cancel"]),
        Options {
            cancel_grace: Duration::from_millis(500),
            ..Options::default()
        },
    )
    .unwrap();
    until("the grandchild", || {
        w.state()
            .stderr_tail
            .iter()
            .any(|l| l.starts_with("grandchild "))
    });
    let s = w.state();
    let grandchild: u32 = s.stderr_tail[0]
        .strip_prefix("grandchild ")
        .unwrap()
        .parse()
        .unwrap();
    let started = Instant::now();
    w.cancel();
    let exit = w.wait(LIMIT).expect("ended");
    assert_eq!(exit.outcome, Outcome::Killed);
    assert!(started.elapsed() < Duration::from_secs(10));
    assert!(ended(s.pid), "the worker is still running");
    assert!(
        ended(grandchild),
        "what the worker started is still running"
    );
}

#[test]
fn dropping_the_worker_ends_it() {
    let w = start(&["sleep"]);
    let pid = w.state().pid;
    drop(w);
    assert!(ended(pid));
}

#[test]
fn a_crash_without_a_bye() {
    let w = start(&["crash"]);
    let exit = w.wait(LIMIT).expect("ended");
    assert_eq!((exit.code, exit.outcome), (Some(1), Outcome::Crashed));
    let s = w.state();
    assert!(s.bye.is_none());
    assert_eq!(s.progress.unwrap().done, 1);
    assert!(s.stderr_tail.last().unwrap().starts_with("Traceback"));
}

#[test]
fn lines_off_the_protocol_are_counted_and_skipped() {
    let w = start(&["bad"]);
    let exit = w.wait(LIMIT).expect("ended");
    assert_eq!(exit.outcome, Outcome::Done);
    let s = w.state();
    assert_eq!((s.lines, s.bad_lines), (9, 5));
    assert!(s.last_bad.unwrap().contains("extra"));
    assert_eq!(s.progress.unwrap().done, 2);
}

#[test]
fn a_program_that_is_not_there() {
    let cmd = Command::new(r"C:\どこにも無い\pmm-worker.exe");
    assert!(Worker::start(cmd, Options::default()).is_err());
}

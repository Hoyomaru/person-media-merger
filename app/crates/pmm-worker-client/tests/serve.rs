//! The resident `serve` against the fake worker (src/bin/fake-worker.rs): requests get their own replies,
//! errors and the end of the worker reach the caller, and the queue stops it for a GPU job and starts it
//! again for the next search (M4 plan 4.10).

use std::process::Command;
use std::sync::Arc;
use std::time::{Duration, Instant};

use pmm_worker_client::{JobId, Options, Outcome, Queue, ServeError, Server, Slot, Spec, Status};
use serde_json::json;

const FAKE: &str = env!("CARGO_BIN_EXE_fake-worker");
const ANSWER: Duration = Duration::from_secs(20);

fn fake_serve(mode: &str) -> Server {
    let mut cmd = Command::new(FAKE);
    cmd.arg(mode);
    Server::start(
        cmd,
        Options {
            cancel_grace: Duration::from_secs(10),
            ..Options::default()
        },
    )
    .expect("start the fake worker")
}

fn spec(slot: Slot, label: &str, mode: &str) -> Spec {
    let mut s = Spec::new(slot, label, FAKE).args([mode]);
    s.cancel_grace = Duration::from_secs(10);
    s
}

fn pid_of(answer: &serde_json::Map<String, serde_json::Value>) -> u64 {
    answer["pid"].as_u64().expect("the fake tells its pid")
}

fn status(q: &Queue, id: JobId) -> Status {
    q.jobs()
        .into_iter()
        .find(|j| j.id == id)
        .map(|j| j.status)
        .expect("the job is listed")
}

/// Waits until `f` holds, at most 20 s.
fn until(what: &str, mut f: impl FnMut() -> bool) {
    let end = Instant::now() + Duration::from_secs(20);
    while !f() {
        assert!(Instant::now() < end, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[test]
fn each_request_gets_its_own_reply() {
    let s = Arc::new(fake_serve("serve"));
    let a = s
        .request("echo", json!({"path": "C:\\写真\\a.jpg"}), ANSWER)
        .unwrap();
    assert_eq!(a["params"], json!({"path": "C:\\写真\\a.jpg"}));

    // two at once: the slow one is sent first and answered first, and each gets its own
    let slow = {
        let s = s.clone();
        std::thread::spawn(move || s.request("slow", json!({"ms": 300, "n": 1}), ANSWER))
    };
    std::thread::sleep(Duration::from_millis(50));
    let quick = s.request("echo", json!({"n": 2}), ANSWER).unwrap();
    assert_eq!(quick["params"]["n"], 2);
    assert_eq!(slow.join().unwrap().unwrap()["params"]["n"], 1);

    assert_eq!(
        s.request("refuse", json!({}), ANSWER),
        Err(ServeError::Refused("作り物の誤りです".into()))
    );
    // it goes on after an error
    assert!(s.request("echo", json!({}), ANSWER).is_ok());
    assert_eq!(s.worker().state().bad_lines, 0);
    assert_eq!(s.worker().state().replies, 5);
    assert!(s.worker().state().hello.unwrap().ready.unwrap());
}

#[test]
fn a_request_that_gets_no_reply_times_out_and_the_next_one_is_answered() {
    let s = fake_serve("serve");
    let t = Instant::now();
    assert_eq!(
        s.request("mute", json!({}), Duration::from_millis(300)),
        Err(ServeError::Timeout)
    );
    assert!(t.elapsed() >= Duration::from_millis(300));
    assert!(s.request("echo", json!({}), ANSWER).is_ok());
}

#[test]
fn the_end_of_the_worker_answers_the_request_and_the_next_ones() {
    let s = fake_serve("serve");
    assert_eq!(
        s.request("die", json!({}), ANSWER),
        Err(ServeError::Ended("作り物が落ちました".into()))
    );
    assert_eq!(s.worker().exit().unwrap().outcome, Outcome::Crashed);
    assert_eq!(
        s.request("echo", json!({}), ANSWER),
        Err(ServeError::Ended("作り物が落ちました".into()))
    );

    // one that ends before it is asked anything says why
    let failed = fake_serve("serve-fails");
    assert_eq!(
        failed.request("echo", json!({}), ANSWER),
        Err(ServeError::Ended("DB の版が合いません".into()))
    );
    assert_eq!(
        ServeError::Ended("DB の版が合いません".into()).message(),
        "検索のワーカーが終わりました（DB の版が合いません）"
    );
}

#[test]
fn stop_answers_what_was_sent_then_ends() {
    let s = Arc::new(fake_serve("serve"));
    let slow = {
        let s = s.clone();
        std::thread::spawn(move || s.request("slow", json!({"ms": 300}), ANSWER))
    };
    std::thread::sleep(Duration::from_millis(100));
    s.stop();
    assert!(s.is_ending());
    assert!(slow.join().unwrap().is_ok(), "sent before the stop");
    assert!(matches!(
        s.request("echo", json!({}), ANSWER),
        Err(ServeError::Ended(_))
    ));
    let exit = s.worker().wait(Some(ANSWER)).expect("it ends");
    assert_eq!(exit.outcome, Outcome::Done);
    assert_eq!(s.worker().state().result.unwrap()["requests"], 1);
}

#[test]
fn the_queue_keeps_one_server_and_a_gpu_job_stops_it() {
    let q = Queue::default();
    let serve = spec(Slot::Gpu, "検索", "serve");
    let s = q.server(&serve).unwrap();
    let first = pid_of(&s.request("echo", json!({}), ANSWER).unwrap());
    assert!(Arc::ptr_eq(&s, &q.server(&serve).unwrap()), "the same one");
    assert!(q.taken(Slot::Gpu));
    assert!(q.hold(Slot::Gpu).is_none());
    assert!(q.jobs().is_empty(), "not a job");

    // a job of another slot leaves it be
    let thumbs = q.push(spec(Slot::Cpu, "サムネ", "done"));
    until("the thumbs end", || status(&q, thumbs).is_over());
    assert!(!s.is_ending());

    // a GPU job stops it and starts once it has ended
    let job = q.push(spec(Slot::Gpu, "解析", "wait-cancel"));
    until("the job runs", || status(&q, job) == Status::Running);
    assert_eq!(s.worker().exit().unwrap().outcome, Outcome::Done);
    assert!(q.running_server().is_none());
    assert_eq!(
        q.server(&serve).err(),
        Some(ServeError::Busy("解析".into()))
    );

    // the next search after it starts another
    q.cancel(job);
    until("the job ends", || status(&q, job).is_over());
    let again = q.server(&serve).unwrap();
    let second = pid_of(&again.request("echo", json!({}), ANSWER).unwrap());
    assert_ne!(first, second);
}

#[test]
fn no_server_starts_while_the_gpu_slot_is_taken_or_wanted() {
    let q = Queue::default();
    let serve = spec(Slot::Gpu, "検索", "serve");
    let hold = q.hold(Slot::Gpu).unwrap();
    assert_eq!(
        q.server(&serve).err(),
        Some(ServeError::Busy("ほかの作業".into()))
    );
    // a job waiting behind the hold
    let job = q.push(spec(Slot::Gpu, "候補作り", "done"));
    drop(hold);
    let busy = q.server(&serve).err();
    // the job either still waits or already runs; either way it comes first
    assert!(
        busy == Some(ServeError::Busy("候補作り".into())) || status(&q, job).is_over(),
        "{busy:?}"
    );
    until("the job ends", || status(&q, job).is_over());
    assert!(q.server(&serve).is_ok());
}

#[test]
fn a_server_that_ended_on_its_own_is_replaced_by_the_next_search() {
    let q = Queue::default();
    let serve = spec(Slot::Gpu, "検索", "serve");
    let s = q.server(&serve).unwrap();
    assert!(matches!(
        s.request("die", json!({}), ANSWER),
        Err(ServeError::Ended(_))
    ));
    let next = q.server(&serve).unwrap();
    assert!(!Arc::ptr_eq(&s, &next));
    assert!(next.request("echo", json!({}), ANSWER).is_ok());

    let missing = Spec::new(Slot::Gpu, "検索", r"C:\no\such\pmm-worker.exe");
    let q = Queue::default();
    assert!(matches!(
        q.server(&missing).err(),
        Some(ServeError::NotStarted(_))
    ));
    assert!(!q.taken(Slot::Gpu));
}

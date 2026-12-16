//! The queue against the fake worker (src/bin/fake-worker.rs): the second job of a slot waits, jobs of
//! different slots run side by side, cancelling starts the next, and a hold keeps a slot's jobs waiting
//! (M2 plan 2.8).

use std::time::{Duration, Instant};

use pmm_worker_client::{JobId, Outcome, Queue, Slot, Spec, Status};

fn fake(slot: Slot, label: &str, mode: &str) -> Spec {
    Spec::new(slot, label, env!("CARGO_BIN_EXE_fake-worker")).args([mode])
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

fn outcome(s: &Status) -> Option<Outcome> {
    match s {
        Status::Ended(e) => Some(e.outcome),
        _ => None,
    }
}

#[test]
fn the_second_of_a_slot_waits_and_starts_when_the_first_is_cancelled() {
    let q = Queue::default();
    let first = q.push(fake(Slot::Gpu, "解析", "wait-cancel"));
    let second = q.push(fake(Slot::Gpu, "候補作り", "done"));
    until("the first runs", || status(&q, first) == Status::Running);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(status(&q, second), Status::Waiting);
    assert!(q.taken(Slot::Gpu));
    assert_eq!(q.running_in(Slot::Gpu).unwrap().id, first);

    assert!(q.cancel(first));
    until("the second ends", || status(&q, second).is_over());
    assert_eq!(outcome(&status(&q, first)), Some(Outcome::Cancelled));
    assert_eq!(outcome(&status(&q, second)), Some(Outcome::Done));
    assert!(!q.taken(Slot::Gpu));
    // ended jobs are listed newest first
    let ids: Vec<JobId> = q.jobs().iter().map(|j| j.id).collect();
    assert_eq!(ids, [second, first]);
}

#[test]
fn jobs_of_different_slots_run_side_by_side() {
    let q = Queue::default();
    let gpu = q.push(fake(Slot::Gpu, "解析", "wait-cancel"));
    let cpu = q.push(fake(Slot::Cpu, "サムネ", "wait-cancel"));
    let file = q.push(fake(Slot::File, "走査", "wait-cancel"));
    until("all three run", || {
        [gpu, cpu, file]
            .iter()
            .all(|id| status(&q, *id) == Status::Running)
    });
    // their progress reaches the version
    let v = q.version();
    until("progress", || q.version() != v);

    q.cancel_all();
    until("all three end", || {
        [gpu, cpu, file].iter().all(|id| status(&q, *id).is_over())
    });
    for id in [gpu, cpu, file] {
        assert_eq!(outcome(&status(&q, id)), Some(Outcome::Cancelled));
    }
}

#[test]
fn a_waiting_job_can_be_withdrawn_and_cancel_all_withdraws_the_rest() {
    let q = Queue::default();
    let first = q.push(fake(Slot::Gpu, "解析", "wait-cancel"));
    let second = q.push(fake(Slot::Gpu, "推定", "done"));
    let third = q.push(fake(Slot::Gpu, "候補作り", "done"));
    until("the first runs", || status(&q, first) == Status::Running);

    assert!(q.cancel(second));
    assert_eq!(status(&q, second), Status::Withdrawn);
    assert!(!q.cancel(second));

    q.cancel_all();
    until("the first ends", || status(&q, first).is_over());
    assert_eq!(status(&q, third), Status::Withdrawn);
    std::thread::sleep(Duration::from_millis(300));
    assert!(q.jobs().iter().all(|j| j.status.is_over()));
}

#[test]
fn a_hold_keeps_the_slot_and_its_jobs_wait() {
    let q = Queue::default();
    let hold = q.hold(Slot::File).expect("the slot is free");
    assert!(q.hold(Slot::File).is_none());
    // another slot is not held
    drop(q.hold(Slot::Gpu).expect("another slot is free"));

    let scan = q.push(fake(Slot::File, "走査", "wait-cancel"));
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(status(&q, scan), Status::Waiting);

    drop(hold);
    until("the scan runs", || status(&q, scan) == Status::Running);
    // a move cannot start while the scan runs
    assert!(q.hold(Slot::File).is_none());

    q.cancel(scan);
    until("the scan ends", || status(&q, scan).is_over());
    assert!(q.hold(Slot::File).is_some());
}

#[test]
fn a_hold_is_refused_while_a_job_of_the_slot_waits() {
    let q = Queue::default();
    let hold = q.hold(Slot::File).unwrap();
    let scan = q.push(fake(Slot::File, "走査", "done"));
    drop(hold);
    // the waiting scan goes first, whether or not it has started yet
    assert!(q.hold(Slot::File).is_none() || status(&q, scan) != Status::Waiting);
    until("the scan ends", || status(&q, scan).is_over());
}

#[test]
fn raise_changes_the_order_within_a_slot() {
    let q = Queue::default();
    let hold = q.hold(Slot::Gpu).unwrap();
    let a = q.push(fake(Slot::Gpu, "a", "wait-cancel"));
    let other = q.push(fake(Slot::Cpu, "other", "done"));
    let b = q.push(fake(Slot::Gpu, "b", "wait-cancel"));
    assert!(q.raise(b));
    assert!(!q.raise(b), "already the first of its slot");
    assert!(!q.raise(other), "the first of its slot");
    let waiting: Vec<JobId> = q
        .jobs()
        .iter()
        .filter(|j| j.slot == Slot::Gpu && j.status == Status::Waiting)
        .map(|j| j.id)
        .collect();
    assert_eq!(waiting, [b, a]);

    drop(hold);
    until("b runs", || status(&q, b) == Status::Running);
    assert_eq!(status(&q, a), Status::Waiting);
    q.cancel_all();
    until("b ends", || status(&q, b).is_over());
    assert_eq!(status(&q, a), Status::Withdrawn);
}

#[test]
fn a_job_that_cannot_start_lets_the_next_one_start() {
    let q = Queue::default();
    let missing = q.push(Spec::new(Slot::Cpu, "ない", r"C:\no\such\pmm-worker.exe"));
    let next = q.push(fake(Slot::Cpu, "サムネ", "done"));
    until("the next ends", || status(&q, next).is_over());
    assert!(matches!(status(&q, missing), Status::NotStarted(_)));
    assert_eq!(outcome(&status(&q, next)), Some(Outcome::Done));
}

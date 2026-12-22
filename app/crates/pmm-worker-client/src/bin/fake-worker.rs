//! A stand-in for pmm-worker that writes fixed lines, for this crate's tests (M1 plan 1.11). It touches no
//! file and no database.
//!
//!   fake-worker done            a whole run: hello, phase, progress, an item, result, bye; exit 0
//!   fake-worker flood N         N progress lines as fast as it can, then result and bye; exit 0
//!   fake-worker wait-cancel     progress every 20 ms until {"t":"cancel"} on stdin; then bye cancelled, exit 3
//!   fake-worker ignore-cancel   starts `fake-worker sleep` (its pid on stderr as "grandchild <pid>"), then
//!                               sleeps, deaf to stdin
//!   fake-worker crash           hello and some progress, then exit 1 without a bye
//!   fake-worker bad             good lines mixed with lines off the protocol; exit 0
//!   fake-worker sleep           sleeps 60 s
//!   fake-worker serve           hello with ready, then answers the requests on stdin, one at a time:
//!                                 echo   {"params": <its params>, "pid": <its pid>}
//!                                 slow   the same after params.ms milliseconds
//!                                 refuse an error reply "作り物の誤りです"
//!                                 mute   no reply
//!                                 die    an error line, then exit 1 without a bye
//!                                 shutdown, {"t":"cancel"} or the end of stdin: result and bye, exit 0
//!   fake-worker serve-fails     hello, then an error line and bye, exit 5 (the DB's version is wrong)

use std::io::{BufRead, Write};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

const TS: &str = "2026-12-16T10:00:00.000";

fn out(line: &str) {
    let mut o = std::io::stdout().lock();
    let _ = o.write_all(line.replace("TS", TS).as_bytes());
    let _ = o.write_all(b"\n");
    let _ = o.flush();
}

fn hello(cmd: &str) {
    out(&format!(
        r#"{{"v":1,"t":"hello","ts":"TS","cmd":"{cmd}","run_id":7,"worker_version":"0.0.0-fake","schema_version":"1","pid":{}}}"#,
        std::process::id()
    ));
}

fn progress(done: u64, total: u64) {
    out(&format!(
        r#"{{"v":1,"t":"progress","ts":"TS","phase":"work","done":{done},"total":{total},"counts":{{"ok":{done}}}}}"#
    ));
}

fn bye(status: &str) {
    out(&format!(
        r#"{{"v":1,"t":"bye","ts":"TS","status":"{status}","elapsed_s":0.1}}"#
    ));
}

fn reply(id: &serde_json::Value, body: serde_json::Value) {
    let mut line = serde_json::json!({"v": 1, "t": "reply", "ts": TS, "id": id});
    let (serde_json::Value::Object(l), serde_json::Value::Object(b)) = (&mut line, body) else {
        unreachable!("both are objects");
    };
    l.extend(b);
    out(&line.to_string());
}

fn serve() {
    out(&format!(
        r#"{{"v":1,"t":"hello","ts":"TS","cmd":"serve","run_id":null,"worker_version":"0.0.0-fake","schema_version":"1","pid":{},"ready":true}}"#,
        std::process::id()
    ));
    let mut requests = 0;
    for line in std::io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        let Ok(msg) = serde_json::from_str::<serde_json::Value>(&line) else {
            reply(
                &serde_json::Value::Null,
                serde_json::json!({"error": {"message": "読めない要求です"}}),
            );
            continue;
        };
        if msg["t"] == "cancel" {
            break;
        }
        requests += 1;
        let id = &msg["id"];
        let params = msg.get("params").cloned().unwrap_or_default();
        let echo = serde_json::json!({"result": {"params": params, "pid": std::process::id()}});
        match msg["method"].as_str().unwrap_or("") {
            "echo" => reply(id, echo),
            "slow" => {
                std::thread::sleep(Duration::from_millis(params["ms"].as_u64().unwrap_or(0)));
                reply(id, echo);
            }
            "refuse" => reply(
                id,
                serde_json::json!({"error": {"message": "作り物の誤りです"}}),
            ),
            "mute" => {}
            "die" => {
                out(
                    r#"{"v":1,"t":"error","ts":"TS","code":1,"kind":"internal","message":"作り物が落ちました","detail":"fake"}"#,
                );
                std::process::exit(1);
            }
            "shutdown" => {
                reply(id, serde_json::json!({"result": {}}));
                break;
            }
            other => reply(
                id,
                serde_json::json!({"error": {"message": format!("知らない要求です: {other}")}}),
            ),
        }
    }
    out(&format!(
        r#"{{"v":1,"t":"result","ts":"TS","requests":{requests}}}"#
    ));
    bye("done");
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mode = args.first().map(String::as_str).unwrap_or("done");
    match mode {
        "done" => {
            hello("scan");
            eprintln!("fake: started");
            out(r#"{"v":1,"t":"phase","ts":"TS","id":"work","label":"作業","total":3}"#);
            for i in 1..=3 {
                progress(i, 3);
            }
            out(
                r#"{"v":1,"t":"item","ts":"TS","level":"warn","file_id":5,"path":"C:\\写真\\a.jpg","message":"読めません","retry":true}"#,
            );
            out(r#"{"v":1,"t":"result","ts":"TS","new":3,"errors":0}"#);
            bye("done");
            eprintln!("fake: done");
        }
        "flood" => {
            let n: u64 = args.get(1).and_then(|s| s.parse().ok()).unwrap_or(10_000);
            hello("analyze");
            for i in 1..=n {
                progress(i, n);
            }
            out(r#"{"v":1,"t":"result","ts":"TS","done":0}"#);
            bye("done");
        }
        "wait-cancel" => {
            hello("analyze");
            static CANCEL: AtomicBool = AtomicBool::new(false);
            std::thread::spawn(|| {
                for line in std::io::stdin().lock().lines() {
                    let Ok(line) = line else { break };
                    if line.trim() == r#"{"t":"cancel"}"# {
                        CANCEL.store(true, Ordering::Release);
                    }
                }
            });
            for i in 0..1500 {
                if CANCEL.load(Ordering::Acquire) {
                    eprintln!("fake: cancelled");
                    out(r#"{"v":1,"t":"result","ts":"TS","done":0}"#);
                    bye("cancelled");
                    std::process::exit(3);
                }
                progress(i, 1500);
                std::thread::sleep(Duration::from_millis(20));
            }
            std::process::exit(1);
        }
        "ignore-cancel" => {
            hello("analyze");
            let me = std::env::current_exe().expect("current_exe");
            // Never waited for on purpose: the test checks that the Job Object ends it.
            #[expect(clippy::zombie_processes)]
            let grandchild = Command::new(me)
                .arg("sleep")
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .expect("start the grandchild");
            eprintln!("grandchild {}", grandchild.id());
            std::thread::sleep(Duration::from_secs(60));
        }
        "crash" => {
            hello("analyze");
            progress(1, 10);
            eprintln!("Traceback (most recent call last): fake");
            std::process::exit(1);
        }
        "bad" => {
            hello("scan");
            out("this is not JSON");
            {
                let mut o = std::io::stdout().lock();
                let _ = o.write_all(b"\xff\xfe broken bytes\n");
                let _ = o.flush();
            }
            out(r#"{"v":2,"t":"progress","ts":"TS","phase":"work","done":1,"total":2}"#);
            out(r#"{"v":1,"t":"reply","ts":"TS","id":1}"#);
            out(
                r#"{"v":1,"t":"progress","ts":"TS","phase":"work","done":1,"total":2,"extra":true}"#,
            );
            progress(2, 2);
            out(r#"{"v":1,"t":"result","ts":"TS","new":0}"#);
            bye("done");
        }
        "sleep" => std::thread::sleep(Duration::from_secs(60)),
        "serve" => serve(),
        "serve-fails" => {
            hello("serve");
            out(
                r#"{"v":1,"t":"error","ts":"TS","code":5,"kind":"db","message":"DB の版が合いません","detail":"fake"}"#,
            );
            bye("failed");
            std::process::exit(5);
        }
        other => {
            eprintln!("fake-worker: unknown mode {other}");
            std::process::exit(4);
        }
    }
}

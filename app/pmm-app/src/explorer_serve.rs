//! `pmm --explorer-serve`: no window; one reading of the foreground Explorer per stdin line, for
//! app/tools/t6_compare.py (M1 plan 1.12).
//!
//!   "read"        -> {"current": null | {"folder": ..., "selected": [...]}, "us": microseconds}
//!   "nav <path>"  -> {"navigated": bool, "error"?: text}
//!   "quit"        -> ends

use std::io::{BufRead, Write};
use std::time::Instant;

use pmm_shell::{Reading, ShellExplorer};
use serde_json::{Value, json};

fn to_json(r: &Option<Reading>) -> Value {
    match r {
        None => Value::Null,
        Some(r) => json!({"folder": r.folder, "selected": r.selected}),
    }
}

pub fn run() {
    let mut ex = match ShellExplorer::new() {
        Ok(e) => e,
        Err(e) => {
            println!("{}", json!({"error": e.to_string()}));
            return;
        }
    };
    let stdin = std::io::stdin();
    let mut out = std::io::stdout().lock();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let line = line.trim_end();
        let reply = if line == "read" {
            let started = Instant::now();
            let c = ex.current();
            let us = started.elapsed().as_micros() as u64;
            json!({"current": to_json(&c), "us": us})
        } else if let Some(path) = line.strip_prefix("nav ") {
            match ex.navigate(path) {
                Ok(()) => json!({"navigated": true}),
                Err(e) => json!({"navigated": false, "error": e}),
            }
        } else if line == "quit" {
            break;
        } else {
            json!({"error": format!("unknown command: {line}")})
        };
        let _ = writeln!(out, "{reply}");
        let _ = out.flush();
    }
}

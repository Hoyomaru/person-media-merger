//! The pmm executable: opens the two windows, or runs without one (design doc 6.1).
//!
//!   pmm --data-dir DIR [--dry-moves] [--worker EXE] [--window-store FILE]
//!       the app: the main window (and the watch window when asked for), on DIR's pmm.toml and database
//!   pmm
//!       opened by itself (a double click): the app on the `data` folder next to the executable, as an install
//!       has it (design doc 6.6)
//!   pmm --data-dir DIR --run-all [--worker EXE]
//!       no window: 「全部まとめて」 (scan → analysis → roles → persons → candidates → frame grabs), logged to
//!       DIR\logs\run-all.log; exit code 0 done, 1 a step stopped, 2 could not start, 3 the NAS did not
//!       answer, 6 another worker held DIR, 7 nothing can be written (the disk is full)
//!
//! It is a window program, so no console opens with it. A shell therefore does not wait for it: to wait for
//! `--run-all` in PowerShell, use `Start-Process -Wait` (as scripts\nightly_app.ps1 does).

// the tests keep the console: cargo shows their output there
#![cfg_attr(not(test), windows_subsystem = "windows")]

mod app;

use std::path::PathBuf;

/// What is printed goes to the terminal pmm was started from, if there is one. Not for the app itself: closing
/// that terminal would end it, perhaps in the middle of a move.
fn print_to_terminal() {
    use windows::Win32::System::Console::{ATTACH_PARENT_PROCESS, AttachConsole};
    // fails when there is no terminal (the nightly task, a double click): nothing to print to then
    let _ = unsafe { AttachConsole(ATTACH_PARENT_PROCESS) };
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let has = |flag: &str| args.iter().any(|a| a == flag);
    let value = |flag: &str| {
        args.iter()
            .position(|a| a == flag)
            .and_then(|i| args.get(i + 1))
            .map(PathBuf::from)
    };

    if let Some(data_dir) = value("--data-dir").filter(|_| has("--run-all")) {
        print_to_terminal();
        std::process::exit(app::run_all(&data_dir, value("--worker")));
    } else if let Some(data_dir) = value("--data-dir") {
        app::run(app::Options {
            data_dir,
            dry_moves: has("--dry-moves"),
            worker: value("--worker"),
            window_store: value("--window-store"),
        });
    } else if args.is_empty() {
        app::run_beside_exe();
    } else {
        print_to_terminal();
        println!("pmm {}", env!("CARGO_PKG_VERSION"));
    }
}

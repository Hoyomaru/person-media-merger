//! The pmm executable: main, window management and global shortcuts (design doc 6.1).
//!
//!   pmm --data-dir DIR [--dry-moves] [--worker EXE] [--window-store FILE]
//!       the app: the main window (「記録」・「処理」) and the watch window, on DIR's pmm.toml and database
//!   pmm --data-dir DIR --run-all [--worker EXE]
//!       no window: 「全部まとめて」 (scan → analysis → roles → persons → candidates), logged to
//!       DIR\logs\run-all.log; exit code 0 done, 1 a step stopped, 2 could not start, 3 the NAS did not
//!       answer, 6 another worker held DIR, 7 nothing can be written (the disk is full)

mod app;

use std::path::PathBuf;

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
        std::process::exit(app::run_all(&data_dir, value("--worker")));
    } else if let Some(data_dir) = value("--data-dir") {
        app::run(app::Options {
            data_dir,
            dry_moves: has("--dry-moves"),
            worker: value("--worker"),
            window_store: value("--window-store"),
        });
    } else {
        println!("pmm {}", env!("CARGO_PKG_VERSION"));
    }
}

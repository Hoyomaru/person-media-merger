//! The pmm executable: main, window management and global shortcuts (design doc 6.1).
//!
//!   pmm --data-dir DIR [--dry-moves] [--worker EXE] [--window-store FILE]
//!       the app: the main window (「記録」・「処理」) and the watch window, on DIR's pmm.toml and database
//!   pmm --data-dir DIR --run-all [--worker EXE]
//!       no window: 「全部まとめて」 (scan → analysis → roles → persons → candidates), logged to
//!       DIR\logs\run-all.log; exit code 0 done, 1 a step stopped, 6 another worker held DIR, 2 could not start
//!
//! Hidden options for checking the widgets by hand and with the tools in app/tools/ (M1 plan A3 and A7):
//!
//!   pmm --check [--no-mini] [--results DIR] [--window-store FILE]
//!       the check windows (a grid of fake thumbnails that takes drops, a fake tree to rename with F2,
//!       and a small topmost window); results go to DIR (default %TEMP%\pmm-m1\results)
//!   pmm --bench grid [--results DIR]
//!       time the grid at each cell size, write DIR\grid.jsonl, then quit
//!   pmm --make-data
//!       only make the fake data under %TEMP%\pmm-m1
//!   pmm --explorer-serve
//!       no window; read the foreground Explorer once per stdin line (app/tools/t6_compare.py)
//!
//! The hidden options use only made-up data under %TEMP%\pmm-m1.

mod app;
mod bench;
mod check;
mod drop_check;
mod explorer_serve;
mod fake_data;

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
    let results = value("--results").unwrap_or_else(fake_data::default_results_dir);

    if let Some(data_dir) = value("--data-dir").filter(|_| has("--run-all")) {
        std::process::exit(app::run_all(&data_dir, value("--worker")));
    } else if let Some(data_dir) = value("--data-dir") {
        app::run(app::Options {
            data_dir,
            dry_moves: has("--dry-moves"),
            worker: value("--worker"),
            window_store: value("--window-store"),
        });
    } else if has("--explorer-serve") {
        explorer_serve::run();
    } else if has("--make-data") {
        let made = fake_data::ensure_thumbs().and_then(|()| fake_data::ensure_explorer_folders());
        if let Err(e) = made {
            eprintln!("[data] failed: {e}");
            std::process::exit(1);
        }
    } else if has("--check") {
        check::run(check::Options {
            results,
            window_store: value("--window-store")
                .unwrap_or_else(|| fake_data::root_dir().join("window.json")),
            mini: !has("--no-mini"),
        });
    } else if let Some(what) = value("--bench") {
        if what.as_os_str() != "grid" {
            eprintln!("--bench: only `grid` can be measured");
            std::process::exit(2);
        }
        bench::run(results);
    } else {
        println!("pmm {}", env!("CARGO_PKG_VERSION"));
    }
}

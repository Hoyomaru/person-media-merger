//! How the last nightly run went (design doc 6.3): `scripts\nightly_app.ps1` keeps it in
//! `data_dir\logs\nightly.json`, and the app tells of a night that was passed over or stopped.

use std::path::{Path, PathBuf};

use serde::Deserialize;

/// The exit code of `pmm --run-all` when another worker held the data_dir (`headless::RunAll`).
const BUSY: i64 = 6;

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Nightly {
    /// when it ended, or was passed over: local time, `2026-12-23T03:00:05`
    pub at: String,
    /// `ok`, `skipped` or `failed`
    pub status: String,
    pub exit_code: i64,
}

/// From how many hours after the last scan on the app says so: the nightly run did not come (the PC was off, which
/// leaves no trace).
const LATE_HOURS: i64 = 24;

/// 「12-22 03:00」 of a local time.
fn short(at: &str) -> String {
    at.get(5..16).unwrap_or(at).replace('T', " ")
}

/// What to say when the last scan, begun at `at`, was `hours` ago. `None`: it is recent.
pub fn late_line(at: &str, hours: i64) -> Option<String> {
    (hours >= LATE_HOURS).then(|| {
        let days = hours / 24;
        format!(
            "最後の取り込み（{}）から {days} 日以上たっています",
            short(at)
        )
    })
}

pub fn path(data_dir: &Path) -> PathBuf {
    data_dir.join("logs").join("nightly.json")
}

impl Nightly {
    /// `None`: no nightly run yet (or the file cannot be read: it is being written, say).
    pub fn read(data_dir: &Path) -> Option<Nightly> {
        let text = std::fs::read_to_string(path(data_dir)).ok()?;
        serde_json::from_str(&text).ok()
    }

    pub fn went_well(&self) -> bool {
        self.status == "ok"
    }

    /// 「12-23 03:00 の毎晩の取り込みは…」
    pub fn line(&self) -> String {
        let at = short(&self.at);
        let how = match (self.status.as_str(), self.exit_code) {
            ("ok", _) => "終わりました".to_owned(),
            ("skipped", BUSY) => "別の処理が動いていたので、途中でやめました".to_owned(),
            ("skipped", _) => "アプリが開いていたので、飛ばしました".to_owned(),
            (_, code) => format!("止まりました（終了コード {code}。記録は logs\\run-all.log）"),
        };
        format!("{at} の毎晩の取り込みは、{how}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(status: &str, exit_code: i64) -> String {
        let at = "2026-12-23T03:00:05".to_owned();
        let status = status.to_owned();
        Nightly {
            at,
            status,
            exit_code,
        }
        .line()
    }

    #[test]
    fn each_end_in_words() {
        assert_eq!(
            line("ok", 0),
            "12-23 03:00 の毎晩の取り込みは、終わりました"
        );
        assert!(line("skipped", 0).ends_with("アプリが開いていたので、飛ばしました"));
        assert!(line("skipped", 6).contains("別の処理が動いていた"));
        assert!(line("failed", 1).contains("終了コード 1"));
    }

    #[test]
    fn a_scan_a_day_ago_is_late() {
        let at = "2026-12-22T03:00:03.120";
        assert_eq!(late_line(at, 23), None);
        assert_eq!(
            late_line(at, 53).unwrap(),
            "最後の取り込み（12-22 03:00）から 2 日以上たっています"
        );
    }
}

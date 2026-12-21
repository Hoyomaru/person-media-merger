//! The result of `framegrab --measure` (M4 plan 4.2) in words, for the 「処理」 screen: for each threshold of the
//! coarse step, how many of the frame grabs known so far it finds, and how much the fine step would then read. The
//! worker's summary holds numbers only. With the speed of the last `framegrab` that checked some pairs (「少しだけ
//! 流して速さを測る」), each threshold also gets how long the fine step would take.

use serde_json::Value;

use crate::process::about;

/// The last `framegrab --measure` that ended well.
#[derive(Debug, Clone, PartialEq)]
pub struct Measured {
    /// when it ended, to the minute
    pub at: String,
    /// the column heads
    pub head: Vec<String>,
    /// one row per threshold: the threshold, then the columns of `head` after the first
    pub rows: Vec<Vec<String>>,
    /// the row of the threshold set now, if it is one of them
    pub current: Option<usize>,
    pub notes: Vec<String>,
}

/// How fast the fine step went in the last `framegrab` (without `--measure`) that checked a pair.
#[derive(Debug, Clone, PartialEq)]
pub struct Speed {
    /// when it ended, to the minute
    pub at: String,
    pub images: u64,
    pub pairs: u64,
    /// seconds of the fine step
    pub fine_s: f64,
    pub s_per_pair: f64,
    /// seconds before the fine step (reading the features, the coarse step)
    pub before_s: f64,
    pub matched: u64,
    pub not_grab: u64,
    pub errors: u64,
}

impl Speed {
    /// `None` when it checked no pair (nothing to time).
    pub fn from_summary(at: String, s: &Value) -> Option<Speed> {
        let pairs = n(&s["processed_pairs"]);
        let s_per_pair = s["s_per_pair"].as_f64()?;
        if pairs == 0 {
            return None;
        }
        let t = &s["timings"];
        Some(Speed {
            at,
            images: n(&s["processed"]),
            pairs,
            fine_s: s["fine_s"].as_f64().unwrap_or(0.),
            s_per_pair,
            before_s: t["read"].as_f64().unwrap_or(0.) + t["coarse"].as_f64().unwrap_or(0.),
            matched: n(&s["matched"]),
            not_grab: n(&s["not_grab"]),
            errors: n(&s["errors"]),
        })
    }
}

fn minute(at: String) -> String {
    at.chars().take(16).collect::<String>().replace('T', " ")
}

fn summary(run: pmm_db::reads::Run) -> Option<(String, Value)> {
    let s = run
        .summary_json
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())?;
    Some((minute(run.finished_at.unwrap_or(run.started_at)), s))
}

/// Reads it from the database (with the last speed, if any); `None` when no measure has ended well yet.
pub fn last(conn: &rusqlite::Connection) -> rusqlite::Result<Option<Measured>> {
    let Some(run) = pmm_db::reads::last_done_run_with(conn, "framegrab", "measure")? else {
        return Ok(None);
    };
    let speed = pmm_db::reads::last_done_run_without(conn, "framegrab", "measure")?
        .and_then(summary)
        .and_then(|(at, s)| Speed::from_summary(at, &s));
    Ok(summary(run).map(|(at, s)| from_summary(at, &s, speed.as_ref())))
}

fn n(v: &Value) -> u64 {
    v.as_u64().unwrap_or(0)
}

fn nth(v: &Value, i: usize) -> u64 {
    n(&v[i])
}

/// `part` of `all` as a share, with both numbers.
fn share(part: u64, all: u64) -> String {
    if all == 0 {
        return "–".into();
    }
    format!("{:.1}%（{part} / {all}）", part as f64 * 100. / all as f64)
}

pub fn from_summary(at: String, s: &Value, speed: Option<&Speed>) -> Measured {
    let k = n(&s["k"]);
    let wide = n(&s["wide"]);
    let known = &s["known"];
    let todo = &s["to_check"];
    let pairs = n(&known["pairs"]);
    let thresholds: Vec<f64> = s["thresholds"]
        .as_array()
        .map(|a| a.iter().filter_map(Value::as_f64).collect())
        .unwrap_or_default();
    let current = s["current"].as_f64();
    let mut head = vec![
        "しきい値".to_owned(),
        format!("見つかる（上位 {k}）"),
        format!("見つかる（上位 {wide}）"),
        "候補のある画像".to_owned(),
        "精査する組".to_owned(),
    ];
    if speed.is_some() {
        head.push("精査の見込み時間".to_owned());
    }
    let rows = thresholds
        .iter()
        .enumerate()
        .map(|(i, t)| {
            let to_check = nth(&todo["pairs"], i);
            let mut row = vec![
                format!("{t:.2}"),
                share(nth(&known["found"], i), pairs),
                share(nth(&known["found_wide"], i), pairs),
                format!("{} 件", nth(&todo["with_candidates"], i)),
                format!("{to_check} 組"),
            ];
            if let Some(sp) = speed {
                row.push(about(to_check as f64 * sp.s_per_pair));
            }
            row
        })
        .collect();
    let current_row = current.and_then(|c| thresholds.iter().position(|t| (t - c).abs() < 1e-9));

    let mut notes = Vec::new();
    if pairs == 0 {
        notes.push(format!(
            "見つかっている切り抜きで比べられるものがありませんでした（特徴がそろわず外した {} 組）",
            n(&known["excluded"])
        ));
    } else {
        notes.push(format!(
            "見つかっている切り抜き {pairs} 組の画像ごとに、DINOv3 で一番近い動画のコマを探し直しました。その動画（同じ中身の動画を含む）が上位に入り、しきい値以上なら「見つかる」です。特徴がそろわず外した {} 組",
            n(&known["excluded"])
        ));
        let lowest = |key: &str| match known["lowest"][key].as_f64() {
            Some(t) => format!("{t:.2}"),
            None => "なし（上位に入らないものが多い）".into(),
        };
        notes.push(format!(
            "99% が見つかる一番高いしきい値: {}。95% なら {}",
            lowest("0.99"),
            lowest("0.95")
        ));
    }
    notes.push(format!(
        "まだ調べていない画像 {} 件（動画 {} 本と比べる）。精査は、候補の組ごとに NAS から画像と動画を読みます",
        n(&todo["images"]),
        n(&todo["videos"])
    ));
    notes.push(match speed {
        Some(sp) => format!(
            "精査の速さ: 1 組 {:.2} 秒（{} に {} 枚・{} 組を {} で精査。似ている順の先頭なので目安です）。見つかった {} 枚（うち切り抜きでない {} 枚）、読めなかった {} 枚。精査の前の絞り込みに毎回 {} かかります",
            sp.s_per_pair,
            sp.at,
            sp.images,
            sp.pairs,
            about(sp.fine_s),
            sp.matched,
            sp.not_grab,
            sp.errors,
            about(sp.before_s)
        ),
        None => "精査の見込み時間は、「少しだけ流して速さを測る」で出します".to_owned(),
    });
    if let Some(c) = current {
        notes.push(format!(
            "今の設定: coarse_min_sim = {c:.2}、上位 {k}（pmm.toml の [framegrab] で変えられます）"
        ));
    }
    Measured {
        at,
        head,
        rows,
        current: current_row,
        notes,
    }
}

#[cfg(test)]
mod tests {
    use super::{Speed, from_summary};
    use serde_json::json;

    fn summary() -> serde_json::Value {
        json!({
            "k": 5, "wide": 20, "current": 0.5,
            "thresholds": [0.3, 0.5, 0.9],
            "known": {
                "pairs": 200, "excluded": 3,
                "found": [199, 190, 20], "found_wide": [200, 195, 20],
                "lowest": {"0.99": 0.47, "0.95": null},
            },
            "to_check": {"images": 5000, "videos": 800, "with_candidates": [900, 300, 2], "pairs": [4000, 700, 2]},
        })
    }

    fn speed() -> Speed {
        let s = json!({
            "processed": 200, "processed_pairs": 1000, "fine_s": 1800.0, "s_per_pair": 1.8,
            "matched": 150, "not_grab": 4, "errors": 2,
            "timings": {"read": 30.0, "coarse": 270.0, "fine": 1800.0},
        });
        Speed::from_summary("2026-12-21 12:00".into(), &s).unwrap()
    }

    #[test]
    fn the_speed_gives_each_threshold_its_time() {
        let m = from_summary("2026-12-21 10:00".into(), &summary(), Some(&speed()));
        assert_eq!(m.head[5], "精査の見込み時間");
        // 4000, 700 and 2 pairs at 1.8 s each
        let times: Vec<_> = m.rows.iter().map(|r| r[5].as_str()).collect();
        assert_eq!(times, ["約 2.0 時間", "約 21 分", "1 分以内"]);
        assert_eq!(
            m.notes[3],
            "精査の速さ: 1 組 1.80 秒（2026-12-21 12:00 に 200 枚・1000 組を 約 30 分 で精査。似ている順の先頭なので目安です）。見つかった 150 枚（うち切り抜きでない 4 枚）、読めなかった 2 枚。精査の前の絞り込みに毎回 約 5 分 かかります"
        );
    }

    #[test]
    fn no_speed_without_a_pair() {
        let s = json!({"processed": 0, "processed_pairs": 0, "s_per_pair": null});
        assert_eq!(Speed::from_summary(String::new(), &s), None);
    }

    #[test]
    fn one_row_per_threshold() {
        let m = from_summary("2026-12-21 10:00".into(), &summary(), None);
        assert_eq!(m.head[1], "見つかる（上位 5）");
        assert_eq!(m.head[2], "見つかる（上位 20）");
        assert_eq!(
            m.rows[0],
            [
                "0.30",
                "99.5%（199 / 200）",
                "100.0%（200 / 200）",
                "900 件",
                "4000 組"
            ]
        );
        assert_eq!(m.rows[2][0], "0.90");
        assert_eq!(m.current, Some(1));
        assert!(m.notes[0].contains("200 組") && m.notes[0].contains("外した 3 組"));
        assert_eq!(
            m.notes[1],
            "99% が見つかる一番高いしきい値: 0.47。95% なら なし（上位に入らないものが多い）"
        );
        assert!(m.notes[2].starts_with("まだ調べていない画像 5000 件（動画 800 本と比べる）"));
        assert_eq!(m.head.len(), 5, "no time without a speed");
        assert_eq!(
            m.notes[3],
            "精査の見込み時間は、「少しだけ流して速さを測る」で出します"
        );
        assert!(m.notes[4].contains("coarse_min_sim = 0.50、上位 5"));
    }

    #[test]
    fn nothing_known() {
        let s = json!({
            "k": 5, "wide": 20, "current": 0.42, "thresholds": [0.3],
            "known": {"pairs": 0, "excluded": 4, "found": [0], "found_wide": [0], "lowest": {"0.99": null, "0.95": null}},
            "to_check": {"images": 0, "videos": 0, "with_candidates": [0], "pairs": [0]},
        });
        let m = from_summary(String::new(), &s, None);
        assert_eq!(m.rows[0][1], "–");
        assert_eq!(m.current, None, "0.42 is not one of the rows");
        assert!(m.notes[0].contains("外した 4 組"), "{:?}", m.notes);
        assert_eq!(m.notes.len(), 4);
    }
}

//! The result of `framegrab --measure` (M4 plan 4.2) in words, for the 「処理」 screen: for each threshold of the
//! coarse step, how many of the frame grabs known so far it finds, and how much the fine step would then read. The
//! worker's summary holds numbers only.

use serde_json::Value;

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

/// Reads it from the database; `None` when none has ended well yet.
pub fn last(conn: &rusqlite::Connection) -> rusqlite::Result<Option<Measured>> {
    let Some(run) = pmm_db::reads::last_done_run_with(conn, "framegrab", "measure")? else {
        return Ok(None);
    };
    let summary = run
        .summary_json
        .and_then(|s| serde_json::from_str::<Value>(&s).ok());
    let at = run.finished_at.unwrap_or(run.started_at);
    Ok(summary.map(|s| {
        let at = at.chars().take(16).collect::<String>().replace('T', " ");
        from_summary(at, &s)
    }))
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

pub fn from_summary(at: String, s: &Value) -> Measured {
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
    let head = vec![
        "しきい値".to_owned(),
        format!("見つかる（上位 {k}）"),
        format!("見つかる（上位 {wide}）"),
        "候補のある画像".to_owned(),
        "精査する組".to_owned(),
    ];
    let rows = thresholds
        .iter()
        .enumerate()
        .map(|(i, t)| {
            vec![
                format!("{t:.2}"),
                share(nth(&known["found"], i), pairs),
                share(nth(&known["found_wide"], i), pairs),
                format!("{} 件", nth(&todo["with_candidates"], i)),
                format!("{} 組", nth(&todo["pairs"], i)),
            ]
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
        "まだ調べていない画像 {} 件（動画 {} 本と比べる）。精査は、候補の組ごとに NAS から画像と動画を読みます。見込み時間は、切り抜き探しを作ったあと少しだけ流して出します",
        n(&todo["images"]),
        n(&todo["videos"])
    ));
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
    use super::from_summary;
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

    #[test]
    fn one_row_per_threshold() {
        let m = from_summary("2026-12-21 10:00".into(), &summary());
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
        assert!(m.notes[3].contains("coarse_min_sim = 0.50、上位 5"));
    }

    #[test]
    fn nothing_known() {
        let s = json!({
            "k": 5, "wide": 20, "current": 0.42, "thresholds": [0.3],
            "known": {"pairs": 0, "excluded": 4, "found": [0], "found_wide": [0], "lowest": {"0.99": null, "0.95": null}},
            "to_check": {"images": 0, "videos": 0, "with_candidates": [0], "pairs": [0]},
        });
        let m = from_summary(String::new(), &s);
        assert_eq!(m.rows[0][1], "–");
        assert_eq!(m.current, None, "0.42 is not one of the rows");
        assert!(m.notes[0].contains("外した 4 組"), "{:?}", m.notes);
        assert_eq!(m.notes.len(), 3);
    }
}

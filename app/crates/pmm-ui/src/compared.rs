//! The result of `compare-models` (models plan 3.20) in words, for the 「処理」 screen: the old and the new face
//! model side by side, and what the scene model is good for. The worker's summary holds numbers only.

use serde_json::Value;

/// The last `compare-models` that ended well.
#[derive(Debug, Clone, PartialEq)]
pub struct Compared {
    /// when it ended, to the minute
    pub at: String,
    /// what is counted, the model used now, the new one
    pub rows: Vec<[String; 3]>,
    pub notes: Vec<String>,
}

/// Reads it from the database; `None` when none has ended well yet.
pub fn last(conn: &rusqlite::Connection) -> rusqlite::Result<Option<Compared>> {
    let Some(run) = pmm_db::reads::last_done_run(conn, "compare-models")? else {
        return Ok(None);
    };
    let summary = run
        .summary_json
        .and_then(|s| serde_json::from_str::<Value>(&s).ok());
    let at = run.finished_at.unwrap_or(run.started_at);
    Ok(summary.map(|s| Compared {
        at: at.chars().take(16).collect::<String>().replace('T', " "),
        rows: rows(&s),
        notes: notes(&s),
    }))
}

fn n(v: &Value) -> u64 {
    v.as_u64().unwrap_or(0)
}

/// `right` of `all` as a share, with both numbers.
fn share(right: &Value, all: &Value) -> String {
    let (right, all) = (n(right), n(all));
    if all == 0 {
        return "–".into();
    }
    format!(
        "{:.1}%（{right} / {all}）",
        right as f64 * 100. / all as f64
    )
}

fn rows(s: &Value) -> Vec<[String; 3]> {
    if n(&s["files"]) == 0 {
        return Vec::new();
    }
    let row =
        |label: String, cell: &dyn Fn(&Value) -> String| [label, cell(&s["old"]), cell(&s["new"])];
    let level = |key: &str, name: &str| {
        format!(
            "「{name}」（{:.2}）以上",
            s[key].as_f64().unwrap_or_default()
        )
    };
    let (mid, high) = (level("mid", "中"), level("high", "高"));
    let over = |key: &'static str| move |m: &Value| share(&m[key]["right"], &m[key]["files"]);
    let to_sort = |key: &'static str| move |m: &Value| format!("{} 件", n(&m["to_sort"][key]));
    vec![
        row("人物を当て直した正解率".into(), &|m| {
            share(&m["right"], &s["files"])
        }),
        row(format!("{mid}のうち正しかった割合"), &over("over_mid")),
        row(format!("{high}のうち正しかった割合"), &over("over_high")),
        row(
            format!("振り分け待ちで、候補が{mid}のファイル"),
            &to_sort("mid"),
        ),
        row(
            format!("振り分け待ちで、候補が{high}のファイル"),
            &to_sort("high"),
        ),
        row("統合候補".into(), &|m| {
            let p = &m["pairs"];
            format!("{} 組（うち「普通」{}）", n(&p["pairs"]), n(&p["propose"]))
        }),
        row("混入候補".into(), &|m| {
            let o = &m["outliers"];
            format!(
                "{} 件（うち別の人物に似ている {}）",
                n(&o["files"]),
                n(&o["other_person"])
            )
        }),
    ]
}

fn notes(s: &Value) -> Vec<String> {
    let mut out = Vec::new();
    if n(&s["files"]) == 0 {
        out.push(format!(
            "顔を比べられるファイルがありませんでした（新しい特徴がそろわず外した {} 件）。先に上の読み直しを流してください",
            n(&s["excluded"])
        ));
    } else {
        out.push(format!(
            "人物のフォルダのファイルを 1 つずつ伏せて、残りの顔だけで誰かを当て直しました。新旧の特徴がそろわず両方から外した {} 件・同じ人物のほかのファイルがないなどで当て直せない {} 件",
            n(&s["excluded"]),
            n(&s["not_asked"])
        ));
        let c = &s["changed"];
        out.push(format!(
            "新旧で答えが変わった {} 件: 新しいほうが正しい {}・今のほうが正しい {}・どちらも違う {}",
            n(&c["files"]),
            n(&c["new_right"]),
            n(&c["old_right"]),
            n(&c["neither"])
        ));
    }
    for (key, name) in [
        ("faceless", "顔のないファイル"),
        ("all", "すべてのファイル"),
    ] {
        let v = &s["scene"][key];
        if n(&v["files"]) == 0 {
            continue;
        }
        let limit = match v["min"].as_f64() {
            Some(low) => format!(
                "似ている度合い {low:.3} 以上なら 8 割が正しい（{} 件）",
                n(&v["over"]["files"])
            ),
            None => "どこで区切っても、正しいのは 8 割に届かない".into(),
        };
        out.push(format!(
            "場面（SigLIP2）で当て直した正解率、{name}: {}。{limit}",
            share(&v["right"], &v["files"])
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{notes, rows};
    use serde_json::json;

    fn summary() -> serde_json::Value {
        let model = |right: u64| {
            json!({
                "right": right,
                "over_mid": {"files": 800, "right": 780}, "over_high": {"files": 0, "right": 0},
                "to_sort": {"mid": 30, "high": 12},
                "pairs": {"pairs": 5, "propose": 2},
                "outliers": {"files": 9, "other_person": 4, "minority": 5},
            })
        };
        json!({
            "files": 1000, "excluded": 7, "not_asked": 3, "mid": 0.6, "high": 0.7,
            "old": model(900), "new": model(955),
            "changed": {"files": 60, "old_right": 1, "new_right": 56, "neither": 3},
            "scene": {
                "all": {"files": 1100, "right": 700, "min": 0.8123, "over": {"files": 500, "right": 400}},
                "faceless": {"files": 100, "right": 30, "min": null, "over": null},
            },
        })
    }

    #[test]
    fn the_two_models_side_by_side() {
        let got = rows(&summary());
        assert_eq!(
            got[0],
            [
                "人物を当て直した正解率",
                "90.0%（900 / 1000）",
                "95.5%（955 / 1000）"
            ]
        );
        assert_eq!(got[1][0], "「中」（0.60）以上のうち正しかった割合");
        assert_eq!(got[1][1], "97.5%（780 / 800）");
        assert_eq!(got[2][2], "–", "no answer that alike");
        assert_eq!(got[4][1], "12 件");
        assert_eq!(got[5][1], "5 組（うち「普通」2）");
        assert_eq!(got[6][2], "9 件（うち別の人物に似ている 4）");
        let notes = notes(&summary());
        assert!(
            notes[1].contains("60 件: 新しいほうが正しい 56・今のほうが正しい 1・どちらも違う 3")
        );
        assert!(notes[2].contains("顔のないファイル: 30.0%") && notes[2].contains("届かない"));
        assert!(notes[3].ends_with("似ている度合い 0.812 以上なら 8 割が正しい（500 件）"));
    }

    #[test]
    fn nothing_to_compare() {
        let s = json!({"files": 0, "excluded": 12, "scene": {"all": {"files": 0}}});
        assert!(rows(&s).is_empty());
        let notes = notes(&s);
        assert!(notes.len() == 1 && notes[0].contains("12 件"), "{notes:?}");
    }
}

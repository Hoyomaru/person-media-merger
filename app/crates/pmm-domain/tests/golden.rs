//! `judge` gives the old pmm's answers: tests/golden/judge.json, written by scripts/export_golden.py from the
//! old pmm's code (design doc 6.2). Persons there are the old (root, folder) pairs.

use std::collections::HashMap;
use std::path::Path;

use pmm_core::config::LookupSettings;
use pmm_domain::lookup::{FaceRow, judge};
use serde_json::{Value, json};

type Person = (String, String);

fn person(v: &Value) -> Person {
    (
        v[0].as_str().unwrap().to_owned(),
        v[1].as_str().unwrap().to_owned(),
    )
}

fn file_id(key: &str) -> i64 {
    key.parse().unwrap()
}

#[test]
fn judge_matches() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../tests/golden/judge.json");
    let file: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let lk = &file["lookup"];
    let lookup = LookupSettings {
        high: lk["high"].as_f64().unwrap(),
        mid: lk["mid"].as_f64().unwrap(),
        folder_share: lk["folder_share"].as_f64().unwrap(),
        scene_min: 1.0, // newer than the golden file, and judge does not read it
    };
    let cases = file["cases"].as_array().unwrap();
    assert!(cases.len() >= 20);
    for c in cases {
        let files: Vec<i64> = c["files"]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f.as_i64().unwrap())
            .collect();
        let rows: HashMap<i64, FaceRow<Person>> = c["rows"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(f, r)| {
                (
                    file_id(f),
                    FaceRow {
                        person: person(&r[0]),
                        score: r[1].as_f64().unwrap(),
                        pre_face: r[2].as_i64(),
                        ref_face: r[3].as_i64(),
                    },
                )
            })
            .collect();
        let same: HashMap<i64, Vec<Person>> = c["same"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(f, ps)| {
                (
                    file_id(f),
                    ps.as_array().unwrap().iter().map(person).collect(),
                )
            })
            .collect();
        let got = judge(&files, &rows, &same, &lookup);
        let cands: Vec<Value> = got
            .cands
            .iter()
            .map(|x| {
                json!({
                    "person": [x.person.0, x.person.1],
                    // the old pmm's name of a person it has no row for: the folder's last part
                    "name": x.person.1.rsplit('\\').next().unwrap(),
                    "level": x.level.label(),
                    "n_files": x.n_files,
                    "n_same": x.n_same,
                    "pre_face": x.pre_face,
                    "ref_face": x.ref_face,
                })
            })
            .collect();
        let got = json!({ "cands": cands, "has_candidate": got.has_candidate });
        assert_eq!(got, c["out"], "{}", c["title"]);
    }
}

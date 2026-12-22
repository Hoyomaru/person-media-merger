//! pmm-core gives the old pmm's answers: tests/golden/{name_key,numbering,path_root}.json, fixed
//! as the old pmm's code gave them (the tag v25-final; design doc 6.2).

use std::collections::HashSet;
use std::path::Path;

use pmm_core::naming::{MAX_NAME_BYTES, name_key, pick_free_name};
use pmm_core::paths::split;
use serde_json::Value;

fn golden(name: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/golden")
        .join(name);
    serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap()
}

fn cases(file: &Value) -> &Vec<Value> {
    let cases = file["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    cases
}

fn text(v: &Value) -> &str {
    v.as_str().unwrap()
}

#[test]
fn name_key_matches() {
    let file = golden("name_key.json");
    for c in cases(&file) {
        assert_eq!(name_key(text(&c["in"])), text(&c["out"]), "{:?}", c["in"]);
    }
}

#[test]
fn numbering_matches() {
    let file = golden("numbering.json");
    assert_eq!(file["max_name_bytes"], MAX_NAME_BYTES);
    for c in cases(&file) {
        let taken: HashSet<String> = c["taken"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| name_key(text(t)))
            .collect();
        let limit = c["limit"].as_u64().unwrap() as usize;
        let got = pick_free_name(text(&c["name"]), limit, |cand| {
            (!taken.contains(&name_key(&cand))).then_some(cand)
        });
        assert_eq!(got.as_deref(), c["out"].as_str(), "{:?}", c["name"]);
    }
}

#[test]
fn path_root_matches() {
    let file = golden("path_root.json");
    let roots: Vec<(String, String)> = file["roots"]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| (text(&r["name"]).to_owned(), text(&r["path"]).to_owned()))
        .collect();
    for c in cases(&file) {
        let got = split(roots.iter().map(|(n, p)| (n, p)), text(&c["path"]));
        let want = c["out"]
            .as_array()
            .map(|o| (text(&o[0]).to_owned(), text(&o[1]).to_owned()));
        assert_eq!(got, want, "{:?}", c["path"]);
    }
}

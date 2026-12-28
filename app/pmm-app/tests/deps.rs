//! Keeps the workspace's dependency direction (app/Cargo.toml, design doc 6.1):
//!
//!   pmm-app -> pmm-ui -> pmm-domain -> {pmm-db, pmm-fs, pmm-media, pmm-shell, pmm-worker-client} -> pmm-core
//!
//! and keeps GPUI out of every crate but pmm-ui and pmm-app.

use std::collections::BTreeSet;
use std::path::Path;
use std::process::Command;

use serde_json::Value;

/// The level of each workspace crate; a crate may only depend on crates of a lower level.
fn level(name: &str) -> Option<u8> {
    Some(match name {
        "pmm-core" => 0,
        "pmm-db" | "pmm-fs" | "pmm-media" | "pmm-shell" | "pmm-worker-client" => 1,
        "pmm-domain" => 2,
        "pmm-ui" => 3,
        "pmm-app" => 4,
        _ => return None,
    })
}

const MAY_USE_GPUI: [&str; 2] = ["pmm-ui", "pmm-app"];

fn is_gpui(name: &str) -> bool {
    name == "gpui" || name.starts_with("gpui_") || name.starts_with("gpui-")
}

fn workspace_packages() -> Vec<Value> {
    let cargo = std::env::var("CARGO").unwrap_or_else(|_| "cargo".into());
    let manifest = Path::new(env!("CARGO_MANIFEST_DIR")).join("../Cargo.toml");
    let out = Command::new(cargo)
        .args([
            "metadata",
            "--format-version",
            "1",
            "--no-deps",
            "--offline",
            "--manifest-path",
        ])
        .arg(&manifest)
        .output()
        .expect("run cargo metadata");
    assert!(
        out.status.success(),
        "cargo metadata failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    let meta: Value = serde_json::from_slice(&out.stdout).expect("cargo metadata JSON");
    meta["packages"].as_array().expect("packages").clone()
}

/// (package, dependency) pairs over every dependency kind (normal, dev and build).
fn edges(packages: &[Value]) -> Vec<(String, String)> {
    let mut edges = Vec::new();
    for p in packages {
        let name = p["name"].as_str().unwrap().to_owned();
        for d in p["dependencies"].as_array().unwrap() {
            edges.push((name.clone(), d["name"].as_str().unwrap().to_owned()));
        }
    }
    edges
}

#[test]
fn every_workspace_crate_has_a_level() {
    let unknown: Vec<String> = workspace_packages()
        .iter()
        .map(|p| p["name"].as_str().unwrap().to_owned())
        .filter(|n| level(n).is_none())
        .collect();
    assert!(
        unknown.is_empty(),
        "give these crates a level in tests/deps.rs and app/Cargo.toml: {unknown:?}"
    );
}

#[test]
fn crates_only_depend_downwards() {
    let bad: BTreeSet<String> = edges(&workspace_packages())
        .into_iter()
        .filter_map(|(from, to)| {
            let (lf, lt) = (level(&from)?, level(&to)?);
            (lt >= lf).then(|| format!("{from} -> {to}"))
        })
        .collect();
    assert!(
        bad.is_empty(),
        "dependencies against the direction: {bad:?}"
    );
}

#[test]
fn only_ui_and_app_use_gpui() {
    let bad: BTreeSet<String> = edges(&workspace_packages())
        .into_iter()
        .filter(|(from, to)| is_gpui(to) && !MAY_USE_GPUI.contains(&from.as_str()))
        .map(|(from, to)| format!("{from} -> {to}"))
        .collect();
    assert!(bad.is_empty(), "GPUI outside pmm-ui / pmm-app: {bad:?}");
}

/// The features `package` names for `windows` (those of [workspace.dependencies] among them).
fn windows_features(package: &Value) -> BTreeSet<String> {
    let deps = package["dependencies"].as_array().unwrap();
    deps.iter()
        .filter(|d| d["name"] == "windows")
        .flat_map(|d| d["features"].as_array().unwrap())
        .map(|f| f.as_str().unwrap().to_owned())
        .collect()
}

/// `cargo test -p pmm-ui` and `cargo test --workspace` use the same build of `windows`, and so of GPUI: a feature only
/// pmm-app names would have them all compiled twice (about 5 minutes on every core).
#[test]
fn pmm_app_adds_no_windows_feature_of_its_own() {
    let packages = workspace_packages();
    let (app, others): (Vec<&Value>, Vec<&Value>) =
        packages.iter().partition(|p| p["name"] == "pmm-app");
    let known: BTreeSet<String> = others.into_iter().flat_map(windows_features).collect();
    let own: Vec<String> = windows_features(app[0])
        .difference(&known)
        .cloned()
        .collect();
    assert!(
        own.is_empty(),
        "name these at `windows` in app/Cargo.toml: {own:?}"
    );
}

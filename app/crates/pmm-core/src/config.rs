//! The settings in pmm.toml (design doc 3). This type is the settings' master: the worker reads only the keys
//! it uses.
//!
//! Defaults live in one place, schema/config_defaults.toml, built in here: a key missing from pmm.toml takes its
//! value from there, and a key the defaults do not have is refused (a typo would otherwise be dropped silently).
//! Every field is required when deserializing, so the tests catch a field without a default as well.
//!
//! [`draft_from_old`] makes a first pmm.toml from the old pmm's config.toml for the owner to check.

use std::fmt;

use serde::{Deserialize, Serialize};
use toml::{Table, Value};

use crate::naming::name_key;
use crate::paths::{normpath, path_key};

/// schema/config_defaults.toml as it was built in.
pub const DEFAULTS_TOML: &str = include_str!("../../../../schema/config_defaults.toml");

/// The keys at the top of pmm.toml besides the sections of the defaults.
const TOP_KEYS: [&str; 2] = ["data_dir", "roots"];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RootKind {
    /// people's folders, one folder per person (design doc 2.4)
    Person,
    /// files still to sort ("Pre")
    Unsorted,
    /// a genre's own folders
    Genre,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Root {
    pub name: String,
    pub path: String,
    pub kind: RootKind,
    /// where this root's retreat folders go when `[move] retreat_dir` is empty; empty: `path`
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub retreat_base: String,
}

impl Root {
    /// `retreat_base`, or the root's own path when it is empty.
    pub fn retreat_base(&self) -> &str {
        if self.retreat_base.is_empty() {
            &self.path
        } else {
            &self.retreat_base
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MoveSettings {
    /// one folder for every root's retreats; empty: each root's `retreat_base`
    pub retreat_dir: String,
    pub retreat_framegrab_dirname: String,
    pub retreat_junk_dirname: String,
    /// files that do not keep an emptied folder from being cleaned up (any case)
    pub junk_names: Vec<String>,
    /// the folder right under the unsorted root that files taken out of a person go to when it is not known
    /// whose they are (M3 plan section 3); they are sorted again from there
    pub takeout_dir: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AnalysisSettings {
    pub frame_interval_s: f64,
    pub max_frames_per_video: i64,
    pub video_fp_points: Vec<f64>,
    pub video_fp_chunk_bytes: i64,
    pub io_threads: i64,
    pub decode_workers: i64,
    pub gpu_threads: i64,
    pub use_fp16: bool,
    /// the face and scene models (design doc 12, Q12); empty: `<data_dir>\models`
    pub models_dir: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScanSettings {
    /// folder names never walked into (the retreat folders of `[move]` are never walked into either)
    pub exclude_dirnames: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MediaSettings {
    pub image_exts: Vec<String>,
    pub video_exts: Vec<String>,
    pub sidecar_exts: Vec<String>,
}

/// The floor a face has to pass to be compared at all (the old pmm's `[people]` floor).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FacesSettings {
    pub min_det_score: f64,
    pub min_face_px: i64,
    pub max_abs_yaw: f64,
    pub min_blur: f64,
}

/// How faces are grouped and what a folder's groups say about it (`folder-stats`, design doc 4.3).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PeopleSettings {
    /// faces this alike or more (cosine, average linkage) are one group
    pub cluster_sim: f64,
    /// a group holding this share of a folder's faced files counts as one of its people
    pub multi_share: f64,
    /// a folder whose largest group holds this share is one person's
    pub cluster_majority: f64,
    /// fewer faced files than this: the faces say too little about the folder
    pub min_faced_files: i64,
    /// each person's representative faces (`person_reps`), compared with other people's
    pub reps_per_person: i64,
    /// neighbours looked at for each representative face when gathering merge candidates
    pub knn_k: i64,
    /// at most this many merge candidates per person
    pub partners_per_person: i64,
    /// this alike or more: a merge candidate 「普通」
    pub propose_threshold: f64,
    /// this alike or more: 「要注意」; below, not shown (at most `propose_threshold`)
    pub review_threshold: f64,
}

/// How alike a file to sort is to a person (the old pmm's `[lookup]`; `pmm-domain::lookup::judge`).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LookupSettings {
    /// this alike or more: 「高」
    pub high: f64,
    /// this alike or more: 「中」; below, the person is not a candidate
    pub mid: f64,
    /// a folder has a candidate when its top person holds this share of its files with a face or a same file
    pub folder_share: f64,
    /// a file without a face to compare: a person whose pictures are this alike or more is shown as 「場面」
    /// (read by the worker)
    pub scene_min: f64,
}

/// How an image that is a frame of a video is found (`framegrab`, read by the worker): the nearest video frames
/// (DINOv3), then each checked by its geometry.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FramegrabSettings {
    /// nearest video frames kept for each image
    pub coarse_top_k: i64,
    /// at least this alike (cosine) to be checked
    pub coarse_min_sim: f64,
    /// matched points the similarity transform must agree with
    pub fine_min_inliers: i64,
    /// the image and the transformed frame must be this alike (normalized cross-correlation)
    pub fine_min_ncc: f64,
    /// the image this many times larger than the frame or more: 「切り抜きではなさそう」
    pub not_grab_scale: f64,
    /// the nearest frames on the GPU (the CPU when it cannot be used)
    pub gpu_search: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    /// where pmm.sqlite is (pmm.toml sits in it; written for the owner to see, not needed to find it)
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub data_dir: Option<String>,
    pub roots: Vec<Root>,
    #[serde(rename = "move")]
    pub move_: MoveSettings,
    pub analysis: AnalysisSettings,
    pub scan: ScanSettings,
    pub media: MediaSettings,
    pub faces: FacesSettings,
    pub people: PeopleSettings,
    pub lookup: LookupSettings,
    pub framegrab: FramegrabSettings,
}

/// Why pmm.toml could not be used. `Display` is the message shown on screen (Japanese).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfigError {
    /// Not TOML at all.
    Syntax(String),
    /// A key the settings do not have (`section.key`, or a top-level name).
    Unknown(Vec<String>),
    /// A value of the wrong type, or a required key missing (the deserializer's own words).
    Type(String),
    /// A value outside what works (the message says which and why).
    Invalid(String),
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ConfigError::Syntax(e) => write!(f, "設定ファイルを TOML として読めません: {e}"),
            ConfigError::Unknown(keys) => {
                write!(
                    f,
                    "設定ファイルに知らないキーがあります: {}",
                    keys.join("、")
                )
            }
            ConfigError::Type(e) => write!(f, "設定ファイルの値の形が違います: {e}"),
            ConfigError::Invalid(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for ConfigError {}

fn invalid(message: String) -> ConfigError {
    ConfigError::Invalid(message)
}

/// schema/config_defaults.toml as a table.
pub fn defaults() -> Table {
    DEFAULTS_TOML
        .parse()
        .expect("schema/config_defaults.toml is valid TOML (its test checks it)")
}

impl Settings {
    /// Read pmm.toml's text: the defaults for every key it leaves out, then [`Settings::check`].
    pub fn from_toml(text: &str) -> Result<Settings, ConfigError> {
        let given: Table = text
            .parse()
            .map_err(|e: toml::de::Error| ConfigError::Syntax(e.message().to_owned()))?;
        Settings::from_table(given)
    }

    /// [`Settings::from_toml`] for a table already parsed.
    pub fn from_table(given: Table) -> Result<Settings, ConfigError> {
        let mut merged = defaults();
        let mut unknown = Vec::new();
        for (key, value) in given {
            if TOP_KEYS.contains(&key.as_str()) {
                merged.insert(key, value);
                continue;
            }
            let Some(Value::Table(section)) = merged.get_mut(&key) else {
                unknown.push(key);
                continue;
            };
            let Value::Table(values) = value else {
                return Err(invalid(format!(
                    "設定の [{key}] は表（[{key}] の見出し）で書いてください"
                )));
            };
            for (k, v) in values {
                if section.contains_key(&k) {
                    section.insert(k, v);
                } else {
                    unknown.push(format!("{key}.{k}"));
                }
            }
        }
        if !unknown.is_empty() {
            unknown.sort();
            return Err(ConfigError::Unknown(unknown));
        }
        let mut settings: Settings = Value::Table(merged)
            .try_into()
            .map_err(|e: toml::de::Error| ConfigError::Type(e.message().to_owned()))?;
        settings.normalize();
        settings.check()?;
        Ok(settings)
    }

    /// The settings as pmm.toml text (every key, the defaults included).
    pub fn to_toml(&self) -> String {
        toml::to_string(self).expect("settings serialize to TOML")
    }

    /// Extensions are compared in lower case.
    fn normalize(&mut self) {
        let m = &mut self.media;
        for exts in [&mut m.image_exts, &mut m.video_exts, &mut m.sidecar_exts] {
            for e in exts.iter_mut() {
                *e = e.to_lowercase();
            }
        }
    }

    /// The rules the old pmm checked when loading (a value outside them does not fail where it is used: it
    /// quietly gives nothing or everything).
    pub fn check(&self) -> Result<(), ConfigError> {
        check_roots(&self.roots)?;
        check_move(&self.move_, &self.roots)?;
        // a scan never walks into those: the files taken out would drop out of sight
        let takeout = name_key(&self.move_.takeout_dir);
        if self
            .excluded_dirnames()
            .iter()
            .any(|n| name_key(n) == takeout)
        {
            return Err(invalid(format!(
                "設定の move.takeout_dir は、走査しないフォルダ（scan.exclude_dirnames と退避のフォルダ）と別の名前にしてください: {:?}",
                self.move_.takeout_dir
            )));
        }
        let a = &self.analysis;
        // NaN is refused as well (TOML allows `nan`)
        if a.frame_interval_s.partial_cmp(&0.0) != Some(std::cmp::Ordering::Greater) {
            return Err(invalid(format!(
                "設定の analysis.frame_interval_s は 0 より大きくしてください: {}",
                a.frame_interval_s
            )));
        }
        for (key, v) in [
            ("max_frames_per_video", a.max_frames_per_video),
            ("video_fp_chunk_bytes", a.video_fp_chunk_bytes),
            ("io_threads", a.io_threads),
            ("decode_workers", a.decode_workers),
            ("gpu_threads", a.gpu_threads),
        ] {
            if v < 1 {
                return Err(invalid(format!(
                    "設定の analysis.{key} は 1 以上にしてください: {v}"
                )));
            }
        }
        if a.video_fp_points.is_empty()
            || !a.video_fp_points.iter().all(|p| (0.0..=1.0).contains(p))
        {
            return Err(invalid(format!(
                "設定の analysis.video_fp_points は 0〜1 の数を 1 つ以上並べてください: {:?}",
                a.video_fp_points
            )));
        }
        if !a.models_dir.is_empty() && !is_full_path(&a.models_dir) {
            return Err(invalid(format!(
                "設定の analysis.models_dir は空（data_dir の models）か、C:\\... や \\\\サーバー\\共有\\... の形の完全なパスにしてください: {:?}",
                a.models_dir
            )));
        }
        for (key, exts) in [
            ("image_exts", &self.media.image_exts),
            ("video_exts", &self.media.video_exts),
            ("sidecar_exts", &self.media.sidecar_exts),
        ] {
            if exts.iter().any(|e| e.len() < 2 || !e.starts_with('.')) {
                return Err(invalid(format!(
                    "設定の media.{key} の拡張子は先頭にドットを付けてください: {exts:?}"
                )));
            }
        }
        let f = &self.faces;
        let p = &self.people;
        // (key, value, low, high); a comparison with NaN is false, so NaN is refused as well
        for (key, v, low, high) in [
            ("faces.min_det_score", f.min_det_score, 0.0, 1.0),
            (
                "faces.min_face_px",
                f.min_face_px as f64,
                0.0,
                f64::INFINITY,
            ),
            ("faces.max_abs_yaw", f.max_abs_yaw, 0.0, f64::INFINITY),
            ("faces.min_blur", f.min_blur, 0.0, f64::INFINITY),
            ("people.cluster_sim", p.cluster_sim, -1.0, 1.0),
            ("people.multi_share", p.multi_share, 0.0, 1.0),
            ("people.cluster_majority", p.cluster_majority, 0.0, 1.0),
            ("people.propose_threshold", p.propose_threshold, -1.0, 1.0),
            ("people.review_threshold", p.review_threshold, -1.0, 1.0),
            (
                "framegrab.coarse_min_sim",
                self.framegrab.coarse_min_sim,
                -1.0,
                1.0,
            ),
            (
                "framegrab.fine_min_ncc",
                self.framegrab.fine_min_ncc,
                -1.0,
                1.0,
            ),
            (
                "framegrab.not_grab_scale",
                self.framegrab.not_grab_scale,
                1.0,
                f64::INFINITY,
            ),
        ] {
            if !(low <= v && v <= high) {
                let span = if high.is_finite() {
                    format!("{low}〜{high}")
                } else {
                    format!("{low} 以上")
                };
                return Err(invalid(format!(
                    "設定の {key} は {span} にしてください: {v}"
                )));
            }
        }
        for (key, v) in [
            ("min_faced_files", p.min_faced_files),
            ("reps_per_person", p.reps_per_person),
            ("knn_k", p.knn_k),
            ("partners_per_person", p.partners_per_person),
        ] {
            if v < 1 {
                return Err(invalid(format!(
                    "設定の people.{key} は 1 以上にしてください: {v}"
                )));
            }
        }
        // a similarity transform needs 2 points; fewer than 4 agreeing says nothing
        for (key, v, low) in [
            ("coarse_top_k", self.framegrab.coarse_top_k, 1),
            ("fine_min_inliers", self.framegrab.fine_min_inliers, 4),
        ] {
            if v < low {
                return Err(invalid(format!(
                    "設定の framegrab.{key} は {low} 以上にしてください: {v}"
                )));
            }
        }
        // below review nothing is shown, between the two it is shown with care
        if p.review_threshold > p.propose_threshold {
            return Err(invalid(format!(
                "設定の people.review_threshold は propose_threshold 以下にしてください: review={}、propose={}",
                p.review_threshold, p.propose_threshold
            )));
        }
        let l = &self.lookup;
        if !(0.0..=1.0).contains(&l.scene_min) {
            return Err(ConfigError::Invalid(format!(
                "設定の lookup.scene_min は 0〜1 の数にしてください: {}",
                l.scene_min
            )));
        }
        if !(0.0 < l.mid && l.mid <= l.high && 0.0 < l.folder_share && l.folder_share <= 1.0) {
            return Err(invalid(format!(
                "設定の [lookup] は 0 < mid <= high、0 < folder_share <= 1 にしてください: mid={}、high={}、folder_share={}",
                l.mid, l.high, l.folder_share
            )));
        }
        Ok(())
    }

    /// The folder names a scan never walks into: `[scan] exclude_dirnames` and the retreat folders of `[move]`.
    pub fn excluded_dirnames(&self) -> Vec<String> {
        let mut out = self.scan.exclude_dirnames.clone();
        for name in [
            &self.move_.retreat_framegrab_dirname,
            &self.move_.retreat_junk_dirname,
        ] {
            if !out.iter().any(|n| name_key(n) == name_key(name)) {
                out.push(name.clone());
            }
        }
        out
    }

    /// The root called `name` (root names are compared ignoring case).
    pub fn root(&self, name: &str) -> Option<&Root> {
        self.roots
            .iter()
            .find(|r| r.name.to_lowercase() == name.to_lowercase())
    }
}

/// `C:\...` or `\\server\share\...`: a relative path would mean another place depending on where pmm started.
fn is_full_path(path: &str) -> bool {
    let p = normpath(path);
    let b = p.as_bytes();
    (b.len() >= 3 && b[1] == b':' && b[2] == b'\\' && b[0].is_ascii_alphabetic())
        || (p.starts_with("\\\\") && p[2..].split('\\').filter(|s| !s.is_empty()).count() >= 2)
}

/// One folder name: not empty, not `.` or `..`, no trailing dot or space, none of `\ / : * ? " < > |`.
fn is_folder_name(name: &str) -> bool {
    !name.trim_matches([' ', '.']).is_empty()
        && name == name.trim_end_matches([' ', '.'])
        && !name.contains(['\\', '/', ':', '*', '?', '"', '<', '>', '|'])
}

fn check_roots(roots: &[Root]) -> Result<(), ConfigError> {
    if roots.is_empty() {
        return Err(invalid("設定に [[roots]] を 1 つ以上書いてください".into()));
    }
    for r in roots {
        if r.name.is_empty() || r.path.is_empty() {
            return Err(invalid(
                "設定の [[roots]] の name と path は空にできません".into(),
            ));
        }
        for (key, path) in [
            ("path", r.path.as_str()),
            ("retreat_base", r.retreat_base()),
        ] {
            if !is_full_path(path) {
                return Err(invalid(format!(
                    "設定の [[roots]] {:?} の {key} は C:\\... や \\\\サーバー\\共有\\... の形の完全なパスにしてください: {path:?}",
                    r.name
                )));
            }
        }
    }
    // one file must never be scanned or moved under two names
    for (i, a) in roots.iter().enumerate() {
        let ak = path_key(&a.path);
        for b in &roots[i + 1..] {
            if a.name.to_lowercase() == b.name.to_lowercase() {
                return Err(invalid(format!(
                    "設定の [[roots]] の name {:?} が重なっています（大文字・小文字は区別しません）",
                    b.name
                )));
            }
            let bk = path_key(&b.path);
            if ak.starts_with(&bk) || bk.starts_with(&ak) {
                return Err(invalid(format!(
                    "設定の [[roots]] の {:?} と {:?} が重なっています（片方がもう片方の中にあります）",
                    a.name, b.name
                )));
            }
        }
    }
    for r in roots {
        let rk = path_key(r.retreat_base());
        if let Some(o) = roots
            .iter()
            .find(|o| !std::ptr::eq(*o, r) && rk.starts_with(&path_key(&o.path)))
        {
            return Err(invalid(format!(
                "設定の [[roots]] の {:?} の retreat_base が、最上位フォルダ {:?} の中にあります",
                r.name, o.name
            )));
        }
    }
    Ok(())
}

fn check_move(m: &MoveSettings, roots: &[Root]) -> Result<(), ConfigError> {
    for (key, name) in [
        ("retreat_framegrab_dirname", &m.retreat_framegrab_dirname),
        ("retreat_junk_dirname", &m.retreat_junk_dirname),
    ] {
        if !is_folder_name(name) {
            return Err(invalid(format!(
                "設定の move.{key} はフォルダの名前だけを書いてください（空・. ・..・末尾の空白や点と \\ / : * ? \" < > | は使えません）: {name:?}"
            )));
        }
    }
    if !is_folder_name(&m.takeout_dir) {
        return Err(invalid(format!(
            "設定の move.takeout_dir はフォルダの名前だけを書いてください（空・. ・..・末尾の空白や点と \\ / : * ? \" < > | は使えません）: {:?}",
            m.takeout_dir
        )));
    }
    if name_key(&m.retreat_framegrab_dirname) == name_key(&m.retreat_junk_dirname) {
        return Err(invalid(format!(
            "設定の move.retreat_framegrab_dirname と move.retreat_junk_dirname は別の名前にしてください: {:?}",
            m.retreat_junk_dirname
        )));
    }
    for n in &m.junk_names {
        if n.is_empty() || n.contains(['\\', '/']) || n.trim_matches('.').is_empty() {
            return Err(invalid(format!(
                "設定の move.junk_names にはファイル名だけを書いてください: {n:?}"
            )));
        }
    }
    if m.retreat_dir.is_empty() {
        return Ok(());
    }
    // a move is a rename: the shared retreat folder must be on the same drive or share as every root
    if !is_full_path(&m.retreat_dir) {
        return Err(invalid(format!(
            "設定の move.retreat_dir は C:\\... や \\\\サーバー\\共有\\... の形の完全なパスにしてください: {:?}",
            m.retreat_dir
        )));
    }
    let key = path_key(&m.retreat_dir);
    for r in roots {
        if drive_key(&r.path) != drive_key(&m.retreat_dir) {
            return Err(invalid(format!(
                "設定の move.retreat_dir は最上位フォルダ {:?} と同じドライブか共有に置き、roots と同じ書き方にしてください",
                r.name
            )));
        }
        if key.starts_with(&path_key(&r.path)) {
            return Err(invalid(format!(
                "設定の move.retreat_dir が最上位フォルダ {:?} の中にあります。外に置いてください",
                r.name
            )));
        }
        if !is_folder_name(&r.name) {
            return Err(invalid(format!(
                "設定の move.retreat_dir を使うには、最上位フォルダの名前がフォルダ名に使えるものである必要があります: {:?}",
                r.name
            )));
        }
    }
    Ok(())
}

/// The drive (`x:`) or share (`\\server\share`) of a full path, lower-cased.
fn drive_key(path: &str) -> String {
    let key = path_key(path);
    let n = if key.starts_with("\\\\") { 4 } else { 1 };
    key.split_inclusive('\\').take(n).collect()
}

/// The old pmm's sections and keys that pmm.toml keeps, as (old section, old key, new section, new key).
/// Everything else of config.toml is dropped (design doc 3) and listed at the top of the draft.
const CARRIED: [(&str, &str, &str, &str); 31] = [
    ("move", "retreat_dir", "move", "retreat_dir"),
    (
        "move",
        "retreat_framegrab_dirname",
        "move",
        "retreat_framegrab_dirname",
    ),
    ("cleanup", "junk_names", "move", "junk_names"),
    (
        "analysis",
        "frame_interval_s",
        "analysis",
        "frame_interval_s",
    ),
    (
        "analysis",
        "max_frames_per_video",
        "analysis",
        "max_frames_per_video",
    ),
    ("analysis", "video_fp_points", "analysis", "video_fp_points"),
    (
        "analysis",
        "video_fp_chunk_bytes",
        "analysis",
        "video_fp_chunk_bytes",
    ),
    ("analysis", "io_threads", "analysis", "io_threads"),
    ("analysis", "decode_workers", "analysis", "decode_workers"),
    ("analysis", "gpu_threads", "analysis", "gpu_threads"),
    ("analysis", "use_fp16", "analysis", "use_fp16"),
    ("scan", "exclude_dirnames", "scan", "exclude_dirnames"),
    ("media", "image_exts", "media", "image_exts"),
    ("media", "video_exts", "media", "video_exts"),
    ("media", "sidecar_exts", "media", "sidecar_exts"),
    ("people", "min_det_score", "faces", "min_det_score"),
    ("people", "min_face_px", "faces", "min_face_px"),
    ("people", "max_abs_yaw", "faces", "max_abs_yaw"),
    ("people", "min_blur", "faces", "min_blur"),
    ("people", "cluster_sim", "people", "cluster_sim"),
    ("people", "multi_share", "people", "multi_share"),
    ("folder", "cluster_majority", "people", "cluster_majority"),
    ("folder", "min_faced_files", "people", "min_faced_files"),
    // the old pmm compared folders, the new one compares persons
    ("people", "reps_per_folder", "people", "reps_per_person"),
    ("people", "knn_k", "people", "knn_k"),
    (
        "people",
        "partners_per_folder",
        "people",
        "partners_per_person",
    ),
    ("people", "propose_threshold", "people", "propose_threshold"),
    ("people", "review_threshold", "people", "review_threshold"),
    ("lookup", "high", "lookup", "high"),
    ("lookup", "mid", "lookup", "mid"),
    ("lookup", "folder_share", "lookup", "folder_share"),
];

/// A first pmm.toml made from the old pmm's config.toml (design doc 3): the roots and the keys pmm.toml still
/// has, the defaults for the rest, and `data_dir` set to the new one. The keys left behind are listed in a
/// comment at the top, so the owner can see what was dropped. The result passes [`Settings::from_toml`].
pub fn draft_from_old(old_config: &str, new_data_dir: &str) -> Result<String, ConfigError> {
    let old: Table = old_config
        .parse()
        .map_err(|e: toml::de::Error| ConfigError::Syntax(e.message().to_owned()))?;
    let mut new = Table::new();
    new.insert("data_dir".into(), Value::String(new_data_dir.to_owned()));
    if let Some(roots) = old.get("roots") {
        new.insert("roots".into(), roots.clone());
    }
    for &(old_sec, old_key, new_sec, new_key) in &CARRIED {
        if let Some(v) = old.get(old_sec).and_then(|s| s.get(old_key)) {
            let sec = new
                .entry(new_sec)
                .or_insert_with(|| Value::Table(Table::new()));
            if let Value::Table(t) = sec {
                t.insert(new_key.to_owned(), v.clone());
            }
        }
    }
    let mut dropped = Vec::new();
    for (key, value) in &old {
        match value {
            Value::Table(t) => {
                for k in t.keys() {
                    if !CARRIED.iter().any(|c| c.0 == key && c.1 == k) {
                        dropped.push(format!("{key}.{k}"));
                    }
                }
            }
            _ if key == "roots" || key == "data_dir" => {}
            _ => dropped.push(key.clone()),
        }
    }
    let settings = Settings::from_table(new)?;
    let mut out = String::from(
        "# pmm.toml: made from the old pmm's config.toml by pmm-core (config::draft_from_old). Check it before use.\n",
    );
    if dropped.is_empty() {
        out.push_str("# Nothing of config.toml was left behind.\n");
    } else {
        out.push_str("# Left behind (not used by the new pmm):\n");
        for d in dropped {
            out.push_str(&format!("#   {d}\n"));
        }
    }
    out.push('\n');
    out.push_str(&settings.to_toml());
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    const ROOTS: &str = "[[roots]]\nname = \"人物\"\npath = 'X:\\Media\\人物'\nkind = \"person\"\n\n\
                         [[roots]]\nname = \"Pre\"\npath = 'X:\\Media\\Pre'\nkind = \"unsorted\"\n";

    fn load(extra: &str) -> Result<Settings, ConfigError> {
        Settings::from_toml(&format!("{extra}\n{ROOTS}"))
    }

    #[test]
    fn every_default_is_a_field_and_every_field_has_a_default() {
        // deny_unknown_fields: a key of the defaults the type lacks fails; no serde defaults: a field the
        // defaults lack fails
        let s = load("").unwrap();
        let d = defaults();
        assert_eq!(s.analysis.video_fp_chunk_bytes, 262144);
        assert_eq!(s.move_.retreat_junk_dirname, "_ごみファイル退避");
        assert_eq!(s.lookup.mid, 0.6);
        assert_eq!(s.move_.takeout_dir, "外した");
        let p = s.people;
        assert_eq!(
            (p.reps_per_person, p.knn_k, p.partners_per_person),
            (8, 50, 10)
        );
        assert_eq!((p.propose_threshold, p.review_threshold), (0.50, 0.35));
        assert_eq!(
            s.framegrab,
            FramegrabSettings {
                coarse_top_k: 5,
                coarse_min_sim: 0.5,
                fine_min_inliers: 30,
                fine_min_ncc: 0.9,
                not_grab_scale: 1.25,
                gpu_search: true,
            }
        );
        // every section of the type is in the defaults, and nothing else is
        let mut sections: Vec<_> = d.keys().cloned().collect();
        sections.sort();
        assert_eq!(
            sections,
            [
                "analysis",
                "faces",
                "framegrab",
                "lookup",
                "media",
                "move",
                "people",
                "scan"
            ]
            .map(String::from)
        );
        // the defaults alone, written back, read the same
        assert_eq!(Settings::from_toml(&s.to_toml()).unwrap(), s);
    }

    #[test]
    fn given_values_override_and_extensions_are_lower_cased() {
        let s = load("[analysis]\nframe_interval_s = 2\n[media]\nimage_exts = [\".JPG\"]").unwrap();
        assert_eq!(s.analysis.frame_interval_s, 2.0);
        assert_eq!(s.media.image_exts, [".jpg"]);
        assert_eq!(s.analysis.io_threads, 8);
    }

    #[test]
    fn unknown_keys_are_refused() {
        let e = load("typo = 1\n[analysis]\nframe_intervals = 1\n[people]\nx = 1\n[pre]\ny = 1")
            .unwrap_err();
        assert_eq!(
            e,
            ConfigError::Unknown(vec![
                "analysis.frame_intervals".into(),
                "people.x".into(),
                "pre".into(),
                "typo".into()
            ])
        );
        assert!(e.to_string().contains("知らないキー"));
    }

    #[test]
    fn wrong_types_are_refused() {
        assert!(matches!(
            load("[analysis]\nuse_fp16 = 1"),
            Err(ConfigError::Type(_))
        ));
        assert!(matches!(
            load("[analysis]\nio_threads = 1.5"),
            Err(ConfigError::Type(_))
        ));
        assert!(matches!(
            load("[analysis] = 1"),
            Err(ConfigError::Syntax(_))
        ));
        assert!(matches!(
            Settings::from_toml("analysis = 1\n[[roots]]\nname='a'\npath='X:\\\\a'\nkind='person'"),
            Err(ConfigError::Invalid(_))
        ));
        assert!(matches!(
            Settings::from_toml("[[roots]]\nname='a'\npath='X:\\\\a'\nkind='other'"),
            Err(ConfigError::Type(_))
        ));
    }

    #[test]
    fn values_outside_their_range_are_refused() {
        for bad in [
            "[analysis]\nframe_interval_s = 0",
            "[analysis]\ngpu_threads = 0",
            "[analysis]\nvideo_fp_points = []",
            "[analysis]\nvideo_fp_points = [1.5]",
            "[analysis]\nmodels_dir = 'models'",
            "[media]\nvideo_exts = [\"mp4\"]",
            "[lookup]\nmid = 0.8\nhigh = 0.7",
            "[lookup]\nfolder_share = 0",
            "[lookup]\nscene_min = 1.5",
            "[framegrab]\ncoarse_top_k = 0",
            "[framegrab]\ncoarse_min_sim = 1.5",
            "[framegrab]\nfine_min_inliers = 3",
            "[framegrab]\nfine_min_ncc = nan",
            "[framegrab]\nnot_grab_scale = 0.9",
            "[faces]\nmin_det_score = 1.5",
            "[faces]\nmin_face_px = -1",
            "[faces]\nmax_abs_yaw = nan",
            "[people]\ncluster_sim = -2",
            "[people]\nmulti_share = 1.1",
            "[people]\ncluster_majority = -0.1",
            "[people]\nmin_faced_files = 0",
            "[people]\nreps_per_person = 0",
            "[people]\nknn_k = 0",
            "[people]\npartners_per_person = 0",
            "[people]\npropose_threshold = 1.5",
            "[people]\nreview_threshold = nan",
            "[people]\npropose_threshold = 0.3\nreview_threshold = 0.4",
            "[move]\ntakeout_dir = ''",
            "[move]\ntakeout_dir = 'a\\\\b'",
            "[move]\ntakeout_dir = '_ごみファイル退避'",
            "[move]\ntakeout_dir = '#RECYCLE'",
            "[move]\nretreat_junk_dirname = \"a\\\\b\"",
            "[move]\nretreat_junk_dirname = \"_フレーム切り抜き退避\"",
            "[move]\njunk_names = [\"..\"]",
            "[move]\nretreat_dir = 'relative'",
            "[move]\nretreat_dir = 'W:\\other'",
            "[move]\nretreat_dir = 'X:\\Media\\Pre\\r'",
        ] {
            assert!(
                matches!(load(bad), Err(ConfigError::Invalid(_))),
                "{bad}: {:?}",
                load(bad)
            );
        }
        assert!(matches!(
            load("[framegrab]\ngpu_search = 1"),
            Err(ConfigError::Type(_))
        ));
        assert!(load("[framegrab]\ncoarse_min_sim = 0.7\nnot_grab_scale = 1").is_ok());
        assert!(load("[move]\nretreat_dir = 'x:\\media\\_退避'").is_ok());
        assert!(load("[analysis]\nmodels_dir = 'D:\\models'").is_ok());
        assert!(load("[move]\ntakeout_dir = '見直し'").is_ok());
        assert!(load("[people]\npropose_threshold = 0.4\nreview_threshold = 0.4").is_ok());
    }

    #[test]
    fn roots_must_be_full_distinct_and_apart() {
        let root =
            |n: &str, p: &str| format!("[[roots]]\nname = '{n}'\npath = '{p}'\nkind = 'genre'\n");
        let read = |s: String| Settings::from_toml(&s);
        assert!(read(String::new()).is_err());
        assert!(read(root("a", "X:\\a") + &root("b", "\\\\srv\\share\\b")).is_ok());
        for bad in [
            root("a", "a\\b"),
            root("a", "\\\\srv"),
            root("a", "X:\\a") + &root("A", "X:\\b"),
            root("a", "X:\\a") + &root("b", "x:/A/sub"),
            root("a", "X:\\a") + &root("b", "X:\\a\\"),
            root("a", "X:\\a") + "retreat_base = 'X:\\b\\r'\n" + &root("b", "X:\\b"),
        ] {
            assert!(
                matches!(read(bad.clone()), Err(ConfigError::Invalid(_))),
                "{bad}"
            );
        }
    }

    #[test]
    fn excluded_dirnames_add_the_retreat_folders() {
        let s = load("[scan]\nexclude_dirnames = ['skip', '_ごみファイル退避']").unwrap();
        assert_eq!(
            s.excluded_dirnames(),
            ["skip", "_ごみファイル退避", "_フレーム切り抜き退避"].map(String::from)
        );
        assert_eq!(s.root("pre").map(|r| r.kind), Some(RootKind::Unsorted));
    }

    #[test]
    fn a_draft_from_the_old_config_keeps_what_pmm_toml_has() {
        let old = format!(
            "data_dir = 'D:\\old'\n{ROOTS}retreat_base = 'X:\\Media\\_r'\n\
             [move]\nretreat_dir = ''\nretreat_dup_dirname = '_dup'\ndb_backups_keep = 3\n\
             [cleanup]\njunk_names = ['Thumbs.db']\n\
             [analysis]\nio_threads = 4\n\
             [lookup]\nfolder_share = 0.5\n\
             [people]\nmin_face_px = 64\ncluster_sim = 0.5\ntarget_dir = 'X:\\t'\n\
             reps_per_folder = 6\npartners_per_folder = 4\nreview_threshold = 0.3\n\
             [folder]\ncluster_majority = 0.8\n\
             [web]\nport = 1\n"
        );
        let draft = draft_from_old(&old, "D:\\pmm-data2").unwrap();
        let s = Settings::from_toml(&draft).unwrap();
        assert_eq!(s.data_dir.as_deref(), Some("D:\\pmm-data2"));
        assert_eq!(s.roots.len(), 2);
        assert_eq!(s.roots[1].retreat_base, "X:\\Media\\_r");
        assert_eq!(s.move_.junk_names, ["Thumbs.db"]);
        assert_eq!(s.analysis.io_threads, 4);
        assert_eq!(s.analysis.gpu_threads, 2); // a default
        assert_eq!(s.lookup.folder_share, 0.5);
        assert_eq!(s.faces.min_face_px, 64);
        assert_eq!(s.people.cluster_sim, 0.5);
        assert_eq!(s.people.cluster_majority, 0.8);
        assert_eq!(s.people.min_faced_files, 3); // a default
        assert_eq!(
            (s.people.reps_per_person, s.people.partners_per_person),
            (6, 4)
        );
        assert_eq!(s.people.review_threshold, 0.3);
        assert_eq!(s.people.knn_k, 50); // a default
        for gone in [
            "move.retreat_dup_dirname",
            "move.db_backups_keep",
            "people.target_dir",
            "web.port",
        ] {
            assert!(draft.contains(&format!("#   {gone}\n")), "{gone}: {draft}");
        }
        assert!(!draft.contains("#   move.retreat_dir\n"));
    }

    #[test]
    fn a_draft_of_a_broken_old_config_says_why() {
        assert!(matches!(
            draft_from_old("[[roots]]\nname = 'a'", "D:\\x"),
            Err(ConfigError::Type(_))
        ));
        assert!(matches!(
            draft_from_old("= 1", "D:\\x"),
            Err(ConfigError::Syntax(_))
        ));
    }
}

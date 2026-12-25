//! The lines pmm-worker writes on stdout (design doc 4.4), checked against `schema/worker_protocol.json`.
//!
//! The schema itself is built in and is the only list of which keys each kind of line must have and may
//! have, so the Python side (which checks every line it writes against the same file) and this side
//! cannot drift apart. The types below then read the values; a line that fails either check is counted as
//! a bad line and otherwise ignored.

use std::collections::{BTreeSet, HashMap};
use std::sync::OnceLock;

use serde::Deserialize;
use serde_json::{Map, Value};

/// The protocol, as the worker's tests use it.
pub const SCHEMA_JSON: &str = include_str!("../../../../schema/worker_protocol.json");

/// `v` of every line this client understands.
pub const VERSION: u64 = 1;

/// One line, without its `v` and `ts` (checked, then dropped).
#[derive(Clone, Debug, PartialEq, Deserialize)]
#[serde(tag = "t", rename_all = "lowercase")]
pub enum Line {
    Hello(Hello),
    Phase(Phase),
    Progress(Progress),
    Item(Item),
    /// Each command's summary (design doc 4.4); its keys depend on the command.
    Result(Map<String, Value>),
    Error(ErrorLine),
    Bye(Bye),
    /// `serve`'s answer to one request (design doc 4.5).
    Reply(Reply),
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Reply {
    /// The request's id; `None` when the request had none (it could not be read).
    pub id: Option<i64>,
    /// The method's answer; its keys depend on the method.
    #[serde(default)]
    pub result: Option<Map<String, Value>>,
    #[serde(default)]
    pub error: Option<ReplyError>,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct ReplyError {
    /// Japanese, for the screen.
    pub message: String,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Hello {
    pub cmd: String,
    pub run_id: Option<i64>,
    pub worker_version: String,
    pub schema_version: String,
    pub pid: u32,
    #[serde(default)]
    pub ready: Option<bool>,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Phase {
    pub id: String,
    pub label: String,
    pub total: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Progress {
    pub phase: String,
    pub done: u64,
    pub total: Option<u64>,
    #[serde(default)]
    pub rate: Option<f64>,
    #[serde(default)]
    pub eta_s: Option<f64>,
    #[serde(default)]
    pub counts: HashMap<String, u64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Level {
    Warn,
    Error,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Item {
    pub level: Level,
    #[serde(default)]
    pub file_id: Option<i64>,
    #[serde(default)]
    pub path: Option<String>,
    pub message: String,
    pub retry: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ErrorKind {
    Gpu,
    Db,
    Config,
    Busy,
    Disk,
    Internal,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct ErrorLine {
    /// The exit code the worker is about to end with (design doc 4.2).
    pub code: i32,
    pub kind: ErrorKind,
    /// Japanese, for the screen.
    pub message: String,
    /// The English exception text, for the log.
    pub detail: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ByeStatus {
    Done,
    Failed,
    Cancelled,
    Aborted,
}

#[derive(Clone, Debug, PartialEq, Deserialize)]
pub struct Bye {
    pub status: ByeStatus,
    pub elapsed_s: f64,
}

/// Why a line was not taken.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BadLine(pub String);

impl std::fmt::Display for BadLine {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

/// What the schema says about one kind of line.
struct Shape {
    required: BTreeSet<String>,
    /// `None`: any key may come (`result`).
    allowed: Option<BTreeSet<String>>,
}

fn shapes() -> &'static HashMap<String, Shape> {
    static SHAPES: OnceLock<HashMap<String, Shape>> = OnceLock::new();
    SHAPES.get_or_init(|| {
        let schema: Value =
            serde_json::from_str(SCHEMA_JSON).expect("worker_protocol.json is JSON");
        let defs = &schema["$defs"];
        let mut out = HashMap::new();
        for one in schema["oneOf"].as_array().expect("oneOf") {
            let name = one["$ref"]
                .as_str()
                .and_then(|r| r.strip_prefix("#/$defs/"))
                .expect("oneOf holds $refs into $defs");
            let def = &defs[name];
            let keys = |v: &Value| -> BTreeSet<String> {
                v.as_array()
                    .map(|a| {
                        a.iter()
                            .filter_map(|k| k.as_str().map(str::to_string))
                            .collect()
                    })
                    .unwrap_or_default()
            };
            let required = keys(&def["required"]);
            let allowed = (def["additionalProperties"] == Value::Bool(false)).then(|| {
                def["properties"]
                    .as_object()
                    .map(|p| p.keys().cloned().collect())
                    .unwrap_or_default()
            });
            let t = def["properties"]["t"]["const"]
                .as_str()
                .expect("t is a const");
            out.insert(t.to_string(), Shape { required, allowed });
        }
        out
    })
}

/// `2026-12-15T10:00:00.000`: local time with milliseconds, as the schema's pattern.
fn is_ts(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 23
        && b.iter().enumerate().all(|(i, c)| match i {
            4 | 7 => *c == b'-',
            10 => *c == b'T',
            13 | 16 => *c == b':',
            19 => *c == b'.',
            _ => c.is_ascii_digit(),
        })
}

/// Reads one line of stdout (without its `\n`). A `\r` before the end is allowed.
pub fn parse_line(raw: &[u8]) -> Result<Line, BadLine> {
    let raw = raw.strip_suffix(b"\r").unwrap_or(raw);
    let text = std::str::from_utf8(raw).map_err(|_| BadLine("UTF-8 ではありません".into()))?;
    let value: Value =
        serde_json::from_str(text).map_err(|e| BadLine(format!("JSON ではありません（{e}）")))?;
    let Value::Object(mut map) = value else {
        return Err(BadLine("オブジェクトではありません".into()));
    };
    if map.get("v").and_then(Value::as_u64) != Some(VERSION) {
        return Err(BadLine(format!("形式の版（v）が {VERSION} ではありません")));
    }
    let t = map
        .get("t")
        .and_then(Value::as_str)
        .ok_or_else(|| BadLine("種類（t）がありません".into()))?
        .to_string();
    let shape = shapes()
        .get(&t)
        .ok_or_else(|| BadLine(format!("知らない種類です: {t}")))?;
    if !map.get("ts").and_then(Value::as_str).is_some_and(is_ts) {
        return Err(BadLine("時刻（ts）の形が違います".into()));
    }
    if let Some(missing) = shape.required.iter().find(|k| !map.contains_key(*k)) {
        return Err(BadLine(format!("{t} に {missing} がありません")));
    }
    if let Some(allowed) = &shape.allowed
        && let Some(extra) = map.keys().find(|k| !allowed.contains(*k))
    {
        return Err(BadLine(format!("{t} に知らない項目があります: {extra}")));
    }
    map.remove("v");
    map.remove("ts");
    let line: Line = serde_json::from_value(Value::Object(map))
        .map_err(|e| BadLine(format!("{t} の値が違います（{e}）")))?;
    // the schema's oneOf: a reply has its result or its error, never both or neither
    if let Line::Reply(r) = &line
        && r.result.is_some() == r.error.is_some()
    {
        return Err(BadLine(
            "reply には result か error のどちらか 1 つが要ります".into(),
        ));
    }
    Ok(line)
}

#[cfg(test)]
mod tests {
    use super::*;

    const TS: &str = "2026-12-15T10:00:00.000";

    fn line(json: &str) -> Result<Line, BadLine> {
        parse_line(json.replace("TS", TS).as_bytes())
    }

    #[test]
    fn the_schema_knows_the_eight_kinds() {
        let mut kinds: Vec<_> = shapes().keys().cloned().collect();
        kinds.sort();
        assert_eq!(
            kinds,
            [
                "bye", "error", "hello", "item", "phase", "progress", "reply", "result"
            ]
        );
        assert!(shapes()["result"].allowed.is_none());
    }

    /// The example in design doc 4.4, with real times.
    #[test]
    fn reads_the_design_doc_example() {
        let hello = line(r#"{"v":1,"t":"hello","ts":"TS","cmd":"analyze","run_id":42,"worker_version":"2.0.0","schema_version":"1","pid":1234}"#).unwrap();
        assert_eq!(
            hello,
            Line::Hello(Hello {
                cmd: "analyze".into(),
                run_id: Some(42),
                worker_version: "2.0.0".into(),
                schema_version: "1".into(),
                pid: 1234,
                ready: None,
            })
        );
        let Line::Phase(p) = line(r#"{"v":1,"t":"phase","ts":"TS","id":"load_models","label":"モデルを読み込み中","total":null}"#).unwrap() else { panic!() };
        assert_eq!((p.id.as_str(), p.total), ("load_models", None));
        let Line::Progress(p) = line(r#"{"v":1,"t":"progress","ts":"TS","phase":"analyze","done":120,"total":1830,"rate":14.2,"eta_s":120,"counts":{"ok":118,"error":1,"retry":1}}"#).unwrap() else { panic!() };
        assert_eq!((p.done, p.total, p.counts["ok"]), (120, Some(1830), 118));
        let Line::Item(i) = line(r#"{"v":1,"t":"item","ts":"TS","level":"error","file_id":9012,"path":"\\\\nas\\a.mp4","message":"デコードできません","retry":false}"#).unwrap() else { panic!() };
        assert_eq!(
            (i.level, i.file_id, i.path.as_deref()),
            (Level::Error, Some(9012), Some(r"\\nas\a.mp4"))
        );
        let Line::Result(r) = line(r#"{"v":1,"t":"result","ts":"TS","done":1825,"errors":3,"timings":{"files_per_s":13.9}}"#).unwrap() else { panic!() };
        assert_eq!(r["done"], 1825);
        assert!(!r.contains_key("v") && !r.contains_key("ts"));
        let Line::Error(e) = line(r#"{"v":1,"t":"error","ts":"TS","code":6,"kind":"busy","message":"別のワーカーが動いています","detail":"lock held"}"#).unwrap() else { panic!() };
        assert_eq!((e.code, e.kind), (6, ErrorKind::Busy));
        let Line::Bye(b) =
            line("{\"v\":1,\"t\":\"bye\",\"ts\":\"TS\",\"status\":\"done\",\"elapsed_s\":131.5}\r")
                .unwrap()
        else {
            panic!()
        };
        assert_eq!(b.status, ByeStatus::Done);
    }

    /// serve's replies (design doc 4.5).
    #[test]
    fn reads_replies() {
        let Line::Reply(r) =
            line(r#"{"v":1,"t":"reply","ts":"TS","id":7,"result":{"file_ids":[3,5]}}"#).unwrap()
        else {
            panic!()
        };
        assert_eq!((r.id, r.error), (Some(7), None));
        assert_eq!(r.result.unwrap()["file_ids"], serde_json::json!([3, 5]));
        let Line::Reply(r) =
            line(r#"{"v":1,"t":"reply","ts":"TS","id":null,"error":{"message":"要求に番号（id）がありません"}}"#)
                .unwrap()
        else {
            panic!()
        };
        assert_eq!(r.id, None);
        assert_eq!(r.error.unwrap().message, "要求に番号（id）がありません");
    }

    #[test]
    fn refuses_lines_off_the_schema() {
        let bad = [
            "not json",
            "[1,2]",
            r#"{"v":2,"t":"bye","ts":"TS","status":"done","elapsed_s":1}"#,
            r#"{"v":1,"t":"reply","ts":"TS"}"#,
            r#"{"v":1,"t":"reply","ts":"TS","id":1,"result":{},"extra":1}"#,
            r#"{"v":1,"t":"reply","ts":"TS","id":1}"#,
            r#"{"v":1,"t":"reply","ts":"TS","id":1,"result":{},"error":{"message":"x"}}"#,
            r#"{"v":1,"t":"answer","ts":"TS","id":1}"#,
            r#"{"v":1,"t":"bye","ts":"2026-12-15 10:00:00","status":"done","elapsed_s":1}"#,
            r#"{"v":1,"t":"bye","status":"done","elapsed_s":1}"#,
            // required even though it may be null
            r#"{"v":1,"t":"phase","ts":"TS","id":"scan","label":"走査"}"#,
            r#"{"v":1,"t":"progress","ts":"TS","phase":"scan","done":1,"total":2,"extra":1}"#,
            r#"{"v":1,"t":"bye","ts":"TS","status":"finished","elapsed_s":1}"#,
            r#"{"v":1,"t":"progress","ts":"TS","phase":"scan","done":-1,"total":2}"#,
        ];
        for b in bad {
            assert!(line(b).is_err(), "taken: {b}");
        }
        assert!(parse_line(b"\xff\xfe").is_err());
    }
}

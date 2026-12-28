//! A made-up data_dir for the screens' TestApp tests: a pmm.toml, a database and folders in a temporary
//! folder, removed when the test ends. Nothing real is read.
//!
//!   nas\Pre\撮影\a.jpg, b.jpg (+ a.jpg.xmp, Thumbs.db)   both: 山田 (0.8)
//!   nas\人物別\山田\                                     山田's primary folder

use std::cell::RefCell;
use std::os::windows::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use rusqlite::Connection;

use crate::session::{self, Parts};

pub struct Temp(pub PathBuf);

impl Drop for Temp {
    fn drop(&mut self) {
        // The test's TestApp is dropped after this and still holds the database open, and Windows does not delete an
        // open file. What is left is removed when the test's thread ends.
        if std::fs::remove_dir_all(&self.0).is_err() && self.0.exists() {
            let _ = LEFT.try_with(|l| l.0.borrow_mut().push(self.0.clone()));
        }
    }
}

/// The folders a test could not remove yet; removed at the end of its thread (each test has its own).
struct Left(RefCell<Vec<PathBuf>>);

impl Drop for Left {
    fn drop(&mut self) {
        for dir in self.0.borrow().iter() {
            // A worker ended with the TestApp holds its files (the log, the database) until Windows is done ending it,
            // a moment that grows when the PC is busy. Not forever: a file held for another reason stays.
            let until = Instant::now() + Duration::from_secs(5);
            while std::fs::remove_dir_all(dir).is_err() {
                if !dir.exists() || Instant::now() >= until {
                    break;
                }
                std::thread::sleep(Duration::from_millis(20));
            }
        }
    }
}

/// As a worker that was just ended does, something may hold a file a moment longer than the test runs.
#[test]
fn a_folder_still_held_when_the_test_ends_is_removed_once_let_go() {
    let dir = std::env::temp_dir().join(format!("pmm-ui-test-held-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("worker.log"), "").unwrap();
    let held = std::fs::OpenOptions::new()
        .read(true)
        .share_mode(0)
        .open(dir.join("worker.log"))
        .unwrap();
    let t = Temp(dir.clone());
    let test = std::thread::spawn(move || drop(t));
    std::thread::sleep(Duration::from_millis(100));
    assert!(dir.exists(), "held");
    drop(held);
    test.join().unwrap();
    assert!(!dir.exists());
}

thread_local! {
    static LEFT: Left = const { Left(RefCell::new(Vec::new())) };
}

impl Temp {
    pub fn data(&self) -> PathBuf {
        self.0.join("data")
    }
    pub fn nas(&self) -> PathBuf {
        self.0.join("nas")
    }
}

/// A stand-in for pmm-worker: a batch file that says hello, notes its command in `ran.txt` and ends done,
/// or failed when a file `fail-<command>` is next to it (`full-<command>`: as on a full disk). Its result line is the file `result-<command>` when there is
/// one. It touches nothing else.
pub fn fake_worker(t: &Temp) -> session::WorkerCommand {
    const TS: &str = "2026-12-16T10:00:00.000";
    let lines = [
        "@echo off".to_owned(),
        format!(
            r#"echo {{"v":1,"t":"hello","ts":"{TS}","cmd":"%1","run_id":1,"worker_version":"0.0.0-fake","schema_version":"1","pid":1}}"#
        ),
        // tried until it is written: another one running (thumbs beside a scan) may be writing there
        ":ran".to_owned(),
        r#"2>nul (>>"%~dp0ran.txt" echo %1) || goto ran"#.to_owned(),
        ":args".to_owned(),
        r#"2>nul (>>"%~dp0args.txt" echo %*) || goto args"#.to_owned(),
        r#"if exist "%~dp0fail-%1" goto fail"#.to_owned(),
        r#"if exist "%~dp0full-%1" goto full"#.to_owned(),
        r#"if exist "%~dp0result-%1" type "%~dp0result-%1""#.to_owned(),
        format!(
            r#"if not exist "%~dp0result-%1" echo {{"v":1,"t":"result","ts":"{TS}","done":1}}"#
        ),
        format!(r#"echo {{"v":1,"t":"bye","ts":"{TS}","status":"done","elapsed_s":0.1}}"#),
        "exit /b 0".to_owned(),
        ":full".to_owned(),
        format!(r#"echo {{"v":1,"t":"bye","ts":"{TS}","status":"failed","elapsed_s":0.1}}"#),
        "exit /b 7".to_owned(),
        ":fail".to_owned(),
        format!(r#"echo {{"v":1,"t":"bye","ts":"{TS}","status":"failed","elapsed_s":0.1}}"#),
        "exit /b 1".to_owned(),
    ];
    let path = t.0.join("fake-worker.bat");
    std::fs::write(&path, lines.join("\r\n") + "\r\n").unwrap();
    session::WorkerCommand {
        program: path,
        args: Vec::new(),
    }
}

/// The worker's own Python (scripts\\setup_env.ps1 makes it).
pub fn python() -> PathBuf {
    let exe = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("..\\..\\..\\worker\\.venv\\Scripts\\python.exe");
    assert!(
        exe.is_file(),
        "{} がありません。先に pwsh -File scripts\\setup_env.ps1 を実行してください",
        exe.display()
    );
    exe
}

/// A stand-in for `pmm-worker serve` ([`FAKE_SERVE`]). What it answers is in the bytes of the file it is given.
pub fn fake_serve(t: &Temp) -> session::WorkerCommand {
    write_jpeg(&t.0.join("face.jpg"), 32);
    let script = t.0.join("fake_serve.py");
    std::fs::write(&script, FAKE_SERVE).unwrap();
    session::WorkerCommand {
        program: python(),
        args: vec!["-X".into(), "utf8".into(), script.into()],
    }
}

/// The requests [`fake_serve`] got, in order: the method, and the bytes of the file it was given or the params.
pub fn served(t: &Temp) -> Vec<(String, String)> {
    std::fs::read_to_string(t.0.join("served.jsonl"))
        .unwrap_or_default()
        .lines()
        .map(|l| serde_json::from_str(l).unwrap())
        .collect()
}

/// `same` in the file: file 1 has the same content. `faces=N`: N faces. `refuse`: no faces, but an error. A search
/// with face 0 finds Sato (2) and 山田 (1), with any other nothing. `analyze` runs until it is cancelled.
const FAKE_SERVE: &str = r#"
import base64, json, pathlib, sys

here = pathlib.Path(__file__).parent
TS = "2026-12-22T10:00:00.000"


def out(**line):
    print(json.dumps({"v": 1, "ts": TS, **line}), flush=True)


def hello(**more):
    out(t="hello", cmd=sys.argv[1], run_id=None, worker_version="0", schema_version="4", pid=1, **more)


def answer(method, params):
    if method == "search":
        said = json.dumps([params["face_idx"], params["floor"]])
    else:
        said = pathlib.Path(params["path"]).read_text("utf-8")
    with (here / "served.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps([method, said]) + "\n")
    if method == "same_content":
        return {"result": {"file_ids": [1] if "same" in said else []}}
    if method == "extract_faces":
        if "refuse" in said:
            return {"error": {"message": "作り物の誤りです"}}
        jpeg = base64.b64encode((here / "face.jpg").read_bytes()).decode()
        face = {"bbox": [0, 0, 9, 9], "det_score": 0.9, "quality": 0.8, "crop_jpeg_b64": jpeg}
        return {"result": {"handle": 5, "faces": [{"idx": i, **face} for i in range(int(said[-1]))]}}
    if params["face_idx"] != 0:
        return {"result": {"persons": [], "files": []}}
    persons = [(2, 0.91, 3, 130), (1, 0.55, 1, 100)]
    files = [(13, 0.91, 130), (1, 0.6, 101), (99, 0.6, 990), (10, 0.55, 100)]
    return {
        "result": {
            "persons": [dict(zip(("person_id", "score", "n_matched", "face_id"), p)) for p in persons],
            "files": [dict(zip(("file_id", "score", "face_id"), f)) for f in files],
        }
    }


if sys.argv[1] == "analyze":
    hello()
    sys.stdin.readline()
elif sys.argv[1] == "serve":
    hello(ready=True)
    for raw in sys.stdin:
        msg = json.loads(raw)
        if msg.get("t") == "cancel":
            break
        out(t="reply", id=msg["id"], **answer(msg["method"], msg["params"]))
out(t="result")
out(t="bye", status="done", elapsed_s=0.1)
"#;

/// The commands the fake worker ran, in order.
pub fn fake_ran(t: &Temp) -> Vec<String> {
    std::fs::read_to_string(t.0.join("ran.txt"))
        .unwrap_or_default()
        .lines()
        .map(|l| l.trim().to_owned())
        .collect()
}

/// The whole command lines the fake worker ran, in order, without the quotes cmd.exe needs round JSON.
pub fn fake_args(t: &Temp) -> Vec<String> {
    std::fs::read_to_string(t.0.join("args.txt"))
        .unwrap_or_default()
        .lines()
        .map(|l| l.trim().replace('"', ""))
        .collect()
}

/// Writes a made-up grey JPEG `size` pixels square at `path` (a thumbnail or a crop).
pub fn write_jpeg(path: &Path, size: u32) {
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    image::RgbImage::from_pixel(size, size, image::Rgb([128, 128, 128]))
        .save_with_format(path, image::ImageFormat::Jpeg)
        .unwrap();
}

fn toml_str(p: &Path) -> String {
    format!("'{}'", p.display())
}

pub fn make(name: &str) -> (Temp, Parts) {
    let dir = std::env::temp_dir().join(format!("pmm-ui-test-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let t = Temp(dir);
    let (data, nas) = (t.data(), t.nas());
    let shoot = nas.join("Pre").join("撮影");
    std::fs::create_dir_all(&shoot).unwrap();
    std::fs::create_dir_all(nas.join("人物別").join("山田")).unwrap();
    std::fs::create_dir_all(&data).unwrap();
    for f in ["a.jpg", "b.jpg", "a.jpg.xmp", "Thumbs.db"] {
        std::fs::write(shoot.join(f), f).unwrap();
    }
    std::fs::write(
        data.join("pmm.toml"),
        format!(
            "[[roots]]\nname = \"人物別\"\npath = {}\nkind = \"person\"\n\n[[roots]]\nname = \"Pre\"\npath = {}\nkind = \"unsorted\"\n",
            toml_str(&nas.join("人物別")),
            toml_str(&nas.join("Pre")),
        ),
    )
    .unwrap();
    let mut c = Connection::open(data.join(pmm_db::DB_NAME)).unwrap();
    pmm_db::create_schema(&mut c).unwrap();
    c.execute_batch(
        "INSERT INTO worker_runs (id, command, args_json, started_at, status) VALUES (1, 'demo', '{}', 't', 'done');
         INSERT INTO persons (id, name, created_at) VALUES (1, '山田', 't');
         INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES ('人物別', '山田', 'person', 1, 1);
         INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
             (1, 'Pre', '撮影\\a.jpg', 'image', 'done'),
             (2, 'Pre', '撮影\\b.jpg', 'image', 'done'),
             (3, 'Pre', '撮影\\a.jpg.xmp', 'sidecar', 'pending');
         UPDATE files SET parent_id = 1 WHERE id = 3;
         INSERT INTO match_candidates VALUES (1, 1, 1, 0.8, 'face', NULL, NULL, 1), (2, 1, 1, 0.8, 'face', NULL, NULL, 1);",
    )
    .unwrap();
    drop(c);
    let parts = session::open(&data, false, None).unwrap();
    (t, parts)
}

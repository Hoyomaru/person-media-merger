//! The 「検索」 screen (design doc 4.5, 6.3; M4 plan 4.11): a picture or a video dropped on it (or pasted with `Ctrl+V`)
//! gives the faces in it; the one chosen gives the persons and the files most like it. Files of the same content as
//! the given one come first, before any face is chosen. When there is one face only, it is chosen at once.
//!
//! The resident `pmm-worker serve` answers ([`Serve`]). It is given a copy in `search_tmp` of the data_dir
//! ([`TempCopy`]), removed once it answered; the dropped file itself is only read. While a GPU job runs or waits
//! nothing is copied, and the screen says which job it is.
//!
//! Keys: `Ctrl+V` pastes, `←` `→` choose a face, `↑` `↓` a person, `Enter` shows the person on 人物, `O` shows the
//! clicked file in Explorer.

use std::collections::HashMap;
use std::io::Write;
use std::ops::Range;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use base64::Engine;
use gpui::{
    App, ClipboardEntry, ClipboardItem, Context, DragMoveEvent, Entity, ExternalPaths, FocusHandle,
    Focusable, ImageFormat, KeyDownEvent, PlatformInput, RenderImage, ScrollHandle, ScrollStrategy,
    Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};
use gpui_kit::component::scroll::ScrollableElement;
use serde::Deserialize;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};

use pmm_db::search::Place;
use pmm_media::thumb::decode_jpeg;
use pmm_worker_client::{ServeError, Server};

use crate::everyone::{Everyone, called, find, open_in_explorer, person_row};
use crate::faces::{FaceCache, face_box};
use crate::session::Session;
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, Section, ThumbGrid};

/// The folder of the copies, in the data_dir.
pub const TMP_DIR: &str = "search_tmp";
/// The most persons, and the most files, asked for.
const TOP_K: usize = 100;
/// A video's fingerprint, or a picture's hash.
const SAME_TIMEOUT: Duration = Duration::from_secs(120);
/// The first time it loads the models, on the CPU when the GPU fails.
const FACES_TIMEOUT: Duration = Duration::from_secs(600);
/// The first time it reads every face there is.
const SEARCH_TIMEOUT: Duration = Duration::from_secs(300);
const FACE_SHOWN: f32 = 96.;
/// The side the worker makes the faces' pictures with.
const FACE_PX: u32 = 128;

/// What is searched with.
enum Source {
    File(PathBuf),
    /// a pasted picture
    Bytes(Vec<u8>),
}

/// The copy the worker reads. Dropping it removes it.
struct TempCopy(PathBuf);

impl TempCopy {
    fn make(dir: &Path, source: &Source, ext: &str) -> std::io::Result<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        std::fs::create_dir_all(dir)?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_nanos());
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let path = dir.join(format!("{now}-{n}{ext}"));
        let mut to = std::fs::File::create_new(&path)?;
        // from here on what is there goes, also when it cannot be written to the end
        let copy = TempCopy(path);
        match source {
            // the bytes only: with fs::copy a read-only file's copy could not be removed
            Source::File(p) => {
                std::io::copy(&mut std::fs::File::open(p)?, &mut to)?;
            }
            Source::Bytes(b) => to.write_all(b)?,
        }
        Ok(copy)
    }

    fn params(&self) -> Value {
        json!({"path": self.0.display().to_string()})
    }
}

impl Drop for TempCopy {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

#[derive(Deserialize)]
struct SameReply {
    file_ids: Vec<i64>,
}

#[derive(Deserialize)]
struct FacesReply {
    handle: i64,
    faces: Vec<FaceReply>,
}

#[derive(Deserialize)]
struct FaceReply {
    idx: i64,
    crop_jpeg_b64: String,
}

#[derive(Deserialize)]
struct SearchReply {
    persons: Vec<PersonHit>,
    files: Vec<FileHit>,
}

/// A person like the chosen face.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct PersonHit {
    pub person_id: i64,
    pub score: f64,
    /// how many of their faces are alike enough
    pub n_matched: i64,
    /// the most alike of their faces
    pub face_id: i64,
}

/// A file with a face like the chosen one.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct FileHit {
    pub file_id: i64,
    pub score: f64,
}

/// Asks `serve` and reads its answer. Err: what the screen says.
fn ask<T: DeserializeOwned>(
    server: &Server,
    method: &str,
    params: Value,
    timeout: Duration,
) -> Result<T, String> {
    let got = server
        .request(method, params, timeout)
        .map_err(|e: ServeError| e.message())?;
    serde_json::from_value(Value::Object(got))
        .map_err(|e| format!("検索のワーカーの答えを読めません: {e}"))
}

/// A face found in what was given.
struct Face {
    idx: i64,
    image: Option<Arc<RenderImage>>,
}

fn face(f: FaceReply) -> Face {
    let jpeg = base64::engine::general_purpose::STANDARD.decode(&f.crop_jpeg_b64);
    let frame = jpeg.ok().and_then(|b| decode_jpeg(&b, FACE_PX));
    Face {
        idx: f.idx,
        image: frame.map(|(frame, _)| Arc::new(RenderImage::new(vec![frame]))),
    }
}

/// The extension of a pasted picture; `None`: a kind the worker does not read.
fn pasted_ext(f: ImageFormat) -> Option<&'static str> {
    Some(match f {
        ImageFormat::Png => ".png",
        ImageFormat::Jpeg => ".jpg",
        ImageFormat::Webp => ".webp",
        ImageFormat::Gif => ".gif",
        ImageFormat::Bmp => ".bmp",
        ImageFormat::Tiff => ".tiff",
        _ => return None,
    })
}

pub struct SearchScreen {
    session: Entity<Session>,
    everyone: Entity<Everyone>,
    faces: Entity<FaceCache>,
    pub grid: Entity<ThumbGrid>,
    /// raised with every request: the answer to an older one is dropped
    round: u64,
    /// what is searched with, by name
    name: Option<String>,
    /// what the worker is asked now
    doing: Option<&'static str>,
    error: Option<String>,
    same: Vec<i64>,
    /// `serve`'s number of the faces found, and them; `None`: not found yet
    found: Option<(i64, Vec<Face>)>,
    chosen: Option<usize>,
    /// what is like the chosen face; `None`: not known yet
    hits: Option<(Vec<PersonHit>, Vec<FileHit>)>,
    /// where the files of `same` and `hits` are now
    places: HashMap<i64, Place>,
    /// the chosen person's row
    row: usize,
    /// face pictures no longer shown, still to leave the GPU
    leaving: Vec<Arc<RenderImage>>,
    generation: u64,
    scroll: UniformListScrollHandle,
    faces_scroll: ScrollHandle,
    focus: FocusHandle,
    /// what `O` asked Explorer to show last
    pub opened: Option<PathBuf>,
    _subs: Vec<Subscription>,
}

impl SearchScreen {
    pub fn new(
        session: Entity<Session>,
        everyone: Entity<Everyone>,
        cx: &mut Context<Self>,
    ) -> Self {
        let data_dir = session.read(cx).data_dir.clone();
        // copies a crash left behind; listed now, so none made from now on is among them
        let left: Vec<PathBuf> = std::fs::read_dir(data_dir.join(TMP_DIR))
            .map(|d| d.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        if !left.is_empty() {
            cx.background_executor()
                .spawn(async move {
                    for p in left {
                        let _ = std::fs::remove_file(p);
                    }
                })
                .detach();
        }
        let grid = cx.new(|cx| {
            let mut g = ThumbGrid::new(
                0,
                Arc::new(move |id| pmm_media::face::thumb_path(&data_dir, i64::from(id))),
                cx,
            );
            g.set_number_keys(false);
            g
        });
        let faces = everyone.read(cx).faces.clone();
        let mut pictures = session.read(cx).pictures;
        let subs = vec![
            cx.observe(&session, move |this: &mut Self, s, cx| {
                let (p, g) = (s.read(cx).pictures, s.read(cx).generation);
                if p != pictures {
                    pictures = p;
                    this.grid.update(cx, |g, cx| g.retry_missing(cx));
                }
                if g != this.generation {
                    // the files may have moved
                    this.generation = g;
                    this.put_files(true, cx);
                }
                cx.notify();
            }),
            cx.observe(&everyone, |_, _, cx| cx.notify()),
            cx.observe(&faces, |_, _, cx| cx.notify()),
            // the clicked file's path is below the grid
            cx.observe(&grid, |_, _, cx| cx.notify()),
            cx.subscribe(&grid, |this: &mut Self, _, ev: &GridEvent, cx| match ev {
                GridEvent::Missing(files) => this.thumbs_missing(files, cx),
                GridEvent::TitleClicked(_) => {}
            }),
        ];
        SearchScreen {
            generation: session.read(cx).generation,
            session,
            everyone,
            faces,
            grid,
            round: 0,
            name: None,
            doing: None,
            error: None,
            same: Vec::new(),
            found: None,
            chosen: None,
            hits: None,
            places: HashMap::new(),
            row: 0,
            leaving: Vec::new(),
            scroll: UniformListScrollHandle::new(),
            faces_scroll: ScrollHandle::new(),
            focus: cx.focus_handle(),
            opened: None,
            _subs: subs,
        }
    }

    /// What the worker is asked now.
    pub fn doing(&self) -> Option<&'static str> {
        self.doing
    }

    pub fn error(&self) -> Option<&str> {
        self.error.as_deref()
    }

    /// How many faces were found (`None`: not known), and which one is chosen.
    pub fn faces(&self) -> (Option<usize>, Option<usize>) {
        (self.found.as_ref().map(|(_, f)| f.len()), self.chosen)
    }

    /// The persons like the chosen face, the most alike first.
    pub fn persons(&self) -> &[PersonHit] {
        self.hits.as_ref().map_or(&[], |(p, _)| p)
    }

    fn fail(&mut self, why: String, cx: &mut Context<Self>) {
        self.doing = None;
        self.error = Some(why);
        cx.notify();
    }

    /// Forgets what was found before.
    fn clear(&mut self, cx: &mut Context<Self>) {
        self.round += 1;
        self.name = None;
        self.doing = None;
        self.error = None;
        self.same.clear();
        let old = self.found.take().map(|(_, f)| f).unwrap_or_default();
        self.leaving.extend(old.into_iter().filter_map(|f| f.image));
        self.chosen = None;
        self.hits = None;
        self.row = 0;
        self.put_files(false, cx);
        cx.notify();
    }

    /// Files dropped on the screen, or pasted: the first one is searched with.
    pub fn give_files(&mut self, paths: &[PathBuf], cx: &mut Context<Self>) {
        let Some(path) = paths.first() else {
            return;
        };
        // Explorer gives short names for long paths
        let path = pmm_shell::long_path::long_path(path);
        self.clear(cx);
        let ext = path.extension().map_or(String::new(), |e| {
            format!(".{}", e.to_string_lossy().to_lowercase())
        });
        let media = &self.session.read(cx).settings.media;
        if !media.image_exts.contains(&ext) && !media.video_exts.contains(&ext) {
            self.fail("画像か動画のファイルを落としてください".into(), cx);
            return;
        }
        let name = path
            .file_name()
            .map_or(String::new(), |n| n.to_string_lossy().into_owned());
        let name = if paths.len() > 1 {
            format!("{name}（{} 個のうち最初の 1 つ）", paths.len())
        } else {
            name
        };
        self.start(name, Source::File(path), ext, cx);
    }

    /// `Ctrl+V`: the file copied in Explorer, or else the picture in the clipboard.
    pub fn paste(&mut self, cx: &mut Context<Self>) {
        let entries: Vec<ClipboardEntry> = cx
            .read_from_clipboard()
            .map(|c: ClipboardItem| c.into_entries().collect())
            .unwrap_or_default();
        let files = entries.iter().find_map(|e| match e {
            ClipboardEntry::ExternalPaths(p) if !p.paths().is_empty() => Some(p.paths().to_vec()),
            _ => None,
        });
        if let Some(files) = files {
            self.give_files(&files, cx);
            return;
        }
        let image = entries.into_iter().find_map(|e| match e {
            ClipboardEntry::Image(i) => Some(i),
            _ => None,
        });
        self.clear(cx);
        match image.map(|i| (pasted_ext(i.format), i.bytes)) {
            Some((Some(ext), bytes)) => {
                self.start(
                    "貼り付けた画像".into(),
                    Source::Bytes(bytes),
                    ext.into(),
                    cx,
                );
            }
            Some((None, _)) => self.fail("この形式の画像では探せません".into(), cx),
            None => self.fail(
                "貼り付けられる画像がありません。画像かファイルをコピーしてから Ctrl+V を押してください"
                    .into(),
                cx,
            ),
        }
    }

    /// Finds the files of the same content, then the faces.
    fn start(&mut self, name: String, source: Source, ext: String, cx: &mut Context<Self>) {
        let serve = match self.session.read(cx).serve() {
            Ok(s) => s,
            Err(why) => {
                self.fail(why, cx);
                return;
            }
        };
        self.name = Some(name);
        self.doing = Some("同じ中身のファイルを探しています…");
        let round = self.round;
        let dir = self.session.read(cx).data_dir.join(TMP_DIR);
        let same = cx.background_executor().spawn(async move {
            // the worker first: nothing is copied while it cannot answer
            let server = serve.server().map_err(|e| e.message())?;
            let copy = TempCopy::make(&dir, &source, &ext)
                .map_err(|e| format!("ファイルを読めません: {e}"))?;
            let got: SameReply = ask(&server, "same_content", copy.params(), SAME_TIMEOUT)?;
            Ok::<_, String>((server, copy, got.file_ids))
        });
        cx.spawn(async move |this, cx| {
            let got = same.await;
            let going = this.update(cx, |s, cx| {
                if s.round != round {
                    return None;
                }
                match got {
                    Ok((server, copy, same)) => {
                        s.same = same;
                        s.doing = Some("顔を探しています…");
                        s.put_files(false, cx);
                        cx.notify();
                        Some((server, copy))
                    }
                    Err(why) => {
                        s.fail(why, cx);
                        None
                    }
                }
            });
            let Ok(Some((server, copy))) = going else {
                return;
            };
            let faces = cx.background_executor().spawn(async move {
                let got = ask::<FacesReply>(&server, "extract_faces", copy.params(), FACES_TIMEOUT);
                drop(copy);
                got.map(|r| (r.handle, r.faces.into_iter().map(face).collect::<Vec<_>>()))
            });
            let got = faces.await;
            let _ = this.update(cx, |s, cx| {
                if s.round != round {
                    return;
                }
                match got {
                    Ok(found) => {
                        let one = found.1.len() == 1;
                        s.doing = None;
                        s.found = Some(found);
                        if one {
                            s.choose(0, cx);
                        }
                        cx.notify();
                    }
                    Err(why) => s.fail(why, cx),
                }
            });
        })
        .detach();
    }

    /// Chooses face `at` and finds who and what is like it.
    pub fn choose(&mut self, at: usize, cx: &mut Context<Self>) {
        let Some((handle, idx)) = self
            .found
            .as_ref()
            .and_then(|(h, f)| Some((*h, f.get(at)?.idx)))
        else {
            return;
        };
        if self.chosen == Some(at) && self.error.is_none() {
            return;
        }
        self.round += 1;
        self.chosen = Some(at);
        self.error = None;
        self.hits = None;
        self.row = 0;
        self.put_files(false, cx);
        let s = self.session.read(cx);
        // the lowest a merge candidate is shown at (as the old pmm's search)
        let floor = s.settings.people.review_threshold;
        let serve = match s.serve() {
            Ok(s) => s,
            Err(why) => {
                self.fail(why, cx);
                return;
            }
        };
        self.doing = Some("似ている人物とファイルを探しています…");
        cx.notify();
        let round = self.round;
        let work = cx.background_executor().spawn(async move {
            let server = serve.server().map_err(|e| e.message())?;
            let params = json!({"handle": handle, "face_idx": idx, "top_k": TOP_K, "floor": floor});
            ask::<SearchReply>(&server, "search", params, SEARCH_TIMEOUT)
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                if s.round != round {
                    return;
                }
                match got {
                    Ok(r) => {
                        s.doing = None;
                        s.hits = Some((r.persons, r.files));
                        s.put_files(false, cx);
                        cx.notify();
                    }
                    Err(why) => s.fail(why, cx),
                }
            });
        })
        .detach();
    }

    fn step_face(&mut self, by: isize, cx: &mut Context<Self>) {
        let Some(last) = self.faces().0.and_then(|n| n.checked_sub(1)) else {
            return;
        };
        let at = self
            .chosen
            .map_or(0, |c| c.saturating_add_signed(by).min(last));
        self.choose(at, cx);
    }

    /// Chooses the person in `row`.
    pub fn select(&mut self, row: usize, cx: &mut Context<Self>) {
        if row < self.persons().len() {
            self.row = row;
            self.scroll.scroll_to_item(row, ScrollStrategy::Nearest);
            cx.notify();
        }
    }

    fn step(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(last) = self.persons().len().checked_sub(1) {
            self.select(self.row.saturating_add_signed(by).min(last), cx);
        }
    }

    /// `Enter`: the chosen person on 人物.
    pub fn open_person(&mut self, cx: &mut Context<Self>) {
        if let Some(id) = self.persons().get(self.row).map(|p| p.person_id) {
            self.session.update(cx, |s, cx| s.open_person(id, cx));
        }
    }

    /// The clicked file.
    pub fn file(&self, cx: &App) -> Option<&Place> {
        let g = self.grid.read(cx);
        if g.selected_items().is_empty() {
            return None;
        }
        self.places.get(&i64::from(g.item(g.cursor())?))
    }

    /// `O`: the clicked file in its folder, in Explorer.
    pub fn open_file(&mut self, cx: &mut Context<Self>) {
        if let Some((root, rel)) = self.file(cx).map(|f| (f.root.clone(), f.rel_path.clone())) {
            self.opened = open_in_explorer(&self.session, &root, &rel, true, cx);
        }
    }

    /// Puts the files in the grid: those of the same content, then those like the chosen face. Those no longer there
    /// are left out. `again`: the same ones, read again.
    fn put_files(&mut self, again: bool, cx: &mut Context<Self>) {
        let alike = self.hits.as_ref().map_or(&[][..], |(_, f)| f);
        let ids: Vec<i64> = self
            .same
            .iter()
            .copied()
            .chain(alike.iter().map(|f| f.file_id))
            .collect();
        if again && ids.is_empty() {
            return;
        }
        let ro = self.session.read(cx).ro();
        let places = pmm_db::search::places(&ro.lock().unwrap(), &ids);
        self.places = match places {
            Ok(p) => p.into_iter().map(|p| (p.id, p)).collect(),
            Err(e) => {
                self.error = Some(format!("DB を読めません: {e}"));
                HashMap::new()
            }
        };
        let (mut items, mut badges, mut sections) = (Vec::new(), Vec::new(), Vec::new());
        let same = self.same.iter().filter(|f| self.places.contains_key(f));
        for f in same {
            items.push(*f as u32);
            badges.push(None); // the title says it
        }
        if !items.is_empty() {
            sections.push(Section::new("同じ中身のファイル", 0));
        }
        let start = items.len();
        for f in alike {
            if self.places.contains_key(&f.file_id) && !self.same.contains(&f.file_id) {
                items.push(f.file_id as u32);
                badges.push(Some(Badge {
                    text: format!("{:.2}", f.score).into(),
                    color: theme::text(),
                    framed: false,
                }));
            }
        }
        if items.len() > start {
            sections.push(Section::new("似ている顔のあるファイル", start));
        }
        self.grid.update(cx, |g, cx| {
            if again {
                g.replace_sections(items, badges, sections, cx);
            } else {
                g.set_sections(items, badges, sections, cx);
            }
        });
    }

    /// Asks `thumbs` for the files without a thumbnail that were not analysed.
    fn thumbs_missing(&mut self, files: &[u32], cx: &mut Context<Self>) {
        let wanted: Vec<i64> = files
            .iter()
            .map(|f| i64::from(*f))
            .filter(|f| self.places.get(f).is_some_and(|p| !p.analysed))
            .collect();
        if !wanted.is_empty() {
            self.session.update(cx, |s, cx| s.ask_thumbs(wanted, cx));
        }
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.alt {
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (true, "v") => self.paste(cx),
            (true, _) => return,
            (_, "left") => self.step_face(-1, cx),
            (_, "right") => self.step_face(1, cx),
            (_, "up") => self.step(-1, cx),
            (_, "down") => self.step(1, cx),
            (_, "enter") => self.open_person(cx),
            (_, "o") => self.open_file(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        _: &mut Window,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        let roster = self.everyone.read(cx).roster.clone();
        let hits: Vec<(usize, PersonHit)> = range
            .filter_map(|row| Some((row, self.persons().get(row)?.clone())))
            .collect();
        self.faces
            .update(cx, |f, cx| f.want(hits.iter().map(|(_, h)| h.face_id), cx));
        hits.into_iter()
            .map(|(row, h)| {
                let Some(p) = find(&roster, h.person_id) else {
                    // everyone is still being read
                    return div()
                        .p_2()
                        .text_sm()
                        .child(format!("{}　{:.2}", called(&roster, h.person_id), h.score))
                        .into_any_element();
                };
                let image = self.faces.read(cx).get(h.face_id);
                let right = div().child(format!("{:.2}", h.score)).child(
                    div()
                        .text_color(theme::dim())
                        .child(format!("似た顔 {}", h.n_matched)),
                );
                person_row(row, p, image, self.row == row, right)
                    .on_click(cx.listener(move |this, _, window, cx| {
                        window.focus(&this.focus, cx);
                        this.select(row, cx);
                    }))
                    .into_any_element()
            })
            .collect()
    }

    fn face_strip(&self, cx: &mut Context<Self>) -> Option<gpui::AnyElement> {
        let (_, faces) = self.found.as_ref().filter(|(_, f)| !f.is_empty())?;
        let boxes: Vec<_> = faces
            .iter()
            .enumerate()
            .map(|(i, f)| {
                let on = self.chosen == Some(i);
                div()
                    .id(("search-face", i))
                    .flex_none()
                    .border_2()
                    .border_color(if on { theme::accent() } else { theme::bg() })
                    .cursor_pointer()
                    .child(face_box(f.image.clone(), FACE_SHOWN))
                    .on_click(cx.listener(move |this, _, window, cx| {
                        window.focus(&this.focus, cx);
                        this.choose(i, cx);
                    }))
            })
            .collect();
        Some(
            div()
                .flex_none()
                .relative()
                .child(
                    div()
                        .id("search-faces")
                        .max_h(px(FACE_SHOWN * 2. + 24.))
                        .overflow_y_scroll()
                        .track_scroll(&self.faces_scroll)
                        .pl_2()
                        .pr(px(theme::SCROLLBAR))
                        .pb_2()
                        .flex()
                        .flex_row()
                        .flex_wrap()
                        .gap_1()
                        .children(boxes),
                )
                .vertical_scrollbar(&self.faces_scroll)
                .into_any_element(),
        )
    }

    /// The line that says how far it got.
    fn state_line(&self) -> (String, gpui::Rgba) {
        if let Some(e) = &self.error {
            return (e.clone(), theme::bad());
        }
        if let Some(d) = self.doing {
            return (d.into(), theme::accent());
        }
        let n = match self.faces() {
            (None, _) => {
                return (
                    "画像か動画をここに落とすか、貼り付けてください".into(),
                    theme::dim(),
                );
            }
            (Some(0), _) => return ("顔が見つかりませんでした".into(), theme::warn()),
            (Some(n), None) => {
                return (
                    format!("顔が {n} 個あります。探す顔を選んでください（← → かクリック）"),
                    theme::text(),
                );
            }
            (Some(n), Some(_)) => n,
        };
        let line = match &self.hits {
            Some((p, f)) if p.is_empty() && f.is_empty() => {
                "似ている人物もファイルもありません".into()
            }
            Some((p, f)) => format!(
                "顔 {n} 個　似ている人物 {} 人・ファイル {} 件",
                p.len(),
                f.len()
            ),
            None => String::new(),
        };
        (line, theme::text())
    }
}

impl Focusable for SearchScreen {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for SearchScreen {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        for image in self.leaving.drain(..) {
            // an image the renderer no longer knows needs nothing more
            let _ = window.drop_image(image);
        }
        let (line, color) = self.state_line();
        let someone = !self.persons().is_empty();
        let file = self
            .file(cx)
            .map(|f| pmm_core::paths::join(&f.root, &f.rel_path));
        let strip = self.face_strip(cx);
        // nothing was given yet: no empty lists, and no buttons for what is in them
        let begun = self.name.is_some();
        let buttons = div()
            .flex()
            .flex_row()
            .flex_wrap()
            .gap_2()
            .px_2()
            .pb_1()
            .child(theme::button(
                "search-paste",
                "貼り付けて探す",
                true,
                cx.listener(|s, _, _, cx| s.paste(cx)),
            ))
            .when(begun, |d| {
                d.child(theme::button(
                    "search-person",
                    "人物を開く",
                    someone,
                    cx.listener(|s, _, _, cx| s.open_person(cx)),
                ))
                .child(theme::button(
                    "search-file",
                    "ファイルをエクスプローラーで開く",
                    file.is_some(),
                    cx.listener(|s, _, _, cx| s.open_file(cx)),
                ))
            });
        let list = div()
            .w(px(340.))
            .h_full()
            .flex_none()
            .border_r_1()
            .border_color(theme::line())
            .when(someone, |d| {
                d.child(
                    uniform_list(
                        "search-persons",
                        self.persons().len(),
                        cx.processor(|this, range: Range<usize>, window, cx| {
                            this.render_rows(range, window, cx)
                        }),
                    )
                    .track_scroll(&self.scroll)
                    .size_full(),
                )
            })
            .relative()
            .vertical_scrollbar(&self.scroll);
        div()
            .id("search")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .on_drag_move(
                cx.listener(|_, ev: &DragMoveEvent<ExternalPaths>, window, cx| {
                    // GPUI drops nothing while the last input was a key (Ctrl+7, say), and a drag from Explorer
                    // does not count as the mouse: a mouse move does
                    if window.last_input_was_keyboard() {
                        let moved = ev.event.clone();
                        window.defer(cx, move |window, cx| {
                            window.dispatch_event(PlatformInput::MouseMove(moved), cx);
                        });
                    }
                }),
            )
            .drag_over::<ExternalPaths>(|style, _, _, _| style.bg(theme::selected()))
            .on_drop(cx.listener(|this, paths: &ExternalPaths, window, cx| {
                window.focus(&this.focus, cx);
                this.give_files(paths.paths(), cx);
            }))
            .size_full()
            .flex()
            .flex_col()
            .child(
                div()
                    .flex()
                    .flex_row()
                    .gap_3()
                    .p_2()
                    .text_sm()
                    .when_some(self.name.clone(), |d, n| {
                        d.child(div().min_w_0().truncate().child(n))
                    })
                    .child(div().text_color(color).child(line)),
            )
            .child(buttons)
            .children(strip)
            .when(!begun, |d| d.child(div().flex_1()))
            .when(begun, |d| {
                d.child(
                    div()
                        .flex_1()
                        .min_h_0()
                        .flex()
                        .flex_row()
                        .border_t_1()
                        .border_color(theme::line())
                        .child(list)
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .h_full()
                                .flex()
                                .flex_col()
                                .child(div().flex_1().min_h_0().child(self.grid.clone()))
                                .when_some(file, |d, path| {
                                    d.child(
                                        div()
                                            .p_1()
                                            .border_t_1()
                                            .border_color(theme::line())
                                            .text_xs()
                                            .truncate()
                                            .child(path),
                                    )
                                }),
                        ),
                )
            })
            .child(theme::key_hints(&[
                ("Ctrl+V", "貼り付けた画像で探す"),
                ("←→", "顔"),
                ("↑↓", "人物"),
                ("Enter", "人物を開く"),
                ("O", "ファイルをエクスプローラーで開く"),
                ("Ctrl+ホイール", "サムネの大きさ"),
            ]))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_copy_is_removed_when_dropped_also_of_a_read_only_file() {
        let dir = std::env::temp_dir().join(format!("pmm-ui-test-copy-{}", std::process::id()));
        let _t = crate::test_support::Temp(dir.clone());
        std::fs::create_dir_all(&dir).unwrap();
        let from = dir.join("元.jpg");
        std::fs::write(&from, b"abc").unwrap();
        let read_only = |on: bool| {
            let mut p = std::fs::metadata(&from).unwrap().permissions();
            p.set_readonly(on);
            std::fs::set_permissions(&from, p).unwrap();
        };
        read_only(true);
        let tmp = dir.join(TMP_DIR);
        let copy = TempCopy::make(&tmp, &Source::File(from.clone()), ".jpg").unwrap();
        assert_eq!(std::fs::read(&copy.0).unwrap(), b"abc");
        assert_eq!(copy.0.extension().unwrap(), "jpg");
        drop(copy);
        // a file that cannot be read leaves nothing behind either
        assert!(TempCopy::make(&tmp, &Source::File(dir.join("無い.jpg")), ".jpg").is_err());
        assert_eq!(std::fs::read_dir(&tmp).unwrap().count(), 0);
        assert_eq!(std::fs::read(&from).unwrap(), b"abc");
        read_only(false);
    }
}

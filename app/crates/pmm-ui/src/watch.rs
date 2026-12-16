//! The watch window (design doc 6.3, M1 plan 1.15): always on top, small, it follows the foreground Explorer
//! window. Inside a sorting place (an `unsorted` root or a `sort` folder) it shows the folder's (or the
//! selection's) candidates, three persons with faces; outside it only says so.
//!
//! Keys while it has the focus: `1` `2` `3` move to that candidate, `N` opens the next folder with a candidate
//! in Explorer, `Ctrl+Z` takes back the move just made. A move says what it did in one line, with
//! 「元に戻す」 for a few seconds.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, ImageSource, KeyDownEvent, ObjectFit,
    RenderImage, StyledImage, Subscription, Window, div, img, prelude::*, px, rgb,
};

use pmm_domain::lookup::Cand;
use pmm_domain::sorting::{View, ViewKind};
use pmm_media::face::{FACE_PX, Face, Source, face_from_thumb, thumb_path};
use pmm_shell::Reading;

use crate::explorer_feed::ExplorerFeed;
use crate::session::Session;
use crate::theme;

/// The window's title (the tools find it by it).
pub const TITLE: &str = "pmm 小窓";
/// Its entry in the window store.
pub const STORE_NAME: &str = "watch";
/// The size it opens at the first time.
pub const SIZE: (f32, f32) = (240., 400.);
const FACE_SHOWN: f32 = 44.;
const TICK: Duration = Duration::from_millis(100);

pub struct WatchWindow {
    session: Entity<Session>,
    feed: Option<ExplorerFeed>,
    reading: Option<Reading>,
    view: View,
    generation: u64,
    /// `None`: not on the thumbnail (or not read yet); a grey square is shown
    faces: HashMap<i64, Option<Arc<RenderImage>>>,
    asked: HashSet<i64>,
    /// the folder `N` asked Explorer to open last
    pub navigated: Option<String>,
    offer_shown: bool,
    focus: FocusHandle,
    _subs: Vec<Subscription>,
}

impl WatchWindow {
    pub fn new(
        session: Entity<Session>,
        feed: Option<ExplorerFeed>,
        cx: &mut Context<Self>,
    ) -> Self {
        let sub = cx.observe(&session, |this: &mut Self, s, cx| {
            let generation = s.read(cx).generation;
            if generation != this.generation {
                this.generation = generation;
                this.refresh(cx);
            }
            cx.notify();
        });
        cx.spawn(async move |this, cx| {
            let mut seen = 0;
            loop {
                cx.background_executor().timer(TICK).await;
                let alive = this.update(cx, |w, cx| {
                    if let Some(f) = &w.feed
                        && f.version() != seen
                    {
                        seen = f.version();
                        let r = f.reading();
                        w.set_reading(r, cx);
                    }
                    // 「元に戻す」 goes after a few seconds
                    let offer = w.session.read(cx).undo_offer().is_some();
                    if offer != w.offer_shown {
                        w.offer_shown = offer;
                        cx.notify();
                    }
                });
                if alive.is_err() {
                    break;
                }
            }
        })
        .detach();
        let generation = session.read(cx).generation;
        WatchWindow {
            session,
            feed,
            reading: None,
            view: outside_view(),
            generation,
            faces: HashMap::new(),
            asked: HashSet::new(),
            navigated: None,
            offer_shown: false,
            focus: cx.focus_handle(),
            _subs: vec![sub],
        }
    }

    /// Takes the keyboard focus now and every time the window comes to the front (a click on the
    /// title bar, Alt+Tab), so `1` `2` `3` `N` and Ctrl+Z work without a click inside first.
    pub fn focus_when_active(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        window.focus(&self.focus, cx);
        let sub = cx.observe_window_activation(window, |this, window, cx| {
            if window.is_window_active() {
                window.focus(&this.focus, cx);
            }
        });
        self._subs.push(sub);
    }

    /// Keeps a subscription as long as the window (e.g. the one that remembers its position).
    pub fn keep(&mut self, sub: Option<Subscription>) {
        self._subs.extend(sub);
    }

    pub fn view(&self) -> &View {
        &self.view
    }

    /// What Explorer shows now (the feed calls it; tests call it directly).
    pub fn set_reading(&mut self, reading: Option<Reading>, cx: &mut Context<Self>) {
        if reading.is_none() || reading == self.reading {
            return;
        }
        self.reading = reading;
        self.refresh(cx);
    }

    fn refresh(&mut self, cx: &mut Context<Self>) {
        let index = self.session.read(cx).index.clone();
        self.view = match &self.reading {
            Some(r) => index.view(r.folder.as_deref(), &r.selected),
            None => outside_view(),
        };
        let wanted: Vec<i64> = self
            .view
            .cands
            .iter()
            .flat_map(|c| [c.pre_face, c.ref_face])
            .flatten()
            .filter(|f| self.asked.insert(*f))
            .collect();
        if !wanted.is_empty() {
            self.load_faces(wanted, cx);
        }
        cx.notify();
    }

    fn load_faces(&mut self, ids: Vec<i64>, cx: &mut Context<Self>) {
        let s = self.session.read(cx);
        let ro = s.ro();
        let data_dir = s.data_dir.clone();
        let work = cx.background_executor().spawn(async move {
            ids.into_iter()
                .map(|id| {
                    let spot = pmm_db::sorting::face_spot(&ro.lock().unwrap(), id)
                        .ok()
                        .flatten();
                    let image = spot.and_then(|f| {
                        let face = Face {
                            source: if f.kind == "video" {
                                Source::Video {
                                    idx: f.frame_idx,
                                    frames: f.frames,
                                }
                            } else {
                                Source::Image
                            },
                            width: f.width.unwrap_or(0).max(0) as u32,
                            height: f.height.unwrap_or(0).max(0) as u32,
                            bbox: f.bbox,
                        };
                        let (frame, _) =
                            face_from_thumb(&thumb_path(&data_dir, f.file_id), &face, FACE_PX)?;
                        Some(Arc::new(RenderImage::new(vec![frame])))
                    });
                    (id, image)
                })
                .collect::<Vec<_>>()
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |w, cx| {
                w.faces.extend(got);
                cx.notify();
            });
        })
        .detach();
    }

    /// Moves the view's files to its `n`th candidate (0-based).
    pub fn move_to(&mut self, n: usize, cx: &mut Context<Self>) {
        // off during a scan (design doc 5.3), as the buttons are
        if self.view.kind != ViewKind::Ready || self.session.read(cx).moves_blocked().is_some() {
            return;
        }
        let Some(c) = self.view.cands.get(n) else {
            return;
        };
        let (files, person) = (self.view.files.clone(), c.person);
        self.session
            .update(cx, |s, cx| s.sort_move(files, person, cx));
    }

    /// Opens the next folder with a candidate in Explorer.
    pub fn next_folder(&mut self, cx: &mut Context<Self>) {
        let current = self.reading.as_ref().and_then(|r| r.folder.clone());
        let next = self.session.read(cx).index.next_folder(current.as_deref());
        if let Some(path) = next {
            if let Some(f) = &self.feed {
                f.navigate(&path);
            }
            self.navigated = Some(path);
            cx.notify();
        }
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        let offer = self.session.read(cx).undo_offer();
        if let Some(batch) = offer {
            self.session.update(cx, |s, cx| s.undo(batch, cx));
        }
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        match (k.modifiers.control, k.key.as_str()) {
            (false, "1" | "2" | "3") => {
                let n: usize = k.key.parse().unwrap_or(1);
                self.move_to(n - 1, cx);
            }
            (false, "n") => self.next_folder(cx),
            (true, "z") => self.undo_last(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    fn face(&self, id: Option<i64>) -> impl IntoElement {
        let image = id.and_then(|i| self.faces.get(&i).cloned().flatten());
        div()
            .size(px(FACE_SHOWN))
            .flex_none()
            .bg(rgb(0x3a3a3a))
            .when_some(image, |d, image| {
                d.child(
                    img(ImageSource::Render(image))
                        .size_full()
                        .object_fit(ObjectFit::Cover),
                )
            })
    }

    fn cand_row(
        &self,
        i: usize,
        c: &Cand<i64>,
        busy: bool,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let s = self.session.read(cx);
        let (name, has_dest) = match s.index.person(c.person) {
            Some(p) => (p.name.clone(), p.dest.is_some()),
            None => (format!("人物 {}", c.person), false),
        };
        let mut detail = vec![format!("{} 件", c.n_files)];
        if !c.level.label().is_empty() {
            detail.insert(0, c.level.label().to_owned());
        }
        if c.n_same > 0 {
            detail.push("同じファイルあり".to_owned());
        }
        if !has_dest {
            detail.push("移す先なし".to_owned());
        }
        let enabled = !busy && has_dest;
        div()
            .id(("cand", i))
            .flex()
            .flex_row()
            .items_center()
            .gap_1()
            .p_1()
            .rounded_sm()
            .when(enabled, |d| {
                d.cursor_pointer()
                    .hover(|h| h.bg(theme::selected()))
                    .on_click(cx.listener(move |w, _, _, cx| w.move_to(i, cx)))
            })
            .child(
                div()
                    .w(px(14.))
                    .text_color(if enabled {
                        theme::accent()
                    } else {
                        theme::dim()
                    })
                    .child((i + 1).to_string()),
            )
            .child(self.face(c.pre_face))
            .child(self.face(c.ref_face))
            .child(
                div()
                    .flex()
                    .flex_col()
                    .min_w_0()
                    .child(div().text_sm().child(name))
                    .child(
                        div()
                            .text_xs()
                            .text_color(theme::dim())
                            .child(detail.join(" · ")),
                    ),
            )
    }
}

/// What the window shows before Explorer is read.
fn outside_view() -> View {
    pmm_domain::sorting::SortIndex::default().view(None, &[])
}

impl Focusable for WatchWindow {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for WatchWindow {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let s = self.session.read(cx);
        let blocked = s.moves_blocked();
        let busy = blocked.is_some();
        // a move of our own shows its note; a scan says why the buttons are off
        let blocked = blocked.filter(|_| !s.busy);
        let real = s.moves_for_real();
        let offer = s.undo_offer();
        let note = s.note.clone();
        let feed_error = self.feed.as_ref().and_then(|f| f.error());
        let v = &self.view;
        let summary = match v.kind {
            ViewKind::Outside => String::new(),
            ViewKind::Empty => "ここに振り分けるファイルはありません".to_owned(),
            ViewKind::NotAnalysed => format!("{} 件はまだ解析していません", v.n_unanalysed),
            ViewKind::Ready => {
                let mut t = format!(
                    "{} 件（顔あり {}・顔なし {}",
                    v.files.len(),
                    v.n_face,
                    v.n_faceless
                );
                if v.n_unanalysed > 0 {
                    t.push_str(&format!("・未解析 {}", v.n_unanalysed));
                }
                t.push('）');
                if v.cands.is_empty() {
                    t.push_str(" 候補なし");
                } else if let Some(stale) = s.stale_candidates() {
                    t.push_str(&format!(" {stale}"));
                }
                t
            }
        };
        let cands: Vec<_> = v
            .cands
            .clone()
            .iter()
            .enumerate()
            .map(|(i, c)| self.cand_row(i, c, busy, cx).into_any_element())
            .collect();
        let has_next = self.session.read(cx).index.next_folder(None).is_some();
        div()
            .id("watch")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .bg(theme::bg())
            .text_color(theme::text())
            .child(
                div()
                    .px_2()
                    .pt_1()
                    .text_sm()
                    .text_color(if v.kind == ViewKind::Outside {
                        theme::dim()
                    } else {
                        theme::text()
                    })
                    .child(v.title.clone()),
            )
            .when(!summary.is_empty(), |d| {
                d.child(
                    div()
                        .px_2()
                        .text_xs()
                        .text_color(theme::dim())
                        .child(summary),
                )
            })
            .when(!real, |d| {
                d.child(
                    div()
                        .px_2()
                        .text_xs()
                        .text_color(theme::warn())
                        .child("ファイルは動かしません（計画だけ）"),
                )
            })
            .when_some(blocked, |d, why| {
                d.child(div().px_2().text_xs().text_color(theme::warn()).child(why))
            })
            .child(div().flex().flex_col().gap_1().p_1().children(cands))
            .child(div().flex_1())
            .when_some(note, |d, n| {
                d.child(
                    div()
                        .px_2()
                        .text_xs()
                        .text_color(if n.error { theme::bad() } else { theme::good() })
                        .child(n.text),
                )
            })
            .when_some(feed_error, |d, e| {
                d.child(div().px_2().text_xs().text_color(theme::bad()).child(e))
            })
            .child(
                div()
                    .flex()
                    .flex_row()
                    .gap_1()
                    .p_1()
                    .child(theme::button(
                        "next",
                        "次の候補フォルダ",
                        has_next,
                        cx.listener(|w, _, _, cx| w.next_folder(cx)),
                    ))
                    .when_some(offer, |d, _| {
                        d.child(theme::button(
                            "undo",
                            "元に戻す",
                            !busy,
                            cx.listener(|w, _, _, cx| w.undo_last(cx)),
                        ))
                    }),
            )
            .child(theme::key_hints(&[
                ("1 2 3", "移す"),
                ("N", "次"),
                ("Ctrl+Z", "戻す"),
            ]))
    }
}

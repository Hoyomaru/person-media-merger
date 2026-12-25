//! The watch window (design doc 6.3, M1 plan 1.15): always on top, small, it follows the foreground Explorer
//! window. Inside a sorting place (an `unsorted` root or a `sort` folder) it shows the folder's (or the
//! selection's) candidates, three persons with faces; outside it only says so, and in a folder whose role the
//! owner still has to decide (`needs_check`, M2 plan 2.14) it says that.
//!
//! Keys while it has the focus: `1` `2` `3` move to that candidate, `N` opens the next folder with a candidate
//! in Explorer, `M` (「メインで開く」) shows the same folder on the main window's 振り分け screen, `Ctrl+Z` takes
//! back the move just made (later, the newest operation still in effect, as on 「記録」). A move says what it did in one line, with 「元に戻す」 for a few seconds.
//!
//! Explorer goes from folder to folder by itself (to the one above when a move emptied the one open), so the files a
//! key moves can change under it: a held key does nothing, nor does one pressed right after ([`SwapGuard`]), and when
//! files of the folders below would go too, the key is asked for once more. What the reading is not sure of
//! ([`Unsure`]) moves nothing.

use std::time::Duration;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, Subscription, Window, div,
    prelude::*, px,
};

use pmm_domain::lookup::Cand;
use pmm_domain::sorting::{View, ViewKind};
use pmm_shell::{MAX_SELECTED, Reading, Unsure};

use crate::explorer_feed::ExplorerFeed;
use crate::faces::FaceCache;
use crate::keys::repeats;
use crate::session::{Session, SwapGuard, persons_of};
use crate::theme;

/// The window's title (the tools find it by it).
pub const TITLE: &str = "pmm 小窓";
/// Its entry in the window store.
pub const STORE_NAME: &str = "watch";
/// The size it opens at the first time.
pub const SIZE: (f32, f32) = (240., 400.);
const FACE_SHOWN: f32 = 44.;
/// How many faces stay read, besides those shown.
const FACES_KEPT: usize = 200;
const TICK: Duration = Duration::from_millis(100);

pub struct WatchWindow {
    session: Entity<Session>,
    feed: Option<ExplorerFeed>,
    reading: Option<Reading>,
    view: View,
    generation: u64,
    faces: Entity<FaceCache>,
    /// the folder `N` asked Explorer to open last
    pub navigated: Option<String>,
    offer_shown: bool,
    swap: SwapGuard,
    /// the candidate pressed once, when the files of the folders below would go too
    asked: Option<usize>,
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
                let before = persons_of(&this.view);
                this.refresh(cx);
                let changed = persons_of(&this.view) != before;
                this.swap.read_again(&s.read(cx).index, changed);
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
        let faces = cx.new(|cx| FaceCache::new(session.clone(), cx));
        let faces_sub = cx.observe(&faces, |_, _, cx| cx.notify());
        let swap = SwapGuard::new(&session.read(cx).index);
        WatchWindow {
            session,
            feed,
            reading: None,
            view: outside_view(),
            generation,
            faces,
            navigated: None,
            offer_shown: false,
            swap,
            asked: None,
            focus: cx.focus_handle(),
            _subs: vec![sub, faces_sub],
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
        let first = self.reading.is_none();
        self.reading = reading;
        self.refresh(cx);
        if !first {
            self.swap.went_on();
        }
    }

    fn refresh(&mut self, cx: &mut Context<Self>) {
        let index = self.session.read(cx).index.clone();
        self.asked = None;
        self.view = match &self.reading {
            Some(Reading {
                unsure: Some(u), ..
            }) => View {
                title: unsure_line(*u),
                ..outside_view()
            },
            Some(r) => index.view(r.folder.as_deref(), &r.selected),
            None => outside_view(),
        };
        let cands = self.view.cands.clone();
        self.faces.update(cx, |f, cx| f.want_of(&cands, cx));
        cx.notify();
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
        if let Some(why) = self.swap.holds() {
            self.session.update(cx, |s, cx| s.say(why.into(), true, cx));
            return;
        }
        if self.view.n_below > 0 && self.asked != Some(n) {
            self.asked = Some(n);
            let text = format!(
                "下のフォルダの {} 件も含めて、{} 件を移します。よければもう一度 {} を押してください",
                self.view.n_below,
                files.len(),
                n + 1
            );
            self.session.update(cx, |s, cx| s.say(text, true, cx));
            return;
        }
        self.asked = None;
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

    /// The sorting place key of the folder open in Explorer, when the main window can show its files.
    fn main_key(&self, cx: &App) -> Option<(String, String)> {
        if !matches!(self.view.kind, ViewKind::Ready | ViewKind::NotAnalysed) {
            return None;
        }
        let folder = self.reading.as_ref()?.folder.as_deref()?;
        self.session.read(cx).index.folder_key(folder)
    }

    /// 「メインで開く」: the main window shows the same folder on its 振り分け screen.
    pub fn open_in_main(&mut self, cx: &mut Context<Self>) {
        if let Some(key) = self.main_key(cx) {
            self.session.update(cx, |s, cx| s.open_in_main(key, cx));
        }
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if repeats(ev) {
            cx.stop_propagation();
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (false, "1" | "2" | "3") => {
                let n: usize = k.key.parse().unwrap_or(1);
                self.move_to(n - 1, cx);
            }
            (false, "n") => self.next_folder(cx),
            (false, "m") => self.open_in_main(cx),
            (true, "z") => self.undo_last(cx),
            _ => return,
        }
        cx.stop_propagation();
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
        let pair = crate::faces::pair_boxes(&self.faces, c, FACE_SHOWN, cx);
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
            .children(pair)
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

/// What the window says when the reading does not tell what the owner is looking at.
fn unsure_line(u: Unsure) -> String {
    match u {
        Unsure::Tab => {
            "どのタブを開いているか分かりません。エクスプローラーでタブを選び直してください".into()
        }
        Unsure::TooMany(n) => format!(
            "{n} 件を選んでいます。一度に読めるのは {MAX_SELECTED} 件までです。減らすか、選択を外してください（外すとフォルダ全体）"
        ),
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
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let faces = self
            .view
            .cands
            .iter()
            .flat_map(|c| [c.pre_face, c.ref_face]);
        let faces: Vec<i64> = faces.flatten().collect();
        self.faces
            .update(cx, |f, _| f.trim(&faces, FACES_KEPT, window));
        let s = self.session.read(cx);
        let blocked = s.moves_blocked();
        let busy = blocked.is_some();
        // a move of our own shows its note; a scan says why the buttons are off
        let blocked = blocked.filter(|_| !s.settling());
        let real = s.moves_for_real();
        let offer = s.undo_offer();
        let note = s.note.clone();
        let feed_error = self.feed.as_ref().and_then(|f| f.error());
        let v = &self.view;
        let unsure = self.reading.as_ref().is_some_and(|r| r.unsure.is_some());
        let summary = match v.kind {
            ViewKind::Outside => String::new(),
            ViewKind::Unchecked => {
                "役割が決まっていないフォルダです。メインの「フォルダの役割」で決めると振り分けられます"
                    .to_owned()
            }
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
                if v.n_failed > 0 {
                    t.push_str(&format!("・解析できない {}", v.n_failed));
                }
                t.push('）');
                if v.n_below > 0 {
                    t.push_str(&format!(" うち下のフォルダ {} 件", v.n_below));
                }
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
        let can_open = self.main_key(cx).is_some();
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
                    .text_color(match v.kind {
                        ViewKind::Outside if !unsure => theme::dim(),
                        ViewKind::Outside => theme::warn(),
                        ViewKind::Unchecked => theme::warn(),
                        _ => theme::text(),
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
                    .child(theme::button(
                        "main",
                        "メインで開く",
                        can_open,
                        cx.listener(|w, _, _, cx| w.open_in_main(cx)),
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
                ("M", "メイン"),
                ("Ctrl+Z", "戻す"),
            ]))
    }
}

//! The 「切り抜き」 screen (design doc 6.3; M4 plan 4.6): an image that may be only a frame cut out of a video, a
//! match at a time. The image is at the left, the video's frame it matched at the right, and above them how well they
//! match, with a warning when the image is larger than the frame (probably not a frame grab).
//!
//! The matches come grouped by video and in the video's order (`pmm_db::framegrab::open`). One decided about
//! leaves, and the next one takes its place.
//!
//! Keys: `←` `→` `Home` `End` go from match to match. `R` retreats the image (or, unless moves are for real, only
//! says what would move), `D` says it is not a frame grab, `O` opens the video and says where the frame is (the
//! owner's player cannot be told to start there), `Ctrl+Z` takes the last of `R` `D` back.
//!
//! `A` shows the images of all matches with the same video side by side, to retreat them at once: those that are
//! probably no frame grab are let go of, the others chosen. There the arrows go from image to image, `Space` chooses
//! one or lets it go, `A` all or none, `R` retreats the chosen ones (one operation), `Esc` goes back to the pairs, at
//! the image the cursor was on.

use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, Subscription, Window, div,
    prelude::*,
};

use pmm_core::paths::join;
use pmm_db::framegrab::{Match, Side};

use crate::keys::repeats;
use crate::large::{Ask, LargePictures, around, picture};
use crate::session::{Session, Written};
use crate::theme::{self, Icon};
use crate::thumb_grid::{Badge, ThumbGrid};

pub struct GrabsScreen {
    session: Entity<Session>,
    matches: Vec<Match>,
    /// the match shown (its id)
    selected: Option<i64>,
    error: Option<String>,
    generation: u64,
    /// the screen is on the window (else it is read when it is shown)
    shown: bool,
    focus: FocusHandle,
    pictures: Entity<LargePictures>,
    /// `A`: the video whose images are shown together, and those images
    together: Option<i64>,
    pub grid: Entity<ThumbGrid>,
    /// what `O` opened last
    pub opened: Option<PathBuf>,
    _subs: [Subscription; 3],
}

/// `75.4` seconds as `1:15`, an hour and more as `1:02:03`.
pub fn clock(seconds: f64) -> String {
    let s = seconds.max(0.).floor() as u64;
    let (h, m, s) = (s / 3600, s / 60 % 60, s % 60);
    if h > 0 {
        format!("{h}:{m:02}:{s:02}")
    } else {
        format!("{m}:{s:02}")
    }
}

fn size_line(s: &Side) -> String {
    let mut out = Vec::new();
    if let (Some(w), Some(h)) = (s.width, s.height) {
        out.push(format!("{w}×{h}"));
    }
    if let Some(b) = s.size {
        out.push(if b >= 1 << 20 {
            format!("{:.1} MB", b as f64 / f64::from(1 << 20))
        } else {
            format!("{} KB", b.max(0).unsigned_abs().div_ceil(1024))
        });
    }
    out.join("　")
}

impl GrabsScreen {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        let sub = cx.observe(&session, |this: &mut Self, s, cx| {
            let g = s.read(cx).generation;
            if g != this.generation {
                this.generation = g;
                if this.shown {
                    this.reload(cx);
                }
            }
            cx.notify();
        });
        let pictures = cx.new(|_| LargePictures::default());
        let drawn = cx.observe(&pictures, |_, _, cx| cx.notify());
        let data_dir = session.read(cx).data_dir.clone();
        let grid = cx.new(|cx| {
            let path = move |id| pmm_media::face::thumb_path(&data_dir, i64::from(id));
            let mut g = ThumbGrid::new(0, Arc::new(path), cx);
            g.set_number_keys(false);
            g.show_cursor(true, cx);
            g
        });
        // a click there chooses
        let clicked = cx.observe(&grid, |_, _, cx| cx.notify());
        let mut g = GrabsScreen {
            generation: session.read(cx).generation,
            shown: true,
            session,
            matches: Vec::new(),
            selected: None,
            error: None,
            focus: cx.focus_handle(),
            pictures,
            together: None,
            grid,
            opened: None,
            _subs: [sub, drawn, clicked],
        };
        g.reload(cx);
        g
    }

    /// Reads the matches again: the one shown stays, or the one now in its place is shown.
    pub fn reload(&mut self, cx: &mut Context<Self>) {
        let at = self.at().unwrap_or(0);
        let ro = self.session.read(cx).ro();
        let got = pmm_db::framegrab::open(&ro.lock().unwrap());
        match got {
            Ok(m) => {
                self.matches = m;
                self.error = None;
            }
            Err(e) => self.error = Some(format!("切り抜きを読めません: {e}")),
        }
        if self.at().is_none() {
            let last = self.matches.len().saturating_sub(1);
            self.selected = self.matches.get(at.min(last)).map(|m| m.id);
        }
        if self.together.is_some() {
            self.put_together(cx);
        }
    }

    /// The matches with the video whose images are shown together (none: they are not).
    pub fn together(&self) -> Vec<&Match> {
        let of = |m: &&Match| Some(m.video.id) == self.together;
        self.matches.iter().filter(of).collect()
    }

    /// Puts the images shown together in the grid; those chosen stay so. None is left: back to the pairs.
    fn put_together(&mut self, cx: &mut Context<Self>) {
        let all = self.together();
        let ids: Vec<u32> = all.iter().map(|m| m.image.id as u32).collect();
        let badges = all.iter().map(|m| {
            let at = m.pts.map_or("–".to_owned(), clock);
            Some(if m.not_grab {
                Badge {
                    text: format!("{at} 違いそう").into(),
                    color: theme::warn(),
                    framed: true,
                }
            } else {
                Badge {
                    text: at.into(),
                    color: theme::dim(),
                    framed: false,
                }
            })
        });
        let badges = badges.collect();
        if ids.is_empty() {
            self.together = None;
        }
        self.grid
            .update(cx, |g, cx| g.replace_sections(ids, badges, Vec::new(), cx));
        cx.notify();
    }

    /// `A`: the images cut out of the same video as the one shown, together; or back to the pairs.
    pub fn toggle_together(&mut self, cx: &mut Context<Self>) {
        if self.together.is_some() {
            let at = self.grid.read(cx).cursor();
            let shown = self.together().get(at).map(|m| m.id);
            self.selected = shown.or(self.selected);
            self.together = None;
            cx.notify();
            return;
        }
        let Some((video, id)) = self.shown().map(|m| (m.video.id, m.id)) else {
            return;
        };
        self.together = Some(video);
        self.put_together(cx);
        let all = self.together();
        let probable: Vec<bool> = all.iter().map(|m| !m.not_grab).collect();
        let at = all.iter().position(|m| m.id == id).unwrap_or(0);
        self.grid.update(cx, |g, cx| {
            g.choose(|i| probable[i], cx);
            g.set_cursor(at, cx);
        });
    }

    /// The matches whose images are chosen, of those shown together.
    pub fn chosen(&self, cx: &App) -> Vec<i64> {
        let g = self.grid.read(cx);
        let all = self.together().into_iter().enumerate();
        all.filter(|(i, _)| g.is_selected(*i))
            .map(|(_, m)| m.id)
            .collect()
    }

    /// The screen is shown again: read afresh.
    pub fn opened(&mut self, cx: &mut Context<Self>) {
        self.shown = true;
        self.reload(cx);
        cx.notify();
    }

    /// Another screen is shown: nothing is read until this one is opened.
    pub fn hide(&mut self) {
        self.shown = false;
    }

    /// The matches to go through.
    pub fn matches(&self) -> &[Match] {
        &self.matches
    }

    /// The shown match's place in the list.
    pub fn at(&self) -> Option<usize> {
        let id = self.selected?;
        self.matches.iter().position(|m| m.id == id)
    }

    /// The match shown.
    pub fn shown(&self) -> Option<&Match> {
        self.matches.get(self.at()?)
    }

    fn step(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(last) = self.matches.len().checked_sub(1) {
            let at = self.at().unwrap_or(0).saturating_add_signed(by).min(last);
            self.selected = Some(self.matches[at].id);
            cx.notify();
        }
    }

    /// `R`: the image (or, of those shown together, the chosen ones) goes to the retreat folder.
    pub fn retreat(&mut self, cx: &mut Context<Self>) {
        let ids = if self.together.is_some() {
            self.chosen(cx)
        } else {
            self.selected.into_iter().collect()
        };
        if ids.is_empty() {
            return;
        }
        if let Some(why) = self.session.read(cx).moves_blocked() {
            self.session.update(cx, |s, cx| s.say(why, true, cx));
            return;
        }
        self.session.update(cx, |s, cx| s.retreat_grabs(ids, cx));
    }

    /// `D`: it is not a frame grab.
    pub fn dismiss(&mut self, cx: &mut Context<Self>) {
        if let Some(id) = self.selected {
            let d = Written::NotGrab { id };
            self.session.update(cx, |s, cx| s.decide(d, cx));
        }
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    /// The full path of `side`, when its root is in the settings.
    fn path(&self, side: &Side, cx: &App) -> Option<PathBuf> {
        let s = self.session.read(cx);
        let base = &s.settings.root(&side.root)?.path;
        Some(PathBuf::from(join(base, &side.rel_path)))
    }

    /// `O`: the video in the owner's player, and where the frame is on the note.
    pub fn open_video(&mut self, cx: &mut Context<Self>) {
        let Some(m) = self.shown() else {
            return;
        };
        let Some(path) = self.path(&m.video, cx) else {
            let why = format!("最上位フォルダ {} が設定にありません", m.video.root);
            self.session.update(cx, |s, cx| s.say(why, true, cx));
            return;
        };
        let at = m.pts.map_or("–".to_owned(), clock);
        cx.open_with_system(&path);
        self.opened = Some(path);
        let text = format!("動画を開きました。{at} のところです");
        self.session.update(cx, |s, cx| s.say(text, false, cx));
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.alt {
            return;
        }
        if repeats(ev) {
            cx.stop_propagation();
            return;
        }
        if self.together.is_some() && !k.modifiers.control {
            let grid = self.grid.clone();
            let step = |rows, cells, cx: &mut Context<Self>| {
                grid.update(cx, |g, cx| g.step_cursor(rows, cells, cx));
            };
            match k.key.as_str() {
                "left" => step(0, -1, cx),
                "right" => step(0, 1, cx),
                "up" => step(-1, 0, cx),
                "down" => step(1, 0, cx),
                "space" => grid.update(cx, |g, cx| g.click(g.cursor(), true, cx)),
                "a" => grid.update(cx, |g, cx| g.select_all(cx)),
                "r" => self.retreat(cx),
                "escape" => self.toggle_together(cx),
                _ => return,
            }
            cx.stop_propagation();
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (true, "z") => self.undo_last(cx),
            (true, _) => return,
            (_, "a") => self.toggle_together(cx),
            (_, "left") => self.step(-1, cx),
            (_, "right") => self.step(1, cx),
            (_, "home") => self.step(isize::MIN, cx),
            (_, "end") => self.step(isize::MAX, cx),
            (_, "r") => self.retreat(cx),
            (_, "d") => self.dismiss(cx),
            (_, "o") => self.open_video(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    /// The two pictures of `m` to read: the image, and the video's frame.
    fn asks(&self, m: &Match, cx: &App) -> [Ask; 2] {
        let data_dir = &self.session.read(cx).data_dir;
        let thumb = pmm_media::face::thumb_path(data_dir, m.image.id);
        let frame = m.frame_thumb.as_ref().map(|t| data_dir.join(t));
        [
            Ask::new(self.path(&m.image, cx), Some(thumb)),
            Ask::new(frame, None),
        ]
    }

    /// One of the two pictures, with what it is under it.
    fn side(
        &self,
        title: &str,
        ask: &Ask,
        missing: &str,
        lines: [String; 2],
        cx: &App,
    ) -> gpui::Div {
        let picture = picture(self.pictures.read(cx).get(ask), missing);
        div()
            .flex_1()
            .min_w_0()
            .h_full()
            .flex()
            .flex_col()
            .gap_1()
            .p_2()
            .child(div().text_sm().child(title.to_owned()))
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .overflow_hidden()
                    .flex()
                    .justify_center()
                    .child(picture),
            )
            .children(lines.map(|l| div().text_xs().truncate().text_color(theme::dim()).child(l)))
    }

    /// How well the two match.
    fn likeness(m: &Match) -> String {
        let mut out = Vec::new();
        if let Some(ncc) = m.ncc {
            out.push(format!("似ている度合い {ncc:.2}"));
        }
        if let Some(n) = m.inliers {
            out.push(format!("一致点 {n} 個"));
        }
        out.join("　")
    }
}

impl Focusable for GrabsScreen {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for GrabsScreen {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let places = if self.together.is_some() {
            Vec::new()
        } else {
            around(self.at().unwrap_or(0), self.matches.len())
        };
        let near = places.iter().map(|&at| &self.matches[at]);
        let asks = near.flat_map(|m| self.asks(m, cx)).collect();
        self.pictures.update(cx, |p, cx| p.want(asks, window, cx));
        let s = self.session.read(cx);
        let free = s.moves_blocked().is_none();
        let on = self.shown().is_some();
        if self.together.is_some() {
            return self.render_together(free, cx).into_any_element();
        }
        let same_video = self.shown().map_or(0, |shown| {
            let of = |m: &&Match| m.video.id == shown.video.id;
            self.matches.iter().filter(of).count()
        });
        let place = self.at().map_or("0 組".to_owned(), |at| {
            format!("{} / {} 組", at + 1, self.matches.len())
        });
        let nobody = (self.matches.is_empty() && self.error.is_none())
            .then_some("切り抜きの候補はありません。候補は「処理」の「切り抜きを探す」で探します");
        let line = self.shown().map(|m| (Self::likeness(m), m.not_grab));
        let body = self.shown().map(|m| {
            let at = m.pts.map_or("–".to_owned(), clock);
            let length = m
                .duration
                .map_or(String::new(), |d| format!(" / {}", clock(d)));
            let [image, frame] = self.asks(m, cx);
            let image = self.side(
                "画像",
                &image,
                "画像を読めません",
                [m.image.rel_path.clone(), size_line(&m.image)],
                cx,
            );
            let frame = self.side(
                &format!("動画の {at}{length} のコマ"),
                &frame,
                "コマの画像はありません",
                [m.video.rel_path.clone(), size_line(&m.video)],
                cx,
            );
            div()
                .flex_1()
                .min_h_0()
                .flex()
                .flex_row()
                .child(image)
                .child(frame.border_l_1().border_color(theme::line()))
        });
        let buttons = div()
            .flex()
            .flex_row()
            .flex_wrap()
            .gap_2()
            .px_2()
            .pb_1()
            .child(theme::button(
                "grab-retreat",
                "画像を退避",
                free && on,
                cx.listener(|g, _, _, cx| g.retreat(cx)),
            ))
            .child(theme::button(
                "grab-dismiss",
                "違う",
                free && on,
                cx.listener(|g, _, _, cx| g.dismiss(cx)),
            ))
            .child(theme::button(
                "grab-open",
                "動画を開く",
                on,
                cx.listener(|g, _, _, cx| g.open_video(cx)),
            ))
            .child(theme::button(
                "grab-undo",
                "元に戻す",
                free,
                cx.listener(|g, _, _, cx| g.undo_last(cx)),
            ))
            // last: it comes and goes from pair to pair, and the others stay in their places
            .when(same_video > 1, |d| {
                d.child(theme::button(
                    "grab-together",
                    format!("この動画の {same_video} 件をまとめて"),
                    true,
                    cx.listener(|g, _, _, cx| g.toggle_together(cx)),
                ))
            });
        div()
            .id("grabs")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .child(
                div()
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_2()
                    .p_2()
                    .text_sm()
                    .child(theme::icon_button(
                        "grab-before",
                        Icon::ChevronLeft,
                        self.at().is_some_and(|at| at > 0),
                        cx.listener(|g, _, _, cx| g.step(-1, cx)),
                    ))
                    .child(place)
                    .child(theme::icon_button(
                        "grab-after",
                        Icon::ChevronRight,
                        self.at().is_some_and(|at| at + 1 < self.matches.len()),
                        cx.listener(|g, _, _, cx| g.step(1, cx)),
                    )),
            )
            .when_some(self.error.clone(), |d, e| {
                d.child(div().p_2().text_sm().text_color(theme::bad()).child(e))
            })
            .when_some(line, |d, (likeness, not_grab)| {
                d.child(
                    div()
                        .flex()
                        .flex_row()
                        .gap_3()
                        .px_2()
                        .pb_1()
                        .text_sm()
                        .child(likeness)
                        .when(not_grab, |d| {
                            d.child(
                                div()
                                    .text_color(theme::warn())
                                    .child("切り抜きではなさそう（画像のほうがコマより大きい）"),
                            )
                        }),
                )
            })
            .when(on, |d| d.child(buttons))
            .when_some(nobody, |d, t| {
                d.child(div().p_2().text_sm().text_color(theme::dim()).child(t))
            })
            .map(|d| match body {
                Some(b) => d.child(b),
                None => d.child(div().flex_1()),
            })
            .child(theme::key_hints(&[
                ("←→", "前後の組"),
                ("R", "画像を退避"),
                ("D", "違う（切り抜きではない）"),
                ("A", "この動画の全部"),
                ("O", "動画を開く"),
                ("Ctrl+Z", "元に戻す"),
            ]))
            .into_any_element()
    }
}

impl GrabsScreen {
    /// The images of one video, side by side.
    fn render_together(&self, free: bool, cx: &mut Context<Self>) -> impl IntoElement + use<> {
        let all = self.together();
        let video = all.first().map_or("", |m| m.video.rel_path.as_str());
        let n = self.chosen(cx).len();
        let title = format!("{video} から切り抜いたらしい画像　{} 件", all.len());
        div()
            .id("grabs-together")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .child(div().p_2().text_sm().truncate().child(title))
            .child(
                div()
                    .flex()
                    .flex_row()
                    .flex_wrap()
                    .gap_2()
                    .px_2()
                    .pb_1()
                    .child(theme::button(
                        "together-retreat",
                        format!("選んだ {n} 件を退避"),
                        free && n > 0,
                        cx.listener(|g, _, _, cx| g.retreat(cx)),
                    ))
                    .child(theme::button(
                        "together-all",
                        "全部選ぶ・外す",
                        true,
                        cx.listener(|g, _, _, cx| g.grid.update(cx, |g, cx| g.select_all(cx))),
                    ))
                    .child(theme::button(
                        "together-back",
                        "1 組ずつ見る",
                        true,
                        cx.listener(|g, _, _, cx| g.toggle_together(cx)),
                    ))
                    .child(theme::button(
                        "together-undo",
                        "元に戻す",
                        free,
                        cx.listener(|g, _, _, cx| g.undo_last(cx)),
                    )),
            )
            .child(div().flex_1().min_h_0().child(self.grid.clone()))
            .child(theme::key_hints(&[
                ("矢印", "画像"),
                ("Space", "選ぶ・外す"),
                ("A", "全部選ぶ・外す"),
                ("R", "選んだ画像を退避"),
                ("Ctrl+Z", "元に戻す"),
                ("Esc", "1 組ずつ見る"),
            ]))
    }
}

#[cfg(test)]
mod tests {
    use super::clock;

    #[test]
    fn times_on_the_clock() {
        assert_eq!(clock(0.), "0:00");
        assert_eq!(clock(75.9), "1:15");
        assert_eq!(clock(3723.), "1:02:03");
        assert_eq!(clock(-1.), "0:00");
    }
}

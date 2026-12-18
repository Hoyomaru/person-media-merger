//! The 人物 screen (design doc 6.3; M3 plan 3.8): every person with a folder on the left (the face that stands for
//! them, name, category, how many files, how many of those may be someone else's), and the chosen person's files on
//! the right, cut into their subfolders. A file that may be someone else's (an outlier of match-people the owner has
//! not decided about) has a frame. It only shows; the operations come with the next part of 3.8.
//!
//! Everyone is read at once, on the background executor, and only while the screen is the one shown: it has the files
//! of every person, so going from one to the next reads no database. Faces are read for the rows in view.
//!
//! Keys: `↑` `↓` `PageUp` `PageDown` `Home` `End` choose a person, `/` goes to the box that narrows the list by name
//! (`↑` `↓` work there too; `Enter` goes back to the list, `Esc` empties the box as well).

use std::ops::Range;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy, SharedString,
    Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};

use pmm_db::people::Outlier;
use pmm_domain::roster::{Entry, Held, Roster};

use crate::faces::FaceCache;
use crate::session::Session;
use crate::text_input::{InputEvent, TextInput};
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, Section, ThumbGrid};

const FACE_SHOWN: f32 = 48.;
const ROW_HEIGHT: f32 = 56.;
const PAGE: isize = 10;
/// The most faces kept in memory (about 100 KB each).
pub const FACES_KEPT: usize = 600;

pub struct PeopleScreen {
    session: Entity<Session>,
    roster: Arc<Roster>,
    /// the people the list shows, as indexes into the roster
    listed: Vec<usize>,
    /// the chosen person's id
    selected: Option<i64>,
    pub filter: Entity<TextInput>,
    /// the text the list was narrowed by last
    query: String,
    pub grid: Entity<ThumbGrid>,
    pub faces: Entity<FaceCache>,
    scroll: UniformListScrollHandle,
    focus: FocusHandle,
    /// the screen is the one shown; only then it reads
    shown: bool,
    /// the session's generation the roster was asked for at (`None`: never)
    read_at: Option<u64>,
    loading: bool,
    error: Option<String>,
    _subs: Vec<Subscription>,
}

impl PeopleScreen {
    pub fn new(session: Entity<Session>, window: &mut Window, cx: &mut Context<Self>) -> Self {
        let data_dir = session.read(cx).data_dir.clone();
        let grid = cx.new(|cx| {
            let mut g = ThumbGrid::new(
                0,
                Arc::new(move |id| pmm_media::face::thumb_path(&data_dir, i64::from(id))),
                cx,
            );
            g.set_number_keys(false);
            g
        });
        let faces = cx.new(|cx| FaceCache::new(session.clone(), cx));
        let filter = cx.new(|cx| TextInput::new("", cx));
        let mut pictures = session.read(cx).pictures;
        let subs = vec![
            cx.observe(&session, move |this: &mut Self, s, cx| {
                this.read_if_behind(cx);
                let p = s.read(cx).pictures;
                if p != pictures {
                    // thumbnails were made: look again for those not found
                    pictures = p;
                    this.grid.update(cx, |g, cx| g.retry_missing(cx));
                }
                cx.notify();
            }),
            cx.observe(&faces, |_, _, cx| cx.notify()),
            cx.observe(&filter, |this: &mut Self, _, cx| this.narrow(cx)),
            cx.subscribe_in(
                &filter,
                window,
                |this, input, ev: &InputEvent, window, cx| {
                    if *ev == InputEvent::Cancel {
                        input.update(cx, |i, cx| i.set_text("", cx));
                    }
                    window.focus(&this.focus, cx);
                },
            ),
            cx.subscribe(&grid, |this: &mut Self, _, ev: &GridEvent, cx| match ev {
                GridEvent::Missing(files) => this.thumbs_missing(files, cx),
            }),
        ];
        PeopleScreen {
            session,
            roster: Arc::default(),
            listed: Vec::new(),
            selected: None,
            filter,
            query: String::new(),
            grid,
            faces,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            shown: false,
            read_at: None,
            loading: false,
            error: None,
            _subs: subs,
        }
    }

    /// The main window shows the screen, or another one instead.
    pub fn set_shown(&mut self, shown: bool, cx: &mut Context<Self>) {
        self.shown = shown;
        self.read_if_behind(cx);
    }

    /// The people listed, in order.
    pub fn listed(&self) -> impl Iterator<Item = &Entry> {
        self.listed.iter().map(|&i| &self.roster.people[i])
    }

    /// The chosen person.
    pub fn person(&self) -> Option<&Entry> {
        let id = self.selected?;
        self.listed().find(|p| p.id == id)
    }

    /// Reads everyone again, on the background executor, if the database may have changed since.
    fn read_if_behind(&mut self, cx: &mut Context<Self>) {
        let s = self.session.read(cx);
        let now = s.generation;
        if !self.shown || self.read_at == Some(now) {
            return;
        }
        self.read_at = Some(now);
        self.loading = true;
        let (ro, settings) = (s.ro(), s.settings.clone());
        let work = cx.background_executor().spawn(async move {
            let rows = pmm_domain::roster::read(&ro.lock().unwrap(), &settings);
            // the connection is free again: the rest needs no database
            rows.map(Roster::new)
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |p, cx| {
                if p.read_at != Some(now) {
                    return; // a later reading is on its way
                }
                p.loading = false;
                match got {
                    Ok(r) => {
                        p.error = None;
                        p.apply(r, cx);
                    }
                    Err(e) => p.error = Some(format!("人物を読めません: {e}")),
                }
                cx.notify();
            });
        })
        .detach();
        cx.notify();
    }

    /// Shows `roster`, keeping the chosen person, and their files as they are in the grid when none changed.
    fn apply(&mut self, roster: Roster, cx: &mut Context<Self>) {
        let before = self.person().cloned();
        self.roster = Arc::new(roster);
        self.listed = self.roster.matching(&self.query);
        self.keep_one_chosen();
        if self.person() != before.as_ref() {
            self.show_files(cx);
        }
    }

    /// The box's text changed: lists the people whose name holds it.
    fn narrow(&mut self, cx: &mut Context<Self>) {
        let q = self.filter.read(cx).text().to_owned();
        if q == self.query {
            return;
        }
        self.query = q;
        self.listed = self.roster.matching(&self.query);
        let before = self.selected;
        self.keep_one_chosen();
        if self.selected != before {
            self.show_files(cx);
        }
        self.scroll_to_chosen();
        cx.notify();
    }

    /// The chosen person when they are listed, else the first one listed.
    fn keep_one_chosen(&mut self) {
        if self.person().is_none() {
            let first = self.listed().next().map(|p| p.id);
            self.selected = first;
        }
    }

    /// The chosen person's place in the list.
    fn row(&self) -> Option<usize> {
        let id = self.selected?;
        self.listed().position(|p| p.id == id)
    }

    fn scroll_to_chosen(&self) {
        if let Some(row) = self.row() {
            self.scroll.scroll_to_item(row, ScrollStrategy::Nearest);
        }
    }

    /// Chooses the person in `row` of the list.
    pub fn select(&mut self, row: usize, cx: &mut Context<Self>) {
        let Some(id) = self.listed().nth(row).map(|p| p.id) else {
            return;
        };
        if self.selected != Some(id) {
            self.selected = Some(id);
            self.show_files(cx);
        }
        self.scroll_to_chosen();
        cx.notify();
    }

    fn step(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(last) = self.listed.len().checked_sub(1) {
            let row = self.row().unwrap_or(0).saturating_add_signed(by).min(last);
            self.select(row, cx);
        }
    }

    /// Puts the chosen person's files in the grid.
    fn show_files(&mut self, cx: &mut Context<Self>) {
        let (mut ids, mut badges, mut sections) = (Vec::new(), Vec::new(), Vec::new());
        if let Some(p) = self.person() {
            ids = p.files.iter().map(|f| f.id as u32).collect();
            badges = p.files.iter().map(badge).collect();
            sections = p
                .sections
                .iter()
                .map(|s| Section {
                    title: if s.title.is_empty() {
                        "フォルダの直下".into()
                    } else {
                        SharedString::from(s.title.clone())
                    },
                    start: s.files.start,
                })
                .collect();
        }
        self.grid
            .update(cx, |g, cx| g.set_sections(ids, badges, sections, cx));
    }

    /// Asks `thumbs` for the files without a thumbnail, those not analysed (an analysed file's thumbnail comes from
    /// the analysis; design doc 4.3).
    fn thumbs_missing(&mut self, files: &[u32], cx: &mut Context<Self>) {
        let Some(p) = self.person() else {
            return;
        };
        let wanted: Vec<i64> = p
            .files
            .iter()
            .filter(|f| !f.analysed && files.contains(&(f.id as u32)))
            .map(|f| f.id)
            .collect();
        if !wanted.is_empty() {
            self.session.update(cx, |s, cx| s.ask_thumbs(wanted, cx));
        }
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt {
            return;
        }
        let typing = self.filter.focus_handle(cx).is_focused(window);
        if typing && self.filter.read(cx).is_composing() {
            return;
        }
        match k.key.as_str() {
            "up" => self.step(-1, cx),
            "down" => self.step(1, cx),
            "pageup" => self.step(-PAGE, cx),
            "pagedown" => self.step(PAGE, cx),
            // the rest is typing while the box has the focus
            _ if typing => return,
            "home" => self.step(isize::MIN, cx),
            "end" => self.step(isize::MAX, cx),
            "/" => window.focus(&self.filter.focus_handle(cx), cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        let roster = self.roster.clone();
        let rows: Vec<(usize, &Entry)> = range
            .filter_map(|row| Some((row, &roster.people[*self.listed.get(row)?])))
            .collect();
        let shown: Vec<i64> = rows.iter().filter_map(|(_, p)| p.face).collect();
        self.faces.update(cx, |f, cx| {
            f.want(shown.iter().copied(), cx);
            f.trim(&shown, FACES_KEPT, window);
        });
        rows.into_iter()
            .map(|(row, p)| {
                let face = p.face.and_then(|id| self.faces.read(cx).get(id));
                div()
                    .id(("person", row))
                    .w_full()
                    .h(px(ROW_HEIGHT))
                    .px_2()
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_2()
                    .cursor_pointer()
                    .map(|d| {
                        if self.selected == Some(p.id) {
                            d.bg(theme::selected())
                        } else {
                            d.hover(|h| h.bg(theme::line()))
                        }
                    })
                    .on_click(cx.listener(move |this, _, window, cx| {
                        window.focus(&this.focus, cx);
                        this.select(row, cx);
                    }))
                    .child(crate::faces::face_box(face, FACE_SHOWN))
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .child(div().text_sm().truncate().child(p.name.clone()))
                            .child(
                                div()
                                    .text_xs()
                                    .truncate()
                                    .text_color(theme::dim())
                                    .child(p.category.clone()),
                            ),
                    )
                    .child(
                        div()
                            .flex_none()
                            .flex()
                            .flex_col()
                            .items_end()
                            .text_xs()
                            .child(
                                div()
                                    .text_color(theme::dim())
                                    .child(format!("{} 件", p.files.len())),
                            )
                            .when(p.n_outliers > 0, |d| {
                                d.child(
                                    div()
                                        .text_color(theme::warn())
                                        .child(format!("混入? {}", p.n_outliers)),
                                )
                            }),
                    )
                    .into_any_element()
            })
            .collect()
    }

    /// The line under the grid: the clicked file, and why it may be someone else's.
    pub fn file_line(&self, cx: &App) -> Option<(String, Option<String>)> {
        let g = self.grid.read(cx);
        if g.selected_items().is_empty() {
            return None;
        }
        let f = self.person()?.files.get(g.cursor())?;
        Some((
            format!("{}\\{}", f.root, f.rel_path),
            f.outlier.as_ref().map(|o| self.why(o)),
        ))
    }

    fn why(&self, o: &Outlier) -> String {
        let own = o
            .own_score
            .map_or("この人とは比べられません".to_owned(), |s| {
                format!("この人とは {s:.2}")
            });
        match o.other {
            Some((id, score)) => {
                let name = self.roster.people.iter().find(|p| p.id == id);
                let name = name.map_or("別の人物", |p| p.name.as_str());
                format!("混入候補: {name} のほうが似ています（{score:.2}・{own}）")
            }
            None => format!("混入候補: この人らしくありません（{own}）"),
        }
    }
}

fn badge(f: &Held) -> Option<Badge> {
    if f.outlier.is_some() {
        Some(Badge {
            text: "混入?".into(),
            color: theme::warn(),
            framed: true,
        })
    } else if !f.analysed {
        Some(Badge {
            text: "未解析".into(),
            color: theme::dim(),
            framed: false,
        })
    } else {
        None
    }
}

impl Focusable for PeopleScreen {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for PeopleScreen {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let everyone = &self.roster.people;
        let n_odd = everyone.iter().filter(|p| p.n_outliers > 0).count();
        let summary = if self.listed.len() == everyone.len() {
            format!("{} 人", everyone.len())
        } else {
            format!("{} / {} 人", self.listed.len(), everyone.len())
        };
        let nobody = if self.loading && everyone.is_empty() {
            Some("読んでいます…")
        } else if self.error.is_some() {
            None
        } else if everyone.is_empty() {
            Some("人物がまだいません。「処理」で「全部まとめて」を実行してください")
        } else if self.listed.is_empty() {
            Some("当てはまる人物がいません")
        } else {
            None
        };
        let title = self.person().map(|p| {
            let at = p
                .primary
                .as_ref()
                .map_or("主フォルダなし".to_owned(), |(root, rel)| {
                    format!("{root}\\{rel}")
                });
            (
                p.name.clone(),
                format!("{at}　{} 件", p.files.len()),
                p.n_outliers,
            )
        });
        let no_files = self.person().is_some_and(|p| p.files.is_empty());
        let file = self.file_line(cx);
        let stale = self.session.read(cx).stale_candidates();
        let warn = |t: String| div().text_xs().text_color(theme::warn()).child(t);
        let list = div()
            .id("people-list")
            .track_focus(&self.focus)
            .w(px(340.))
            .h_full()
            .flex_none()
            .border_r_1()
            .border_color(theme::line())
            .map(|d| match nobody {
                Some(t) => d.child(div().p_2().text_sm().text_color(theme::dim()).child(t)),
                None => d.child(
                    uniform_list(
                        "persons",
                        self.listed.len(),
                        cx.processor(|this, range: Range<usize>, window, cx| {
                            this.render_rows(range, window, cx)
                        }),
                    )
                    .track_scroll(&self.scroll)
                    .size_full(),
                ),
            });
        let content = div()
            .flex_1()
            .min_w_0()
            .h_full()
            .flex()
            .flex_col()
            .when_some(title, |d, (name, at, odd)| {
                d.child(
                    div()
                        .flex()
                        .flex_row()
                        .items_center()
                        .gap_2()
                        .px_2()
                        .py_1()
                        .child(div().flex_none().child(name))
                        .child(
                            div()
                                .min_w_0()
                                .truncate()
                                .text_xs()
                                .text_color(theme::dim())
                                .child(at),
                        )
                        .when(odd > 0, |d| {
                            d.child(warn(format!("混入候補 {odd} 件")).flex_none())
                        }),
                )
            })
            .when(no_files, |d| {
                d.child(
                    div()
                        .p_2()
                        .text_sm()
                        .text_color(theme::dim())
                        .child("この人のフォルダに写真と動画はありません"),
                )
            })
            .child(div().flex_1().min_h_0().child(self.grid.clone()))
            .when_some(file, |d, (path, why)| {
                d.child(
                    div()
                        .flex()
                        .flex_row()
                        .gap_2()
                        .p_1()
                        .border_t_1()
                        .border_color(theme::line())
                        .text_xs()
                        .child(div().min_w_0().truncate().child(path))
                        .when_some(why, |d, t| d.child(warn(t).flex_none())),
                )
            });
        div()
            .id("people")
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
                    .child(div().text_sm().text_color(theme::dim()).child("名前"))
                    .child(div().w(px(240.)).text_sm().child(self.filter.clone()))
                    .child(div().text_sm().child(summary))
                    .when(n_odd > 0, |d| {
                        d.child(warn(format!("混入候補のある人 {n_odd} 人")))
                    })
                    .when_some(stale, |d, t| d.child(warn(t))),
            )
            .when_some(self.error.clone(), |d, e| {
                d.child(div().p_2().text_sm().text_color(theme::bad()).child(e))
            })
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .flex_row()
                    .child(list)
                    .child(content),
            )
            .child(theme::key_hints(&[
                ("↑↓ PageUp PageDown", "人物"),
                ("/", "名前で絞る"),
                ("Esc", "絞るのをやめる"),
                ("Ctrl+ホイール", "サムネの大きさ"),
            ]))
    }
}

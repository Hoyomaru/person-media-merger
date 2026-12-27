//! `B` on 振り分け: the folders whose first candidate is the same person, side by side, to move those the owner marks at
//! once. Over the screen, person by person; the files of each folder are shown with the ones that look like someone else
//! told apart.
//!
//! Nothing is marked at first: what is moved is what the owner looked at. All marked folders go in one operation, so
//! one `Ctrl+Z` brings them back.
//!
//! Keys: `←` `→` the person, `↑` `↓` the folder, `Space` (or a click on its title) marks it, `A` marks every folder without a file that looks like
//! someone else (or none), `Enter` moves the marked ones, `F` and `T` as on the screen, `Ctrl+Z` takes the last move
//! back, `Esc` closes.

use std::collections::HashSet;
use std::ops::Range;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, EventEmitter, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy,
    SharedString, Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};
use gpui_kit::component::scroll::ScrollableElement;

use pmm_domain::sorting::{FolderOf, PersonFolders, SortIndex};

use crate::everyone::FACES_KEPT;
use crate::faces::{FaceCache, face_box};
use crate::keys::repeats;
use crate::session::Session;
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, Mark, Section, ThumbGrid};

type Key = (String, String);

const FACE_SHOWN: f32 = 44.;
const ROW: f32 = 52.;

/// The owner closed the box.
pub struct Closed;

pub struct ByPerson {
    session: Entity<Session>,
    generation: u64,
    people: Vec<PersonFolders>,
    /// the person shown, and which of their folders
    person: Option<i64>,
    folder: usize,
    marked: HashSet<Key>,
    with_faceless: bool,
    only_theirs: bool,
    pub grid: Entity<ThumbGrid>,
    faces: Entity<FaceCache>,
    scroll: UniformListScrollHandle,
    focus: FocusHandle,
    _subs: Vec<Subscription>,
}

impl EventEmitter<Closed> for ByPerson {}

/// Why a move is not only the person's files: 「別の人 4・不明 1」.
pub fn why_mixed(others: usize, rest: usize) -> Option<String> {
    let mut why = Vec::new();
    for (n, word) in [(others, "別の人"), (rest, "不明")] {
        if n > 0 {
            why.push(format!("{word} {n}"));
        }
    }
    (!why.is_empty()).then(|| why.join("・"))
}

impl ByPerson {
    /// `faces`: those of the screen under it. `with_faceless`, `only_theirs`: as set there.
    pub fn new(
        session: Entity<Session>,
        faces: Entity<FaceCache>,
        with_faceless: bool,
        only_theirs: bool,
        cx: &mut Context<Self>,
    ) -> Self {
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
        let subs = vec![
            cx.observe(&session, |this: &mut Self, s, cx| {
                let g = s.read(cx).generation;
                if g != this.generation {
                    this.generation = g;
                    this.take_in(cx);
                }
                cx.notify();
            }),
            cx.observe(&faces, |_, _, cx| cx.notify()),
            cx.subscribe(&grid, |this: &mut Self, _, ev: &GridEvent, cx| {
                if let GridEvent::TitleClicked(n) = ev {
                    this.folder = *n;
                    this.toggle_mark(cx);
                }
            }),
        ];
        let mut b = ByPerson {
            generation: session.read(cx).generation,
            session,
            people: Vec::new(),
            person: None,
            folder: 0,
            marked: HashSet::new(),
            with_faceless,
            only_theirs,
            grid,
            faces,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            _subs: subs,
        };
        b.take_in(cx);
        b
    }

    fn index(&self, cx: &App) -> Arc<SortIndex> {
        self.session.read(cx).index.clone()
    }

    /// Reads the folders again: the person shown stays while they have one, else the one now in their place comes.
    fn take_in(&mut self, cx: &mut Context<Self>) {
        let row = self.row().unwrap_or(0);
        let at = self.current().map(|f| f.key.clone());
        self.people = self.index(cx).by_person();
        if self.row().is_none() {
            let last = self.people.len().saturating_sub(1);
            self.person = self.people.get(row.min(last)).map(|p| p.person);
        }
        let there: HashSet<Key> = self.folders().iter().map(|f| f.key.clone()).collect();
        self.marked.retain(|k| there.contains(k));
        let same = self
            .folders()
            .iter()
            .position(|f| Some(&f.key) == at.as_ref());
        self.folder = same.unwrap_or(0);
        self.put_files(cx);
    }

    /// The persons listed, and how many folders each has.
    pub fn listed(&self) -> Vec<(i64, usize)> {
        let all = self.people.iter();
        all.map(|p| (p.person, p.folders.len())).collect()
    }

    fn row(&self) -> Option<usize> {
        let id = self.person?;
        self.people.iter().position(|p| p.person == id)
    }

    /// The person shown.
    pub fn person(&self) -> Option<i64> {
        self.person
    }

    /// Their folders.
    pub fn folders(&self) -> &[FolderOf] {
        self.row().map_or(&[], |r| &self.people[r].folders)
    }

    /// The folder the keys are at.
    pub fn current(&self) -> Option<&FolderOf> {
        self.folders().get(self.folder)
    }

    /// The marked folders' titles.
    pub fn marked(&self) -> Vec<String> {
        let marked = self.folders().iter().filter(|f| self.is_marked(f));
        marked.map(|f| f.title.clone()).collect()
    }

    fn is_marked(&self, f: &FolderOf) -> bool {
        self.marked.contains(&f.key)
    }

    /// The files a move takes of folder `f`.
    fn takes(&self, f: &FolderOf, index: &SortIndex) -> Vec<i64> {
        index.takes(
            &f.files,
            f.cand.person,
            self.with_faceless,
            self.only_theirs,
        )
    }

    /// A folder's title: how sure its candidate is, and what a move takes when that is not simply all of it.
    fn title(&self, f: &FolderOf, index: &SortIndex) -> SharedString {
        let files = self.takes(f, index);
        let (others, rest) = index.not_theirs(&files, f.cand.person);
        let how = match f.cand.level.label() {
            "" => "同じファイルあり".to_owned(),
            level => format!("似ている度合い {level}"),
        };
        let mut t = format!("{}　{how}", f.title);
        if files.len() < f.files.len() {
            t.push_str(&format!("　移すのは {} 件", files.len()));
        }
        if let Some(why) = why_mixed(others, rest) {
            t.push_str(&format!("（{why}）"));
        }
        t.into()
    }

    fn titles(&self, cx: &App) -> Vec<(SharedString, Mark)> {
        let index = self.index(cx);
        let folders = self.folders().iter().enumerate();
        folders
            .map(|(i, f)| {
                let mark = Mark {
                    on: self.is_marked(f),
                    current: i == self.folder,
                };
                (self.title(f, &index), mark)
            })
            .collect()
    }

    /// Puts the person's folders in the grid, those that stay behind told apart.
    fn put_files(&mut self, cx: &mut Context<Self>) {
        let index = self.index(cx);
        let titles = self.titles(cx);
        let (mut ids, mut badges, mut sections) = (Vec::new(), Vec::new(), Vec::new());
        for (f, (title, mark)) in self.folders().iter().zip(titles) {
            sections.push(Section {
                title,
                start: ids.len(),
                mark: Some(mark),
            });
            let goes: HashSet<i64> = self.takes(f, &index).into_iter().collect();
            for &file in &f.files {
                let badge = if !goes.contains(&file) {
                    Some(("残す", theme::dim(), false))
                } else if index.is_of(file, f.cand.person) {
                    None
                } else if index.looks_like(file).is_some() {
                    Some(("別の人", theme::warn(), true))
                } else {
                    Some(("不明", theme::dim(), false))
                };
                ids.push(file as u32);
                badges.push(badge.map(|(text, color, framed)| Badge {
                    text: text.into(),
                    color,
                    framed,
                }));
            }
        }
        self.grid
            .update(cx, |g, cx| g.replace_sections(ids, badges, sections, cx));
        self.show_folder(cx);
    }

    /// Scrolls to the folder the keys are at, and says which it is.
    fn show_folder(&mut self, cx: &mut Context<Self>) {
        let start = self.folders()[..self.folder.min(self.folders().len())]
            .iter()
            .map(|f| f.files.len())
            .sum();
        let titles = self.titles(cx);
        self.grid.update(cx, |g, cx| {
            g.retitle(titles, cx);
            g.set_cursor(start, cx);
        });
        cx.notify();
    }

    /// Shows the person in `row` of the list.
    pub fn select(&mut self, row: usize, cx: &mut Context<Self>) {
        let Some(p) = self.people.get(row) else {
            return;
        };
        if self.person != Some(p.person) {
            self.person = Some(p.person);
            self.folder = 0;
            self.marked.clear();
            self.put_files(cx);
        }
        self.scroll.scroll_to_item(row, ScrollStrategy::Nearest);
        cx.notify();
    }

    fn step_person(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(last) = self.people.len().checked_sub(1) {
            let row = self.row().unwrap_or(0).saturating_add_signed(by).min(last);
            self.select(row, cx);
        }
    }

    fn step_folder(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(last) = self.folders().len().checked_sub(1) {
            self.folder = self.folder.saturating_add_signed(by).min(last);
            self.show_folder(cx);
        }
    }

    /// `Space`: marks the folder, or takes the mark off.
    pub fn toggle_mark(&mut self, cx: &mut Context<Self>) {
        let Some(key) = self.current().map(|f| f.key.clone()) else {
            return;
        };
        if !self.marked.remove(&key) {
            self.marked.insert(key);
        }
        self.show_folder(cx);
    }

    /// `A`: marks the folders without a file that looks like someone else, or, when they all are, none.
    pub fn mark_clear_ones(&mut self, cx: &mut Context<Self>) {
        let index = self.index(cx);
        let clear: HashSet<Key> = self
            .folders()
            .iter()
            .filter(|f| {
                let files = self.takes(f, &index);
                !files.is_empty() && index.not_theirs(&files, f.cand.person).0 == 0
            })
            .map(|f| f.key.clone())
            .collect();
        if clear.is_subset(&self.marked) {
            self.marked.clear();
        } else {
            self.marked.extend(clear);
        }
        self.show_folder(cx);
    }

    /// The files of the marked folders a move takes.
    pub fn files_to_move(&self, cx: &App) -> Vec<i64> {
        let index = self.index(cx);
        let marked = self.folders().iter().filter(|f| self.is_marked(f));
        marked.flat_map(|f| self.takes(f, &index)).collect()
    }

    /// `Enter`: moves the marked folders' files to the person, in one operation.
    pub fn move_marked(&mut self, cx: &mut Context<Self>) {
        let (Some(person), files) = (self.person, self.files_to_move(cx)) else {
            return;
        };
        if files.is_empty() {
            let text =
                "移すフォルダに Space で印を付けてください（A で、別の人のいないものに全部）";
            self.session
                .update(cx, |s, cx| s.say(text.into(), true, cx));
            return;
        }
        if let Some(why) = self.session.read(cx).moves_blocked() {
            self.session.update(cx, |s, cx| s.say(why, true, cx));
            return;
        }
        self.marked.clear();
        self.session
            .update(cx, |s, cx| s.sort_move(files, person, cx));
        self.show_folder(cx);
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.alt || (k.modifiers.control && k.key != "z") {
            return; // `Ctrl+1` and the like are the main window's
        }
        if repeats(ev) {
            cx.stop_propagation();
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (true, _) => self.session.update(cx, |s, cx| s.undo_last(cx)),
            (_, "left") => self.step_person(-1, cx),
            (_, "right") => self.step_person(1, cx),
            (_, "up") => self.step_folder(-1, cx),
            (_, "down") => self.step_folder(1, cx),
            (_, "home") => self.step_folder(isize::MIN, cx),
            (_, "end") => self.step_folder(isize::MAX, cx),
            (_, "space") => self.toggle_mark(cx),
            (_, "a") => self.mark_clear_ones(cx),
            (_, "enter") => self.move_marked(cx),
            (_, "f") => {
                self.with_faceless = !self.with_faceless;
                self.put_files(cx);
            }
            (_, "t") => {
                self.only_theirs = !self.only_theirs;
                self.put_files(cx);
            }
            (_, "escape" | "b") => cx.emit(Closed),
            _ => {}
        }
        cx.stop_propagation();
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        let index = self.index(cx);
        let rows: Vec<(usize, &PersonFolders)> = range
            .filter_map(|r| Some((r, self.people.get(r)?)))
            .collect();
        let face = |p: &PersonFolders| p.folders.iter().find_map(|f| f.cand.ref_face);
        let shown: Vec<i64> = rows.iter().filter_map(|(_, p)| face(p)).collect();
        self.faces.update(cx, |f, cx| {
            f.want(shown.iter().copied(), cx);
            f.trim(&shown, FACES_KEPT, window);
        });
        rows.into_iter()
            .map(|(row, p)| {
                let name = index.person(p.person).map_or("", |p| p.name.as_str());
                let files: usize = p.folders.iter().map(|f| f.files.len()).sum();
                let image = face(p).and_then(|id| self.faces.read(cx).get(id));
                let current = self.person == Some(p.person);
                div()
                    .id(("by-person", row))
                    .w_full()
                    .h(px(ROW))
                    .px_2()
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_2()
                    .cursor_pointer()
                    .map(|d| {
                        if current {
                            d.bg(theme::selected())
                        } else {
                            d.hover(|h| h.bg(theme::line()))
                        }
                    })
                    .on_click(cx.listener(move |b, _, window, cx| {
                        window.focus(&b.focus, cx);
                        b.select(row, cx);
                    }))
                    .child(face_box(image, FACE_SHOWN))
                    .child(
                        div()
                            .min_w_0()
                            .child(div().text_sm().truncate().child(name.to_owned()))
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(theme::dim())
                                    .child(format!("{} か所　{files} 件", p.folders.len())),
                            ),
                    )
                    .into_any_element()
            })
            .collect()
    }
}

impl Focusable for ByPerson {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for ByPerson {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let index = self.index(cx);
        let s = self.session.read(cx);
        let free = s.moves_blocked().is_none();
        let name = self
            .person
            .and_then(|p| index.person(p))
            .map(|p| p.name.clone());
        let (n_marked, n_files) = (self.marked.len(), self.files_to_move(cx).len());
        let buttons = div()
            .flex()
            .flex_row()
            .flex_wrap()
            .gap_2()
            .p_1()
            .child(theme::button(
                "by-person-move",
                match &name {
                    Some(name) if n_marked > 0 => {
                        format!("印を付けた {n_marked} か所の {n_files} 件を {name} へ移す")
                    }
                    _ => "印を付けたフォルダを移す".to_owned(),
                },
                free && n_files > 0,
                cx.listener(|b, _, _, cx| b.move_marked(cx)),
            ))
            .child(theme::button(
                "by-person-all",
                "別の人のいないものに全部印",
                self.current().is_some(),
                cx.listener(|b, _, _, cx| b.mark_clear_ones(cx)),
            ))
            .child(theme::checkbox(
                "by-person-only",
                "その人の分だけ移す",
                self.only_theirs,
                true,
                cx.listener(|b, _, _, cx| {
                    b.only_theirs = !b.only_theirs;
                    b.put_files(cx);
                }),
            ))
            .child(theme::checkbox(
                "by-person-faceless",
                "顔のないファイルも移す",
                self.with_faceless,
                true,
                cx.listener(|b, _, _, cx| {
                    b.with_faceless = !b.with_faceless;
                    b.put_files(cx);
                }),
            ))
            .child(theme::button(
                "by-person-close",
                "閉じる",
                true,
                cx.listener(|_, _, _, cx| cx.emit(Closed)),
            ));
        let nobody = self.people.is_empty();
        div()
            .id("by-person")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            // the screen under it is not clicked through the box
            .occlude()
            .absolute()
            .inset_0()
            .flex()
            .flex_col()
            .bg(theme::bg())
            .child(buttons)
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .flex_row()
                    .child(
                        div()
                            .w(px(240.))
                            .h_full()
                            .flex_none()
                            .border_r_1()
                            .border_color(theme::line())
                            .child(
                                uniform_list(
                                    "by-person-list",
                                    self.people.len(),
                                    cx.processor(|this, range: Range<usize>, window, cx| {
                                        this.render_rows(range, window, cx)
                                    }),
                                )
                                .track_scroll(&self.scroll)
                                .size_full(),
                            )
                            .relative()
                            .vertical_scrollbar(&self.scroll),
                    )
                    .child(div().flex_1().min_w_0().h_full().map(|d| {
                        if nobody {
                            d.p_2()
                                .text_sm()
                                .text_color(theme::dim())
                                .child("候補のあるフォルダはありません")
                        } else {
                            d.child(self.grid.clone())
                        }
                    })),
            )
            .child(theme::key_hints(&[
                ("←→", "人物"),
                ("↑↓", "フォルダ"),
                ("Space", "印"),
                ("A", "別の人のいないものに全部印"),
                ("Enter", "印を付けたものを移す"),
                ("T", "その人の分だけ"),
                ("F", "顔のないファイルも"),
                ("Ctrl+Z", "元に戻す"),
                ("Esc", "閉じる"),
            ]))
    }
}

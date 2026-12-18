//! The 人物 screen (design doc 6.3; M3 plan 3.8): every person with a folder on the left (the face that stands for
//! them, name, category, how many files, how many of those may be someone else's), and the chosen person's files on
//! the right, cut into their subfolders. A file that may be someone else's (an outlier of match-people the owner has
//! not decided about) has a frame.
//!
//! Everyone is read at once, on the background executor, and only while the screen is the one shown: it has the files
//! of every person, so going from one to the next reads no database. Faces are read for the rows in view.
//!
//! Keys: `↑` `↓` `PageUp` `PageDown` `Home` `End` choose a person, `/` goes to the box that narrows the list by name
//! (`↑` `↓` work there too; `Enter` goes back to the list, `Esc` empties the box as well). `F2` renames the person (and
//! their folder), `G` moves the folder into another category folder, `X` takes the chosen files out (to another person,
//! a new one, or the folder for files whose person is not known), `Enter` opens the clicked file's folder in Explorer,
//! or the person's when none is, `Ctrl+Z` takes back as on 振り分け.

use std::ops::Range;
use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy, SharedString,
    Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};

use pmm_core::config::{RootKind, Settings};
use pmm_core::paths::join;
use pmm_db::people::Outlier;
use pmm_domain::people::TakeOut;
use pmm_domain::persons::person_name;
use pmm_domain::roster::{Entry, Held, Roster};

use crate::faces::FaceCache;
use crate::picker::{Choice, NO_PLACES, Picker, PickerEvent, places};
use crate::session::{PersonOp, Session};
use crate::text_input::{InputEvent, TextInput};
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, Section, ThumbGrid};

const FACE_SHOWN: f32 = 48.;
const ROW_HEIGHT: f32 = 56.;
const PAGE: isize = 10;
/// The most faces kept in memory (about 100 KB each).
pub const FACES_KEPT: usize = 600;

/// What the picker over the screen is asked for.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Step {
    /// `F2`: the person's new name (with the one they have)
    Name { person: i64, now: String },
    /// `G`: the category folder theirs goes into
    Category { person: i64 },
    /// `X`: where the files go
    Out { files: Vec<i64> },
    /// `X`, to a new person: their name
    OutName { files: Vec<i64> },
    /// and the category folder theirs is made in
    OutPlace { files: Vec<i64>, name: String },
}

/// The picker open over the screen.
struct Asking {
    step: Step,
    picker: Entity<Picker>,
    _sub: Subscription,
}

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
    picker: Option<Asking>,
    /// what `Enter` asked Explorer to show last
    pub opened: Option<PathBuf>,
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
            picker: None,
            opened: None,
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

    /// Shows `roster`, keeping the chosen person (listed even when a new name of theirs no longer holds the box's
    /// text), or, when they are gone, the one now in their place. The grid stays where it was.
    fn apply(&mut self, roster: Roster, cx: &mut Context<Self>) {
        let (before, row) = (self.person().cloned(), self.row());
        self.roster = Arc::new(roster);
        self.listed = self.roster.matching(&self.query);
        let at = before
            .as_ref()
            .and_then(|b| self.roster.people.iter().position(|p| p.id == b.id));
        if let Some(at) = at
            && let Err(gap) = self.listed.binary_search(&at)
        {
            self.listed.insert(gap, at);
        }
        if self.person().is_none()
            && let (Some(row), Some(last)) = (row, self.listed.len().checked_sub(1))
        {
            let next = self.listed[row.min(last)];
            self.selected = Some(self.roster.people[next].id);
        }
        self.keep_one_chosen();
        if self.person() != before.as_ref() {
            let same = self.person().map(|p| p.id) == before.map(|b| b.id);
            self.put_files(same, cx);
        }
        if self.row() != row {
            self.scroll_to_chosen();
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

    /// Puts the chosen person's files in the grid, from the top.
    fn show_files(&mut self, cx: &mut Context<Self>) {
        self.put_files(false, cx);
    }

    /// Puts the chosen person's files in the grid; `again`: those of the person already there, read again.
    fn put_files(&mut self, again: bool, cx: &mut Context<Self>) {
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
        self.grid.update(cx, |g, cx| {
            if again {
                g.replace_sections(ids, badges, sections, cx);
            } else {
                g.set_sections(ids, badges, sections, cx);
            }
        });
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

    /// The picker open over the screen.
    pub fn picker(&self) -> Option<&Entity<Picker>> {
        self.picker.as_ref().map(|a| &a.picker)
    }

    fn say(&self, text: impl Into<String>, cx: &mut Context<Self>) {
        self.session
            .update(cx, |s, cx| s.say(text.into(), true, cx));
    }

    /// Whether an operation can start now; says why not.
    fn ready(&self, cx: &mut Context<Self>) -> bool {
        let blocked = self.session.read(cx).moves_blocked();
        match blocked {
            Some(why) => {
                self.say(why, cx);
                false
            }
            None => true,
        }
    }

    /// `F2`: asks for the person's new name.
    pub fn rename(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.ready(cx) {
            return;
        }
        let Some(p) = self.person() else {
            return;
        };
        let Some((root, rel)) = &p.primary else {
            self.say(format!("{} には主フォルダがありません", p.name), cx);
            return;
        };
        let (person, now) = (p.id, person_name(root, rel));
        let title = format!("「{}」の新しい名前", p.name);
        let picker = cx.new(|cx| Picker::name(title, &now, "フォルダの名前も同じに変わります", cx));
        self.ask(Step::Name { person, now }, picker, window, cx);
    }

    /// `G`: asks for the category folder the person's folder goes into.
    pub fn change_category(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.ready(cx) {
            return;
        }
        let Some(p) = self.person() else {
            return;
        };
        let Some((root, rel)) = &p.primary else {
            self.say(format!("{} には主フォルダがありません", p.name), cx);
            return;
        };
        let parent = rel.rsplit_once('\\').map_or("", |(parent, _)| parent);
        let now = Choice::Place(root.clone(), parent.to_owned());
        let mut places = places(self.session.read(cx));
        places.retain(|(_, c)| *c != now);
        if places.is_empty() {
            self.say("ほかに分類フォルダがありません", cx);
            return;
        }
        let person = p.id;
        let title = format!("「{}」のフォルダを移す分類フォルダ", p.name);
        let picker = cx.new(|cx| Picker::list(title, places, cx));
        self.ask(Step::Category { person }, picker, window, cx);
    }

    /// `X`: asks where the chosen files go.
    pub fn take_out(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.ready(cx) {
            return;
        }
        let Some(person) = self.person().map(|p| p.id) else {
            return;
        };
        let chosen = self.grid.read(cx).selected_items();
        let files: Vec<i64> = chosen.into_iter().map(i64::from).collect();
        if files.is_empty() {
            self.say(
                "外へ出すファイルを選んでください（クリック。Ctrl+クリックで足す）",
                cx,
            );
            return;
        }
        let mut all = Vec::new();
        if let Some(to) = unsorted_label(&self.session.read(cx).settings) {
            all.push((format!("{to}（誰か分からない）"), Choice::Unsorted));
        }
        all.push(("新しい人物…".to_owned(), Choice::NewPerson));
        // two may have the same name, so the category is shown too
        let others = self.roster.people.iter();
        let others = others.filter(|p| p.id != person && p.primary.is_some());
        all.extend(others.map(|p| {
            let label = format!("{}　（{}）", p.name, p.category);
            (label, Choice::Person(p.id))
        }));
        let title = format!("選んだ {} 件を外へ出す先", files.len());
        let picker = cx.new(|cx| Picker::list(title, all, cx));
        self.ask(Step::Out { files }, picker, window, cx);
    }

    fn ask(
        &mut self,
        step: Step,
        picker: Entity<Picker>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        window.focus(&picker.focus_handle(cx), cx);
        self.picker = Some(Asking {
            step,
            _sub: cx.subscribe_in(&picker, window, Self::answered),
            picker,
        });
        cx.notify();
    }

    /// The picker's answer: the next thing to ask, or the operation.
    fn answered(
        &mut self,
        _: &Entity<Picker>,
        ev: &PickerEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let Some(Asking { step, .. }) = self.picker.take() else {
            return;
        };
        window.focus(&self.focus, cx);
        cx.notify();
        match (step, ev.clone()) {
            (Step::Name { person, now }, PickerEvent::Named(name)) => {
                if name != now {
                    self.run(PersonOp::Rename { person, name }, self.called(person), cx);
                }
            }
            (Step::Category { person }, PickerEvent::Chose(Choice::Place(root, rel))) => {
                let op = PersonOp::Category { person, root, rel };
                self.run(op, self.called(person), cx);
            }
            (Step::Out { files }, PickerEvent::Chose(Choice::Person(person))) => {
                let to = TakeOut::Person(person);
                self.run(PersonOp::TakeOut { files, to }, self.called(person), cx);
            }
            (Step::Out { files }, PickerEvent::Chose(Choice::Unsorted)) => {
                let who = unsorted_label(&self.session.read(cx).settings).unwrap_or_default();
                let to = TakeOut::Unsorted;
                self.run(PersonOp::TakeOut { files, to }, who, cx);
            }
            (Step::Out { files }, PickerEvent::Chose(Choice::NewPerson)) => {
                let title = format!("{} 件を移す新しい人物の名前", files.len());
                let below = "このあと、フォルダを作る分類フォルダを選びます";
                let picker = cx.new(|cx| Picker::name(title, "", below, cx));
                self.ask(Step::OutName { files }, picker, window, cx);
            }
            (Step::OutName { files }, PickerEvent::Named(name)) => {
                let places = places(self.session.read(cx));
                if places.is_empty() {
                    self.say(NO_PLACES, cx);
                    return;
                }
                let title = format!("「{name}」のフォルダを作る分類フォルダ");
                let picker = cx.new(|cx| Picker::list(title, places, cx));
                self.ask(Step::OutPlace { files, name }, picker, window, cx);
            }
            (Step::OutPlace { files, name }, PickerEvent::Chose(Choice::Place(root, parent))) => {
                let who = format!("新しい人物「{name}」");
                let to = TakeOut::New { root, parent, name };
                self.run(PersonOp::TakeOut { files, to }, who, cx);
            }
            _ => {}
        }
    }

    /// What the notes call a person.
    fn called(&self, person: i64) -> String {
        let p = self.roster.people.iter().find(|p| p.id == person);
        p.map_or_else(|| format!("人物 {person}"), |p| p.name.clone())
    }

    fn run(&mut self, op: PersonOp, who: String, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.person_op(op, who, cx));
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    /// `Enter`: the clicked file in its folder, in Explorer, or the person's folder when none is chosen.
    pub fn open(&mut self, cx: &mut Context<Self>) {
        let Some(p) = self.person() else {
            return;
        };
        let g = self.grid.read(cx);
        let file = (!g.selected_items().is_empty())
            .then(|| p.files.get(g.cursor()))
            .flatten();
        let at = match file {
            Some(f) => Some((&f.root, &f.rel_path)),
            None => p.primary.as_ref().map(|(root, rel)| (root, rel)),
        };
        let path = at.and_then(|(root, rel)| {
            let root = self.session.read(cx).settings.root(root)?;
            Some(PathBuf::from(join(&root.path, rel)))
        });
        let Some(path) = path else {
            self.say(format!("{} には主フォルダがありません", p.name), cx);
            return;
        };
        if file.is_none() {
            cx.open_with_system(&path);
        } else if !cfg!(test) {
            // (GPUI's test platform has no reveal_path)
            cx.reveal_path(&path);
        }
        self.opened = Some(path);
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        // the picker's input takes the typing
        if k.modifiers.alt || self.picker.is_some() {
            return;
        }
        let typing = self.filter.focus_handle(cx).is_focused(window);
        if typing && self.filter.read(cx).is_composing() {
            return;
        }
        if k.modifiers.control {
            if k.key == "z" && !typing {
                self.undo_last(cx);
                cx.stop_propagation();
            }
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
            "f2" => self.rename(window, cx),
            "g" => self.change_category(window, cx),
            "x" => self.take_out(window, cx),
            "enter" => self.open(cx),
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

/// The folder for files whose person is not known, as the owner sees it.
fn unsorted_label(settings: &Settings) -> Option<String> {
    let root = settings
        .roots
        .iter()
        .find(|r| r.kind == RootKind::Unsorted)?;
    Some(join(&root.name, &settings.move_.takeout_dir))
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
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        match &self.picker {
            Some(a) => a.picker.focus_handle(cx),
            None => self.focus.clone(),
        }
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
        let free = self.session.read(cx).moves_blocked().is_none();
        let someone = self.person().is_some();
        let chosen = self.grid.read(cx).selected_items().len();
        let buttons = div()
            .flex()
            .flex_row()
            .flex_wrap()
            .gap_2()
            .px_2()
            .pb_1()
            .child(theme::button(
                "rename",
                "名前 (F2)",
                free && someone,
                cx.listener(|p, _, window, cx| p.rename(window, cx)),
            ))
            .child(theme::button(
                "category",
                "分類 (G)",
                free && someone,
                cx.listener(|p, _, window, cx| p.change_category(window, cx)),
            ))
            .child(theme::button(
                "take-out",
                if chosen > 0 {
                    format!("選んだ {chosen} 件を外へ (X)")
                } else {
                    "選んだファイルを外へ (X)".to_owned()
                },
                free && chosen > 0,
                cx.listener(|p, _, window, cx| p.take_out(window, cx)),
            ))
            .child(theme::button(
                "open",
                "フォルダを開く (Enter)",
                someone,
                cx.listener(|p, _, _, cx| p.open(cx)),
            ))
            .child(theme::button(
                "people-undo",
                "元に戻す (Ctrl+Z)",
                free,
                cx.listener(|p, _, _, cx| p.undo_last(cx)),
            ));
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
            .child(buttons)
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
            .relative()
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
                ("F2", "名前"),
                ("G", "分類"),
                ("X", "選んだファイルを外へ"),
                ("Enter", "エクスプローラーで開く"),
                ("Ctrl+Z", "元に戻す"),
                ("Ctrl+ホイール", "サムネの大きさ"),
            ]))
            .children(self.picker().cloned())
    }
}

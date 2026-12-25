//! The 人物 screen (design doc 6.3; M3 plan 3.8): every person with a folder on the left (the face that stands for
//! them, name, category, how many files, how many of those may be someone else's), and the chosen person's files on
//! the right, cut into their subfolders. A file that may be someone else's (an outlier of match-people the owner has
//! not decided about) has a frame.
//!
//! Everyone is read at once ([`Everyone`]) with the files of every person, so going from one to the next reads no
//! database. Faces are read for the rows in view.
//!
//! Keys: `↑` `↓` `PageUp` `PageDown` `Home` `End` choose a person, `/` goes to the box that narrows the list by name
//! (`↑` `↓` work there too; `Enter` goes back to the list, `Esc` empties the box as well). `F2` renames the person (and
//! their folder), `G` moves the folder into another category folder, `M` makes them and another person
//! one (found by name; those match-people finds alike come first), `X` takes the chosen files out (to another person,
//! a new one, or the folder for files whose person is not known), `Enter` opens the clicked file's folder in Explorer,
//! or the person's when none is, `Ctrl+Z` takes back as on 振り分け.

use std::ops::Range;
use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy, SharedString,
    Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};

use pmm_domain::persons::person_name;
use pmm_domain::roster::{Entry, Held, Roster, keep_first};

use crate::everyone::{Everyone, FACES_KEPT, called, find, open_in_explorer, person_row, why};
use crate::faces::FaceCache;
use crate::keys::repeats;
use crate::merge_box::{MergeBox, MergeEvent};
use crate::picker::{Choice, Picker, PickerEvent, places};
use crate::session::{PersonOp, Session};
use crate::take_out::{self, Next, OutStep};
use crate::text_input::{InputEvent, TextInput};
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, Section, ThumbGrid};

const PAGE: isize = 10;

/// What the picker over the screen is asked for.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Step {
    /// `F2`: the person's new name (with the one they have)
    Name { person: i64, now: String },
    /// `G`: the category folder theirs goes into
    Category { person: i64 },
    /// `M`: who is the same person
    Same { person: i64 },
    /// `X`: where the files go
    Out { files: Vec<i64>, step: OutStep },
}

/// The picker open over the screen.
struct Asking {
    step: Step,
    picker: Entity<Picker>,
    _sub: Subscription,
}

pub struct PeopleScreen {
    session: Entity<Session>,
    everyone: Entity<Everyone>,
    roster: Arc<Roster>,
    /// [`Everyone::version`] of `roster`
    version: u64,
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
    picker: Option<Asking>,
    /// the box that asks before merging
    merging: Option<(Entity<MergeBox>, Subscription)>,
    /// what `Enter` asked Explorer to show last
    pub opened: Option<PathBuf>,
    _subs: Vec<Subscription>,
}

impl PeopleScreen {
    pub fn new(
        session: Entity<Session>,
        everyone: Entity<Everyone>,
        window: &mut Window,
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
        let faces = everyone.read(cx).faces.clone();
        let filter = cx.new(|cx| TextInput::new("", cx));
        let mut pictures = session.read(cx).pictures;
        let subs = vec![
            cx.observe(&session, move |this: &mut Self, s, cx| {
                let p = s.read(cx).pictures;
                if p != pictures {
                    // thumbnails were made: look again for those not found
                    pictures = p;
                    this.grid.update(cx, |g, cx| g.retry_missing(cx));
                }
                cx.notify();
            }),
            cx.observe(&everyone, |this: &mut Self, e, cx| {
                let (version, roster) = (e.read(cx).version, e.read(cx).roster.clone());
                if version != this.version {
                    this.version = version;
                    this.apply(roster, cx);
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
            everyone,
            roster: Arc::default(),
            version: 0,
            listed: Vec::new(),
            selected: None,
            filter,
            query: String::new(),
            grid,
            faces,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            picker: None,
            merging: None,
            opened: None,
            _subs: subs,
        }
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

    /// Shows `roster`, keeping the chosen person (listed even when a new name of theirs no longer holds the box's
    /// text), or the one they were merged into, or, when they are gone, the one now in their place. The grid stays
    /// where it was.
    fn apply(&mut self, roster: Arc<Roster>, cx: &mut Context<Self>) {
        let (before, row) = (self.person().cloned(), self.row());
        self.roster = roster;
        self.listed = self.roster.matching(&self.query);
        let at = before.as_ref().and_then(|b| {
            let id = *self.roster.merged.get(&b.id).unwrap_or(&b.id);
            self.roster.people.iter().position(|p| p.id == id)
        });
        if let Some(at) = at {
            self.selected = Some(self.roster.people[at].id);
            if let Err(gap) = self.listed.binary_search(&at) {
                self.listed.insert(gap, at);
            }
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

    /// Chooses the person `id` (or the one they were merged into), listing everyone again if the box hid them.
    pub fn show_person(&mut self, id: i64, cx: &mut Context<Self>) {
        let id = *self.roster.merged.get(&id).unwrap_or(&id);
        if !self.query.is_empty() {
            self.filter.update(cx, |f, cx| f.set_text("", cx));
            self.narrow(cx);
        }
        let row = self.listed().position(|p| p.id == id);
        match row {
            Some(row) => self.select(row, cx),
            None => self.say("その人物は一覧にいません", cx),
        }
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

    /// `M`: asks who is the same person as the chosen one. Those match-people finds alike come first.
    pub fn same(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.ready(cx) {
            return;
        }
        let Some(p) = self.person() else {
            return;
        };
        if p.primary.is_none() {
            self.say(format!("{} には主フォルダがありません", p.name), cx);
            return;
        }
        let person = p.id;
        let alike: Vec<(i64, f64)> = self
            .roster
            .pairs
            .iter()
            .filter_map(|q| {
                let score = q.likeness?.score;
                match (q.a.id == person, q.b.id == person) {
                    (true, _) => Some((q.b.id, score)),
                    (_, true) => Some((q.a.id, score)),
                    _ => None,
                }
            })
            .collect();
        // two may have the same name, so the category is shown too
        let line = |p: &Entry| format!("{}　（{}）", p.name, p.category);
        let first = alike.iter().filter_map(|(id, score)| {
            let q = find(&self.roster, *id).filter(|q| q.primary.is_some())?;
            let label = format!("{}　似ている度合い {score:.2}", line(q));
            Some((label, Choice::Person(q.id)))
        });
        let others = self.roster.people.iter().filter(|q| {
            q.id != person && q.primary.is_some() && alike.iter().all(|(id, _)| *id != q.id)
        });
        let all: Vec<_> = first
            .chain(others.map(|q| (line(q), Choice::Person(q.id))))
            .collect();
        if all.is_empty() {
            self.say("ほかに人物がいません", cx);
            return;
        }
        let title = format!("「{}」と同じ人", p.name);
        let picker = cx.new(|cx| Picker::list(title, all, cx));
        self.ask(Step::Same { person }, picker, window, cx);
    }

    /// Asks which of the two stays, then merges them.
    fn ask_merge(&mut self, a: i64, b: i64, window: &mut Window, cx: &mut Context<Self>) {
        let (Some(a), Some(b)) = (find(&self.roster, a), find(&self.roster, b)) else {
            return;
        };
        let (keep, away) = keep_first(a.side(), b.side());
        let ask = cx.new(|cx| MergeBox::new(keep, away, self.faces.clone(), cx));
        window.focus(&ask.focus_handle(cx), cx);
        let sub = cx.subscribe_in(&ask, window, |this, _, ev: &MergeEvent, window, cx| {
            this.merging = None;
            window.focus(&this.focus, cx);
            if let MergeEvent::Merge { keep, away } = ev {
                let op = PersonOp::Merge {
                    keep: keep.clone(),
                    away: away.clone(),
                    decided: false,
                };
                this.run(op, keep.name.clone(), cx);
            }
            cx.notify();
        });
        self.merging = Some((ask, sub));
        cx.notify();
    }

    /// The box that asks before merging.
    pub fn merging(&self) -> Option<&Entity<MergeBox>> {
        self.merging.as_ref().map(|(b, _)| b)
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
        let settings = self.session.read(cx).settings.clone();
        let picker = take_out::first(files.len(), person, &[], &self.roster, &settings, cx);
        let step = OutStep::To;
        self.ask(Step::Out { files, step }, picker, window, cx);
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
                    self.run(
                        PersonOp::Rename { person, name },
                        called(&self.roster, person),
                        cx,
                    );
                }
            }
            (Step::Category { person }, PickerEvent::Chose(Choice::Place(root, rel))) => {
                let op = PersonOp::Category { person, root, rel };
                self.run(op, called(&self.roster, person), cx);
            }
            (Step::Same { person }, PickerEvent::Chose(Choice::Person(other))) => {
                self.ask_merge(person, other, window, cx);
            }
            (Step::Out { files, step }, ev) => {
                let roster = self.roster.clone();
                match take_out::next(step, ev, files.len(), &roster, &self.session, cx) {
                    Next::Ask(step, picker) => {
                        self.ask(Step::Out { files, step }, picker, window, cx)
                    }
                    Next::Run(to, who) => self.run(PersonOp::TakeOut { files, to }, who, cx),
                    Next::Say(text) => self.say(text, cx),
                    Next::Nothing => {}
                }
            }
            _ => {}
        }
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
            Some(f) => Some((f.root.clone(), f.rel_path.clone())),
            None => p.primary.clone(),
        };
        let Some((root, rel)) = at else {
            self.say(format!("{} には主フォルダがありません", p.name), cx);
            return;
        };
        let is_file = file.is_some();
        self.opened = open_in_explorer(&self.session, &root, &rel, is_file, cx);
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        // the picker's input takes the typing
        if k.modifiers.alt || self.picker.is_some() || self.merging.is_some() {
            return;
        }
        let typing = self.filter.focus_handle(cx).is_focused(window);
        if typing && self.filter.read(cx).is_composing() {
            return;
        }
        if !typing && repeats(ev) {
            cx.stop_propagation();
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
            "m" => self.same(window, cx),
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
                let right = div()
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
                    });
                person_row(row, p, face, self.selected == Some(p.id), right)
                    .on_click(cx.listener(move |this, _, window, cx| {
                        window.focus(&this.focus, cx);
                        this.select(row, cx);
                    }))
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
            f.outlier.as_ref().map(|o| why(&self.roster, o)),
        ))
    }
}

fn badge(f: &Held) -> Option<Badge> {
    if f.outlier.is_some() {
        Some(Badge {
            text: "混入?".into(),
            color: theme::warn(),
            framed: true,
        })
    } else if f.failed {
        Some(Badge {
            text: "解析できない".into(),
            color: theme::bad(),
            framed: false,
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
        match (&self.picker, &self.merging) {
            (Some(a), _) => a.picker.focus_handle(cx),
            (_, Some((b, _))) => b.focus_handle(cx),
            _ => self.focus.clone(),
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
        let (loading, error) = {
            let e = self.everyone.read(cx);
            (e.loading, e.error.clone())
        };
        let nobody = if loading && everyone.is_empty() {
            Some("読んでいます…")
        } else if error.is_some() {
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
                "merge",
                "統合 (M)",
                free && someone,
                cx.listener(|p, _, window, cx| p.same(window, cx)),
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
            .when_some(error, |d, e| {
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
                ("M", "同じ人と統合"),
                ("X", "選んだファイルを外へ"),
                ("Enter", "エクスプローラーで開く"),
                ("Ctrl+Z", "元に戻す"),
                ("Ctrl+ホイール", "サムネの大きさ"),
            ]))
            .children(self.picker().cloned())
            .children(self.merging().cloned())
    }
}

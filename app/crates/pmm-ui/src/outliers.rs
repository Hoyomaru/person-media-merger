//! The 混入候補 screen (design doc 6.3; M3 plan 3.9): the persons with files in their folders that may be someone
//! else's, those with the most first, and the chosen person's such files, put together by the person each looks more
//! like. Below them, the faces of the two to compare.
//!
//! The order of the persons is made when the screen is opened and kept while it is shown, so deciding about files does
//! not make the list jump. A person leaves it with their last file, and the next one is chosen.
//!
//! Keys: `↑` `↓` `PageUp` `PageDown` `Home` `End` choose a person, `←` `→` a file (a click one, `Ctrl`+click more, `A`
//! all), `Space` shows it large (there the keys below are about the file shown). `X` takes the chosen files out (the
//! person they look more like is the first choice), `K` says they are this person's (never an outlier again), `S`
//! passes them over until the app is closed, `V` shows those passed over too (`S` takes them back there), `Enter`
//! shows the file in Explorer, `Ctrl+Z` takes the last of `X` `K` `S` back.

use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};
use std::ops::Range;
use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy, SharedString,
    Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};

use pmm_core::paths::join;
use pmm_db::people::Outlier;
use pmm_domain::roster::{Entry, Held, Roster};

use crate::everyone::{Everyone, FACES_KEPT, called, find, open_in_explorer, person_row};
use crate::faces::{FaceCache, face_box};
use crate::keys::repeats;
use crate::large::{Ask, LargePictures, around};
use crate::picker::{Picker, PickerEvent};
use crate::session::{PersonOp, Session};
use crate::take_out::{self, Next, OutStep};
use crate::theme;
use crate::thumb_grid::{Badge, Section, ThumbGrid};

const FACE_COMPARED: f32 = 96.;
const PAGE: isize = 10;

/// The picker of `X`, open over the screen.
struct Asking {
    step: OutStep,
    files: Vec<i64>,
    picker: Entity<Picker>,
    _sub: Subscription,
}

pub struct OutliersScreen {
    session: Entity<Session>,
    everyone: Entity<Everyone>,
    roster: Arc<Roster>,
    /// [`Everyone::version`] of `roster`
    version: u64,
    /// [`Session::passed`] as last taken in
    passed: Arc<HashSet<i64>>,
    /// the persons listed, as (id, how many files)
    listed: Vec<(i64, usize)>,
    /// put the list in order again with the next reading
    reorder: bool,
    selected: Option<i64>,
    /// `V`: those passed over are shown too
    with_passed: bool,
    /// `Space`: the file is shown large
    large: bool,
    pictures: Entity<LargePictures>,
    pub grid: Entity<ThumbGrid>,
    faces: Entity<FaceCache>,
    scroll: UniformListScrollHandle,
    focus: FocusHandle,
    picker: Option<Asking>,
    /// what `Enter` asked Explorer to show last
    pub opened: Option<PathBuf>,
    _subs: Vec<Subscription>,
}

impl OutliersScreen {
    pub fn new(
        session: Entity<Session>,
        everyone: Entity<Everyone>,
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
        let pictures = cx.new(|_| LargePictures::default());
        let subs = vec![
            cx.observe(&pictures, |_, _, cx| cx.notify()),
            cx.observe(&session, |this: &mut Self, s, cx| {
                let passed = s.read(cx).passed.clone();
                if passed != this.passed {
                    this.passed = passed;
                    this.apply(cx);
                }
                cx.notify();
            }),
            cx.observe(&everyone, |this: &mut Self, e, cx| {
                let (version, roster) = (e.read(cx).version, e.read(cx).roster.clone());
                if version != this.version {
                    this.version = version;
                    this.roster = roster;
                    this.apply(cx);
                }
                cx.notify();
            }),
            cx.observe(&faces, |_, _, cx| cx.notify()),
            // the clicked file's faces are below the grid
            cx.observe(&grid, |_, _, cx| cx.notify()),
        ];
        OutliersScreen {
            session,
            everyone,
            roster: Arc::default(),
            version: 0,
            passed: Arc::default(),
            listed: Vec::new(),
            reorder: true,
            selected: None,
            with_passed: false,
            large: false,
            pictures,
            grid,
            faces,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            picker: None,
            opened: None,
            _subs: subs,
        }
    }

    /// The main window shows the screen: the list is put in order again.
    pub fn opened(&mut self, cx: &mut Context<Self>) {
        self.reorder = true;
        self.apply(cx);
        // the database may be read again now: that reading decides the order
        self.reorder = self.everyone.read(cx).loading;
    }

    /// The persons listed, as (name, how many files).
    pub fn listed(&self) -> Vec<(String, usize)> {
        let name = |id| called(&self.roster, id);
        self.listed.iter().map(|&(id, n)| (name(id), n)).collect()
    }

    /// The chosen person.
    pub fn person(&self) -> Option<&Entry> {
        find(&self.roster, self.selected?)
    }

    /// The files of `p` shown, each with why it is here.
    fn odd<'a>(&'a self, p: &'a Entry) -> impl Iterator<Item = (&'a Held, &'a Outlier)> {
        p.files
            .iter()
            .filter(|f| self.with_passed || !self.passed.contains(&f.id))
            .filter_map(|f| Some((f, f.outlier.as_ref()?)))
    }

    /// Takes in what was read or passed over: the chosen person stays, or, when they have nothing left, the one now
    /// in their place is chosen.
    fn apply(&mut self, cx: &mut Context<Self>) {
        let row = self.row();
        let before = self.selected;
        let people = self.roster.people.iter();
        let mut now: Vec<(i64, usize)> = people
            .filter(|p| p.n_outliers > 0)
            .map(|p| (p.id, self.odd(p).count()))
            .filter(|(_, n)| *n > 0)
            .collect();
        now.sort_by_key(|(_, n)| Reverse(*n));
        if !self.reorder {
            let place: HashMap<i64, usize> = self
                .listed
                .iter()
                .enumerate()
                .map(|(i, (id, _))| (*id, i))
                .collect();
            // new ones come last
            now.sort_by_key(|(id, _)| place.get(id).copied().unwrap_or(usize::MAX));
        }
        self.reorder = false;
        self.listed = now;
        if self.row().is_none() {
            let last = self.listed.len().saturating_sub(1);
            let next = self.listed.get(row.unwrap_or(0).min(last));
            self.selected = next.map(|(id, _)| *id);
        }
        if self.selected.is_none() {
            self.large = false;
        }
        self.put_files(self.selected == before, cx);
        if self.row() != row {
            self.scroll_to_chosen();
        }
    }

    /// The chosen person's place in the list.
    fn row(&self) -> Option<usize> {
        let id = self.selected?;
        self.listed.iter().position(|(p, _)| *p == id)
    }

    fn scroll_to_chosen(&self) {
        if let Some(row) = self.row() {
            self.scroll.scroll_to_item(row, ScrollStrategy::Nearest);
        }
    }

    /// Chooses the person in `row` of the list.
    pub fn select(&mut self, row: usize, cx: &mut Context<Self>) {
        let Some(&(id, _)) = self.listed.get(row) else {
            return;
        };
        if self.selected != Some(id) {
            self.selected = Some(id);
            self.put_files(false, cx);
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

    /// Puts the chosen person's files in the grid, by the person they look more like; `again`: those of the person
    /// already there. The cursor then stays at its place when its file is gone, so `→` chooses the next one.
    fn put_files(&mut self, again: bool, cx: &mut Context<Self>) {
        let (mut ids, mut badges) = (Vec::new(), Vec::new());
        let mut sections: Vec<Section> = Vec::new();
        if let Some(p) = self.person() {
            let place: HashMap<i64, usize> = self
                .roster
                .people
                .iter()
                .enumerate()
                .map(|(i, p)| (p.id, i))
                .collect();
            let mut odd: Vec<(&Held, &Outlier)> = self.odd(p).collect();
            // by the other's name (those like nobody last), the surest first
            odd.sort_by(|(f, a), (g, b)| {
                let at = |o: &Outlier| match o.other {
                    Some((id, _)) => (0, place.get(&id).copied().unwrap_or(usize::MAX), id),
                    None => (1, 0, 0),
                };
                let score = |o: &Outlier| o.other.map_or(0., |(_, s)| s);
                at(a)
                    .cmp(&at(b))
                    .then(score(b).total_cmp(&score(a)))
                    .then(f.id.cmp(&g.id))
            });
            let mut last = None;
            for (f, o) in odd {
                let other = o.other.map(|(id, _)| id);
                if last != Some(other) {
                    last = Some(other);
                    let title = other.map_or(
                        "この人らしくない（似ている人は分からない）".into(),
                        |id| {
                            SharedString::from(format!(
                                "{} のほうが似ている",
                                called(&self.roster, id)
                            ))
                        },
                    );
                    sections.push(Section {
                        title,
                        start: ids.len(),
                    });
                }
                ids.push(f.id as u32);
                badges.push(self.badge(f, o));
            }
        }
        self.grid.update(cx, |g, cx| {
            if !again {
                g.set_sections(ids, badges, sections, cx);
                return;
            }
            let (at, file) = (g.cursor(), g.item(g.cursor()));
            g.replace_sections(ids, badges, sections, cx);
            if g.item(g.cursor()) != file {
                g.set_cursor(at.min(g.items().len().saturating_sub(1)), cx);
            }
        });
    }

    fn badge(&self, f: &Held, o: &Outlier) -> Option<Badge> {
        let (text, color) = if self.passed.contains(&f.id) {
            ("見送り".into(), theme::dim())
        } else {
            (format!("{:.2}", o.other?.1).into(), theme::warn())
        };
        Some(Badge {
            text,
            color,
            framed: false,
        })
    }

    /// The file under the cursor, when it is chosen or shown large.
    pub fn file(&self, cx: &App) -> Option<&Held> {
        let g = self.grid.read(cx);
        if !self.large && g.selected_items().is_empty() {
            return None;
        }
        let id = i64::from(g.item(g.cursor())?);
        self.person()?.files.iter().find(|f| f.id == id)
    }

    /// What `X` `K` `S` are about: the file shown large, or the chosen ones.
    pub fn chosen(&self, cx: &App) -> Vec<i64> {
        if self.large {
            return self.file(cx).map(|f| f.id).into_iter().collect();
        }
        let items = self.grid.read(cx).selected_items();
        items.into_iter().map(i64::from).collect()
    }

    /// [`OutliersScreen::chosen`]; says so when nothing is.
    fn chosen_or_say(&self, cx: &mut Context<Self>) -> Option<Vec<i64>> {
        let files = self.chosen(cx);
        if files.is_empty() && self.person().is_some() {
            self.say("ファイルを選んでください（← → かクリック。A で全部）", cx);
        }
        Some(files).filter(|f| !f.is_empty())
    }

    /// `←` `→`: chooses one file: the one under the cursor when none is chosen, else the one before or after it.
    pub fn step_file(&mut self, by: isize, cx: &mut Context<Self>) {
        let large = self.large;
        self.grid.update(cx, |g, cx| {
            let Some(last) = g.items().len().checked_sub(1) else {
                return;
            };
            let here = !large && g.selected_items().is_empty();
            let by = if here { 0 } else { by };
            let at = g.cursor().saturating_add_signed(by).min(last);
            g.click(at, false, cx);
            g.set_cursor(at, cx);
        });
        cx.notify();
    }

    pub fn toggle_large(&mut self, cx: &mut Context<Self>) {
        self.large = !self.large && self.person().is_some();
        cx.notify();
    }

    pub fn toggle_passed(&mut self, cx: &mut Context<Self>) {
        self.with_passed = !self.with_passed;
        self.apply(cx);
        cx.notify();
    }

    fn say(&self, text: impl Into<String>, cx: &mut Context<Self>) {
        self.session
            .update(cx, |s, cx| s.say(text.into(), true, cx));
    }

    /// The picker open over the screen.
    pub fn picker(&self) -> Option<&Entity<Picker>> {
        self.picker.as_ref().map(|a| &a.picker)
    }

    /// `X`: asks where the chosen files go, first of all to the person they (most of them) look more like.
    pub fn take_out(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let blocked = self.session.read(cx).moves_blocked();
        if let Some(why) = blocked {
            self.say(why, cx);
            return;
        }
        let (Some(files), Some(p)) = (self.chosen_or_say(cx), self.person()) else {
            return;
        };
        let mut count: Vec<(i64, usize)> = Vec::new();
        let chosen = p.files.iter().filter(|f| files.contains(&f.id));
        for (id, _) in chosen.filter_map(|f| f.outlier.as_ref()?.other) {
            match count.iter_mut().find(|(q, _)| *q == id) {
                Some((_, n)) => *n += 1,
                None => count.push((id, 1)),
            }
        }
        count.sort_by_key(|(_, n)| Reverse(*n));
        let likely: Vec<i64> = count.into_iter().map(|(id, _)| id).collect();
        let settings = self.session.read(cx).settings.clone();
        let picker = take_out::first(files.len(), p.id, &likely, &self.roster, &settings, cx);
        self.ask(OutStep::To, files, picker, window, cx);
    }

    fn ask(
        &mut self,
        step: OutStep,
        files: Vec<i64>,
        picker: Entity<Picker>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        window.focus(&picker.focus_handle(cx), cx);
        self.picker = Some(Asking {
            step,
            files,
            _sub: cx.subscribe_in(&picker, window, Self::answered),
            picker,
        });
        cx.notify();
    }

    fn answered(
        &mut self,
        _: &Entity<Picker>,
        ev: &PickerEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let Some(Asking { step, files, .. }) = self.picker.take() else {
            return;
        };
        window.focus(&self.focus, cx);
        cx.notify();
        let roster = self.roster.clone();
        let n = files.len();
        match take_out::next(step, ev.clone(), n, &roster, &self.session, cx) {
            Next::Ask(step, picker) => self.ask(step, files, picker, window, cx),
            Next::Run(to, who) => {
                let op = PersonOp::TakeOut { files, to };
                self.session.update(cx, |s, cx| s.person_op(op, who, cx));
            }
            Next::Say(text) => self.say(text, cx),
            Next::Nothing => {}
        }
    }

    /// `K`: the chosen files are the person's.
    pub fn keep(&mut self, cx: &mut Context<Self>) {
        let (Some(files), Some(p)) = (self.chosen_or_say(cx), self.person()) else {
            return;
        };
        let (person, who) = (p.id, p.name.clone());
        self.session
            .update(cx, |s, cx| s.set_member(files, person, who, cx));
    }

    /// `S`: passes the chosen files over, or takes that back when all of them were.
    pub fn pass(&mut self, cx: &mut Context<Self>) {
        let Some(files) = self.chosen_or_say(cx) else {
            return;
        };
        let on = !files.iter().all(|f| self.passed.contains(f));
        self.session.update(cx, |s, cx| s.set_passed(files, on, cx));
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    /// `Enter`: the file in its folder, in Explorer, or the person's folder when none is chosen.
    pub fn open(&mut self, cx: &mut Context<Self>) {
        let file = self.file(cx);
        let at = match file {
            Some(f) => Some((f.root.clone(), f.rel_path.clone())),
            None => self.person().and_then(|p| p.primary.clone()),
        };
        let is_file = file.is_some();
        if let Some((root, rel)) = at {
            self.opened = open_in_explorer(&self.session, &root, &rel, is_file, cx);
        }
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        // the picker's input takes the typing
        if k.modifiers.alt || self.picker.is_some() {
            return;
        }
        if repeats(ev) {
            cx.stop_propagation();
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (true, "z") => self.undo_last(cx),
            (true, _) => return,
            (_, "up") => self.step(-1, cx),
            (_, "down") => self.step(1, cx),
            (_, "pageup") => self.step(-PAGE, cx),
            (_, "pagedown") => self.step(PAGE, cx),
            (_, "home") => self.step(isize::MIN, cx),
            (_, "end") => self.step(isize::MAX, cx),
            (_, "left") => self.step_file(-1, cx),
            (_, "right") => self.step_file(1, cx),
            (_, "a") if !self.large => self.grid.update(cx, |g, cx| g.select_all(cx)),
            (_, "space") => self.toggle_large(cx),
            (_, "escape") if self.large => self.toggle_large(cx),
            (_, "x") => self.take_out(window, cx),
            (_, "k") => self.keep(cx),
            (_, "s") => self.pass(cx),
            (_, "v") => self.toggle_passed(cx),
            (_, "enter") => self.open(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    /// The faces below the grid: the person's and the one the file looks more like.
    fn compared(&self, cx: &App) -> Vec<i64> {
        let other = self.file(cx).and_then(|f| f.outlier.as_ref()?.other);
        let other = other.and_then(|(id, _)| find(&self.roster, id));
        let both = self.person().into_iter().chain(other);
        both.filter_map(|p| p.face).collect()
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        let roster = self.roster.clone();
        let rows: Vec<(usize, &Entry, usize)> = range
            .filter_map(|row| {
                let &(id, n) = self.listed.get(row)?;
                Some((row, find(&roster, id)?, n))
            })
            .collect();
        let mut shown: Vec<i64> = rows.iter().filter_map(|(_, p, _)| p.face).collect();
        shown.extend(self.compared(cx));
        self.faces.update(cx, |f, cx| {
            f.want(shown.iter().copied(), cx);
            f.trim(&shown, FACES_KEPT, window);
        });
        rows.into_iter()
            .map(|(row, p, n)| {
                let face = p.face.and_then(|id| self.faces.read(cx).get(id));
                let right = div()
                    .child(div().text_color(theme::warn()).child(format!("{n} 件")))
                    .child(
                        div()
                            .text_color(theme::dim())
                            .child(format!("全 {} 件", p.files.len())),
                    );
                person_row(row, p, face, self.selected == Some(p.id), right)
                    .on_click(cx.listener(move |this, _, window, cx| {
                        window.focus(&this.focus, cx);
                        this.select(row, cx);
                    }))
                    .into_any_element()
            })
            .collect()
    }

    /// The file's person and the one it looks more like, side by side.
    fn compare_box(&self, f: &Held, o: &Outlier, cx: &App) -> gpui::AnyElement {
        let one = |p: Option<&Entry>, name: String, line: String| {
            let face = p.and_then(|p| p.face);
            let image = face.and_then(|id| self.faces.read(cx).get(id));
            div()
                .flex()
                .flex_row()
                .flex_1()
                .min_w_0()
                .items_center()
                .gap_2()
                .child(face_box(image, FACE_COMPARED))
                .child(
                    div()
                        .min_w_0()
                        .child(div().text_sm().truncate().child(name))
                        .child(div().text_xs().text_color(theme::dim()).child(line)),
                )
        };
        let own = o.own_score.map_or("比べられません".to_owned(), |s| {
            format!("このファイルと {s:.2}")
        });
        let p = self.person();
        let other = o.other.map(|(id, s)| {
            let line = format!("このファイルと {s:.2}（もっと似ている）");
            one(find(&self.roster, id), called(&self.roster, id), line)
        });
        div()
            .p_2()
            .border_t_1()
            .border_color(theme::line())
            .flex()
            .flex_col()
            .gap_1()
            .child(
                div()
                    .flex()
                    .flex_row()
                    .gap_2()
                    .child(one(
                        p,
                        format!("今の人物: {}", p.map_or("", |p| p.name.as_str())),
                        own,
                    ))
                    .child(other.unwrap_or_else(|| {
                        one(
                            None,
                            "もっと似ている人物は分からない".into(),
                            "この人の写真の多くと、顔が似ていません".into(),
                        )
                    })),
            )
            .child(
                div()
                    .text_xs()
                    .truncate()
                    .child(format!("{}\\{}", f.root, f.rel_path)),
            )
            .into_any_element()
    }

    /// What to read of the file in cell `at`.
    fn picture_at(&self, at: usize, cx: &App) -> Option<Ask> {
        let id = i64::from(self.grid.read(cx).item(at)?);
        let f = self.person()?.files.iter().find(|f| f.id == id)?;
        let s = self.session.read(cx);
        let path = s.settings.root(&f.root).map(|r| join(&r.path, &f.rel_path));
        let thumb = pmm_media::face::thumb_path(&s.data_dir, f.id);
        Some(Ask::new(path.map(Into::into), Some(thumb)))
    }

    fn large_box(&self, cx: &App) -> Option<gpui::AnyElement> {
        self.file(cx).filter(|_| self.large)?;
        let g = self.grid.read(cx);
        let got = self
            .picture_at(g.cursor(), cx)
            .and_then(|a| self.pictures.read(cx).get(&a));
        let caption = format!("{} / {}", g.cursor() + 1, g.items().len());
        Some(crate::large::large_box(got, caption))
    }
}

impl Focusable for OutliersScreen {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        match &self.picker {
            Some(a) => a.picker.focus_handle(cx),
            None => self.focus.clone(),
        }
    }
}

impl Render for OutliersScreen {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let places = if self.large {
            let g = self.grid.read(cx);
            around(g.cursor(), g.items().len())
        } else {
            Vec::new()
        };
        let asks = places
            .iter()
            .filter_map(|&at| self.picture_at(at, cx))
            .collect();
        self.pictures.update(cx, |p, cx| p.want(asks, window, cx));
        let (loading, error) = {
            let e = self.everyone.read(cx);
            (e.loading, e.error.clone())
        };
        let n_files: usize = self.listed.iter().map(|(_, n)| n).sum();
        let n_passed = self
            .roster
            .people
            .iter()
            .filter(|p| p.n_outliers > 0)
            .flat_map(|p| &p.files)
            .filter(|f| f.outlier.is_some() && self.passed.contains(&f.id))
            .count();
        let nobody = if !self.listed.is_empty() || error.is_some() {
            None
        } else if loading && self.roster.people.is_empty() {
            Some("読んでいます…")
        } else if n_passed > 0 {
            Some("残りはありません。見送ったものは V で出せます")
        } else {
            Some("混入候補はありません。候補は「処理」の「候補作り」で探します")
        };
        let stale = self.session.read(cx).stale_candidates();
        let free = self.session.read(cx).moves_blocked().is_none();
        let chosen = self.chosen(cx);
        let n = chosen.len();
        let all_passed = n > 0 && chosen.iter().all(|f| self.passed.contains(f));
        let what = if self.large {
            "この 1 件".to_owned()
        } else {
            format!("選んだ {n} 件")
        };
        let buttons = div()
            .flex()
            .flex_row()
            .flex_wrap()
            .gap_2()
            .px_2()
            .pb_1()
            .child(theme::button(
                "odd-out",
                format!("{what}を外へ (X)"),
                free && n > 0,
                cx.listener(|p, _, window, cx| p.take_out(window, cx)),
            ))
            .child(theme::button(
                "odd-keep",
                "この人で合っている (K)",
                free && n > 0,
                cx.listener(|p, _, _, cx| p.keep(cx)),
            ))
            .child(theme::button(
                "odd-pass",
                if all_passed {
                    "見送りを戻す (S)"
                } else {
                    "見送り (S)"
                },
                n > 0,
                cx.listener(|p, _, _, cx| p.pass(cx)),
            ))
            .child(theme::button(
                "odd-undo",
                "元に戻す (Ctrl+Z)",
                free,
                cx.listener(|p, _, _, cx| p.undo_last(cx)),
            ));
        let warn = |t: String| div().text_xs().text_color(theme::warn()).child(t);
        let title = self.person().map(|p| {
            let at = p
                .primary
                .as_ref()
                .map_or("主フォルダなし".to_owned(), |(root, rel)| {
                    format!("{root}\\{rel}")
                });
            (p.name.clone(), at)
        });
        let compare = self
            .file(cx)
            .and_then(|f| Some(self.compare_box(f, f.outlier.as_ref()?, cx)));
        let large = self.large_box(cx);
        let list = div()
            .id("outliers-list")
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
                        "outlier-persons",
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
            .when_some(title, |d, (name, at)| {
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
                        ),
                )
            })
            .child(buttons)
            .child(
                div()
                    .relative()
                    .flex_1()
                    .min_h_0()
                    .child(self.grid.clone())
                    .children(large),
            )
            .children(compare);
        div()
            .id("outliers")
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
                    .child(
                        div()
                            .text_sm()
                            .child(format!("{} 人　{n_files} 件", self.listed.len())),
                    )
                    .when(n_passed > 0, |d| {
                        d.child(theme::button(
                            "odd-passed",
                            if self.with_passed {
                                format!("見送った {n_passed} 件を隠す (V)")
                            } else {
                                format!("見送った {n_passed} 件も出す (V)")
                            },
                            true,
                            cx.listener(|p, _, _, cx| p.toggle_passed(cx)),
                        ))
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
                ("↑↓", "人物"),
                ("←→", "ファイル"),
                ("A", "全部選ぶ"),
                ("Space", "大きく見る"),
                ("X", "外へ"),
                ("K", "この人で合っている"),
                ("S", "見送り"),
                ("V", "見送ったものも出す"),
                ("Enter", "エクスプローラーで開く"),
                ("Ctrl+Z", "元に戻す"),
            ]))
            .children(self.picker().cloned())
    }
}

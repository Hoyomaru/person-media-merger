//! The 振り分け screen (design doc 6.3, M2 plan 2.12): the sorting places as a tree on the left (each folder
//! holding files to sort, with how many and whether they make a candidate), the chosen folder's files as a grid
//! in the middle, and its three candidate persons on the right. A move works as in the watch window: it says
//! what it did in one line, with 「元に戻す」 for a few seconds.
//!
//! The screen shows a folder's own files (not those of the folders below it), as `J`/`K` judge them.
//!
//! A candidate marked 「場面」 comes from files without a face, by the place and the clothes (models plan 3.21),
//! with the two pictures most alike. It is a hint: `J`/`K`, 「候補あり」 and 「残り」 go as if it were not there.
//!
//! Keys (the tree has the focus): the tree's (`↑` `↓` `←` `→` …), `1` `2` `3` move to that candidate,
//! `D` then `1` `2` `3`: that candidate is not who the files are (they are not offered for them again; `D` or
//! `Esc` lets it be), `J`/`K` the next / previous folder with a candidate, `S` passes the folder over (again, or `Ctrl+Z`: takes it back),
//! `F` whether the files without a face go too, `L` 「残り」 (only what has no candidate), `Ctrl+Z` takes back
//! the move just made (later, the newest operation still in effect, as on 「記録」), `/` finds a person (or a group's folder) by name to move to, `N` makes a new person (a name, then the
//! category folder to make its folder in), `A` chooses every file (a click chooses one, `Ctrl`+click more; a
//! move takes the chosen files, or all shown when none is), `E` lets the keys choose files (arrows, `Enter` chooses
//! or lets go, `E` or `Esc` ends it), `T` whether `1` `2` `3` take only the files of that person (a mixed folder),
//! `Space` shows the clicked file large (`←` `→` the others, `Enter` chooses it, `Space` or `Esc` back), `R` makes the candidates again (after a new person was made, say) while
//! the sorting goes on, `B` the folders of one person side by side, to move many at once ([`ByPerson`]).
//!
//! After a move the next folder with a candidate comes up by itself: a key held down does nothing there, nor does one
//! pressed in the first moment ([`SwapGuard`]).

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, SharedString, Subscription, Window,
    div, prelude::*, px,
};

use pmm_domain::lookup::{Cand, Level};
use pmm_domain::sorting::{SortIndex, View, ViewKind};

use crate::by_person::{ByPerson, Closed, why_mixed};
use crate::faces::FaceCache;
use crate::keys::repeats;
use crate::large::{Ask, LargePictures, around};
use crate::picker::{Choice, NO_PLACES, Picker, PickerEvent, groups, places};
use crate::session::{JobKind, Session, SwapGuard, Written, persons_of};
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, ThumbGrid};
use crate::tree::{Tree, TreeNode};

type Key = (String, String);

const FACE_SHOWN: f32 = 64.;
/// How many faces stay read, besides those shown.
const FACES_KEPT: usize = 200;
const TICK: Duration = Duration::from_millis(100);

/// What the picker over the screen is asked for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Step {
    /// `/`: a person by name
    Find,
    /// `N`: the new person's name
    Name,
    /// `N`: where the new person's folder goes
    Place { name: String },
}

/// The picker open over the screen.
pub struct Asking {
    pub step: Step,
    pub picker: Entity<Picker>,
    /// the files to move, as they were when it opened
    files: Vec<i64>,
    _sub: Subscription,
}

/// The tree's nodes, the folder whose own files each node shows (`None`: it holds none), and its title.
pub struct Built {
    pub nodes: Vec<TreeNode>,
    pub node_key: Vec<Option<Key>>,
    pub titles: Vec<String>,
}

/// Builds the tree of the sorting places: node 0 holds the places, a place holds its folders. With `rest`,
/// only the folders without a candidate (and those above them).
pub fn build(ix: &SortIndex, rest: bool) -> Built {
    let mut nodes =
        vec![TreeNode::new("振り分ける場所", None).with_detail(format!("{} 件", ix.len()))];
    let mut node_key: Vec<Option<Key>> = vec![None];
    let mut titles = vec![String::new()];
    let mut node_of: HashMap<Key, u32> = HashMap::new();
    for (key, name) in ix.places() {
        nodes.push(TreeNode::new(name.clone(), Some(0)));
        node_key.push(None);
        titles.push(name);
        node_of.insert(key, (nodes.len() - 1) as u32);
    }
    for f in ix.place_folders() {
        if rest && f.has_candidate {
            continue;
        }
        let Some(&place_node) = node_of.get(&f.place) else {
            continue;
        };
        let depth = if f.place.1.is_empty() {
            0
        } else {
            f.place.1.split('\\').count()
        };
        let low: Vec<&str> = if f.key.1.is_empty() {
            Vec::new()
        } else {
            f.key.1.split('\\').collect()
        };
        let spelled: Vec<&str> = if f.rel.is_empty() {
            Vec::new()
        } else {
            f.rel.split('\\').collect()
        };
        let mut parent = place_node;
        for d in depth..low.len() {
            let k = (f.key.0.clone(), low[..=d].join("\\"));
            parent = match node_of.get(&k) {
                Some(&n) => n,
                None => {
                    let name = spelled.get(d).copied().unwrap_or(low[d]).to_owned();
                    nodes.push(TreeNode::new(name.clone(), Some(parent)));
                    node_key.push(None);
                    titles.push(name);
                    let n = (nodes.len() - 1) as u32;
                    node_of.insert(k, n);
                    n
                }
            };
        }
        // `parent` is now the folder's own node (the place's, for files right in it)
        let n = parent as usize;
        let mut detail = format!("{} 件", f.n_files);
        if f.has_candidate {
            detail.push_str(" · 候補あり");
        }
        nodes[n] = nodes[n].clone().with_detail(detail).warned(f.has_candidate);
        node_key[n] = Some(f.key.clone());
    }
    Built {
        nodes,
        node_key,
        titles,
    }
}

/// Why a file could not be analysed, for the owner: the worker's words, the common ones in Japanese.
pub fn why_failed(reason: &str) -> String {
    match reason {
        "" => "理由は残っていません".into(),
        "empty file" => "中身が空です（0 バイト）".into(),
        "no frames decoded" => "動画のコマを 1 つも読めません".into(),
        "decode timed out" => "読み取りが終わりません（3 回とも時間切れ）".into(),
        "decoder process crashed" => "読み取りの途中で落ちます".into(),
        r if r.starts_with("image decode failed") => format!("画像として読めません（{r}）"),
        r => r.to_owned(),
    }
}

/// How many files the right side says the reason of.
const FAILED_SHOWN: usize = 3;

pub struct SortScreen {
    session: Entity<Session>,
    pub tree: Entity<Tree>,
    pub grid: Entity<ThumbGrid>,
    node_key: Vec<Option<Key>>,
    titles: Vec<String>,
    /// the folder shown and its view
    key: Option<Key>,
    view: View,
    /// the files in the grid
    shown: Vec<i64>,
    /// 「残り」: only the folders and files without a candidate
    rest: bool,
    /// a move takes the files without a face too
    with_faceless: bool,
    /// `T`: `1` `2` `3` take only the files that count for that person
    only_theirs: bool,
    /// `E`: the arrows go from file to file
    choosing: bool,
    generation: u64,
    faces: Entity<FaceCache>,
    offer_shown: bool,
    picker: Option<Asking>,
    /// `B`: the folders person by person, over the screen
    by_person: Option<(Entity<ByPerson>, Subscription)>,
    /// `Space`: the clicked file is shown large
    large: bool,
    pictures: Entity<LargePictures>,
    /// `D`: the next `1` `2` `3` (or click) says the files are not that candidate's, and moves nothing
    denying: bool,
    swap: SwapGuard,
    _subs: Vec<Subscription>,
}

impl SortScreen {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        let tree = cx.new(|cx| Tree::new(vec![TreeNode::new("振り分ける場所", None)], cx));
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
        let pictures = cx.new(|_| LargePictures::default());
        let mut made = session.read(cx).pictures;
        let subs = vec![
            cx.observe(&session, move |this: &mut Self, s, cx| {
                let g = s.read(cx).generation;
                if g != this.generation {
                    this.generation = g;
                    this.rebuild(cx);
                }
                let p = s.read(cx).pictures;
                if p != made {
                    // thumbnails were made: look again for those not found
                    made = p;
                    this.grid.update(cx, |g, cx| g.retry_missing(cx));
                }
                cx.notify();
            }),
            cx.observe(&tree, |this: &mut Self, _, cx| this.follow_tree(cx)),
            cx.observe(&faces, |_, _, cx| cx.notify()),
            cx.observe(&pictures, |_, _, cx| cx.notify()),
            cx.subscribe(&grid, |this: &mut Self, _, ev: &GridEvent, cx| match ev {
                GridEvent::Missing(files) => this.thumbs_missing(files, cx),
            }),
        ];
        cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor().timer(TICK).await;
                let alive = this.update(cx, |w, cx| {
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
        let swap = SwapGuard::new(&session.read(cx).index);
        let mut s = SortScreen {
            generation: session.read(cx).generation,
            session,
            tree,
            grid,
            node_key: vec![None],
            titles: vec![String::new()],
            key: None,
            view: empty_view(),
            shown: Vec::new(),
            rest: false,
            with_faceless: true,
            only_theirs: false,
            choosing: false,
            faces,
            offer_shown: false,
            picker: None,
            by_person: None,
            large: false,
            pictures,
            denying: false,
            swap,
            _subs: subs,
        };
        s.rebuild(cx);
        s
    }

    pub fn view(&self) -> &View {
        &self.view
    }

    /// The folder shown (its key), if any.
    pub fn folder(&self) -> Option<&Key> {
        self.key.as_ref()
    }

    /// The faces and pictures of the candidates.
    pub fn faces(&self) -> &Entity<FaceCache> {
        &self.faces
    }

    pub fn shown(&self) -> &[i64] {
        &self.shown
    }

    pub fn rest(&self) -> bool {
        self.rest
    }

    pub fn with_faceless(&self) -> bool {
        self.with_faceless
    }

    /// Builds the tree again from the session's index, keeping the folder shown (or, when it is gone, going on
    /// to the next one with a candidate).
    fn rebuild(&mut self, cx: &mut Context<Self>) {
        let index = self.session.read(cx).index.clone();
        let built = build(&index, self.rest);
        let keep = self.key.clone();
        let target = keep.as_ref().and_then(|k| {
            built
                .node_key
                .iter()
                .position(|n| n.as_ref() == Some(k))
                .or_else(|| {
                    let next = index.step_folder(Some(k), true)?;
                    built
                        .node_key
                        .iter()
                        .position(|n| n.as_ref() == Some(&next))
                })
        });
        self.node_key = built.node_key;
        self.titles = built.titles;
        self.tree.update(cx, |t, cx| {
            t.replace(built.nodes, cx);
            t.open_all(cx);
            if let Some(n) = target {
                t.reveal(n as u32, cx);
            }
        });
        // follow_tree runs from the observer too; the view must change even when the node number did not
        let denying = self.denying;
        let before = persons_of(&self.view);
        let files_before = self.view.files.clone();
        self.key = None;
        self.follow_tree(cx);
        let changed = self.key == keep && persons_of(&self.view) != before;
        self.swap.read_again(&index, changed);
        // another folder, or what a move left of this one: the same keys now stand for others
        let went_on = self.key != keep || (changed && self.view.files != files_before);
        if keep.is_some() && self.key.is_some() && went_on {
            self.swap.went_on();
        }
        // the same folder read again: what was asked with `D` still stands (else the next `1` would move files)
        self.denying = denying && self.key == keep;
    }

    /// Shows the folder of the selected row.
    fn follow_tree(&mut self, cx: &mut Context<Self>) {
        let node = self.tree.read(cx).selected_node() as usize;
        let key = self.node_key.get(node).cloned().flatten();
        if key == self.key && key.is_some() {
            return;
        }
        let index = self.session.read(cx).index.clone();
        self.view = match &key {
            Some(k) => index.folder_view(k, &self.titles[node]),
            None => empty_view(),
        };
        self.key = key;
        self.swap.chosen(); // unless it is `rebuild` that goes on: it says so after this
        self.denying = false;
        self.show_files(&index, cx);
        if self.shown.is_empty() {
            self.large = false;
            if self.choosing {
                self.toggle_choosing(cx);
            }
        }
        let cands = self.view.cands.clone();
        self.faces.update(cx, |f, cx| f.want_of(&cands, cx));
        cx.notify();
    }

    fn show_files(&mut self, index: &SortIndex, cx: &mut Context<Self>) {
        // 「残り」 hides the files that have a candidate, except in a folder without a decisive one (決め手なし):
        // the folder is listed there, so its files are all shown, to be moved one by one
        let hide_candidates = self.rest && self.view.has_candidate;
        self.shown = self
            .view
            .files
            .iter()
            .copied()
            .filter(|f| !hide_candidates || !index.file_has_candidate(*f))
            .collect();
        let badges = self
            .shown
            .iter()
            .map(|&f| {
                let (text, color) = if index.is_skipped(f) {
                    ("見送り", theme::warn())
                } else if index.failure(f).is_some() {
                    ("解析できない", theme::bad())
                } else if !index.analysed(f) {
                    ("未解析", theme::dim())
                } else if index.has_face(f) {
                    ("顔", theme::accent())
                } else if index.has_scene(f) {
                    ("顔なし・場面", theme::dim())
                } else {
                    ("顔なし", theme::dim())
                };
                Some(Badge {
                    text: SharedString::from(text),
                    color,
                    framed: false,
                })
            })
            .collect();
        let ids = self.shown.iter().map(|f| *f as u32).collect();
        self.grid.update(cx, |g, cx| g.set_items(ids, badges, cx));
    }

    /// Asks `thumbs` for the files the grid found no thumbnail of, those not analysed (an analysed file's
    /// thumbnail comes from the analysis; design doc 4.3).
    fn thumbs_missing(&mut self, files: &[u32], cx: &mut Context<Self>) {
        let index = self.session.read(cx).index.clone();
        let wanted: Vec<i64> = files
            .iter()
            .map(|f| i64::from(*f))
            .filter(|f| !index.analysed(*f))
            .collect();
        if !wanted.is_empty() {
            self.session.update(cx, |s, cx| s.ask_thumbs(wanted, cx));
        }
    }

    /// The files a move takes: the chosen ones, or, when none is, those shown without the faceless ones unless
    /// they go too.
    pub fn files_to_move(&self, cx: &App) -> Vec<i64> {
        let chosen = self.grid.read(cx).selected_items();
        if !chosen.is_empty() {
            return chosen.into_iter().map(i64::from).collect();
        }
        let index = &self.session.read(cx).index;
        self.shown
            .iter()
            .copied()
            .filter(|f| self.with_faceless || index.has_face(*f))
            .collect()
    }

    /// The files `1` `2` `3` move to `person`: as [`SortScreen::files_to_move`], and with `T` on only those that count
    /// for them (unless files are chosen: then those).
    pub fn files_for(&self, person: i64, cx: &App) -> Vec<i64> {
        if self.grid.read(cx).selected_items().is_empty() {
            let index = &self.session.read(cx).index;
            index.takes(&self.shown, person, self.with_faceless, self.only_theirs)
        } else {
            self.files_to_move(cx)
        }
    }

    /// What a move to `person` takes, when not all of it looks like them: the words, and whether some of it looks
    /// like someone else.
    pub fn mixed(&self, person: i64, cx: &App) -> Option<(String, bool)> {
        let files = self.files_for(person, cx);
        let index = &self.session.read(cx).index;
        let (others, rest) = index.not_theirs(&files, person);
        let why = why_mixed(others, rest)?;
        let t = format!("移すのは {} 件（{why}）", files.len());
        Some((t, others > 0))
    }

    pub fn only_theirs(&self) -> bool {
        self.only_theirs
    }

    /// `T`: whether `1` `2` `3` take only that person's files.
    pub fn toggle_only_theirs(&mut self, cx: &mut Context<Self>) {
        self.only_theirs = !self.only_theirs;
        cx.notify();
    }

    pub fn choosing(&self) -> bool {
        self.choosing
    }

    /// `E`: the keys go from file to file in the grid, or back to the tree.
    pub fn toggle_choosing(&mut self, cx: &mut Context<Self>) {
        self.choosing = !self.choosing && !self.shown.is_empty();
        let on = self.choosing;
        self.grid.update(cx, |g, cx| g.show_cursor(on, cx));
        cx.notify();
    }

    /// Chooses the file at the cursor, or lets it go.
    fn choose_file(&mut self, cx: &mut Context<Self>) {
        let at = self.large_at(cx);
        self.grid.update(cx, |g, cx| g.click(at, true, cx));
        cx.notify();
    }

    pub fn picker(&self) -> Option<&Asking> {
        self.picker.as_ref()
    }

    pub fn large(&self) -> bool {
        self.large
    }

    /// The files to move, when a move can start now.
    fn movable(&self, cx: &App) -> Option<Vec<i64>> {
        if self.session.read(cx).moves_blocked().is_some() {
            return None;
        }
        let files = self.files_to_move(cx);
        (!files.is_empty()).then_some(files)
    }

    /// Moves the files to the `n`th candidate (0-based).
    pub fn move_to(&mut self, n: usize, cx: &mut Context<Self>) {
        if self.view.kind != ViewKind::Ready {
            return;
        }
        let Some(c) = self.view.cands.get(n) else {
            return;
        };
        let person = c.person;
        if self.session.read(cx).moves_blocked().is_some() {
            return;
        }
        let files = self.files_for(person, cx);
        if files.is_empty() {
            return;
        }
        self.session
            .update(cx, |s, cx| s.sort_move(files, person, cx));
    }

    pub fn denying(&self) -> bool {
        self.denying
    }

    /// `D`: asks which candidate is not who the files are, or lets it be.
    pub fn toggle_deny(&mut self, cx: &mut Context<Self>) {
        self.denying =
            !self.denying && self.view.kind == ViewKind::Ready && !self.view.cands.is_empty();
        cx.notify();
    }

    /// `1` `2` `3` and a click on a candidate: moves the files there, or, after `D`, says they are not theirs.
    pub fn choose(&mut self, n: usize, cx: &mut Context<Self>) {
        if let Some(why) = self.swap.holds() {
            self.session.update(cx, |s, cx| s.say(why.into(), true, cx));
        } else if self.denying {
            self.deny(n, cx);
        } else {
            self.move_to(n, cx);
        }
    }

    /// The files (the chosen ones, or, when none is, those shown that have the `n`th candidate) are not that person's.
    fn deny(&mut self, n: usize, cx: &mut Context<Self>) {
        let Some(person) = self.view.cands.get(n).map(|c| c.person) else {
            return; // no such candidate: still asked
        };
        self.denying = false;
        cx.notify();
        let index = self.session.read(cx).index.clone();
        let chosen = self.grid.read(cx).selected_items();
        let files: Vec<i64> = if chosen.is_empty() {
            let of = |f: &i64| index.is_candidate(*f, person);
            self.shown.iter().copied().filter(of).collect()
        } else {
            chosen.into_iter().map(i64::from).collect()
        };
        if files.is_empty() {
            return;
        }
        let who = index
            .person(person)
            .map_or_else(|| format!("人物 {person}"), |p| p.name.clone());
        self.session.update(cx, |s, cx| {
            s.decide(Written::NotMember { files, person, who }, cx)
        });
    }

    /// `/`: find a person, or a group's folder, by name to move the files to.
    pub fn find_person(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(files) = self.movable(cx) else {
            return;
        };
        let index = self.session.read(cx).index.clone();
        let persons = index.persons_matching("").into_iter();
        let mut all: Vec<_> = persons
            .map(|p| (p.name.clone(), Choice::Person(p.id)))
            .collect();
        all.extend(groups(self.session.read(cx)));
        let title = format!("{} 件を移す人物かグループを名前で探す", files.len());
        let p = cx.new(|cx| Picker::list(title, all, cx));
        self.open_picker(Step::Find, p, files, window, cx);
    }

    /// `N`: a new person; first its name.
    pub fn new_person(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(files) = self.movable(cx) else {
            return;
        };
        let title = format!("{} 件を移す新しい人物の名前", files.len());
        let below = "このあと、フォルダを作る分類フォルダを選びます";
        let p = cx.new(|cx| Picker::name(title, "", below, cx));
        self.open_picker(Step::Name, p, files, window, cx);
    }

    fn open_picker(
        &mut self,
        step: Step,
        picker: Entity<Picker>,
        files: Vec<i64>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        window.focus(&picker.focus_handle(cx), cx);
        self.large = false;
        self.picker = Some(Asking {
            step,
            files,
            _sub: cx.subscribe_in(&picker, window, Self::answered),
            picker,
        });
        cx.notify();
    }

    pub fn by_person(&self) -> Option<&Entity<ByPerson>> {
        self.by_person.as_ref().map(|(b, _)| b)
    }

    /// `B`: the folders of one person side by side.
    pub fn open_by_person(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let (session, faces) = (self.session.clone(), self.faces.clone());
        let (faceless, only) = (self.with_faceless, self.only_theirs);
        let b = cx.new(|cx| ByPerson::new(session, faces, faceless, only, cx));
        window.focus(&b.focus_handle(cx), cx);
        let sub = cx.subscribe_in(&b, window, |this, _, _: &Closed, window, cx| {
            this.by_person = None;
            window.focus(&this.tree.focus_handle(cx), cx);
            cx.notify();
        });
        self.by_person = Some((b, sub));
        self.large = false;
        cx.notify();
    }

    pub fn close_picker(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.picker = None;
        window.focus(&self.tree.focus_handle(cx), cx);
        cx.notify();
    }

    /// The picker's answer: the next thing to ask, or the move.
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
        self.close_picker(window, cx);
        match (step, ev.clone()) {
            (Step::Name, PickerEvent::Named(name)) => {
                let places = places(self.session.read(cx));
                if places.is_empty() {
                    self.session
                        .update(cx, |s, cx| s.say(NO_PLACES.into(), true, cx));
                    return;
                }
                let title = format!("「{name}」のフォルダを作る分類フォルダ");
                let p = cx.new(|cx| Picker::list(title, places, cx));
                self.open_picker(Step::Place { name }, p, files, window, cx);
            }
            (Step::Find, PickerEvent::Chose(Choice::Person(person))) => {
                self.session
                    .update(cx, |s, cx| s.sort_move(files, person, cx));
            }
            (Step::Find, PickerEvent::Chose(Choice::Group(root, rel))) => {
                self.session
                    .update(cx, |s, cx| s.group_move(files, root, rel, cx));
            }
            (Step::Place { name }, PickerEvent::Chose(Choice::Place(root, rel))) => {
                self.session
                    .update(cx, |s, cx| s.new_person_move(files, root, rel, name, cx));
            }
            _ => {}
        }
    }

    /// `A`: every file shown is chosen, or none.
    pub fn select_all(&mut self, cx: &mut Context<Self>) {
        self.grid.update(cx, |g, cx| g.select_all(cx));
        cx.notify();
    }

    /// `Space`: the clicked file large, or back.
    pub fn toggle_large(&mut self, cx: &mut Context<Self>) {
        self.large = !self.large && !self.shown.is_empty();
        cx.notify();
    }

    /// `←` `→` while large: the previous / next file.
    fn large_step(&mut self, forward: bool, cx: &mut Context<Self>) {
        let n = self.shown.len();
        if n == 0 {
            return;
        }
        self.grid.update(cx, |g, cx| {
            let c = g.cursor();
            let next = if forward {
                (c + 1) % n
            } else {
                (c + n - 1) % n
            };
            g.set_cursor(next, cx);
        });
        cx.notify();
    }

    /// The keys that come before the tree's: `Space`, `←` `→` and `Esc` of the large view.
    fn on_key_first(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        let covered = self.picker.is_some() || self.by_person.is_some();
        if k.modifiers.control || k.modifiers.alt || covered {
            return;
        }
        let step = |this: &mut Self, rows, cells, cx: &mut Context<Self>| {
            this.grid.update(cx, |g, cx| g.step_cursor(rows, cells, cx));
        };
        match (self.large, k.key.as_str()) {
            (_, "space") | (true, "escape") => self.toggle_large(cx),
            (true, "left") => self.large_step(false, cx),
            (true, "right") => self.large_step(true, cx),
            (true, "enter") if !ev.is_held => self.choose_file(cx),
            (false, key) if self.choosing => match key {
                "left" => step(self, 0, -1, cx),
                "right" => step(self, 0, 1, cx),
                "up" => step(self, -1, 0, cx),
                "down" => step(self, 1, 0, cx),
                "enter" if !ev.is_held => self.choose_file(cx),
                "escape" => self.toggle_choosing(cx),
                _ => return,
            },
            _ => return,
        }
        cx.stop_propagation();
    }

    /// The next (or previous) folder with a candidate.
    pub fn step(&mut self, forward: bool, cx: &mut Context<Self>) {
        let index = self.session.read(cx).index.clone();
        let Some(next) = index.step_folder(self.key.as_ref(), forward) else {
            return;
        };
        if let Some(n) = self.node_key.iter().position(|k| k.as_ref() == Some(&next)) {
            self.tree.update(cx, |t, cx| t.reveal(n as u32, cx));
        }
    }

    /// `S`: passes the folder's files over, or takes that back when all of them were.
    pub fn skip(&mut self, cx: &mut Context<Self>) {
        if self.view.files.is_empty() {
            return;
        }
        let index = self.session.read(cx).index.clone();
        let on = !self.view.files.iter().all(|f| index.is_skipped(*f));
        // taking it back leaves those that were passed over before as they are
        let changed = |f: &i64| index.is_skipped(*f) != on;
        let files = self.view.files.iter().copied().filter(changed).collect();
        let title = self.view.title.clone();
        self.session
            .update(cx, |s, cx| s.decide(Written::Skip { files, title, on }, cx));
    }

    /// 「メインで開く」: shows folder `key` (a sorting place key): itself when it holds files to sort, otherwise
    /// the first folder under it that does (「残り」 goes off when it hides them). Nothing changes when none is.
    pub fn open_folder(&mut self, key: &Key, cx: &mut Context<Self>) {
        if !self.reveal_under(key, cx) && self.rest {
            self.rest = false;
            self.rebuild(cx);
            self.reveal_under(key, cx);
        }
    }

    fn reveal_under(&mut self, key: &Key, cx: &mut Context<Self>) -> bool {
        let inside = |k: &Key| {
            k.0 == key.0
                && (key.1.is_empty()
                    || k.1 == key.1
                    || k.1
                        .strip_prefix(key.1.as_str())
                        .is_some_and(|r| r.starts_with('\\')))
        };
        let found = self
            .node_key
            .iter()
            .enumerate()
            .filter_map(|(n, k)| k.as_ref().filter(|k| inside(k)).map(|k| (k, n)))
            .min();
        match found {
            Some((_, n)) => {
                self.tree.update(cx, |t, cx| t.reveal(n as u32, cx));
                true
            }
            None => false,
        }
    }

    pub fn toggle_rest(&mut self, cx: &mut Context<Self>) {
        self.rest = !self.rest;
        self.rebuild(cx);
        cx.notify();
    }

    pub fn toggle_faceless(&mut self, cx: &mut Context<Self>) {
        self.with_faceless = !self.with_faceless;
        cx.notify();
    }

    /// `R`: makes the candidates again; the files can be moved meanwhile.
    pub fn remake_candidates(&mut self, cx: &mut Context<Self>) {
        self.session
            .update(cx, |s, cx| s.start(JobKind::MatchPeople, cx));
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        // the picker's input takes the typing
        if k.modifiers.alt || self.picker.is_some() || self.by_person.is_some() {
            return;
        }
        if repeats(ev) && !matches!(k.key.as_str(), "j" | "k") {
            cx.stop_propagation();
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (false, "/") => self.find_person(window, cx),
            (false, "n") => self.new_person(window, cx),
            (false, "a") => self.select_all(cx),
            (false, "1" | "2" | "3") => {
                let n: usize = k.key.parse().unwrap_or(1);
                self.choose(n - 1, cx);
            }
            (false, "d") => self.toggle_deny(cx),
            (false, "escape") if self.denying => self.toggle_deny(cx),
            (false, "j") => self.step(true, cx),
            (false, "k") => self.step(false, cx),
            (false, "s") => self.skip(cx),
            (false, "f") => self.toggle_faceless(cx),
            (false, "t") => self.toggle_only_theirs(cx),
            (false, "e") => self.toggle_choosing(cx),
            (false, "b") => self.open_by_person(window, cx),
            (false, "l") => self.toggle_rest(cx),
            (false, "r") => self.remake_candidates(cx),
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
    ) -> gpui::AnyElement {
        let s = self.session.read(cx);
        let (name, has_dest) = match s.index.person(c.person) {
            Some(p) => (p.name.clone(), p.dest.is_some()),
            None => (format!("人物 {}", c.person), false),
        };
        let mut detail = vec![format!("{} 件", c.n_files)];
        match c.level {
            Level::High | Level::Mid => {
                detail.insert(0, format!("似ている度合い {}", c.level.label()));
            }
            Level::Scene => detail.insert(0, "場面（参考）".to_owned()),
            Level::None => {}
        }
        if c.n_same > 0 {
            detail.push("同じファイルあり".to_owned());
        }
        if !has_dest {
            detail.push("移す先なし".to_owned());
        }
        let denying = self.denying;
        let mixed = self.mixed(c.person, cx).filter(|_| !denying);
        let enabled = !busy && (has_dest || denying);
        let pair = crate::faces::pair_boxes(&self.faces, c, FACE_SHOWN, cx);
        div()
            .id(("sort-cand", i))
            .flex()
            .flex_row()
            .items_center()
            .gap_2()
            .p_1()
            .rounded_sm()
            .when(enabled, |d| {
                d.cursor_pointer()
                    .hover(|h| h.bg(theme::selected()))
                    .on_click(cx.listener(move |w, _, _, cx| w.choose(i, cx)))
            })
            .child(
                div()
                    .w(px(14.))
                    .text_color(if enabled && denying {
                        theme::warn()
                    } else if enabled {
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
                    )
                    .when_some(mixed, |d, (line, others)| {
                        let color = if others { theme::warn() } else { theme::dim() };
                        d.child(div().text_xs().text_color(color).child(line))
                    }),
            )
            .into_any_element()
    }

    /// The files shown that could not be analysed, and why (the first few), and what can be done.
    pub fn failed_lines(&self, cx: &App) -> Vec<String> {
        let index = &self.session.read(cx).index;
        let mut out: Vec<String> = Vec::new();
        let mut n = 0;
        for (f, why) in self
            .shown
            .iter()
            .filter_map(|f| Some((*f, index.failure(*f)?)))
        {
            n += 1;
            if n <= FAILED_SHOWN {
                let rel = index.rel_path(f).unwrap_or("");
                let name = rel.rsplit('\\').next().unwrap_or(rel);
                out.push(format!("{name}: {}", why_failed(why)));
            }
        }
        if n > 0 {
            out.insert(0, format!("解析できないファイル {n} 件"));
            if n > FAILED_SHOWN {
                out.push(format!("ほか {} 件", n - FAILED_SHOWN));
            }
            out.push("名前で探して（/）移せます。解析は「処理」でやり直せます".into());
        }
        out
    }

    /// The place of the file shown large.
    fn large_at(&self, cx: &App) -> usize {
        let last = self.shown.len().saturating_sub(1);
        self.grid.read(cx).cursor().min(last)
    }

    /// What to read of the file at `at`.
    fn picture_at(&self, at: usize, cx: &App) -> Option<Ask> {
        let s = self.session.read(cx);
        let f = *self.shown.get(at)?;
        let thumb = pmm_media::face::thumb_path(&s.data_dir, f);
        Some(Ask::new(s.index.path_of(f).map(Into::into), Some(thumb)))
    }

    fn large_box(&self, cx: &App) -> gpui::AnyElement {
        let at = self.large_at(cx);
        let file = self.shown.get(at).copied();
        let s = self.session.read(cx);
        let mut caption = format!(
            "{} / {}　{}",
            at + 1,
            self.shown.len(),
            file.and_then(|f| s.index.rel_path(f)).unwrap_or("")
        );
        if let Some(why) = file.and_then(|f| s.index.failure(f)) {
            caption.push_str(&format!("　解析できない: {}", why_failed(why)));
        }
        if self.grid.read(cx).is_selected(at) {
            caption.push_str("　✓ 選んでいます");
        }
        let got = self
            .picture_at(at, cx)
            .and_then(|a| self.pictures.read(cx).get(&a));
        crate::large::large_box(got, caption)
    }
}

fn empty_view() -> View {
    SortIndex::default().view(None, &[])
}

impl Focusable for SortScreen {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        match (&self.picker, &self.by_person) {
            (Some(a), _) => a.picker.focus_handle(cx),
            (None, Some((b, _))) => b.focus_handle(cx),
            (None, None) => self.tree.focus_handle(cx),
        }
    }
}

impl Render for SortScreen {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let places = if self.large {
            around(self.large_at(cx), self.shown.len())
        } else {
            Vec::new()
        };
        let asks = places
            .iter()
            .filter_map(|&at| self.picture_at(at, cx))
            .collect();
        self.pictures.update(cx, |p, cx| p.want(asks, window, cx));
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
        let blocked = blocked.filter(|_| !s.settling());
        let real = s.moves_for_real();
        let offer = s.undo_offer();
        let stale = s.stale_candidates();
        let making = s.queued(JobKind::MatchPeople);
        let can_make = s.worker.is_some() && !making;
        let v = &self.view;
        let summary = match (self.key.is_some(), v.kind) {
            (false, _) => {
                "左の木でフォルダを選んでください（J で次の候補ありのフォルダ）".to_owned()
            }
            (true, ViewKind::Empty | ViewKind::Outside | ViewKind::Unchecked) => {
                "ここに振り分けるファイルはありません".to_owned()
            }
            (true, ViewKind::NotAnalysed) => {
                format!("{} 件はまだ解析していません", v.n_unanalysed)
            }
            (true, ViewKind::Ready) => {
                let mut t = format!(
                    "{}　{} 件（顔あり {}・顔なし {}",
                    v.title,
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
                if v.cands.is_empty() {
                    t.push_str(" 候補なし");
                } else if v.cands.iter().all(|c| c.level == Level::Scene) {
                    t.push_str(" 場面の候補だけ");
                } else if !v.has_candidate {
                    t.push_str(" 決め手なし");
                }
                t
            }
        };
        let n_faceless = v.files.len() - v.n_face;
        let cands: Vec<_> = v
            .cands
            .clone()
            .iter()
            .enumerate()
            .map(|(i, c)| self.cand_row(i, c, busy, cx))
            .collect();
        let failed = self.failed_lines(cx);
        let (denying, has_cands) = (self.denying, !v.cands.is_empty());
        let rest = self.rest;
        let faceless = self.with_faceless;
        let (only, choosing) = (self.only_theirs, self.choosing);
        let chosen = self.grid.read(cx).selected_items().len();
        let picker = self.picker.as_ref().map(|a| a.picker.clone());
        let by_person = self.by_person.as_ref().map(|(b, _)| b.clone());
        let can_batch = self.session.read(cx).index.n_candidate_folders() > 0;
        let large = self.large.then(|| self.large_box(cx));
        div()
            .id("sort")
            .capture_key_down(cx.listener(Self::on_key_first))
            .on_key_down(cx.listener(Self::on_key))
            .relative()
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
                    .child(theme::button(
                        "rest",
                        if rest {
                            "すべて出す (L)"
                        } else {
                            "残りだけ (L)"
                        },
                        true,
                        cx.listener(|this, _, _, cx| this.toggle_rest(cx)),
                    ))
                    .child(theme::button(
                        "by-person",
                        "人物ごとにまとめて (B)",
                        can_batch,
                        cx.listener(|this, _, window, cx| this.open_by_person(window, cx)),
                    ))
                    .child(div().text_sm().child(summary))
                    .when_some(stale, |d, t| {
                        d.child(div().text_xs().text_color(theme::warn()).child(t))
                            .child(theme::button(
                                "remake",
                                if making {
                                    "候補を作り直しています…"
                                } else {
                                    "候補を作り直す (R)"
                                },
                                can_make,
                                cx.listener(|w, _, _, cx| w.remake_candidates(cx)),
                            ))
                    }),
            )
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .flex_row()
                    .child(
                        div()
                            .w(px(280.))
                            .h_full()
                            .border_r_1()
                            .border_color(theme::line())
                            .child(self.tree.clone()),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .h_full()
                            .flex()
                            .flex_col()
                            .child(div().flex_1().min_h_0().child(self.grid.clone()))
                            .child(
                                div()
                                    .flex()
                                    .flex_row()
                                    .items_center()
                                    .gap_2()
                                    .p_1()
                                    .border_t_1()
                                    .border_color(theme::line())
                                    .text_xs()
                                    .child(theme::button(
                                        "faceless",
                                        if faceless {
                                            format!("顔のない {n_faceless} 件も移す ✓ (F)")
                                        } else {
                                            format!("顔のない {n_faceless} 件は残す (F)")
                                        },
                                        n_faceless > 0 && chosen == 0,
                                        cx.listener(|this, _, _, cx| this.toggle_faceless(cx)),
                                    ))
                                    .child(theme::button(
                                        "only",
                                        if only {
                                            "その人の分だけ移す ✓ (T)"
                                        } else {
                                            "その人の分だけ移す (T)"
                                        },
                                        chosen == 0,
                                        cx.listener(|this, _, _, cx| this.toggle_only_theirs(cx)),
                                    ))
                                    .when(choosing, |d| {
                                        d.child(
                                            div()
                                                .text_color(theme::accent())
                                                .child("矢印でファイル・Enter で選ぶ・Esc で木へ戻る"),
                                        )
                                    })
                                    .when(chosen > 0, |d| {
                                        d.child(
                                            div()
                                                .text_color(theme::accent())
                                                .child(format!(
                                                    "選んだ {chosen} 件を移します（A で全部・もう一度で解除）"
                                                )),
                                        )
                                    }),
                            ),
                    )
                    .child(
                        div()
                            .w(px(330.))
                            .h_full()
                            .border_l_1()
                            .border_color(theme::line())
                            .flex()
                            .flex_col()
                            .gap_1()
                            .p_1()
                            .when(!real, |d| {
                                d.child(
                                    div()
                                        .text_xs()
                                        .text_color(theme::warn())
                                        .child("ファイルは動かしません（計画だけ）"),
                                )
                            })
                            .when_some(blocked, |d, why| {
                                d.child(div().text_xs().text_color(theme::warn()).child(why))
                            })
                            .when(denying, |d| {
                                d.child(
                                    div()
                                        .text_xs()
                                        .text_color(theme::warn())
                                        .child("この人ではない候補を 1 2 3 で選んでください（動かしません。Esc でやめる）"),
                                )
                            })
                            .children(cands)
                            .when(has_cands, |d| {
                                d.child(theme::button(
                                    "deny",
                                    if denying { "やめる (Esc)" } else { "この人ではない (D)" },
                                    true,
                                    cx.listener(|w, _, _, cx| w.toggle_deny(cx)),
                                ))
                            })
                            .when(!failed.is_empty(), |d| {
                                d.child(
                                    div()
                                        .pt_2()
                                        .flex()
                                        .flex_col()
                                        .text_xs()
                                        .text_color(theme::dim())
                                        .children(failed.into_iter().map(|l| div().child(l))),
                                )
                            })
                            .child(div().flex_1())
                            .when_some(offer, |d, _| {
                                d.child(theme::button(
                                    "sort-undo",
                                    "元に戻す (Ctrl+Z)",
                                    !busy,
                                    cx.listener(|w, _, _, cx| w.undo_last(cx)),
                                ))
                            }),
                    ),
            )
            .child(theme::key_hints(&[
                ("↑↓←→", "木"),
                ("1 2 3", "候補へ移す"),
                ("D 1 2 3", "この人ではない"),
                ("J K", "次・前の候補ありフォルダ"),
                ("S", "見送る"),
                ("F", "顔のないファイルも"),
                ("T", "その人の分だけ"),
                ("E", "ファイルを選ぶ"),
                ("B", "人物ごとにまとめて"),
                ("L", "残り"),
                ("/", "名前で探す"),
                ("N", "新しい人物"),
                ("A", "全部選ぶ"),
                ("Space", "大きく見る"),
                ("R", "候補を作り直す"),
                ("Ctrl+Z", "元に戻す"),
            ]))
            .children(large)
            .children(by_person)
            .children(picker)
    }
}

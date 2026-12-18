//! The 振り分け screen (design doc 6.3, M2 plan 2.12): the sorting places as a tree on the left (each folder
//! holding files to sort, with how many and whether they make a candidate), the chosen folder's files as a grid
//! in the middle, and its three candidate persons on the right. A move works as in the watch window: it says
//! what it did in one line, with 「元に戻す」 for a few seconds.
//!
//! The screen shows a folder's own files (not those of the folders below it), as `J`/`K` judge them.
//!
//! Keys (the tree has the focus): the tree's (`↑` `↓` `←` `→` …), `1` `2` `3` move to that candidate,
//! `J`/`K` the next / previous folder with a candidate, `S` passes the folder over (again: takes it back),
//! `F` whether the files without a face go too, `L` 「残り」 (only what has no candidate), `Ctrl+Z` takes back
//! the move just made (later, the newest operation still in effect, as on 「記録」), `/` finds a person by name to move to, `N` makes a new person (a name, then the
//! category folder to make its folder in), `A` chooses every file (a click chooses one, `Ctrl`+click more; a
//! move takes the chosen files, or all shown when none is), `Space` shows the clicked file large (`←` `→`
//! the others, `Space` or `Esc` back).

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, ObjectFit, SharedString,
    StyledImage, Subscription, Window, div, img, prelude::*, px,
};

use pmm_core::config::RootKind;
use pmm_domain::lookup::Cand;
use pmm_domain::sorting::{SortIndex, View, ViewKind};

use crate::faces::FaceCache;
use crate::session::Session;
use crate::text_input::{InputEvent, TextInput};
use crate::theme;
use crate::thumb_grid::{Badge, GridEvent, ThumbGrid};
use crate::tree::{Tree, TreeNode};

type Key = (String, String);

const FACE_SHOWN: f32 = 64.;
const TICK: Duration = Duration::from_millis(100);
/// How many of the picker's choices are listed at once.
const PICKER_ROWS: usize = 12;
/// Files shown large from the file itself (others, videos among them, from their thumbnail).
const IMAGE_EXTS: [&str; 6] = ["jpg", "jpeg", "png", "gif", "webp", "bmp"];

/// What a picker's line chooses.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Choice {
    Person(i64),
    /// a category folder (root, rel_dir) to make a new person's folder in
    Place(String, String),
}

/// The picker's step.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Step {
    /// `/`: a person by name
    Find,
    /// `N`: the new person's name
    Name,
    /// `N`: where the new person's folder goes
    Place { name: String },
}

/// A small box over the screen: an input, and the choices whose label holds its text.
pub struct Picker {
    pub step: Step,
    pub input: Entity<TextInput>,
    all: Vec<(String, Choice)>,
    /// indexes into `all` of the choices listed
    shown: Vec<usize>,
    selected: usize,
    /// the files to move, as they were when the picker opened
    files: Vec<i64>,
    _subs: Vec<Subscription>,
}

impl Picker {
    /// The labels listed, in order.
    pub fn labels(&self) -> Vec<&str> {
        self.shown.iter().map(|i| self.all[*i].0.as_str()).collect()
    }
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
    generation: u64,
    faces: Entity<FaceCache>,
    offer_shown: bool,
    picker: Option<Picker>,
    /// `Space`: the clicked file is shown large
    large: bool,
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
        let mut pictures = session.read(cx).pictures;
        let subs = vec![
            cx.observe(&session, move |this: &mut Self, s, cx| {
                let g = s.read(cx).generation;
                if g != this.generation {
                    this.generation = g;
                    this.rebuild(cx);
                }
                let p = s.read(cx).pictures;
                if p != pictures {
                    // thumbnails were made: look again for those not found
                    pictures = p;
                    this.grid.update(cx, |g, cx| g.retry_missing(cx));
                }
                cx.notify();
            }),
            cx.observe(&tree, |this: &mut Self, _, cx| this.follow_tree(cx)),
            cx.observe(&faces, |_, _, cx| cx.notify()),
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
            faces,
            offer_shown: false,
            picker: None,
            large: false,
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
        self.key = None;
        self.follow_tree(cx);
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
        self.show_files(&index, cx);
        if self.shown.is_empty() {
            self.large = false;
        }
        let wanted: Vec<i64> = self
            .view
            .cands
            .iter()
            .flat_map(|c| [c.pre_face, c.ref_face])
            .flatten()
            .collect();
        self.faces.update(cx, |f, cx| f.want(wanted, cx));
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
                } else if !index.analysed(f) {
                    ("未解析", theme::dim())
                } else if index.has_face(f) {
                    ("顔", theme::accent())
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

    pub fn picker(&self) -> Option<&Picker> {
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
        let Some(files) = self.movable(cx) else {
            return;
        };
        self.session
            .update(cx, |s, cx| s.sort_move(files, person, cx));
    }

    /// `/`: find a person by name to move the files to.
    pub fn find_person(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(files) = self.movable(cx) else {
            return;
        };
        let index = self.session.read(cx).index.clone();
        let all = index
            .persons_matching("")
            .into_iter()
            .map(|p| (p.name.clone(), Choice::Person(p.id)))
            .collect();
        self.open_picker(Step::Find, all, files, window, cx);
    }

    /// `N`: a new person; first its name.
    pub fn new_person(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(files) = self.movable(cx) else {
            return;
        };
        self.open_picker(Step::Name, Vec::new(), files, window, cx);
    }

    /// The category folders of the person roots, labelled with their root.
    fn places(&self, cx: &App) -> Vec<(String, Choice)> {
        let s = self.session.read(cx);
        let person_roots: Vec<&str> = s
            .settings
            .roots
            .iter()
            .filter(|r| r.kind == RootKind::Person)
            .map(|r| r.name.as_str())
            .collect();
        let got = pmm_db::folders::categories(&s.ro().lock().unwrap()).unwrap_or_default();
        got.into_iter()
            .filter(|(root, _)| person_roots.contains(&root.as_str()))
            .map(|(root, rel)| {
                let label = if rel.is_empty() {
                    root.clone()
                } else {
                    format!("{root}\\{rel}")
                };
                (label, Choice::Place(root, rel))
            })
            .collect()
    }

    fn open_picker(
        &mut self,
        step: Step,
        all: Vec<(String, Choice)>,
        files: Vec<i64>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let input = cx.new(|cx| match step {
            Step::Name => TextInput::for_name("", cx),
            _ => TextInput::new("", cx),
        });
        let subs = vec![
            cx.subscribe_in(
                &input,
                window,
                |this, _, ev: &InputEvent, window, cx| match ev {
                    InputEvent::Submit(text) => this.submit(text.clone(), window, cx),
                    InputEvent::Cancel => this.close_picker(window, cx),
                },
            ),
            cx.observe(&input, |this: &mut Self, _, cx| this.refilter(cx)),
        ];
        window.focus(&input.focus_handle(cx), cx);
        self.large = false;
        self.picker = Some(Picker {
            step,
            input,
            all,
            shown: Vec::new(),
            selected: 0,
            files,
            _subs: subs,
        });
        self.refilter(cx);
    }

    /// Lists the choices whose label holds the input's text (case ignored).
    fn refilter(&mut self, cx: &mut Context<Self>) {
        let Some(p) = self.picker.as_mut() else {
            return;
        };
        let q = p.input.read(cx).text().trim().to_lowercase();
        let shown: Vec<usize> = p
            .all
            .iter()
            .enumerate()
            .filter(|(_, (label, _))| label.to_lowercase().contains(&q))
            .map(|(i, _)| i)
            .collect();
        if shown != p.shown {
            p.shown = shown;
            p.selected = 0;
        }
        cx.notify();
    }

    pub fn close_picker(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.picker = None;
        window.focus(&self.tree.focus_handle(cx), cx);
        cx.notify();
    }

    /// `Enter` in the picker.
    fn submit(&mut self, text: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(p) = self.picker.as_ref() else {
            return;
        };
        if p.step == Step::Name {
            let files = p.files.clone();
            let places = self.places(cx);
            if places.is_empty() {
                self.close_picker(window, cx);
                self.session.update(cx, |s, cx| {
                    s.say(
                        "分類フォルダがありません。「フォルダの役割」画面で C で決めてください"
                            .into(),
                        true,
                        cx,
                    );
                });
                return;
            }
            let name = text.trim().to_owned();
            self.open_picker(Step::Place { name }, places, files, window, cx);
            return;
        }
        let at = p.selected;
        self.choose(at, window, cx);
    }

    /// Takes the `at`th choice listed.
    pub fn choose(&mut self, at: usize, window: &mut Window, cx: &mut Context<Self>) {
        let Some(p) = self.picker.as_ref() else {
            return;
        };
        let Some(&i) = p.shown.get(at) else {
            return;
        };
        let choice = p.all[i].1.clone();
        let (step, files) = (p.step.clone(), p.files.clone());
        self.close_picker(window, cx);
        match (step, choice) {
            (Step::Find, Choice::Person(person)) => {
                self.session
                    .update(cx, |s, cx| s.sort_move(files, person, cx));
            }
            (Step::Place { name }, Choice::Place(root, rel)) => {
                self.session
                    .update(cx, |s, cx| s.new_person_move(files, root, rel, name, cx));
            }
            _ => {}
        }
    }

    /// `↑` `↓` in the picker.
    fn picker_step(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(p) = self.picker.as_mut()
            && !p.shown.is_empty()
        {
            p.selected = p.selected.saturating_add_signed(by).min(p.shown.len() - 1);
            cx.notify();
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

    /// The keys that come before the tree's: the picker's `↑` `↓`, and `Space`, `←` `→` and `Esc` of the large
    /// view.
    fn on_key_first(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt {
            return;
        }
        if self.picker.is_some() {
            match k.key.as_str() {
                "up" => self.picker_step(-1, cx),
                "down" => self.picker_step(1, cx),
                _ => return,
            }
        } else {
            match (self.large, k.key.as_str()) {
                (_, "space") | (true, "escape") => self.toggle_large(cx),
                (true, "left") => self.large_step(false, cx),
                (true, "right") => self.large_step(true, cx),
                _ => return,
            }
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
        let (files, title) = (self.view.files.clone(), self.view.title.clone());
        self.session
            .update(cx, |s, cx| s.set_skip(files, on, title, cx));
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

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        // the picker's input takes the typing
        if k.modifiers.alt || self.picker.is_some() {
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (false, "/") => self.find_person(window, cx),
            (false, "n") => self.new_person(window, cx),
            (false, "a") => self.select_all(cx),
            (false, "1" | "2" | "3") => {
                let n: usize = k.key.parse().unwrap_or(1);
                self.move_to(n - 1, cx);
            }
            (false, "j") => self.step(true, cx),
            (false, "k") => self.step(false, cx),
            (false, "s") => self.skip(cx),
            (false, "f") => self.toggle_faceless(cx),
            (false, "l") => self.toggle_rest(cx),
            (true, "z") => self.undo_last(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    fn face(&self, id: Option<i64>, cx: &App) -> gpui::Div {
        let image = id.and_then(|i| self.faces.read(cx).get(i));
        crate::faces::face_box(image, FACE_SHOWN)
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
        if !c.level.label().is_empty() {
            detail.insert(0, format!("似ている度合い {}", c.level.label()));
        }
        if c.n_same > 0 {
            detail.push("同じファイルあり".to_owned());
        }
        if !has_dest {
            detail.push("移す先なし".to_owned());
        }
        let enabled = !busy && has_dest;
        let (pre_face, ref_face) = (self.face(c.pre_face, cx), self.face(c.ref_face, cx));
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
            .child(pre_face)
            .child(ref_face)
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
            .into_any_element()
    }

    fn picker_box(&self, p: &Picker, cx: &mut Context<Self>) -> gpui::AnyElement {
        let title = match &p.step {
            Step::Find => format!("{} 件を移す人物を名前で探す", p.files.len()),
            Step::Name => format!("{} 件を移す新しい人物の名前", p.files.len()),
            Step::Place { name } => format!("「{name}」のフォルダを作る分類フォルダ"),
        };
        let error = p.input.read(cx).error().map(str::to_owned);
        let first = p.selected.saturating_sub(PICKER_ROWS - 1);
        let rows: Vec<gpui::AnyElement> = p
            .shown
            .iter()
            .enumerate()
            .skip(first)
            .take(PICKER_ROWS)
            .map(|(at, i)| {
                div()
                    .id(("pick", at))
                    .px_1()
                    .text_sm()
                    .cursor_pointer()
                    .when(at == p.selected, |d| d.bg(theme::selected()))
                    .hover(|h| h.bg(theme::selected()))
                    .on_click(cx.listener(move |w, _, window, cx| w.choose(at, window, cx)))
                    .child(p.all[*i].0.clone())
                    .into_any_element()
            })
            .collect();
        let empty = match p.step {
            Step::Name => Some("このあと、フォルダを作る分類フォルダを選びます"),
            _ if p.shown.is_empty() => Some("当てはまるものがありません"),
            _ => None,
        };
        let hint = match p.step {
            Step::Name => "Enter 次へ · Esc やめる",
            _ => "↑↓ 選ぶ · Enter 決める · Esc やめる",
        };
        div()
            .absolute()
            .top(px(48.))
            .left_0()
            .right_0()
            .flex()
            .justify_center()
            .child(
                div()
                    .id("picker")
                    .w(px(440.))
                    .flex()
                    .flex_col()
                    .gap_1()
                    .p_2()
                    .bg(theme::panel())
                    .border_1()
                    .border_color(theme::line())
                    .rounded_md()
                    .child(div().text_sm().child(title))
                    .child(
                        div()
                            .px_1()
                            .border_1()
                            .border_color(theme::line())
                            .child(p.input.clone()),
                    )
                    .when_some(error, |d, e| {
                        d.child(div().text_xs().text_color(theme::warn()).child(e))
                    })
                    .children(rows)
                    .when_some(empty, |d, t| {
                        d.child(div().text_xs().text_color(theme::dim()).child(t))
                    })
                    .child(div().text_xs().text_color(theme::dim()).child(hint)),
            )
            .into_any_element()
    }

    fn large_box(&self, cx: &mut Context<Self>) -> gpui::AnyElement {
        let grid = self.grid.read(cx);
        let at = grid.cursor().min(self.shown.len().saturating_sub(1));
        let file = self.shown.get(at).copied();
        let s = self.session.read(cx);
        let path = file.and_then(|f| s.index.path_of(f));
        let thumb = file.map(|f| pmm_media::face::thumb_path(&s.data_dir, f));
        let is_image = path.as_deref().is_some_and(|p| {
            let ext = p.rsplit('.').next().unwrap_or("").to_lowercase();
            IMAGE_EXTS.contains(&ext.as_str())
        });
        let source: Option<PathBuf> = if is_image {
            path.as_ref().map(PathBuf::from)
        } else {
            thumb.clone()
        };
        let caption = format!(
            "{} / {}　{}",
            at + 1,
            self.shown.len(),
            file.and_then(|f| s.index.rel_path(f)).unwrap_or("")
        );
        div()
            .id("large")
            .absolute()
            .inset_0()
            .flex()
            .flex_col()
            .bg(theme::bg())
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .overflow_hidden()
                    .p_2()
                    .flex()
                    .justify_center()
                    .when_some(source, |d, src| {
                        d.child(
                            img(src)
                                .size_full()
                                // else a portrait one is laid out by its own shape, higher than the box
                                .max_h_full()
                                .object_fit(ObjectFit::Contain)
                                .with_fallback(move || match &thumb {
                                    Some(t) => img(t.clone())
                                        .size_full()
                                        .max_h_full()
                                        .object_fit(ObjectFit::Contain)
                                        .into_any_element(),
                                    None => div().into_any_element(),
                                }),
                        )
                    }),
            )
            .child(
                div()
                    .flex()
                    .flex_row()
                    .gap_2()
                    .p_1()
                    .text_sm()
                    .child(caption)
                    .child(
                        div()
                            .text_xs()
                            .text_color(theme::dim())
                            .child("← → 前・次 · Space / Esc 戻る"),
                    ),
            )
            .into_any_element()
    }
}

fn empty_view() -> View {
    SortIndex::default().view(None, &[])
}

impl Focusable for SortScreen {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        self.tree.focus_handle(cx)
    }
}

impl Render for SortScreen {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let s = self.session.read(cx);
        let blocked = s.moves_blocked();
        let busy = blocked.is_some();
        let blocked = blocked.filter(|_| !s.busy);
        let real = s.moves_for_real();
        let offer = s.undo_offer();
        let stale = s.stale_candidates();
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
                t.push('）');
                if v.cands.is_empty() {
                    t.push_str(" 候補なし");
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
        let rest = self.rest;
        let faceless = self.with_faceless;
        let chosen = self.grid.read(cx).selected_items().len();
        let picker = self.picker.as_ref().map(|p| self.picker_box(p, cx));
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
                    .child(div().text_sm().child(summary))
                    .when_some(stale, |d, t| {
                        d.child(div().text_xs().text_color(theme::warn()).child(t))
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
                            .w(px(300.))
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
                            .children(cands)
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
                ("J K", "次・前の候補ありフォルダ"),
                ("S", "見送る"),
                ("F", "顔のないファイルも"),
                ("L", "残り"),
                ("/", "名前で探す"),
                ("N", "新しい人物"),
                ("A", "全部選ぶ"),
                ("Space", "大きく見る"),
                ("Ctrl+Z", "元に戻す"),
            ]))
            .children(large)
            .children(picker)
    }
}

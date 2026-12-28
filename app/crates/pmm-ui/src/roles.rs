//! The 「フォルダの役割」 screen (design doc 2.4, 6.3; M2 plan 2.11): the nested tree of the person roots, each
//! folder with its role and how many files are below it. The ones the estimate was unsure of
//! (`needs_check`) stand out, and 「確かめる」 shows only them (with the folders above them). Right of the tree,
//! the chosen folder's statistics and the faces of its top 3 groups.
//!
//! Keys: the tree's (`↑` `↓` `←` `→` …), `C` category, `P` person, `G` keep as a group, `R` sort out,
//! `T` 「確かめる」 on and off. A role chosen here is the owner's (`role_source='owner'`): the estimate
//! never changes it, and it can be chosen before the analysis too (`G` for a folder of one source, #26).
//! The persons are brought in line right after.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, SharedString, Subscription, Window,
    div, prelude::*, px,
};

use pmm_db::folders::Folder;

use crate::everyone::FACES_KEPT;
use crate::faces::FaceCache;
use crate::keys::repeats;
use crate::session::{Session, role_label};
use crate::theme;
use crate::tree::{Tree, TreeNode};

const FACE_SHOWN: f32 = 96.;

/// The keys that choose a role, with their words.
pub const ROLE_KEYS: [(&str, &str, &str); 4] = [
    ("c", "category", "分類"),
    ("p", "person", "人物"),
    ("g", "group", "グループとして残す"),
    ("r", "sort", "振り分ける"),
];

/// The tree's nodes, and the folder (an index into the folders) of each; `None` for node 0 and for a root
/// without a row of its own.
pub struct Built {
    pub nodes: Vec<TreeNode>,
    pub node_folder: Vec<Option<usize>>,
}

/// What the tree shows after a folder's name.
pub fn detail(f: &Folder) -> String {
    let mut t = role_label(&f.role).to_owned();
    if f.by_owner {
        t.push_str("（決めた）");
    }
    if let Some(n) = f.n_tree {
        t.push_str(&format!(" · {n} 件"));
    }
    if f.needs_check {
        t.push_str(" · 確かめる");
    }
    t
}

/// The parent folder's path of `rel_dir` (`None` for a root's own "").
fn parent_dir(rel_dir: &str) -> Option<&str> {
    if rel_dir.is_empty() {
        return None;
    }
    Some(rel_dir.rfind('\\').map_or("", |i| &rel_dir[..i]))
}

/// Builds the tree of `folders`: node 0 holds the roots. With `only`, just those folders and the ones above
/// them.
pub fn build(folders: &[Folder], only: Option<&HashSet<i64>>) -> Built {
    let by_path: HashMap<(&str, &str), usize> = folders
        .iter()
        .enumerate()
        .map(|(i, f)| ((f.root.as_str(), f.rel_dir.as_str()), i))
        .collect();
    let mut order: Vec<usize> = match only {
        None => (0..folders.len()).collect(),
        Some(ids) => {
            let mut keep = HashSet::new();
            for (i, f) in folders.iter().enumerate() {
                if !ids.contains(&f.id) {
                    continue;
                }
                keep.insert(i);
                let mut dir = parent_dir(&f.rel_dir);
                while let Some(d) = dir {
                    if let Some(&p) = by_path.get(&(f.root.as_str(), d)) {
                        keep.insert(p);
                    }
                    dir = parent_dir(d);
                }
            }
            keep.into_iter().collect()
        }
    };
    // a folder after its parent, siblings by name
    order.sort_by(|&a, &b| {
        let (a, b) = (&folders[a], &folders[b]);
        a.root
            .cmp(&b.root)
            .then_with(|| a.rel_dir.split('\\').cmp(b.rel_dir.split('\\')))
    });
    let mut nodes = vec![
        TreeNode::new("人物別のルート", None).with_detail(format!("{} フォルダ", order.len())),
    ];
    let mut node_folder = vec![None];
    let mut node_of: HashMap<(&str, &str), u32> = HashMap::new();
    for i in order {
        let f = &folders[i];
        let parent = match parent_dir(&f.rel_dir) {
            None => 0,
            Some(_) => {
                // the nearest folder above that is shown, else the root's own node
                let mut dir = parent_dir(&f.rel_dir);
                let mut found = None;
                while let Some(d) = dir {
                    if let Some(&n) = node_of.get(&(f.root.as_str(), d)) {
                        found = Some(n);
                        break;
                    }
                    dir = parent_dir(d);
                }
                match found {
                    Some(n) => n,
                    None => {
                        // a root without a row of its own
                        nodes.push(TreeNode::new(f.root.clone(), Some(0)));
                        node_folder.push(None);
                        let n = (nodes.len() - 1) as u32;
                        node_of.insert((f.root.as_str(), ""), n);
                        n
                    }
                }
            }
        };
        let name = f
            .rel_dir
            .rsplit('\\')
            .next()
            .filter(|s| !s.is_empty())
            .unwrap_or(&f.root)
            .to_owned();
        nodes.push(
            TreeNode::new(name, Some(parent))
                .with_detail(detail(f))
                .warned(f.needs_check),
        );
        node_folder.push(Some(i));
        node_of.insert(
            (f.root.as_str(), f.rel_dir.as_str()),
            (nodes.len() - 1) as u32,
        );
    }
    Built { nodes, node_folder }
}

pub struct RolesScreen {
    session: Entity<Session>,
    folders: Arc<Vec<Folder>>,
    node_folder: Vec<Option<usize>>,
    pub tree: Entity<Tree>,
    /// 「確かめる」: the folders shown, fixed when it was turned on (so a folder just decided stays in view)
    check_only: Option<HashSet<i64>>,
    generation: u64,
    /// the screen is on the window (else the folders are read again when it is shown)
    shown: bool,
    /// the database may have changed since the folders were read
    behind: bool,
    loading: bool,
    error: Option<String>,
    faces: Entity<FaceCache>,
    _subs: Vec<Subscription>,
}

impl RolesScreen {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        let tree = cx.new(|cx| Tree::new(vec![TreeNode::new("読んでいます…", None)], cx));
        let faces = cx.new(|cx| FaceCache::new(session.clone(), cx));
        let subs = vec![
            cx.observe(&session, |this: &mut Self, s, cx| {
                let g = s.read(cx).generation;
                if g != this.generation {
                    this.generation = g;
                    if this.shown {
                        this.reload(cx);
                    } else {
                        this.behind = true;
                    }
                }
                cx.notify();
            }),
            cx.observe(&tree, |this: &mut Self, _, cx| {
                this.want_faces(cx);
                cx.notify();
            }),
            cx.observe(&faces, |_, _, cx| cx.notify()),
        ];
        let mut r = RolesScreen {
            generation: session.read(cx).generation,
            shown: true,
            behind: false,
            session,
            folders: Arc::new(Vec::new()),
            node_folder: vec![None],
            tree,
            check_only: None,
            loading: false,
            error: None,
            faces,
            _subs: subs,
        };
        r.reload(cx);
        r
    }

    /// The screen is shown again: the folders are read again if they may have changed. The old ones stay meanwhile.
    pub fn opened(&mut self, cx: &mut Context<Self>) {
        self.shown = true;
        if self.behind {
            self.reload(cx);
        }
    }

    /// Another screen is shown: nothing is read until this one is opened.
    pub fn hide(&mut self) {
        self.shown = false;
    }

    pub fn folders(&self) -> &[Folder] {
        &self.folders
    }

    pub fn loading(&self) -> bool {
        self.loading
    }

    pub fn checking(&self) -> bool {
        self.check_only.is_some()
    }

    /// The folder of the selected row, if it is one.
    pub fn selected(&self, cx: &App) -> Option<&Folder> {
        let node = self.tree.read(cx).selected_node() as usize;
        self.node_folder
            .get(node)
            .copied()
            .flatten()
            .map(|i| &self.folders[i])
    }

    /// Reads the folders again on the background executor, and builds the tree there.
    pub fn reload(&mut self, cx: &mut Context<Self>) {
        self.loading = true;
        self.behind = false;
        let ro = self.session.read(cx).ro_long();
        let only = self.check_only.clone();
        let work = cx.background_executor().spawn(async move {
            let folders = pmm_db::folders::folders(&ro.lock().unwrap())?;
            let built = build(&folders, only.as_ref());
            Ok::<_, rusqlite::Error>((folders, built))
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |r, cx| {
                r.loading = false;
                match got {
                    Ok((folders, built)) => {
                        r.error = None;
                        r.apply(folders, built, false, cx);
                    }
                    Err(e) => r.error = Some(format!("フォルダを読めません: {e}")),
                }
                cx.notify();
            });
        })
        .detach();
    }

    /// Shows `built`: in place when the same folders are shown as before (only their marks change), else as
    /// a new tree with the selected folder kept in view (always with `fresh`).
    fn apply(&mut self, folders: Vec<Folder>, built: Built, fresh: bool, cx: &mut Context<Self>) {
        let ids = |nf: &[Option<usize>], fs: &[Folder]| -> Vec<Option<i64>> {
            nf.iter().map(|i| i.map(|i| fs[i].id)).collect()
        };
        let same = !fresh
            && ids(&self.node_folder, &self.folders) == ids(&built.node_folder, &folders)
            && self.tree.read(cx).len() == built.nodes.len();
        let keep = self.selected(cx).map(|f| f.id);
        self.folders = Arc::new(folders);
        self.node_folder = built.node_folder;
        if same {
            self.tree.update(cx, |t, cx| {
                for (n, node) in built.nodes.into_iter().enumerate() {
                    t.set_detail(n as u32, node.detail, node.warn, cx);
                }
            });
        } else {
            let open_all = self.check_only.is_some();
            let node = keep.and_then(|id| {
                self.node_folder
                    .iter()
                    .position(|i| i.is_some_and(|i| self.folders[i].id == id))
            });
            self.tree.update(cx, |t, cx| {
                t.replace(built.nodes, cx);
                if open_all {
                    t.open_all(cx);
                }
                if let Some(n) = node {
                    t.reveal(n as u32, cx);
                }
            });
        }
        self.want_faces(cx);
    }

    /// 「確かめる」 on (only the folders to check, and those above them) or off (every folder).
    pub fn toggle_check(&mut self, cx: &mut Context<Self>) {
        self.check_only = match self.check_only {
            Some(_) => None,
            None => Some(
                self.folders
                    .iter()
                    .filter(|f| f.needs_check)
                    .map(|f| f.id)
                    .collect(),
            ),
        };
        let built = build(&self.folders, self.check_only.as_ref());
        let folders = self.folders.as_ref().clone();
        self.apply(folders, built, true, cx);
        cx.notify();
    }

    /// Chooses `role` for the selected folder (the owner's choice).
    pub fn choose(&mut self, role: &'static str, cx: &mut Context<Self>) {
        let Some(f) = self.selected(cx) else {
            return;
        };
        let (id, name) = (f.id, folder_name(f));
        self.session
            .update(cx, |s, cx| s.set_role(id, role, name, cx));
    }

    fn want_faces(&mut self, cx: &mut Context<Self>) {
        let Some(f) = self.selected(cx) else {
            return;
        };
        let ids = f.top_face_ids.clone();
        self.faces.update(cx, |f, cx| f.want(ids, cx));
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt {
            return;
        }
        if repeats(ev) {
            cx.stop_propagation();
            return;
        }
        if k.key == "t" {
            self.toggle_check(cx);
        } else if let Some((_, role, _)) = ROLE_KEYS.iter().find(|(key, _, _)| *key == k.key) {
            self.choose(role, cx);
        } else {
            return;
        }
        cx.stop_propagation();
    }

    fn side(&self, cx: &mut Context<Self>) -> gpui::AnyElement {
        let Some(f) = self.selected(cx).cloned() else {
            return div()
                .p_2()
                .text_sm()
                .text_color(theme::dim())
                .child("フォルダを選んでください")
                .into_any_element();
        };
        let path = if f.rel_dir.is_empty() {
            f.root.clone()
        } else {
            format!("{}\\{}", f.root, f.rel_dir)
        };
        let role = format!(
            "役割: {}（{}）",
            role_label(&f.role),
            if f.by_owner {
                "持ち主が決めた"
            } else {
                "推定"
            }
        );
        let pct = |v: Option<f64>| v.map_or("–".to_owned(), |v| format!("{:.0}%", v * 100.));
        let stats = match f.n_tree {
            None => vec!["まだ推定していません（件数と顔は推定のあとに出ます）".to_owned()],
            Some(n) => vec![
                format!(
                    "ファイル {n} 件（直下 {}）・顔あり {}",
                    f.n_direct.unwrap_or(0),
                    f.n_faced_tree.unwrap_or(0)
                ),
                format!(
                    "顔のまとまり {} · いちばん大きい {} · 2 番目 {}",
                    f.n_clusters.unwrap_or(0),
                    pct(f.top_share),
                    pct(f.second_share)
                ),
            ],
        };
        let faces: Vec<_> = f
            .top_face_ids
            .iter()
            .map(|id| {
                crate::faces::face_box(self.faces.read(cx).get(*id), FACE_SHOWN).into_any_element()
            })
            .collect();
        let no_faces = faces.is_empty() && f.n_tree.is_some();
        let buttons = ROLE_KEYS.iter().map(|(_, role, words)| {
            let role: &'static str = role;
            let current = f.role == role;
            theme::button(
                SharedString::from(format!("role-{role}")),
                *words,
                !current || !f.by_owner,
                cx.listener(move |this, _, _, cx| this.choose(role, cx)),
            )
        });
        div()
            .p_2()
            .flex()
            .flex_col()
            .gap_2()
            .child(div().text_sm().child(path))
            .child(div().text_sm().child(role))
            .when(f.needs_check, |d| {
                d.child(div().text_sm().text_color(theme::warn()).child(
                    if f.role == "person" {
                        "下のフォルダに別の人がいるようにも見えます。この人のフォルダなら「人物」、分類にするなら「分類」を選んでください"
                    } else {
                        "推定では決めきれませんでした。「グループとして残す」か「振り分ける」を選んでください"
                    },
                ))
            })
            .children(
                stats
                    .into_iter()
                    .map(|s| div().text_xs().text_color(theme::dim()).child(s)),
            )
            .child(div().flex().flex_row().gap_2().children(faces))
            .when(no_faces, |d| {
                d.child(
                    div()
                        .text_xs()
                        .text_color(theme::dim())
                        .child("顔のまとまりはありません"),
                )
            })
            .child(
                div()
                    .flex()
                    .flex_row()
                    .flex_wrap()
                    .gap_1()
                    .children(buttons),
            )
            .into_any_element()
    }
}

/// How a note calls a folder: its last name, or the root's.
fn folder_name(f: &Folder) -> String {
    f.rel_dir
        .rsplit('\\')
        .next()
        .filter(|s| !s.is_empty())
        .unwrap_or(&f.root)
        .to_owned()
}

impl Focusable for RolesScreen {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        self.tree.focus_handle(cx)
    }
}

impl Render for RolesScreen {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let shown = self.selected(cx).map(|f| f.top_face_ids.clone());
        self.faces.update(cx, |f, _| {
            f.trim(&shown.unwrap_or_default(), FACES_KEPT, window)
        });
        let n_check = self.folders.iter().filter(|f| f.needs_check).count();
        let checking = self.checking();
        let empty = !self.loading && self.folders.is_empty() && self.error.is_none();
        let side = self.side(cx);
        div()
            .id("roles")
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
                    .child(theme::checkbox(
                        "check-only",
                        "確かめるものだけ",
                        checking,
                        checking || n_check > 0,
                        cx.listener(|this, _, _, cx| this.toggle_check(cx)),
                    ))
                    .when(self.loading, |d| {
                        d.child(
                            div()
                                .text_xs()
                                .text_color(theme::dim())
                                .child("読んでいます…"),
                        )
                    }),
            )
            .when_some(self.error.clone(), |d, e| {
                d.child(div().p_2().text_sm().text_color(theme::bad()).child(e))
            })
            .when(empty, |d| {
                d.child(
                    div()
                        .p_2()
                        .text_sm()
                        .text_color(theme::dim())
                        .child("人物別のフォルダがまだありません。「処理」で走査してください"),
                )
            })
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .flex_row()
                    .child(
                        div()
                            .w(px(420.))
                            .h_full()
                            .border_r_1()
                            .border_color(theme::line())
                            .child(self.tree.clone()),
                    )
                    .child(div().flex_1().min_w_0().child(side)),
            )
            .child(theme::key_hints(&[
                ("↑↓←→", "木"),
                ("C", "分類"),
                ("P", "人物"),
                ("G", "グループとして残す"),
                ("R", "振り分ける"),
                ("T", "確かめるものだけ"),
                ("*", "全部開く"),
            ]))
    }
}

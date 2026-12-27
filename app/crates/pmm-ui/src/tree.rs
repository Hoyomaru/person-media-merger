//! A folder tree drawn as a flat virtualised list (M1 plan, A6), the minimum of M0's
//! `spikes/m0-gpui/src/tree.rs` (in git history) that the main window's lists (1.16) start from.
//!
//! Keys: `↑` `↓` `Home` `End` move, `→` opens (or goes into an open folder), `←` closes (or goes to the
//! parent), `*` opens everything, `-` closes everything but the root, `F2` renames the selected row. A click on a row
//! selects it, one on its arrow opens or closes it.
//! The tree never renames anything itself: `Enter` in the name input emits
//! [`TreeEvent::RenameRequested`], and the owner calls [`Tree::set_name`] once the folder really has
//! the new name.

use std::ops::Range;

use gpui::{
    App, Context, Entity, EventEmitter, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy,
    SharedString, Subscription, UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};
use gpui_kit::component::scroll::ScrollableElement;

use crate::text_input::{InputEvent, TextInput};
use crate::theme::{self, Icon};

pub const ROW_HEIGHT: f32 = 24.0;
const INDENT: f32 = 18.0;
/// The room of the arrow before a name.
const ARROW: f32 = 18.0;

/// One folder. Build a tree from a list where each node comes after its parent and node 0 is the root.
#[derive(Clone, Debug)]
pub struct TreeNode {
    pub name: SharedString,
    /// Shown dimmed after the name (a count, a role).
    pub detail: Option<SharedString>,
    /// The detail stands out (something to check).
    pub warn: bool,
    pub parent: Option<u32>,
    children: Vec<u32>,
    depth: u16,
    expanded: bool,
}

impl TreeNode {
    pub fn new(name: impl Into<SharedString>, parent: Option<u32>) -> Self {
        Self {
            name: name.into(),
            detail: None,
            warn: false,
            parent,
            children: Vec::new(),
            depth: 0,
            expanded: false,
        }
    }

    pub fn with_detail(mut self, detail: impl Into<SharedString>) -> Self {
        self.detail = Some(detail.into());
        self
    }

    pub fn warned(mut self, warn: bool) -> Self {
        self.warn = warn;
        self
    }
}

/// Fills in the children and depths; node 0 starts open.
///
/// # Panics
/// If `nodes` is empty, or a node's parent is not an earlier node.
fn link(mut nodes: Vec<TreeNode>) -> Vec<TreeNode> {
    assert!(!nodes.is_empty(), "a tree needs a root");
    for n in &mut nodes {
        n.children.clear();
        n.expanded = false;
    }
    for i in 1..nodes.len() {
        let p = nodes[i].parent.expect("only node 0 has no parent") as usize;
        assert!(p < i, "node {i} comes before its parent {p}");
        nodes[i].depth = nodes[p].depth + 1;
        nodes[p].children.push(i as u32);
    }
    nodes[0].expanded = true;
    nodes
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TreeEvent {
    /// `Enter` on an accepted name that differs from the current one.
    RenameRequested { node: u32, to: String },
}

struct Editing {
    node: u32,
    input: Entity<TextInput>,
    _sub: Subscription,
}

pub struct Tree {
    nodes: Vec<TreeNode>,
    visible: Vec<u32>,
    selected: usize,
    scroll: UniformListScrollHandle,
    focus: FocusHandle,
    editing: Option<Editing>,
}

impl EventEmitter<TreeEvent> for Tree {}

impl Tree {
    /// `nodes[0]` is the root and starts open; every other node must come after its parent.
    ///
    /// # Panics
    /// If `nodes` is empty, or a node's parent is not an earlier node.
    pub fn new(nodes: Vec<TreeNode>, cx: &mut Context<Self>) -> Self {
        let mut t = Self {
            nodes: link(nodes),
            visible: Vec::new(),
            selected: 0,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            editing: None,
        };
        t.rebuild();
        t
    }

    /// Shows other folders (as [`Tree::new`] takes them), keeping the focus; only the root is open and
    /// selected.
    pub fn replace(&mut self, nodes: Vec<TreeNode>, cx: &mut Context<Self>) {
        self.nodes = link(nodes);
        self.editing = None;
        self.selected = 0;
        self.rebuild();
        cx.notify();
    }

    pub fn node(&self, node: u32) -> &TreeNode {
        &self.nodes[node as usize]
    }

    pub fn len(&self) -> usize {
        self.nodes.len()
    }

    pub fn is_empty(&self) -> bool {
        self.nodes.is_empty()
    }

    /// The rows shown now (open folders' children included), as node numbers.
    pub fn visible(&self) -> &[u32] {
        &self.visible
    }

    /// The selected row (an index into [`Tree::visible`]).
    pub fn selected_row(&self) -> usize {
        self.selected
    }

    pub fn selected_node(&self) -> u32 {
        self.visible[self.selected]
    }

    /// Where row `i` is on the window (the list not scrolled).
    #[cfg(test)]
    pub(crate) fn row_at(&self, i: usize) -> gpui::Point<gpui::Pixels> {
        let list = self.scroll.0.borrow().base_handle.bounds();
        list.origin + gpui::point(px(120.), px((i as f32 + 0.5) * ROW_HEIGHT))
    }

    pub fn is_editing(&self) -> bool {
        self.editing.is_some()
    }

    /// The open name input, if any.
    pub fn editor(&self) -> Option<&Entity<TextInput>> {
        self.editing.as_ref().map(|e| &e.input)
    }

    /// Shows `name` for `node`; call it after the folder was really renamed.
    pub fn set_name(&mut self, node: u32, name: impl Into<SharedString>, cx: &mut Context<Self>) {
        self.nodes[node as usize].name = name.into();
        cx.notify();
    }

    /// Shows a new detail for `node`.
    pub fn set_detail(
        &mut self,
        node: u32,
        detail: Option<SharedString>,
        warn: bool,
        cx: &mut Context<Self>,
    ) {
        let n = &mut self.nodes[node as usize];
        if n.detail != detail || n.warn != warn {
            n.detail = detail;
            n.warn = warn;
            cx.notify();
        }
    }

    /// Opens the folders above `node` and selects it.
    pub fn reveal(&mut self, node: u32, cx: &mut Context<Self>) {
        let mut p = self.nodes[node as usize].parent;
        while let Some(i) = p {
            self.nodes[i as usize].expanded = true;
            p = self.nodes[i as usize].parent;
        }
        self.rebuild();
        self.select_node(node);
        self.scroll
            .scroll_to_item(self.selected, ScrollStrategy::Nearest);
        cx.notify();
    }

    /// Opens every folder, keeping the selected node selected.
    pub fn open_all(&mut self, cx: &mut Context<Self>) {
        self.expand_all();
        cx.notify();
    }

    fn expand_all(&mut self) {
        let cur = self.selected_node();
        self.nodes.iter_mut().for_each(|n| n.expanded = true);
        self.rebuild();
        self.select_node(cur);
    }

    fn rebuild(&mut self) {
        self.visible.clear();
        let mut stack = vec![0u32];
        while let Some(i) = stack.pop() {
            self.visible.push(i);
            let n = &self.nodes[i as usize];
            if n.expanded {
                stack.extend(n.children.iter().rev());
            }
        }
        self.selected = self.selected.min(self.visible.len() - 1);
    }

    fn select_node(&mut self, node: u32) {
        if let Some(pos) = self.visible.iter().position(|v| *v == node) {
            self.selected = pos;
        }
    }

    fn set_expanded(&mut self, node: u32, open: bool) {
        self.nodes[node as usize].expanded = open;
        self.rebuild();
        self.select_node(node);
    }

    /// A click on `node`: it is selected, and with `arrow` (on its arrow) opened or closed instead.
    fn click(&mut self, node: u32, arrow: bool, cx: &mut Context<Self>) {
        if self.editing.as_ref().is_some_and(|e| e.node == node) {
            return; // in the name input
        }
        self.editing = None;
        if arrow {
            let cur = self.selected_node();
            let open = !self.nodes[node as usize].expanded;
            self.set_expanded(node, open);
            // the selected row stays so, unless it is hidden now
            self.select_node(cur);
        } else {
            self.select_node(node);
        }
        cx.notify();
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        if self.editing.is_some() {
            // Keys typed into the name input bubble up here: leave them alone.
            return;
        }
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt {
            return;
        }
        let cur = self.selected_node();
        let n = &self.nodes[cur as usize];
        let has_children = !n.children.is_empty();
        match k.key.as_str() {
            "up" => self.selected = self.selected.saturating_sub(1),
            "down" => self.selected = (self.selected + 1).min(self.visible.len() - 1),
            "home" => self.selected = 0,
            "end" => self.selected = self.visible.len() - 1,
            "left" if n.expanded && has_children => self.set_expanded(cur, false),
            "left" => {
                if let Some(p) = n.parent {
                    self.select_node(p)
                }
            }
            "right" if has_children && n.expanded => self.selected += 1,
            "right" if has_children => self.set_expanded(cur, true),
            "right" => {}
            "*" => self.expand_all(),
            "8" if k.modifiers.shift => self.expand_all(),
            "-" => {
                self.nodes.iter_mut().for_each(|n| n.expanded = false);
                self.nodes[0].expanded = true;
                self.rebuild();
                self.selected = 0;
            }
            "f2" => {
                cx.stop_propagation();
                self.start_edit(window, cx);
                return;
            }
            _ => return,
        }
        cx.stop_propagation();
        self.scroll
            .scroll_to_item(self.selected, ScrollStrategy::Nearest);
        cx.notify();
    }

    /// F2: replace the selected row's name with a name input.
    fn start_edit(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let node = self.selected_node();
        let name = self.nodes[node as usize].name.clone();
        let input = cx.new(|cx| TextInput::for_name(&name, window, cx));
        let sub = cx.subscribe_in(
            &input,
            window,
            move |this, _, ev: &InputEvent, window, cx| {
                if let InputEvent::Submit(text) = ev
                    && text.as_str() != this.nodes[node as usize].name.as_ref()
                {
                    cx.emit(TreeEvent::RenameRequested {
                        node,
                        to: text.clone(),
                    });
                }
                this.editing = None;
                window.focus(&this.focus, cx);
                cx.notify();
            },
        );
        window.focus(&input.focus_handle(cx), cx);
        self.editing = Some(Editing {
            node,
            input,
            _sub: sub,
        });
        cx.notify();
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        range
            .map(|i| {
                let id = self.visible[i];
                let n = &self.nodes[id as usize];
                let arrow = (!n.children.is_empty()).then_some(if n.expanded {
                    Icon::ChevronDown
                } else {
                    Icon::ChevronRight
                });
                div()
                    .id(("row", i))
                    // Fill the whole width, so the selected row's background is not cut at the end of
                    // its text (M0 results 11).
                    .w_full()
                    .h(px(ROW_HEIGHT))
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_1()
                    .pl(px(4.0 + n.depth as f32 * INDENT))
                    .pr(px(theme::SCROLLBAR))
                    .cursor_pointer()
                    .map(|d| {
                        if i == self.selected {
                            d.bg(theme::selected())
                        } else {
                            d.hover(|h| h.bg(theme::line()))
                        }
                    })
                    .on_click(cx.listener(move |t, _, _, cx| t.click(id, false, cx)))
                    .child(
                        div()
                            .id(("arrow", i))
                            .w(px(ARROW))
                            .h_full()
                            .flex_none()
                            .flex()
                            .items_center()
                            .justify_center()
                            .when_some(arrow, |d, arrow| {
                                d.child(theme::icon(arrow, 16., theme::dim())).on_click(
                                    cx.listener(move |t, _, _, cx| {
                                        t.click(id, true, cx);
                                        // not the row's click too
                                        cx.stop_propagation();
                                    }),
                                )
                            }),
                    )
                    .map(|d| match &self.editing {
                        Some(e) if e.node == id => {
                            d.child(div().w(px(360.0)).child(e.input.clone()))
                        }
                        _ => d.child(div().min_w_0().truncate().child(n.name.clone())),
                    })
                    .when_some(n.detail.clone(), |d, detail| {
                        let color = if n.warn { theme::warn() } else { theme::dim() };
                        d.child(
                            div()
                                .flex_none()
                                .pl_1()
                                .text_xs()
                                .text_color(color)
                                .child(detail),
                        )
                    })
                    .into_any_element()
            })
            .collect()
    }
}

impl Focusable for Tree {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for Tree {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        div()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .bg(theme::bg())
            .text_color(theme::text())
            .text_sm()
            .child(
                uniform_list(
                    "tree",
                    self.visible.len(),
                    cx.processor(|this, range: Range<usize>, _, cx| this.render_rows(range, cx)),
                )
                .track_scroll(&self.scroll)
                .size_full(),
            )
            .relative()
            .vertical_scrollbar(&self.scroll)
    }
}

/// Headless tests on GPUI's TestApp (fake platform, no window on screen; M1 plan, A6).
#[cfg(test)]
mod ui_tests {
    use gpui::{
        Background, Context, Entity, EntityInputHandler, Hsla, IntoElement, MouseButton, Render,
        Subscription, TestApp, TestAppWindow, Window, div, point, prelude::*, px, rgb,
    };

    use super::{ROW_HEIGHT, Tree, TreeEvent, TreeNode};
    use crate::theme;

    const WIDTH: f32 = 600.0;

    /// Holds the tree like a screen would, and renames on request (here only in memory).
    struct Host {
        tree: Entity<Tree>,
        requests: Vec<TreeEvent>,
        _sub: Subscription,
    }

    impl Render for Host {
        fn render(&mut self, _window: &mut Window, _cx: &mut Context<Self>) -> impl IntoElement {
            div().w(px(WIDTH)).h(px(400.)).child(self.tree.clone())
        }
    }

    /// root / 人物別 (3 people, the second with 2 sub-folders) / 退避 (1) / Pre (empty): 10 nodes.
    fn fake_nodes() -> Vec<TreeNode> {
        let mut n = vec![TreeNode::new("作り物", None)];
        let mut add = |name: &str, parent: u32| {
            n.push(TreeNode::new(name.to_string(), Some(parent)).with_detail("3 件"));
            (n.len() - 1) as u32
        };
        let people = add("人物別", 0);
        add("山田 花子", people);
        let b = add("佐藤 太郎", people);
        add("2024", b);
        add("2025", b);
        add("鈴木 一郎", people);
        let r = add("退避", 0);
        add("古い分", r);
        add("Pre", 0);
        n
    }

    fn open() -> (TestApp, TestAppWindow<Host>) {
        let mut app = TestApp::new();
        app.update(theme::init);
        let mut win = app.open_window(|window, cx| {
            let tree = cx.new(|cx| Tree::new(fake_nodes(), cx));
            let sub = cx.subscribe(&tree, |host: &mut Host, tree, ev: &TreeEvent, cx| {
                host.requests.push(ev.clone());
                let TreeEvent::RenameRequested { node, to } = ev.clone();
                tree.update(cx, |t, cx| t.set_name(node, to, cx));
            });
            let focus = tree.read(cx).focus.clone();
            window.focus(&focus, cx);
            Host {
                tree,
                requests: Vec::new(),
                _sub: sub,
            }
        });
        win.draw();
        (app, win)
    }

    /// (rows shown, selected row, selected name)
    fn state(win: &TestAppWindow<Host>) -> (usize, usize, String) {
        win.read(|h, cx| {
            let t = h.tree.read(cx);
            (
                t.visible().len(),
                t.selected_row(),
                t.node(t.selected_node()).name.to_string(),
            )
        })
    }

    fn editing(win: &TestAppWindow<Host>) -> bool {
        win.read(|h, cx| h.tree.read(cx).is_editing())
    }

    #[test]
    fn keys_move_expand_and_collapse() {
        let (_app, mut win) = open();
        // The root starts open: root, 人物別, 退避, Pre.
        assert_eq!(state(&win), (4, 0, "作り物".into()));

        win.simulate_keystrokes("down down");
        assert_eq!(state(&win).1, 2);
        win.simulate_keystrokes("up");
        assert_eq!(state(&win), (4, 1, "人物別".into()));

        // `*` opens every folder: one row per node.
        win.simulate_keystrokes("*");
        assert_eq!(state(&win).0, 10);
        win.simulate_keystrokes("end");
        assert_eq!(state(&win), (10, 9, "Pre".into()));

        // `-` closes everything but the root and goes back to the top.
        win.simulate_keystrokes("-");
        assert_eq!(state(&win), (4, 0, "作り物".into()));

        // Right opens the closed folder, right again goes into it, left goes back to the parent,
        // left again closes it.
        win.simulate_keystrokes("down right");
        assert_eq!(state(&win), (7, 1, "人物別".into()));
        win.simulate_keystrokes("right");
        assert_eq!(state(&win), (7, 2, "山田 花子".into()));
        win.simulate_keystrokes("right");
        assert_eq!(state(&win).1, 2, "right on a leaf does nothing");
        win.simulate_keystrokes("left");
        assert_eq!(state(&win), (7, 1, "人物別".into()));
        win.simulate_keystrokes("left");
        assert_eq!(state(&win), (4, 1, "人物別".into()));
    }

    #[test]
    fn a_click_selects_the_row_and_one_on_the_arrow_opens_it() {
        let (_app, mut win) = open();
        let mut click = |x: f32, row: usize| {
            let y = (row as f32 + 0.5) * ROW_HEIGHT;
            win.simulate_click(point(px(x), px(y)), MouseButton::Left);
            win.draw();
            state(&win)
        };
        // anywhere on the row, also far right of its name
        assert_eq!(click(WIDTH - 10., 2), (4, 2, "退避".into()));
        // the arrow of 人物別 (one step in): opened, and 退避 is still the selected one
        let arrow = 4. + super::INDENT + super::ARROW / 2.;
        assert_eq!(click(arrow, 1), (7, 5, "退避".into()));
        assert_eq!(click(120., 3), (7, 3, "佐藤 太郎".into()));
        // closed over the selected row: the folder itself is selected
        assert_eq!(click(arrow, 1), (4, 1, "人物別".into()));
        // the keys go on from there
        win.simulate_keystrokes("down");
        assert_eq!(state(&win).2, "退避");
    }

    #[test]
    fn f2_renames_and_escape_cancels() {
        let (_app, mut win) = open();
        win.simulate_keystrokes("down right down f2");
        assert!(editing(&win));
        // Starts with the whole name selected, so typing replaces it.
        win.simulate_input("日本😀か\u{3099}");
        win.simulate_keystrokes("backspace enter");
        assert!(!editing(&win));
        assert_eq!(state(&win).2, "日本😀");
        let requests = win.read(|h, _| h.requests.clone());
        assert_eq!(
            requests,
            [TreeEvent::RenameRequested {
                node: 2,
                to: "日本😀".into()
            }]
        );

        // Keys go back to the tree after the edit.
        win.simulate_keystrokes("down");
        assert_eq!(state(&win).2, "佐藤 太郎");
        win.simulate_keystrokes("up f2");
        win.simulate_input("取り消す名前");
        win.simulate_keystrokes("escape");
        assert!(!editing(&win));
        assert_eq!(state(&win).2, "日本😀");

        // A name Windows refuses is not applied; the input stays open until Escape.
        win.simulate_keystrokes("f2");
        win.simulate_input("a:b");
        win.simulate_keystrokes("enter");
        assert!(editing(&win));
        win.simulate_keystrokes("escape");
        assert_eq!(state(&win).2, "日本😀");

        // Enter on the unchanged name asks for nothing.
        win.simulate_keystrokes("f2 enter");
        assert!(!editing(&win));
        assert_eq!(win.read(|h, _| h.requests.len()), 1);
    }

    /// The IME's composing text is drawn underlined; checked on the painted scene (no pixels needed).
    #[test]
    fn composing_text_is_underlined() {
        let (_app, mut win) = open();
        win.simulate_keystrokes("f2");
        let underlines = |win: &mut TestAppWindow<Host>| {
            win.update(|_, window, _| window.painted_underlines().len())
        };
        assert_eq!(underlines(&mut win), 0);

        // What the platform layer calls while the IME composes / commits.
        let edit = |win: &mut TestAppWindow<Host>, text: &'static str, mark: bool| {
            win.update(|h, window, cx| {
                let input = h.tree.read(cx).editor().unwrap().read(cx).state.clone();
                input.update(cx, |i, cx| {
                    if mark {
                        i.replace_and_mark_text_in_range(None, text, None, window, cx)
                    } else {
                        i.replace_text_in_range(None, text, window, cx)
                    }
                });
            })
        };
        edit(&mut win, "にほん", true);
        win.draw();
        assert_eq!(underlines(&mut win), 1);

        edit(&mut win, "日本", false);
        win.draw();
        assert_eq!(underlines(&mut win), 0);
        win.simulate_keystrokes("enter");
        assert_eq!(state(&win).2, "日本");
    }

    /// The selected row's background spans the whole width, not only its text (M0 results 11).
    #[test]
    fn selected_row_background_fills_the_width() {
        let (_app, mut win) = open();
        let selected = Background::from(Hsla::from(rgb(0x264f78)));
        let (quads, expected) = win.update(|_, window, _| {
            let sf = window.scale_factor();
            let quads = window
                .painted_quads()
                .iter()
                .filter(|q| q.background == selected)
                .map(|q| (q.bounds.size.width, q.bounds.size.height))
                .collect::<Vec<_>>();
            (quads, (px(WIDTH).scale(sf), px(ROW_HEIGHT).scale(sf)))
        });
        assert_eq!(quads, [expected]);
    }
}

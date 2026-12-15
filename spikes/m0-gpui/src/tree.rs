//! T3: 10k-folder nested tree rendered as a flat virtualised list.

use std::ops::Range;
use std::time::Instant;

use gpui::{
    App, Context, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy, UniformListScrollHandle,
    Window, div, prelude::*, px, rgb, uniform_list,
};

use crate::data::{self, Node, Role};
use crate::stats::{FrameStats, Summary};

const ROW_H: f32 = 24.0;

#[derive(Clone, Copy, Debug)]
pub enum Op {
    Up,
    Down,
    Left,
    Right,
    ExpandAll,
    CollapseAll,
    End,
    Home,
}

#[derive(serde::Serialize)]
struct TreeResult {
    expand_all_ms: f64,
    expand_all_rows: usize,
    collapse_all_ms: f64,
    end_jump_ms: f64,
    key_moves: Summary,
    toggles: Summary,
}

struct Bench {
    step: usize,
    rng: data::Rng,
    expand_all_ms: f64,
    expand_all_rows: usize,
    collapse_all_ms: f64,
    end_jump_ms: f64,
    moves: FrameStats,
    toggles: FrameStats,
}

pub struct Tree {
    nodes: Vec<Node>,
    visible: Vec<u32>,
    selected: usize,
    scroll: UniformListScrollHandle,
    focus: FocusHandle,
    bench: Option<Bench>,
    pub status: String,
}

impl Tree {
    pub fn new(bench: bool, cx: &mut Context<Self>) -> Self {
        let started = Instant::now();
        let nodes = data::build_tree();
        eprintln!(
            "[tree] built {} nodes in {:.1}ms",
            nodes.len(),
            started.elapsed().as_secs_f64() * 1000.0
        );
        let mut t = Self {
            nodes,
            visible: Vec::new(),
            selected: 0,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            bench: bench.then(|| Bench {
                step: 0,
                rng: data::Rng::new(7),
                expand_all_ms: 0.0,
                expand_all_rows: 0,
                collapse_all_ms: 0.0,
                end_jump_ms: 0.0,
                moves: FrameStats::default(),
                toggles: FrameStats::default(),
            }),
            status: String::new(),
        };
        t.rebuild();
        t
    }

    fn rebuild(&mut self) {
        self.visible.clear();
        let mut stack = vec![0u32];
        while let Some(i) = stack.pop() {
            self.visible.push(i);
            let n = &self.nodes[i as usize];
            if n.expanded {
                for c in n.children.iter().rev() {
                    stack.push(*c);
                }
            }
        }
        self.selected = self.selected.min(self.visible.len().saturating_sub(1));
    }

    fn select_node(&mut self, node: u32) {
        if let Some(pos) = self.visible.iter().position(|v| *v == node) {
            self.selected = pos;
        }
    }

    pub fn apply(&mut self, op: Op) {
        let cur = self.visible[self.selected];
        match op {
            Op::Up => self.selected = self.selected.saturating_sub(1),
            Op::Down => self.selected = (self.selected + 1).min(self.visible.len() - 1),
            Op::Home => self.selected = 0,
            Op::End => self.selected = self.visible.len() - 1,
            Op::Left => {
                let n = &self.nodes[cur as usize];
                if n.expanded && !n.children.is_empty() {
                    self.nodes[cur as usize].expanded = false;
                    self.rebuild();
                    self.select_node(cur);
                } else if let Some(p) = n.parent {
                    self.select_node(p);
                }
            }
            Op::Right => {
                let n = &self.nodes[cur as usize];
                if !n.children.is_empty() {
                    if n.expanded {
                        self.selected += 1;
                    } else {
                        self.nodes[cur as usize].expanded = true;
                        self.rebuild();
                        self.select_node(cur);
                    }
                }
            }
            Op::ExpandAll => {
                for n in &mut self.nodes {
                    n.expanded = true;
                }
                self.rebuild();
                self.select_node(cur);
            }
            Op::CollapseAll => {
                for n in &mut self.nodes {
                    n.expanded = false;
                }
                self.nodes[0].expanded = true;
                self.rebuild();
                self.selected = 0;
            }
        }
        self.scroll
            .scroll_to_item(self.selected, ScrollStrategy::Nearest);
    }

    /// Run `op` and measure the time until the resulting frame has been drawn.
    fn timed(&mut self, op: Op, window: &mut Window, cx: &mut Context<Self>) {
        let started = Instant::now();
        self.apply(op);
        let cpu_ms = started.elapsed().as_secs_f64() * 1000.0;
        cx.notify();
        let this = cx.entity().downgrade();
        window.on_next_frame(move |window, cx| {
            let ms = started.elapsed().as_secs_f64() * 1000.0;
            let _ = this.update(cx, |t, cx| {
                t.status = format!("{op:?}: 処理 {cpu_ms:.1}ms / 描画まで {ms:.1}ms / {} 行", t.visible.len());
                t.after_frame(op, ms, window, cx);
            });
        });
    }

    fn after_frame(&mut self, op: Op, ms: f64, window: &mut Window, cx: &mut Context<Self>) {
        let Some(b) = &mut self.bench else {
            return;
        };
        // Record the measurement for the op that just finished.
        match (b.step, op) {
            (0, Op::ExpandAll) => {
                b.expand_all_ms = ms;
                b.expand_all_rows = self.visible.len();
            }
            (1, Op::End) => b.end_jump_ms = ms,
            (_, Op::Up | Op::Down) => b.moves.push(ms),
            (_, Op::Left | Op::Right) => b.toggles.push(ms),
            (_, Op::CollapseAll) => b.collapse_all_ms = ms,
            _ => {}
        }
        b.step += 1;
        // Plan: expand all, end jump, 300 moves up, 200 random toggles, collapse all.
        let next = match b.step {
            1 => Some(Op::End),
            2..=301 => Some(Op::Up),
            302..=501 => {
                if b.step % 2 == 0 {
                    // jump somewhere random first, then toggle there
                    self.selected = b.rng.below(self.visible.len() as u64) as usize;
                    Some(Op::Left)
                } else {
                    Some(Op::Right)
                }
            }
            502 => Some(Op::CollapseAll),
            _ => None,
        };
        match next {
            Some(op) => self.timed(op, window, cx),
            None => {
                let b = self.bench.take().unwrap();
                let r = TreeResult {
                    expand_all_ms: b.expand_all_ms,
                    expand_all_rows: b.expand_all_rows,
                    collapse_all_ms: b.collapse_all_ms,
                    end_jump_ms: b.end_jump_ms,
                    key_moves: b.moves.summary(),
                    toggles: b.toggles.summary(),
                };
                data::write_result("tree.jsonl", &serde_json::to_string(&r).unwrap());
                cx.quit();
            }
        }
    }

    pub fn start_bench(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.timed(Op::ExpandAll, window, cx);
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        let op = match k.key.as_str() {
            "up" => Op::Up,
            "down" => Op::Down,
            "left" => Op::Left,
            "right" => Op::Right,
            "home" => Op::Home,
            "end" => Op::End,
            "*" => Op::ExpandAll,
            "8" if k.modifiers.shift => Op::ExpandAll,
            "-" => Op::CollapseAll,
            _ => return,
        };
        cx.stop_propagation();
        self.timed(op, window, cx);
    }

    fn render_rows(&mut self, range: Range<usize>) -> Vec<gpui::AnyElement> {
        range
            .map(|i| {
                let id = self.visible[i];
                let n = &self.nodes[id as usize];
                let arrow = if n.children.is_empty() {
                    "  "
                } else if n.expanded {
                    "▼"
                } else {
                    "▶"
                };
                let role_color = match n.role {
                    Role::Person => rgb(0x2e7d32),
                    Role::Genre => rgb(0x1565c0),
                    Role::Judge => rgb(0xef6c00),
                    Role::Unset => rgb(0x616161),
                };
                div()
                    .h(px(ROW_H))
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_2()
                    .pl(px(8.0 + n.depth as f32 * 18.0))
                    .when(i == self.selected, |d| d.bg(rgb(0x264f78)))
                    .child(div().w(px(14.0)).child(arrow))
                    .child(n.name.clone())
                    .child(
                        div()
                            .px_1()
                            .rounded_sm()
                            .bg(role_color)
                            .text_xs()
                            .child(n.role.label()),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(rgb(0x9e9e9e))
                            .child(format!("{} 件", n.count)),
                    )
                    .into_any_element()
            })
            .collect()
    }

    pub fn info(&self) -> String {
        format!(
            "木 {} 個 / 表示 {} 行 / 選択 {} / {}",
            self.nodes.len(),
            self.visible.len(),
            self.selected,
            self.status
        )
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
            .bg(rgb(0x1e1e1e))
            .text_color(rgb(0xe0e0e0))
            .text_sm()
            .child(
                uniform_list(
                    "tree",
                    self.visible.len(),
                    cx.processor(|this, range: Range<usize>, _w, _cx| this.render_rows(range)),
                )
                .track_scroll(&self.scroll)
                .size_full(),
            )
    }
}

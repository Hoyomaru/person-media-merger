//! The 「記録」 screen (design doc 6.3, M1 plan 1.16): the operations of `move_log`, newest first. The selected
//! one shows its steps, and 「元に戻す」 when it can be undone, or why not (the later operations to undo first,
//! design doc 6.5, 7).
//!
//! Keys: `↑` `↓` choose, `U` undoes the chosen operation, `Ctrl+Z` the newest one still in effect.

use std::ops::Range;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, ScrollStrategy, Subscription,
    UniformListScrollHandle, Window, div, prelude::*, px, uniform_list,
};

use pmm_db::reads::{Batch, Step};

use crate::session::Session;
use crate::theme;

/// How many operations are listed.
pub const LIMIT: usize = 500;
const ROW: f32 = 40.;

/// The words of `move_log.reason` (design doc 2.3).
pub fn reason_label(reason: &str) -> &str {
    match reason {
        "sort" => "振り分け",
        "merge" => "統合",
        "split" => "外へ出す",
        "category" => "分類の変更",
        "rename" => "名前の変更",
        "framegrab" => "切り抜き",
        "cleanup" => "片付け",
        "manual" => "手で",
        other => other,
    }
}

fn action_label(action: &str) -> &str {
    match action {
        "move" => "移動",
        "retreat" => "退避",
        "move_dir" => "フォルダの移動",
        "rename_dir" => "フォルダの名前",
        "mkdir" => "フォルダを作る",
        "rmdir" => "空のフォルダを消す",
        other => other,
    }
}

fn state_label(state: &str) -> &str {
    match state {
        "planned" => "途中",
        "done" => "済",
        "failed" => "失敗",
        "undone" => "戻した",
        "undo_failed" => "戻せなかった",
        other => other,
    }
}

/// Steps still in effect (done, or an undo that failed).
pub fn in_effect(b: &Batch) -> bool {
    b.n_done + b.n_undo_failed > 0
}

pub struct RecordScreen {
    session: Entity<Session>,
    batches: Vec<Batch>,
    selected: usize,
    steps: Vec<Step>,
    /// the later operations to undo before the selected one
    blockers: Vec<i64>,
    /// the list could not be read
    error: Option<String>,
    /// the selected operation's steps could not be read (cleared when another one is chosen)
    steps_error: Option<String>,
    generation: u64,
    scroll: UniformListScrollHandle,
    focus: FocusHandle,
    _sub: Subscription,
}

impl RecordScreen {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        let sub = cx.observe(&session, |this: &mut Self, s, cx| {
            let g = s.read(cx).generation;
            if g != this.generation {
                this.generation = g;
                this.reload(cx);
            }
            cx.notify();
        });
        let mut r = RecordScreen {
            generation: session.read(cx).generation,
            session,
            batches: Vec::new(),
            selected: 0,
            steps: Vec::new(),
            blockers: Vec::new(),
            error: None,
            steps_error: None,
            scroll: UniformListScrollHandle::new(),
            focus: cx.focus_handle(),
            _sub: sub,
        };
        r.reload(cx);
        r
    }

    pub fn batches(&self) -> &[Batch] {
        &self.batches
    }

    pub fn selected_batch(&self) -> Option<&Batch> {
        self.batches.get(self.selected)
    }

    pub fn blockers(&self) -> &[i64] {
        &self.blockers
    }

    /// Reads the operations again, keeping the selected one.
    pub fn reload(&mut self, cx: &mut Context<Self>) {
        let keep = self.selected_batch().map(|b| b.batch);
        let ro = self.session.read(cx).ro();
        let got = pmm_db::reads::batches(&ro.lock().unwrap(), LIMIT);
        match got {
            Ok(b) => {
                self.batches = b;
                self.error = None;
            }
            Err(e) => self.error = Some(format!("記録を読めません: {e}")),
        }
        self.selected = keep
            .and_then(|k| self.batches.iter().position(|b| b.batch == k))
            .unwrap_or(0);
        self.load_selected(cx);
    }

    /// The screen is shown again: read afresh, so nothing from the last visit (a warning, a stale list) stays.
    pub fn opened(&mut self, cx: &mut Context<Self>) {
        self.reload(cx);
        cx.notify();
    }

    fn load_selected(&mut self, cx: &mut Context<Self>) {
        self.steps.clear();
        self.blockers.clear();
        self.steps_error = None;
        let Some(batch) = self.selected_batch().map(|b| b.batch) else {
            return;
        };
        let ro = self.session.read(cx).ro();
        let conn = ro.lock().unwrap();
        match pmm_db::reads::steps(&conn, batch)
            .and_then(|s| Ok((s, pmm_fs::blockers(&conn, batch)?)))
        {
            Ok((steps, blockers)) => {
                self.steps = steps;
                self.blockers = blockers;
            }
            Err(e) => self.steps_error = Some(format!("記録を読めません: {e}")),
        }
    }

    /// The warning shown above the list, if any.
    pub fn error(&self) -> Option<&str> {
        self.error.as_deref().or(self.steps_error.as_deref())
    }

    fn select(&mut self, i: usize, cx: &mut Context<Self>) {
        if self.batches.is_empty() {
            return;
        }
        self.selected = i.min(self.batches.len() - 1);
        self.load_selected(cx);
        self.scroll
            .scroll_to_item(self.selected, ScrollStrategy::Nearest);
        cx.notify();
    }

    /// Whether the chosen operation can be undone now, or why not.
    pub fn can_undo(&self, cx: &App) -> Result<i64, String> {
        let s = self.session.read(cx);
        if !s.moves_for_real() {
            return Err("ファイルを動かさない設定なので、戻すこともしません".into());
        }
        if let Some(why) = s.moves_blocked() {
            return Err(why);
        }
        let b = self
            .selected_batch()
            .ok_or_else(|| "操作がありません".to_owned())?;
        if !in_effect(b) {
            return Err("戻すものがありません".into());
        }
        if !self.blockers.is_empty() {
            let list: Vec<String> = self.blockers.iter().map(i64::to_string).collect();
            return Err(format!(
                "後の操作が同じファイルかフォルダに触っています。先に操作 {} を戻してください",
                list.join("・")
            ));
        }
        Ok(b.batch)
    }

    pub fn undo_selected(&mut self, cx: &mut Context<Self>) {
        if let Ok(batch) = self.can_undo(cx) {
            self.session.update(cx, |s, cx| s.undo(batch, cx));
        }
    }

    /// `Ctrl+Z`: the newest operation still in effect.
    pub fn undo_newest(&mut self, cx: &mut Context<Self>) {
        if let Some(i) = self.batches.iter().position(in_effect) {
            self.select(i, cx);
            self.undo_selected(cx);
        }
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        match (k.modifiers.control, k.key.as_str()) {
            (false, "up") => self.select(self.selected.saturating_sub(1), cx),
            (false, "down") => self.select(self.selected + 1, cx),
            (false, "home") => self.select(0, cx),
            (false, "end") => self.select(usize::MAX, cx),
            (false, "u") => self.undo_selected(cx),
            (true, "z") => self.undo_newest(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        range
            .map(|i| {
                let b = &self.batches[i];
                let mut counts = vec![format!("{} 件", b.n_steps)];
                for (n, word) in [
                    (b.n_done, "済"),
                    (b.n_failed, "失敗"),
                    (b.n_undone, "戻した"),
                    (b.n_undo_failed, "戻せなかった"),
                    (b.n_planned, "途中"),
                ] {
                    if n > 0 {
                        counts.push(format!("{word} {n}"));
                    }
                }
                div()
                    .id(("batch", i))
                    .w_full()
                    .h(px(ROW))
                    .px_2()
                    .flex()
                    .flex_col()
                    .justify_center()
                    .when(i == self.selected, |d| d.bg(theme::selected()))
                    .cursor_pointer()
                    .on_click(cx.listener(move |this, _, _, cx| this.select(i, cx)))
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(format!("操作 {}", b.batch))
                            .child(reason_label(&b.reason).to_owned())
                            .when(!in_effect(b), |d| {
                                d.child(div().text_color(theme::dim()).child("（戻した）"))
                            }),
                    )
                    .child(div().text_xs().text_color(theme::dim()).child(format!(
                        "{}　{}",
                        short_time(&b.created_at),
                        counts.join("・")
                    )))
                    .into_any_element()
            })
            .collect()
    }
}

/// `2026-12-16T10:20:30.123` as `12-16 10:20`.
fn short_time(t: &str) -> String {
    match (t.get(5..10), t.get(11..16)) {
        (Some(d), Some(h)) => format!("{d} {h}"),
        _ => t.to_owned(),
    }
}

impl Focusable for RecordScreen {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for RecordScreen {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let can = self.can_undo(cx);
        let unsure = self.session.read(cx).unsure;
        let detail = div()
            .id("record-steps")
            .flex_1()
            .min_w_0()
            .overflow_y_scroll()
            .p_2()
            .flex()
            .flex_col()
            .gap_1()
            .text_xs()
            .children(self.steps.iter().map(|s| {
                let state_color = match s.state.as_str() {
                    "failed" | "undo_failed" => theme::bad(),
                    "undone" => theme::dim(),
                    _ => theme::text(),
                };
                div()
                    .flex()
                    .flex_col()
                    .pb_1()
                    .border_b_1()
                    .border_color(theme::line())
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(action_label(&s.action).to_owned())
                            .child(
                                div()
                                    .text_color(state_color)
                                    .child(state_label(&s.state).to_owned()),
                            ),
                    )
                    .child(div().text_color(theme::dim()).child(s.src.clone()))
                    .when(!s.dst.is_empty() && s.dst != s.src, |d| {
                        d.child(div().text_color(theme::dim()).child(format!("→ {}", s.dst)))
                    })
                    .when_some(s.error.clone(), |d, e| {
                        d.child(div().text_color(theme::bad()).child(e))
                    })
            }));
        let undo_line = match &can {
            Ok(_) => div(),
            Err(why) => div().text_xs().text_color(theme::warn()).child(why.clone()),
        };
        div()
            .id("record")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .when(unsure > 0, |d| {
                d.child(div().p_2().text_sm().text_color(theme::warn()).child(format!(
                    "途中で止まった操作のうち {unsure} 件は、元と先のどちらにあるか決められていません。NAS につながっているときにアプリを開き直すと、もう一度調べます。それでも残るものは手で確かめてください"
                )))
            })
            .when_some(self.error().map(str::to_owned), |d, e| {
                d.child(div().p_2().text_sm().text_color(theme::bad()).child(e))
            })
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .flex_row()
                    .child(
                        div()
                            .w(px(320.))
                            .h_full()
                            .border_r_1()
                            .border_color(theme::line())
                            .when(self.batches.is_empty(), |d| {
                                d.p_2().text_color(theme::dim()).child("まだ操作はありません")
                            })
                            .child(
                                uniform_list(
                                    "batches",
                                    self.batches.len(),
                                    cx.processor(|this, range: Range<usize>, _, cx| {
                                        this.render_rows(range, cx)
                                    }),
                                )
                                .track_scroll(&self.scroll)
                                .size_full(),
                            ),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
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
                                        "undo-batch",
                                        "元に戻す (U)",
                                        can.is_ok(),
                                        cx.listener(|this, _, _, cx| this.undo_selected(cx)),
                                    ))
                                    .child(undo_line),
                            )
                            .child(detail),
                    ),
            )
            .child(theme::key_hints(&[
                ("↑↓", "選ぶ"),
                ("U", "選んだ操作を戻す"),
                ("Ctrl+Z", "最後の操作を戻す"),
            ]))
    }
}

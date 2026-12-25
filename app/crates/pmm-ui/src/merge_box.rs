//! The small box that asks before two persons are made one (design doc 2.4): which of the two stays, with their name
//! and category, and what moves where. The one given first stays unless the owner changes it.
//!
//! Keys: `↑` `↓` change who stays, `Enter` merges, `Esc` closes.

use gpui::{
    App, Context, Entity, EventEmitter, FocusHandle, Focusable, KeyDownEvent, Subscription, Window,
    div, prelude::*, px,
};

use pmm_domain::roster::Side;

use crate::faces::{FaceCache, face_box};
use crate::keys::repeats;
use crate::session::Named;
use crate::theme;

const FACE_SHOWN: f32 = 64.;

#[derive(Debug, Clone, PartialEq)]
pub enum MergeEvent {
    Merge { keep: Named, away: Named },
    Cancel,
}

impl From<&Side> for Named {
    fn from(p: &Side) -> Named {
        Named {
            id: p.id,
            name: p.name.clone(),
        }
    }
}

pub struct MergeBox {
    sides: [Side; 2],
    /// which of `sides` stays
    keep: usize,
    faces: Entity<FaceCache>,
    focus: FocusHandle,
    _sub: Subscription,
}

impl EventEmitter<MergeEvent> for MergeBox {}

impl MergeBox {
    pub fn new(keep: Side, away: Side, faces: Entity<FaceCache>, cx: &mut Context<Self>) -> Self {
        let shown = [&keep, &away].map(|p| p.faces.first().copied());
        faces.update(cx, |f, cx| f.want(shown.into_iter().flatten(), cx));
        MergeBox {
            sides: [keep, away],
            keep: 0,
            _sub: cx.observe(&faces, |_, _, cx| cx.notify()),
            faces,
            focus: cx.focus_handle(),
        }
    }

    /// (who stays, who is merged away)
    pub fn chosen(&self) -> (&Side, &Side) {
        (&self.sides[self.keep], &self.sides[1 - self.keep])
    }

    fn set_keep(&mut self, at: usize, cx: &mut Context<Self>) {
        self.keep = at;
        cx.notify();
    }

    fn merge(&mut self, cx: &mut Context<Self>) {
        let (keep, away) = self.chosen();
        let ev = MergeEvent::Merge {
            keep: keep.into(),
            away: away.into(),
        };
        cx.emit(ev);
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
        match k.key.as_str() {
            "up" => self.set_keep(0, cx),
            "down" => self.set_keep(1, cx),
            "enter" => self.merge(cx),
            "escape" => cx.emit(MergeEvent::Cancel),
            _ => {}
        }
        cx.stop_propagation();
    }
}

/// A folder as the box and the screens show it.
pub fn folder(at: &Option<(String, String)>) -> String {
    at.as_ref()
        .map_or("主フォルダなし".to_owned(), |(root, rel)| {
            format!("{root}\\{rel}")
        })
}

impl Focusable for MergeBox {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for MergeBox {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let rows = [0, 1].map(|i| {
            let (p, stays) = (&self.sides[i], self.keep == i);
            let face = p.faces.first().and_then(|id| self.faces.read(cx).get(*id));
            div()
                .id(("merge-side", i))
                .p_1()
                .flex()
                .flex_row()
                .items_center()
                .gap_2()
                .cursor_pointer()
                .map(|d| {
                    if stays {
                        d.bg(theme::selected())
                    } else {
                        d.hover(|h| h.bg(theme::line()))
                    }
                })
                .on_click(cx.listener(move |b, _, _, cx| b.set_keep(i, cx)))
                .child(face_box(face, FACE_SHOWN))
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
                                .child(folder(&p.home)),
                        )
                        .child(
                            div()
                                .text_xs()
                                .text_color(theme::dim())
                                .child(format!("{} 件", p.n_files)),
                        ),
                )
                .child(
                    div()
                        .flex_none()
                        .text_xs()
                        .text_color(if stays { theme::text() } else { theme::dim() })
                        .child(if stays {
                            "こちらを残す"
                        } else {
                            "まとめる"
                        }),
                )
        });
        let (keep, away) = self.chosen();
        let what = format!(
            "「{}」の {} 件を {} へ移します。サブフォルダはそのまま、同じ名前のファイルには番号を付けます。Ctrl+Z で元に戻せます",
            away.name,
            away.n_files,
            folder(&keep.home)
        );
        div()
            .absolute()
            .top(px(48.))
            .left_0()
            .right_0()
            .flex()
            .justify_center()
            .child(
                div()
                    .id("merge-box")
                    .track_focus(&self.focus)
                    .on_key_down(cx.listener(Self::on_key))
                    // the screen under it is not clicked through the box
                    .occlude()
                    .w(px(520.))
                    .flex()
                    .flex_col()
                    .gap_1()
                    .p_2()
                    .bg(theme::panel())
                    .border_1()
                    .border_color(theme::line())
                    .rounded_md()
                    .child(
                        div()
                            .text_sm()
                            .child("同じ人としてまとめます。どちらの名前と分類を残しますか"),
                    )
                    .children(rows)
                    .child(div().text_xs().child(what))
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "merge-do",
                                "統合する (Enter)",
                                true,
                                cx.listener(|b, _, _, cx| b.merge(cx)),
                            ))
                            .child(theme::button(
                                "merge-no",
                                "やめる (Esc)",
                                true,
                                cx.listener(|_, _, _, cx| cx.emit(MergeEvent::Cancel)),
                            )),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(theme::dim())
                            .child("↑↓ 残すほうを変える · Enter 統合する · Esc やめる"),
                    ),
            )
    }
}
